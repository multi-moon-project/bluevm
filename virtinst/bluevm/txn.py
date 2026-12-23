# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The transactions of bluevm-host: plans, steps, the state store and the
engine that applies a plan, restores after a failure and rolls back.

A plan lists changes for the reader and steps that make them. The engine
writes a record to /var/lib/bluevm before the first step and saves every
status change, so a crash at any point leaves a record that says what may
have changed. The undo of a step compares the host with the recorded
states, so it can run again after any interruption.

The journal is a summary of the records that everybody may read. Only
TxStore writes the two, and TxStore.reconcile() brings the journal up to
date after a crash between them.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 5.3 to 5.6, has the design.
"""

import contextlib
import datetime
import difflib
import errno
import fcntl
import fnmatch
import hashlib
import importlib
import json
import os
import re
import shlex
import stat

from ..logger import log
from . import hostcli
from . import hostrun
from . import hostwrite
from .hostfs import HostFS, tripwire_armed
from .hostrun import printable
from .hostwrite import FileState, HostWriteError

# Readers refuse higher formats; a lower one would need a migration, and
# none exists yet
RECORD_FORMAT = 1
JOURNAL_FORMAT = 1

STATE_DIR = "/var/lib/bluevm"
JOURNAL = STATE_DIR + "/journal.json"
TRANSACTIONS = STATE_DIR + "/transactions"
RUN_DIR = "/run/bluevm"
SETUP_LOCK = RUN_DIR + "/setup.lock"
RECORD_NAME = "record.json"
INVALID_NAME = "record.json.invalid"

LOCK_TIMEOUT = 30
_LOCK_POLL = 0.1
# Why HostWriter leaves something alone that is not what a step expected
_FOREIGN_REASONS = ("changed", "missing", "unsafe-path")

# Attempts to find a transaction directory that does not exist yet
_TXID_TRIES = 100
_TXID_TIME = "%Y%m%dT%H%M%SZ"

# States of a record. An open one is unfinished and blocks other changes.
OPEN_STATES = ("applying", "restoring", "rolling-back", "restore-failed", "rollback-failed")
CLOSED_STATES = ("rolled-back", "failed-restored", "abandoned")
RECORD_STATES = OPEN_STATES + ("applied",) + CLOSED_STATES
# The journal and TxStore.entries() also know transactions without a valid
# record: "interrupted" and "lost" are closed, "invalid" blocks
JOURNAL_STATES = RECORD_STATES + ("interrupted", "lost", "invalid")
STEP_STATUSES = (
    "pending",
    "snapshotted",
    "applying",
    "applied",
    "failed",
    "undoing",
    "undone",
    "undo-failed",
)

_VFIO_IDS = (
    "file:/etc/modprobe.d/bluevm-vfio.conf",
    "file:/etc/dracut.conf.d/bluevm-vfio.conf",
    "initramfs:*",
)
_HOOK_IDS = (
    "dir:/etc/libvirt/hooks",
    "dir:/etc/libvirt/hooks/qemu.d",
    "strays:/etc/libvirt/hooks/qemu.d",
    "file:/etc/libvirt/hooks/qemu.d/bluevm",
)
# The change ids that each operation can have, as fnmatch patterns. A
# record that cannot be read blocks like one that holds its whole class.
OPERATION_CHANGE_IDS = {
    "setup-iommu": ("kernel-args",),
    "setup-vfio": _VFIO_IDS,
    "remove-vfio": _VFIO_IDS,
    "install-hooks": _HOOK_IDS + ("service-reload",),
    "remove-hooks": _HOOK_IDS,
    "setup-looking-glass": (
        "dir:/usr/local/lib/tmpfiles.d",
        "file:/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf",
        "shared-memory:/dev/shm/looking-glass",
    ),
}
# These run beside an open or invalid record that they do not overlap
EMERGENCY_EXITS = ("remove-hooks", "remove-vfio")

# Step kind -> "module:Class" (coordinator-owned registry, one line per
# slice), imported only when a record or a plan needs it
STEP_KINDS = {
    "dir": "virtinst.bluevm.txn:DirStep",
    "file": "virtinst.bluevm.txn:FileStep",
    "hook": "virtinst.bluevm.hooks:HookStep",
    "initramfs": "virtinst.bluevm.vfio:InitramfsStep",
    "kernel-args": "virtinst.bluevm.bootargs:KernelArgsStep",
    "service-reload": "virtinst.bluevm.hooks:ServiceReloadStep",
    "shared-memory": "virtinst.bluevm.lgsetup:SharedMemoryStep",
}
# Steps of these kinds change kernel arguments or initramfs images: a
# package manager and a shutdown must wait for them (section 5.1)
BOOT_KINDS = ("initramfs", "kernel-args")

# What a plan may add to its record besides the steps
_RECORD_FIELDS = ("fallback", "from_source")
_SUMMARY_FIELDS = (
    "txid",
    "operation",
    "state",
    "created",
    "updated",
    "applied_at",
    "rolled_back_at",
    "abandoned_at",
    "reboot_required",
)
_TIME_FIELDS = ("created", "updated", "applied_at", "rolled_back_at", "abandoned_at")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_TXID_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-([a-z][a-z-]{2,30})-[0-9a-f]{4}")
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_KVER_RE = re.compile(r"[0-9A-Za-z._+~^][0-9A-Za-z._+~^-]{0,127}")
_MODALIAS_RE = re.compile(r"pci:[0-9A-Za-z*]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_BACKUP_RE = re.compile(r"backup/[0-9]+-[0-9]+\.bin")
_TEMP_PATTERN = hostwrite.TEMP_PREFIX + "*" + hostwrite.TEMP_SUFFIX

# How to remove by hand what an operation leaves (section 11.6), for a
# record that cannot be read. Commands are never translated.
_REMOVE_VFIO = (
    "sudo rm -f /etc/modprobe.d/bluevm-vfio.conf /etc/dracut.conf.d/bluevm-vfio.conf"
    " && sudo dracut --regenerate-all --force"
)
_REMOVE_HOOK = "sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm"
MANUAL_REMOVAL = {
    "setup-vfio": _REMOVE_VFIO,
    "remove-vfio": _REMOVE_VFIO,
    "install-hooks": _REMOVE_HOOK,
    "remove-hooks": _REMOVE_HOOK,
    "setup-looking-glass": (
        "sudo rm -f /usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf /dev/shm/looking-glass"
    ),
}


##############
# Exceptions #
##############


class StepFailed(Exception):
    """A step could not make, verify or undo its change; the text is translated"""


class RecordInvalid(Exception):
    """A record.json that fails the validation of section 5.6; the text says why"""


class JournalUnreadable(Exception):
    """journal.json exists, but it cannot be read or is not valid"""


class LockBusy(Exception):
    """Another process holds the setup lock"""


########################
# Plan, Change, result #
########################


class Change:
    """
    One line of a plan. ``change_id`` is stable, such as
    "file:/etc/modprobe.d/bluevm-vfio.conf". ``params`` are JSON values
    without floats, never translated; ``summary`` is translated;
    ``details`` are lines that only root can see.
    """

    __slots__ = ("change_id", "kind", "action", "target", "params", "summary", "diff", "details")

    def __init__(
        self, change_id, kind, action, target, params=None, summary="", diff="", details=()
    ):
        self.change_id = change_id
        self.kind = kind
        self.action = action
        self.target = target
        self.params = dict(params or {})
        self.summary = summary
        self.diff = diff
        self.details = list(details)

    def __repr__(self):
        return "<Change %s %s>" % (self.action, self.change_id)


class Refusal:
    """Why a command will not change the host: a stable code, a text and what to do"""

    __slots__ = ("code", "message", "advice")

    def __init__(self, code, message, advice=None):
        self.code = code
        self.message = message
        self.advice = advice

    def __repr__(self):
        return "<Refusal %s>" % self.code


class Plan:
    """
    What a command will do: ``changes`` for the reader and the digest,
    ``steps`` for the engine. ``satisfied`` means that a privileged look
    found every change already in effect. ``record_fields`` holds what the
    record stores besides the steps: "fallback" and "from_source".
    ``finished`` is only for a rollback: True when it undoes an applied
    record, False for an open one. ``entry`` is the record that a rollback
    or --abandon is about, or what stands for an invalid one.
    """

    __slots__ = (
        "operation",
        "changes",
        "steps",
        "notes",
        "warnings",
        "refusals",
        "reboot_required",
        "complete_view",
        "backup_bytes",
        "satisfied",
        "record_fields",
        "finished",
        "entry",
    )

    def __init__(
        self,
        operation,
        changes=(),
        steps=(),
        notes=(),
        warnings=(),
        refusals=(),
        reboot_required=False,
        complete_view=True,
        backup_bytes=0,
        satisfied=False,
        record_fields=None,
        finished=None,
        entry=None,
    ):
        self.operation = operation
        self.changes = list(changes)
        self.steps = list(steps)
        self.notes = list(notes)
        self.warnings = list(warnings)
        self.refusals = list(refusals)
        self.reboot_required = reboot_required
        self.complete_view = complete_view
        self.backup_bytes = backup_bytes
        self.satisfied = satisfied
        self.record_fields = dict(record_fields or {})
        self.finished = finished
        self.entry = entry
        unknown = sorted(set(self.record_fields) - set(_RECORD_FIELDS))
        if unknown:
            raise ValueError("Unknown record fields: %s" % ", ".join(unknown))

    def digest(self):
        """The digest of the intended changes; notes, details and refusals do not count"""
        payload = {
            "format": 1,
            "operation": self.operation,
            "changes": [[c.change_id, c.kind, c.action, c.target, c.params] for c in self.changes],
        }
        if self.finished is not None:
            # An open change can still be completed before its rollback has the
            # lock. The undo often looks the same then, but nobody has agreed
            # to undo a finished change.
            payload["finished"] = self.finished
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return "sha256:" + hashlib.sha256(data.encode("ascii")).hexdigest()


class TxResult:
    """
    How a run ended. ``state`` and ``txid`` are those of the record, or
    None without one; ``messages`` are translated lines, ``manual_steps``
    exact commands. ``plan`` is the plan that the engine found under the
    lock when it refused it or when it differs from the one it was given.
    ``finished_meanwhile`` is True when the change to undo was unfinished
    and is applied by now: nobody asked for the ``plan`` that undoes it.
    """

    __slots__ = (
        "state",
        "txid",
        "exit_code",
        "messages",
        "manual_steps",
        "reboot_required",
        "plan",
        "finished_meanwhile",
    )

    def __init__(
        self,
        state,
        txid,
        exit_code,
        messages=(),
        manual_steps=(),
        reboot_required=False,
        plan=None,
        finished_meanwhile=False,
    ):
        self.state = state
        self.txid = txid
        self.exit_code = exit_code
        self.messages = list(messages)
        self.manual_steps = list(manual_steps)
        self.reboot_required = reboot_required
        self.plan = plan
        self.finished_meanwhile = finished_meanwhile

    def __repr__(self):
        return "<TxResult %s %s: exit %s>" % (self.txid, self.state, self.exit_code)


#########
# Steps #
#########


def step_class(kind):
    """The Step class of the STEP_KINDS entry ``kind``, or RecordInvalid"""
    target = STEP_KINDS.get(kind) if isinstance(kind, str) else None
    if target is None:
        raise RecordInvalid(
            _("the step kind %(kind)s is unknown: it was created by a newer bluevm-host.")
            % {"kind": printable(kind)}
        )
    module, name = target.split(":")
    return getattr(importlib.import_module(module), name)


class Step:
    """
    One change to the host. The engine calls the methods in this order:
    snapshot(), apply() and verify_applied(); to go back, undo() of every
    started step in reverse, after_undo_all() of the derived ones, then
    verify_undone(). It saves the record around each of them.

    ``txdir`` is the host path of the transaction's directory. A step
    raises StepFailed, or any other exception, when it cannot do its job.
    verify_applied(), drift() and verify_undone() return problem texts,
    empty when all is well; drift() can return a Refusal for a problem that
    needs an advice of its own. One that would stop the undo halfway, such
    as a full disk, belongs there too: a rollback begins only when drift()
    of every step is empty. undo() must cope with a change that was made
    halfway and with one that is already undone. What the user should know
    although it is no problem, such as what the self-test of the hook could
    not find out about the host, goes into ``messages``: the result stays a
    success.
    """

    kind = None
    # Runs again after all other undos: initramfs
    derived = False
    # Its change and its undo act only after a restart
    restart_required = False

    def __init__(self):
        self.before = None
        self.after = None
        self.status = "pending"
        # Set by the Transaction that the step belongs to. A step with parts
        # of its own saves their progress with transaction.save().
        self.index = None
        self.transaction = None
        # Translated notes for the result; not in the record
        self.messages = []
        # True from before snapshot() until apply() begins to change
        # something. When a step fails before that, maybe at what another
        # program has put there, there is nothing of blueVM's to undo.
        self.untouched = False

    @property
    def target(self):
        """What the undo fault points and the preview of --abandon name"""
        return self.kind

    def change(self):
        raise NotImplementedError

    def is_started(self):
        """True when an undo needs this step, because it may have changed the host"""
        return self.status != "pending" and not self.untouched

    def snapshot(self, env, txdir):
        """
        Fill ``before`` and make the backups. One that fails is not undone,
        so it changes nothing outside ``txdir``.
        """
        raise NotImplementedError

    def apply(self, env, txdir):
        """Make the change and fill ``after``"""
        raise NotImplementedError

    @contextlib.contextmanager
    def _changing(self):
        """
        Around the one call of HostWriter that is the whole change of
        apply(): from here on the step has to be undone, unless HostWriter
        refused what another program had put at the path or above it
        """
        self.untouched = False
        try:
            yield
        except HostWriteError as e:
            # They come before the change, or when another program has already
            # replaced the directory that make_dir() just made
            self.untouched = e.reason in _FOREIGN_REASONS
            raise

    def verify_applied(self, env):
        raise NotImplementedError

    def drift(self, env):
        """Changes that others made since apply(); an undone part is none"""
        raise NotImplementedError

    def preview_undo(self, env):
        """The Changes of the undo. One that keeps a part as it is has the action "ensure"."""
        raise NotImplementedError

    def undo_notes(self, env):  # pylint: disable=unused-argument
        """Translated notes for the rollback preview, outside its digest"""
        return []

    def undo(self, env, txdir):
        raise NotImplementedError

    def after_undo_all(self, env, txdir):
        """Derived steps only: once every other step is undone"""

    def verify_undone(self, env):
        raise NotImplementedError

    def manual_undo(self, env, txdir):  # pylint: disable=unused-argument
        """The commands that finish the undo by hand; never translated"""
        return []

    def repair_notes(self, env, txdir):  # pylint: disable=unused-argument
        """
        Translated lines about what no command can bring back, because its
        backup is not good any more: the user repairs that by hand, then
        closes the record with --abandon. manual_undo() leaves it out.
        """
        return []

    def state_lines(self, env):  # pylint: disable=unused-argument
        """Translated lines for --abandon: what is there now, before and after"""
        return []

    def restart_lines(self, env):  # pylint: disable=unused-argument
        """
        Translated lines that the result has after the one that asks for a
        restart, and "history TXID" of an applied change at the end of the
        steps
        """
        return []

    def history_lines(self):
        """
        Translated lines for "history TXID", besides the fields "before",
        "after", "backup", "kernels" and "recovery", which it shows itself
        """
        return []

    def to_json(self):
        """The step's part of the record; a subclass adds its own fields"""
        data = {"index": self.index, "kind": self.kind, "status": self.status}
        if self.derived:
            data["derived"] = True
        # Not while apply() may run: after a crash nobody could tell
        if self.untouched and self.status != "applying":
            data["untouched"] = True
        return data

    @classmethod
    def from_json(cls, data):
        """The step of a record. Step itself finds the class through STEP_KINDS."""
        if cls is not Step:
            raise NotImplementedError
        return step_class(data.get("kind")).from_json(data)

    def load_status(self, data):
        """Take over what to_json() of the base class wrote"""
        if data.get("status") not in STEP_STATUSES:
            raise RecordInvalid(_("a step has an unknown status."))
        self.status = data["status"]
        self.index = data.get("index")
        self.untouched = bool(data.get("untouched"))


