# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/txn.py and txncmd.py: the steps, the state store,
apply, restore, rollback and abandon with the generated crash matrix, and
the commands "history" and "rollback" (sections 5.3 to 5.6 and 6.5 of
docs/rancangan/FASE4-BLUEVM-HOST.md).

The operations here are test operations. Each test registers the ones it
needs, as a slice registers its own.
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import contextlib
import copy
import errno
import fcntl
import glob
import hashlib
import importlib
import importlib.util
import json
import os
import random
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import types
from time import tzset

import pytest

from tests import bluevm_fakes as fakes
from tests import test_bluevm_hooks as hooktests
from tests import test_bluevm_vfio as vfiotests
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_propcheck import KNOWN_UNMAINTAINED
from virtinst.bluevm import hooks, hostcli, hostinspect, hostrun, hostwrite, txn, txncmd

A = "/etc/modprobe.d/bluevm-vfio.conf"
B = "/etc/dracut.conf.d/bluevm-vfio.conf"
HOOKS = "/etc/libvirt/hooks"
QEMU_D = HOOKS + "/qemu.d"
HOOK = QEMU_D + "/bluevm"
OTHER = "/boot/initramfs-other.img"

MARKER = "# Managed by bluevm-host"
OLD_A = MARKER + "\nold a\n"
NEW_A = MARKER + "\nnew a\n"
OLD_B = MARKER + "\nold b\n"
NEW_B = MARKER + "\nnew b\n"
NEW_HOOK = "#!/usr/bin/false\n# a hook\n"

MIXED = ("test-mixed", "--yes")
OTHER_CHANGE = ("test-other", "--yes")
TXID = "20261220T080000Z-test-mixed-00aa"

GUIDE = "See 'Removing blueVM by hand' in BLUEVM-HOST.md; the package puts it below /usr/share/doc."
CHANGED = "Something changed while this command waited; nothing was changed."
RUN_AGAIN = " The plan above is the new one: run the command again to apply it."
FINISHED = "bluevm-host has finished this change in the meantime; nothing was undone."


######################
# Hosts, operations  #
######################


class Ops:
    """Registers test operations as subcommands, for one test"""

    def __init__(self, monkeypatch):
        self.patch = monkeypatch
        # name -> function(env) that returns the Plan; a test may replace it
        self.plans = {}
        monkeypatch.setattr(
            hostcli, "CHECK_PROVIDERS", [("virtinst.bluevm.txncmd", "check_transactions")]
        )

    def add(self, name, plan, patterns=("file:*", "dir:*"), emergency=False, apply=None):
        def operation():
            return hostcli.Operation(
                name,
                "Test operation",
                inspect=lambda env, _args: env,
                plan=lambda env, _args: self.plans[name](env),
                apply=apply,
            )

        self.plans[name] = plan
        function = "operation_" + name.replace("-", "_")
        self.patch.setattr(sys.modules[__name__], function, operation, raising=False)
        self.patch.setitem(hostcli.SUBCOMMANDS, name, (__name__, function))
        self.patch.setitem(txn.OPERATION_CHANGE_IDS, name, patterns)
        if emergency:
            self.patch.setattr(txn, "EMERGENCY_EXITS", txn.EMERGENCY_EXITS + (name,))

    def kind(self, step_class):
        target = "%s:%s" % (__name__, step_class.__name__)
        self.patch.setitem(txn.STEP_KINDS, step_class.kind, target)

    def inspection(self, busy=(), daemons=(), commands=()):
        """
        Install a stand-in for hostinspect, which counts its scans, and
        return it: ``busy``, ``daemons`` and ``commands`` are lists of
        (pid, comm, exe)
        """
        name = "virtinst.bluevm.hostinspect"
        module = types.ModuleType(name)
        module.busy = list(busy)
        module.scans = []

        def package_managers(env):
            module.scans.append(env.phase)
            return types.SimpleNamespace(
                busy=list(module.busy), daemons=list(daemons), commands=list(commands)
            )

        module.package_managers = package_managers
        module.BOOT_FILE_PROGRAMS = hostinspect.BOOT_FILE_PROGRAMS
        module.container_state = hostinspect.container_state
        self.patch.setitem(sys.modules, name, module)
        return module

    def images(self):
        """Register "test-image", which builds the images of KVERS, and its fake dracut"""
        self.kind(ImageStep)
        self.patch.setitem(fakes.SIMULATORS, "dracut", FakeBuilder)
        self.add("test-image", _image_plan, ("initramfs:*", "file:*"))
        return self.inspection()


@pytest.fixture(name="ops")
def _ops(monkeypatch):
    ops = Ops(monkeypatch)
    ops.add("test-mixed", _mixed)
    ops.add("test-other", _other)
    return ops


def _local(env, hostpath):
    return os.path.join(env.root, hostpath.lstrip("/"))


def _read(env, hostpath):
    try:
        with open(_local(env, hostpath), "rb") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _plan(operation, env, steps, **kwargs):
    """The Plan of these file and directory steps, for the host as it is"""
    changes = []
    for step in steps:
        if isinstance(step, txn.FileStep) and not step.remove:
            changes.append(step.change(_read(env, step.path)))
        else:
            changes.append(step.change())
    return txn.Plan(operation, changes, steps, **kwargs)


def _mixed(env):
    """A directory, a new file in it, a changed file and a removed one"""
    steps = [
        txn.DirStep(QEMU_D),
        txn.FileStep(HOOK, NEW_HOOK, 0o755),
        txn.FileStep(A, NEW_A, marker=MARKER),
        txn.FileStep(B, remove=True, marker=MARKER),
    ]
    return _plan("test-mixed", env, steps)


def _other(env):
    return _plan("test-other", env, [txn.FileStep(OTHER, "image\n", 0o600)])


##############
# Test steps #
##############


class ReloadStep(txn.Step):
    """A derived step that runs a command in apply() and after_undo_all(), as a reload does"""

    kind = "test-reload"
    derived = True
    # Clears env.active_step before the command, for the step rule
    careless = False

    def change(self):
        return txn.Change("reload", "service", "reload", "test", {}, "Reload the test service")

    @staticmethod
    def _call(env):
        env.runner.run([env.labeler.tool(), "/etc/libvirt"], mutating=True)

    def snapshot(self, env, txdir):
        pass

    def apply(self, env, txdir):
        self._call(env)

    def verify_applied(self, env):
        return []

    def drift(self, env):
        return []

    def preview_undo(self, env):
        return [self.change()]

    def undo(self, env, txdir):
        pass

    def after_undo_all(self, env, txdir):
        if self.careless:
            env.active_step = None
        self._call(env)

    def verify_undone(self, env):
        return []

    @classmethod
    def from_json(cls, data):
        step = cls()
        step.load_status(data)
        return step


KVERS = ("6.1", "6.2")


def _image(kver):
    return "/boot/initramfs-%s.img" % kver


def _image_text(env, kver):
    """What the fake dracut builds from the present file at A"""
    config = _read(env, A) or b"no file"
    return "image of %s with %s\n" % (kver, hashlib.sha256(config).hexdigest()[:12])


class FakeBuilder:
    """dracut --force <image> <kver>, for ImageStep"""

    def __init__(self, env):
        self.env = env

    def __call__(self, argv, _input_bytes):
        assert argv[1] == "--force"
        path = _local(self.env, argv[2])
        with open(path, "w", encoding="utf-8") as f:
            f.write(_image_text(self.env, argv[3]))
        os.chmod(path, 0o600)
        return fakes.command_result(argv)


class ImageStep(txn.Step):
    """
    A small initramfs step, shaped like the real one: it saves the state of
    each kernel, restores an image from its backup, and builds it again
    after all other undos when the backup is pruned
    """

    kind = "initramfs"
    derived = True
    restart_required = True

    def __init__(self, kvers=()):
        super().__init__()
        self.kernels = [
            {"kver": kver, "status": "pending", "before": None, "backup": None, "pruned": False}
            for kver in kvers
        ]

    def changes(self):
        return [
            txn.Change("initramfs:" + kernel["kver"], self.kind, "ensure", _image(kernel["kver"]))
            for kernel in self.kernels
        ]

    def change(self):
        raise NotImplementedError("One for each kernel: changes()")

    def _dracut(self, env, kver):
        dracut = hostrun.resolve_tool(env, "dracut")
        env.runner.run([dracut, "--force", _image(kver), kver], mutating=True)

    def snapshot(self, env, txdir):
        env.writer.make_dir(txdir + "/initramfs", 0o700)
        for kernel in self.kernels:
            backup = "initramfs/%s.img" % kernel["kver"]
            env.writer.copy_out(_image(kernel["kver"]), txdir + "/" + backup)
            kernel["backup"] = backup
            kernel["before"] = env.writer.state(_image(kernel["kver"])).to_json()

    def apply(self, env, txdir):
        for kernel in self.kernels:
            env.check_cancel()
            kernel["status"] = "applying"
            self.transaction.save()
            self._dracut(env, kernel["kver"])
            kernel["status"] = "applied"

    def _wrong(self, env):
        """The kernels whose image was not built from the present file at A"""
        return [
            "%s is not up to date." % _image(kernel["kver"])
            for kernel in self.kernels
            if _read(env, _image(kernel["kver"])) != _image_text(env, kernel["kver"]).encode()
        ]

    def verify_applied(self, env):
        return self._wrong(env)

    def drift(self, env):
        return []

    def preview_undo(self, env):
        return [
            txn.Change(
                "initramfs:" + kernel["kver"],
                self.kind,
                "ensure",
                _image(kernel["kver"]),
                {"undo": "rebuild" if kernel["pruned"] else "restore"},
                ("Rebuild %s (backup pruned)" if kernel["pruned"] else "Restore %s")
                % _image(kernel["kver"]),
            )
            for kernel in self.kernels
        ]

    def undo(self, env, txdir):
        for kernel in self.kernels:
            before = hostwrite.FileState.from_json(kernel["before"]) if kernel["before"] else None
            image = _image(kernel["kver"])
            env.writer.remove_temp_files(image)
            if before is None or env.writer.state(image).same_as(before):
                kernel["status"] = "undone"
            elif kernel["backup"]:
                backup = txdir + "/" + kernel["backup"]
                owner = (before.uid, before.gid)
                env.writer.atomic_copy_in(backup, image, before.mode, owner=owner)
                kernel["status"] = "undone"

    def after_undo_all(self, env, txdir):
        for kernel in self.kernels:
            if kernel["status"] != "undone":
                self._dracut(env, kernel["kver"])

    def verify_undone(self, env):
        return self._wrong(env)

    def to_json(self):
        data = super().to_json()
        data["kernels"] = copy.deepcopy(self.kernels)
        return data

    @classmethod
    def from_json(cls, data):
        step = cls()
        step.kernels = copy.deepcopy(data["kernels"])
        step.load_status(data)
        return step


def _image_plan(env):
    """Another file at A, whatever it is now, and images built with it"""
    images = ImageStep(KVERS)
    old = _read(env, A)
    step = txn.FileStep(A, "%s\n# after %s\n" % (MARKER, hashlib.sha256(old).hexdigest()))
    return txn.Plan(
        "test-image",
        [step.change(old)] + images.changes(),
        [step, images],
        reboot_required=True,
    )


def _with_images(env):
    """For Hosts: the images that the fake dracut builds on this host"""
    for kver in KVERS:
        _put(env, _image(kver), _image_text(env, kver))


def _build(path, selinux="enforcing"):
    """The builder of a small host at ``path``/root with an old file at A and B"""
    build = fakes.SysfsBuilder(path / "root")
    # An empty code directory: make_env() need not copy the code
    build.mkdir(fakes.CODE_DIR)
    build.mkdir("/etc/libvirt", 0o700)
    build.mkdir(HOOKS)
    build.mkdir("/boot")
    build.mkdir("/run")
    build.mkdir("/var/lib")
    build.write(A, OLD_A)
    build.write(B, OLD_B, 0o600)
    for name in ("restorecon", "dracut"):
        build.tool(name)
    build.btime(int(fakes.FIXED_NOW.timestamp()) - 3600)
    if selinux != "disabled":
        build.selinux(selinux)
    return build


class Hosts:
    """Makes hosts, each in a directory of its own"""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0

    def __call__(self, **kwargs):
        self.count += 1
        path = self.tmp_path / ("host%d" % self.count)
        path.mkdir()
        prepare = kwargs.pop("prepare", None)
        _build(path, kwargs.pop("selinux", "enforcing"))
        env = fakes.make_env(path, **kwargs)
        if prepare is not None:
            prepare(env)
        return env


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch):
    # A simulated crash copies the files as they are, synced or not, and
    # the matrices would wait for a slow disk most of the time
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    return Hosts(tmp_path)


def _run(env, *argv, wanted=hostcli.EXIT_OK):
    """Run bluevm-host and return its standard output"""
    code, out, err = fakes.run_cli(env, argv)
    assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
    return out


def _json(env, *argv, wanted=hostcli.EXIT_OK):
    return json.loads(_run(env, *argv, "--json", wanted=wanted))


def _put(env, hostpath, data, mode=0o600):
    """Write a file as another program would"""
    path = _local(env, hostpath)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    with open(path, "wb") as f:
        f.write(data.encode() if isinstance(data, str) else data)
    os.chmod(path, mode)


def _make_dir(env, hostpath, mode):
    """Make a directory as another program would"""
    os.mkdir(_local(env, hostpath))
    os.chmod(_local(env, hostpath), mode)


def _record_path(txid):
    return txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME


def _record(env, txid):
    """The JSON in the record.json of ``txid``"""
    return json.loads(_read(env, _record_path(txid)))


def _statuses(env, txid):
    return [step["status"] for step in _record(env, txid)["steps"]]


def _only_txid(env):
    [txid] = fakes.txid_dirs(env.root)
    return txid


def _apply(env, *argv):
    """Apply a test operation and return its transaction id"""
    return _json(env, *argv)["result"]["txid"]


def _put_dir(env, txid):
    """The directory of a transaction, as a crash right after its mkdir leaves it"""
    txn.TxStore(env).ensure_layout()
    os.mkdir(_local(env, txn.TxStore.txdir(txid)), 0o700)


def _put_record(env, txid, data):
    """A transaction directory with ``data`` as its record.json; the journal does not know it"""
    _put_dir(env, txid)
    _put(env, _record_path(txid), data if isinstance(data, (bytes, str)) else json.dumps(data))


def _put_journal(env, entries):
    txn.TxStore(env).ensure_layout()
    data = {"format": 1, "transactions": entries}
    _put(env, txn.JOURNAL, json.dumps(data), 0o644)


def _data(txid, state="applied", change_ids=("file:" + A,), **fields):
    """The JSON of a valid record without steps"""
    created = txn.txid_created(txid)
    data = {
        "format": 1,
        "txid": txid,
        "operation": txn.txid_operation(txid),
        "argv": [txn.txid_operation(txid), "--yes"],
        "created": created,
        "updated": created,
        "state": state,
        "applied_at": created if state != "applying" else None,
        "rolled_back_at": created if state == "rolled-back" else None,
        "abandoned_at": created if state == "abandoned" else None,
        "reboot_required": False,
        "change_ids": sorted(change_ids),
        "steps": [],
    }
    data.update(fields)
    return data


def _entry(txid, state="applied", **fields):
    """The journal entry of _data()"""
    return dict(txn.journal_entry(_data(txid, state)), **fields)


def _as_user(env):
    """The env of an ordinary user on the same host, at the same time"""
    return fakes.make_env(env.root, root=env.root, euid=1000, clock=env.clock)


def _owner():
    """The owner of the files of a fake host, as texts show it; CI runs as root"""
    owner = (os.getuid(), os.getgid())
    return "root:root" if owner == (0, 0) else "%d:%d" % owner


def _moved(root):
    """
    A fresh env over the frozen copy ``root``, moved to a directory of its
    own, so that it can crash again
    """
    path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(root)), "root")
    os.rename(root, path)
    return fakes.recover(path)


def _copies(env):
    """A make() that gives an env over a copy of this host as it is now"""
    frozen = fakes.freeze(env)

    def make():
        path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
        shutil.copytree(frozen, path, symlinks=True)
        return fakes.recover(path)

    return make


def _crash(env, argv, point, nth=1, path=None):
    """Run ``argv`` until it crashes at a fault point; the env of what is left"""
    env.faults = fakes.FaultPlan().at(point, nth, path, crash=True)
    fakes.run_cli(env, argv, expect_crash=True)
    return _moved(env.faults.frozen)


def _reconcile(env):
    """What every changing command does first; the entries after it"""
    store = txn.TxStore(env)
    store.ensure_layout()
    with store.lock():
        store.reconcile()
    return store.entries()


def _open_mixed(env):
    """The env after a crash of test-mixed in the middle of its third step"""
    return _crash(env, MIXED, "rename", path=A)


def _views(env, txid):
    """What root and an ordinary user see: the state in "history", an error in "check" """
    views = []
    for each in (env, _as_user(env)):
        listed = {item["txid"]: item["state"] for item in _json(each, "history")["transactions"]}
        _code, out, _err = fakes.run_cli(each, ["check", "--setup-only", "--json"])
        errors = [item["title"] for item in json.loads(out)["results"] if item["status"] == "error"]
        views.append((listed.get(txid), any(txid in title for title in errors)))
    return views


def _agree(env, txid, state):
    """Records, "history" and "check" tell the same, with and without root"""
    unfinished = state in txn.OPEN_STATES + ("invalid",)
    assert _views(env, txid) == [(state, unfinished)] * 2


def _refusals(env, *argv):
    """[(code, message, advice)] of a command that must be refused, which changes nothing"""
    before = fakes.host_tree(env.root)
    obj = _json(env, *argv, wanted=hostcli.EXIT_REFUSED)
    assert fakes.host_tree(env.root) == before
    return [
        (item["code"], item["message"], item["advice"] or "") for item in obj["plan"]["refusals"]
    ]


def _refused_by(env, code, txid, *argv):
    """``argv`` is refused with only ``code``, and because of ``txid``"""
    [(found, message, advice)] = _refusals(env, *argv)
    assert (found, txid in message) == (code, True), (found, message)
    return advice


#########
# Plans #
#########


def test_bluevm_txn_plan_digest():
    def plan(operation="test-mixed", **changed):
        fields = {"change_id": "file:" + A, "kind": "file", "action": "create", "target": A}
        fields["params"] = {"b": 1, "a": [2]}
        fields.update(changed)
        return txn.Plan(operation, [txn.Change(**fields)])

    digest = plan().digest()
    assert digest == (
        "sha256:"
        + hashlib.sha256(
            b'{"changes":[["file:%s","file","create","%s",{"a":[2],"b":1}]],"format":1,'
            b'"operation":"test-mixed"}' % (A.encode(), A.encode())
        ).hexdigest()
    )
    # The order of the parameters does not count, every intended value does
    assert plan(params={"a": [2], "b": 1}).digest() == digest
    for changed in (
        {"operation": "test-other"},
        {"change_id": "file:" + B},
        {"kind": "dir"},
        {"action": "update"},
        {"target": B},
        {"params": {"b": 1, "a": [3]}},
    ):
        assert plan(**changed).digest() != digest, changed
    # What only the reader sees, or only root knows, does not
    seen = txn.Plan(
        "test-mixed",
        [txn.Change("file:" + A, "file", "create", A, {"a": [2], "b": 1}, "Text", "+x", ["root"])],
        steps=[txn.FileStep(A, "x")],
        notes=["n"],
        warnings=["w"],
        refusals=[txn.Refusal("code", "message")],
        reboot_required=True,
        complete_view=False,
        backup_bytes=7,
        satisfied=True,
        record_fields={"fallback": "rescue"},
    )
    assert seen.digest() == digest
    with pytest.raises(ValueError, match="Unknown record fields: txid"):
        txn.Plan("test-mixed", record_fields={"txid": "x"})


def test_bluevm_txn_file_diff():
    assert txn.file_diff(None, b"a\nb\n") == "+a\n+b\n"
    assert txn.file_diff(b"a\nb\n", b"a\nc\n") == "@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    assert txn.file_diff(b"a\n", b"a\n") == ""
    # Bytes that are no text cannot break the preview
    assert txn.file_diff(None, b"\xff\n") == "+\ufffd\n"


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_step_changes(hosts):
    env = hosts()
    obj = _json(env, "test-mixed", "--dry-run")
    digest = hashlib.sha256(NEW_A.encode()).hexdigest()
    changes = obj["plan"]["changes"]
    assert [(item["id"], item["kind"], item["action"], item["summary"]) for item in changes] == [
        ("dir:" + QEMU_D, "dir", "create", "Create the directory %s (0755 root:root)" % QEMU_D),
        ("file:" + HOOK, "file", "create", "Create %s (0755 root:root)" % HOOK),
        ("file:" + A, "file", "update", "Change %s (0644 root:root)" % A),
        ("file:" + B, "file", "remove", "Remove %s" % B),
    ]
    assert changes[0]["params"] == {"mode": 0o755}
    assert changes[2]["params"] == {"sha256": digest, "mode": 0o644, "owner": "root:root"}
    assert changes[2]["diff"] == "@@ -1,2 +1,2 @@\n # Managed by bluevm-host\n-old a\n+new a\n"
    assert changes[3]["params"] == {}
    # The directory step that removes one
    change = txn.DirStep(QEMU_D, remove=True).change()
    assert (change.action, change.params) == ("remove", {})
    assert change.summary == "Remove the directory %s if it is empty" % QEMU_D
    with pytest.raises(ValueError, match="has content or removes"):
        txn.FileStep(A)
    with pytest.raises(ValueError, match="has content or removes"):
        txn.FileStep(A, "x", remove=True)


#########
# Apply #
#########


def _mode(env, hostpath):
    return stat.S_IMODE(os.stat(_local(env, hostpath)).st_mode)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_apply(hosts):
    env = hosts(environ={"SUDO_UID": "1000"})
    digest = _json(env, "test-mixed", "--dry-run")["plan"]["digest"]
    out = _run(env, *MIXED)
    txid = _only_txid(env)
    txdir = txn.TxStore.txdir(txid)
    assert txid.endswith("-test-mixed-0001")
    assert out.endswith("Applied as %s.\nUndo: sudo bluevm-host rollback %s\n" % (txid, txid))
    assert "Restart required" not in out
    # The host
    assert (_read(env, HOOK), _mode(env, HOOK)) == (NEW_HOOK.encode(), 0o755)
    assert (_read(env, A), _mode(env, A)) == (NEW_A.encode(), 0o644)
    assert _read(env, B) is None
    # The record
    record = _record(env, txid)
    times = {name: record.pop(name) for name in ("created", "updated", "applied_at")}
    assert times["created"] == txn.txid_created(txid) < times["applied_at"] <= times["updated"]
    steps = record.pop("steps")
    assert record == {
        "format": 1,
        "txid": txid,
        "operation": "test-mixed",
        "argv": ["test-mixed", "--yes"],
        "tool_version": hostcli.json_base(env, "x", types.SimpleNamespace())["version"],
        "requested_by_uid": 1000,
        "from_source": False,
        "code_dir": env.code_dir,
        "state": "applied",
        "plan_digest": digest,
        "reboot_required": False,
        "change_ids": sorted(["dir:" + QEMU_D, "file:" + HOOK, "file:" + A, "file:" + B]),
        "failure": None,
        "rollback": None,
        "rolled_back_at": None,
        "abandoned_at": None,
    }
    assert [(step["index"], step["kind"], step["status"]) for step in steps] == [
        (0, "dir", "applied"),
        (1, "file", "applied"),
        (2, "file", "applied"),
        (3, "file", "applied"),
    ]
    assert steps[0]["created"] is True
    assert steps[1]["before"] == {"exists": False}
    assert steps[1]["backup"] is None
    assert steps[2]["marker"] == MARKER
    assert steps[2]["content_sha256"] == hashlib.sha256(NEW_A.encode()).hexdigest()
    assert steps[2]["before"]["sha256"] == hashlib.sha256(OLD_A.encode()).hexdigest()
    assert steps[2]["after"]["context"] == fakes.FakeRestorecon.policy_label(A)
    assert _read(env, txdir + "/" + steps[2]["backup"]) == OLD_A.encode()
    assert steps[3]["before"]["mode"] == 0o600
    assert steps[3]["after"] == {"exists": False}
    # Its files: only the summary is for everybody
    modes = {
        txn.STATE_DIR: 0o755,
        txn.TRANSACTIONS: 0o700,
        txn.JOURNAL: 0o644,
        txn.RUN_DIR: 0o755,
        txn.SETUP_LOCK: 0o600,
        txdir: 0o700,
        txdir + "/record.json": 0o600,
        txdir + "/backup": 0o700,
        txdir + "/backup/2-0.bin": 0o600,
        txdir + "/logs": 0o700,
        txdir + "/logs/apply.log": 0o600,
    }
    assert {path: _mode(env, path) for path in modes} == modes
    journal = json.loads(_read(env, txn.JOURNAL))
    assert journal == {"format": 1, "transactions": [txn.journal_entry(_record(env, txid))]}
    assert set(journal["transactions"][0]) == {
        "txid",
        "operation",
        "state",
        "created",
        "updated",
        "applied_at",
        "rolled_back_at",
        "abandoned_at",
        "reboot_required",
    }
    assert b"/etc" not in _read(env, txn.JOURNAL)
    assert (
        "$ /usr/bin/restorecon %s\nstatus 0, " % A in _read(env, txdir + "/logs/apply.log").decode()
    )
    _agree(env, txid, "applied")


def test_bluevm_txn_apply_result_json(hosts, ops):
    env = hosts()
    ops.plans["test-other"] = lambda env: _plan(
        "test-other",
        env,
        [txn.FileStep(OTHER, "image\n", 0o600)],
        reboot_required=True,
        record_fields={"from_source": True, "fallback": "rescue"},
    )
    obj = _json(env, *OTHER_CHANGE)
    txid = _only_txid(env)
    assert obj["exit"] == hostcli.EXIT_OK
    assert obj["result"] == {
        "state": "applied",
        "txid": txid,
        "messages": [
            "Applied as %s." % txid,
            "Undo: sudo bluevm-host rollback %s" % txid,
            "Restart required.",
        ],
        "manual_steps": [],
    }
    record = _record(env, txid)
    assert (record["from_source"], record["fallback"]) == (True, "rescue")
    assert record["reboot_required"] is True


def test_bluevm_txn_nothing_to_do(hosts, ops):
    # Also when the change disappears, or is found in effect, after the preview
    env = hosts()
    ops.plans["test-other"] = lambda env: txn.Plan("test-other")
    assert _run(env, *OTHER_CHANGE) == "Nothing to do.\n"
    assert fakes.txid_dirs(env.root) == []
    for second in (
        lambda env: txn.Plan("test-other"),
        lambda env: txn.Plan("test-other", _other(env).changes, satisfied=True),
    ):
        plans = [_other, second]
        ops.plans["test-other"] = lambda env, plans=plans: plans.pop(0)(env)
        assert _run(env, *OTHER_CHANGE).endswith("Nothing to do.\n")
        assert fakes.txid_dirs(env.root) == []


def test_bluevm_txn_apply_checks_the_class(hosts, ops):
    # An operation without its change ids in the registry cannot run: its
    # record could not be read again
    env = hosts()
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("dir:*",))
    start = fakes.tree_snapshot(env.root)
    _run(env, *OTHER_CHANGE, wanted=hostcli.EXIT_ERROR)
    ops.patch.delitem(txn.OPERATION_CHANGE_IDS, "test-other")
    _run(env, *OTHER_CHANGE, wanted=hostcli.EXIT_ERROR)
    assert fakes.tree_snapshot(env.root) == start


def _raise(error):
    def fail(*_args):
        raise error

    return fail


def _broken(plan, index, phase):
    """``plan`` with a step that fails before, in or after its work"""
    step = plan.steps[index]
    error = txn.StepFailed("It broke.")
    if phase == "verify":
        step.verify_applied = lambda env: ["It broke."]
    elif phase == "half":
        work = step.apply

        def apply(env, txdir):
            work(env, txdir)
            raise error

        step.apply = apply
    else:
        setattr(step, phase, _raise(error))
    return plan


@pytest.mark.parametrize("phase", ["snapshot", "apply", "half", "verify"])
@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_bluevm_txn_step_fails(hosts, ops, index, phase):
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _broken(_mixed(env), index, phase)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert out.endswith("The change failed: It broke.\nThe previous state was restored.\n")
    assert fakes.host_tree(env.root) == start
    txid = _only_txid(env)
    record = _record(env, txid)
    assert record["state"] == "failed-restored"
    assert record["failure"] == {"step": index, "error": "It broke.", "cancelled": False}
    # A snapshot changes nothing on the host, so there is nothing to undo
    last = "failed" if phase == "snapshot" else "undone"
    assert _statuses(env, txid) == ["undone"] * index + [last] + ["pending"] * (3 - index)
    assert record["applied_at"] is None
    _agree(env, txid, "failed-restored")
    # Nothing is left in the way of the next change
    ops.plans["test-mixed"] = _mixed
    _run(env, *MIXED)


@pytest.mark.parametrize("before", [0, 1])
@pytest.mark.parametrize("kind", ["mode", "symlink"])
def test_bluevm_txn_snapshot_refuses(hosts, ops, kind, before):
    # The directory was not safe before the command began. The step cannot
    # even look at its file, so there is nothing to undo, no manual step and
    # nothing in the way of the next change. A step before it is undone.
    env = hosts()
    if kind == "mode":
        _make_dir(env, QEMU_D, 0o775)
        reason = "its group can write to it."
    else:
        _make_dir(env, HOOKS + "/elsewhere", 0o755)
        os.symlink("elsewhere", _local(env, QEMU_D))
        reason = "it is a symlink or not a directory."
    start = fakes.host_tree(env.root)

    def plan(env):
        steps = [txn.FileStep(A, NEW_A, marker=MARKER), txn.FileStep(HOOK, NEW_HOOK, 0o755)]
        return _plan("test-mixed", env, steps[1 - before :])

    ops.plans["test-mixed"] = plan
    env.faults = fakes.FaultPlan(record=True)
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    writes = [each for each in env.faults.passed if (each["point"], each["path"]) == ("rename", A)]
    assert [each["phase"] for each in writes] == ["apply", "undo"] * before
    assert obj["result"]["messages"] == [
        "The change failed: %s is not safe to use: %s" % (QEMU_D, reason),
        "The previous state was restored.",
    ]
    assert obj["result"]["manual_steps"] == []
    assert fakes.host_tree(env.root) == start
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone"] * before + ["failed"]
    step = _record(env, txid)["steps"][-1]
    assert (step["untouched"], step["before"]) == (True, None)
    _agree(env, txid, "failed-restored")
    assert "%d. file %s: failed" % (before, HOOK) in _run(env, "history", txid).splitlines()
    assert "is already failed-restored" in _run(env, "rollback", txid, "--yes")
    _run(env, *OTHER_CHANGE)


