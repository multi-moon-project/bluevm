# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The command "setup-looking-glass" of bluevm-host: it prepares the shared
memory file through which Looking Glass shows the picture of a VM.

The file lies in /dev/shm, which is empty after every restart and where
every user may make files. So the command writes a file with two lines for
systemd, which then prepares the shared memory file at every start, and lets
systemd do the same at once.

The shared memory file can hold pictures of the Windows desktop. Nothing
here opens it: a file that is there goes without a look at its content, and
no undo brings that back.

docs/rancangan/FASE5-LOOKING-GLASS.md, section 6, has the design.
"""

import errno
import fnmatch
import os
import re
import shlex
import stat

from . import hostcli
from . import hostinspect
from . import hostrun
from . import hostwrite
from . import lgshm
from . import txn
from . import vfio
from ..logger import log
from .hostrun import TMPFILES_CONF, printable
from .hostwrite import HostWriteError
from .lgshm import SHM_GROUP, SHM_LABEL, SHM_MODE, SHM_PATH, SHM_USER

NAME = "setup-looking-glass"
TMPFILES_DIR = os.path.dirname(TMPFILES_CONF)
TMPFILES_TEXT = """\
# Managed by bluevm-host. To undo setup-looking-glass, see "bluevm-host history".
# bluevm-format: 1
# The shared memory file of Looking Glass. QEMU (the owner) and the
# administrators of this computer (the group wheel) may open it.
f %(path)s %(mode)04o %(user)s %(group)s -
t %(path)s - - - - security.selinux=%(label)s
""" % {
    "path": SHM_PATH,
    "mode": SHM_MODE,
    "user": SHM_USER,
    "group": SHM_GROUP,
    "label": SHM_LABEL,
}
# Where systemd-tmpfiles looks for files. Of several with one name it reads
# only the first.
TMPFILES_DIRS = (
    "/etc/tmpfiles.d",
    "/run/tmpfiles.d",
    TMPFILES_DIR,
    "/usr/lib/tmpfiles.d",
)

_TOOL = "systemd-tmpfiles"
_SHM_DIR = os.path.dirname(SHM_PATH)
# The types of lines that also change everything below their path
_RECURSIVE_TYPES = frozenset("AHKTZ")
_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_BRACES_RE = re.compile(r"\{([^{}]*)\}")


#########
# Texts #
#########


def _programs_text(holders):
    """The programs that have the file open, by name"""
    return ", ".join(
        "%s (pid %d)" % (printable(holder.comm or _("unknown")), holder.pid) for holder in holders
    )


def _rights_text(owner, group, mode, label):
    names = {"owner": owner, "group": group, "mode": "%04o" % mode, "label": label}
    return _("owner %(owner)s, group %(group)s, mode %(mode)s, SELinux label %(label)s") % names


def _facts_text(facts, owner=None, group=None):
    """
    The ShmFacts in words, without the size. ``owner`` and ``group`` are
    names for the ids.
    """
    if not facts.exists:
        return _("absent")
    text = _rights_text(
        printable(owner or facts.uid),
        printable(group or facts.gid),
        facts.mode,
        printable(facts.label or _("none")),
    )
    if facts.nlink > 1:
        names = ngettext("%(count)d name", "%(count)d names", facts.nlink)
        text += ", " + names % {"count": facts.nlink}
    if facts.has_acl:
        text += ", " + _("an access control list")
    return text


def _not_a_file_text():
    return _("%(path)s is not a regular file.") % {"path": SHM_PATH}


def _unreadable_text(error):
    return _("%(path)s cannot be examined: %(error)s") % {"path": SHM_PATH, "error": error}


def _restart_text():
    return _("Restart the computer, which sets up %(path)s again.") % {"path": _SHM_DIR}


def _unreadable_refusal(error):
    return txn.Refusal("shm-unreadable", _unreadable_text(error), _restart_text())


############
# The step #
############


def _state(facts):
    """The ShmFacts as JSON, for the record and for the digest of a plan"""
    if not facts.exists:
        return {"exists": False}
    return {
        "exists": True,
        "ftype": "file" if facts.is_regular else "other",
        "mode": facts.mode,
        "uid": facts.uid,
        "gid": facts.gid,
        "size": facts.size,
        "label": facts.label,
        "links": facts.nlink,
        "acl": facts.has_acl,
    }


def _no_state():
    return txn.RecordInvalid(_("a step does not say what was there before."))


def _valid_state(state):
    """True for what _state() gives"""
    if not isinstance(state, dict) or not isinstance(state.get("exists"), bool):
        return False
    if not state["exists"]:
        return True
    numbers = [state.get(name) for name in ("mode", "uid", "gid", "size", "links")]
    return (
        state.get("ftype") in ("file", "other")
        and all(isinstance(each, int) and not isinstance(each, bool) for each in numbers)
        and isinstance(state.get("acl"), bool)
        # None is a file without a label
        and isinstance(state.get("label", 0), (str, type(None)))
    )


def _loaded_state(data, name):
    """What _state() gave for the field ``name`` of a step's JSON, or None"""
    state = data.get(name)
    if state is not None and not _valid_state(state):
        raise _no_state()
    return state