def _owner_text(uid, gid):
    return "root:root" if (uid, gid) == (0, 0) else "%d:%d" % (uid, gid)


def state_text(state):
    """The JSON of a FileState, or a part of it, in one line, for --abandon and history"""
    if state is None:
        return _("not recorded")
    if state.get("exists") is False:
        return _("absent")
    parts = [state.get("ftype"), None, None, None, None]
    if state.get("mode") is not None:
        parts[1] = "%04o" % state["mode"]
    if None not in (state.get("uid"), state.get("gid")):
        parts[2] = _owner_text(state["uid"], state["gid"])
    if state.get("size") is not None:
        parts[3] = "%d B" % state["size"]
    if state.get("sha256"):
        parts[4] = "sha256:" + state["sha256"]
    return " ".join(part for part in parts if part)


def _compared_lines(now, before, after):
    return [
        _("Now: %s") % state_text(_state_json(now)),
        _("Before the change: %s") % state_text(_state_json(before)),
        _("After the change: %s") % state_text(_state_json(after)),
    ]


def _undo_line(change_id, kind, target, decision, summary):
    """The preview line of a part that the undo leaves as it is"""
    return Change(change_id, kind, "ensure", target, {"undo": decision}, summary)


def _wrong_label(path):
    return _("%(path)s does not have the SELinux label of the policy.") % {"path": path}


def _label_is_good(env, path, state, before):
    """
    True when ``path``, now ``state``, has the label of the policy or the
    one from before the change. An undo that stopped between its write and
    its restorecon may have left another one.
    """
    if not env.labeler.enabled() or (state.context and state.context == before.context):
        return True
    return env.labeler.check(path)


def backup_is_good(env, hostpath, sha256):
    """True when the backup ``hostpath`` is there and still has the content ``sha256``"""
    try:
        state = env.writer.state(hostpath)
    except HostWriteError as e:
        log.info("%s", e)
        return False
    return state.ftype == "file" and state.sha256 == sha256


def _loaded_state(data, name):
    """The FileState in the field ``name`` of a step's JSON, or None"""
    return None if data.get(name) is None else FileState.from_json(data[name])


def _state_json(state):
    return None if state is None else state.to_json()


def _step_path(data, operation):
    """The path of a file or directory step, checked against the allowlist"""
    path = data.get("path")
    if not isinstance(path, str) or hostwrite.normalize(path) != path:
        raise RecordInvalid(_("a step has no valid path."))
    if hostwrite.is_store_path(path) or operation not in hostwrite.allowed_operations(path):
        raise RecordInvalid(_("bluevm-host may not change %(path)s.") % {"path": printable(path)})
    return path


def file_diff(old, new):
    """
    A unified diff of two file contents (bytes), without the lines that
    name the files; for a new file only its lines
    """
    texts = [data.decode("utf-8", errors="replace").splitlines() for data in (old or b"", new)]
    lines = list(difflib.unified_diff(texts[0], texts[1], lineterm=""))[2:]
    if old is None:
        lines = lines[1:]
    return "".join(line + "\n" for line in lines)


def has_marker(data, marker):
    """True when one of the first lines of ``data`` starts with ``marker``: the file is ours"""
    lines = data[:4096].split(b"\n")[:10]
    return any(line.startswith(marker.encode("utf-8")) for line in lines)


class FileStep(Step):
    """
    Write the file ``path`` with ``content`` and ``mode``, or remove it.
    An existing file is backed up first. With a ``marker``, a file that
    does not have it is not blueVM's and fails the step.
    """

    kind = "file"

    def __init__(self, path, content=None, mode=0o644, marker=None, remove=False):
        super().__init__()
        if (content is None) != bool(remove):
            raise ValueError("A FileStep has content or removes the file")
        self.path = hostwrite.normalize(path)
        self.content = content.encode("utf-8") if isinstance(content, str) else content
        self.remove = bool(remove)
        self.mode = None if remove else mode
        self.content_sha256 = None if remove else hashlib.sha256(self.content).hexdigest()
        self.marker = marker
        self.backup = None

    @property
    def target(self):
        return self.path

    @property
    def change_id(self):
        return "file:" + self.path

    def change(self, old=None):
        """The Change of this step; ``old`` is the present content, when there is one"""
        names = {"path": self.path, "mode": "%04o" % (self.mode or 0)}
        if self.remove:
            summary = _("Remove %(path)s") % names
            return Change(self.change_id, self.kind, "remove", self.path, {}, summary)
        params = {"sha256": self.content_sha256, "mode": self.mode, "owner": "root:root"}
        if old is None:
            action, summary = "create", _("Create %(path)s (%(mode)s root:root)") % names
        else:
            action, summary = "update", _("Change %(path)s (%(mode)s root:root)") % names
        diff = file_diff(old, self.content)
        return Change(self.change_id, self.kind, action, self.path, params, summary, diff)

    def _wanted(self, env):
        """The state that apply() makes, known also when a crash came before it was saved"""
        if self.remove:
            return FileState(False)
        return FileState(
            True,
            "file",
            self.content_sha256,
            mode=self.mode,
            uid=env.trusted_uid,
            gid=env.trusted_gid,
        )

    def _stage(self, env, state):
        """ "before", "after" or None for a state that neither the change nor its undo makes"""
        if state.same_as(self.before):
            return "before"
        if state.same_as(self._wanted(env)):
            return "after"
        return None

    def _restorable(self):
        """False for a stray temp file: its removal is final (section 5.2)"""
        return "write" in hostwrite.allowed_operations(self.path)

    def _comes_back(self):
        """True when the earlier state has to be there again after the undo"""
        return self.before is not None and self._restorable()

    def _needs_backup(self, env):
        """True as long as only the backup can bring the earlier file back"""
        if not self._comes_back() or not self.before.exists:
            return False
        return not env.writer.state(self.path).same_as(self.before)

    def snapshot(self, env, txdir):
        state = env.writer.state(self.path)
        if state.exists:
            if state.ftype != "file":
                raise StepFailed(_("%(path)s is not a regular file.") % {"path": self.path})
            if self.marker and not has_marker(env.writer.read(self.path), self.marker):
                raise StepFailed(
                    _("%(path)s was not written by bluevm-host; it is left as it is.")
                    % {"path": self.path}
                )
            backup = "backup/%d-0.bin" % self.index
            env.writer.make_dir(txdir + "/backup", 0o700)
            copy = env.writer.copy_out(self.path, txdir + "/" + backup)
            if copy.sha256 != state.sha256:
                raise StepFailed(self._changed_text())
            self.backup = backup
        self.before = state

    def _changed_text(self):
        return _("%(path)s was changed by another program.") % {"path": self.path}

    def apply(self, env, txdir):
        self.untouched = True
        if not env.writer.state(self.path).same_as(self.before):
            raise StepFailed(self._changed_text())
        if self.remove and not self.before.exists:
            self.after = FileState(False)
            return
        with self._changing():
            if self.remove:
                env.writer.remove(self.path, expect=self.before)
                self.after = FileState(False)
            else:
                self.after = env.writer.atomic_write(self.path, self.content, self.mode)

    def verify_applied(self, env):
        state = env.writer.state(self.path)
        if not state.same_as(self._wanted(env)):
            return [
                _("%(path)s does not have the expected content, mode and owner.")
                % {"path": self.path}
            ]
        if state.exists and env.labeler.enabled() and not env.labeler.check(self.path):
            return [_wrong_label(self.path)]
        return []

    def drift(self, env):
        if self.before is None:
            return []
        try:
            state = env.writer.state(self.path)
        except HostWriteError as e:
            return [str(e)]
        # The undo leaves alone whatever is now in the place of a stray
        if not self._restorable() or self._stage(env, state):
            return []
        return [_("%(path)s was changed after bluevm-host changed it.") % {"path": self.path}]

    def preview_undo(self, env):
        if self.before is None or env.writer.state(self.path).same_as(self.before):
            summary = _("Already undone: %(path)s") % {"path": self.path}
            return [_undo_line(self.change_id, self.kind, self.path, "done", summary)]
        if not self._restorable():
            summary = _("Keep %(path)s removed (a leftover temporary file)") % {"path": self.path}
            return [_undo_line(self.change_id, self.kind, self.path, "keep", summary)]
        if not self.before.exists:
            summary = _("Remove %(path)s") % {"path": self.path}
            params = {"sha256": self.content_sha256}
            return [Change(self.change_id, self.kind, "remove", self.path, params, summary)]
        summary = _("Restore %(path)s from the backup taken on %(date)s") % {
            "path": self.path,
            "date": self.transaction.created[:10],
        }
        params = {
            "sha256": self.before.sha256,
            "mode": self.before.mode,
            "owner": _owner_text(self.before.uid, self.before.gid),
        }
        action = "create" if self.remove else "update"
        return [Change(self.change_id, self.kind, action, self.path, params, summary)]

    def undo(self, env, txdir):
        # First: a partial copy may fill the filesystem that the backup needs
        env.writer.remove_temp_files(self.path)
        if not self._comes_back():
            return
        state = env.writer.state(self.path)
        stage = self._stage(env, state)
        if stage == "before":
            if state.exists and not _label_is_good(env, self.path, state, self.before):
                env.labeler.restore(self.path)
        elif not self.before.exists:
            # Fails when someone else changed the file: there is no backup of that
            env.writer.remove(self.path, expect=self._wanted(env))
        else:
            if stage is None and state.exists:
                self._keep_aside(env, txdir)
            self._copy_back(env, txdir)

    def _keep_aside(self, env, txdir):
        """Save what another program wrote before the backup replaces it"""
        copy = "%s/backup/%d-1.bin" % (txdir, self.index)
        env.writer.copy_out(self.path, copy)
        self.messages.append(
            _("%(path)s was changed by another program; that content is now in %(copy)s.")
            % {"path": self.path, "copy": copy}
        )

    def _copy_back(self, env, txdir):
        backup = txdir + "/" + self.backup
        if env.writer.state(backup).sha256 != self.before.sha256:
            raise StepFailed(_("The backup %(path)s is missing or damaged.") % {"path": backup})
        env.writer.atomic_copy_in(
            backup, self.path, self.before.mode, owner=(self.before.uid, self.before.gid)
        )

    def verify_undone(self, env):
        if not self._comes_back():
            return []
        state = env.writer.state(self.path)
        if not state.same_as(self.before):
            return [_("%(path)s is not back in its earlier state.") % {"path": self.path}]
        if state.exists and not _label_is_good(env, self.path, state, self.before):
            return [_wrong_label(self.path)]
        return []

    def manual_undo(self, env, txdir):
        gone = env.writer.temp_files(self.path)
        if self._comes_back() and not self.before.exists and env.writer.state(self.path).exists:
            gone.append(self.path)
        commands = ["sudo rm -f " + shlex.quote(path) for path in gone]
        if self._needs_backup(env) and not self.repair_notes(env, txdir):
            path = shlex.quote(self.path)
            # Without -T, install would copy the file into a directory that
            # is in its place, and exit with 0
            commands.append(
                "sudo install -T -m %04o -o %d -g %d %s %s && sudo restorecon %s"
                % (
                    self.before.mode,
                    self.before.uid,
                    self.before.gid,
                    shlex.quote(txdir + "/" + self.backup),
                    path,
                    path,
                )
            )
        return commands

    def repair_notes(self, env, txdir):
        if not self._needs_backup(env):
            return []
        backup = txdir + "/" + self.backup
        if backup_is_good(env, backup, self.before.sha256):
            return []
        return [
            _("The backup %(backup)s cannot be used; repair %(path)s by hand first.")
            % {"backup": backup, "path": self.path}
        ]

    def state_lines(self, env):
        return _compared_lines(env.writer.state(self.path), self.before, self._wanted(env))

    def to_json(self):
        data = super().to_json()
        data.update(
            path=self.path,
            remove=self.remove,
            content_sha256=self.content_sha256,
            mode=self.mode,
            marker=self.marker,
            backup=self.backup,
            before=_state_json(self.before),
            after=_state_json(self.after),
        )
        return data

    @classmethod
    def from_json(cls, data):
        remove = data.get("remove", False)
        if not isinstance(remove, bool):
            raise RecordInvalid(_("a step does not say whether it creates or removes."))
        step = cls(_step_path(data, "remove" if remove else "write"), remove=True)
        step.remove = remove
        step.content_sha256 = data.get("content_sha256")
        step.mode = data.get("mode")
        if not remove and None in (step.content_sha256, step.mode):
            raise RecordInvalid(_("a file step does not say what it wrote."))
        step.marker = data.get("marker")
        if not isinstance(step.marker, (str, type(None))):
            raise RecordInvalid(_("the marker of a file step is not a text."))
        step.backup = data.get("backup")
        step.before = _loaded_state(data, "before")
        step.after = _loaded_state(data, "after")
        step.load_status(data)
        _check_snapshot(step)
        if step.before is not None and step.before.exists:
            if step.before.ftype != "file" or None in (step.before.sha256, step.backup):
                raise RecordInvalid(_("a file step has no backup of the earlier file."))
        return step