def test_bluevm_txn_final_verification(hosts, ops):
    # T-19: a result that changes after its own check, before the last one
    env = hosts()
    start = fakes.host_tree(env.root)

    def plan(env):
        plan = _mixed(env)
        work = plan.steps[3].apply

        def apply(env, txdir):
            work(env, txdir)
            _put(env, HOOK, "#!/usr/bin/false\n# someone else\n", 0o755)

        plan.steps[3].apply = apply
        # The restore cannot remove what it did not write; with the file
        # back as it was, it can
        undo = plan.steps[1].undo

        def restore(env, txdir):
            _put(env, HOOK, NEW_HOOK, 0o755)
            undo(env, txdir)

        plan.steps[1].undo = restore
        return plan

    ops.plans["test-mixed"] = plan
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "%s does not have the expected content, mode and owner." % HOOK in out
    assert fakes.host_tree(env.root) == start
    # Section 5.5: a failure of the last verification counts for the last step
    assert _record(env, _only_txid(env))["failure"]["step"] == 3


######################
# Faults everywhere  #
######################


class _SignalPlan(fakes.FaultPlan):
    """A signal that arrives at exactly one recorded point, when the guard is active"""

    def __init__(self, point):
        super().__init__()
        self.key = point.key()

    def hit(self, point, path, env):
        super().hit(point, path, env)
        if (point, path, self._counts[(point, path)]) == self.key and env.signal_guard.active:
            env.cancel = "SIGTERM"


def _fault_plan(how, point):
    return _SignalPlan(point) if how == "signal" else fakes.FaultPlan().at(*point.arguments())


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("how", ["error", "signal"])
def test_bluevm_txn_apply_faults(hosts, how):
    # A failure or a signal at every single point of the command: either the
    # change is made, or the host is back at the start and the record says so
    points = fakes.crash_points(hosts, MIXED)
    if how == "signal":
        # It only counts between which two safe points the signal comes
        places = {(p.window, p.phase, p.step, p.point, p.path == A): p for p in points}
        points = [point for point in points if point in places.values()]
    env = hosts()
    start = fakes.host_tree(env.root)
    _run(env, *MIXED)
    done = fakes.host_tree(env.root)
    descriptors = os.listdir("/proc/self/fd")
    codes = {}
    for point in points:
        env = hosts()
        env.faults = _fault_plan(how, point)
        env.faults.signals = env.signal_guard
        code, out, _err = fakes.run_cli(env, MIXED)
        codes.setdefault(code, []).append(point)
        # One that stays open could keep the setup lock
        assert os.listdir("/proc/self/fd") == descriptors, point
        txids = fakes.txid_dirs(env.root)
        state = fakes.record_state(env.root, txids[0]) if txids else None
        if code == hostcli.EXIT_OK:
            assert (fakes.host_tree(env.root) == done, state) == (True, "applied"), point
        else:
            assert fakes.host_tree(env.root) == start, point
            assert state in (None, "failed-restored"), point
            # Also when only the write of "applied" failed
            assert not state or _record(env, txids[0])["applied_at"] is None, point
        if how == "signal" and code != hostcli.EXIT_OK:
            assert "Cancelled by SIGTERM; the previous state was restored." in out, point
        # Whatever happened, the next change finds nothing in its way, and
        # the journal knows what happened
        env.faults = None
        entries = _reconcile(env)
        assert txn.blocking_refusals(entries, ["file:" + A], overlapping_only=False) == []
        wanted = {txids[0]: state or "interrupted"} if txids else {}
        assert fakes.journal_states(env) == wanted, point
        shutil.rmtree(env.root)
    record = "/" + txn.RECORD_NAME
    if how == "error":
        assert set(codes) == {
            hostcli.EXIT_OK,
            hostcli.EXIT_ERROR,
            hostcli.EXIT_FAILED_RESTORED,
        }
        # Exit 1 only before a record can exist, and exit 0 only for the
        # bookkeeping after the "applied" record
        assert {point.window for point in codes[hostcli.EXIT_ERROR]} == {"pre-txid", "none"}
        assert not [p for p in codes[hostcli.EXIT_ERROR] if p.phase is not None]
        for point in codes[hostcli.EXIT_OK]:
            assert (point.window, point.path.endswith(record)) == ("closed", False), point
    else:
        assert set(codes) == {hostcli.EXIT_OK, hostcli.EXIT_FAILED_RESTORED}
        # Too early for the guard, or in the last verification and later
        for point in codes[hostcli.EXIT_OK]:
            assert point.window == "pre-txid" or point.step == 3 or point.step is None, point
        for window in ("pre-txid", "none", "open"):
            assert [p for p in codes[hostcli.EXIT_FAILED_RESTORED] if p.window == window], window


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_faults(hosts):
    # A failure at every point of a rollback: nothing is undone, or the
    # record stays open and the same command finishes the job
    matrix = fakes.CrashMatrix(hosts, MIXED, OTHER_CHANGE)
    done = fakes.host_tree(matrix.make_applied().root)
    codes = set()
    for point in matrix.points("rollback"):
        env = matrix.make_applied()
        env.faults = fakes.FaultPlan().at(*point.arguments())
        code, out, _err = fakes.run_cli(env, matrix.undo)
        codes.add(code)
        state = fakes.record_state(env.root, matrix.txid)
        env.faults = None
        if code == hostcli.EXIT_OK:
            assert state == "rolled-back", point
        elif code == hostcli.EXIT_ERROR:
            assert (state, fakes.host_tree(env.root) == done) == ("applied", True), point
        else:
            assert code == hostcli.EXIT_RESTORE_INCOMPLETE, point
            assert state in ("rolling-back", "rollback-failed"), point
            assert out.endswith("  sudo bluevm-host rollback %s\n" % matrix.txid), point
        out = _run(env, *matrix.undo)
        assert ("Nothing to do" in out) == (code == hostcli.EXIT_OK), point
        assert fakes.host_tree(env.root) == matrix.start, point
        assert fakes.record_state(env.root, matrix.txid) == "rolled-back", point
        assert fakes.journal_states(env) == {matrix.txid: "rolled-back"}, point
        shutil.rmtree(env.root)
    assert codes == {hostcli.EXIT_OK, hostcli.EXIT_ERROR, hostcli.EXIT_RESTORE_INCOMPLETE}


#################
# Undo failures #
#################


def _by_hand(env, commands):
    """Do what the printed commands say, on the fake root"""
    for command in commands:
        for part in command.split(" && "):
            words = shlex.split(part)
            assert words.pop(0) == "sudo"
            if words[:2] == ["install", "-d"]:
                os.makedirs(_local(env, words[4]), exist_ok=True)
                os.chmod(_local(env, words[4]), int(words[3], 8))
            elif words[0] == "install":
                assert (words[1], words[2], words[4], words[6]) == ("-T", "-m", "-o", "-g")
                assert (words[5], words[7]) == (str(os.getuid()), str(os.getgid()))
                backup, path = _local(env, words[8]), _local(env, words[9])
                # Like the tool, which then fails when a directory is there
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
                shutil.copyfile(backup, path)
                os.chmod(path, int(words[3], 8))
            elif words[:2] == ["rm", "-r"]:
                shutil.rmtree(_local(env, words[2]))
            elif words[0] == "rm":
                assert words[1] == "-f"
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(_local(env, words[2]))
            elif words[0] == "rmdir":
                os.rmdir(_local(env, words[1]))
            elif words[0] == "chmod":
                os.chmod(_local(env, words[2]), int(words[1], 8))
            else:
                assert words[0] == "restorecon" or words[:2] == ["chown", "root:root"]


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_bluevm_txn_undo_fails(hosts, ops, index):
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _broken(_mixed(env), 3, "half")
    env.faults.at("undo:%d:undo" % index)
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    txid = _only_txid(env)
    assert obj["result"]["state"] == "restore-failed"
    messages = obj["result"]["messages"]
    assert messages[0] == "The change failed: It broke."
    assert "The previous state was not restored completely:" in messages
    assert messages[-1] == "Finish with these commands:"
    # Without the undo of the file in it, a directory cannot go either
    kept = "The directory %s is not empty; it was left in place." % QEMU_D
    assert (kept in messages) == (index == 1)
    # The other steps are undone all the same
    wanted = ["undone"] * 4
    wanted[index] = "undo-failed"
    assert _statuses(env, txid) == wanted
    assert fakes.host_tree(env.root) != start
    _agree(env, txid, "restore-failed")
    commands = obj["result"]["manual_steps"]
    assert commands[-1] == "sudo bluevm-host rollback " + txid
    assert _refused_by(env, "open-transaction", txid, *OTHER_CHANGE)
    # The rollback resumes, whether or not somebody did the manual steps
    copied = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(env.root)), "root")
    shutil.copytree(env.root, copied, symlinks=True)
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")
    other = fakes.make_env(copied, root=copied, clock=env.clock)
    _by_hand(other, commands[:-1])
    assert fakes.host_tree(copied) == start
    out = _run(other, "rollback", txid, "--yes")
    assert out.count("Already undone: ") == 4
    assert fakes.host_tree(copied) == start
    _agree(other, txid, "rolled-back")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_undo_frees_space_first(hosts):
    # A partial copy that a crash left may be what fills the filesystem
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    temp = "/etc/modprobe.d/.bluevm-bluevm-vfio.conf.0123abcd.tmp"
    _put(env, temp, "half of it")
    env.faults = fakes.FaultPlan(record=True)
    _run(env, "rollback", txid, "--yes")
    changed = [
        item["path"]
        for item in env.faults.passed
        if (item["phase"], item["point"]) == ("undo", "open-parent")
    ]
    assert changed.index(temp) < changed.index(A)
    assert fakes.host_tree(env.root) == start


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_undo_progress(hosts):
    # What a crash leaves tells how far the undo came
    txid = _apply(hosts(), *MIXED)
    for point, wanted in (
        ("undo:3:undo", ["applied", "applied", "applied", "undoing"]),
        ("undo:1:undo", ["applied", "undoing", "undone", "undone"]),
        ("undo:0:verify", ["undone"] * 4),
    ):
        env = hosts()
        assert _apply(env, *MIXED) == txid
        env = _crash(env, ["rollback", txid, "--yes"], point)
        assert _statuses(env, txid) == wanted
        assert _record(env, txid)["state"] == "rolling-back"


def test_bluevm_txn_undo_verification_fails(hosts, ops):
    # An undo that says it worked is checked, and the record stays open
    env = hosts()

    def plan(env):
        plan = _broken(_mixed(env), 3, "half")
        plan.steps[2].undo = lambda env, txdir: None
        return plan

    ops.plans["test-mixed"] = plan
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert "%s is not back in its earlier state." % A in obj["result"]["messages"]
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone", "undone", "undo-failed", "undone"]
    _run(env, "rollback", txid, "--yes")
    assert _read(env, A) == OLD_A.encode()


def test_bluevm_txn_full_disk(hosts, ops, monkeypatch):
    # Bookkeeping that cannot be written never stops the undo. ENOSPC from
    # step 2 on: the host is back at the start, the record stays open.
    write = getattr(txn.TxStore, "_write_record")
    full = []

    def write_record(store, record):
        if full:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write(store, record)

    monkeypatch.setattr(txn.TxStore, "_write_record", write_record)
    env = hosts()
    start = fakes.host_tree(env.root)

    def plan(env):
        plan = _mixed(env)
        work = plan.steps[2].apply

        def apply(env, txdir):
            work(env, txdir)
            full.append(True)

        plan.steps[2].apply = apply
        return plan

    ops.plans["test-mixed"] = plan
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    txid = _only_txid(env)
    assert obj["result"]["messages"] == [
        "The change failed: [Errno 28] No space left on device",
        "The previous state was restored, but the record of %s could not be closed." % txid,
        "Finish with these commands:",
    ]
    assert obj["result"]["manual_steps"] == ["sudo bluevm-host rollback " + txid]
    assert obj["result"]["state"] == "applying"
    assert fakes.host_tree(env.root) == start
    full.clear()
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


def test_bluevm_txn_full_disk_before_the_record(hosts, ops, monkeypatch):
    # No record at all: nothing was changed, and the directory stays empty,
    # so it does not count as an invalid record
    env = hosts()
    start = fakes.host_tree(env.root)
    full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def plan(env):
        # A command under the lock, which goes into the log
        assert env.labeler.check(A)
        return _mixed(env)

    ops.plans["test-mixed"] = plan
    with monkeypatch.context() as patch:
        patch.setattr(txn.TxStore, "_write_record", _raise(full))
        obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    txid = _only_txid(env)
    assert obj["result"]["state"] == "interrupted"
    assert os.listdir(_local(env, txn.TxStore.txdir(txid))) == []
    assert fakes.host_tree(env.root) == start
    _run(env, *MIXED)
    assert fakes.journal_states(env)[txid] == "interrupted"
    assert txid not in fakes.txid_dirs(env.root)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_journal_unwritable(hosts):
    # open_record() fails at the journal, so no step has started. Wherever
    # the run crashes after that, no open record is left, which the journal
    # would not list.
    env = hosts()
    start = fakes.host_tree(env.root)
    env.faults = fakes.FaultPlan(record=True).at("rename", path=txn.JOURNAL)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert out.endswith("The previous state was restored.\n")
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["pending"] * 4
    failure = _record(env, txid)["failure"]
    assert (failure["step"], failure["cancelled"]) == (None, False)
    _agree(env, txid, "failed-restored")
    places = [(item["point"], item["path"], item["nth"]) for item in env.faults.passed]
    later = places[places.index(("rename", txn.JOURNAL, 1)) + 1 :]
    assert ("rename", _record_path(txid), 1) in later
    for point, path, nth in later:
        env = hosts()
        # The crash first: a fault that fires hides its point from the next one
        env.faults = fakes.FaultPlan().at(point, nth, glob.escape(path), crash=True)
        env.faults.at("rename", path=txn.JOURNAL)
        fakes.run_cli(env, MIXED, expect_crash=True)
        env = _moved(env.faults.frozen)
        assert fakes.record_state(env.root, txid) in (None, "failed-restored")
        assert fakes.host_tree(env.root) == start
        _run(env, *MIXED)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_record_unwritable(hosts, monkeypatch):
    # Without the "rolling-back" record no step is undone; without the
    # "rolled-back" one the record stays open and the command can be repeated
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    done = fakes.host_tree(env.root)
    undo = ["rollback", txid, "--yes"]
    full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    with monkeypatch.context() as patch:
        patch.setattr(txn.TxStore, "_write_record", _raise(full))
        _run(env, *undo, wanted=hostcli.EXIT_ERROR)
    assert fakes.host_tree(env.root) == done
    _agree(env, txid, "applied")
    write = getattr(txn.TxStore, "_write_record")

    def only_open(store, record):
        if record["state"] != "rolling-back" or record["steps"][0]["status"] == "undone":
            raise full
        write(store, record)

    with monkeypatch.context() as patch:
        patch.setattr(txn.TxStore, "_write_record", only_open)
        out = _run(env, *undo, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert "but the record of %s could not be closed." % txid in out
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolling-back")
    _run(env, *undo)
    _agree(env, txid, "rolled-back")


################
# Crash matrix #
################


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("run", fakes.CrashMatrix.RUNS)
def test_bluevm_txn_crash_matrix(hosts, run):
    # Every point of the command, of its restore and of its rollback
    matrix = fakes.CrashMatrix(hosts, ["test-mixed", "--yes"], ["test-other", "--yes"])
    points = matrix.points(run)
    windows = {point.window for point in points}
    assert (
        windows
        == {
            "apply": {"pre-txid", "none", "open", "closed"},
            "restore": {"open", "closed"},
            "rollback": {"open", "closed"},
        }[run]
    )
    for point in points:
        matrix.check(run, point)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_crash_points(hosts):
    # T-NF-05: every point of a run, each with the window that the files on
    # disk tell. The matrix rests on this list, so compare it with a plain
    # recording, and the points of one record write with what they must be.
    points = fakes.crash_points(hosts, MIXED)
    env = hosts()
    env.faults = fakes.FaultPlan(record=True)
    _run(env, *MIXED)
    passed = [(item["point"], item["path"], item["nth"]) for item in env.faults.passed]
    assert [point.key() for point in points] == passed
    assert len(set(passed)) == len(passed)
    names = {point.point for point in points}
    assert names >= {
        "open-parent",
        "st-dev",
        "create-temp",
        "write",
        "fsync",
        "chown",
        "chmod",
        "rename",
        "fsync-dir",
        "label",
        "verify",
        "runner:before",
        "runner:after",
    }
    order = ["pre-txid", "none", "open", "closed"]
    windows = [order.index(point.window) for point in points]
    assert windows == sorted(windows)
    assert set(windows) == {0, 1, 2, 3}
    # Before the directory of the run there is no step and no phase
    for point in points:
        if point.window == "pre-txid":
            assert (point.step, point.phase) == (None, None)
    assert {point.step for point in points if point.window == "open"} == {None, 0, 1, 2, 3}

    matrix = fakes.CrashMatrix(hosts, MIXED, OTHER_CHANGE)
    undo = matrix.points("rollback")
    record = _record_path(matrix.txid)
    writes = [point for point in undo if point.path == record]
    starts = [index for index, point in enumerate(writes) if point.point == "open-parent"]
    first, last = writes[: starts[1]], writes[starts[-1] :]
    # transition() sets the state in memory first; the disk decides
    renamed = [point.point for point in first].index("rename")
    assert {point.window for point in first[: renamed + 1]} == {"closed"}
    assert {point.window for point in first[renamed + 1 :]} == {"open"}
    renamed = [point.point for point in last].index("rename")
    assert {point.window for point in last[: renamed + 1]} == {"open"}
    assert {point.window for point in last[renamed + 1 :]} == {"closed"}
    assert {point.point for point in undo if point.point.startswith("undo:")} == {
        "undo:%d:%s" % (index, name) for index in range(4) for name in ("undo", "undone", "verify")
    }

    restore = matrix.points("restore")
    [failure] = {point.failure for point in restore}
    steps = [point for point in points if point.phase == "apply" and point.step is not None]
    assert failure.key() == [point for point in steps if point.step == 3][-1].key()
    assert {point.window for point in restore} == {"open", "closed"}
    assert {point.phase for point in restore} == {"apply", "undo"}
    # Only what comes after the failure: the first is the "restoring" write
    assert restore[0].path == record
    assert restore[0].window == "open"
    assert {point.point for point in restore} >= {"undo:3:undo", "undo:0:verify"}


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_crash_point_faults(hosts):
    # A CrashPoint crashes a run at exactly that point, "*" in a path or not
    point = fakes.CrashPoint(
        {"point": "runner:before", "path": "a [b]*", "nth": 2, "active_step": None, "phase": None},
        "open",
    )
    assert point.arguments() == ("runner:before", 2, "a [[]b][*]")
    faults = point.faults().faults
    assert [(fault["nth"], fault["crash"]) for fault in faults] == [(2, True)]
    points = fakes.crash_points(hosts, MIXED)
    for point in points[:: len(points) // 7]:
        env = hosts()
        env.faults = point.faults()
        env.faults.record = True
        fakes.run_cli(env, MIXED, expect_crash=True)
        passed = env.faults.passed[-1]
        assert (passed["point"], passed["path"], passed["nth"]) == point.key()


################
# Partial undo #
################


def _two_files(env):
    steps = [
        txn.FileStep(A, NEW_A, marker=MARKER),
        txn.FileStep(B, NEW_B, 0o600, marker=MARKER),
    ]
    return _plan("test-mixed", env, steps)


def test_bluevm_txn_half_undone(hosts, ops):
    # T-NF-05: one file already back, the other not. That is no drift, only
    # a third state is.
    ops.plans["test-mixed"] = _two_files
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    undo = ["rollback", txid]
    env = _crash(env, undo + ["--yes"], "undo:0:undo")
    assert (_read(env, A), _read(env, B)) == (NEW_A.encode(), OLD_B.encode())
    obj = _json(env, *undo, "--dry-run")
    changes = [(item["id"], item["action"], item["params"]) for item in obj["plan"]["changes"]]
    assert changes[0] == ("file:" + B, "ensure", {"undo": "done"})
    assert changes[1][:2] == ("file:" + A, "update")
    assert [item["summary"] for item in obj["plan"]["changes"]] == [
        "Already undone: " + B,
        "Restore %s from the backup taken on 2026-12-21" % A,
    ]
    make = _copies(env)
    for path in (A, B):
        for content, mode in ((MARKER + "\nedited\n", 0o644), (None, None), (OLD_A, 0o640)):
            other = make()
            if content is None:
                os.unlink(_local(other, path))
            else:
                _put(other, path, content, mode)
            [(code, message, advice)] = _refusals(other, *undo, "--yes")
            assert (code, message) == (
                "drift",
                "%s was changed after bluevm-host changed it." % path,
            )
            assert "bluevm-host rollback %s --abandon" % txid in advice
    env = make()
    _run(env, *undo, "--yes")
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_directory_crash(hosts):
    # T-NF-05: between make_dir() and the "applied" save only "before" tells
    # that the directory is ours
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, MIXED, "runner:before", path="*restorecon " + QEMU_D)
    txid = _only_txid(env)
    [step] = _record(env, txid)["steps"][:1]
    assert (step["status"], step["created"], step["before"]) == (
        "applying",
        None,
        {"exists": False},
    )
    assert os.path.isdir(_local(env, QEMU_D))
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_directory_of_others(hosts, ops):
    # "created" is false: someone else made it after the snapshot
    env = hosts()

    def plan(env):
        plan = _mixed(env)
        work = plan.steps[0].apply

        def apply(env, txdir):
            os.mkdir(_local(env, QEMU_D))
            os.chmod(_local(env, QEMU_D), 0o755)
            work(env, txdir)

        plan.steps[0].apply = apply
        return plan

    ops.plans["test-mixed"] = plan
    txid = _apply(env, *MIXED)
    assert _record(env, txid)["steps"][0]["created"] is False
    obj = _json(env, "rollback", txid, "--dry-run")
    assert obj["plan"]["changes"][-1]["summary"] == (
        "Keep the directory %s (another program made it)" % QEMU_D
    )
    assert obj["plan"]["changes"][-1]["params"] == {"undo": "keep"}
    _run(env, "rollback", txid, "--yes")
    assert os.path.isdir(_local(env, QEMU_D))
    assert _read(env, HOOK) is None
    # The same in a restore, where the record on disk does not know it yet
    os.rmdir(_local(env, QEMU_D))
    ops.plans["test-mixed"] = lambda env: _broken(plan(env), 1, "apply")
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert os.path.isdir(_local(env, QEMU_D))


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_directory_in_use(hosts):
    # A directory of ours that somebody uses now stays, and the result says so
    env = hosts()
    txid = _apply(env, *MIXED)
    _put(env, QEMU_D + "/their-hook", "x\n", 0o755)
    out = _run(env, "rollback", txid, "--yes")
    assert "The directory %s is not empty; it was left in place." % QEMU_D in out
    assert _read(env, QEMU_D + "/their-hook") == b"x\n"
    assert _read(env, HOOK) is None
    _agree(env, txid, "rolled-back")


def test_bluevm_txn_directory_removal(hosts, ops):
    # DirStep(remove=True), which the removal of the hooks needs
    def plan(env):
        return _plan("test-mixed", env, [txn.DirStep(QEMU_D, remove=True)])

    ops.plans["test-mixed"] = plan
    env = hosts()
    os.mkdir(_local(env, QEMU_D))
    os.chmod(_local(env, QEMU_D), 0o750)
    start = fakes.host_tree(env.root)
    make = _copies(env)
    txid = _apply(env, *MIXED)
    assert not os.path.exists(_local(env, QEMU_D))
    changes = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"]
    assert (changes[0]["action"], changes[0]["params"]) == ("create", {"mode": 0o750})
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    # An empty one that somebody has made since gets the earlier mode
    env = make()
    txid = _apply(env, *MIXED)
    _make_dir(env, QEMU_D, 0o700)
    assert _dir_change(env, txid) == ("create", {"mode": 0o750})
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    # Nobody can tell what is in one that is not safe: refused, no error
    env = make()
    txid = _apply(env, *MIXED)
    _make_dir(env, QEMU_D, 0o775)
    for option in ("--dry-run", "--yes"):
        [(code, message, _advice)] = _refusals(env, "rollback", txid, option)
        text = "%s is not safe to use: its group can write to it." % QEMU_D
        assert (code, message) == ("drift", text)
    # In use: left alone, and there is nothing to undo
    env = make()
    _put(env, QEMU_D + "/their-hook", "x\n", 0o755)
    start = fakes.host_tree(env.root)
    out = _run(env, *MIXED)
    assert "The directory %s is not empty; it was left in place." % QEMU_D in out
    assert fakes.host_tree(env.root) == start
    # From then on its mode is the business of others, also one that is not safe
    os.chmod(_local(env, QEMU_D), 0o775)
    start = fakes.host_tree(env.root)
    [txid] = fakes.txid_dirs(env.root)
    assert "Already undone: " + QEMU_D in _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    # Every point at the directory; test_bluevm_txn_crash_matrix has the
    # ones of the bookkeeping
    matrix = fakes.CrashMatrix(make, MIXED, OTHER_CHANGE)
    for run in fakes.CrashMatrix.RUNS:
        points = [point for point in matrix.points(run) if QEMU_D in (point.path or "")]
        assert points
        for point in points:
            matrix.check(run, point)


def _hook_removed(env):
    """The plan that removes the hook and then its directory"""
    steps = [txn.FileStep(HOOK, remove=True), txn.DirStep(QEMU_D, remove=True)]
    return _plan("test-mixed", env, steps)


def _dir_change(env, txid):
    """(action, params) of QEMU_D in the preview of the rollback"""
    changes = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"]
    [change] = [change for change in changes if change["target"] == QEMU_D]
    return change["action"], change["params"]


@pytest.mark.parametrize("point", ["chown", "chmod", "fsync-dir", "label"])
def test_bluevm_txn_directory_half_made(hosts, ops, point):
    # The undo of a removal fails inside make_dir(), and the undo of the next
    # step puts the hook into what is there. Neither the next rollback nor
    # the commands take that for a directory of somebody else.
    ops.plans["test-mixed"] = _hook_removed
    env = hosts()
    os.mkdir(_local(env, QEMU_D))
    os.chmod(_local(env, QEMU_D), 0o755)
    _put(env, HOOK, NEW_HOOK, 0o755)
    for path in (HOOK, QEMU_D):
        fakes.FakeRestorecon(env)(["restorecon", path], None)
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    env.faults.at(point, path=QEMU_D)
    obj = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert _read(env, HOOK) == NEW_HOOK.encode()
    half_made = point in ("chown", "chmod")
    assert _mode(env, QEMU_D) == (0o700 if half_made else 0o755)
    assert _record(env, txid)["steps"][1]["half_made"] is True
    problem = "%s is not back in its earlier state." % QEMU_D
    assert (problem in obj["result"]["messages"]) is half_made
    commands = obj["result"]["manual_steps"]
    make = _copies(env)
    changes = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"]
    assert (changes[0]["target"], changes[0]["action"]) == (
        QEMU_D,
        "create" if half_made else "ensure",
    )
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    assert env.labeler.check(QEMU_D)
    assert "half_made" not in _record(env, txid)["steps"][1]
    _agree(env, txid, "rolled-back")
    env = make()
    _by_hand(env, commands[:-1])
    assert fakes.host_tree(env.root) == start
    _run(env, "rollback", txid, "--yes")
    # Somebody else's, with files in it: it stays as it is
    env = make()
    os.chmod(_local(env, QEMU_D), 0o711)
    _run(env, "rollback", txid, "--yes")
    assert _mode(env, QEMU_D) == 0o711


@pytest.mark.parametrize("point", ["chown", "chmod"])
@pytest.mark.parametrize("kept", [False, True])
def test_bluevm_txn_directory_half_made_by_a_crash(hosts, ops, kept, point):
    # The record says so before the undo makes it. Nothing else could, once
    # another program has put a file into it.
    ops.plans["test-mixed"] = _hook_removed
    their_hook = QEMU_D + "/their-hook"
    env = hosts()
    _make_dir(env, QEMU_D, 0o755)
    _put(env, HOOK, NEW_HOOK, 0o755)
    if kept:
        _put(env, their_hook, "x\n", 0o755)
    txid = _apply(env, *MIXED)
    if kept:
        # Not by bluevm-host, which left it in place
        shutil.rmtree(_local(env, QEMU_D))
    env = _crash(env, ["rollback", txid, "--yes"], point, path=QEMU_D)
    assert _mode(env, QEMU_D) == 0o700
    _put(env, their_hook, "x\n", 0o755)
    assert _dir_change(env, txid) == ("create", {"mode": 0o755})
    _run(env, "rollback", txid, "--yes")
    assert _mode(env, QEMU_D) == 0o755
    assert _read(env, HOOK) == NEW_HOOK.encode()
    assert "half_made" not in _record(env, txid)["steps"][1]


def test_bluevm_txn_directory_half_made_unsaved(hosts, ops, monkeypatch):
    # On a full disk the record cannot say so. Like every other bookkeeping
    # that fails, this does not stop the undo.
    ops.plans["test-mixed"] = _hook_removed
    env = hosts()
    _make_dir(env, QEMU_D, 0o755)
    _put(env, HOOK, NEW_HOOK, 0o755)
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    write = getattr(txn.TxStore, "_write_record")

    def only_first(store, record):
        if {step["status"] for step in record["steps"]} != {"applied"}:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write(store, record)

    argv = ["rollback", txid, "--yes"]
    with monkeypatch.context() as patch:
        patch.setattr(txn.TxStore, "_write_record", only_first)
        out = _run(env, *argv, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert "but the record of %s could not be closed." % txid in out
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolling-back")
    _run(env, *argv)
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


@pytest.mark.parametrize("kind", ["kept", "kept and empty", "new", "undone"])
def test_bluevm_txn_directory_closed_by_others(hosts, ops, kind):
    # Somebody gives the directory the mode 0700: the one that stayed because
    # of another hook, a new one, or the one that an undo has made again. It
    # looks like one that is half made, but no undo opens it, also not one
    # that runs again after a failure or a crash.
    ops.plans["test-mixed"] = _hook_removed
    their_hook = QEMU_D + "/their-hook"
    env = hosts()
    _make_dir(env, QEMU_D, 0o755)
    _put(env, HOOK, NEW_HOOK, 0o755)
    hook = fakes.host_tree(env.root)[HOOK]
    if kind.startswith("kept"):
        _put(env, their_hook, "x\n", 0o755)
    txid = _apply(env, *MIXED)
    assert os.path.isdir(_local(env, QEMU_D)) is kind.startswith("kept")
    if kind == "new":
        _make_dir(env, QEMU_D, 0o755)
    elif kind == "undone":
        env.faults.at("undo:0:undo")
        _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
        assert _mode(env, QEMU_D) == 0o755
    if kind == "kept and empty":
        os.unlink(_local(env, their_hook))
    else:
        _put(env, their_hook, "x\n", 0o755)
    os.chmod(_local(env, QEMU_D), 0o700)
    # Only the hook comes back
    wanted = dict(fakes.host_tree(env.root), **{HOOK: hook})
    make = _copies(env)
    argv = ["rollback", txid, "--yes"]
    for stop in ("never", "failure", "crash"):
        env = make()
        if stop == "failure":
            env.faults.at("undo:0:undo")
            _run(env, *argv, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
        elif stop == "crash":
            env = _crash(env, argv, "undo:1:undo")
        assert _dir_change(env, txid) == ("ensure", {"undo": "done"}), stop
        _details, commands = _abandon_details(env, txid)
        assert not [command for command in commands if "install -d" in command], stop
        env.faults = None
        out = _run(env, *argv)
        assert "Already undone: %s\n" % QEMU_D in out, stop
        assert fakes.host_tree(env.root) == wanted, stop
        _agree(env, txid, "rolled-back")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_label_after_crash(hosts):
    # An undo that crashed between its write and its restorecon left the
    # earlier bytes with a wrong label; the next rollback corrects that
    env = hosts()
    fakes.FakeRestorecon(env)(["restorecon", A], None)
    fakes.FakeRestorecon(env)(["restorecon", B], None)
    txid = _apply(env, *MIXED)
    env = _crash(env, ["rollback", txid, "--yes"], "runner:before", path="*/restorecon " + A)
    assert _read(env, A) == OLD_A.encode()
    fakes.FakeRestorecon.mislabel(env, A)
    assert not env.labeler.check(A)
    _run(env, "rollback", txid, "--yes")
    assert env.labeler.check(A)
    assert env.labeler.context(A) == fakes.FakeRestorecon.policy_label(A)


def test_bluevm_txn_label_of_an_untouched_file(hosts, ops):
    # Somebody gave the file a label of his own. A change that never came as
    # far as writing it gives it no other one.
    env = hosts()
    fakes.FakeRestorecon.mislabel(env, A)
    ops.plans["test-mixed"] = lambda env: _at_step(
        _mixed(env), 2, "apply", _raise(RuntimeError("It broke."))
    )
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert env.labeler.context(A) == fakes.FakeRestorecon.WRONG
    # After a rollback it has the label of the policy, as after the change
    ops.plans["test-mixed"] = _mixed
    txid = _apply(env, *MIXED)
    _run(env, "rollback", txid, "--yes")
    assert env.labeler.context(A) == fakes.FakeRestorecon.policy_label(A)


###################
# Random commands #
###################


class _Storm(fakes.FaultPlan):
    """``faults``: {n: "error", "signal" or "crash"} at the nth point of a command, whichever"""

    def __init__(self, faults):
        super().__init__()
        self.left = dict(faults)
        self.count = 0

    def hit(self, point, path, env):
        self.count += 1
        how = self.left.pop(self.count, None)
        if how == "signal" and env.signal_guard.active:
            env.cancel = "SIGTERM"
        elif how == "crash":
            self.frozen = fakes.freeze(env)
            raise fakes.SimulatedCrash(point)
        elif how == "error":
            raise fakes.FaultInjected(point)


def _random_plan(seed):
    """Some of the steps of _mixed() and their opposites, as far as the host allows"""

    def plan(env):
        rng = random.Random(seed)
        steps = []
        there = os.path.isdir(_local(env, QEMU_D))
        if not there and rng.random() < 0.6:
            steps.append(txn.DirStep(QEMU_D))
            there = True
        for path in (A, B, HOOK) if there else (A, B):
            if rng.random() < 0.5:
                content = "%s\n%s\n" % (MARKER, rng.random())
                steps.append(txn.FileStep(path, content, rng.choice([0o600, 0o755]), MARKER))
            elif _read(env, path) is not None and rng.random() < 0.5:
                steps.append(txn.FileStep(path, remove=True, marker=MARKER))
                if path == HOOK:
                    steps.append(txn.DirStep(QEMU_D, remove=True))
        return _plan("test-mixed", env, steps)

    return plan


class _RandomHost:
    """A host with random commands, in each of which up to three things go wrong"""

    def __init__(self, env, ops, seed):
        self.env = env
        self.ops = ops
        self.rng = random.Random(seed)
        # (txid, the tree before it) of everything to undo, the newest last
        self.changes = []

    def _run(self, argv, calm):
        rng = self.rng
        faults = {}
        for _each in range(0 if calm else rng.randrange(4)):
            place = rng.randint(1, rng.choice([15, 60, 200]))
            faults[place] = rng.choice(["error", "signal", "crash"])
        self.env.faults = plan = _Storm(faults)
        try:
            code, _out, _err = fakes.run_cli(self.env, argv)
        except fakes.SimulatedCrash:
            code = fakes.CRASHED
            shutil.rmtree(self.env.root)
            self.env = _moved(plan.frozen)
        self.env.faults = None
        return code

    def change(self, name, calm=False):
        self.ops.plans["test-mixed"] = _random_plan(self.rng.random())
        before = fakes.host_tree(self.env.root)
        known = fakes.txid_dirs(self.env.root)
        code = self._run([name, "--yes"], calm)
        new = [txid for txid in fakes.txid_dirs(self.env.root) if txid not in known]
        state = fakes.record_state(self.env.root, new[0]) if new else None
        if state in txn.OPEN_STATES + ("applied",):
            self.changes.append((new[0], before))
        else:
            assert fakes.host_tree(self.env.root) == before
        states = {
            hostcli.EXIT_OK: (None, "applied"),
            hostcli.EXIT_ERROR: (None,),
            hostcli.EXIT_FAILED_RESTORED: (None, "failed-restored"),
            hostcli.EXIT_RESTORE_INCOMPLETE: txn.OPEN_STATES + ("applied",),
            hostcli.EXIT_REFUSED: (None,),
            fakes.CRASHED: (None, "failed-restored", "applied") + txn.OPEN_STATES,
        }
        assert state in states[code]

    def undo(self, calm=False):
        txid, before = self.changes[-1]
        was = fakes.record_state(self.env.root, txid)
        listed = fakes.journal_states(self.env).get(txid)
        now = fakes.host_tree(self.env.root)
        code = self._run(["rollback", txid, "--yes"], calm)
        state = fakes.record_state(self.env.root, txid)
        if code == hostcli.EXIT_FAILED_RESTORED:
            # A signal came before the undo began
            assert (state, fakes.host_tree(self.env.root)) == (was, now)
        elif state == "rolled-back":
            assert code in (hostcli.EXIT_OK, fakes.CRASHED)
            assert fakes.host_tree(self.env.root) == before
            self.changes.pop()
        elif state == "applied":
            # After a crash between the two writes the journal is one state
            # behind, and the first rollback only corrects it (S10-02)
            corrected = (hostcli.EXIT_PLAN_CHANGED,) if listed in txn.OPEN_STATES else ()
            assert code in (hostcli.EXIT_ERROR, fakes.CRASHED, *corrected)
            assert fakes.host_tree(self.env.root) == now
        else:
            assert state in txn.OPEN_STATES
            wanted = (hostcli.EXIT_ERROR, hostcli.EXIT_RESTORE_INCOMPLETE, fakes.CRASHED)
            assert code in wanted

    def is_open(self):
        """True when the last change is unfinished, so that it blocks all others"""
        states = [fakes.record_state(self.env.root, txid) for txid, _before in self.changes]
        return bool(states) and states[-1] in txn.OPEN_STATES


# In 13 and 24 a signal cancels a rollback before it begins. In 239 one fails
# and crashes while it makes a removed directory again.
@pytest.mark.parametrize("seed", [*range(14), 24, 239])
def test_bluevm_txn_random_commands(hosts, ops, seed):
    # Every matrix crashes once. Here things go wrong again and again, also
    # in the undo of what went wrong. Whatever happens, the host is at one
    # of the two ends of a transaction or its record is open, and in the
    # end everything can be undone.
    if seed % 3:
        host = _RandomHost(hosts(), ops, seed)
        names = ("test-mixed", "test-mixed", "test-other")
    else:
        ops.images()
        host = _RandomHost(hosts(prepare=_with_images), ops, seed)
        names = ("test-image", "test-image", "test-other")
    start = fakes.host_tree(host.env.root)
    for _each in range(16):
        if host.changes and host.rng.random() < (0.9 if host.is_open() else 0.4):
            host.undo()
        else:
            host.change(host.rng.choice(names))
    while host.changes:
        host.undo(calm=True)
    assert fakes.host_tree(host.env.root) == start
    # The next command removes what is left of the crashes
    host.change("test-other", calm=True)
    names = [name for _top, _dirs, files in os.walk(host.env.root) for name in files]
    assert [name for name in names if name.startswith(hostwrite.TEMP_PREFIX)] == []
    root = host.env.root
    states = {txid: fakes.record_state(root, txid) for txid in fakes.txid_dirs(root)}
    journal = fakes.journal_states(host.env)
    assert {txid: journal.pop(txid) for txid in states} == states
    assert set(journal.values()) <= {"interrupted"}
    assert [states.pop(txid) for txid, _before in host.changes] == ["applied"]
    assert set(states.values()) <= {"rolled-back", "failed-restored"}


#########################
# Journal and reconcile #
#########################


def test_bluevm_txn_journal_agrees(hosts, ops):
    # S-NF-03: the state in the journal is the one of the record after
    # every way a command can end
    env = hosts()
    ops.plans["test-mixed"] = lambda env: _broken(_mixed(env), 3, "half")
    env.faults.at("undo:2:undo")
    _run(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    first = _only_txid(env)
    _agree(env, first, "restore-failed")
    _run(env, "rollback", first, "--abandon", "--yes")
    _agree(env, first, "abandoned")
    _put(env, A, OLD_A, 0o644)
    ops.plans["test-mixed"] = _mixed
    second = _apply(env, *MIXED)
    _agree(env, second, "applied")
    env.faults = fakes.FaultPlan().at("undo:1:undo")
    obj = _json(env, "rollback", second, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert obj["result"]["state"] == "rollback-failed"
    assert _record(env, second)["rollback"]["problems"] == [
        "undo:1:undo " + HOOK,
        "%s is not back in its earlier state." % HOOK,
    ]
    _agree(env, second, "rollback-failed")
    _run(env, "rollback", second, "--yes")
    _agree(env, second, "rolled-back")
    assert _record(env, second)["rolled_back_at"] is not None
    assert fakes.journal_states(env) == {first: "abandoned", second: "rolled-back"}


ORPHAN = "20261220T080001Z-test-mixed-00ab"
LISTED = "20261220T080002Z-test-mixed-00ac"
LOST = "20261220T080003Z-test-mixed-00ad"


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_reconcile_rules(hosts):
    env = hosts()
    # 1. A valid record decides, whether the journal has it or not
    _put_record(env, TXID, _data(TXID, "abandoned"))
    applied = TXID.replace("T08", "T07")
    _put_record(env, applied, _data(applied))
    # 2. No record.json: the directory goes, also with temp files in it
    _put_dir(env, ORPHAN)
    _put_dir(env, LISTED)
    temp = txn.TxStore.txdir(LISTED) + "/.bluevm-record.json.0123abcd.tmp"
    _put(env, temp, "{")
    # 3. A record that cannot be read, or other files without one
    broken, torn = TXID.replace("T08", "T05"), TXID.replace("T08", "T06")
    _put_record(env, broken, "{")
    _put_dir(env, torn)
    os.mkdir(_local(env, txn.TxStore.txdir(torn) + "/backup"))
    # 4. A journal entry without a directory
    gone = LOST.replace("T08", "T04")
    entries = [_entry(LISTED, "applying"), _entry(LOST), _entry(gone, "interrupted")]
    _put_journal(env, [_entry(TXID, "rolling-back")] + entries)
    # 5. A name that is no transaction
    os.mkdir(_local(env, txn.TRANSACTIONS + "/notes"))

    # Before anybody writes: root sees the directories, others the journal
    states = {entry["txid"]: entry["state"] for entry in txn.TxStore(env).entries()}
    wanted = {
        gone: "interrupted",
        broken: "invalid",
        torn: "invalid",
        applied: "applied",
        TXID: "abandoned",
        ORPHAN: "interrupted",
        LISTED: "interrupted",
        LOST: "lost",
    }
    assert states == wanted
    assert list(states) == sorted(states)
    code, out, _err = fakes.assert_read_only(env, ["history"])
    assert (code, out.count("\n")) == (hostcli.EXIT_OK, 1 + len(wanted))
    assert {item["txid"]: item["state"] for item in txn.TxStore(_as_user(env)).journal()} == {
        TXID: "rolling-back",
        LISTED: "applying",
        LOST: "applied",
        gone: "interrupted",
    }

    entries = _reconcile(env)
    assert {entry["txid"]: entry["state"] for entry in entries} == wanted
    assert fakes.journal_states(env) == wanted
    assert fakes.txid_dirs(env.root) == sorted([broken, torn, applied, TXID, "notes"])
    journal = {item["txid"]: item for item in json.loads(_read(env, txn.JOURNAL))["transactions"]}
    assert journal[TXID] == txn.journal_entry(_data(TXID, "abandoned"))
    orphan = journal[ORPHAN]
    assert (orphan["operation"], orphan["created"]) == ("test-mixed", "2026-12-20T08:00:01Z")
    # Now everybody sees the same, and check lists what is worth a line
    for txid in (ORPHAN, LISTED, LOST, gone, broken, torn):
        _agree(env, txid, wanted[txid])
    titles = []
    for each in (env, _as_user(env)):
        obj = json.loads(fakes.run_cli(each, ["check", "--setup-only", "--json"])[1])
        titles.append([(item["status"], item["title"]) for item in obj["results"]])
    assert titles[0] == titles[1]
    assert titles[0] == [
        ("error", "Unreadable record " + torn),
        ("error", "Unreadable record " + broken),
        ("info", "The record of %s is missing" % LOST),
        ("info", LISTED + " stopped before it changed anything"),
        ("info", ORPHAN + " stopped before it changed anything"),
        ("info", gone + " stopped before it changed anything"),
    ]


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_reconcile_writes_once(hosts):
    # The journal is written only when something changed
    env = hosts()
    txid = _apply(env, *MIXED)
    for change in (False, True, False):
        if change:
            _put_journal(env, [_entry(txid, "applying")])
        before = os.stat(_local(env, txn.JOURNAL)).st_ino
        _reconcile(env)
        assert (os.stat(_local(env, txn.JOURNAL)).st_ino != before) is change
        assert fakes.journal_states(env) == {txid: "applied"}
    # A lost transaction keeps its time, whatever happens later
    shutil.rmtree(_local(env, txn.TxStore.txdir(txid)))
    _reconcile(env)
    entries = _read(env, txn.JOURNAL)
    _reconcile(env)
    assert _read(env, txn.JOURNAL) == entries
    assert fakes.journal_states(env) == {txid: "lost"}


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[]",
        "\xff",
        '{"format": 2, "transactions": []}',
        '{"format": 1}',
        '{"format": 1, "transactions": [{}]}',
        '{"format": 1, "transactions": 1.5}',
        json.dumps({"format": 1, "transactions": [_entry(TXID), _entry(TXID)]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, state="unknown")]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, operation="test-other")]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, created=None)]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, applied_at="yesterday")]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, reboot_required=1)]}),
        json.dumps({"format": 1, "transactions": [_entry(TXID, fallback="-x")]}),
    ],
)
def test_bluevm_txn_journal_unreadable(hosts, content):
    # Rule 6. Root goes on with the records; without root, nobody guesses.
    env = hosts()
    txid = _apply(env, *MIXED)
    content = content.encode("latin-1")
    _put(env, txn.JOURNAL, content, 0o644)
    assert [entry["txid"] for entry in txn.TxStore(env).entries()] == [txid]
    user = _as_user(env)
    code, out, _err = fakes.assert_read_only(user, ["history", "--json"])
    assert code == hostcli.EXIT_NEEDS_ROOT
    assert json.loads(out)["error"]["code"] == "needs-root"
    code, out, _err = fakes.assert_read_only(user, ["check", "--setup-only", "--json"])
    [result] = json.loads(out)["results"]
    assert (code, result["status"]) == (hostcli.EXIT_OK, "info")
    assert result["detail"].startswith("Needs root to check: /var/lib/bluevm/journal.json is not")
    _put(env, txn.JOURNAL + ".invalid", "older copy")
    _reconcile(env)
    assert _read(env, txn.JOURNAL + ".invalid") == content
    assert _mode(env, txn.JOURNAL + ".invalid") == 0o600
    assert fakes.journal_states(env) == {txid: "applied"}
    _agree(env, txid, "applied")
    # Such a journal does not list the change as unfinished: a rollback
    # undoes it at once
    _put(env, txn.JOURNAL, content, 0o644)
    _run(env, "rollback", "--last", "--yes")
    _agree(env, txid, "rolled-back")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_open_record_order(hosts):
    # The journal entry comes first, so no record is ever unlisted
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, MIXED, "open-parent", path="*/record.json")
    txid = _only_txid(env)
    assert fakes.record_state(env.root, txid) is None
    assert fakes.journal_states(env) == {txid: "applying"}
    # Without root it still looks unfinished, and the text says why
    assert _views(env, txid)[1] == ("applying", True)
    out = fakes.run_cli(_as_user(env), ["check", "--setup-only"])[1]
    assert "list as applying a transaction that stopped before it changed anything" in out
    assert "Nothing to do: %s stopped before it changed anything" % txid in _run(
        env, "rollback", txid, "--dry-run"
    )
    assert fakes.journal_states(env) == {txid: "applying"}
    _run(env, *OTHER_CHANGE)
    _agree(env, txid, "interrupted")
    assert fakes.host_tree(env.root) != start