def _known_facts(env):
    """The ShmFacts, or StepFailed when they cannot be read"""
    facts = lgshm.read_shm_facts(env.hostfs)
    if facts.error is not None:
        raise txn.StepFailed(_unreadable_text(facts.error))
    return facts


def _state_line(state):
    """What _state() gave in one line, for --abandon"""
    label = (state or {}).get("label")
    return " ".join([txn.state_text(state)] + ([printable(label)] if label else []))


def _file_ids(env):
    """The ids of SHM_USER and SHM_GROUP, None for one that does not exist"""
    user, group = env.nss.user_by_name(SHM_USER), env.nss.group(SHM_GROUP)
    return user and user[0], group and group[0]


def _own_lines(env, text=None):
    """
    True when TMPFILES_CONF is blueVM's, or has exactly the content
    ``text``, and only root can change it: root does what it says
    """
    config = vfio.read_config(env, TMPFILES_CONF)
    ours = config.ours if text is None else config.is_current(text)
    return ours and hostrun.code_trusted(env, TMPFILES_CONF)


class SharedMemoryStep(txn.Step):
    """
    Put a new shared memory file in the place of the one that is there, and
    let systemd prepare it with the lines in TMPFILES_CONF. With ``keep``
    the file is prepared already and stays as it is: then the step is only
    there for the undo.

    The undo comes after those of the other steps, because the lines decide.
    Without them the file goes. When there are lines from before this
    transaction, it is made again from them. A file that a program has open
    stays: a running VM would lose its picture.

    What others did to the file is never drift: QEMU changes its size, and a
    restart takes it away. Only a file that cannot be examined is in the way
    of the undo.
    """

    kind = "shared-memory"
    derived = True

    def __init__(self, keep=False):
        super().__init__()
        self.keep = keep
        # True for a step of a record. The computer may have been started
        # since that was written.
        self.from_record = False

    @property
    def target(self):
        return SHM_PATH

    def is_started(self):
        """
        In a record also when the step of the lines is. After a crash
        between the two, a restart has made the file from them. And without
        them a file that this step kept has to go too.
        """
        lines = [step for step in self.transaction.steps if step.target == TMPFILES_CONF]
        return super().is_started() or (
            self.from_record and any(step.is_started() for step in lines)
        )

    def _line(self, action, params, summary, diff=""):
        summary = summary % {"path": SHM_PATH, "lines": TMPFILES_CONF}
        change_id = "%s:%s" % (self.kind, SHM_PATH)
        return txn.Change(change_id, self.kind, action, SHM_PATH, params, summary, diff)

    def change(self, facts=None, owner=None, group=None):
        """The Change of this step; ``facts`` are the present ShmFacts, with names for the ids"""
        facts = facts or lgshm.ShmFacts()
        before = _state(facts)
        # QEMU changes it at any time
        before.pop("size", None)
        params = {
            "owner": "%s:%s" % (SHM_USER, SHM_GROUP),
            "mode": SHM_MODE,
            "label": SHM_LABEL,
            "before": before,
        }
        if self.keep:
            return self._line("ensure", params, _("Keep %(path)s, which is prepared already"))
        if facts.exists:
            summary = _("Remove %(path)s and make it anew, empty")
        else:
            summary = _("Make %(path)s, the shared memory file of Looking Glass")
        wanted = _rights_text(SHM_USER, SHM_GROUP, SHM_MODE, SHM_LABEL)
        lines = [
            _("Now: %s") % _facts_text(facts, owner, group),
            _("After the change: %s") % wanted,
        ]
        return self._line("ensure", params, summary, "".join(line + "\n" for line in lines))

    def snapshot(self, env, txdir):
        self.before = _state(_known_facts(env))

    def apply(self, env, txdir):
        self.untouched = True
        if self.keep:
            facts = _known_facts(env)
            if self._wrong(env, facts):
                raise txn.StepFailed(self._changed_text(SHM_PATH))
            self.after = _state(facts)
            return
        if not _own_lines(env, TMPFILES_TEXT):
            raise txn.StepFailed(self._changed_text(TMPFILES_CONF))
        # First, so that a missing tool leaves the old file
        tool = hostrun.resolve_tool(env, _TOOL)
        try:
            with self._changing():
                made = env.writer.make_shared_memory()
        except HostWriteError as e:
            if e.errno != errno.EEXIST:
                raise
            raise txn.StepFailed("%s %s" % (e, _("Run the command again."))) from e
        facts = self._prepare(env, tool, made)
        self.after = _state(facts)
        if facts.size or self._wrong(env, facts):
            raise txn.StepFailed(self._wrong_text(facts))

    @staticmethod
    def _changed_text(path):
        return _("%(path)s was changed by another program.") % {"path": path}

    def _prepare(self, env, tool, made):
        """
        Let systemd prepare the file ``made``, which make_shared_memory()
        returned, and return the ShmFacts afterwards
        """
        env.runner.run([tool, "--create", TMPFILES_CONF], mutating=True)
        facts = _known_facts(env)
        if not facts.exists:
            raise txn.StepFailed(self._wrong_text(facts))
        st = env.hostfs.lstat(SHM_PATH)
        if (st.st_dev, st.st_ino) != made:
            raise txn.StepFailed(self._changed_text(SHM_PATH))
        return facts

    @staticmethod
    def _wrong(env, facts):
        """True when the file is not prepared, whatever its size"""
        return not lgshm.is_prepared(facts, *_file_ids(env))

    @staticmethod
    def _wrong_text(facts):
        # The exit status of the tool does not tell this
        state = _facts_text(facts)
        if facts.size:
            state += ", %d B" % facts.size
        return _("systemd did not prepare %(path)s as it should: %(state)s.") % {
            "path": SHM_PATH,
            "state": state,
        }

    def verify_applied(self, env):
        # A VM may have started since apply(): the size does not count
        facts = _known_facts(env)
        return [self._wrong_text(facts)] if self._wrong(env, facts) else []

    def drift(self, env):
        error = lgshm.read_shm_facts(env.hostfs).error
        return [_unreadable_refusal(error)] if error is not None else []

    # The undo

    def _lines_stay(self, env):
        """What _own_lines() says after the undo of the other steps"""
        for step in self.transaction.started():
            if step.target == TMPFILES_CONF and step.before is not None:
                before = step.before
                trusted = before.uid == env.trusted_uid and not (before.mode or 0) & 0o022
                return before.exists and trusted
        return _own_lines(env)

    def _got_to(self, env, facts):
        """
        False when the file, which is not prepared, is still the one from
        before the change
        """
        if facts.exists and _state(facts) == self.before:
            return False
        # A step that kept the file is untouched too, but it has an "after"
        if self.before is not None and (self.after is not None or not self.untouched):
            return True
        # An undo that was killed while it made the file again leaves this
        # one, which only root can open
        return (facts.uid, facts.mode, facts.size) == (env.trusted_uid, 0o600, 0)

    def _fate(self, env, lines):
        """
        (what the undo does with the file, the Holders of it): "keep",
        "make" or "remove", "done" when there is none any more, or "same"
        when the change did not get to it. ``lines``: whether TMPFILES_CONF
        is there then.
        """
        facts = _known_facts(env)
        # A prepared one is made from the lines, whoever did it: see is_started()
        if self._wrong(env, facts) and not self._got_to(env, facts):
            return "same", []
        if facts.exists and not facts.is_regular:
            return "keep", []
        holders = hostinspect.holders(env, [SHM_PATH])
        if holders:
            return "keep", holders
        if lines:
            return "make", []
        return "remove" if facts.exists else "done", []

    def _notes(self, fate, holders, lines):
        """What the user should know about the undo, before it and after it"""
        notes = []
        if holders:
            text = _("%(path)s stays as it is, because it is in use: %(programs)s.")
            text %= {"path": SHM_PATH, "programs": _programs_text(holders)}
            notes.append(text if lines else text + " " + _("It disappears at the next restart."))
        elif fate == "keep":
            notes.append(_not_a_file_text() + " " + _("It is left as it is."))
        stays = fate == "same" or (fate == "keep" and self.untouched)
        if not stays and self.before is not None and self.before["exists"]:
            text = _("The earlier content of %(path)s does not come back.")
            notes.append(text % {"path": SHM_PATH})
        return notes

    def preview_undo(self, env):
        fate, _holders = self._fate(env, self._lines_stay(env))
        if fate == "remove":
            return [self._line("remove", {}, _("Remove %(path)s"))]
        if fate == "make":
            return [self._line("create", {}, _("Make %(path)s again from %(lines)s"))]
        if fate == "keep":
            return [self._line("ensure", {"undo": "keep"}, _("Keep %(path)s"))]
        return [self._line("ensure", {"undo": "done"}, _("Already undone: %(path)s"))]

    def undo_notes(self, env):
        lines = self._lines_stay(env)
        return self._notes(*self._fate(env, lines), lines)

    def undo(self, env, txdir):
        """See after_undo_all(): what happens depends on the undo of the lines"""

    def after_undo_all(self, env, txdir):
        lines = _own_lines(env)
        fate, holders = self._fate(env, lines)
        self.messages += self._notes(fate, holders, lines)
        if fate == "remove":
            env.writer.remove_shared_memory()
        elif fate == "make":
            self._make_again(env)

    def _make_again(self, env):
        """
        Prepare a new file as the next restart would. A failure leaves no
        file, and then QEMU makes its own. So it is no problem of the undo,
        and neither is an old file that nobody can remove now. Only a new
        one that stays without being prepared is: no VM can use it.
        """
        made = None
        try:
            made = env.writer.make_shared_memory()
            self._prepare(env, hostrun.resolve_tool(env, _TOOL), made)
        except Exception as e:
            log.info("%s was not made again: %s", SHM_PATH, e, exc_info=True)
            text = _(
                "%(path)s could not be made again; systemd tries it at the next restart too: "
                "%(error)s"
            )
            try:
                env.writer.remove_shared_memory()
            except (HostWriteError, OSError):
                if made is not None:
                    raise
                text = _(
                    "%(path)s could not be made again and stays as it is until the next restart: "
                    "%(error)s"
                )
            self.messages.append(text % {"path": SHM_PATH, "error": e})

    def verify_undone(self, env):
        """Nothing can be wrong: whatever is there now is allowed to be there"""
        return []

    def manual_undo(self, env, txdir):
        lines = self._lines_stay(env)
        fate, _holders = self._fate(env, lines)
        if fate not in ("make", "remove"):
            return []
        commands = ["sudo rm -f " + shlex.quote(SHM_PATH)]
        if fate == "make":
            commands.append("sudo %s --create %s" % (_TOOL, shlex.quote(TMPFILES_CONF)))
        return commands

    # The record

    def state_lines(self, env):
        return [
            _("Now: %s") % _state_line(_state(_known_facts(env))),
            _("Before the change: %s") % _state_line(self.before),
            _("After the change: %s") % _state_line(self.after),
        ]

    def history_lines(self):
        titles = (
            (_("SELinux label before: %s"), self.before),
            (_("SELinux label after: %s"), self.after),
        )
        return [
            title % (state["label"] or _("none"))
            for title, state in titles
            if state and state["exists"]
        ]

    def to_json(self):
        data = super().to_json()
        data.update(before=self.before, after=self.after)
        return data

    @classmethod
    def from_json(cls, data):
        step = cls()
        step.from_record = True
        step.before = _loaded_state(data, "before")
        step.after = _loaded_state(data, "after")
        step.load_status(data)
        if step.before is None and step.status in ("snapshotted", "applying", "applied"):
            raise _no_state()
        return step