def _check_snapshot(step):
    """A step that may have changed the host must say what was there before"""
    before = step.before
    if before is None:
        known = step.status not in ("snapshotted", "applying", "applied")
    else:
        known = not before.exists or None not in (before.mode, before.uid, before.gid)
    if not known:
        raise RecordInvalid(_("a step does not say what was there before."))


class DirStep(Step):
    """
    Create the directory ``path``; the undo removes it again when it is
    empty, unless someone else made it meanwhile. With ``remove``, remove
    the directory when it is empty; the undo makes it again.
    """

    kind = "dir"

    def __init__(self, path, mode=0o755, remove=False):
        super().__init__()
        self.path = hostwrite.normalize(path)
        self.remove = bool(remove)
        self.mode = None if remove else mode
        # What make_dir() returned; on disk only once the step is applied
        self.created = None
        # True while an undo makes the directory again, in the record before
        # it begins. make_dir() leaves the mode 0700 when it stops halfway,
        # and nothing else tells that from a directory that somebody closed.
        self.half_made = False

    @property
    def target(self):
        return self.path

    @property
    def change_id(self):
        return "dir:" + self.path

    def change(self):
        names = {"path": self.path, "mode": "%04o" % (self.mode or 0)}
        if self.remove:
            text = _("Remove the directory %(path)s if it is empty") % names
            return Change(self.change_id, self.kind, "remove", self.path, {}, text)
        text = _("Create the directory %(path)s (%(mode)s root:root)") % names
        return Change(self.change_id, self.kind, "create", self.path, {"mode": self.mode}, text)

    def _concerned(self):
        """
        True when apply() may have changed the directory. After a crash
        between make_dir() and the save of "applied", only ``before`` tells.
        """
        if self.before is None:
            return False
        if self.remove:
            return self.before.exists
        return not self.before.exists and self.created is not False

    def snapshot(self, env, txdir):
        state = env.writer.state(self.path)
        if state.exists and state.ftype != "dir":
            raise StepFailed(_("%(path)s is not a directory.") % {"path": self.path})
        self.before = state

    def apply(self, env, txdir):
        with self._changing():
            if not self.remove:
                self.created = env.writer.make_dir(self.path, self.mode)
            elif not env.writer.remove_dir_if_empty(self.path):
                self.messages.append(self._kept_text())
        self.after = env.writer.state(self.path)

    def _kept_text(self):
        return _("The directory %(path)s is not empty; it was left in place.") % {"path": self.path}

    def _unmade(self, env, state):
        """
        True when the undo of a removal must make the directory, now
        ``state``: it is missing, an undo stopped inside make_dir(), or it
        was removed and somebody made an empty one with another mode. The
        undo of another step may have put its file into a half-made one.
        """
        if not state.exists:
            return True
        if state.mode == self.before.mode:
            return False
        if self.half_made and (state.mode, state.uid) == (0o700, env.trusted_uid):
            return True
        # Left in place by apply(): its mode is the business of others
        kept = self.after is not None and self.after.exists
        return not kept and not env.writer.list_dir(self.path)

    def _still_there(self, env):
        """The problem of an empty directory that should be gone, as a list"""
        if not env.writer.state(self.path).exists or env.writer.list_dir(self.path):
            return []
        return [_("The empty directory %(path)s is still there.") % {"path": self.path}]

    def verify_applied(self, env):
        if self.remove:
            return self._still_there(env)
        wanted = FileState(True, "dir", mode=self.mode, uid=env.trusted_uid, gid=env.trusted_gid)
        if not env.writer.state(self.path).same_as(wanted):
            return [
                _("%(path)s is not a directory with the expected mode and owner.")
                % {"path": self.path}
            ]
        if env.labeler.enabled() and not env.labeler.check(self.path):
            return [_wrong_label(self.path)]
        return []

    def drift(self, env):
        if not self._concerned():
            return []
        try:
            state = env.writer.state(self.path)
            if self.before.exists and state.ftype == "dir":
                # Looks into it, and HostWriter refuses one that is not safe
                self._unmade(env, state)
        except HostWriteError as e:
            return [str(e)]
        if state.exists and state.ftype != "dir":
            return [_("%(path)s is not a directory any more.") % {"path": self.path}]
        return []

    def preview_undo(self, env):
        names = {"path": self.path}
        state = env.writer.state(self.path)
        if self._concerned():
            if self.before.exists and self._unmade(env, state):
                text = _("Create the directory %(path)s again") % names
                params = {"mode": self.before.mode}
                return [Change(self.change_id, self.kind, "create", self.path, params, text)]
            if state.exists and not self.before.exists:
                text = _("Remove the directory %(path)s if it is empty") % names
                return [Change(self.change_id, self.kind, "remove", self.path, {}, text)]
        elif self.created is False and state.exists:
            text = _("Keep the directory %(path)s (another program made it)") % names
            return [_undo_line(self.change_id, self.kind, self.path, "keep", text)]
        text = _("Already undone: %(path)s") % names
        return [_undo_line(self.change_id, self.kind, self.path, "done", text)]

    def undo(self, env, txdir):
        if not self._concerned():
            return
        if not self.before.exists:
            if not env.writer.remove_dir_if_empty(self.path):
                self.messages.append(self._kept_text())
            return
        state = env.writer.state(self.path)
        if self._unmade(env, state):
            env.writer.remove_dir_if_empty(self.path)
            self.half_made = True
            _quietly(self.transaction.save)
            env.writer.make_dir(self.path, self.before.mode, finish=True)
        elif not _label_is_good(env, self.path, state, self.before):
            env.labeler.restore(self.path)
        self.half_made = False

    def verify_undone(self, env):
        if not self._concerned():
            return []
        if not self.before.exists:
            return self._still_there(env)
        state = env.writer.state(self.path)
        if state.ftype != "dir" or self._unmade(env, state):
            return [_("%(path)s is not back in its earlier state.") % {"path": self.path}]
        if not _label_is_good(env, self.path, state, self.before):
            return [_wrong_label(self.path)]
        return []

    def manual_undo(self, env, txdir):
        if not self._concerned():
            return []
        state = env.writer.state(self.path)
        path = shlex.quote(self.path)
        if not self.before.exists:
            return ["sudo rmdir " + path] if state.exists else []
        if not self._unmade(env, state):
            return []
        return ["sudo install -d -m %04o %s && sudo restorecon %s" % (self.before.mode, path, path)]

    def state_lines(self, env):
        return _compared_lines(env.writer.state(self.path), self.before, self.after)

    def to_json(self):
        data = super().to_json()
        data.update(
            path=self.path,
            remove=self.remove,
            mode=self.mode,
            created=self.created,
            before=_state_json(self.before),
            after=_state_json(self.after),
        )
        if self.half_made:
            data["half_made"] = True
        return data

    @classmethod
    def from_json(cls, data):
        remove = data.get("remove", False)
        if not isinstance(remove, bool):
            raise RecordInvalid(_("a step does not say whether it creates or removes."))
        if not remove and data.get("mode") is None:
            raise RecordInvalid(_("a directory step does not say which mode it set."))
        step = cls(_step_path(data, "rmdir" if remove else "mkdir"), data.get("mode"), remove)
        if not _is_flag(data.get("created")):
            raise RecordInvalid(_("a directory step does not say who made the directory."))
        step.created = data.get("created")
        step.half_made = bool(data.get("half_made"))
        step.before = _loaded_state(data, "before")
        step.after = _loaded_state(data, "after")
        step.load_status(data)
        _check_snapshot(step)
        return step


##############
# Validation #
##############


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_flag(value):
    """True for a boolean and for None, not known"""
    return value is None or isinstance(value, bool)


def _is_kver(value):
    return isinstance(value, str) and bool(_KVER_RE.fullmatch(value))


def _is_strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_modalias(value):
    items = [value] if isinstance(value, str) else value
    return _is_strings(items) and all(_MODALIAS_RE.fullmatch(item) for item in items)


def _is_backup(value):
    if not isinstance(value, str):
        return False
    if _BACKUP_RE.fullmatch(value):
        return True
    top, end = "initramfs/", ".img"
    return value.startswith(top) and value.endswith(end) and _is_kver(value[len(top) : -len(end)])


def _is_image(value):
    if not isinstance(value, str) or not value.startswith("/boot/"):
        return False
    return "write" in hostwrite.allowed_operations(value)


def _is_kernels(value):
    """The kernels of an initramfs step: the retention rule looks at them too"""
    if not isinstance(value, list):
        return False
    return all(isinstance(item, dict) and _is_kver(item.get("kver")) for item in value)