def _messy(env):
    """For Hosts: a store that several crashes left"""
    txid = _apply(env, *MIXED)
    _run(env, "rollback", txid, "--yes")
    # A rollback whose last journal write and cleaning are missing
    journal = json.loads(_read(env, txn.JOURNAL))["transactions"]
    journal[0].update(state="rolling-back", rolled_back_at=None)
    _put_journal(env, journal + [_entry(LISTED, "applying")])
    images = txn.TxStore.txdir(txid) + "/initramfs"
    os.mkdir(_local(env, images), 0o700)
    _put(env, images + "/6.1.img", "an image")
    # One directory that the journal knows and one that it does not
    _put_dir(env, ORPHAN)
    _put_dir(env, LISTED)
    for path in (
        txn.STATE_DIR + "/.bluevm-journal.json.00000001.tmp",
        txn.TxStore.txdir(ORPHAN) + "/.bluevm-record.json.00000002.tmp",
        txn.TxStore.txdir(txid) + "/.bluevm-record.json.00000003.tmp",
        txn.TxStore.txdir(txid) + "/backup/.bluevm-2-0.bin.00000004.tmp",
        images + "/.bluevm-6.1.img.00000005.tmp",
        txn.TxStore.txdir(txid) + "/logs/.bluevm-undo.log.00000006.tmp",
    ):
        _put(env, path, "a part")


def _clean_store(env, txid):
    """Nothing of _messy() is left, and the journal tells the truth"""
    states = {txid: "rolled-back", ORPHAN: "interrupted", LISTED: "interrupted"}
    found = fakes.journal_states(env)
    assert {name: found.get(name) for name in states} == states
    assert not {ORPHAN, LISTED} & set(fakes.txid_dirs(env.root))
    top = _local(env, txn.STATE_DIR)
    names = [name for _path, _dirs, files in os.walk(top) for name in files]
    assert not [name for name in names if name.endswith((".tmp", ".img"))]


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("crash", [True, False])
def test_bluevm_txn_reconcile_faults(hosts, crash):
    # reconcile() stops at any point, by a crash or a failure: the next
    # command finishes the job, and an interrupted transaction, whose
    # directory may be gone, never becomes a lost one
    make = _copies(hosts(prepare=_messy))
    env = make()
    [txid] = [name for name in fakes.txid_dirs(env.root) if name not in (ORPHAN, LISTED)]
    _run(env, *OTHER_CHANGE)
    _clean_store(env, txid)
    points = fakes.crash_points(make, OTHER_CHANGE)
    points = [point for point in points if point.window == "pre-txid"]
    # The two directories, seven files and the journal
    assert len({point.path for point in points}) > 9
    for point in points:
        env = make()
        env.faults = fakes.FaultPlan().at(*point.arguments(), crash=crash)
        code = fakes.run_cli(env, OTHER_CHANGE, expect_crash=crash)[0]
        if crash:
            env = fakes.recover(env.faults.frozen)
        else:
            assert code in (hostcli.EXIT_OK, hostcli.EXIT_ERROR), point
            env.faults = None
        listed = {item["txid"]: item["state"] for item in _json(env, "history")["transactions"]}
        assert listed[txid] == "rolled-back", point
        for name in (ORPHAN, LISTED):
            assert listed[name] == "interrupted", point
        _reconcile(env)
        _clean_store(env, txid)


###################
# Invalid records #
###################


def _damaged(env, how, txid=TXID):
    """An invalid transaction directory"""
    if how == "unparsable":
        _put_record(env, txid, b'{"format": 1, "txid"')
    elif how == "newer":
        _put_record(env, txid, _data(txid, format=2))
    elif how == "failing":
        _put_record(env, txid, _data(txid, change_ids=["kernel-args"]))
    else:
        _put_dir(env, txid)
        os.mkdir(_local(env, txn.TxStore.txdir(txid) + "/backup"), 0o700)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("how", ["unparsable", "newer", "failing", "no-record"])
def test_bluevm_txn_invalid_record(hosts, how):
    env = hosts()
    _damaged(env, how)
    path = _record_path(TXID)
    before = _read(env, path)
    # It blocks every change and every rollback, its own too
    advice = "Run 'sudo bluevm-host rollback %s --abandon'." % TXID
    for argv in (MIXED, OTHER_CHANGE, ("rollback", TXID, "--yes"), ("rollback", TXID)):
        assert _refused_by(env, "record-invalid", TXID, *argv) == advice
    # A user sees it in the journal, once that is up to date, without the reason
    user = _as_user(env)
    assert _json(user, "test-other", "--dry-run")["plan"]["refusals"] == []
    _reconcile(env)
    message = "The record of %s cannot be read." % TXID
    assert _refusals(user, "test-other", "--dry-run") == [("record-invalid", message, advice)]
    _agree(env, TXID, "invalid")
    # --last cannot tell what it did, so it does not pick it, but says so
    assert _run(env, "rollback", "--last", "--yes") == (
        "Nothing to do: no transaction is applied or unfinished.\n"
        "The record of %s cannot be read and blocks every other change: run "
        "'sudo bluevm-host rollback %s --abandon'.\n" % (TXID, TXID)
    )
    code, out, _err = fakes.assert_read_only(
        env, ["rollback", TXID, "--abandon", "--dry-run", "--json"]
    )
    assert code == hostcli.EXIT_OK
    [change] = json.loads(out)["plan"]["changes"]
    assert (change["id"], change["kind"], change["action"]) == (
        "record:" + TXID,
        "record",
        "abandon",
    )
    digest = hashlib.sha256(before).hexdigest() if before else None
    assert change["params"] == {"state": "invalid", "sha256": digest}
    assert any((digest or "record.json: absent") in line for line in change["details"])
    host = fakes.host_tree(env.root)
    out = _run(env, "rollback", TXID, "--abandon", "--yes")
    assert "%s is abandoned: it does not block other changes any more." % TXID in out
    assert fakes.host_tree(env.root) == host
    # The old bytes are kept, and the record that replaces them is valid
    assert _read(env, path + ".invalid") == before
    record = _record(env, TXID)
    times = {name: record.pop(name) for name in ("updated", "abandoned_at")}
    assert record == {
        "format": 1,
        "txid": TXID,
        "operation": "test-mixed",
        "state": "abandoned",
        "created": "2026-12-20T08:00:00Z",
        "change_ids": [],
        "steps": [],
        "invalid_record": "record.json.invalid",
    }
    assert times["abandoned_at"] <= times["updated"]
    if before:
        assert _mode(env, path + ".invalid") == 0o600
    _agree(env, TXID, "abandoned")
    assert "is already abandoned" in _run(env, "rollback", TXID, "--abandon", "--yes")
    _run(env, *MIXED)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_invalid_copy_kept(hosts):
    # A second damage never overwrites the first copy
    env = hosts()
    _damaged(env, "unparsable")
    _put(env, _record_path(TXID) + ".invalid", "the first one")
    _run(env, "rollback", TXID, "--abandon", "--yes")
    assert _read(env, _record_path(TXID) + ".invalid") == b"the first one"
    _agree(env, TXID, "abandoned")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize(
    "how", ["symlink", "directory", "fifo", "unreadable", "not trusted", "no directory"]
)
def test_bluevm_txn_foreign_record(hosts, monkeypatch, how):
    # --abandon neither removes nor replaces what bluevm-host did not put
    # there. It says what to do by hand, and after that it works.
    env = hosts()
    _damaged(env, "no-record")
    txdir, record = txn.TxStore.txdir(TXID), _record_path(TXID)
    command = "sudo rm -f " + record
    unreadable = []
    if how == "symlink":
        os.symlink("elsewhere", _local(env, record))
    elif how == "directory":
        os.makedirs(_local(env, record + "/below"))
        command = "sudo rm -r " + record
    elif how == "fifo":
        os.mkfifo(_local(env, record))
    elif how == "unreadable":
        _put(env, record, "{}")
        unreadable.append(record)
        chunks = getattr(hostwrite, "_chunks")

        def read(fd, path):
            if path in unreadable:
                raise hostwrite.HostWriteError(path, "io", path + ": Input/output error")
            yield from chunks(fd, path)

        monkeypatch.setattr(hostwrite, "_chunks", read)
    elif how == "not trusted":
        os.chmod(_local(env, txdir), 0o770)
        command = "sudo chown root:root %s && sudo chmod 0700 %s" % (txdir, txdir)
    else:
        shutil.rmtree(_local(env, txdir))
        os.symlink("elsewhere", _local(env, txdir))
        command = "sudo rm -f " + txdir
    before = fakes.tree_snapshot(env.root)
    for option in ("--dry-run", "--yes"):
        advice = _refused_by(env, "record-invalid", TXID, "rollback", TXID, "--abandon", option)
        by_hand, *again = advice.split("'")[1::2]
        assert by_hand == command
        assert fakes.tree_snapshot(env.root) == before
    _by_hand(env, [by_hand])
    unreadable.clear()
    if how == "no directory":
        # Nothing is left to close, and nothing that blocks
        assert again == []
        assert _refused_by(env, "record-missing", TXID, "rollback", TXID, "--abandon", "--yes")
    else:
        assert again == ["sudo bluevm-host rollback %s --abandon" % TXID]
        _run(env, *shlex.split(again[0])[2:], "--yes")
        _agree(env, TXID, "abandoned")
    _run(env, *MIXED)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_abandon_crash(hosts):
    # At every point the directory is invalid or abandoned, and running the
    # command again finishes it with the damaged bytes kept
    make = _copies(hosts(prepare=lambda env: _damaged(env, "newer")))
    argv = ["rollback", TXID, "--abandon", "--yes"]
    damaged = _read(make(), _record_path(TXID))
    points = fakes.crash_points(make, argv)
    paths = {point.path for point in points}
    assert _record_path(TXID) + ".invalid" in paths
    assert _record_path(TXID) in paths
    for point in points:
        env = make()
        env.faults = point.faults()
        fakes.run_cli(env, argv, expect_crash=True)
        env = fakes.recover(env.faults.frozen)
        state = txn.TxStore(env).load(TXID)["state"]
        assert state in ("invalid", "abandoned"), point
        out = _run(env, *argv)
        assert ("Nothing to do" in out) == (state == "abandoned"), point
        assert _read(env, _record_path(TXID) + ".invalid") == damaged, point
        _agree(env, TXID, "abandoned")
        _run(env, *OTHER_CHANGE)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_abandon_applied(hosts):
    # The host is not touched, the backups stay, and the preview says what
    # is there now, before and after, and what would undo it by hand
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    _put(env, A, MARKER + "\nedited\n")
    host = fakes.host_tree(env.root)
    code, out, _err = fakes.assert_read_only(
        env, ["rollback", txid, "--abandon", "--dry-run", "--json"]
    )
    assert code == hostcli.EXIT_OK
    [change] = json.loads(out)["plan"]["changes"]
    assert change["params"] == {"state": "applied"}
    assert change["summary"] == ("Mark %s as abandoned; nothing else on the host changes" % txid)
    details = change["details"]
    old, new, now = [
        hashlib.sha256(text.encode()).hexdigest() for text in (OLD_A, NEW_A, MARKER + "\nedited\n")
    ]
    index = details.index("2. file %s: applied" % A)
    lines = details[index + 1 : index + 4]
    assert [line.split(": ")[0].strip() for line in lines] == [
        "Now",
        "Before the change",
        "After the change",
    ]
    assert [line.rsplit(":", 1)[1] for line in lines] == [now, old, new]
    commands = details[details.index("These commands would finish the job by hand:") + 1 :]
    out = _run(env, "rollback", txid, "--abandon", "--yes")
    assert fakes.host_tree(env.root) == host
    _agree(env, txid, "abandoned")
    assert _read(env, txn.TxStore.txdir(txid) + "/backup/2-0.bin") == OLD_A.encode()
    record = _record(env, txid)
    assert record["abandoned_at"] is not None
    assert [step["status"] for step in record["steps"]] == ["applied"] * 4
    # The commands do what they say, in this order
    _by_hand(env, [command.strip() for command in commands])
    assert fakes.host_tree(env.root) == start


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_directory_in_place_of_a_file(hosts):
    # Without -T, "install" would put the backup into the directory and exit
    # with 0, and nobody would look again after --abandon
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    _leave(env, A, "dir")
    [(code, _message, advice)] = _refusals(env, "rollback", txid, "--yes")
    assert (code, "--abandon" in advice) == ("drift", True)
    _details, commands = _abandon_details(env, txid)
    backup = txn.TxStore.txdir(txid) + "/backup/2-0.bin"
    owner = (os.getuid(), os.getgid())
    assert commands[1] == "sudo install -T -m 0644 -o %d -g %d %s %s && sudo restorecon %s" % (
        *owner,
        backup,
        A,
        A,
    )
    with pytest.raises(IsADirectoryError):
        _by_hand(env, commands)
    os.rmdir(_local(env, A))
    _by_hand(env, commands)
    assert fakes.host_tree(env.root) == start