##############
# Inspection #
##############


def _directories(env):
    """
    (TMPFILES_DIR is there, why bluevm-host cannot write where it has to, as
    HostWriteErrors, the directories that this user cannot open)
    """
    there, problems, closed = True, [], []
    for path, open_dir in (
        (TMPFILES_DIR, hostwrite.open_trusted_dir),
        (_SHM_DIR, hostwrite.open_sticky_dir),
    ):
        try:
            env.hostfs.check_access(path, "list")
            os.close(open_dir(env, path))
        except PermissionError as e:
            if env.privileged:
                raise
            log.info("Could not open %s: %s", path, e)
            closed.append(path)
        except HostWriteError as e:
            if (e.reason, e.hostpath) == ("missing", TMPFILES_DIR):
                there = False
            elif str(e) not in map(str, problems):
                # The way to both begins at the same directory
                problems.append(e)
    return there, problems, closed


def _alternatives(pattern):
    """The patterns that ``pattern`` stands for when it has braces, which systemd allows"""
    match = _BRACES_RE.search(pattern)
    if match is None:
        return [pattern]
    head, tail = pattern[: match.start()], pattern[match.end() :]
    return [
        each for name in match.group(1).split(",") for each in _alternatives(head + name + tail)
    ]


def _is_about_file(line):
    """
    True when ``line`` of a file in tmpfiles.d is about SHM_PATH: its path
    is that one, a pattern that matches it, or a directory above it whose
    whole content the line changes
    """
    if line.lstrip().startswith("#"):
        return False
    line = _ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 16)), line)
    try:
        words = shlex.split(line)
    except ValueError:
        # A quote without its end, maybe in the argument
        words = line.split()
    if len(words) < 2:
        return False
    # Other characters after the first one are modifiers
    recursive = words[0][:1] in _RECURSIVE_TYPES
    path = SHM_PATH.split("/")[1:]
    for pattern in _alternatives(words[1]):
        # fnmatch knows only one of the two signs for "none of these"
        pattern = pattern.replace("[^", "[!")
        names = [name for name in pattern.split("/") if name not in ("", ".")]
        reached = path[: len(names)] if recursive else path
        if len(names) == len(reached) and all(map(fnmatch.fnmatchcase, reached, names)):
            return True
    return False