def _is_recovery(value):
    """{"text", "inverse"}: shown to the user, never run"""
    if not isinstance(value, dict):
        return False
    return all(isinstance(item, str) or _is_strings(item) for item in value.values())


# Fields with one meaning wherever they are in a step, whatever its kind.
# None is a value that is not known yet.
_FIELD_CHECKS = {
    "backup": _is_backup,
    "config_created": lambda value: isinstance(value, bool),
    "derived": lambda value: isinstance(value, bool),
    "gid": lambda value: _is_int(value) and value >= 0,
    "half_made": lambda value: isinstance(value, bool),
    "image": _is_image,
    "index": lambda value: _is_int(value) and value >= 0,
    "kernels": _is_kernels,
    "kver": _is_kver,
    "modalias": _is_modalias,
    "modaliases": _is_modalias,
    "mode": lambda value: _is_int(value) and 0 <= value <= 0o7777,
    "pruned": lambda value: isinstance(value, bool),
    "recovery": _is_recovery,
    "size": lambda value: _is_int(value) and value >= 0,
    "uid": lambda value: _is_int(value) and value >= 0,
    "untouched": lambda value: isinstance(value, bool),
}


def _check_step_values(data):
    """Check every known field in the JSON of a step, at any depth"""
    if isinstance(data, float):
        raise RecordInvalid(_("a step has a number that is not whole."))
    if isinstance(data, list):
        for item in data:
            _check_step_values(item)
    if not isinstance(data, dict):
        return
    for name, value in data.items():
        check = _FIELD_CHECKS.get(name)
        if name.endswith("sha256"):
            check = _is_sha256
        if value is not None and check is not None and not check(value):
            raise RecordInvalid(
                _("the step field %(name)s has a value that is not valid: %(value)s")
                % {"name": printable(name), "value": printable(value)}
            )
        _check_step_values(value)
    if data.get("kver") and data.get("backup"):
        if data["backup"] != "initramfs/%s.img" % data["kver"]:
            raise RecordInvalid(_("the backup of a kernel is the image of another one."))


def _is_sha256(value):
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _is_fallback(value):
    return value is None or value == "rescue" or _is_kver(value)


def _check_times(data):
    for name in _TIME_FIELDS:
        value = data.get(name)
        if value is not None and not (isinstance(value, str) and _TIME_RE.fullmatch(value)):
            raise RecordInvalid(_("%(name)s is not a time.") % {"name": name})


def in_operation_class(operation, change_ids):
    """True when every one of ``change_ids`` belongs to the class of ``operation``"""
    patterns = OPERATION_CHANGE_IDS.get(operation, ())
    return all(_matches_any(change_id, patterns) for change_id in change_ids)


def _matches_any(change_id, patterns):
    return any(fnmatch.fnmatchcase(change_id, pattern) for pattern in patterns)


def _check_change_ids(data):
    change_ids = data.get("change_ids")
    if data["operation"] not in OPERATION_CHANGE_IDS:
        raise RecordInvalid(_("its operation is unknown."))
    if not _is_strings(change_ids) or change_ids != sorted(set(change_ids)):
        raise RecordInvalid(_("its change ids are not a sorted list."))
    if not change_ids:
        raise RecordInvalid(_("it has no change ids."))
    if not in_operation_class(data["operation"], change_ids):
        raise RecordInvalid(
            _("its change ids do not belong to %(operation)s.") % {"operation": data["operation"]}
        )


def validate_record(data, txid):
    """
    ``data``, the JSON value of the record.json of ``txid``, when it is a
    valid record; else RecordInvalid with the reason
    """
    if not isinstance(data, dict):
        raise RecordInvalid(_("it is not a JSON object."))
    if not _is_int(data.get("format")) or data["format"] < 1:
        raise RecordInvalid(_("it has no valid format number."))
    if data["format"] > RECORD_FORMAT:
        raise RecordInvalid(_("it was created by a newer bluevm-host."))
    if data.get("txid") != txid or data.get("operation") != txid_operation(txid):
        raise RecordInvalid(_("it belongs to another transaction."))
    if data.get("state") not in RECORD_STATES:
        raise RecordInvalid(_("its state is unknown."))
    if not isinstance(data.get("created"), str):
        raise RecordInvalid(_("it does not say when it was created."))
    _check_times(data)
    if not _is_flag(data.get("reboot_required")):
        raise RecordInvalid(_("it does not say whether a restart is needed."))
    if data.get("argv") is not None and not _is_strings(data["argv"]):
        raise RecordInvalid(_("its command is not a list of texts."))
    if not _is_fallback(data.get("fallback")):
        raise RecordInvalid(_("its fallback is not a kernel version."))
    steps = data.get("steps")
    if not isinstance(steps, list) or not all(isinstance(item, dict) for item in steps):
        raise RecordInvalid(_("it has no list of steps."))
    if data.get("invalid_record") is not None:
        # What --abandon left in place of a record that could not be read,
        # maybe one of an operation that only a newer version knows
        if (data["invalid_record"], data["state"]) != (INVALID_NAME, "abandoned"):
            raise RecordInvalid(_("it does not say what it replaced."))
        if steps or data.get("change_ids") != []:
            raise RecordInvalid(_("it replaced another record, but it has steps."))
        return data
    _check_change_ids(data)
    load_steps(data)
    return data


def load_steps(data):
    """The Step objects of a record's JSON, or RecordInvalid"""
    steps = []
    for index, item in enumerate(data["steps"]):
        _check_step_values(item)
        if item.get("index") != index:
            raise RecordInvalid(_("its steps are not in order."))
        try:
            steps.append(Step.from_json(item))
        except RecordInvalid:
            raise
        except Exception as e:
            raise RecordInvalid(
                _("step %(index)d cannot be read: %(error)s")
                % {"index": index, "error": printable(e)}
            ) from e
    return steps


def _json_bytes(value):
    text = json.dumps(value, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False)
    return text.encode("ascii") + b"\n"


def _parse_json(data):
    """The JSON value in the bytes ``data``, or ValueError; numbers are whole"""

    def refuse(text):
        raise ValueError("%s is not a whole number" % printable(text))

    return json.loads(data.decode("utf-8"), parse_float=refuse, parse_constant=refuse)


def parse_record(data, txid):
    """The record in the bytes ``data`` of a record.json, or RecordInvalid"""
    try:
        return validate_record(_parse_json(data), txid)
    except (ValueError, RecursionError) as e:
        raise RecordInvalid(
            _("it is not valid JSON: %(error)s") % {"error": printable(e)}
        ) from None


def parse_journal(data):
    """The summaries in the bytes ``data`` of journal.json, or JournalUnreadable"""
    try:
        value = _parse_json(data)
        if not isinstance(value, dict) or value.get("format") != JOURNAL_FORMAT:
            raise ValueError("unknown format")
        entries = value.get("transactions")
        if not isinstance(entries, list):
            raise ValueError("no list of transactions")
        entries = [_checked_summary(item) for item in entries]
        if len({entry["txid"] for entry in entries}) != len(entries):
            raise ValueError("a transaction is listed twice")
    except (ValueError, RecordInvalid, RecursionError) as e:
        raise JournalUnreadable(
            _("%(path)s is not valid: %(error)s") % {"path": JOURNAL, "error": printable(e)}
        ) from None
    return entries


def _checked_summary(item):
    if not isinstance(item, dict) or not is_txid(item.get("txid")):
        raise ValueError("an entry without a transaction id")
    if item.get("state") not in JOURNAL_STATES:
        raise ValueError("unknown state")
    if item.get("operation") != txid_operation(item["txid"]):
        raise ValueError("wrong operation")
    if not isinstance(item.get("created"), str):
        raise ValueError("an entry without its time")
    if not _is_flag(item.get("reboot_required")):
        raise ValueError("wrong reboot_required")
    if not _is_fallback(item.get("fallback")):
        raise ValueError("wrong fallback")
    _check_times(item)
    return {name: item[name] for name in _SUMMARY_FIELDS + ("fallback",) if name in item}


###################
# Transaction ids #
###################


def is_txid(text):
    return isinstance(text, str) and bool(_TXID_RE.fullmatch(text))


def txid_operation(txid):
    """The operation part of a transaction id"""
    return _TXID_RE.fullmatch(txid).group(1)


def txid_created(txid):
    """The creation time in a transaction id, as records write times"""
    return "%s-%s-%sT%s:%s:%sZ" % (
        txid[0:4],
        txid[4:6],
        txid[6:8],
        txid[9:11],
        txid[11:13],
        txid[13:15],
    )


def local_time(text):
    """The time ``text`` of a record as the clock of this computer shows it"""
    try:
        when = datetime.datetime.strptime(text, _TIME_FORMAT)
        when = when.replace(tzinfo=datetime.timezone.utc).astimezone()
    except (ValueError, OverflowError):
        # Only the form of a time is checked, not that the date exists
        return text
    return when.strftime("%Y-%m-%d %H:%M")


###################
# Restart pending #
###################

_CHANGE_FIELDS = {
    "applied": "applied_at",
    "rolled-back": "rolled_back_at",
    "abandoned": "abandoned_at",
}


def last_change(entry):
    """
    When the record or journal summary ``entry`` last changed the host, as
    far as blueVM knows, or None. A repair by hand comes before --abandon,
    so that time counts for an abandoned one.
    """
    field = _CHANGE_FIELDS.get(entry["state"])
    return entry.get(field) if field else None


def _by_last_change(entry):
    # Never the txid first: overlapping records are rolled back in reverse
    # order, so the oldest one may have changed the host last
    return (last_change(entry) or "", entry["txid"])


def restart_pending(entries, btime):
    """
    The entries, records or journal summaries alike, whose change or
    rollback waits for a restart: latest change first, ties in favour of
    the later txid. ``btime`` is the boot time in seconds since the epoch;
    None, not known, lets every candidate count.
    """
    boot = ""
    if btime is not None:
        when = datetime.datetime.fromtimestamp(btime, datetime.timezone.utc)
        boot = when.strftime(_TIME_FORMAT)
    pending = [
        entry
        for entry in entries
        if entry["state"] in ("applied", "rolled-back")
        and entry.get("reboot_required")
        and (last_change(entry) or "") > boot
    ]
    return sorted(pending, key=_by_last_change, reverse=True)


def latest_change(entries, operations):
    """
    The entry of one of ``operations`` that changed the host last, ties in
    favour of the later txid, or None
    """
    changed = [
        entry for entry in entries if entry["operation"] in operations and last_change(entry)
    ]
    return max(changed, key=_by_last_change, default=None)


###########
# TxStore #
###########


def journal_entry(record):
    """The journal's summary of a record: no path, no content, so everybody may read it"""
    entry = {name: record.get(name) for name in _SUMMARY_FIELDS}
    if record["operation"] == "setup-vfio":
        entry["fallback"] = record.get("fallback")
    return entry


def _is_temp(name):
    return fnmatch.fnmatchcase(name, _TEMP_PATTERN)


def _kernels(record):
    """The kernel entries of the initramfs steps in a record's JSON"""
    for step in record["steps"]:
        if step["kind"] == "initramfs":
            yield from step.get("kernels") or ()