def _abandon_details(env, txid):
    """(details, commands) in the preview of --abandon"""
    [change] = _json(env, "rollback", txid, "--abandon", "--dry-run")["plan"]["changes"]
    details = change["details"]
    index = details.index("These commands would finish the job by hand:")
    return details[:index], [line.strip() for line in details[index + 1 :]]


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize(("index", "path", "text"), [(1, HOOK, NEW_HOOK), (2, A, NEW_A)])
def test_bluevm_txn_abandon_temp_file(hosts, index, path, text):
    # Only an undo removes the temp file of a write that a crash
    # interrupted, so --abandon names it
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, MIXED, "rename", path=path)
    txid = _only_txid(env)
    make = _copies(env)
    [temp] = env.writer.temp_files(path)
    assert _read(env, temp) == text.encode()
    _details, commands = _abandon_details(env, txid)
    assert commands[0] == "sudo rm -f " + temp
    _run(env, "rollback", txid, "--abandon", "--yes")
    assert _read(env, temp) == text.encode()
    _by_hand(env, commands)
    assert fakes.host_tree(env.root) == start
    # So does an undo that failed before it could
    env = make()
    env.faults.at("undo:%d:undo" % index)
    obj = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert obj["result"]["manual_steps"][0] == "sudo rm -f " + temp
    _by_hand(env, obj["result"]["manual_steps"][:-1])
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_abandon_manual_removal(hosts):
    # For a record that cannot be read, the removal of the guide (section 11.6)
    assert set(txn.MANUAL_REMOVAL) == {
        "setup-vfio",
        "remove-vfio",
        "install-hooks",
        "remove-hooks",
        "setup-looking-glass",
    }
    for operation, command in txn.MANUAL_REMOVAL.items():
        env = hosts(prepare=_with_hook)
        txid = "20261220T080000Z-%s-00aa" % operation
        _damaged(env, "unparsable", txid)
        lines = _run(env, "rollback", txid, "--abandon", "--dry-run").splitlines()
        assert "      " + command in lines
        assert "    " + GUIDE in lines


def _with_hook(env):
    """Something is in the place of the hook"""
    os.makedirs(_local(env, QEMU_D))
    _put(env, HOOK, NEW_HOOK, 0o755)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("left", ["hook", "leftover", "nothing", "unknown"])
def test_bluevm_txn_abandon_removed_hook(hosts, monkeypatch, left, damaged):
    # S7N-04: with the hook and all that libvirt would run in its place gone,
    # remove-hooks has done its job. The commands of the undo bring it back.
    env = hosts(prepare=_with_hook)
    txid = "20261220T080000Z-remove-hooks-00aa"
    if damaged:
        _damaged(env, "unparsable", txid)
    else:
        _put_record(env, txid, _data(txid, "restore-failed", ["file:" + HOOK]))
    if left != "hook":
        os.unlink(_local(env, HOOK))
    if left == "leftover":
        _put(env, QEMU_D + "/.bluevm-bluevm.0123abcd.tmp", NEW_HOOK, 0o755)
    elif left == "unknown":

        def hook_state(_env):
            raise OSError(errno.EIO, os.strerror(errno.EIO))

        monkeypatch.setattr(hooks, "hook_state", hook_state)
    [change] = _json(env, "rollback", txid, "--abandon", "--dry-run")["plan"]["changes"]
    details = change["details"]
    gone = "The hook is gone already, so nothing is left to do by hand."
    assert (gone in details) is (left == "nothing")
    # A record without steps has no commands to undo them
    assert (GUIDE in details) is ("sudo " in "\n".join(details)) is (damaged and left != "nothing")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("state", txn.OPEN_STATES + ("applied",))
def test_bluevm_txn_abandon_hook_wanted(hosts, state):
    # Whoever undoes a remove-hooks wants the hook back, and --abandon does
    # not bring it. In every other state it was to go.
    env = hosts()
    txid = "20261220T080000Z-remove-hooks-00aa"
    _put_record(env, txid, _data(txid, state, ["file:" + HOOK]))
    [change] = _json(env, "rollback", txid, "--abandon", "--dry-run")["plan"]["changes"]
    lines = ["The hook is gone already, so nothing is left to do by hand."]
    if state in ("rolling-back", "rollback-failed"):
        lines.append("To have it back, run 'sudo bluevm-host install-hooks' after this.")
    assert change["details"] == lines


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_no_record(hosts):
    # A transaction that stopped before its record, before and after the
    # directory went; and one whose record is gone
    env = hosts()
    _put_dir(env, ORPHAN)
    text = "Nothing to do: %s stopped before it changed anything" % ORPHAN
    for argv in (["rollback", ORPHAN], ["rollback", ORPHAN, "--abandon"]):
        code, out, _err = fakes.assert_read_only(env, argv + ["--dry-run"])
        assert (code, out) == (hostcli.EXIT_OK, text + "\n")
    assert fakes.txid_dirs(env.root) == [ORPHAN]
    # Not a dry run: it takes the lock and tidies up, without a question
    assert text in _run(env, "rollback", ORPHAN)
    assert fakes.txid_dirs(env.root) == []
    _agree(env, ORPHAN, "interrupted")
    assert text in _run(env, "rollback", ORPHAN, "--yes")
    _put_journal(env, [_entry(ORPHAN, "interrupted"), _entry(LOST)])
    for argv in (["rollback", LOST, "--yes"], ["rollback", LOST, "--abandon", "--yes"]):
        for _state in ("applied", "lost"):
            advice = _refused_by(env, "record-missing", LOST, *argv)
            assert advice == GUIDE
            _reconcile(env)
    # It blocks nothing, and --abandon would not find it: --last is silent
    out = _run(env, "rollback", "--last", "--yes")
    assert out == "Nothing to do: no transaction is applied or unfinished.\n"
    assert _refused_by(env, "record-missing", TXID, "rollback", TXID, "--yes")
    # An unreadable journal cannot tell either
    _put(env, txn.JOURNAL, "{", 0o644)
    assert _refused_by(env, "record-missing", ORPHAN, "rollback", ORPHAN, "--dry-run")


@pytest.mark.parametrize(
    ("state", "option"),
    [("applying", []), ("applying", ["--abandon"]), ("invalid", ["--abandon"])],
    ids=["crash", "crash-abandon", "removed"],
)
def test_bluevm_txn_directory_deleted(hosts, ops, state, option):
    # Somebody deleted the directory of a transaction that blocks others:
    # after a crash, or because --abandon said so. A user sees only the
    # journal, which still lists it. The commands that the preview names
    # bring that up to date, although there is nothing left to close.
    if state == "applying":
        env = _open_mixed(hosts())
        txid, code = _only_txid(env), "open-transaction"
        shutil.rmtree(_local(env, txn.TxStore.txdir(txid)))
    else:
        _exits(ops)
        env = hosts()
        txid, code = EXIT_TXIDS[0], "record-invalid"
        txn.TxStore(env).ensure_layout()
        _put(env, txn.TxStore.txdir(txid), "not a directory")
        _run(env, *EXIT_B)
        advice = _refused_by(env, code, txid, "rollback", txid, "--abandon", "--yes")
        _by_hand(env, advice.split("'")[1::2])
    assert txid not in fakes.txid_dirs(env.root)
    user = _as_user(env)
    preview = (OTHER_CHANGE[0], "--dry-run")
    argv = ["rollback", txid, *option]
    advice = _refused_by(user, code, txid, *preview)
    assert "'sudo bluevm-host %s'" % " ".join(argv) in advice
    # A dry run changes nothing, and neither does a run that gets no lock
    assert _refused_by(env, "record-missing", txid, *argv, "--dry-run")
    with _locked(env):
        _run(env, *argv, "--yes", wanted=hostcli.EXIT_BUSY)
    assert fakes.journal_states(env)[txid] == state
    advice = _refused_by(env, "record-missing", txid, *argv, "--yes")
    assert advice == GUIDE
    assert fakes.journal_states(env)[txid] == "lost"
    assert _json(user, *preview)["plan"]["refusals"] == []
    _agree(env, txid, "lost")
    # Once the journal says so, there is nothing to wait for
    with _locked(env):
        assert _refused_by(env, "record-missing", txid, *argv, "--yes")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("missing", [txn.STATE_DIR, txn.TRANSACTIONS])
def test_bluevm_txn_no_store(hosts, missing):
    # Where no transaction has a directory, this one has none either: its
    # record is missing, not unreadable, and there is nothing to abandon
    env = hosts()
    _put_journal(env, [_entry(ORPHAN, "interrupted"), _entry(LOST)])
    shutil.rmtree(_local(env, missing))
    text = "Nothing to do: %s stopped before it changed anything" % ORPHAN
    for option in ([], ["--abandon"]):
        assert _refused_by(env, "record-missing", LOST, "rollback", LOST, "--dry-run", *option)
        if missing != txn.STATE_DIR:
            assert text in _run(env, "rollback", ORPHAN, "--dry-run", *option)


def test_bluevm_txn_record_vanishes(hosts, monkeypatch):
    # Its record goes away between the look into the directory and the
    # reading: a damaged transaction, not one that never was
    env = hosts()
    _put_dir(env, TXID)
    monkeypatch.setattr(env.writer, "list_dir", lambda _path: [txn.RECORD_NAME])
    entry = txn.TxStore(env).load(TXID)
    assert (entry["state"], entry["error"]) == ("invalid", _record_path(TXID) + " does not exist.")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("damaged", [False, True])
def test_bluevm_txn_rollback_while_starting(hosts, damaged):
    # The directory is empty because another bluevm-host has only just made
    # it. Its record is there once that one lets go of the lock.
    env = hosts()
    _put_dir(env, TXID)
    guard = env.signal_guard

    @contextlib.contextmanager
    def meanwhile():
        _put(env, _record_path(TXID), "{" if damaged else json.dumps(_data(TXID)))
        with guard():
            yield

    env.signal_guard = meanwhile
    if damaged:
        assert _refused_by(env, "record-invalid", TXID, "rollback", TXID, "--yes")
        _agree(env, TXID, "invalid")
        return
    obj = _json(env, "rollback", TXID, "--yes", wanted=hostcli.EXIT_PLAN_CHANGED)
    assert obj["result"]["state"] == "applied"
    assert obj["plan"]["notes"] == ["Nothing had been changed yet: only the record is closed."]
    _agree(env, TXID, "applied")


####################
# Blocking records #
####################


def _exits(ops):
    """Two emergency exits that share no change id: one removes A, the other B"""
    for name, path in (("test-exit-a", A), ("test-exit-b", B)):

        def plan(env, name=name, path=path):
            return _plan(name, env, [txn.FileStep(path, remove=True)])

        ops.add(name, plan, ("file:" + path,), emergency=True)


EXIT_A = ("test-exit-a", "--yes")
EXIT_B = ("test-exit-b", "--yes")
EXIT_TXIDS = ("20261220T080000Z-test-exit-a-00aa", "20261220T080000Z-test-exit-b-00bb")
FUTURE_TXID = "20261220T080000Z-future-thing-00aa"


def test_bluevm_txn_open_record_blocks(hosts, ops):
    _exits(ops)
    make = _copies(_open_mixed(hosts()))
    env = make()
    txid = _only_txid(env)
    for argv in (MIXED, OTHER_CHANGE, EXIT_A, EXIT_B):
        assert _refused_by(env, "open-transaction", txid, *argv) == (
            "If bluevm-host is still running, wait until it has finished. Otherwise run 'sudo "
            "bluevm-host rollback %s', or after a repair by hand 'sudo bluevm-host rollback %s "
            "--abandon'." % (txid, txid)
        )
    # An open record that an exit does not overlap leaves it alone
    env = _crash(hosts(), OTHER_CHANGE, "rename", path=OTHER)
    other = _only_txid(env)
    assert _refused_by(env, "open-transaction", other, *MIXED)
    _run(env, *EXIT_A)
    assert _read(env, A) is None
    _run(env, "rollback", other, "--yes")
    _run(env, *MIXED)


def test_bluevm_txn_open_record_in_the_preview(hosts, ops):
    # Section 3.4 step 4: the preview already says what is in the way. It
    # takes no lock, and without root it goes by the journal.
    _exits(ops)
    env = _crash(hosts(), OTHER_CHANGE, "rename", path=OTHER)
    [txid] = fakes.txid_dirs(env.root)
    user = _as_user(env)

    def codes(env, argv):
        """The refusals of a preview and of a run, which find the same and change nothing"""
        found = []
        for option in ("--dry-run", "--yes"):
            with _locked(env):
                code, out, _err = fakes.assert_read_only(env, [argv[0], option, "--json"])
            refusals = json.loads(out)["plan"]["refusals"]
            assert (code == hostcli.EXIT_REFUSED) is bool(refusals), out
            found.append([(item["code"], txid in item["message"]) for item in refusals])
        assert found[0] == found[1]
        return found[0]

    for each in (env, user):
        assert codes(each, MIXED) == [("open-transaction", True)]
        assert "is not finished." in _run(each, "test-mixed", wanted=hostcli.EXIT_REFUSED)
    # An emergency exit waits only for what it overlaps. The journal has no
    # change ids: there it is the class of the other operation.
    assert _json(env, *EXIT_A, "--dry-run")["plan"]["refusals"] == []
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("file:/boot/*", "file:" + B))
    assert codes(user, EXIT_B) == [("open-transaction", True)]
    assert _json(user, *EXIT_A, "--dry-run")["plan"]["refusals"] == []
    _run(user, *EXIT_A, wanted=hostcli.EXIT_NEEDS_ROOT)
    # "Nothing to do" would hide that the host is half-changed
    ops.plans["test-mixed"] = lambda env: txn.Plan("test-mixed")
    for each in (env, user):
        assert codes(each, MIXED) == [("open-transaction", True)]
    # What the command itself has against it stays in the preview
    refusal = txn.Refusal("test-refusal", "Not on this host.")
    ops.plans["test-mixed"] = lambda env: txn.Plan("test-mixed", refusals=[refusal])
    for each in (env, user):
        assert codes(each, MIXED) == [("test-refusal", False), ("open-transaction", True)]
    # What is no transaction, such as hugepages, waits for none
    done = txn.TxResult(None, None, hostcli.EXIT_OK, ["Done."])
    ops.add("test-runtime", _other, apply=lambda *_args: done)
    assert _json(env, "test-runtime", "--yes")["result"]["messages"] == ["Done."]
    # A journal that nobody can read tells a user nothing
    _put(env, txn.JOURNAL, "{", 0o644)
    assert codes(env, OTHER_CHANGE) == [("open-transaction", True)]
    _run(user, *OTHER_CHANGE, wanted=hostcli.EXIT_NEEDS_ROOT)


def test_bluevm_txn_unsafe_records_in_the_preview(hosts, ops):
    # Whoever can write to the records can forge them, so nothing is changed
    # by them, by an emergency exit either; and it is no "unexpected error"
    _exits(ops)
    env = hosts()
    _apply(env, *MIXED)
    path = "/var/lib/bluevm"
    os.chmod(_local(env, path), 0o775)
    for argv in (OTHER_CHANGE, EXIT_A):
        for option in ("--dry-run", "--yes"):
            code, out, err = fakes.assert_read_only(env, [argv[0], option, "--json"])
            assert (code, err) == (hostcli.EXIT_REFUSED, "")
            [refusal] = json.loads(out)["plan"]["refusals"]
            assert refusal["code"] == "records-unreadable"
            assert refusal["message"] == path + " is not safe to use: its group can write to it."
            assert refusal["advice"] == (
                "Check %s: it and the directories above it have to belong to root, and nobody "
                "else may write to them." % path
            )
    # A user cannot change anything, and is told about root as always
    _run(_as_user(env), *OTHER_CHANGE, wanted=hostcli.EXIT_NEEDS_ROOT)
    os.chmod(_local(env, path), 0o755)
    _apply(env, *OTHER_CHANGE)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("state", ["applying", "invalid"])
def test_bluevm_txn_open_record_after_the_preview(hosts, state):
    # Another bluevm-host started after the preview, and crashed: the look
    # under the lock counts
    env = hosts()
    start = fakes.host_tree(env.root)
    guard = env.signal_guard

    @contextlib.contextmanager
    def meanwhile():
        _put_record(env, TXID, _data(TXID, state) if state == "applying" else "{")
        with guard():
            yield

    env.signal_guard = meanwhile
    obj = _json(env, *OTHER_CHANGE, wanted=hostcli.EXIT_REFUSED)
    [refusal] = obj["plan"]["refusals"]
    codes = {"applying": "open-transaction", "invalid": "record-invalid"}
    assert (refusal["code"], TXID in refusal["message"]) == (codes[state], True)
    assert obj["result"]["txid"] is None
    assert fakes.host_tree(env.root) == start
    assert fakes.txid_dirs(env.root) == [TXID]


def test_bluevm_txn_invalid_record_and_exits(hosts, ops):
    # R1-SEC-NF-02: an invalid record blocks like an open one with every
    # change id of the operation in its txid
    _exits(ops)
    env = hosts()
    _damaged(env, "unparsable", EXIT_TXIDS[0])
    assert _refused_by(env, "record-invalid", EXIT_TXIDS[0], *EXIT_A)
    assert _refused_by(env, "record-invalid", EXIT_TXIDS[0], *OTHER_CHANGE)
    _run(env, *EXIT_B)
    assert _read(env, B) is None
    env = hosts()
    _damaged(env, "newer", FUTURE_TXID)
    for argv in (EXIT_A, EXIT_B, MIXED):
        assert _refused_by(env, "record-invalid", FUTURE_TXID, *argv)
    _run(env, "rollback", FUTURE_TXID, "--abandon", "--yes")
    _agree(env, FUTURE_TXID, "abandoned")
    _run(env, *EXIT_A)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_bluevm_txn_two_invalid_records(hosts, ops, order):
    # S-R2-01: as after a package downgrade. No record refuses an --abandon.
    _exits(ops)
    env = hosts()
    for txid in EXIT_TXIDS:
        _damaged(env, "newer", txid)
    for index in order:
        _run(env, "rollback", EXIT_TXIDS[index], "--abandon", "--yes")
        _agree(env, EXIT_TXIDS[index], "abandoned")
    for argv in (EXIT_A, EXIT_B):
        _run(env, *argv)


@pytest.mark.parametrize("rollback_first", [True, False])
def test_bluevm_txn_open_beside_invalid(hosts, ops, rollback_first):
    _exits(ops)
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, EXIT_A, "fsync-dir", path=A)
    [txid] = fakes.txid_dirs(env.root)
    assert _read(env, A) is None
    _damaged(env, "newer", EXIT_TXIDS[1])
    commands = [
        ["rollback", txid, "--yes"],
        ["rollback", EXIT_TXIDS[1], "--abandon", "--yes"],
    ]
    for argv in commands if rollback_first else reversed(commands):
        _run(env, *argv)
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")
    _agree(env, EXIT_TXIDS[1], "abandoned")
    _run(env, *EXIT_B)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_bluevm_txn_two_open_records(hosts, ops, order):
    _exits(ops)
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, EXIT_A, "fsync-dir", path=A)
    env = _crash(env, EXIT_B, "fsync-dir", path=B)
    txids = fakes.txid_dirs(env.root)
    assert len(txids) == 2
    make = _copies(env)
    env = make()
    for index in order:
        _run(env, "rollback", txids[index], "--yes")
        _agree(env, txids[index], "rolled-back")
    assert fakes.host_tree(env.root) == start
    # Either can be abandoned while the other stays open
    env = make()
    _run(env, "rollback", txids[order[0]], "--abandon", "--yes")
    _agree(env, txids[order[0]], "abandoned")
    _agree(env, txids[order[1]], "applying")
    _run(env, "rollback", txids[order[1]], "--yes")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("index", [0, 1])
def test_bluevm_txn_overlapping_open_records(hosts, index):
    # The rules never let this happen; a damaged store may hold it
    env = hosts()
    txids = ["20261220T08000%dZ-test-mixed-00aa" % number for number in (1, 2)]
    for txid in txids:
        _put_record(env, txid, _data(txid, "applying", ["file:" + A, "file:" + B][-2:]))
    for one, other in (txids, reversed(txids)):
        refusals = _refusals(env, "rollback", one, "--yes")
        blocked = [message for code, message, _advice in refusals if code == "open-transaction"]
        assert [other in message for message in blocked] == [True]
        later = [message for code, message, _advice in refusals if code == "later-transaction"]
        assert [other in message for message in later] == ([True] if one == txids[0] else [])
    _run(env, "rollback", txids[index], "--abandon", "--yes")
    out = _run(env, "rollback", txids[1 - index], "--yes")
    assert "Nothing had been changed yet: only the record is closed." in out
    _agree(env, txids[1 - index], "rolled-back")


def test_bluevm_txn_rollback_beside_others(hosts, ops):
    # An applied record waits for every open or invalid one; an open record
    # only for those that overlap it, and an unknown operation overlaps all
    _exits(ops)
    env = hosts()
    applied = _apply(env, *EXIT_A)
    env = _crash(env, EXIT_B, "fsync-dir", path=B)
    [opened] = [txid for txid in fakes.txid_dirs(env.root) if txid != applied]
    undo = ["rollback", applied, "--yes"]
    assert _refused_by(env, "open-transaction", opened, *undo)
    _damaged(env, "newer", FUTURE_TXID)
    codes = [code for code, _message, _advice in _refusals(env, *undo)]
    assert codes == ["record-invalid", "open-transaction"]
    assert _refused_by(env, "record-invalid", FUTURE_TXID, "rollback", opened, "--yes")
    _run(env, "rollback", opened, "--abandon", "--yes")
    assert _refused_by(env, "record-invalid", FUTURE_TXID, *undo)
    _run(env, "rollback", FUTURE_TXID, "--abandon", "--yes")
    _run(env, *undo)
    assert _read(env, A) == OLD_A.encode()


@pytest.mark.parametrize("state", ["applied", "applying"])
def test_bluevm_txn_invalid_after_preview(hosts, ops, state):
    # Rollback step 6: a record that appeared after the preview is found
    # under the lock
    _exits(ops)
    env = hosts()
    if state == "applied":
        txid = _apply(env, *EXIT_A)
    else:
        env = _crash(env, EXIT_A, "fsync-dir", path=A)
        txid = _only_txid(env)
    host = fakes.host_tree(env.root)

    def confirm(plan):
        assert not plan.refusals
        _damaged(env, "newer", EXIT_TXIDS[0])
        return True

    store = txn.TxStore(env)
    result = txn.rollback(env, store, txid, confirm=confirm)
    assert result.exit_code == hostcli.EXIT_REFUSED
    assert [refusal.code for refusal in result.plan.refusals] == ["record-invalid"]
    assert EXIT_TXIDS[0] in result.plan.refusals[0].message
    assert fakes.host_tree(env.root) == host
    assert store.load(txid)["state"] == state


#########################
# Plan changes and lock #
#########################


def test_bluevm_txn_plan_changed(hosts, ops):
    # Between the preview and the lock the host changed
    env = hosts()
    plans = [_mixed, _two_files]
    ops.plans["test-mixed"] = lambda env: plans.pop(0)(env)
    start = fakes.host_tree(env.root)
    digest = _two_files(env).digest()
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_PLAN_CHANGED)
    assert obj["result"]["messages"] == [CHANGED]
    assert obj["plan"]["digest"] == digest
    assert (obj["result"]["state"], obj["result"]["txid"]) == (None, None)
    assert fakes.host_tree(env.root) == start
    assert fakes.txid_dirs(env.root) == []
    plans = [_mixed, _two_files]
    out = _run(env, *MIXED, wanted=hostcli.EXIT_PLAN_CHANGED)
    # The text shows both plans, the present one last, and what to do next
    assert out.count("bluevm-host will make these changes:") == 2
    end = "\nPlan: %s\n%s%s\n" % (digest, CHANGED, RUN_AGAIN)
    assert out.index("Plan: " + _mixed(env).digest()) < out.index(end) == len(out) - len(end)
    # The same command with the digest of the old plan would end like this again
    for option in (
        ["--expect-plan", _mixed(env).digest()],
        ["--expect-plan=" + _mixed(env).digest()],
    ):
        plans = [_mixed, _two_files]
        out = _run(env, *MIXED, *option, wanted=hostcli.EXIT_PLAN_CHANGED)
        assert out.endswith("\nPlan: %s\n%s\n" % (digest, CHANGED))
    # A refusal that only the second look finds
    refusal = txn.Refusal("demo", "It is not possible.", "Wait.")
    plans = [_mixed, lambda env: txn.Plan("test-mixed", _mixed(env).changes, refusals=[refusal])]
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_REFUSED)
    assert [item["code"] for item in obj["plan"]["refusals"]] == ["demo"]
    # With another plan as well, running the command again would not help
    plans = [
        _mixed,
        lambda env: txn.Plan("test-mixed", _two_files(env).changes, refusals=[refusal]),
    ]
    out = _run(env, *MIXED, wanted=hostcli.EXIT_PLAN_CHANGED)
    assert out.endswith(
        "Refused (demo): It is not possible.\n    How to fix: Wait.\n%s\n" % CHANGED
    )
    assert fakes.txid_dirs(env.root) == []