class OtherLines:
    """
    What else the files in TMPFILES_DIRS say about the shared memory file.

    replacing: the path of a file that systemd reads instead of
    TMPFILES_CONF, or None. lines: (path, line number, text) of every line
    about SHM_PATH. unreadable: the paths that could not be read.
    """

    def __init__(self, hostfs):
        self.replacing = None
        self.lines = []
        self.unreadable = []
        files = {}
        for directory in TMPFILES_DIRS:
            for name in self._names(hostfs, directory):
                path = directory + "/" + name
                usual = name.endswith(".conf") and not name.startswith(".")
                if usual and self._counts(hostfs, path):
                    files.setdefault(name, path)
        first = files.pop(os.path.basename(TMPFILES_CONF), TMPFILES_CONF)
        if os.path.dirname(first) in TMPFILES_DIRS[: TMPFILES_DIRS.index(TMPFILES_DIR)]:
            self.replacing = first
        for _name, path in sorted(files.items()):
            text = vfio.config_text(hostfs, path)
            if text is None:
                self.unreadable.append(path)
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if _is_about_file(line):
                    self.lines.append((path, number, line.strip()))

    def _names(self, hostfs, directory):
        try:
            return hostfs.listdir_strict(directory)
        except FileNotFoundError:
            return []
        except OSError as e:
            log.info("Could not list %s: %s", directory, e)
            self.unreadable.append(directory)
            return []

    @staticmethod
    def _counts(hostfs, path):
        """
        False when systemd passes over ``path``, as over a directory and a
        link to nothing. Then a file with the same name in a later directory
        counts. A link to /dev/null switches that one off.
        """
        try:
            mode = hostfs.lstat(hostfs.resolve(path)).st_mode
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            # Then it cannot be read either
            return True
        return stat.S_ISREG(mode) or stat.S_ISCHR(mode)