class TxStore:
    """
    blueVM's bookkeeping: the records below /var/lib/bluevm/transactions,
    the journal and the setup lock. Every path is below env.root, and every
    file is written through env.writer. All methods that write need the
    setup lock, except ensure_layout().
    """

    def __init__(self, env):
        if tripwire_armed() and HostFS.leads_to_host_root(env.root):
            raise hostrun.HostAccessForbidden("TxStore: the state of the real host")
        self.env = env

    def now(self):
        """The time as records write it"""
        return self.env.clock().strftime(_TIME_FORMAT)

    @staticmethod
    def txdir(txid):
        """The host path of the directory of ``txid``"""
        return TRANSACTIONS + "/" + txid

    # Layout and lock

    def ensure_layout(self):
        """
        Create the missing store directories. Their labels are set once,
        and again as long as there is no journal, so the next run completes
        a layout that a crash interrupted.
        """
        writer = self.env.writer
        for path, mode in ((STATE_DIR, 0o755), (TRANSACTIONS, 0o700), (RUN_DIR, 0o755)):
            writer.make_dir(path, mode)
        if self.env.labeler.enabled() and not writer.state(JOURNAL).exists:
            for path in hostrun.STORE_LABEL_DIRS:
                self.env.labeler.restore(path)

    def _open_lock(self):
        directory = hostwrite.open_trusted_dir(self.env, RUN_DIR)
        try:
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(os.path.basename(SETUP_LOCK), flags, 0o600, dir_fd=directory)
        finally:
            os.close(directory)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != self.env.trusted_uid:
            os.close(fd)
            raise HostWriteError(
                SETUP_LOCK,
                "unsafe-path",
                _("%(path)s is not a file that belongs to root.") % {"path": SETUP_LOCK},
            )
        return fd

    @contextlib.contextmanager
    def lock(self, timeout=LOCK_TIMEOUT, cancellable=False):
        """
        Hold the setup lock, or raise LockBusy after ``timeout`` seconds.
        Children inherit the descriptor, so an orphaned grubby or dracut
        keeps the lock. ``cancellable``: a signal ends the wait.
        """
        fd = self._open_lock()
        inherited = self.env.inherit_fds
        try:
            self._wait_for_lock(fd, timeout, cancellable)
            self.env.inherit_fds = tuple(inherited) + (fd,)
            yield
        finally:
            self.env.inherit_fds = inherited
            # Closed, not unlocked: LOCK_UN would take the lock away from
            # an orphan that shares the open file
            os.close(fd)

    def _wait_for_lock(self, fd, timeout, cancellable):
        deadline = self.env.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EINTR):
                    raise
            if cancellable:
                self.env.check_cancel()
            if self.env.monotonic() >= deadline:
                raise LockBusy(SETUP_LOCK)
            self.env.sleep(_LOCK_POLL)

    # Reading

    def _txids(self):
        """The transaction ids that have a directory, oldest first"""
        try:
            names = self.env.writer.list_dir(TRANSACTIONS)
        except HostWriteError as e:
            if e.reason == "missing":
                return []
            raise
        for name in names:
            if not is_txid(name) and not _is_temp(name):
                log.info("Ignoring %s in %s", printable(name), TRANSACTIONS)
        return [name for name in names if is_txid(name)]

    def load(self, txid):
        """
        What the directory of ``txid`` holds, or None without one: the
        valid record; or an entry with the state "interrupted" when nothing
        but temp files is there, or "invalid" with the reason in "error"
        """
        entry = {
            "txid": txid,
            "operation": txid_operation(txid),
            "created": txid_created(txid),
        }
        try:
            names = self.env.writer.list_dir(self.txdir(txid))
            if RECORD_NAME in names:
                data = self.env.writer.read(self.txdir(txid) + "/" + RECORD_NAME)
                return parse_record(data, txid)
        except PermissionError:
            raise
        except (HostWriteError, OSError, RecordInvalid) as e:
            # Without the directory, or one above it, there never was a
            # record here, or somebody removed it by hand (section 11.6)
            if getattr(e, "reason", None) == "missing":
                if (self.txdir(txid) + "/").startswith(e.hostpath + "/"):
                    return None
            return dict(entry, state="invalid", error=str(e))
        if all(_is_temp(name) for name in names):
            return dict(entry, state="interrupted")
        return dict(entry, state="invalid", error=_("it has no record.json."))

    def records(self):
        """load() of every transaction directory, oldest first; needs root"""
        entries = [self.load(txid) for txid in self._txids()]
        return [entry for entry in entries if entry is not None]

    def journal(self):
        """
        The summaries in journal.json, which needs no root; [] when there
        is none. JournalUnreadable when it cannot be read.
        """
        try:
            data = self.env.writer.read(JOURNAL)
        except HostWriteError as e:
            if e.reason == "missing":
                return []
            raise JournalUnreadable(str(e)) from e
        except OSError as e:
            raise JournalUnreadable(str(e)) from e
        return parse_journal(data)

    def entries(self):
        """
        records() and the journal entries without a directory, oldest
        first; needs root
        """
        entries = self.records()
        try:
            journal = self.journal()
        except JournalUnreadable as e:
            log.info("%s", e)
            journal = []
        known = {entry["txid"] for entry in entries}
        entries += [_without_directory(item) for item in journal if item["txid"] not in known]
        return sorted(entries, key=lambda entry: entry["txid"])

    # Writing

    def _next_stamp(self):
        """
        The time in the next id: now, or the second after the newest
        transaction when that is later. Rollbacks go by the order of the
        ids, which therefore must be that of the transactions, also within
        one second and after the clock was set back.
        """
        stamps = [self.env.clock().strftime(_TXID_TIME)]
        for txid in self._txids():
            # A directory with an impossible date is somebody else's
            with contextlib.suppress(ValueError, OverflowError):
                when = datetime.datetime.strptime(txid.partition("-")[0], _TXID_TIME)
                stamps.append((when + datetime.timedelta(seconds=1)).strftime(_TXID_TIME))
        return max(stamps)

    def new_txid(self, operation):
        """Make the directory of a new transaction and return its id"""
        stamp = self._next_stamp()
        for _attempt in range(_TXID_TRIES):
            txid = "%s-%s-%s" % (stamp, operation, self.env.rand_hex(2))
            if not is_txid(txid):
                raise ValueError("%r is not a transaction id" % txid)
            if self.env.writer.make_dir(self.txdir(txid), 0o700):
                return txid
        raise OSError(errno.EEXIST, "No free transaction id for %s" % stamp)

    def _write(self, hostpath, data, mode):
        self.env.writer.atomic_write(hostpath, data, mode, label=False)

    def _write_record(self, record):
        """Write record.json, but never one that could not be read again"""
        data = _json_bytes(record)
        parse_record(data, record["txid"])
        self._write(self.txdir(record["txid"]) + "/" + RECORD_NAME, data, 0o600)

    def _write_journal(self, entries):
        entries = sorted(entries, key=lambda entry: entry["txid"])
        data = _json_bytes({"format": JOURNAL_FORMAT, "transactions": entries})
        self._write(JOURNAL, data, 0o644)

    def _journal_record(self, record):
        """Put the summary of ``record`` into the journal"""
        others = [entry for entry in self.journal() if entry["txid"] != record["txid"]]
        self._write_journal(others + [journal_entry(record)])

    def open_record(self, record):
        """Write a new record, the journal entry first: no record is ever unlisted"""
        self._journal_record(record)
        self._write_record(record)

    def save(self, record):
        """Write the steps of a record; its state does not change"""
        record["updated"] = self.now()
        self._write_record(record)

    def transition(self, record, state, **fields):
        """
        Give a record a new state: record.json, which decides, then the
        journal. A journal that cannot be written is left to reconcile().
        """
        record.update(fields)
        record["state"] = state
        record["updated"] = self.now()
        self._write_record(record)
        log.info("%s is %s", record["txid"], state)
        try:
            self._journal_record(record)
        except Exception as e:
            log.info("The journal does not show %s as %s yet: %s", record["txid"], state, e)

    def reconcile(self):
        """
        Bring the journal up to date with the transaction directories and
        remove what a crash left in the store: orphan directories, unused
        image backups and temp files. The journal comes first, so a crash
        in between never turns an interrupted transaction into a lost one.
        """
        try:
            old = {entry["txid"]: entry for entry in self.journal()}
            rebuild = False
        except JournalUnreadable as e:
            log.info("Rebuilding the journal: %s", e)
            _quietly(self.env.writer.copy_out, JOURNAL, JOURNAL + ".invalid")
            old = {}
            rebuild = True
        found = {entry["txid"]: entry for entry in self.records()}
        new = {}
        for txid, entry in found.items():
            if entry["state"] in RECORD_STATES:
                new[txid] = journal_entry(entry)
            else:
                new[txid] = self._marked(entry, old.get(txid), entry["state"])
        for txid, entry in old.items():
            if txid not in found:
                new[txid] = self._marked(entry, entry, _without_directory(entry)["state"])
        if rebuild or new != old:
            self._write_journal(new.values())
        self._clean(found.values())

    def _marked(self, entry, journaled, state):
        """The journal entry of a transaction without a valid record"""
        if journaled is not None and journaled["state"] == state:
            return journaled
        fields = {name: entry[name] for name in ("txid", "operation", "created")}
        return dict(fields, state=state, updated=self.now())

    def _clean(self, entries):
        """Remove what a crash left in the store, best effort"""
        self._remove_temps(STATE_DIR)
        for entry in entries:
            txdir = self.txdir(entry["txid"])
            if entry["state"] == "invalid":
                continue
            self._remove_temps(txdir)
            if entry["state"] == "interrupted":
                _quietly(self.env.writer.remove_dir_if_empty, txdir)
                continue
            for name in ("backup", "initramfs", "logs"):
                self._remove_temps(txdir + "/" + name)
            self.drop_images(entry)

    def _list_quietly(self, hostpath):
        try:
            return self.env.writer.list_dir(hostpath)
        except (HostWriteError, OSError) as e:
            if getattr(e, "reason", None) != "missing":
                log.info("Could not list %s: %s", hostpath, e)
            return []

    def _remove_temps(self, hostpath):
        for name in self._list_quietly(hostpath):
            if _is_temp(name):
                _quietly(self.env.writer.remove, hostpath + "/" + name)

    # Retention of the image backups

    def drop_images(self, record):
        """
        Delete the initramfs backups that ``record`` does not need: all of
        them once it is rolled back or restored, and those of an applied
        record that are marked as pruned. An abandoned record keeps its own.
        """
        if record["state"] in ("rolled-back", "failed-restored"):
            keep = set()
        elif record["state"] == "applied":
            keep = {kernel.get("backup") for kernel in _kernels(record)}
        else:
            return
        directory = self.txdir(record["txid"]) + "/initramfs"
        for name in self._list_quietly(directory):
            if "initramfs/" + name not in keep:
                log.info("Deleting the backup %s/%s", directory, name)
                _quietly(self.env.writer.remove, directory + "/" + name)

    def prune_images(self, record):
        """
        After ``record`` was applied: only the newest applied record of a
        kernel keeps the backup of its image. An older record is marked
        first, so none ever points to a backup that is gone. A remove-vfio
        record also keeps the image of a kernel that an applied setup-vfio
        names as its fallback.
        """
        others = [
            entry
            for entry in self.records()
            if entry["state"] == "applied" and entry["txid"] != record["txid"]
        ]
        others.sort(key=_by_last_change, reverse=True)
        fallbacks = {
            entry.get("fallback")
            for entry in others + [record]
            if entry["operation"] == "setup-vfio"
        }
        newest = {kernel["kver"] for kernel in _kernels(record) if kernel.get("backup")}
        for entry in others:
            keeps = fallbacks if entry["operation"] == "remove-vfio" else ()
            pruned = False
            for kernel in _kernels(entry):
                if not kernel.get("backup"):
                    continue
                if kernel["kver"] in newest and kernel["kver"] not in keeps:
                    kernel.update(backup=None, pruned=True)
                    pruned = True
                newest.add(kernel["kver"])
            if pruned:
                self.save(entry)
                self.drop_images(entry)


def _without_directory(entry):
    """The entry of a transaction whose directory is gone (reconcile rule 4)"""
    return dict(entry, state="interrupted" if entry["state"] == "interrupted" else "lost")


def _quietly(action, *args, **kwargs):
    """Call ``action`` where a failure must not stop the caller; True when it worked"""
    try:
        action(*args, **kwargs)
        return True
    except Exception as e:
        log.info("%s failed: %s", getattr(action, "__name__", action), e)
        return False


###############
# Transaction #
###############


class Transaction:
    """A record together with its Step objects"""

    def __init__(self, store, record, steps):
        self.store = store
        self.record = record
        self.steps = list(steps)
        for index, step in enumerate(self.steps):
            step.index = index
            step.transaction = self

    @classmethod
    def load(cls, store, record):
        """The transaction of a valid record"""
        return cls(store, record, load_steps(record))

    @property
    def txid(self):
        return self.record["txid"]

    @property
    def created(self):
        """When the transaction started, as records write times"""
        return self.record["created"]

    @property
    def txdir(self):
        return self.store.txdir(self.txid)

    def started(self):
        """The steps that may have changed the host"""
        return [step for step in self.steps if step.is_started()]

    def _collect(self):
        self.record["steps"] = [step.to_json() for step in self.steps]

    def save(self):
        """Write the record with the present state of every step"""
        self._collect()
        self.store.save(self.record)

    def set_status(self, step, status):
        step.status = status
        self.save()

    def transition(self, state, **fields):
        self._collect()
        self.store.transition(self.record, state, **fields)

    def disk_state(self):
        """
        The state on disk, which decides what later commands see. A write
        that failed after its rename has still changed it.
        """
        entry = self.store.load(self.txid)
        return entry["state"] if entry is not None else "interrupted"


##################
# Engine helpers #
##################


def _hostinspect():
    """The host inspection, which only a changing command needs"""
    return importlib.import_module(".hostinspect", __package__)


def container_refusal(env):
    """
    Refusal "container" inside a container, whose /etc and /boot are not
    the host's, or None. The engine asks before it writes anything; a plan
    that has it too shows it in a dry run.
    """
    found = _hostinspect().container_state(env)
    if not found.inside:
        return None
    return Refusal(
        "container",
        _("bluevm-host is running inside a container (%(evidence)s).")
        % {"evidence": ", ".join(found.evidence)},
        _("Run it on the host."),
    )