@contextlib.contextmanager
def _locked(env):
    """Another process holds the setup lock"""
    fd = os.open(_local(env, txn.SETUP_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_lock_busy(hosts):
    env = hosts()
    txid = _apply(env, *MIXED)
    tree = fakes.tree_snapshot(env.root)
    with _locked(env):
        for argv in (
            OTHER_CHANGE,
            ("rollback", txid, "--yes"),
            ("rollback", txid, "--abandon", "--yes"),
        ):
            env.monotonic.slept.clear()
            obj = _json(env, *argv, wanted=hostcli.EXIT_BUSY)
            assert "still working; nothing was changed." in obj["result"]["messages"][0]
            # 30 s, on the fake clock
            assert 29.9 < sum(env.monotonic.slept) < 30.2
        # Reading needs no lock
        _run(env, "history")
        _run(env, "rollback", txid, "--dry-run")
        assert fakes.tree_snapshot(env.root) == tree
        # The same for the bookkeeping of a transaction that needs no undo
        _put_dir(env, ORPHAN)
        _run(env, "rollback", ORPHAN, wanted=hostcli.EXIT_BUSY)
        assert ORPHAN in fakes.txid_dirs(env.root)
    # One that is released in time is waited for
    lock = _locked(env)
    lock.__enter__()
    sleep = env.sleep

    def release(seconds):
        sleep(seconds)
        if len(env.monotonic.slept) == 3:
            lock.__exit__(None, None, None)

    env.sleep = release
    env.monotonic.slept.clear()
    _run(env, *OTHER_CHANGE)
    assert len(env.monotonic.slept) == 3


def test_bluevm_txn_lock_inherited(hosts, ops):
    # An orphaned child of a step keeps the lock; nothing else does
    env = hosts()
    orphan = []

    def plan(env):
        plan = _other(env)
        work = plan.steps[0].apply

        def apply(env, txdir):
            [fd] = env.inherit_fds
            assert os.path.samestat(os.fstat(fd), os.stat(_local(env, txn.SETUP_LOCK)))
            orphan.append(os.dup(fd))
            work(env, txdir)

        plan.steps[0].apply = apply
        return plan

    ops.plans["test-other"] = plan
    _run(env, *OTHER_CHANGE)
    assert env.inherit_fds == ()
    _run(env, *MIXED, wanted=hostcli.EXIT_BUSY)
    os.close(orphan[0])
    _run(env, *MIXED)
    assert env.inherit_fds == ()


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_store_labels(hosts):
    # Until there is a journal the layout may be half done, and gets its
    # labels again. After that a restart, which empties /run, is no reason.
    env = hosts()

    def labelled():
        paths = [argv[1] for argv in env.runner.calls if argv[1] in hostrun.STORE_LABEL_DIRS]
        env.runner.calls.clear()
        return paths

    for _again in range(2):
        txn.TxStore(env).ensure_layout()
        assert labelled() == list(hostrun.STORE_LABEL_DIRS)
    _run(env, *MIXED)
    assert labelled() == list(hostrun.STORE_LABEL_DIRS)
    shutil.rmtree(_local(env, txn.RUN_DIR))
    _run(env, *OTHER_CHANGE)
    assert labelled() == []


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_lock_unsafe(hosts):
    # A lock file that is a symlink is never followed
    env = hosts()
    txn.TxStore(env).ensure_layout()
    os.symlink("stolen", _local(env, txn.SETUP_LOCK))
    _run(env, *MIXED, wanted=hostcli.EXIT_ERROR)
    os.unlink(_local(env, txn.SETUP_LOCK))
    os.mkfifo(_local(env, txn.SETUP_LOCK))
    _run(env, *MIXED, wanted=hostcli.EXIT_ERROR)
    assert not os.path.lexists(_local(env, txn.RUN_DIR + "/stolen"))
    assert fakes.txid_dirs(env.root) == []


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_txid_collision(hosts):
    # T-14: another directory took the id between the look and the mkdir
    env = hosts()
    rand_hex = env.rand_hex

    def taken(nbytes):
        text = rand_hex(nbytes)
        if text in ("0001", "0002"):
            os.mkdir(_local(env, txn.TRANSACTIONS + "/20261221T101500Z-test-mixed-" + text), 0o700)
        return text

    env.rand_hex = taken
    env.clock.hold(fakes.FIXED_NOW)
    txid = _apply(env, *MIXED)
    assert txid == "20261221T101500Z-test-mixed-0003"
    _agree(env, txid, "applied")
    env.rand_hex = lambda nbytes: "not hex"
    _run(env, *OTHER_CHANGE, wanted=hostcli.EXIT_ERROR)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_ids_sort_by_age(hosts):
    # The order of the ids decides which transaction is the later one, so
    # it must hold within one second and after the clock was set back
    env = hosts()
    env.clock.hold(fakes.FIXED_NOW)
    first = _apply(env, *MIXED)
    second = _apply(env, *OTHER_CHANGE)
    assert first.startswith("20261221T101500Z-")
    assert second.startswith("20261221T101501Z-")
    env.clock.hold(fakes.FIXED_NOW.replace(year=2020))
    os.mkdir(_local(env, txn.TRANSACTIONS + "/99999999T999999Z-test-other-ffff"))
    third = txn.TxStore(env).new_txid("test-other")
    assert third.startswith("20261221T101502Z-")
    assert txn.txid_created(third) == "2026-12-21T10:15:02Z"


def test_bluevm_txn_ids_on_the_command_line(hosts):
    # "history" and "rollback" take the id of every operation
    store = txn.TxStore(hosts())
    store.ensure_layout()
    for operation in txn.OPERATION_CHANGE_IDS:
        txid = store.new_txid(operation)
        assert hostcli.txid_arg(txid) == txid
        assert txn.txid_operation(txid) == operation


############
# Rollback #
############


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback(hosts):
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    code, out, _err = fakes.assert_read_only(env, ["rollback", txid, "--dry-run"])
    assert code == hostcli.EXIT_OK
    lines = out.splitlines()
    assert lines[1:7] == [
        "bluevm-host will make these changes:",
        "",
        "  Restore %s from the backup taken on 2026-12-21" % B,
        "  Restore %s from the backup taken on 2026-12-21" % A,
        "  Remove %s" % HOOK,
        "  Remove the directory %s if it is empty" % QEMU_D,
    ]
    obj = json.loads(fakes.assert_read_only(env, ["rollback", txid, "--dry-run", "--json"])[1])
    assert lines[-1] == "Plan: " + obj["plan"]["digest"]
    assert obj["plan"]["operation"] == "rollback"
    assert obj["result"] == {"state": "applied", "txid": txid, "messages": [], "manual_steps": []}
    assert (obj["exit"], obj["dry_run"]) == (hostcli.EXIT_OK, True)
    assert [(item["action"], item["params"]) for item in obj["plan"]["changes"]] == [
        (
            "create",
            {
                "sha256": hashlib.sha256(OLD_B.encode()).hexdigest(),
                "mode": 0o600,
                "owner": _owner(),
            },
        ),
        (
            "update",
            {
                "sha256": hashlib.sha256(OLD_A.encode()).hexdigest(),
                "mode": 0o644,
                "owner": _owner(),
            },
        ),
        ("remove", {"sha256": hashlib.sha256(NEW_HOOK.encode()).hexdigest()}),
        ("remove", {}),
    ]
    env.environ["SUDO_UID"] = "1234"
    out = _run(env, "rollback", txid, "--yes")
    assert out.endswith("\n%s was rolled back.\n" % txid)
    assert "Restart" not in out
    assert fakes.host_tree(env.root) == start
    record = _record(env, txid)
    assert record["rollback"]["requested_by_uid"] == 1234
    assert record["rollback"]["started"] < record["rolled_back_at"] <= record["updated"]
    assert record["reboot_required"] is False
    assert _statuses(env, txid) == ["undone"] * 4
    log = _read(env, txn.TxStore.txdir(txid) + "/logs/undo.log").decode()
    assert "restorecon %s\nstatus 0" % A in log
    # Again: nothing to do, and no question
    text = "Nothing to do: %s is already rolled-back.\n" % txid
    for argv in (["rollback", txid], ["rollback", txid, "--abandon"]):
        assert fakes.assert_read_only(env, argv)[:2] == (hostcli.EXIT_OK, text)
    assert "no transaction is applied or unfinished" in _run(env, "rollback", "--last")
    # The next change starts from the same tree
    _run(env, *MIXED)


@pytest.fixture(name="jakarta")
def _jakarta(monkeypatch):
    """The clock of this computer is seven hours ahead of UTC"""
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "WIB-7")
        tzset()
        yield
    tzset()


@pytest.mark.usefixtures("ops", "jakarta")
def test_bluevm_txn_rollback_title(hosts):
    # owner-09: --last picks the change, so the preview begins with which one
    # it is and when that was made, by the clock of this computer
    env = hosts()
    txid = _apply(env, *MIXED)
    title = "Roll back %s (test-mixed, applied 2026-12-21 17:15):" % txid
    for which in (txid, "--last"):
        lines = _run(env, "rollback", which, "--dry-run").splitlines()
        assert lines[:2] == [title, "bluevm-host will make these changes:"]
    # --json has the same facts under the key that "history" uses
    [entry] = _json(env, "history")["transactions"]
    assert (entry["txid"], entry["state"]) == (txid, "applied")
    assert _json(env, "rollback", "--last", "--dry-run")["transaction"] == entry
    # A refusal is about that change as well
    _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
    lines = _run(env, "rollback", "--last", "--yes", wanted=hostcli.EXIT_REFUSED).splitlines()
    assert lines[0] == title
    assert lines[3].startswith("  Refused (drift): ")
    assert _json(env, "rollback", txid, wanted=hostcli.EXIT_REFUSED)["transaction"] == entry
    # --abandon rolls nothing back, and its one change names the transaction
    out = _run(env, "rollback", "--last", "--abandon", "--dry-run")
    assert "Roll back" not in out
    assert "Mark %s as abandoned" % txid in out

    env = _open_mixed(hosts())
    txid = _only_txid(env)
    lines = _run(env, "rollback", "--last", "--dry-run").splitlines()
    assert lines[0] == ("Roll back %s (test-mixed, started 2026-12-21 17:15, not finished):" % txid)
    # A change can take a while: it is the time when it was done, and only of
    # a record without that one the time when it began
    for applied_at, shown in (("2026-12-20T09:30:00Z", "16:30"), (None, "15:00")):
        env = hosts()
        _put_record(env, TXID, _data(TXID, applied_at=applied_at))
        lines = _run(env, "rollback", TXID, "--dry-run").splitlines()
        assert lines[0] == "Roll back %s (test-mixed, applied 2026-12-20 %s):" % (TXID, shown)
    # Nobody knows more about a record that cannot be read than its refusal says
    env = hosts()
    _damaged(env, "unparsable")
    out = _run(env, "rollback", TXID, "--dry-run", wanted=hostcli.EXIT_REFUSED)
    assert out.startswith("bluevm-host cannot make these changes:\n")
    obj = _json(env, "rollback", "--last")
    assert (obj["transaction"], obj["plan"]) == (None, None)


def test_bluevm_txn_local_time(monkeypatch):
    # The records have UTC, and the zone of the computer decides about the
    # date and about summer time
    times = {
        "UTC0": ["2026-12-21 23:30", "2026-07-01 00:00"],
        "WIB-7": ["2026-12-22 06:30", "2026-07-01 07:00"],
        "CET-1CEST,M3.5.0,M10.5.0/3": ["2026-12-22 00:30", "2026-07-01 02:00"],
    }
    with monkeypatch.context() as patch:
        for zone, wanted in times.items():
            patch.setenv("TZ", zone)
            tzset()
            found = [txn.local_time(t) for t in ("2026-12-21T23:30:59Z", "2026-07-01T00:00:00Z")]
            assert found == wanted, zone
        # Only its form is checked when a record is read
        for text in ("2026-13-41T99:99:99Z", "9999-12-31T23:59:59Z"):
            assert txn.local_time(text) == text
    tzset()


def test_bluevm_txn_rollback_order(hosts, ops):
    # Two changes of the same file: the later one first
    env = hosts()
    start = fakes.host_tree(env.root)
    first = _apply(env, *MIXED)
    other = _apply(env, *OTHER_CHANGE)
    middle = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _plan(
        "test-mixed", env, [txn.FileStep(A, MARKER + "\nnewer a\n", marker=MARKER)]
    )
    second = _apply(env, *MIXED)
    assert first < other < second
    [(code, message, advice)] = _refusals(env, "rollback", first, "--yes")
    assert (code, advice) == ("later-transaction", "Roll back the later one first.")
    assert message == "A later transaction changed the same things: " + second
    # What shares nothing with it does not wait
    obj = _json(env, "rollback", "--last", "--yes")
    assert obj["result"]["txid"] == second
    assert fakes.host_tree(env.root) == middle
    obj = _json(env, "rollback", "--last", "--yes")
    assert obj["result"]["txid"] == other
    obj = _json(env, "rollback", "--last", "--yes")
    assert obj["result"]["txid"] == first
    assert fakes.host_tree(env.root) == start


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_last_unfinished(hosts):
    # After a crash, --last goes on with the open transaction
    env = hosts()
    start = fakes.host_tree(env.root)
    first = _apply(env, *OTHER_CHANGE)
    env = _open_mixed(env)
    [second] = set(fakes.txid_dirs(env.root)) - {first}
    for txid in (second, first):
        result = _json(env, "rollback", "--last", "--yes")["result"]
        assert (result["txid"], result["state"]) == (txid, "rolled-back")
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_rollback_last_older(hosts, ops):
    # guide-5: an emergency exit works beside an unfinished change, and is
    # applied later. As long as the older one is open, nothing applied can be
    # undone, so --last takes that one.
    _exits(ops)
    env = hosts()
    start = fakes.host_tree(env.root)
    env = _crash(env, OTHER_CHANGE, "rename", path=OTHER)
    older = _only_txid(env)
    later = _apply(env, *EXIT_A)
    assert older < later
    assert _refused_by(env, "open-transaction", older, "rollback", later, "--yes")
    for txid in (older, later):
        result = _json(env, "rollback", "--last", "--yes")["result"]
        assert (result["txid"], result["state"]) == (txid, "rolled-back")
    assert "Nothing to do" in _run(env, "rollback", "--last")
    assert fakes.host_tree(env.root) == start
    # Of several unfinished ones it is the newest: the older one may wait for it
    env = _crash(env, OTHER_CHANGE, "rename", path=OTHER)
    env = _crash(env, EXIT_A, "fsync-dir", path=A)
    opened = [txid for txid, state in fakes.journal_states(env).items() if state == "applying"]
    assert len(opened) == 2
    for txid in sorted(opened, reverse=True):
        assert _json(env, "rollback", "--last", "--yes")["result"]["txid"] == txid
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_drift(hosts, ops):
    env = hosts()
    txid = _apply(env, *MIXED)
    _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
    host = fakes.host_tree(env.root)
    [(code, message, advice)] = _refusals(env, "rollback", txid, "--yes")
    assert (code, message) == ("drift", "%s was changed after bluevm-host changed it." % HOOK)
    abandon = "sudo bluevm-host rollback %s --abandon" % txid
    assert advice == "Check the file, then run '%s'." % abandon
    # Some operations have a command that removes what they wrote
    ops.add("remove-mixed", _other)
    [(_code, _message, advice)] = _refusals(env, "rollback", txid, "--yes")
    assert advice == "Check the file, then run '%s' or 'sudo bluevm-host remove-mixed'." % abandon
    # Another program's directory at the path of a file is drift too, and
    # so is a file at the path of a directory
    os.unlink(_local(env, HOOK))
    os.mkdir(_local(env, HOOK))
    assert _refused_by(env, "drift", HOOK, "rollback", txid, "--yes")
    shutil.rmtree(_local(env, QEMU_D))
    _put(env, QEMU_D, "a file")
    codes = [(code, message) for code, message, _advice in _refusals(env, "rollback", txid)]
    assert ("drift", "%s is not a directory any more." % QEMU_D) in codes
    os.unlink(_local(env, QEMU_D))
    os.mkdir(_local(env, QEMU_D), 0o755)
    _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
    assert fakes.host_tree(env.root) == host
    # After a look at the file, --abandon ends it, and changes go on
    _run(env, "rollback", txid, "--abandon", "--yes")
    assert fakes.host_tree(env.root) == host
    _run(env, *MIXED)
    assert _read(env, HOOK) == NEW_HOOK.encode()


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_drift_advice(hosts, monkeypatch):
    # --abandon gives up a record that could still be rolled back, so a step
    # that knows a better way out says it itself
    env = hosts()
    txid = _apply(env, *MIXED)
    _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
    own = ("drift", "The disk is not mounted.", "Mount it.")
    monkeypatch.setattr(txn.DirStep, "drift", lambda self, env: [txn.Refusal(*own)])
    first, (code, message, advice) = _refusals(env, "rollback", txid, "--yes")
    assert first == own
    assert (code, message) == ("drift", "%s was changed after bluevm-host changed it." % HOOK)
    assert "--abandon" in advice


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_changed_meanwhile(hosts):
    # SEC-19: the plan is made again under the lock
    env = hosts()
    txid = _apply(env, *MIXED)
    store = txn.TxStore(env)
    plans = []

    def confirm(plan):
        plans.append(plan)
        _put(env, A, OLD_A, 0o644)
        return True

    result = txn.rollback(env, store, txid, confirm=confirm)
    assert (result.exit_code, result.state) == (hostcli.EXIT_PLAN_CHANGED, "applied")
    assert result.plan.digest() != plans[0].digest()
    assert "Already undone: " + A in [change.summary for change in result.plan.changes]
    assert _read(env, HOOK) == NEW_HOOK.encode()
    # Somebody else finished the rollback while this one asked
    result = txn.rollback(
        env, store, txid, confirm=lambda _plan: bool(_run(env, "rollback", txid, "--yes"))
    )
    assert (result.exit_code, result.state) == (hostcli.EXIT_OK, "rolled-back")
    assert "Nothing to do" in result.messages[0]
    # A record that is closed meanwhile changes the plan of --abandon as well
    txid = _apply(env, *MIXED)
    record = _record(env, txid)
    result = txn.abandon(
        env,
        store,
        txid,
        confirm=lambda _plan: _put(
            env, _record_path(txid), json.dumps(dict(record, state="rollback-failed"))
        )
        is None,
    )
    assert result.exit_code == hostcli.EXIT_PLAN_CHANGED
    assert store.load(txid)["state"] == "rollback-failed"


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_finished_meanwhile(hosts):
    # S10 review, F1: an open change is completed after its rollback was read.
    # The undo looks the same, but nobody agreed to undo a finished change.
    env = hosts()
    txid = _apply(env, *MIXED)
    record = _record(env, txid)
    done = fakes.host_tree(env.root)

    def write(**fields):
        _put(env, _record_path(txid), json.dumps(dict(record, **fields)))
        return True

    # As it is between the last step and the state "applied"
    write(state="applying", applied_at=None)
    read = _json(env, "rollback", txid, "--dry-run")
    assert read["result"]["state"] == "applying"
    result = txn.rollback(env, txn.TxStore(env), txid, confirm=lambda _plan: write())
    assert (result.exit_code, result.state) == (hostcli.EXIT_PLAN_CHANGED, "applied")
    assert result.plan.digest() != read["plan"]["digest"]
    expect = ["--yes", "--expect-plan", read["plan"]["digest"]]
    obj = _json(env, "rollback", txid, *expect, wanted=hostcli.EXIT_PLAN_CHANGED)
    assert (obj["result"]["state"], obj["plan"]["digest"]) == ("applied", result.plan.digest())
    assert obj["plan"]["changes"] == read["plan"]["changes"]
    assert fakes.host_tree(env.root) == done
    # A refusal does not change the digest
    fakes.SysfsBuilder(env.root, env).container_marker("/run/.containerenv")
    refused = _json(env, "rollback", txid, "--dry-run", wanted=hostcli.EXIT_REFUSED)
    assert refused["plan"]["digest"] == obj["plan"]["digest"]
    os.unlink(_local(env, "/run/.containerenv"))
    # Whoever has read that the change is finished can undo it
    expect[-1] = obj["plan"]["digest"]
    assert _json(env, "rollback", txid, *expect)["result"]["state"] == "rolled-back"


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("option", [[], ["--abandon"]])
@pytest.mark.parametrize("drift", [False, True])
def test_bluevm_txn_rollback_finished_text(hosts, option, drift):
    # S10-01: the same in a terminal. Nobody has asked to undo a finished
    # change, so nothing is said about a new plan, nor about what would stand
    # in its way.
    env = hosts()
    txid = _apply(env, *MIXED)
    record = _record(env, txid)
    guard = env.signal_guard
    done = []

    @contextlib.contextmanager
    def meanwhile():
        _put(env, _record_path(txid), json.dumps(record))
        if drift:
            _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
        done.append(fakes.host_tree(env.root))
        with guard():
            yield

    env.signal_guard = meanwhile
    argv = ["rollback", txid, *option, "--yes"]
    for asked in (argv, [*argv, "--json"]):
        _put(env, _record_path(txid), json.dumps(dict(record, state="applying", applied_at=None)))
        _put(env, HOOK, NEW_HOOK, 0o755)
        code, out, err = fakes.run_cli(env, asked)
        assert code == hostcli.EXIT_PLAN_CHANGED
        assert fakes.host_tree(env.root) == done.pop()
        _agree(env, txid, "applied")
        if asked is argv:
            assert err == FINISHED + "\n"
            assert out.count("Plan: ") == 1
            assert "Refused" not in out
    obj = json.loads(out)
    assert obj["error"] == {"code": "plan-changed", "message": FINISHED}
    assert obj["result"]["messages"] == [FINISHED]
    # A program gets the plan that undoes it as well
    assert obj["transaction"]["state"] == "applied"
    assert bool(obj["plan"]["refusals"]) is (drift and not option)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("drift", [False, True])
def test_bluevm_txn_rollback_journal_behind(hosts, drift):
    # S10-02: the computer goes off after the record says that a change is
    # finished, and before the journal does. The Host Check offers to undo
    # it, and every other change is refused without root, until something
    # corrects the journal. That is no reason to undo the change.
    env = _crash(hosts(), MIXED, "rename", path=txn.JOURNAL, nth=2)
    txid = _only_txid(env)
    if drift:
        _put(env, HOOK, "#!/usr/bin/false\n# edited\n", 0o755)
    states = (fakes.record_state(env.root, txid), fakes.journal_states(env)[txid])
    assert states == ("applied", "applying")
    user = _as_user(env)
    advice = _refused_by(user, "open-transaction", txid, "test-other", "--dry-run")
    assert "'sudo bluevm-host rollback %s'" % txid in advice
    make = _copies(env)
    host = fakes.host_tree(env.root)
    for which in (txid, "--last"):
        for answer in ([], ["--yes"], ["--yes", "--expect-plan", "sha256:" + "0" * 64]):
            env = make()
            # A dry run corrects nothing
            fakes.assert_read_only(env, ["rollback", which, "--dry-run"])
            assert fakes.journal_states(env)[txid] == "applying"
            # Neither does a run that gets no lock
            with _locked(env):
                _run(env, "rollback", which, *answer, wanted=hostcli.EXIT_BUSY)
            found = fakes.run_cli(env, ["rollback", which, *answer])
            assert found == (hostcli.EXIT_PLAN_CHANGED, "", FINISHED + "\n")
            assert fakes.host_tree(env.root) == host
            _agree(env, txid, "applied")
            assert _json(_as_user(env), "test-other", "--dry-run")["plan"]["refusals"] == []
    if not drift:
        # Whoever wants it undone can say so now
        assert "%s was rolled back." % txid in _run(env, "rollback", txid, "--yes")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_journal_behind_blocked(hosts):
    # S10-02 beside an older change that is unfinished too, as an emergency
    # exit leaves it: the Host Check offers to undo both of them
    env = _crash(hosts(), MIXED, "rename", path=txn.JOURNAL, nth=2)
    txid = _only_txid(env)
    older = "20261220T080000Z-test-other-00aa"
    _put_record(env, older, _data(older, "applying"))
    undo = ("rollback", txid, "--yes")
    _refused_by(env, "open-transaction", older, *undo, "--dry-run")
    host = fakes.host_tree(env.root)
    assert fakes.run_cli(env, undo) == (hostcli.EXIT_PLAN_CHANGED, "", FINISHED + "\n")
    assert fakes.host_tree(env.root) == host
    _agree(env, txid, "applied")
    _refused_by(env, "open-transaction", older, *undo)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_confirmation(hosts):
    env = hosts()
    txid = _apply(env, *MIXED)
    make = _copies(env)
    done = fakes.host_tree(env.root)

    def unchanged(env, argv, code, error):
        result, out, err = fakes.assert_read_only(env, argv)
        assert result == code
        if "--json" in argv:
            obj = json.loads(out)
            assert (obj["exit"], obj["error"]["code"]) == (code, error)
            assert obj["plan"]["changes"]
            assert err == ""
            return obj["error"]["message"]
        return err

    def interrupted():
        raise KeyboardInterrupt

    for undo in (["rollback", txid], ["rollback", txid, "--abandon"]):
        env = make()
        text = unchanged(env, undo, hostcli.EXIT_NOT_CONFIRMED, None)
        assert text.startswith("Refusing to change the host without confirmation")
        text = unchanged(env, undo + ["--json"], hostcli.EXIT_NOT_CONFIRMED, "not-confirmed")
        assert text == "Refusing to change the host without --yes when --json is given."
        digest = _json(env, *undo, "--dry-run")["plan"]["digest"]
        wrong = ["--yes", "--expect-plan", "sha256:" + "0" * 64]
        text = unchanged(env, undo + wrong + ["--json"], hostcli.EXIT_PLAN_CHANGED, "plan-changed")
        assert text == CHANGED
        assert unchanged(env, undo + wrong, hostcli.EXIT_PLAN_CHANGED, None) == CHANGED + "\n"
        for answer, code in (("n", 3), ("", 3), ("y", 0)):
            env = make()
            env.stdin.write(answer + "\n")
            env.stdin.seek(0)
            env.isatty = lambda: True
            result, out, _err = fakes.run_cli(env, undo)
            assert result == code
            assert "Apply these changes? [y/N] " in out
            assert (fakes.record_state(env.root, txid) == "applied") is bool(code)
        # Ctrl-C at the question
        env = make()
        env.isatty = lambda: True
        env.stdin.readline = interrupted
        text = unchanged(env, undo, hostcli.EXIT_ERROR, None)
        assert text == "\nInterrupted; nothing was changed.\n"
        # Once the undo may have begun, nobody can say that
        env.stdin.readline = lambda: "y\n"
        env.signal_guard = interrupted
        for argv in (undo, undo + ["--yes"]):
            assert unchanged(env, argv, hostcli.EXIT_ERROR, None) == "\nInterrupted\n"
        env = make()
        obj = _json(env, *undo, "--yes", "--expect-plan", digest)
        assert obj["result"]["state"] == ("abandoned" if "--abandon" in undo else "rolled-back")
        assert (fakes.host_tree(env.root) == done) is ("--abandon" in undo)
        assert (obj["command"], obj["dry_run"], obj["privileged"]) == ("rollback", False, True)


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_rollback_needs_root(hosts):
    env = hosts()
    txid = _apply(env, *MIXED)
    user = _as_user(env)
    for argv, command in (
        (["rollback", txid], "rollback " + txid),
        (["rollback", txid, "--dry-run"], "rollback " + txid),
        (["rollback", "--last", "--yes"], "rollback --last"),
        (["rollback", txid, "--abandon"], "rollback %s --abandon" % txid),
    ):
        code, _out, err = fakes.assert_read_only(user, argv)
        assert code == hostcli.EXIT_NEEDS_ROOT
        assert err == "Needs root: run 'sudo bluevm-host %s' or use blueVM.\n" % command
        code, out, _err = fakes.assert_read_only(user, argv + ["--json"])
        obj = json.loads(out)
        assert (code, obj["error"]["code"], obj["plan"]) == (9, "needs-root", None)
    # The engine checks it as well
    for run in (txn.rollback, txn.abandon):
        result = run(user, txn.TxStore(user), txid)
        assert result.exit_code == hostcli.EXIT_NEEDS_ROOT
    for argv in (["rollback"], ["rollback", txid, "--last"], ["rollback", "nonsense"]):
        assert fakes.run_cli(env, argv)[0] == hostcli.EXIT_USAGE


@pytest.mark.parametrize("state", ["rolled-back", "failed-restored", "abandoned"])
def test_bluevm_txn_lagging_journal(hosts, ops, state):
    # R6-H-06: a crash came between the two writes of transition()
    env = hosts()
    # The last journal write of each command
    if state == "failed-restored":
        ops.plans["test-mixed"] = lambda env: _broken(_mixed(env), 1, "apply")
        env = _crash(env, MIXED, "rename", nth=3, path=txn.JOURNAL)
        txid, lagging = _only_txid(env), "restoring"
    elif state == "rolled-back":
        txid, lagging = _apply(env, *MIXED), "rolling-back"
        env = _crash(env, ["rollback", txid, "--yes"], "rename", nth=2, path=txn.JOURNAL)
    else:
        txid, lagging = _apply(env, *MIXED), "applied"
        env = _crash(env, ["rollback", txid, "--abandon", "--yes"], "rename", path=txn.JOURNAL)
    assert fakes.record_state(env.root, txid) == state
    assert fakes.journal_states(env) == {txid: lagging}
    text = "Nothing to do: %s is already %s.\n" % (txid, state)
    for option in ([], ["--abandon"]):
        code, out, _err = fakes.assert_read_only(env, ["rollback", txid, "--dry-run"] + option)
        assert (code, out) == (hostcli.EXIT_OK, text)
    assert fakes.journal_states(env) == {txid: lagging}
    assert _run(env, "rollback", txid) == text
    _agree(env, txid, state)


def test_bluevm_txn_kept_content(hosts, ops):
    # Another program wrote to a file after its change: the restore gives
    # the start tree and keeps what the other one wrote
    env = hosts()
    start = fakes.host_tree(env.root)
    text = MARKER + "\ntheirs\n"

    def edit(env):
        _put(env, A, text)
        raise RuntimeError("It broke.")

    ops.plans["test-mixed"] = lambda env: _at_step(_mixed(env), 3, "apply", edit)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    copied = txn.TxStore.txdir(_only_txid(env)) + "/backup/2-1.bin"
    assert "The change failed: It broke." in out
    assert "%s was changed by another program; that content is now in %s." % (A, copied) in out
    assert _read(env, copied) == text.encode()
    assert fakes.host_tree(env.root) == start


# (step of test-mixed, its path, what another program leaves there between
# the snapshot and the change)
_MEANWHILE = [
    (0, QEMU_D, "file"),
    (0, QEMU_D, "symlink"),
    (0, QEMU_D, "parent"),
    (1, HOOK, "file"),
    (1, HOOK, "dir"),
    (1, HOOK, "symlink"),
    (1, HOOK, "parent"),
    (2, A, "file"),
    (2, A, "mode"),
    (2, A, "gone"),
    (2, A, "dir"),
    (2, A, "parent"),
    (3, B, "file"),
    (3, B, "mode"),
    (3, B, "gone"),
    (3, B, "dir"),
    (3, B, "parent"),
]
# In the last moment, after the step's own look: a write replaces another
# file, but nothing else, and a removal looks again
_LAST_MOMENT = [
    item for item in _MEANWHILE if item[0] in (0, 3) or item[2] in ("dir", "symlink", "parent")
]


def _leave(env, path, kind):
    local = _local(env, path)
    if kind == "mode":
        os.chmod(local, 0o604)
        return
    if kind == "parent":
        # Not safe any more: HostWriter does not go through it
        os.chmod(os.path.dirname(local), 0o775)
        return
    with contextlib.suppress(FileNotFoundError):
        os.unlink(local)
    if kind == "file":
        _put(env, path, "theirs", 0o755)
    elif kind == "dir":
        os.mkdir(local, 0o700)
    elif kind == "symlink":
        os.symlink("elsewhere", local)


class _Meddler(fakes.FaultPlan):
    """Another program that calls change(env) once, at ``point`` of the write of ``path``"""

    def __init__(self, path, change, point="open-parent"):
        super().__init__()
        self.place = (point, path)
        self.change = change

    def hit(self, point, path, env):
        if (point, path) == self.place and self.change is not None:
            change, self.change = self.change, None
            change(env)
        super().hit(point, path, env)


@pytest.mark.parametrize(
    ("index", "path", "kind", "late"),
    [(*item, False) for item in _MEANWHILE] + [(*item, True) for item in _LAST_MOMENT],
)
def test_bluevm_txn_changed_before_the_write(hosts, ops, index, path, kind, late):
    # The step stops before it changes anything, so nothing of it is undone:
    # what the other program left there stays, and no command names it
    env = hosts()
    start = fakes.host_tree(env.root)
    theirs = {}

    def meddle(env):
        _leave(env, path, kind)
        theirs.update(fakes.host_tree(env.root))

    if late:
        env.faults = _Meddler(path, meddle)
    else:
        ops.plans["test-mixed"] = lambda env: _at_step(_mixed(env), index, "apply", meddle)
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The previous state was restored." in obj["result"]["messages"]
    assert obj["result"]["manual_steps"] == []
    wanted = dict(start)
    for each in (path, os.path.dirname(path)):
        wanted.pop(each, None)
        if each in theirs:
            wanted[each] = theirs[each]
    if (index, kind) == (1, "parent"):
        # Without a file of theirs in it, the new directory goes again
        del wanted[QEMU_D]
    assert fakes.host_tree(env.root) == wanted
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone"] * index + ["failed"] + ["pending"] * (3 - index)
    assert _record(env, txid)["steps"][index]["untouched"] is True
    _agree(env, txid, "failed-restored")
    _run(env, *OTHER_CHANGE)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("how", ["label", "io", "verify"])
def test_bluevm_txn_write_fails_at_its_end(hosts, how):
    # The new file is already there when HostWriter reports its error: this
    # step has changed something, and it is undone
    env = hosts()
    start = fakes.host_tree(env.root)
    index = 1
    if how == "label":
        fakes.FakeRestorecon.mislabel(env, HOOK, sticky=True)
        error = "%s did not get the SELinux label of the policy." % HOOK
    elif how == "io":
        error = "It broke."
        fail = _raise(hostwrite.HostWriteError(HOOK, "io", error))
        env.faults = _Meddler(HOOK, fail, "fsync-dir")
    else:
        # Another program changes the mode before HostWriter reads the file
        # back. The error comes after the change, although others caused it.
        index = 2
        error = "%s does not have the content, mode and owner that were written." % A
        env.faults = _Meddler(A, lambda env: os.chmod(_local(env, A), 0o600), "verify")
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: " + error in out
    assert "The previous state was restored." in out
    assert fakes.host_tree(env.root) == start
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone"] * (index + 1) + ["pending"] * (3 - index)
    assert not [step for step in _record(env, txid)["steps"] if "untouched" in step]


def test_bluevm_txn_untouched_in_an_open_record(hosts, ops):
    # The record stays open because of another step. Neither the commands
    # nor the rollback after it look at the file of the other program.
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _at_step(
        _mixed(env), 3, "apply", lambda env: _leave(env, B, "file")
    )
    env.faults.at("undo:2:undo")
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone", "undone", "undo-failed", "failed"]
    commands = obj["result"]["manual_steps"]
    assert len(commands) == 2
    assert " %s && " % A in commands[0]
    details, by_hand = _abandon_details(env, txid)
    assert by_hand == commands[:1]
    assert not [line for line in details if B in line]
    plan = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert [item["target"] for item in plan["changes"]] == [A, HOOK, QEMU_D]
    _run(env, "rollback", txid, "--yes")
    wanted = dict(start)
    wanted[B] = fakes.host_tree(env.root)[B]
    assert _read(env, B) == b"theirs"
    assert fakes.host_tree(env.root) == wanted
    # "history" still tells which step it was
    assert "3. file %s: failed" % B in _run(env, "history", txid).splitlines()


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_nothing_to_remove(hosts):
    # A removal that found no file has no undo either: what somebody puts
    # there later is no drift, and it stays
    env = hosts()
    os.unlink(_local(env, B))
    txid = _apply(env, *MIXED)
    _leave(env, B, "file")
    plan = _json(env, "rollback", txid, "--dry-run")["plan"]
    assert [item["target"] for item in plan["changes"]] == [A, HOOK, QEMU_D]
    _run(env, "rollback", txid, "--yes")
    assert _read(env, B) == b"theirs"
    _agree(env, txid, "rolled-back")


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("nth", [5, 6])
def test_bluevm_txn_stopped_before_the_write(hosts, ops, nth, crash):
    # A full disk or a crash keeps the record from saying that step 1 has its
    # snapshot, or that its change begins now. So it has not begun, whatever
    # another program did meanwhile.
    def plan(env):
        plan = _mixed(env)
        snapshot = plan.steps[1].snapshot

        def meddle(env, txdir):
            snapshot(env, txdir)
            _leave(env, HOOK, "file")

        plan.steps[1].snapshot = meddle
        return plan

    ops.plans["test-mixed"] = plan
    env = hosts()
    if crash:
        env = _crash(env, MIXED, "rename", nth, "*/" + txn.RECORD_NAME)
        assert _statuses(env, _only_txid(env))[1] == ("pending" if nth == 5 else "snapshotted")
        _run(env, "rollback", _only_txid(env), "--yes")
    else:
        env.faults.at("rename", nth, "*/" + txn.RECORD_NAME)
        obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
        assert obj["result"]["manual_steps"] == []
    assert _read(env, HOOK) == b"theirs"
    _agree(env, _only_txid(env), "rolled-back" if crash else "failed-restored")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_changed_during_snapshot(hosts, monkeypatch):
    # Saved in an editor between the look at the file and its backup: the
    # step stops there, and the new content stays
    env = hosts()
    copy_out = hostwrite.HostWriter.copy_out
    text = MARKER + "\nsaved just now\n"

    def saved(self, hostpath, dest_hostpath):
        if hostpath == A:
            _put(env, A, text, 0o644)
        return copy_out(self, hostpath, dest_hostpath)

    monkeypatch.setattr(hostwrite.HostWriter, "copy_out", saved)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: %s was changed by another program." % A in out
    assert _read(env, A) == text.encode()
    assert _read(env, HOOK) is None


def test_bluevm_txn_new_file_of_others(hosts, ops):
    # Somebody edited a file that the change created. There is no earlier
    # one to restore, so the undo does not delete it.
    env = hosts()
    start = fakes.host_tree(env.root)

    def edit(env):
        _put(env, HOOK, "theirs", 0o755)
        raise RuntimeError("It broke.")

    ops.plans["test-mixed"] = lambda env: _at_step(_mixed(env), 3, "apply", edit)
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    problem = "%s is not the file that was expected; it was not removed." % HOOK
    assert problem in obj["result"]["messages"]
    assert _read(env, HOOK) == b"theirs"
    txid = _only_txid(env)
    assert _statuses(env, txid) == ["undone", "undo-failed", "undone", "undone"]
    commands = obj["result"]["manual_steps"]
    assert commands == [
        "sudo rm -f " + HOOK,
        "sudo rmdir " + QEMU_D,
        "sudo bluevm-host rollback " + txid,
    ]
    # The owner decides what happens to it: the rollback asks too
    [(code, message, advice)] = _refusals(env, *shlex.split(commands[-1])[2:])
    assert (code, message) == (
        "drift",
        "%s was changed after bluevm-host changed it." % HOOK,
    )
    assert "bluevm-host rollback %s --abandon" % txid in advice
    _by_hand(env, commands[:-1])
    _run(env, *shlex.split(commands[-1])[2:], "--yes")
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_foreign_files(hosts):
    # A file without the marker is not ours; neither is anything that is no
    # regular file, and none of them is touched
    env = hosts()
    _put(env, A, "options vfio-pci ids=1:2\n", 0o644)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "%s was not written by bluevm-host; it is left as it is." % A in out
    # A marker far down, or in the middle of a line, does not count
    _put(env, A, "\n" * 12 + MARKER + "\n", 0o644)
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    _put(env, A, "x " + MARKER + "\n", 0o644)
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert _read(env, A) == ("x " + MARKER + "\n").encode()
    env = hosts()
    os.unlink(_local(env, A))
    os.symlink("elsewhere", _local(env, A))
    start = fakes.host_tree(env.root)
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "%s is not a regular file." % A in out
    assert fakes.host_tree(env.root) == start
    env = hosts()
    _put(env, QEMU_D, "a file")
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "%s is not a directory." % QEMU_D in out
    assert _read(env, QEMU_D) == b"a file"


def test_bluevm_txn_stray_removal(hosts, ops):
    # Strays are backed up and gone for good: qemu.d must not get an
    # executable temp file back
    stray = QEMU_D + "/.bluevm-bluevm.0123abcd.tmp"

    def plan(env):
        return _plan("test-mixed", env, [txn.FileStep(stray, remove=True)])

    ops.plans["test-mixed"] = plan
    env = hosts()
    os.mkdir(_local(env, QEMU_D))
    _put(env, stray, "#!/usr/bin/false\n", 0o755)
    txid = _apply(env, *MIXED)
    assert _read(env, stray) is None
    [change] = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"]
    assert change["summary"] == "Keep %s removed (a leftover temporary file)" % stray
    assert (change["action"], change["params"]) == ("ensure", {"undo": "keep"})
    _run(env, "rollback", txid, "--yes")
    assert _read(env, stray) is None
    assert _read(env, txn.TxStore.txdir(txid) + "/backup/0-0.bin") == b"#!/usr/bin/false\n"
    _agree(env, txid, "rolled-back")

    # Whoever puts one there again: that is not for the undo to repair
    def again(env):
        _put(env, stray, "#!/usr/bin/true\n", 0o755)
        raise RuntimeError("It broke.")

    _put(env, stray, "#!/usr/bin/false\n", 0o755)
    ops.plans["test-mixed"] = lambda env: _at_step(
        _plan("test-mixed", env, [txn.FileStep(stray, remove=True), txn.FileStep(A, NEW_A)]),
        1,
        "apply",
        again,
    )
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert obj["result"]["manual_steps"] == []
    assert _read(env, stray) == b"#!/usr/bin/true\n"


@pytest.mark.parametrize("how", ["applied", "crash", "gone"])
@pytest.mark.parametrize("kind", ["file", "dir", "symlink"])
def test_bluevm_txn_stray_comes_back(hosts, ops, kind, how):
    # Whatever somebody puts where a stray was, later or after a crash: it
    # stays, and it does not keep the rollback from the other files. That is
    # so too for a stray that was gone before the step could remove it.
    stray = QEMU_D + "/.bluevm-bluevm.0123abcd.tmp"
    ops.plans["test-mixed"] = lambda env: _plan(
        "test-mixed",
        env,
        [txn.FileStep(stray, remove=True), txn.FileStep(A, NEW_A, marker=MARKER)],
    )
    env = hosts()
    _make_dir(env, QEMU_D, 0o755)
    if how != "gone":
        _put(env, stray, "#!/usr/bin/false\n", 0o755)
    wanted = fakes.host_tree(env.root)
    if how == "applied":
        txid = _apply(env, *MIXED)
    else:
        # The 4th record is the one that says that step 0 is applied
        point = {"path": A} if how == "crash" else {"path": "*/" + txn.RECORD_NAME, "nth": 4}
        env = _crash(env, MIXED, "rename", **point)
        txid = _only_txid(env)
        done = ["applied", "applying"] if how == "crash" else ["applying", "pending"]
        assert _statuses(env, txid) == done
    assert _read(env, stray) is None
    _leave(env, stray, kind)
    wanted[stray] = fakes.host_tree(env.root)[stray]
    make = _copies(env)
    change = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"][-1]
    assert (change["target"], change["action"]) == (stray, "ensure")
    assert change["params"] == {"undo": "keep"}
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == wanted
    _agree(env, txid, "rolled-back")
    # Below a directory that is not safe, nobody can tell what is there
    env = make()
    os.chmod(_local(env, QEMU_D), 0o775)
    [(code, message, _advice)] = _refusals(env, "rollback", txid, "--yes")
    text = "%s is not safe to use: its group can write to it." % QEMU_D
    assert (code, message) == ("drift", text)


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("how", ["damaged", "missing", "not a file"])
def test_bluevm_txn_damaged_backup(hosts, how):
    # A backup that is not what the record says never reaches the host, and
    # no command puts it there
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    backup = txn.TxStore.txdir(txid) + "/backup/2-0.bin"
    os.unlink(_local(env, backup))
    if how == "damaged":
        _put(env, backup, "nonsense")
    elif how == "not a file":
        os.mkdir(_local(env, backup))
    note = "The backup %s cannot be used; repair %s by hand first." % (backup, A)
    # The preview of --abandon names the commands for the other steps only
    details, commands = _abandon_details(env, txid)
    assert details[-1] == note
    assert [command.split()[1] for command in commands] == ["install", "rm", "rmdir"]
    assert not [command for command in commands if A in command or backup in command]
    result = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    assert result["messages"] == [
        "The previous state was not restored completely:",
        "The backup %s is missing or damaged." % backup,
        "%s is not back in its earlier state." % A,
        note,
        "Finish with these commands:",
    ]
    assert result["manual_steps"] == ["sudo bluevm-host rollback %s --abandon" % txid]
    # Only this step is not undone
    assert _statuses(env, txid) == ["undone", "undone", "undo-failed", "undone"]
    assert _read(env, A) == NEW_A.encode()
    make = _copies(env)
    _put(env, A, MARKER + "\nrepaired\n", 0o644)
    _run(env, *shlex.split(result["manual_steps"][0])[2:], "--yes")
    _agree(env, txid, "abandoned")
    _run(env, *MIXED)
    # With the backup back, or the very file, the rollback does the rest
    for path, mode in ((backup, 0o600), (A, 0o644)):
        env = make()
        if path == backup and how == "not a file":
            os.rmdir(_local(env, backup))
        _put(env, path, OLD_A, mode)
        _run(env, "rollback", txid, "--yes")
        assert fakes.host_tree(env.root) == start


#########################
# Signals, derived steps #
#########################


def _at_step(plan, index, method, action):
    """``plan`` whose step ``index`` calls action(env) at the start of ``method``"""
    step = plan.steps[index]
    work = getattr(step, method)

    def call(env, *args):
        action(env)
        return work(env, *args)

    setattr(step, method, call)
    return plan


def test_bluevm_txn_cancel(hosts, ops):
    # SIGTERM during step 1: the restore runs, and the text says why
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _at_step(
        _mixed(env), 1, "apply", lambda env: env.signal_guard.raise_at("rename", "SIGTERM")
    )
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    txid = _only_txid(env)
    assert obj["result"]["messages"] == ["Cancelled by SIGTERM; the previous state was restored."]
    assert fakes.host_tree(env.root) == start
    record = _record(env, txid)
    # Step 1 finished its work first: a running command is never cut short
    assert record["failure"] == {"step": 2, "error": "SIGTERM", "cancelled": True}
    assert _statuses(env, txid) == ["undone", "undone", "pending", "pending"]
    _agree(env, txid, "failed-restored")
    assert env.signal_guard.active == 0
    assert env.signal_guard.entered == 1


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_cancel_at_once(hosts):
    # A signal that comes as soon as the guard is in place is not lost
    env = hosts()
    start = fakes.host_tree(env.root)
    guard = env.signal_guard

    @contextlib.contextmanager
    def signalled():
        with guard():
            env.cancel = "SIGTERM"
            yield

    env.signal_guard = signalled
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert out.endswith("Cancelled by SIGTERM; the previous state was restored.\n")
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_cancel_at_the_end(hosts, ops):
    # The last safe point comes after the last step, before the final
    # verification: a signal during the last command still counts
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _at_step(
        _mixed(env), 3, "apply", lambda env: env.signal_guard.raise_at("fsync-dir", "SIGTERM")
    )
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert out.endswith("Cancelled by SIGTERM; the previous state was restored.\n")
    [txid] = fakes.txid_dirs(env.root)
    assert _record(env, txid)["failure"] == {"step": 3, "error": "SIGTERM", "cancelled": True}
    assert _statuses(env, txid) == ["undone"] * 4
    assert fakes.host_tree(env.root) == start

    # During that verification it is too late
    def plan(env):
        plan = _mixed(env)
        calls = []
        verify = plan.steps[0].verify_applied

        def verify_applied(env):
            calls.append(None)
            if len(calls) == 2:
                env.cancel = "SIGTERM"
            return verify(env)

        plan.steps[0].verify_applied = verify_applied
        return plan

    ops.plans["test-mixed"] = plan
    out = _run(env, *MIXED)
    assert env.cancel == "SIGTERM"
    assert "Cancelled" not in out


def test_bluevm_txn_cancel_twice(hosts, ops):
    # The second signal comes during the restore, which finishes first
    env = hosts()
    start = fakes.host_tree(env.root)

    def signals(env):
        env.signal_guard.raise_at("rename", "SIGTERM")
        env.signal_guard.raise_at("undo:1:undo", "SIGINT")

    ops.plans["test-mixed"] = lambda env: _at_step(_mixed(env), 1, "apply", signals)
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert obj["result"]["messages"] == [
        "Cancelled by SIGTERM; the previous state was restored.",
        "Interrupted; the restore finished first.",
    ]
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_signal_during_undo(hosts, ops):
    # Neither a restore after a failure nor a rollback stops for a signal
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _broken(_mixed(env), 3, "half")
    env.signal_guard.raise_at("undo:2:undo", "SIGHUP")
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert obj["result"]["messages"] == [
        "The change failed: It broke.",
        "The previous state was restored.",
        "Interrupted; the restore finished first.",
    ]
    assert fakes.host_tree(env.root) == start
    ops.plans["test-mixed"] = _mixed
    txid = _apply(env, *MIXED)
    env.signal_guard.raise_at("undo:3:undo", "SIGQUIT")
    obj = _json(env, "rollback", txid, "--yes")
    assert obj["result"]["messages"] == [
        "%s was rolled back." % txid,
        "Interrupted; the restore finished first.",
    ]
    assert fakes.host_tree(env.root) == start
    # With a problem the order is: what is wrong, the signal, the commands
    txid = _apply(env, *MIXED)
    env.faults = fakes.FaultPlan().at("undo:2:undone")
    env.faults.signals = env.signal_guard
    env.signal_guard.raise_at("undo:3:undo", "SIGINT")
    messages = _json(env, "rollback", txid, "--yes", wanted=7)["result"]["messages"]
    assert messages[0] == "The previous state was not restored completely:"
    assert messages[-2:] == [
        "Interrupted; the restore finished first.",
        "Finish with these commands:",
    ]


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_cancel_while_waiting(hosts):
    # Nothing has happened yet, so Ctrl+C need not wait for the lock: not in
    # a change, not in a rollback, and not when only the journal lags behind
    env = hosts()
    txid = _apply(env, *MIXED)
    _put_dir(env, ORPHAN)
    tree = fakes.tree_snapshot(env.root)
    sleep = env.sleep
    slept = env.monotonic.slept
    guarded = []

    def interrupted(seconds):
        sleep(seconds)
        guarded.append(env.signal_guard.active)
        if len(slept) == 5:
            env.cancel = "SIGINT"

    env.sleep = interrupted
    with _locked(env):
        for argv, state in (
            (OTHER_CHANGE, None),
            (("rollback", txid, "--yes"), "applied"),
            (("rollback", txid, "--abandon", "--yes"), "applied"),
            (("rollback", ORPHAN), "interrupted"),
        ):
            slept.clear()
            result = _json(env, *argv, wanted=hostcli.EXIT_FAILED_RESTORED)["result"]
            assert result["messages"] == ["Cancelled by SIGINT; nothing was changed."]
            assert result["state"] == state
            assert len(slept) == 5
    # Without the guard the signal would have ended the process
    assert set(guarded) == {1}
    assert fakes.tree_snapshot(env.root) == tree
    # A cancel of an earlier run does not reach the next one
    assert env.cancel == "SIGINT"
    _run(env, "rollback", txid, "--yes")


@pytest.mark.usefixtures("ops")
@pytest.mark.parametrize("abandon", [False, True])
def test_bluevm_txn_rollback_signals(hosts, abandon):
    # A signal at every point under the lock: before the record says that
    # the rollback began, nothing is changed, and after that it ends first
    env = hosts()
    start = fakes.host_tree(env.root)
    txid = _apply(env, *MIXED)
    done = fakes.host_tree(env.root)
    # Something that reconcile() removes, so that a point comes before that
    _put(env, txn.STATE_DIR + "/.bluevm-journal.json.0123abcd.tmp", "half of it")
    make = _copies(env)
    argv = ["rollback", txid, "--yes"] + ["--abandon"] * abandon
    cancelled = []
    for point in fakes.crash_points(make, argv):
        env = make()
        env.faults = _SignalPlan(point)
        env.faults.signals = env.signal_guard
        code, out, _err = fakes.run_cli(env, argv)
        state = fakes.record_state(env.root, txid)
        if code == hostcli.EXIT_OK:
            assert state == ("abandoned" if abandon else "rolled-back"), point
            assert (fakes.host_tree(env.root) == start) is not abandon, point
            late = out.endswith("Interrupted; the restore finished first.\n")
            assert late is bool(env.cancel and not abandon), point
        else:
            assert (code, state) == (hostcli.EXIT_FAILED_RESTORED, "applied"), point
            assert out.endswith("\nCancelled by SIGTERM; nothing was changed.\n"), point
            assert fakes.host_tree(env.root) == done, point
            assert point.window == "closed", point
            cancelled.append(point)
        shutil.rmtree(env.root)
    assert cancelled


def _with_reload(env):
    plan = _mixed(env)
    step = ReloadStep()
    return txn.Plan("test-mixed", plan.changes + [step.change()], plan.steps + [step])


def test_bluevm_txn_derived_step(hosts, ops, monkeypatch):
    # T-NF-09: after_undo_all() makes a mutating call under the step rule
    ops.kind(ReloadStep)
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-mixed", ("file:*", "dir:*", "reload"))
    calls = []
    run = fakes.FakeRestorecon.__call__

    def restorecon(self, argv, input_bytes):
        if argv[1] == "/etc/libvirt":
            calls.append((self.env.phase, getattr(self.env.active_step, "kind", None)))
        return run(self, argv, input_bytes)

    monkeypatch.setattr(fakes.FakeRestorecon, "__call__", restorecon)
    env = hosts()
    start = fakes.host_tree(env.root)
    ops.plans["test-mixed"] = lambda env: _broken(_with_reload(env), 4, "half")
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert fakes.host_tree(env.root) == start
    assert calls == [("apply", "test-reload"), ("undo", "test-reload")]
    ops.plans["test-mixed"] = _with_reload
    txid = _apply(env, *MIXED)
    assert _record(env, txid)["steps"][4]["derived"] is True
    # The derived step comes last in the preview, as it runs last
    changes = _json(env, "rollback", txid, "--dry-run")["plan"]["changes"]
    assert [item["id"] for item in changes][-2:] == ["dir:" + QEMU_D, "reload"]
    calls.clear()
    _run(env, "rollback", txid, "--yes")
    assert calls == [("undo", "test-reload")]
    assert fakes.host_tree(env.root) == start
    # Without the active step the same call is refused, and the record of
    # an undo that is not complete stays open
    txid = _apply(env, *MIXED)
    with monkeypatch.context() as patch:
        patch.setattr(ReloadStep, "careless", True)
        obj = _json(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert obj["result"]["messages"][1] == (
        "/usr/bin/restorecon /etc/libvirt would change the host outside a transaction step"
    )
    assert _statuses(env, txid) == ["undone"] * 4 + ["undo-failed"]
    _run(env, "rollback", txid, "--yes")
    _agree(env, txid, "rolled-back")
    # A problem of another step does not keep the derived one from its work
    txid = _apply(env, *MIXED)
    os.unlink(_local(env, txn.TxStore.txdir(txid) + "/backup/2-0.bin"))
    calls.clear()
    _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    assert calls == [("undo", "test-reload")]
    assert _statuses(env, txid) == ["undone", "undone", "undo-failed", "undone", "undone"]


class ForgivingStep(ReloadStep):
    """A step whose undo is done without the reload, as that of the hook is (section 5.4)"""

    kind = "test-forgiving"

    def after_undo_all(self, env, txdir):
        try:
            self._call(env)
        except hostrun.CommandError:
            self.messages.append("The test service did not reload.")


def test_bluevm_txn_reload_fails_in_undo(hosts, ops):
    # What a derived step puts into its messages is a note: neither the
    # restore nor the rollback fails because of it
    ops.kind(ForgivingStep)
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-mixed", ("file:*", "dir:*", "reload"))
    note = "The test service did not reload."

    def plan(env):
        plan = _mixed(env)
        step = ForgivingStep()
        return txn.Plan("test-mixed", plan.changes + [step.change()], plan.steps + [step])

    ops.plans["test-mixed"] = plan
    env = hosts()
    start = fakes.host_tree(env.root)
    fakes.FakeRestorecon.fail(env, "/etc/libvirt")
    result = _json(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)["result"]
    assert result["messages"][1:] == ["The previous state was restored.", note]
    assert (result["state"], result["manual_steps"]) == ("failed-restored", [])
    assert fakes.host_tree(env.root) == start
    fakes.FakeRestorecon.fail(env, "/etc/libvirt", failing=False)
    txid = _apply(env, *MIXED)
    fakes.FakeRestorecon.fail(env, "/etc/libvirt")
    result = _json(env, "rollback", txid, "--yes")["result"]
    assert result["messages"] == [note, "%s was rolled back." % txid]
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


def test_bluevm_txn_missing_simulator(hosts, ops, monkeypatch):
    # R2-tests-NF-C: the engine catches the AssertionError of the harness
    # like any other failure, but the violation list keeps it
    monkeypatch.delitem(fakes.SIMULATORS, "dracut", raising=False)
    env = hosts()
    start = fakes.host_tree(env.root)

    def dracut(env):
        env.runner.run([hostrun.resolve_tool(env, "dracut"), "--force"], mutating=True)

    ops.plans["test-mixed"] = lambda env: _at_step(_mixed(env), 2, "apply", dracut)
    count = len(fakes.violations())
    with fakes.expect_violations("simulator"):
        _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
        found = fakes.violations()[count:]
        assert [item.kind for item in found] == ["simulator"]
        assert "dracut" in found[0].detail
        with pytest.raises(AssertionError, match="harness violations"):
            fakes.check_violations(count)
    assert fakes.host_tree(env.root) == start


################################
# Package managers, containers #
################################


IMAGES = ("test-image", "--yes")


def test_bluevm_txn_images(hosts, ops):
    # The engine carries a step with parts of its own: per-kernel statuses
    # saved as they change, backups, and a rebuild after the other undos
    inspection = ops.images()
    env = hosts(prepare=_with_images)
    start = fakes.host_tree(env.root)
    obj = _json(env, *IMAGES)
    txid = obj["result"]["txid"]
    assert obj["result"]["messages"][-1] == "Restart required."
    assert env.inhibit.calls == [("shutdown:sleep", "bluevm-host is changing boot files")]
    assert (env.rpm_lock.taken, env.rpm_lock.held, env.inhibit.active) == (1, False, 0)
    # The first look, then once before each dracut call
    assert inspection.scans == [None, "apply", "apply"]
    record = _record(env, txid)
    assert [(item["kver"], item["status"]) for item in record["steps"][1]["kernels"]] == [
        ("6.1", "applied"),
        ("6.2", "applied"),
    ]
    assert b"dracut --force /boot/initramfs-6.2.img 6.2" in _read(
        env, txn.TxStore.txdir(txid) + "/logs/apply.log"
    )
    out = _run(env, "rollback", txid, "--yes")
    assert out.endswith("%s was rolled back.\nRestart required.\n" % txid)
    assert fakes.host_tree(env.root) == start
    # The backups have done their job
    assert os.listdir(_local(env, txn.TxStore.txdir(txid) + "/initramfs")) == []
    assert _record(env, txid)["reboot_required"] is True
    assert len(env.inhibit.calls) == 2
    # An operation that changes no boot file asks for nothing of that
    _run(env, *OTHER_CHANGE)
    assert len(env.inhibit.calls) == 2
    assert env.rpm_lock.taken == 2
    # So have those of a change that failed
    ops.plans["test-image"] = lambda env: _broken(_image_plan(env), 1, "verify")
    known = fakes.txid_dirs(env.root)
    _run(env, *IMAGES, wanted=hostcli.EXIT_FAILED_RESTORED)
    [txid] = set(fakes.txid_dirs(env.root)) - set(known)
    assert os.listdir(_local(env, txn.TxStore.txdir(txid) + "/initramfs")) == []


def test_bluevm_txn_environment(hosts, ops, monkeypatch):
    # What the engine sets in env ends with the run, and the active step
    # with the calls of that step: the bookkeeping between two undos must
    # not pass for the work of one
    ops.images()
    write = getattr(txn.TxStore, "_write_record")
    steps = []

    def write_record(store, record):
        if record["state"] in ("restoring", "rolling-back"):
            steps.append(store.env.active_step)
        write(store, record)

    monkeypatch.setattr(txn.TxStore, "_write_record", write_record)
    env = hosts(prepare=_with_images)
    names = ("package_scan", "log_command", "active_step", "phase", "inherit_fds")
    start = [getattr(env, name) for name in names]
    txid = _apply(env, *IMAGES)
    assert [getattr(env, name) for name in names] == start
    _run(env, "rollback", txid, "--yes")
    assert [getattr(env, name) for name in names] == start
    ops.plans["test-image"] = lambda env: _broken(_image_plan(env), 1, "half")
    _run(env, *IMAGES, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert [getattr(env, name) for name in names] == start
    assert len(steps) == 10
    assert set(steps) == {None}


def test_bluevm_txn_images_crash_matrix(hosts, ops):
    # A derived step with parts, whose progress is saved for each of them.
    # test_bluevm_txn_crash_matrix has every point inside a write of the
    # bookkeeping; here two of each are enough, before and after the rename.
    ops.images()
    matrix = fakes.CrashMatrix(lambda: hosts(prepare=_with_images), IMAGES, OTHER_CHANGE)
    for run in fakes.CrashMatrix.RUNS:
        points = [
            point
            for point in matrix.points(run)
            if point.path not in (_record_path(matrix.txid), txn.JOURNAL)
            or point.point in ("rename", "fsync-dir")
        ]
        assert {point.step for point in points if point.window == "open"} >= {0, 1}
        for point in points:
            matrix.check(run, point)


def test_bluevm_txn_package_manager_busy(hosts, ops):
    inspection = ops.images()
    env = hosts(prepare=_with_images)
    txid = _apply(env, *IMAGES)
    host = fakes.host_tree(env.root)
    known = fakes.txid_dirs(env.root)
    # One refusal, which names each program once, by its own name
    dracut = [(77, "dracut", None), (79, "dracut", "/usr/bin/bash")]
    for busy, text in (
        (dracut, "dracut is changing packages or boot files; wait until it finishes"),
        (
            [(78, "x\x1b", "/usr/bin/grubby (deleted)"), *dracut],
            "dracut and grubby are changing packages or boot files; wait until they finish",
        ),
    ):
        inspection.busy = busy
        for argv in (IMAGES, ("rollback", txid, "--yes")):
            assert _refusals(env, *argv) == [
                ("package-manager", text + ", then run the command again.", "")
            ]
    # The rpm lock alone tells whether a package manager installs something
    inspection.busy = []
    env.rpm_lock.busy = True
    for argv in (IMAGES, ("rollback", txid, "--yes")):
        assert _refusals(env, *argv) == [
            (
                "package-manager",
                "Another program holds the rpm transaction lock.",
                "A package manager, PackageKit or dnf5daemon is installing updates; wait until it "
                "finishes, then run the command again.",
            )
        ]
    assert fakes.host_tree(env.root) == host
    assert fakes.txid_dirs(env.root) == known
    _agree(env, txid, "applied")
    env.rpm_lock.busy = False
    _run(env, "rollback", txid, "--yes")
    # An operation that changes no boot file does not care
    inspection.busy = [(77, "dracut", None)]
    _run(env, *OTHER_CHANGE)


UPDATES_NOTE = (
    "Updates started in GNOME Software or with dnf in the meantime may have failed; start them "
    "again."
)


def test_bluevm_txn_package_programs(hosts, ops):
    # They may sit there for hours, or only read: one note, no refusal
    ops.images()
    env = hosts(prepare=_with_images)
    daemons = [(5, "packagekitd", None), (6, "dnf5daemon-serv", None)]
    commands = [(7, "dnf5", None), (8, "rpm", None)]
    for found, notes in (
        ({}, 0),
        ({"daemons": daemons}, 1),
        ({"commands": commands}, 1),
        ({"daemons": daemons, "commands": commands}, 1),
    ):
        ops.inspection(**found)
        messages = _json(env, *IMAGES)["result"]["messages"]
        assert messages[:notes] == [UPDATES_NOTE] * notes
        assert messages.count(UPDATES_NOTE) == notes
        messages = _json(env, "rollback", "--last", "--yes")["result"]["messages"]
        assert messages[:notes] == [UPDATES_NOTE] * notes
        assert messages.count(UPDATES_NOTE) == notes


def test_bluevm_txn_real_inspection(hosts, ops):
    # The same answers from hostinspect itself, over a fake /proc
    ops.images()
    ops.patch.setitem(sys.modules, hostinspect.__name__, hostinspect)
    env = hosts(prepare=_with_images)
    build = fakes.SysfsBuilder(env.root, env)

    def program(pid, comm):
        build.write("/proc/%d/comm" % pid, comm + "\n")
        build.write("/proc/%d/status" % pid, "Name:\t%s\nNSpid:\t%d\n" % (comm, pid))

    program(1, "systemd")
    assert UPDATES_NOTE not in _json(env, *IMAGES)["result"]["messages"]
    for pid, comm in ((5, "packagekitd"), (7, "dnf5")):
        program(pid, comm)
        messages = _json(env, *IMAGES)["result"]["messages"]
        assert messages.count(UPDATES_NOTE) == 1
        build.remove("/proc/%d" % pid)
    program(9, "kernel-install")
    [(code, message, _advice)] = _refusals(env, *IMAGES)
    assert code == "package-manager"
    assert message.startswith("kernel-install is changing packages or boot files; ")


def test_bluevm_txn_package_manager_appears(hosts, ops):
    # S-NF-07: during the apply it fails the step, during an undo it is
    # only logged, because half an undo is worse
    inspection = ops.images()
    env = hosts(prepare=_with_images)
    start = fakes.host_tree(env.root)

    def dracut(_env):
        inspection.busy = [(77, "dracut", None)]

    ops.plans["test-image"] = lambda env: _at_step(_image_plan(env), 1, "apply", dracut)
    out = _run(env, *IMAGES, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: dracut started to change packages or boot files." in out
    assert fakes.host_tree(env.root) == start
    # The backup is lost, so the undo has to call dracut itself
    inspection.busy = []

    def plan(env):
        plan = _broken(_image_plan(env), 1, "half")
        undo = plan.steps[1].undo

        def without_backup(env, txdir):
            dracut(env)
            for kernel in plan.steps[1].kernels:
                kernel["backup"] = None
            undo(env, txdir)

        plan.steps[1].undo = without_backup
        return plan

    ops.plans["test-image"] = plan
    out = _run(env, *IMAGES, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The previous state was restored." in out
    assert fakes.host_tree(env.root) == start
    assert inspection.scans[-2:] == ["undo", "undo"]


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_container(hosts):
    # The /etc and /boot of a container are not those of the host
    env = hosts()
    txid = _apply(env, *MIXED)
    build = fakes.SysfsBuilder(env.root, env)
    for marker in ("/run/.containerenv", "/.dockerenv"):
        build.container_marker(marker)
    for argv in (
        OTHER_CHANGE,
        ("rollback", txid, "--yes"),
        ("rollback", txid, "--abandon", "--yes"),
    ):
        before = fakes.tree_snapshot(env.root)
        assert _refusals(env, *argv) == [
            (
                "container",
                "bluevm-host is running inside a container (/run/.containerenv, /.dockerenv).",
                "Run it on the host.",
            )
        ]
        assert fakes.tree_snapshot(env.root) == before
    # With nothing to do, not even the bookkeeping is brought up to date
    _put_dir(env, ORPHAN)
    code, out, _err = fakes.assert_read_only(env, ["rollback", ORPHAN])
    text = "Nothing to do: %s stopped before it changed anything\n"
    assert (code, out) == (hostcli.EXIT_OK, text % ORPHAN)
    shutil.rmtree(_local(env, txn.TxStore.txdir(txid)))
    for option in ([], ["--abandon"]):
        code, out, _err = fakes.assert_read_only(env, ["rollback", txid, "--json", *option])
        codes = [item["code"] for item in json.loads(out)["plan"]["refusals"]]
        assert (code, codes) == (hostcli.EXIT_REFUSED, ["record-missing", "container"])


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_inspection_missing(hosts, monkeypatch):
    # An installation without the inspection module cannot tell whether it
    # runs in a container, so it changes nothing at all
    env = hosts()
    txid = _apply(env, *MIXED)
    before = fakes.tree_snapshot(env.root)
    load = importlib.import_module
    missing = hostinspect.__name__

    def without_it(name, package=None):
        if importlib.util.resolve_name(name, package) == missing:
            raise ModuleNotFoundError("No module named %r" % missing, name=missing)
        return load(name, package)

    monkeypatch.setattr(txn, "importlib", types.SimpleNamespace(import_module=without_it))
    for argv in (
        OTHER_CHANGE,
        ("rollback", txid, "--yes"),
        ("rollback", txid, "--abandon", "--yes"),
    ):
        _run(env, *argv, wanted=hostcli.EXIT_ERROR)
        assert fakes.tree_snapshot(env.root) == before


RESTORECON = "/usr/bin/restorecon"
NO_RESTORECON = (
    "no-restorecon",
    "restorecon is missing, or it is not a file in /usr/bin or /usr/sbin that only root can "
    "change. bluevm-host needs it for the SELinux labels of the files that it writes.",
    "Install restorecon with 'sudo dnf install policycoreutils'. If dnf says that it is installed "
    "already, run 'sudo dnf reinstall policycoreutils'.",
)


def test_bluevm_txn_no_restorecon(hosts, ops):
    # A refusal, not a change that fails half way
    _exits(ops)
    env = hosts()
    build = fakes.SysfsBuilder(env.root, env)
    build.remove(RESTORECON)
    for each in (env, _as_user(env)):
        for command, _yes in (MIXED, EXIT_A):
            for option in ("--dry-run", "--yes"):
                assert _refusals(each, command, option) == [NO_RESTORECON]
    assert not os.path.lexists(_local(env, txn.STATE_DIR))
    # bluevm-host does not run one that others can change
    build.write(RESTORECON, "", mode=0o777)
    assert _refusals(env, *MIXED) == [NO_RESTORECON]
    changes = _other(env).changes
    ops.plans["test-other"] = lambda env: txn.Plan("test-other", changes, satisfied=True)
    assert _run(env, *OTHER_CHANGE) == "Nothing to do.\n"
    # Without SELinux nobody needs it
    env = hosts(selinux="disabled")
    fakes.SysfsBuilder(env.root, env).remove(RESTORECON)
    _run(env, "rollback", _apply(env, *MIXED), "--yes")


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_no_restorecon_and_records(hosts):
    # What else is in the way stands before it
    env = _open_mixed(hosts())
    fakes.SysfsBuilder(env.root, env).remove(RESTORECON)
    user = _as_user(env)

    def codes(each):
        return [code for code, *_texts in _refusals(each, *OTHER_CHANGE)]

    for each in (env, user):
        assert codes(each) == ["open-transaction", "no-restorecon"]
    _put(env, txn.JOURNAL, "{", 0o644)
    assert codes(user) == ["no-restorecon"]
    os.chmod(_local(env, txn.STATE_DIR), 0o775)
    assert codes(env) == ["records-unreadable", "no-restorecon"]


def _needs_labels(env, *argv):
    """
    True when ``argv`` fails on this host without restorecon, or its way back
    does after dracut has failed: the engine refuses it then, and only then
    """
    fakes.SysfsBuilder(env.root, env).remove(RESTORECON)
    make = _copies(env)
    codes = []
    for mode in (None, "rename"):
        each = make()
        fakes.FakeDracut(each).script(mode)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(txn, "label_refusal", lambda _env, _plan: None)
            codes.append(fakes.run_cli(each, argv)[0])
    if codes == [hostcli.EXIT_OK] * 2:
        _run(make(), *argv)
        return False
    failed = (hostcli.EXIT_ERROR, hostcli.EXIT_FAILED_RESTORED, hostcli.EXIT_RESTORE_INCOMPLETE)
    assert codes[0] in failed or codes[1] == hostcli.EXIT_RESTORE_INCOMPLETE
    assert _refusals(make(), *argv) == [NO_RESTORECON]
    return True


def test_bluevm_txn_needs_labels(hosts, ops):
    # Not for what only goes or stays: an emergency exit works without restorecon
    _exits(ops)
    ops.images()
    stray = "/etc/modprobe.d/.bluevm-bluevm-vfio.conf.0123abcd.tmp"

    def tidy(env):
        return _plan("test-stray", env, [txn.FileStep(stray, remove=True)])

    ops.add("test-stray", tidy)
    env = hosts(prepare=_with_images)
    _put(env, stray, "")
    changes = (OTHER_CHANGE, EXIT_B, IMAGES, ("test-stray", "--yes"))
    created, removed, changed, tidied = [_apply(env, *argv) for argv in changes]
    make = _copies(env)
    needed = {
        MIXED: True,
        IMAGES: True,
        EXIT_A: False,
        ("rollback", created, "--yes"): False,
        ("rollback", removed, "--yes"): True,
        ("rollback", changed, "--yes"): True,
        ("rollback", changed, "--abandon", "--yes"): False,
        ("rollback", tidied, "--yes"): False,
    }
    assert {argv: _needs_labels(make(), *argv) for argv in needed} == needed
    # As long as there is no journal, the directories of the store get theirs
    for argv in needed:
        env = make()
        os.unlink(_local(env, txn.JOURNAL))
        assert _needs_labels(env, *argv), argv


@pytest.mark.parametrize("name", ["vfio", "hooks"])
def test_bluevm_txn_needs_labels_commands(tmp_path, monkeypatch, name):
    # The hook goes also without restorecon. With images nothing begins: when
    # dracut fails, their backups have to come back.
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    images = name == "vfio"
    if images:
        env = vfiotests.Hosts(tmp_path)(selinux="enforcing").env
        setup, remove = "setup-vfio", "remove-vfio"
    else:
        env = hooktests.Hosts(tmp_path)()
        setup, remove = "install-hooks", "remove-hooks"
    _run(env, setup, "--yes")
    make = _copies(env)
    txid = _only_txid(env)
    undo = ("rollback", txid, "--yes")
    assert _needs_labels(make(), remove, "--yes") == images
    assert _needs_labels(make(), *undo) == images
    # An undo that stopped behind its last image, which is back without the
    # label, or behind the hook, which is gone
    last = _image(vfiotests.OLD) if images else HOOK
    env = _crash(make(), undo, "fsync-dir", path=last)
    assert _needs_labels(env, *undo) == images
    if not images:
        # Somebody removed it with the command that remove-hooks prints
        env = make()
        os.unlink(_local(env, HOOK))
        assert not _needs_labels(env, *undo)
    env = make()
    _run(env, remove, "--yes")
    make = _copies(env)
    [removal] = [name for name in fakes.txid_dirs(env.root) if name != txid]
    assert _needs_labels(make(), setup, "--yes")
    assert _needs_labels(make(), "rollback", removal, "--yes")


def test_bluevm_txn_needs_labels_builds(tmp_path, monkeypatch):
    # Other programs built the images since, so there is nothing but dracut to
    # run. When it deletes an image and fails, the backup has to come back.
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    host = vfiotests.Hosts(tmp_path)(selinux="enforcing")
    txid = host.apply("setup-vfio", "--yes")
    make = _copies(host.env)

    def built(change):
        env = make()
        for kver in (vfiotests.OLD, vfiotests.NEW):
            image = fakes.FakeImage.read(env, _image(kver))
            change(image)
            _put(env, _image(kver), image.to_bytes())
        return env

    def lines(env, *argv):
        changes = _json(env, *argv, "--dry-run")["plan"]["changes"]
        return {(change["kind"], change["params"].get("undo")) for change in changes}

    env = built(lambda image: image.files.clear())
    assert lines(env, "setup-vfio") == {("initramfs", None)}
    assert _needs_labels(env, "setup-vfio", "--yes")
    env = built(lambda image: image.modules.append("ext4"))
    assert lines(env, "rollback", txid) == {("file", None), ("initramfs", "rebuild")}
    assert _needs_labels(env, "rollback", txid, "--yes")


#############
# Retention #
#############


def _kernel(env, txid, kver="6.1"):
    """The entry of a kernel in the record of ``txid``"""
    [step] = [step for step in _record(env, txid)["steps"] if step["kind"] == "initramfs"]
    [kernel] = [item for item in step["kernels"] if item["kver"] == kver]
    return kernel


def _images_of(env, txid):
    return sorted(os.listdir(_local(env, txn.TxStore.txdir(txid) + "/initramfs")))


def test_bluevm_txn_retention(hosts, ops):
    # SEC-16: only the newest applied record of a kernel keeps its image
    ops.images()
    env = hosts(prepare=_with_images)
    start = fakes.host_tree(env.root)
    first = _apply(env, *IMAGES)
    assert _images_of(env, first) == ["6.1.img", "6.2.img"]

    def only_61(_env):
        images = ImageStep(["6.1"])
        return txn.Plan("test-image", images.changes(), [images], reboot_required=True)

    ops.plans["test-image"] = only_61
    env.faults = fakes.FaultPlan(record=True)
    second = _apply(env, *IMAGES)
    assert _images_of(env, first) == ["6.2.img"]
    assert _images_of(env, second) == ["6.1.img"]
    kernel = _kernel(env, first)
    assert (kernel["backup"], kernel["pruned"]) == (None, True)
    kernel = _kernel(env, first, "6.2")
    assert (kernel["backup"], kernel["pruned"]) == ("initramfs/6.2.img", False)
    # First the record says so, then the file goes
    passed = [(item["point"], item["path"]) for item in env.faults.passed]
    marked = passed.index(("rename", _record_path(first)))
    gone = passed.index(("open-parent", txn.TxStore.txdir(first) + "/initramfs/6.1.img"))
    assert marked < gone
    out = _run(env, "history", first)
    assert "     Backup: pruned; a rollback builds the image again" in out.splitlines()
    # A crash between the two: the record never names a backup that may be
    # gone, and its rollback builds the image again
    make = _copies(env)
    env = make()
    _put(env, txn.TxStore.txdir(first) + "/initramfs/6.1.img", "old image")
    _run(env, "rollback", second, "--yes")
    assert _images_of(env, first) == ["6.2.img"]
    out = _run(env, "rollback", first, "--yes")
    assert "Rebuild /boot/initramfs-6.1.img (backup pruned)" in out
    assert "Restore /boot/initramfs-6.2.img" in out
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_retention_crash(hosts, ops):
    # Every point after the "applied" record of a second change
    ops.images()
    env = hosts(prepare=_with_images)
    start = fakes.host_tree(env.root)
    first = _apply(env, *IMAGES)
    make = _copies(env)
    points = [point for point in fakes.crash_points(make, IMAGES) if point.window == "closed"]
    assert len(points) > 30
    for point in points:
        env = make()
        env.faults = point.faults()
        fakes.run_cli(env, IMAGES, expect_crash=True)
        env = fakes.recover(env.faults.frozen)
        [second] = [txid for txid in fakes.txid_dirs(env.root) if txid != first]
        for kver in KVERS:
            backup = _kernel(env, first, kver)["backup"]
            assert backup is None or kver + ".img" in _images_of(env, first), point
        if fakes.journal_states(env)[second] == "applying":
            # The first rollback only corrects that
            _run(env, "rollback", second, "--yes", wanted=hostcli.EXIT_PLAN_CHANGED)
        _run(env, "rollback", second, "--yes")
        assert _images_of(env, second) == [], point
        _run(env, "rollback", first, "--yes")
        assert _images_of(env, first) == [], point
        assert fakes.host_tree(env.root) == start, point


def test_bluevm_txn_retention_catches_up(hosts, ops):
    # A crash before the older record was marked left two images of 6.1.
    # The next change, of 6.2 only, keeps the one of the later record:
    # that is rolled back first.
    ops.images()
    env = hosts(prepare=_with_images)
    start = fakes.host_tree(env.root)
    first = _apply(env, *IMAGES)
    env = _crash(env, IMAGES, "rename", path=_record_path(first))
    [second] = [txid for txid in fakes.txid_dirs(env.root) if txid != first]
    assert _record(env, second)["state"] == "applied"
    assert _images_of(env, first) == _images_of(env, second) == ["6.1.img", "6.2.img"]

    def only_62(_env):
        images = ImageStep(["6.2"])
        return txn.Plan("test-image", images.changes(), [images], reboot_required=True)

    ops.plans["test-image"] = only_62
    third = _apply(env, *IMAGES)
    images = [_images_of(env, txid) for txid in (first, second, third)]
    assert images == [[], ["6.1.img"], ["6.2.img"]]
    for txid in (third, second, first):
        _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start


def test_bluevm_txn_retention_abandoned(hosts, ops):
    # An abandoned record keeps its images for a repair by hand, and an
    # older applied one keeps them until something newer is applied
    ops.images()
    env = hosts(prepare=_with_images)
    first = _apply(env, *IMAGES)
    _run(env, "rollback", first, "--abandon", "--yes")
    second = _apply(env, *IMAGES)
    assert _images_of(env, first) == _images_of(env, second) == ["6.1.img", "6.2.img"]
    _run(env, "rollback", second, "--yes")
    assert _images_of(env, second) == []
    assert _images_of(env, first) == ["6.1.img", "6.2.img"]
    out = _run(env, "history", first)
    for kver in KVERS:
        path = "%s/initramfs/%s.img" % (txn.TxStore.txdir(first), kver)
        size = os.stat(_local(env, path)).st_size
        assert "  %s (%d B)" % (path, size) in out.splitlines()


def test_bluevm_txn_retention_fallback(hosts, ops):
    # R7-H-02: setup-vfio names 6.1 as its fallback, so the only image of
    # 6.1 without the configuration, which remove-vfio saved, is kept
    ops.images()

    def plan(name, kvers, fallback=None):
        def build(_env):
            images = ImageStep(kvers)
            fields = {"fallback": fallback} if name == "setup-vfio" else {}
            return txn.Plan(name, images.changes(), [images], record_fields=fields)

        return build

    for name in ("setup-vfio", "remove-vfio"):
        ops.add(name, None, ("initramfs:*",))
    env = hosts(prepare=_with_images)
    txids = []
    for name, kvers, fallback in (
        ("setup-vfio", ["6.2"], "6.1"),
        ("remove-vfio", KVERS, None),
        ("setup-vfio", ["6.1"], "6.2"),
    ):
        ops.plans[name] = plan(name, kvers, fallback)
        txids.append(_apply(env, name, "--yes"))
    assert [_images_of(env, txid) for txid in txids] == [[], ["6.1.img", "6.2.img"], ["6.1.img"]]
    # As soon as no applied setup-vfio names it, the rule is the usual one
    _run(env, "rollback", txids[0], "--abandon", "--yes")
    ops.plans["setup-vfio"] = plan("setup-vfio", ["6.1"], "rescue")
    txids.append(_apply(env, "setup-vfio", "--yes"))
    assert [_images_of(env, txid) for txid in txids[1:]] == [["6.2.img"], [], ["6.1.img"]]
    # What an older setup-vfio saved is no such image, fallback or not
    env = hosts(prepare=_with_images)
    txids = []
    for kver, fallback in (("6.1", "6.2"), ("6.2", "6.1"), ("6.1", "6.2")):
        ops.plans["setup-vfio"] = plan("setup-vfio", [kver], fallback)
        txids.append(_apply(env, "setup-vfio", "--yes"))
    assert [_images_of(env, txid) for txid in txids] == [[], ["6.2.img"], ["6.1.img"]]


##############
# Validation #
##############


# A field that is taken away
_GONE = object()


def _with(record, path, value):
    """A copy of the JSON ``record`` with ``value`` at ``path``"""
    data = copy.deepcopy(record)
    target = data
    for name in path[:-1]:
        target = target[name]
    if value is _GONE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return data


def _why_invalid(data, txid):
    """The text of the RecordInvalid for the JSON ``data``, or "valid" """
    try:
        txn.validate_record(data, txid)
    except txn.RecordInvalid as e:
        return str(e)
    return "valid"


@pytest.fixture(name="record")
def _record_of_every_kind(hosts, ops):
    """
    A record that the engine wrote. Its steps are a new directory, a new
    file, a changed one, a removed one and the images of two kernels.
    """
    ops.images()

    def plan(env):
        plan = _mixed(env)
        images = ImageStep(KVERS)
        changes = plan.changes + images.changes()
        return txn.Plan("test-image", changes, plan.steps + [images], reboot_required=True)

    ops.add("test-image", plan, ("dir:*", "file:*", "initramfs:*"))
    env = hosts(prepare=_with_images)
    # An image that is up to date after the change, whatever dracut did before
    return _record(env, _apply(env, *IMAGES))


HEX = "0123456789abcdef" * 4
KERNEL = ("steps", 4, "kernels", 0)


def test_bluevm_txn_validation(record):
    # SEC-31. The engine's own record is valid, and so are these variants.
    txid = record["txid"]
    assert _why_invalid(record, txid) == "valid"
    kver = "6.1~rc1+a^b_c-300.fc45.x86_64"
    for path, value in (
        (("fallback",), "rescue"),
        (("fallback",), kver),
        (("fallback",), None),
        (("argv",), _GONE),
        (("reboot_required",), None),
        # A field that this version does not know
        (("later",), {"x": [1, None]}),
        (("steps", 2, "marker"), None),
        (("steps", 2, "backup"), "backup/10-2.bin"),
        (("steps", 0, "created"), None),
        (("steps", 0, "after"), None),
        (KERNEL + ("image",), "/boot/initramfs-7.2.11-300.fc45.x86_64.img"),
        (KERNEL, {"kver": kver, "backup": "initramfs/%s.img" % kver}),
        (KERNEL, {"kver": "k" * 128, "backup": None}),
        (("steps", 4, "modaliases"), ["pci:v000010DEd*sv*bc03sc00i00", "pci:v10DE"]),
        (("steps", 4, "config_created"), True),
        (("steps", 4, "recovery"), {"text": "x", "inverse": ["grubby", "--args=x"]}),
        (("steps", 4, "seed_sha256"), HEX),
        (("steps", 4, "purpose"), "regenerate"),
        (("steps", 3, "untouched"), True),
        (("steps", 0, "half_made"), True),
    ):
        assert _why_invalid(_with(record, path, value), txid) == "valid", (path, value)


# (path in the record, values, part of the reason)
_BAD_RECORDS = [
    (("format",), (_GONE, None, True, 0, "1"), "it has no valid format number."),
    (("format",), (2, 1000), "it was created by a newer bluevm-host."),
    (("txid",), (_GONE, TXID, 5), "it belongs to another transaction."),
    (("operation",), (_GONE, "test-mixed", []), "it belongs to another transaction."),
    (("state",), (_GONE, "done", "interrupted", []), "its state is unknown."),
    (("created",), (_GONE, None, 20261221), "it does not say when it was created."),
    (("created",), ("yesterday", "2026-12-21T10:15:00Z\n"), "created is not a time."),
    (("applied_at",), (5, "2026-12-21"), "applied_at is not a time."),
    (("rolled_back_at",), (True,), "rolled_back_at is not a time."),
    (("abandoned_at",), ("",), "abandoned_at is not a time."),
    (("updated",), ([],), "updated is not a time."),
    (("reboot_required",), (1, "yes"), "it does not say whether a restart is needed."),
    (("argv",), ("setup-vfio", [1], [["x"]]), "its command is not a list of texts."),
    (
        ("fallback",),
        ("", "-6.1", "6.1\n", "a/b", "k" * 129, 5, True, ["rescue"]),
        "its fallback is not a kernel version.",
    ),
    (("steps",), (_GONE, None, {}, [1]), "it has no list of steps."),
    (("change_ids",), (_GONE, None, "file:" + A, [1]), "its change ids are not a sorted list."),
    (("change_ids",), (["file:b", "file:a"],), "its change ids are not a sorted list."),
    (("change_ids",), (["file:a", "file:a"],), "its change ids are not a sorted list."),
    (("change_ids",), ([],), "it has no change ids."),
    (("change_ids",), (["file:a", "kernel-args"],), "its change ids do not belong to test-image."),
    (("invalid_record",), ("record.json.invalid", "x", True), "it does not say what it replaced."),
    (("steps", 1, "index"), (_GONE, 0, 2), "its steps are not in order."),
    (("steps", 0, "kind"), (_GONE, None, "disk", []), "it was created by a newer bluevm-host."),
    (("steps", 0, "status"), (_GONE, "done", ["applied"]), "a step has an unknown status."),
    (
        ("steps", 1, "path"),
        (_GONE, None, 5, A + "/", "/etc/modprobe.d/../passwd"),
        "a step has no valid path.",
    ),
    (("steps", 1, "path"), ("bluevm-vfio.conf", A + "\0"), "is not an absolute path."),
    (("steps", 1, "path"), ("/etc/passwd",), "bluevm-host may not change /etc/passwd."),
    (("steps", 1, "path"), (A + "\n",), "bluevm-host may not change %s\\x0a." % A),
    # Allowed paths, but not for this
    (("steps", 1, "path"), ("/etc/kernel/cmdline", QEMU_D), "bluevm-host may not change"),
    (("steps", 0, "path"), ("/etc/libvirt", A), "bluevm-host may not change"),
    # blueVM's own bookkeeping is no step's business
    (("steps", 1, "path"), (txn.JOURNAL,), "bluevm-host may not change " + txn.JOURNAL),
    (("steps", 0, "path"), (txn.TRANSACTIONS,), "bluevm-host may not change"),
    (("steps", 0, "remove"), ("yes", 1, None), "whether it creates or removes."),
    (("steps", 1, "remove"), ("no", 0, None), "whether it creates or removes."),
    (("steps", 0, "mode"), (_GONE, None), "which mode it set."),
    (("steps", 1, "mode"), (_GONE, None), "does not say what it wrote."),
    (("steps", 1, "content_sha256"), (_GONE, None), "does not say what it wrote."),
    (("steps", 0, "created"), (1, "yes"), "does not say who made the directory."),
    (("steps", 2, "marker"), (5, ["x"]), "is not a text."),
    (("steps", 0, "before"), (_GONE, None), "does not say what was there before."),
    (("steps", 2, "before"), (_GONE, None), "does not say what was there before."),
    (("steps", 2, "before"), ({}, [], "x", {"exists": 1}), "step 2 cannot be read"),
    (("steps", 2, "before", "ftype"), (_GONE, "socket", []), "step 2 cannot be read"),
    (("steps", 2, "before", "ftype"), ("dir", "symlink"), "has no backup of the earlier file."),
    (("steps", 2, "before", "uid"), (_GONE, None), "step 2 cannot be read"),
    (("steps", 2, "before", "sha256"), (_GONE, None), "step 2 cannot be read"),
    (("steps", 2, "backup"), (_GONE, None), "has no backup of the earlier file."),
    (("steps", 3, "after"), (5,), "step 3 cannot be read"),
    (("steps", 4, "kernels"), (_GONE,), "step 4 cannot be read"),
]


def test_bluevm_txn_validation_refuses(record):
    txid = record["txid"]
    for path, values, text in _BAD_RECORDS:
        for value in values:
            assert text in _why_invalid(_with(record, path, value), txid), (path, value)
    for data in ([], None, "record", 1):
        assert _why_invalid(data, txid) == "it is not a JSON object."
    # An undone or failed step may have no "before": it never got that far
    data = _with(record, ("steps", 2, "before"), None)
    for status in ("pending", "failed", "undoing", "undone", "undo-failed"):
        assert _why_invalid(_with(data, ("steps", 2, "status"), status), txid) == "valid"
    # The record that --abandon wrote over an invalid one
    replaced = dict(
        _data(txid, "abandoned", change_ids=[]), invalid_record="record.json.invalid", steps=[]
    )
    assert _why_invalid(replaced, txid) == "valid"
    for name, value in (("steps", record["steps"]), ("change_ids", record["change_ids"])):
        text = "it replaced another record, but it has steps."
        assert _why_invalid(dict(replaced, **{name: value}), txid) == text
    # Of an operation that only a newer version knows, nothing else is valid
    data = _data(FUTURE_TXID, change_ids=["file:" + A])
    assert _why_invalid(data, FUTURE_TXID) == "its operation is unknown."
    replaced.update(txid=FUTURE_TXID, operation="future-thing")
    assert _why_invalid(replaced, FUTURE_TXID) == "valid"


# (field, values): refused wherever the field is in a step
_BAD_FIELDS = [
    (
        "backup",
        (
            "",
            5,
            "/etc/passwd",
            "../../../../etc/passwd",
            "backup/0.bin",
            "backup/0-0.bin\n",
            "backup/0-0.bin/../../x",
            "initramfs/.img",
            "initramfs/-6.1.img",
            "initramfs/../6.1.img",
            "logs/apply.log",
        ),
    ),
    ("config_created", (1, "yes")),
    ("derived", (1, "yes")),
    ("gid", (-1, "0", True)),
    ("half_made", (1, "yes")),
    (
        "image",
        (5, "", "/etc/passwd", "/boot/vmlinuz-6.1", "/boot/../etc/x", "boot/initramfs-x.img"),
    ),
    ("kernels", ({}, [5], [{}], [{"kver": None}])),
    ("kver", ("", "-6.1", "6 1", "6.1/..", "6.1\n", "k" * 129, 6)),
    ("modalias", ("", "usb:v1D6B", "pci:v10DE d2482", "pci:v10DE\n", 5)),
    ("modaliases", ("options x", ["pci:v10DE", "install x"], [5], {})),
    ("mode", (-1, 0o10000, "0644", True, "regenerate")),
    ("pruned", (1, "yes")),
    ("recovery", ("text", {"inverse": 5}, {"inverse": ["grubby", 5]}, {"text": {"x": "y"}})),
    ("sha256", ("", HEX[:-1], HEX + "\n", HEX.upper(), 5)),
    ("config_sha256", ("x",)),
    ("size", (-1, "5", False)),
    ("uid", (-1, "0", True)),
    ("untouched", (1, "yes")),
]


def test_bluevm_txn_validation_of_fields(record):
    txid = record["txid"]
    for name, values in _BAD_FIELDS:
        for value in values:
            text = "the step field %s has a value that is not valid: " % name
            # In the step itself, and in an object somewhere below it
            for path in (("steps", 4), ("steps", 4, "parts")):
                data = _with(record, ("steps", 4, "parts"), {})
                data = _with(data, path + (name,), value)
                assert text in _why_invalid(data, txid), (path, name, value)
    data = _with(record, KERNEL + ("backup",), "initramfs/6.2.img")
    assert _why_invalid(data, txid) == "the backup of a kernel is the image of another one."
    for value in (0.5, [1, {"x": 1e3}]):
        data = _with(record, ("steps", 4, "parts"), value)
        assert _why_invalid(data, txid) == "a step has a number that is not whole."
    # Text of a damaged record is safe to print
    data = _with(record, KERNEL + ("kver",), "\x1b[2J")
    assert "\x1b" not in _why_invalid(data, txid)


def test_bluevm_txn_parse_record(record):
    txid = record["txid"]
    data = json.dumps(record).encode()
    assert txn.parse_record(data, txid) == record
    for bad in (
        b"",
        b"{",
        b"\xff",
        data[:-1],
        data + b"{}",
        b"[" * 200000,
        data.replace(b'"format": 1', b'"format": 1.0'),
        data.replace(b'"format": 1', b'"later": NaN, "format": 1'),
        data.replace(b'"format": 1', b'"later": -Infinity, "format": 1'),
    ):
        with pytest.raises(txn.RecordInvalid, match="^it is not valid JSON: "):
            txn.parse_record(bad, txid)


def test_bluevm_txn_never_writes_an_invalid_record(hosts, ops):
    # A step with a bug in its to_json(). Nothing is written that could not
    # be read again, so the record on disk still serves the rollback.
    env = hosts()
    start = fakes.host_tree(env.root)

    def spoil(plan, when):
        step = plan.steps[1]
        if when == "from the start":
            step.marker = 5
            return plan
        return _at_step(plan, 1, "apply", lambda env: setattr(step, "marker", 5))

    ops.plans["test-mixed"] = lambda env: spoil(_mixed(env), "from the start")
    out = _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert "The change failed: the marker of a file step is not a text." in out
    [txid] = fakes.txid_dirs(env.root)
    assert _read(env, _record_path(txid)) is None
    assert fakes.host_tree(env.root) == start
    ops.plans["test-mixed"] = lambda env: spoil(_mixed(env), "later")
    obj = _json(env, *MIXED, wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    [txid] = fakes.txid_dirs(env.root)
    assert obj["result"]["state"] == "applying"
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "applying")
    _run(env, "rollback", txid, "--yes")
    assert fakes.host_tree(env.root) == start
    _agree(env, txid, "rolled-back")


# The record comes from standard input
_KINDS_CHILD = """
import json
import sys

from virtinst.bluevm import txn

early = [target.split(":")[0] for target in txn.STEP_KINDS.values()]
early = sorted(name for name in set(early) if name in sys.modules)
record = json.load(sys.stdin)
steps = txn.load_steps(txn.validate_record(record, record["txid"]))
print(json.dumps({"early": early, "steps": [step.to_json() for step in steps]}))
"""


def test_bluevm_txn_step_kinds():
    # T-07: a rollback imports only what the record needs. So a process that
    # imports nothing but txn can read a step of every kind.
    assert set(fakes.STEP_SAMPLES) == set(txn.STEP_KINDS)
    steps = [
        dict(sample, index=index)
        for index, (_kind, sample) in enumerate(sorted(fakes.STEP_SAMPLES.items()))
    ]
    txid = "20261221T101500Z-setup-vfio-0001"
    record = _data(txid, steps=steps)
    child = subprocess.run(
        [sys.executable, "-B", "-c", _KINDS_CHILD],
        input=json.dumps(record),
        capture_output=True,
        text=True,
        cwd=utils.TOPDIR,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == {"early": ["virtinst.bluevm.txn"], "steps": steps}
    for kind in txn.STEP_KINDS:
        found = txn.step_class(kind)
        assert issubclass(found, txn.Step)
        assert found.kind == kind


def _step_classes():
    """ "module:Class" for every subclass of txn.Step below virtinst/bluevm, from the sources"""
    classes = {}
    for path in glob.glob(os.path.join(utils.TOPDIR, "virtinst", "bluevm", "*.py")):
        relpath = os.path.relpath(path, utils.TOPDIR)
        if relpath in KNOWN_UNMAINTAINED:
            continue
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                target = "%s:%s" % (relpath[: -len(".py")].replace("/", "."), node.name)
                classes[target] = {ast.unparse(base).split(".")[-1] for base in node.bases}
    found = set()
    while True:
        parents = {"Step"} | {target.split(":")[1] for target in found}
        more = {target for target, bases in classes.items() if bases & parents}
        if more == found:
            return found
        found = more


def test_bluevm_txn_step_kinds_are_complete():
    found = _step_classes()
    assert {"virtinst.bluevm.txn:DirStep", "virtinst.bluevm.txn:FileStep"} <= found
    assert found == set(txn.STEP_KINDS.values())


######################
# History and checks #
######################


# After the start of the computer, and before it
NEWER = "20261221T093000Z-test-image-00af"
OPEN = "20261221T090000Z-test-other-00ae"


def _every_state(env):
    """
    Put a transaction of every kind into the store, as crashes, a package
    downgrade and a lost directory leave them; reconcile() has seen them
    """
    _put_journal(
        env,
        [_entry(FUTURE_TXID, "invalid"), _entry(LISTED, "interrupted"), _entry(LOST)],
    )
    _put_record(env, TXID, _data(TXID, "rolled-back"))
    _put_record(env, FUTURE_TXID, _data(FUTURE_TXID, format=2))
    _put_dir(env, ORPHAN)
    _put_record(env, OPEN, _data(OPEN, "applying", ["file:" + OTHER]))
    data = _data(NEWER, change_ids=["file:" + A], reboot_required=True)
    _put_record(env, NEWER, data)
    _reconcile(env)


HISTORY = """\
TXID                                OPERATION     STATE        CREATED               REBOOT
20261221T093000Z-test-image-00af    test-image    applied      2026-12-21T09:30:00Z  pending
20261221T090000Z-test-other-00ae    test-other    applying     2026-12-21T09:00:00Z
20261220T080003Z-test-mixed-00ad    test-mixed    lost         2026-12-20T08:00:03Z
20261220T080002Z-test-mixed-00ac    test-mixed    interrupted  2026-12-20T08:00:02Z
20261220T080001Z-test-mixed-00ab    test-mixed    interrupted  2026-12-20T08:00:01Z
20261220T080000Z-test-mixed-00aa    test-mixed    rolled-back  2026-12-20T08:00:00Z
20261220T080000Z-future-thing-00aa  future-thing  invalid      2026-12-20T08:00:00Z
"""


def test_bluevm_txn_history(hosts, ops):
    ops.images()
    env = hosts()
    for each in (env, _as_user(env)):
        found = fakes.assert_read_only(each, ["history"])
        # The records may be gone, and huge pages have none
        assert found == (
            hostcli.EXIT_OK,
            "No change is recorded. Reserved huge pages are shown by 'bluevm-host hugepages "
            "status'.\n",
            "",
        )
        assert _json(each, "history")["transactions"] == []
    _every_state(env)
    for each in (env, _as_user(env)):
        found = fakes.assert_read_only(each, ["history"])
        assert found == (hostcli.EXIT_OK, HISTORY, "")
        code, out, _err = fakes.assert_read_only(each, ["history", "--json"])
        obj = json.loads(out)
        assert (code, obj["exit"]) == (hostcli.EXIT_OK, hostcli.EXIT_OK)
        assert (obj["command"], obj["complete_view"]) == ("history", each.privileged)
        entries = {item["txid"]: item for item in obj["transactions"]}
        assert list(entries) == [line.split()[0] for line in HISTORY.splitlines()[1:]]
        assert entries[NEWER] == {
            "txid": NEWER,
            "operation": "test-image",
            "state": "applied",
            "created": "2026-12-21T09:30:00Z",
            "updated": "2026-12-21T09:30:00Z",
            "applied_at": "2026-12-21T09:30:00Z",
            "rolled_back_at": None,
            "abandoned_at": None,
            "reboot_required": True,
            "restart_pending": True,
        }
        assert [txid for txid, item in entries.items() if item["restart_pending"]] == [NEWER]
        assert entries[LOST] == {
            "txid": LOST,
            "operation": "test-mixed",
            "state": "lost",
            "created": "2026-12-20T08:00:03Z",
            "restart_pending": False,
        }
    # Only root can tell why a record is invalid
    assert "error" not in entries[FUTURE_TXID]
    entries = {item["txid"]: item for item in _json(env, "history")["transactions"]}
    assert entries[FUTURE_TXID]["error"] == "it was created by a newer bluevm-host."


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_history_before_reconcile(hosts):
    # R1-tests-NF-D: root sees what the directories say, whatever the
    # journal still lists
    env = hosts()
    _put_journal(env, [_entry(ORPHAN, "applying"), _entry(LOST)])
    _put_dir(env, ORPHAN)
    states = [
        {item["txid"]: item["state"] for item in _json(each, "history")["transactions"]}
        for each in (env, _as_user(env))
    ]
    assert states == [
        {LOST: "lost", ORPHAN: "interrupted"},
        {LOST: "applied", ORPHAN: "applying"},
    ]
    assert [entry["state"] for entry in txn.TxStore(env).entries()] == ["interrupted", "lost"]


def test_bluevm_txn_state_text():
    state = {"exists": True, "ftype": "file", "mode": 0o640, "uid": 0, "gid": 0, "size": 5}
    state["sha256"] = HEX
    assert txn.state_text(state) == "file 0640 root:root 5 B sha256:" + HEX
    assert txn.state_text(dict(state, gid=7)) == "file 0640 0:7 5 B sha256:" + HEX
    assert txn.state_text({"exists": False}) == "absent"
    # A step need not record every part
    assert txn.state_text({"sha256": HEX}) == "sha256:" + HEX
    assert txn.state_text(None) == "not recorded"


def test_bluevm_txn_history_details(hosts, ops):
    ops.images()

    def plan(env):
        plan = _mixed(env)
        images = ImageStep(KVERS)
        changes = plan.changes + images.changes()
        return txn.Plan("test-image", changes, plan.steps + [images], reboot_required=True)

    ops.add("test-image", plan, ("dir:*", "file:*", "initramfs:*"))
    env = hosts(prepare=_with_images, environ={"SUDO_UID": "1000"})
    txid = _apply(env, *IMAGES)
    record = _record(env, txid)
    code, out, err = fakes.assert_read_only(env, ["history", txid])
    assert (code, err) == (hostcli.EXIT_OK, "")
    txdir = txn.TxStore.txdir(txid)
    states = [
        {name: txn.state_text(step.get(name)) for name in ("before", "after")}
        for step in record["steps"]
    ]
    assert states[0]["after"] == "dir 0755 " + _owner()
    kernels = record["steps"][4]["kernels"]
    assert out.splitlines()[:23] == [
        "Transaction: " + txid,
        "Operation: test-image",
        "State: applied",
        "Created: " + record["created"],
        "Last change: " + record["applied_at"],
        "Restart: pending",
        "Command: bluevm-host test-image --yes --json",
        "Requested by user: 1000",
        "0. dir %s: applied" % QEMU_D,
        "   Before: absent",
        "   After: " + states[0]["after"],
        "1. file %s: applied" % HOOK,
        "   Before: absent",
        "   After: " + states[1]["after"],
        "2. file %s: applied" % A,
        "   Before: " + states[2]["before"],
        "   After: " + states[2]["after"],
        "   Backup: %s/backup/2-0.bin" % txdir,
        "3. file %s: applied" % B,
        "   Before: " + states[3]["before"],
        "   After: absent",
        "   Backup: %s/backup/3-0.bin" % txdir,
        "4. initramfs: applied",
    ]
    lines = out.splitlines()[23:]
    assert lines[0] == "   6.1: applied"
    assert lines[1].startswith("     Before: file 0600 ")
    assert lines[1].endswith("sha256:" + kernels[0]["before"]["sha256"])
    assert lines[2] == "     Backup: %s/initramfs/6.1.img" % txdir
    assert lines[3] == "   6.2: applied"
    files = ["backup/2-0.bin", "backup/3-0.bin", "initramfs/6.1.img", "initramfs/6.2.img"]
    files = [txdir + "/" + name for name in files + ["logs/apply.log"]]
    sizes = [os.stat(_local(env, path)).st_size for path in files]
    assert lines[6:] == ["Files:"] + ["  %s (%d B)" % item for item in zip(files, sizes)]
    obj = _json(env, "history", txid)
    assert obj["record"] == record
    assert obj["files"] == [{"path": path, "size": size} for path, size in zip(files, sizes)]
    assert obj["transaction"]["restart_pending"] is True
    assert "transactions" not in obj
    # Without root there is only the journal's line
    code, out, err = fakes.assert_read_only(_as_user(env), ["history", txid])
    assert code == hostcli.EXIT_NEEDS_ROOT
    assert out.splitlines() == [
        "Transaction: " + txid,
        "Operation: test-image",
        "State: applied",
        "Created: " + record["created"],
        "Last change: " + record["applied_at"],
        "Restart: pending",
    ]
    message = "Needs root to show the steps: run 'sudo bluevm-host history %s'." % txid
    assert message in err
    obj = _json(_as_user(env), "history", txid, wanted=hostcli.EXIT_NEEDS_ROOT)
    assert obj["error"] == {"code": "needs-root", "message": message}
    assert "record" not in obj
    assert "files" not in obj
    assert obj["transaction"]["state"] == "applied"


class RecoveryStep(ReloadStep):
    """A step with texts of its own for "history", as the kernel-argument step has them"""

    kind = "test-recovery"

    def to_json(self):
        inverse = ["grubby", "--update-kernel=ALL", "--args=a b"]
        recovery = {"text": "Remove a\x1b", "inverse": inverse}
        return dict(super().to_json(), recovery=recovery)

    def history_lines(self):
        return ["Entry 1: gone"]


def test_bluevm_txn_history_of_others(hosts, ops):
    env = hosts()
    # A failed one, with its cause and the recovery texts of its step
    ops.kind(RecoveryStep)
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-mixed", ("file:*", "dir:*", "reload"))

    def plan(env):
        plan = _mixed(env)
        step = RecoveryStep()
        plan = txn.Plan("test-mixed", [step.change()] + plan.changes, [step] + plan.steps)
        return _broken(plan, 4, "half")

    ops.plans["test-mixed"] = plan
    _run(env, *MIXED, wanted=hostcli.EXIT_FAILED_RESTORED)
    lines = _run(env, "history", _only_txid(env)).splitlines()
    assert lines[2] == "State: failed-restored"
    assert not [line for line in lines if line.startswith(("Last change", "Restart"))]
    index = lines.index("Failure: It broke.")
    assert lines[index + 1 : index + 5] == [
        "0. test-recovery: undone",
        "   Recovery: Remove a\\x1b",
        "   Undo by hand: cd / && sudo grubby --update-kernel=ALL '--args=a b'",
        "   Entry 1: gone",
    ]
    # An invalid one: why, and which files are there; there is no record to show
    _damaged(env, "unparsable")
    _put(env, _record_path(TXID) + ".invalid", "copy")
    lines = _run(env, "history", TXID).splitlines()
    assert lines[4].startswith("Problem: it is not valid JSON: ")
    assert lines[5:] == ["Files:", "  %s.invalid (4 B)" % _record_path(TXID)]
    obj = _json(env, "history", TXID)
    assert "record" not in obj
    assert obj["transaction"]["error"].startswith("it is not valid JSON: ")
    # No such transaction, for root and for others
    for each in (env, _as_user(env)):
        code, _out, err = fakes.assert_read_only(each, ["history", LOST])
        assert code == hostcli.EXIT_REFUSED
        assert "The record of %s is missing." % LOST in err
        obj = _json(each, "history", LOST, wanted=hostcli.EXIT_REFUSED)
        assert obj["error"]["code"] == "record-missing"
    # The id is an argument of a privileged command
    for text in ("../" + LOST, LOST + "\n", "--abandon", ""):
        assert fakes.run_cli(env, ["history", text])[0] == hostcli.EXIT_USAGE


def _setup_results(env, wanted):
    """The results of "setup-transactions", when "check" exits with ``wanted``"""
    code, out, _err = fakes.assert_read_only(env, ["check", "--setup-only", "--json"])
    assert code == wanted, out
    return [
        (item["status"], item["title"], item["detail"], item["advice"], item["action"])
        for item in json.loads(out)["results"]
        if item["id"] == "setup-transactions"
    ]


JOURNAL_NOTE = (
    "\nThis comes from the journal. After a crash it can be one state behind, or list as "
    "applying a transaction that stopped before it changed anything, until the next command "
    "that changes the host."
)


def test_bluevm_txn_check(hosts, ops):
    title = "Changes made by bluevm-host"
    env = hosts()
    for each in (env, _as_user(env)):
        assert _setup_results(each, hostcli.EXIT_OK) == [
            ("info", title, "No change is recorded.", None, None)
        ]
    for detail in ("1 transaction, finished", "2 transactions, all finished"):
        _apply(env, *MIXED)
        assert _setup_results(env, hostcli.EXIT_OK) == [("ok", title, detail, None, None)]
        assert _setup_results(_as_user(env), hostcli.EXIT_OK) == [
            ("ok", title, detail + JOURNAL_NOTE, None, None)
        ]
    ops.images()
    env = hosts()
    _every_state(env)
    advice = "sudo bluevm-host rollback %s"
    wanted = [
        (
            "error",
            "Unfinished change %s (test-other, applying)" % OPEN,
            "Only the hugepages commands work until this change is undone. If bluevm-host is "
            "still running, wait until it has finished.",
            "Run '%s', or after a repair by hand '%s --abandon'." % (advice % OPEN, advice % OPEN),
            "rollback",
        ),
        (
            "error",
            "Unreadable record " + FUTURE_TXID,
            "it was created by a newer bluevm-host.",
            "Run '%s --abandon'." % (advice % FUTURE_TXID),
            None,
        ),
        (
            "info",
            "The record of %s is missing" % LOST,
            GUIDE,
            None,
            None,
        ),
        (
            "info",
            LISTED + " stopped before it changed anything",
            "There is nothing to undo.",
            None,
            None,
        ),
        (
            "info",
            ORPHAN + " stopped before it changed anything",
            "There is nothing to undo.",
            None,
            None,
        ),
    ]
    assert _setup_results(env, hostcli.EXIT_CHECK_ERRORS) == wanted
    # The journal does not know why a record is invalid
    unknown = "bluevm-host cannot tell what this transaction changed."
    wanted[1] = (*wanted[1][:2], unknown, *wanted[1][3:])
    assert _setup_results(_as_user(env), hostcli.EXIT_CHECK_ERRORS) == [
        (status, title, detail + JOURNAL_NOTE, advice, action)
        for status, title, detail, advice, action in wanted
    ]
    # Nobody is sent into a restart while a change is half done; that comes after it
    restart = (
        "warning",
        "Restart to apply test-image",
        "%s changed the host at 2026-12-21T09:30:00Z, after the last start of the computer."
        % NEWER,
        "Restart the computer.",
        None,
    )
    _run(env, "rollback", FUTURE_TXID, "--abandon", "--yes")
    assert restart not in _setup_results(env, hostcli.EXIT_CHECK_ERRORS)
    _run(env, "rollback", OPEN, "--yes")
    assert _setup_results(env, hostcli.EXIT_CHECK_WARNINGS) == [restart] + wanted[2:]


def test_bluevm_txn_check_restart_beside(hosts, ops):
    # A record that only cannot be read is no half of a change, so the
    # restart does not wait for it (owner-10)
    ops.images()
    env = hosts(prepare=_with_images)
    _apply(env, *IMAGES)
    _damaged(env, "unparsable")
    titles = [item[1] for item in _setup_results(env, hostcli.EXIT_CHECK_ERRORS)]
    assert titles == ["Unreadable record " + TXID, "Restart to apply test-image"]


# What works beside an unfinished change, by its operation
BESIDE = {
    "setup-iommu": "remove-hooks, remove-vfio and the hugepages commands",
    "setup-vfio": "remove-hooks and the hugepages commands",
    "remove-vfio": "remove-hooks and the hugepages commands",
    "install-hooks": "remove-vfio and the hugepages commands",
    "remove-hooks": "remove-vfio and the hugepages commands",
    "setup-vfio install-hooks": "the hugepages commands",
}


@pytest.mark.parametrize("unfinished", list(BESIDE))
def test_bluevm_txn_check_beside(hosts, unfinished):
    # owner-10: the check names what works, for each unfinished change
    env = hosts()
    entries = []
    for number, operation in enumerate(unfinished.split()):
        txid = "2026122%dT080000Z-%s-00aa" % (number, operation)
        change_id = txn.OPERATION_CHANGE_IDS[operation][0]
        if operation == "setup-vfio":
            # Only an image was left to build: the class has a pattern for its id
            change_id = "initramfs:7.2.11"
        entries.append(_data(txid, "applying", [change_id]))
        _put_record(env, txid, entries[-1])
    _reconcile(env)
    for each in (env, _as_user(env)):
        results = _setup_results(each, hostcli.EXIT_CHECK_ERRORS)
        assert len(results) == len(entries)
        for _status, _title, detail, _advice, _action in results:
            text = "Only %s work until this change is undone. " % BESIDE[unfinished]
            assert detail.startswith(text)


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_txn_check_while_running(hosts, ops, monkeypatch, euid):
    # "check" cannot tell a running change from one that a crash left. It
    # does not try the lock, which could make the other one fail.
    env = hosts()
    found = []
    tried = []

    def look(env):
        with monkeypatch.context() as patch:
            patch.setattr(fcntl, "flock", lambda *args: tried.append(args))
            other = fakes.make_env(env.root, root=env.root, euid=euid, clock=env.clock)
            found.extend(_setup_results(other, hostcli.EXIT_CHECK_ERRORS))

    ops.plans["test-other"] = lambda env: _at_step(_other(env), 0, "apply", look)
    txid = _apply(env, *OTHER_CHANGE)
    title = "Unfinished change %s (test-other, applying)" % txid
    assert [item[:2] for item in found] == [("error", title)]
    assert "If bluevm-host is still running, wait until it has finished." in found[0][2]
    assert tried == []


def test_bluevm_txn_check_notes(hosts):
    # A complete answer is a note, which the summary line does not count. What
    # a lost record changed, and a journal that is not readable, stay open.
    env = hosts()
    assert [item.note for item in txncmd.check_transactions(env, None)] == [True]
    _put_journal(env, [_entry(LISTED, "interrupted"), _entry(LOST, "lost")])
    for each in (env, _as_user(env)):
        notes = {item.title: item.note for item in txncmd.check_transactions(each, None)}
        assert notes == {
            LISTED + " stopped before it changed anything": True,
            "The record of %s is missing" % LOST: False,
        }
    _put(env, txn.JOURNAL, "{", 0o644)
    assert [item.note for item in txncmd.check_transactions(_as_user(env), None)] == [False]


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_journal_unreadable_for_users(hosts):
    # Root reads the records; everybody else only knows that something is there
    env = hosts()
    txid = _apply(env, *MIXED)
    _put(env, txn.JOURNAL, "{", 0o644)
    assert [item[0] for item in _setup_results(env, hostcli.EXIT_OK)] == ["ok"]
    assert txid in _run(env, "history")
    user = _as_user(env)
    problem = txn.JOURNAL + " is not valid: "
    [(status, _title, detail, _advice, _action)] = _setup_results(user, hostcli.EXIT_OK)
    assert (status, detail.partition(problem)[0]) == ("info", "Needs root to check: ")
    for argv in (["history"], ["history", txid]):
        code, out, err = fakes.assert_read_only(user, argv)
        assert (code, out) == (hostcli.EXIT_NEEDS_ROOT, "")
        assert "Needs root to list the transactions: " + problem in err
        assert _json(user, *argv, wanted=hostcli.EXIT_NEEDS_ROOT)["error"]["code"] == "needs-root"


###################
# Restart pending #
###################


def _restarts(env):
    """
    The titles of the warnings of "check" and the transactions with a
    pending restart in "history", the same with and without root
    """
    found = []
    for each in (env, _as_user(env)):
        _code, out, _err = fakes.run_cli(each, ["check", "--setup-only", "--json"])
        titles = [
            item["title"]
            for item in json.loads(out)["results"]
            if (item["id"], item["status"]) == ("setup-transactions", "warning")
        ]
        lines = _run(each, "history").splitlines()[1:]
        listed = [line.split()[0] for line in lines if line.split()[-1] == "pending"]
        entries = _json(each, "history")["transactions"]
        assert [item["txid"] for item in entries if item["restart_pending"]] == listed
        found.append((titles, listed))
    assert found[0] == found[1]
    return found[0]


def _reboot(env):
    fakes.SysfsBuilder(env.root, env).simulate_reboot(env.clock())


def test_bluevm_txn_restart_pending(hosts, ops, monkeypatch):
    # R5-S-01, R6-T-02
    monkeypatch.setattr(fakes, "REBOOT_RULES", [])
    ops.images()
    env = hosts(prepare=_with_images)
    assert _restarts(env) == ([], [])
    txid = _apply(env, *IMAGES)
    assert _restarts(env) == (["Restart to apply test-image"], [txid])
    # The preview of its rollback has the same facts (owner-09)
    [entry] = _json(env, "history")["transactions"]
    assert entry["restart_pending"] is True
    assert _json(env, "rollback", "--last", "--dry-run")["transaction"] == entry
    # The rollback of a restart-pending change is one too: blueVM cannot
    # know whether a restart came in between (R7-T-09)
    make = _copies(env)
    title = "Restart to apply the rollback of %s (test-image)" % txid
    for restart in (False, True):
        env = make()
        if restart:
            _reboot(env)
            assert _restarts(env) == ([], [])
        _run(env, "rollback", txid, "--yes")
        assert _record(env, txid)["reboot_required"] is True
        assert _restarts(env) == ([title], [txid])
        _reboot(env)
        assert _restarts(env) == ([], [])
    # Changes that need no restart need none for their rollback either
    env = make()
    _reboot(env)
    other = _apply(env, *MIXED)
    assert _restarts(env) == ([], [])
    _run(env, "rollback", other, "--yes")
    assert _record(env, other)["reboot_required"] is False
    assert _restarts(env) == ([], [])
    # After a repair by hand blueVM does not know what is there
    env = make()
    _run(env, "rollback", txid, "--abandon", "--yes")
    assert _record(env, txid)["reboot_required"] is True
    assert _restarts(env) == ([], [])
    # What was undone decides: a crash came before the first image
    env = _crash(hosts(prepare=_with_images), IMAGES, "rename", path=A)
    txid = _only_txid(env)
    assert _record(env, txid)["reboot_required"] is True
    assert "Restart" not in _run(env, "rollback", txid, "--yes")
    assert _statuses(env, txid) == ["undone", "pending"]
    assert _record(env, txid)["reboot_required"] is False
    assert _restarts(env) == ([], [])
    # A failed change put everything back
    env = hosts(prepare=_with_images)
    ops.plans["test-image"] = lambda env: _broken(_image_plan(env), 1, "verify")
    _run(env, *IMAGES, wanted=hostcli.EXIT_FAILED_RESTORED)
    assert _record(env, _only_txid(env))["reboot_required"] is True
    assert _restarts(env) == ([], [])


def test_bluevm_txn_boot_time(hosts, ops):
    # A boot time that cannot be read hides nothing
    ops.images()
    env = hosts(prepare=_with_images)
    txid = _apply(env, *IMAGES)
    now = int(fakes.FIXED_NOW.timestamp())
    assert txncmd.boot_time(env) == now - 3600
    for text in ("cpu 1\n", "btime\n", "btime x\n", "btime -5\n", ""):
        _put(env, "/proc/stat", text, 0o444)
        assert txncmd.boot_time(env) is None
        assert _restarts(env)[1] == [txid]
    os.unlink(_local(env, "/proc/stat"))
    assert txncmd.boot_time(env) is None


def test_bluevm_txn_last_change():
    # R6-T-01, R6-H-01: by the time of the change, never by the txid
    def record(number, state, **fields):
        txid = "20261221T08000%dZ-test-mixed-00aa" % number
        times = {"applied_at": "2026-12-21T09:00:00Z", "reboot_required": True}
        return _data(txid, state, **dict(times, **fields))

    def time(seconds):
        return "2026-12-21T10:00:%02dZ" % seconds

    records = [
        # Two changes that were rolled back in reverse order, so the older
        # one changed the host last; the third one at the same time
        record(1, "rolled-back", rolled_back_at=time(9)),
        record(2, "rolled-back", rolled_back_at=time(5)),
        record(3, "applied", applied_at=time(5)),
        record(4, "abandoned", abandoned_at=time(30)),
        record(5, "failed-restored"),
        record(6, "applied", applied_at=time(7), reboot_required=False),
    ]
    records += [record(7, state) for state in txn.OPEN_STATES]
    others = [
        {"txid": record(8, "applied")["txid"], "operation": "test-mixed", "state": state}
        for state in ("invalid", "interrupted", "lost")
    ]
    btime = int(fakes.FIXED_NOW.timestamp()) - 15 * 60
    assert txn.last_change(records[0]) == time(9)
    for entries in (records + others, [txn.journal_entry(item) for item in records] + others):
        assert [txn.last_change(entry) for entry in entries] == [
            time(9),
            time(5),
            time(5),
            time(30),
            None,
            time(7),
        ] + [None] * (len(txn.OPEN_STATES) + 3)

        def numbers(found):
            return [int(entry["txid"][14]) for entry in found]

        assert numbers(txn.restart_pending(entries, btime)) == [1, 3, 2]
        assert numbers(txn.restart_pending(entries, None)) == [1, 3, 2]
        # Only what came after the start of the computer
        assert numbers(txn.restart_pending(entries, btime + 5)) == [1]
        assert numbers(txn.restart_pending(entries, btime + 9)) == []
        assert numbers([txn.latest_change(entries, ["test-mixed"])]) == [4]
        assert numbers([txn.latest_change(entries[:3], ["test-mixed", "x"])]) == [1]
        # Ties go to the later txid (R7-T-08)
        assert numbers([txn.latest_change(entries[1:3], ["test-mixed"])]) == [3]
        assert numbers([txn.latest_change(entries[2:0:-1], ["test-mixed"])]) == [3]
        assert txn.latest_change(entries[4:5] + entries[6:], ["test-mixed"]) is None
        assert txn.latest_change(entries, ["test-other"]) is None


##################
# Rollback notes #
##################


class NoteStep(ReloadStep):
    kind = "test-note"
    notes = ["After the restart nothing is as it was."]

    def undo_notes(self, env):
        return self.notes


def test_bluevm_txn_rollback_notes(hosts, ops, monkeypatch):
    # R5-tests-F-03
    ops.kind(NoteStep)
    ops.kind(ReloadStep)
    ops.patch.setitem(txn.OPERATION_CHANGE_IDS, "test-mixed", ("file:*", "dir:*", "reload"))

    def plan(env):
        plan = _mixed(env)
        steps = [NoteStep(), ReloadStep(), NoteStep()]
        return txn.Plan("test-mixed", plan.changes + [steps[0].change()], plan.steps + steps)

    ops.plans["test-mixed"] = plan
    env = hosts()
    txid = _apply(env, *MIXED)
    argv = ["rollback", txid, "--dry-run"]
    [note] = NoteStep.notes
    code, out, _err = fakes.assert_read_only(env, argv)
    assert (code, out.count(note)) == (hostcli.EXIT_OK, 1)
    with_note = _json(env, *argv)["plan"]
    assert with_note["notes"] == [note]
    monkeypatch.setattr(NoteStep, "notes", [note, "Another one."])
    assert _json(env, *argv)["plan"]["notes"] == [note, "Another one."]
    # A step that never ran has nothing to say
    other = _open_mixed(hosts())
    argv_other = ["rollback", _only_txid(other), "--dry-run"]
    assert _json(other, *argv_other)["plan"]["notes"] == []
    # Without notes: the same changes, so the same digest
    monkeypatch.setattr(NoteStep, "undo_notes", txn.Step.undo_notes)
    without = _json(env, *argv)["plan"]
    assert without["notes"] == []
    assert without["digest"] == with_note["digest"]


@pytest.mark.usefixtures("ops")
def test_bluevm_txn_logs(hosts):
    # Every run adds to the log of its phase
    env = hosts()
    env.faults.at("undo:0:undo")
    txid = _apply(env, *MIXED)
    top = txn.TxStore.txdir(txid) + "/logs/"
    applied = _read(env, top + "apply.log").decode()
    assert "$ /usr/bin/restorecon %s\nstatus 0, " % A in applied
    assert _mode(env, top + "apply.log") == 0o600
    assert _mode(env, top[:-1]) == 0o700
    _run(env, "rollback", txid, "--yes", wanted=hostcli.EXIT_RESTORE_INCOMPLETE)
    first = _read(env, top + "undo.log").decode()
    assert "$ /usr/bin/restorecon %s\n" % A in first
    _run(env, "rollback", txid, "--yes")
    second = _read(env, top + "undo.log").decode()
    assert second.startswith(first)
    assert len(second) > len(first)
    assert _read(env, top + "apply.log").decode() == applied