class SetupFacts:
    """
    What plan_setup() decides on.

    privileged: this run is root. container: a refusal or None.
    has_dir: TMPFILES_DIR is there. unsafe: why bluevm-host cannot write
    where it has to, as HostWriteErrors. closed: the directories that this
    user cannot open. config: the vfio.ConfigFile of TMPFILES_CONF. hidden:
    only root can read that file. others: the OtherLines. uid, gid: the ids
    that the shared memory file gets, None when there is no such account.
    selinux: hostinspect.selinux_state(). shm: the ShmFacts of the file.
    owner, group: names for its ids, or None. holders: who has it open, None
    without root. no_tool: why systemd-tmpfiles cannot run, or None.
    """

    def __init__(self, env):
        self.privileged = env.privileged
        self.container = txn.container_refusal(env)
        self.has_dir, self.unsafe, self.closed = _directories(env)
        self.config = vfio.read_config(env, TMPFILES_CONF)
        self.hidden = self.config.denied and not env.privileged
        self.others = OtherLines(env.hostfs)
        self.uid, self.gid = _file_ids(env)
        self.selinux = hostinspect.selinux_state(env.hostfs)
        self.shm = lgshm.read_shm_facts(env.hostfs)
        self.owner, self.group = self._names(env)
        self.holders = hostinspect.holders(env, [SHM_PATH])
        self.no_tool = None
        try:
            hostrun.resolve_tool(env, _TOOL)
        except hostrun.ToolMissing as e:
            self.no_tool = str(e)

    def _names(self, env):
        if not self.shm.exists:
            return None, None
        user = env.nss.user_by_uid(self.shm.uid)
        owner = SHM_USER if self.shm.uid == self.uid else user and user[0]
        return owner, {0: "root", self.gid: SHM_GROUP}.get(self.shm.gid)

    @property
    def prepared(self):
        return lgshm.is_prepared(self.shm, self.uid, self.gid)