def _gets_label(env, change):
    """
    True when the engine labels what ``change`` is about: not what goes or
    stays, and no shared memory file, whose label systemd sets. dracut
    labels an image itself, but when it fails, the engine puts the backup
    back.
    """
    undo = change.params.get("undo")
    if change.kind == "shared-memory":
        return False
    if undo == "done" and change.target.startswith("/"):
        # An undo looks at the label of what is back already
        return env.hostfs.exists(change.target)
    if change.action == "ensure":
        return undo in (None, "done")
    return change.action in ("create", "update")


def label_refusal(env, plan):
    """
    Refusal "no-restorecon" when nothing can set the SELinux labels that
    ``plan`` needs, or None. Without a journal the store needs some too
    (TxStore.ensure_layout()).
    """
    if not plan.changes or plan.satisfied or not env.labeler.enabled():
        return None
    if env.hostfs.exists(JOURNAL) and not any(_gets_label(env, each) for each in plan.changes):
        return None
    try:
        env.labeler.tool()
    except hostrun.ToolMissing as e:
        purpose = _("bluevm-host needs it for the SELinux labels of the files that it writes.")
        advice = _(
            "Install restorecon with 'sudo dnf install policycoreutils'. If dnf says that it is "
            "installed already, run 'sudo dnf reinstall policycoreutils'."
        )
        return Refusal("no-restorecon", "%s %s" % (e, purpose), advice)
    return None


def _is_boot(plan):
    """True for a plan that changes kernel arguments or initramfs images"""
    kinds = {step.kind for step in plan.steps} | {change.kind for change in plan.changes}
    return bool(kinds & set(BOOT_KINDS))


class _Run:
    """
    The locked part of a run (section 5.5): signals set env.cancel, no
    other bluevm-host runs, and what the engine sets in ``env`` is reset at
    the end. Nothing is printed inside: the caller renders the result.
    """

    def __init__(self, env, store):
        self.env = env
        self.store = store
        self.stack = contextlib.ExitStack()
        # Phase -> text of the commands that ran, for logs/<phase>.log
        self.commands = {}

    @classmethod
    @contextlib.contextmanager
    def locked(cls, env, store, boot, cancellable=False):
        run = cls(env, store)
        saved = (env.package_scan, env.log_command)
        # Before the guard: a signal it catches must not be lost
        env.cancel = None
        with run.stack as stack:
            stack.enter_context(env.signal_guard())
            if boot:
                why = _("bluevm-host is changing boot files")
                stack.enter_context(env.inhibit("shutdown:sleep", why))
            stack.enter_context(store.lock(LOCK_TIMEOUT, cancellable))
            env.log_command = run.log_command
            try:
                yield run
            finally:
                env.active_step = None
                env.phase = None
                env.package_scan, env.log_command = saved

    def log_command(self, result):
        """Keep a finished command for the transaction's log"""
        log.debug("Ran %s: status %s", printable(" ".join(result.argv)), result.returncode)
        text = "$ %s\nstatus %s, %.1f s\n%s%s\n" % (
            shlex.join(result.argv),
            result.returncode,
            result.duration or 0.0,
            result.stdout,
            result.stderr,
        )
        phase = self.env.phase or "apply"
        self.commands[phase] = self.commands.get(phase, "") + text

    def write_logs(self, tx):
        """
        logs/<phase>.log, best effort: after the final state, which matters
        more. Without a record the directory must stay empty, because one
        that holds anything else counts as invalid.
        """
        if tx.disk_state() == "interrupted":
            return
        for phase, text in sorted(self.commands.items()):
            _quietly(self._append_log, tx.txdir + "/logs", phase, text)
        self.commands = {}

    def _append_log(self, directory, phase, text):
        writer = self.env.writer
        writer.make_dir(directory, 0o700)
        path = "%s/%s.log" % (directory, phase)
        old = writer.read(path) if writer.state(path).exists else b""
        data = old + text.encode("utf-8", errors="replace")
        writer.atomic_write(path, data, 0o600, label=False)

    def watch_packages(self):
        """
        For a boot operation: refuse while a program works on boot files or
        a package manager holds the rpm lock, then keep that lock and scan
        again before every grubby and dracut call. Returns (refusals, notes).
        """
        env = self.env
        found = _hostinspect().package_managers(env)
        if found.busy:
            return [busy_refusal(found.busy)], []
        try:
            self.stack.enter_context(env.rpm_lock())
        except hostrun.PackageManagerBusy:
            message = _("Another program holds the rpm transaction lock.")
            advice = _(
                "A package manager, PackageKit or dnf5daemon is installing updates; wait until "
                "it finishes, then run the command again."
            )
            return [Refusal("package-manager", message, advice)], []
        env.package_scan = lambda: busy_programs(_hostinspect().package_managers(env).busy)
        if not found.commands and not found.daemons:
            return [], []
        # Shown with the result, when the user can do something about it
        note = _(
            "Updates started in GNOME Software or with dnf in the meantime may have failed; start "
            "them again."
        )
        return [], [note]


def joined(names):
    """ "a", "a and b" or "a, b and c" """
    names = [str(name) for name in names]
    if len(names) < 2:
        return "".join(names)
    return _("%(first)s and %(last)s") % {"first": ", ".join(names[:-1]), "last": names[-1]}


def busy_programs(busy):
    """
    The names of the programs in PackageManagers.busy, each once: one dracut
    is several processes, and kernel-install has some with another comm
    """
    if busy:
        log.info("At work on boot files: %s", busy)
    known = _hostinspect().BOOT_FILE_PROGRAMS
    # The path of a program that was replaced ends with " (deleted)"
    names = [(comm, os.path.basename(exe or "").partition(" ")[0]) for _pid, comm, exe in busy]
    return sorted(known & {name for pair in names for name in pair})


def busy_refusal(busy):
    """The refusal "package-manager" for the programs in PackageManagers.busy"""
    names = busy_programs(busy)
    message = ngettext(
        "%(names)s is changing packages or boot files; wait until it finishes, then run the "
        "command again.",
        "%(names)s are changing packages or boot files; wait until they finish, then run the "
        "command again.",
        len(names),
    ) % {"names": joined(names)}
    return Refusal("package-manager", message)


def _rollback_command(txid):
    return "sudo bluevm-host rollback %s" % txid


def _abandon_command(txid):
    return _rollback_command(txid) + " --abandon"


def _invalid_refusal(entry):
    if entry.get("error"):
        message = _("The record of %(txid)s cannot be read: %(error)s") % entry
    else:
        # From the journal, which does not say why
        message = _("The record of %(txid)s cannot be read.") % entry
    advice = _("Run '%(command)s'.") % {"command": _abandon_command(entry["txid"])}
    return Refusal("record-invalid", message, advice)


def _open_refusal(entry):
    message = _("%(txid)s (%(operation)s, %(state)s) is not finished.") % {
        "txid": entry["txid"],
        "operation": entry["operation"],
        "state": entry["state"],
    }
    advice = _(
        "If bluevm-host is still running, wait until it has finished. Otherwise run "
        "'%(rollback)s', or after a repair by hand '%(abandon)s'."
    ) % {
        "rollback": _rollback_command(entry["txid"]),
        "abandon": _abandon_command(entry["txid"]),
    }
    return Refusal("open-transaction", message, advice)


def _overlaps(entry, change_ids):
    """
    True when ``entry`` shares a change id with ``change_ids``. Neither an
    invalid record nor the journal says which ids there are: then it is the
    whole class of the operation.
    """
    if entry.get("change_ids") is not None:
        return bool(set(change_ids) & set(entry["change_ids"]))
    patterns = OPERATION_CHANGE_IDS.get(entry["operation"], ("*",))
    return any(_matches_any(change_id, patterns) for change_id in change_ids)


def blocking_refusals(entries, change_ids, overlapping_only):
    """
    The refusals of the open and invalid records in ``entries`` for a
    change with ``change_ids``. Each of them blocks every change; with
    ``overlapping_only``, for an emergency exit and for the rollback of an
    open record, only one that shares a change id with it.
    """
    refusals = []
    for entry in entries:
        if entry["state"] not in OPEN_STATES + ("invalid",):
            continue
        if overlapping_only and not _overlaps(entry, change_ids):
            continue
        refusal = _invalid_refusal if entry["state"] == "invalid" else _open_refusal
        refusals.append(refusal(entry))
    return refusals


def usable_exits(entries):
    """
    The EMERGENCY_EXITS that work beside the open and invalid records in
    ``entries``, by the class of their operations: the journal knows no more
    """
    blocking = [dict(entry, change_ids=None) for entry in entries]
    return [
        name
        for name in EMERGENCY_EXITS
        if not blocking_refusals(blocking, OPERATION_CHANGE_IDS[name], overlapping_only=True)
    ]


def _unreadable_refusal(error):
    """For records that nobody can trust: ``error`` is what the store raised"""
    advice = _(
        "Check %(path)s: it and the directories above it have to belong to root, and nobody "
        "else may write to them."
    ) % {"path": printable(error.hostpath)}
    return Refusal("records-unreadable", str(error), advice)


def plan_refusals(env, store, operation, plan):
    """
    label_refusal() and the refusals of the open and invalid records for
    the preview of ``plan``, without the lock: from the records for root,
    else as far as the journal shows them. apply() looks at these again
    under the lock.
    """
    label = label_refusal(env, plan)
    refusals = [label] if label is not None else []
    try:
        entries = store.records() if env.privileged else store.journal()
    except HostWriteError as e:
        return [_unreadable_refusal(e), *refusals]
    except JournalUnreadable as e:
        log.info("No open transaction can be seen: %s", e)
        return refusals
    change_ids = [change.change_id for change in plan.changes]
    overlapping_only = operation in EMERGENCY_EXITS
    return blocking_refusals(entries, change_ids, overlapping_only) + refusals


def _refused(plan, refusals, state=None, txid=None):
    """Exit 8 with ``plan`` and the refusals that the engine found"""
    refused = Plan(
        plan.operation,
        plan.changes,
        warnings=plan.warnings,
        refusals=refusals,
        reboot_required=plan.reboot_required,
        backup_bytes=plan.backup_bytes,
        finished=plan.finished,
        entry=plan.entry,
    )
    return TxResult(state, txid, hostcli.EXIT_REFUSED, plan=refused)


def plan_changed_text(plan, shown):
    """
    What to say for exit status 10 with the new ``plan``. ``shown`` is True
    when the reader sees it above this text and the same command applies it.
    """
    text = _("Something changed while this command waited; nothing was changed.")
    if shown and not plan.refusals:
        text += " " + _("The plan above is the new one: run the command again to apply it.")
    return text


def _shows_plans(argv):
    """
    The ``shown`` of plan_changed_text() for the command line ``argv``: with
    --json no plan is printed as text, and with --expect-plan the same
    command ends like this again
    """
    return not {"--json", "--expect-plan"} & {word.partition("=")[0] for word in argv}


def _plan_changed(plan, state=None, txid=None, shown=False):
    message = plan_changed_text(plan, shown)
    return TxResult(state, txid, hostcli.EXIT_PLAN_CHANGED, [message], plan=plan)


def _busy(state=None, txid=None):
    message = _(
        "Another bluevm-host, or a command that one started, is still working; nothing was "
        "changed. Try again when it has finished."
    )
    return TxResult(state, txid, hostcli.EXIT_BUSY, [message])


def _cancelled(error, state=None, txid=None):
    """A signal came before anything was changed"""
    message = _("Cancelled by %(signal)s; nothing was changed.") % {"signal": error}
    return TxResult(state, txid, hostcli.EXIT_FAILED_RESTORED, [message])


def _restart_message():
    return _("Restart required.")


def removal_guide_text():
    """Where the user reads how to remove by hand what bluevm-host made"""
    return _(
        "See 'Removing blueVM by hand' in BLUEVM-HOST.md; the package puts it below "
        "/usr/share/doc."
    )


def _interrupted_message():
    return _("Interrupted; the restore finished first.")


def _error_text(error):
    """An exception as the cause of a failure"""
    if isinstance(error, hostrun.PackageManagerBusy):
        return _("%(names)s started to change packages or boot files.") % {"names": error}
    return str(error) or type(error).__name__


def _attempt(env, step, action):
    """Call ``action`` with ``step`` under the step rule; the error text, or None"""
    env.active_step = step
    try:
        action(step)
    except Exception as e:
        log.info("Step %s (%s): %s", step.index, step.kind, e, exc_info=True)
        return _error_text(e)
    finally:
        env.active_step = None
    return None


def _undo_steps(env, tx, steps):
    """
    Undo ``steps`` in reverse order, then after_undo_all() of the derived
    ones and verify_undone() of all. A failure stops neither the other
    steps nor, when the record cannot be saved, this step: a full disk must
    not keep the host half-changed. Returns the problems.
    """
    problems = []

    def undo(step):
        env.fault_point("undo:%d:undo" % step.index, step.target)
        step.undo(env, tx.txdir)
        env.fault_point("undo:%d:undone" % step.index, step.target)

    def after_undo_all(step):
        env.fault_point("undo:%d:after-undo-all" % step.index, step.target)
        step.after_undo_all(env, tx.txdir)

    def verify(step):
        env.fault_point("undo:%d:verify" % step.index, step.target)
        found = step.verify_undone(env)
        if found:
            raise StepFailed(" ".join(found))

    def run(step, action):
        problem = _attempt(env, step, action)
        if problem is not None:
            step.status = "undo-failed"
            if problem not in problems:
                problems.append(problem)
        return problem is None

    for step in reversed(steps):
        _quietly(tx.set_status, step, "undoing")
        if run(step, undo):
            step.status = "undone"
        _quietly(tx.save)
    for step in steps:
        if step.derived:
            run(step, after_undo_all)
    for step in steps:
        run(step, verify)
    return problems


def _undo_order(steps):
    """The order in which an undo of ``steps`` takes effect: reversed, the derived ones last"""
    order = [step for step in reversed(steps) if not step.derived]
    return order + [step for step in steps if step.derived]


def _manual_undo(env, tx, steps):
    """The commands that undo ``steps`` by hand, in the order to run them"""
    commands = []
    for step in _undo_order(steps):
        try:
            commands += step.manual_undo(env, tx.txdir)
        except Exception as e:
            log.info("No manual steps for step %s: %s", step.index, e)
    return commands


def _repair_notes(env, tx, steps):
    """What the user has to repair without a command, because a backup cannot be used"""
    notes = []
    for step in _undo_order(steps):
        try:
            notes += step.repair_notes(env, tx.txdir)
        except Exception as e:
            log.info("No repair notes for step %s: %s", step.index, e)
    return notes


def _step_messages(steps):
    return [message for step in steps for message in step.messages]


def _restart_lines(env, steps):
    return [line for step in steps for line in step.restart_lines(env)]


#########
# Apply #
#########


def apply(env, store, operation, argv, plan, replan):
    """
    Make the changes of ``plan``, which the user confirmed. ``replan()``
    inspects the host again under the lock. Returns a TxResult; an
    exception means that no step had started.
    """
    change_ids = [change.change_id for change in plan.changes]
    if operation not in OPERATION_CHANGE_IDS or not in_operation_class(operation, change_ids):
        # Its record could not be read again
        raise ValueError("%s has change ids outside OPERATION_CHANGE_IDS" % operation)
    refusal = container_refusal(env)
    if refusal is not None:
        return _refused(plan, [refusal])
    store.ensure_layout()
    boot = _is_boot(plan)
    try:
        with _Run.locked(env, store, boot, cancellable=True) as run:
            store.reconcile()
            refusals = blocking_refusals(
                store.records(), change_ids, overlapping_only=operation in EMERGENCY_EXITS
            )
            if refusals:
                return _refused(plan, refusals)
            fresh = replan()
            if not fresh.refusals and (fresh.satisfied or not fresh.changes):
                return TxResult(None, None, hostcli.EXIT_OK, [_("Nothing to do.")])
            if fresh.digest() != plan.digest():
                return _plan_changed(fresh, shown=_shows_plans(argv))
            if fresh.refusals:
                return _refused(fresh, fresh.refusals)
            refusals, notes = run.watch_packages() if boot else ([], [])
            if refusals:
                return _refused(fresh, refusals)
            tx = _new_transaction(env, store, operation, argv, fresh)
            return _apply_steps(env, run, tx, fresh, notes)
    except LockBusy:
        return _busy()
    except hostrun.Cancelled as e:
        return _cancelled(e)


def _new_transaction(env, store, operation, argv, plan):
    """The transaction of ``plan``; so far only its empty directory exists"""
    txid = store.new_txid(operation)
    created = txid_created(txid)
    record = {
        "format": RECORD_FORMAT,
        "txid": txid,
        "operation": operation,
        "argv": list(argv),
        "tool_version": _tool_version(),
        "requested_by_uid": env.requested_by_uid(),
        "from_source": bool(plan.record_fields.get("from_source", False)),
        "code_dir": env.code_dir,
        "created": created,
        "updated": created,
        "state": "applying",
        "applied_at": None,
        "plan_digest": plan.digest(),
        "reboot_required": bool(plan.reboot_required),
        "change_ids": sorted({change.change_id for change in plan.changes}),
        "steps": [],
        "failure": None,
        "rollback": None,
        "rolled_back_at": None,
        "abandoned_at": None,
    }
    if operation == "setup-vfio" or "fallback" in plan.record_fields:
        record["fallback"] = plan.record_fields.get("fallback")
    tx = Transaction(store, record, plan.steps)
    record["steps"] = [step.to_json() for step in tx.steps]
    return tx


def _tool_version():
    from ..buildconfig import BuildConfig

    return BuildConfig.version


def _apply_steps(env, run, tx, plan, notes):
    """Section 5.5, apply steps 5 to 7, and the restore when one of them fails"""
    env.phase = "apply"
    step = None
    try:
        tx.store.open_record(tx.record)
        for step in tx.steps:
            env.check_cancel()
            env.active_step = step
            step.untouched = True
            step.snapshot(env, tx.txdir)
            tx.set_status(step, "snapshotted")
            tx.set_status(step, "applying")
            step.untouched = False
            step.apply(env, tx.txdir)
            _require_applied(env, step)
            tx.set_status(step, "applied")
            env.active_step = None
        env.check_cancel()
        for each in tx.steps:
            env.active_step = each
            _require_applied(env, each)
        env.active_step = None
        tx.transition("applied", applied_at=tx.store.now())
    except Exception as e:
        return _restore(env, run, tx, step, e)
    _quietly(tx.store.prune_images, tx.record)
    run.write_logs(tx)
    messages = notes + _step_messages(tx.steps)
    messages.append(_("Applied as %(txid)s.") % {"txid": tx.txid})
    messages.append(_("Undo: %(command)s") % {"command": _rollback_command(tx.txid)})
    if plan.reboot_required:
        messages.append(_restart_message())
        messages += _restart_lines(env, tx.steps)
    return TxResult(
        "applied",
        tx.txid,
        hostcli.EXIT_OK,
        messages,
        reboot_required=bool(plan.reboot_required),
    )


def _require_applied(env, step):
    problems = step.verify_applied(env)
    if problems:
        raise StepFailed(" ".join(problems))


def _restore(env, run, tx, step, error):
    """
    After the failure or cancel ``error`` at ``step``: undo everything that
    started and close the record. Bookkeeping that cannot be written never
    stops the undo; the state on disk decides the exit status.
    """
    cause = _error_text(error)
    log.info("%s failed, restoring: %s", tx.txid, cause, exc_info=True)
    env.active_step = None
    for each in tx.steps:
        each.messages = []
    cancelled = isinstance(error, hostrun.Cancelled)
    if cancelled:
        # Reported below; another signal asks to interrupt the restore
        env.cancel = None
    # Cancelled before its snapshot, a step has not started
    if step is not None and not (cancelled and step.status == "pending"):
        step.status = "failed"
    # The write of the state "applied" may be what failed
    tx.record["applied_at"] = None
    tx.record["failure"] = {
        "step": step.index if step is not None else None,
        "error": cause,
        "cancelled": cancelled,
    }
    if step is not None:
        # Without a step open_record() failed. Then the journal may not list
        # the transaction, and an open record must never be unlisted.
        _quietly(tx.transition, "restoring")
    env.phase = "undo"
    started = tx.started()
    problems = _undo_steps(env, tx, started)
    _quietly(tx.transition, "restore-failed" if problems else "failed-restored")
    state = tx.disk_state()
    closed = state in CLOSED_STATES or state == "interrupted"
    if closed:
        _quietly(tx.store.drop_images, tx.record)
    run.write_logs(tx)
    signals = [_interrupted_message()] if env.cancel else []
    if cancelled and closed and not problems:
        message = _("Cancelled by %(signal)s; the previous state was restored.")
        messages = [message % {"signal": cause}]
    else:
        messages = [_("The change failed: %(error)s") % {"error": cause}]
        if closed and not problems:
            messages.append(_("The previous state was restored."))
    messages += _step_messages(tx.steps)
    if closed and not problems:
        return TxResult(state, tx.txid, hostcli.EXIT_FAILED_RESTORED, messages + signals)
    return _incomplete(env, tx, started, state, messages, problems, signals)


def _incomplete(env, tx, steps, state, messages, problems, signals):
    """Exit 7: the record stays open, and commands say how to finish"""
    if problems:
        messages = messages + [_("The previous state was not restored completely:")] + problems
    else:
        messages = messages + [
            _("The previous state was restored, but the record of %(txid)s could not be closed.")
            % {"txid": tx.txid}
        ]
    repairs = _repair_notes(env, tx, steps)
    messages += signals + repairs
    messages.append(_("Finish with these commands:"))
    # The rollback checks the result, but it needs the backup
    last = _abandon_command(tx.txid) if repairs else _rollback_command(tx.txid)
    return TxResult(
        state,
        tx.txid,
        hostcli.EXIT_RESTORE_INCOMPLETE,
        messages,
        _manual_undo(env, tx, steps) + [last],
    )


########################
# Rollback and abandon #
########################


class _Found:
    """
    What rollback or abandon found for a transaction id: a plan, or the
    result ``done`` when there is nothing to do. ``lagging`` means that the
    journal does not show this state yet.
    """

    def __init__(self, entry=None, plan=None, tx=None, done=None, lagging=False):
        self.entry = entry
        self.plan = plan
        if plan is not None:
            plan.entry = entry
        self.tx = tx
        self.done = done
        self.lagging = lagging

    @property
    def state(self):
        return self.entry["state"] if self.entry else None


def rollback(env, store, txid, dry_run=False, expect=None, confirm=None):
    """
    Undo the transaction ``txid`` (section 5.5). ``expect`` is the digest
    that the plan must have. ``confirm(plan)`` shows the plan and returns
    whether to go on; it is called without the lock, and the plan is made
    again under it. The plan of a dry run and of a refusal is in the result.
    """
    return _close(env, store, txid, dry_run, expect, confirm, _find_rollback, _run_rollback)


def abandon(env, store, txid, dry_run=False, expect=None, confirm=None):
    """
    Mark an open, applied or invalid record as abandoned, for a host that
    was repaired by hand. Only the bookkeeping changes, and no other record
    refuses it. The arguments are those of rollback().
    """
    return _close(env, store, txid, dry_run, expect, confirm, _find_abandon, _run_abandon)


def _close(env, store, txid, dry_run, expect, confirm, find, run_locked):
    """Preview, confirm, lock, plan again: the common part of rollback and abandon"""
    if not env.privileged:
        message = _("Needs root: only root can read the record of %(txid)s.") % {"txid": txid}
        return TxResult(None, txid, hostcli.EXIT_NEEDS_ROOT, [message])
    found = find(env, store, txid)
    if found.lagging and not dry_run and container_refusal(env) is None:
        return _settle(env, store, txid, found, find)
    if found.done is not None:
        return found.done
    refusals = [container_refusal(env), label_refusal(env, found.plan)]
    refusals = found.plan.refusals + [each for each in refusals if each is not None]
    if refusals:
        return _refused(found.plan, refusals, found.state, txid)
    if dry_run:
        return TxResult(found.state, txid, hostcli.EXIT_OK, plan=found.plan)
    digest = found.plan.digest()
    if expect is not None and expect != digest:
        return _plan_changed(found.plan, found.state, txid)
    if confirm is not None and not confirm(found.plan):
        message = _("Nothing was changed.")
        return TxResult(found.state, txid, hostcli.EXIT_NOT_CONFIRMED, [message])
    store.ensure_layout()
    try:
        with _Run.locked(env, store, _is_boot(found.plan), cancellable=True) as run:
            store.reconcile()
            before = found.state
            found = find(env, store, txid)
            if found.done is not None:
                return found.done
            if before in OPEN_STATES and found.state == "applied":
                return _finished_meanwhile(found, txid)
            if found.plan.refusals:
                return _refused(found.plan, found.plan.refusals, found.state, txid)
            if found.plan.digest() != digest:
                return _plan_changed(found.plan, found.state, txid)
            return run_locked(env, run, found)
    except LockBusy:
        return _busy(found.state, txid)
    except hostrun.Cancelled as e:
        return _cancelled(e, found.state, txid)