def inspect_setup(env, _args):
    """The SetupFacts of the host"""
    return SetupFacts(env)


############
# The plan #
############


def setup_operation():
    """The Operation of "setup-looking-glass" (section 6)"""
    return hostcli.Operation(
        NAME,
        _("Prepare the shared memory file through which Looking Glass shows a VM"),
        inspect=inspect_setup,
        plan=plan_setup,
        examples=((), ("--dry-run",)),
    )


def _unsafe_refusal(error):
    """The refusal for one of SetupFacts.unsafe"""
    if error.hostpath in (_SHM_DIR, os.path.dirname(_SHM_DIR)):
        advice = _restart_text()
    elif error.reason == "missing":
        advice = _("Create it with 'sudo mkdir %(path)s && sudo restorecon %(path)s'.")
        advice %= {"path": shlex.quote(error.hostpath)}
    else:
        advice = _(
            "%(path)s and what is above it must be directories, no links, that only root can "
            "change. Repair that, then run the command again. A computer where one of them is a "
            "link by design, such as an image-based Fedora, is not supported yet."
        ) % {"path": TMPFILES_DIR}
    return txn.Refusal("unsafe-path", str(error), advice)


def _host_refusals(facts):
    """Why this computer cannot have the file at all"""
    refusals = [facts.container] if facts.container is not None else []
    refusals += [_unsafe_refusal(error) for error in facts.unsafe]
    if facts.uid is None:
        message = _("The user %(name)s does not exist: QEMU is not installed.")
        advice = _(
            "Run 'bluevm-host check': its result about the libvirt service names the packages."
        )
        refusals.append(txn.Refusal("no-qemu-user", message % {"name": SHM_USER}, advice))
    if facts.gid is None:
        message = _(
            "The group %(name)s of the administrators does not exist. A computer without it is "
            "not supported yet."
        )
        refusals.append(txn.Refusal("no-wheel-group", message % {"name": SHM_GROUP}))
    if facts.selinux == "disabled":
        message = _(
            "SELinux is switched off, so the file cannot get its label. A computer without "
            "SELinux is not supported yet."
        )
        refusals.append(txn.Refusal("no-selinux", message))
    return refusals