def _finished_meanwhile(found, txid):
    """
    Exit 10 for a change that looked unfinished and is applied. Nobody has
    asked to undo a finished change, so what else is wrong with that does not
    matter here.
    """
    message = _("bluevm-host has finished this change in the meantime; nothing was undone.")
    return TxResult(
        found.state,
        txid,
        hostcli.EXIT_PLAN_CHANGED,
        [message],
        plan=found.plan,
        finished_meanwhile=True,
    )


def _settle(env, store, txid, found, find):
    """
    The journal lags behind what was found: only the bookkeeping changes
    """
    store.ensure_layout()
    try:
        with _Run.locked(env, store, boot=False, cancellable=True):
            store.reconcile()
            found = find(env, store, txid)
    except LockBusy:
        return _busy(found.state, txid)
    except hostrun.Cancelled as e:
        return _cancelled(e, found.state, txid)
    if found.done is not None:
        return found.done
    if found.state == "applied":
        return _finished_meanwhile(found, txid)
    if found.plan.refusals:
        return _refused(found.plan, found.plan.refusals, found.state, txid)
    # It had only started when it was looked at, and has gone on since
    return _plan_changed(found.plan, found.state, txid)


def _journaled_state(store, txid):
    """The state of ``txid`` in the journal, None when that does not tell"""
    try:
        return {item["txid"]: item["state"] for item in store.journal()}.get(txid)
    except JournalUnreadable:
        return None


def _find_record(store, txid):
    """
    The _Found of a transaction without a valid record that is left to
    close, or its entry
    """
    entry = store.load(txid)
    journaled = _journaled_state(store, txid)
    if (entry or {}).get("state") == "interrupted" or (
        entry is None and journaled == "interrupted"
    ):
        message = _("Nothing to do: %(txid)s stopped before it changed anything") % {"txid": txid}
        done = TxResult("interrupted", txid, hostcli.EXIT_OK, [message])
        return _Found(entry, done=done, lagging=entry is not None), None
    if entry is None:
        refusal = Refusal(
            "record-missing",
            _("The record of %(txid)s is missing.") % {"txid": txid},
            removal_guide_text(),
        )
        # As long as the journal lists it as open or invalid, every preview
        # without root is refused
        lagging = journaled not in (None, "lost")
        return _Found(plan=Plan("rollback", refusals=[refusal]), lagging=lagging), None
    if entry["state"] in CLOSED_STATES:
        message = _("Nothing to do: %(txid)s is already %(state)s.") % {
            "txid": txid,
            "state": entry["state"],
        }
        done = TxResult(entry["state"], txid, hostcli.EXIT_OK, [message])
        return _Found(entry, done=done, lagging=journaled != entry["state"]), None
    return None, entry


def _find_rollback(env, store, txid):
    """Rollback steps 1 to 4"""
    found, entry = _find_record(store, txid)
    if found is not None:
        return found
    if entry["state"] == "invalid":
        return _Found(entry, plan=Plan("rollback", refusals=[_invalid_refusal(entry)]))
    tx = Transaction.load(store, entry)
    others = [other for other in store.records() if other["txid"] != txid]
    refusals = _later_refusals(entry, others)
    refusals += blocking_refusals(
        others, entry["change_ids"], overlapping_only=entry["state"] != "applied"
    )
    plan = Plan("rollback", refusals=refusals) if refusals else _inverse_plan(env, tx)
    # As long as the journal lists a finished change as open, the Host Check
    # offers this rollback, and every preview without root is refused
    lagging = entry["state"] == "applied" and _journaled_state(store, txid) in OPEN_STATES
    return _Found(entry, plan=plan, tx=tx, lagging=lagging)


def _later_refusals(record, others):
    later = [
        other["txid"]
        for other in others
        if other["txid"] > record["txid"]
        and other["state"] in OPEN_STATES + ("applied",)
        and set(other["change_ids"]) & set(record["change_ids"])
    ]
    if not later:
        return []
    message = _("A later transaction changed the same things: %(txids)s") % {
        "txids": ", ".join(later)
    }
    return [Refusal("later-transaction", message, _("Roll back the later one first."))]


def _drift_advice(tx):
    """What to do when the rollback would undo changes by others"""
    names = {"command": _abandon_command(tx.txid)}
    remove = "remove-" + tx.record["operation"].partition("-")[2]
    if remove not in hostcli.SUBCOMMANDS:
        return _("Check the file, then run '%(command)s'.") % names
    names["remove"] = "sudo bluevm-host " + remove
    return _("Check the file, then run '%(command)s' or '%(remove)s'.") % names


def _inverse_plan(env, tx):
    """The changes, notes and drift refusals of a rollback"""
    started = tx.started()
    refusals = []
    advice = _drift_advice(tx)
    for step in started:
        for problem in step.drift(env):
            own = isinstance(problem, Refusal)
            refusals.append(problem if own else Refusal("drift", problem, advice))
    if refusals:
        return Plan("rollback", refusals=refusals)
    reboot = any(step.restart_required for step in started)
    notes = [_restart_message()] if reboot else []
    if not started:
        notes.append(_("Nothing had been changed yet: only the record is closed."))
    for step in started:
        notes += [note for note in step.undo_notes(env) if note not in notes]
    return Plan(
        "rollback",
        changes=[change for step in _undo_order(started) for change in step.preview_undo(env)],
        steps=started,
        notes=notes,
        reboot_required=reboot,
        finished=tx.record["state"] == "applied",
    )


def _run_rollback(env, run, found):
    """Rollback steps 7 and 8, under the lock"""
    tx = found.tx
    messages = []
    if _is_boot(found.plan):
        refusals, messages = run.watch_packages()
        if refusals:
            return _refused(found.plan, refusals, found.state, tx.txid)
    started = tx.started()
    info = {"started": tx.store.now(), "requested_by_uid": env.requested_by_uid()}
    # The last safe point: the undo runs to its end
    env.check_cancel()
    try:
        tx.transition("rolling-back", rollback=info)
    except Exception as e:
        # Without this write no step may be undone. When it reached the disk
        # after all, the record is open and the same command goes on.
        if tx.disk_state() != "rolling-back":
            raise
        return _incomplete(env, tx, started, "rolling-back", messages, [_error_text(e)], [])
    env.phase = "undo"
    problems = _undo_steps(env, tx, started)
    if problems:
        _quietly(tx.transition, "rollback-failed", rollback=dict(info, problems=problems))
    else:
        reboot = any(step.restart_required for step in started)
        fields = {"rolled_back_at": tx.store.now(), "reboot_required": reboot}
        _quietly(tx.transition, "rolled-back", **fields)
    state = tx.disk_state()
    if state == "rolled-back":
        _quietly(tx.store.drop_images, tx.record)
    run.write_logs(tx)
    signals = [_interrupted_message()] if env.cancel else []
    messages += _step_messages(tx.steps)
    if state != "rolled-back":
        return _incomplete(env, tx, started, state, messages, problems, signals)
    messages = messages + [_("%(txid)s was rolled back.") % {"txid": tx.txid}] + signals
    if reboot:
        messages.append(_restart_message())
        messages += _restart_lines(env, started)
    return TxResult(state, tx.txid, hostcli.EXIT_OK, messages, reboot_required=reboot)


def _find_abandon(env, store, txid):
    """The plan of --abandon: one change of blueVM's own bookkeeping"""
    found, entry = _find_record(store, txid)
    if found is not None:
        return found
    params = {"state": entry["state"]}
    if entry["state"] == "invalid":
        refusal = _foreign_refusal(env, store, entry)
        if refusal is not None:
            return _Found(entry, plan=Plan("rollback", refusals=[refusal]))
        tx = None
        details = [entry["error"]] + _invalid_details(env, store, txid, params)
    else:
        tx = Transaction.load(store, entry)
        details = _step_details(env, tx)
    details += _by_hand_lines(env, tx, entry)
    text = _("Mark %(txid)s as abandoned; nothing else on the host changes") % {"txid": txid}
    change = Change("record:" + txid, "record", "abandon", txid, params, text, details=details)
    return _Found(entry, plan=Plan("rollback", changes=[change]), tx=tx)


def _by_hand_lines(env, tx, entry):
    """
    What is left to do by hand when the record ``entry`` is closed. ``tx`` is
    None for one that cannot be read.
    """
    if entry["operation"] == "remove-hooks" and _hook_is_gone(env):
        # The commands of the undo would bring it back
        lines = [_("The hook is gone already, so nothing is left to do by hand.")]
        if entry["state"] in ("rolling-back", "rollback-failed"):
            # Whoever asked for this rollback wants the hook back
            lines.append(_("To have it back, run 'sudo bluevm-host install-hooks' after this."))
        return lines
    if tx is None:
        lines = [removal_guide_text()]
        command = MANUAL_REMOVAL.get(entry["operation"])
        commands = [command] if command else []
    else:
        lines = _repair_notes(env, tx, tx.started())
        commands = _manual_undo(env, tx, tx.started())
    if commands:
        lines.append(_("These commands would finish the job by hand:"))
        lines += ["  " + command for command in commands]
    return lines


def _hook_is_gone(env):
    """HookState.gone, or False when nobody can tell"""
    try:
        return importlib.import_module(".hooks", __package__).hook_state(env).gone
    except Exception as e:
        log.info("The state of the hook is not known: %s", e)
        return False


def _foreign_refusal(env, store, entry):
    """
    The refusal of --abandon when it cannot write a new record, or None:
    what is in the place of the record or of its directory is nothing that
    bluevm-host made, and nobody but the user may decide about that
    """
    txdir = store.txdir(entry["txid"])
    record = txdir + "/" + RECORD_NAME
    remove = _("If nobody needs it, remove it with '%(command)s'.")
    again = " " + _("Then run '%(command)s'.") % {"command": _abandon_command(entry["txid"])}
    found = env.writer.state(txdir)
    if found.exists and found.ftype != "dir":
        # Without the directory there is no record left to close
        advice = remove % {"command": "sudo rm -f " + txdir}
        return Refusal("record-invalid", entry["error"], advice)
    try:
        ftype = env.writer.state(record).ftype
    except HostWriteError as e:
        if e.hostpath != record:
            command = "sudo chown root:root %s && sudo chmod 0700 %s" % (txdir, txdir)
            advice = _("Give it back to root with '%(command)s'.") % {"command": command}
            return Refusal("record-invalid", entry["error"], advice + again)
        # A file that cannot be read cannot be kept as a copy either
        ftype = "other"
    if ftype in (None, "file"):
        return None
    command = "sudo rm %s %s" % ("-r" if ftype == "dir" else "-f", record)
    return Refusal("record-invalid", entry["error"], remove % {"command": command} + again)


def _invalid_details(env, store, txid, params):
    """What the unreadable record.json looks like; its hash goes into the digest"""
    path = store.txdir(txid) + "/" + RECORD_NAME
    try:
        state = env.writer.state(path)
    except HostWriteError as e:
        params["sha256"] = None
        return [str(e)]
    params["sha256"] = state.sha256
    return ["%s: %s" % (path, state_text(state.to_json()))]


def _step_details(env, tx):
    """Lines about every started step, for a host in any condition"""
    lines = []
    for step in tx.started():
        lines.append("%d. %s %s: %s" % (step.index, step.kind, step.target, step.status))
        try:
            lines += ["   " + line for line in step.state_lines(env)]
        except Exception as e:
            lines.append("   " + _error_text(e))
    return lines


def _run_abandon(env, run, found):
    """Close the record: only blueVM's bookkeeping changes"""
    env.check_cancel()
    store = run.store
    entry = found.entry
    txid = entry["txid"]
    now = store.now()
    if entry["state"] != "invalid":
        store.transition(entry, "abandoned", abandoned_at=now)
    else:
        names = env.writer.list_dir(store.txdir(txid))
        if RECORD_NAME in names and INVALID_NAME not in names:
            path = store.txdir(txid) + "/"
            env.writer.copy_out(path + RECORD_NAME, path + INVALID_NAME)
        record = {
            "format": RECORD_FORMAT,
            "txid": txid,
            "operation": entry["operation"],
            "created": entry["created"],
            "change_ids": [],
            "steps": [],
            "invalid_record": INVALID_NAME,
        }
        store.transition(record, "abandoned", abandoned_at=now)
    message = _("%(txid)s is abandoned: it does not block other changes any more.")
    return TxResult("abandoned", txid, hostcli.EXIT_OK, [message % {"txid": txid}])