def _lines_refusals(facts):
    """What is in the way of the lines for systemd"""
    refusals = []
    # What an unsafe directory holds does not say much
    unsafe = any(TMPFILES_CONF.startswith(error.hostpath) for error in facts.unsafe)
    if facts.config.problem is not None and not facts.hidden and not unsafe:
        advice = _("Look at the file, and move it away if it is not needed.")
        refusals.append(txn.Refusal("foreign-file", facts.config.problem, advice))
    if facts.others.replacing is not None:
        message = _("systemd would read %(path)s instead of %(lines)s, which has the same name.")
        message %= {"path": facts.others.replacing, "lines": TMPFILES_CONF}
        advice = _("Remove %(path)s first, then run the command again.")
        advice %= {"path": facts.others.replacing}
        refusals.append(txn.Refusal("other-tmpfiles-entry", message, advice))
    for path, number, line in facts.others.lines:
        names = {
            "path": SHM_PATH,
            "place": _("%(path)s, line %(number)d") % {"path": path, "number": number},
            "line": printable(line)[:200],
        }
        message = _('Another line for systemd is about %(path)s too: %(place)s: "%(line)s"')
        advice = _("Remove this line first, then run the command again.")
        refusals.append(txn.Refusal("other-tmpfiles-entry", message % names, advice))
    return refusals


def _file_refusals(facts):
    """Why the shared memory file cannot be made anew"""
    if facts.shm.error is not None:
        return [_unreadable_refusal(facts.shm.error)]
    refusals = []
    if facts.shm.exists and not facts.shm.is_regular:
        advice = _(
            "Restart the computer, which empties %(path)s. If it comes back, find the program that "
            "makes it."
        ) % {"path": _SHM_DIR}
        refusals.append(txn.Refusal("not-a-file", _not_a_file_text(), advice))
    if facts.holders:
        message = _("%(path)s is in use: %(programs)s.")
        message %= {"path": SHM_PATH, "programs": _programs_text(facts.holders)}
        advice = _("Shut down the VM and close the VM screen, then run the command again.")
        refusals.append(txn.Refusal("shm-in-use", message, advice))
    if facts.no_tool is not None:
        advice = _("Run 'sudo dnf reinstall systemd', then run the command again.")
        refusals.append(txn.Refusal("no-systemd-tmpfiles", facts.no_tool, advice))
    return refusals


def _unknown_notes(facts, prepare):
    """What this run could not check"""
    unread = facts.others.unreadable + ([TMPFILES_CONF] if facts.hidden else [])
    if facts.privileged:
        text = _("The lines for systemd in %s cannot be read and were not checked.")
        return [text % ", ".join(unread)] if unread else []
    what = [_("the directory %s") % path for path in facts.closed]
    if unread:
        what.append(_("the lines for systemd in %s") % ", ".join(unread))
    if prepare and facts.shm.exists and facts.holders is None:
        what.append(_("which programs have %s open") % SHM_PATH)
    return [_("Needs root to check: %(what)s.") % {"what": each} for each in what]


def _notes(facts, prepare):
    notes = [
        _(
            "Administrators of this computer (the group wheel), and every program they run, can "
            "see and change the picture of a VM that uses Looking Glass."
        )
    ]
    if prepare and facts.shm.exists:
        notes.append(_("The current content of the file is discarded."))
    return notes + [_("No restart is needed.")]


def plan_setup(facts, _args):
    """The Plan of setup-looking-glass. Pure."""
    steps, changes = [], []
    backup_bytes = 0
    if not facts.has_dir:
        steps.append(txn.DirStep(TMPFILES_DIR))
        changes.append(steps[-1].change())
    if not facts.config.is_current(TMPFILES_TEXT):
        steps.append(txn.FileStep(TMPFILES_CONF, TMPFILES_TEXT, marker=vfio.MARKER))
        changes.append(steps[-1].change(facts.config.data))
        backup_bytes = len(facts.config.data or b"")
    prepare = not facts.prepared
    if prepare or steps:
        # What becomes of a prepared file depends on the lines: see its undo
        steps.append(SharedMemoryStep(keep=not prepare))
        changes.append(steps[-1].change(facts.shm, facts.owner, facts.group))
    unknown = _unknown_notes(facts, prepare)
    refusals = _host_refusals(facts) + _lines_refusals(facts)
    refusals += _file_refusals(facts) if prepare else []
    if refusals:
        return txn.Plan(NAME, changes, notes=unknown, refusals=refusals, complete_view=not unknown)
    return txn.Plan(
        NAME,
        changes,
        steps,
        notes=(_notes(facts, prepare) if changes else []) + unknown,
        complete_view=not unknown,
        backup_bytes=backup_bytes,
        satisfied=not changes,
    )
