# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The commands "install-hooks" and "remove-hooks" of bluevm-host, and the
setup checks "host-devices", "domain-guard", "hook" and "selinux-hooks".

libvirt runs every executable file in /etc/libvirt/hooks/qemu.d when any
VM starts or stops, not only one of blueVM. A hook that cannot run keeps
them all from starting, so the installed copy has to pass its self-test,
and remove-hooks works in every state that it can recognize.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 4.2 (checks 6 to 9) and 6.3,
has the design.
"""

import hashlib
import json
import os
import re
import shlex
import stat

from . import hostcli
from . import hostinspect
from . import hostrun
from . import qemuhook
from . import txn
from ..logger import log
from .detect import VENDOR_NVIDIA, is_host_usb, usb_card_reason
from .hostcheck import STATUS_ERROR, STATUS_INFO, STATUS_OK, STATUS_WARNING, CheckResult
from .hostrun import HOOK_PATH, printable
from .hostwrite import TEMP_PREFIX, HostWriteError, is_temp_name

CHECK_HOST_DEVICES = "host-devices"
# Followed by the name of the VM: "domain-guard:win11"
CHECK_DOMAIN_GUARD_PREFIX = "domain-guard:"
CHECK_HOOK = "hook"
CHECK_SELINUX_HOOKS = "selinux-hooks"

HOOKS_DIR = "/etc/libvirt/hooks"
QEMU_D = HOOKS_DIR + "/qemu.d"
# libvirt runs this file before those in qemu.d. It is never blueVM's.
LEGACY_HOOK = HOOKS_DIR + "/qemu"
HOOK_MODE = 0o755
MARKER = "# bluevm-hook-format:"
_FORMAT_RE = re.compile(r"^" + re.escape(MARKER) + r" *([0-9]{1,6}) *$", re.MULTILINE)

# The daemon that starts the VMs: the one of Fedora, and the old single one
UNITS = ("virtqemud.service", "libvirtd.service")
# States of a unit without a process: libvirt looks for hooks when it starts
_STOPPED = ("inactive", "failed", "deactivating")
# systemctl's exit status for a unit that does not exist
_NO_SUCH_UNIT = 5

# How long the reload waits for a VM that is starting, for one answer about
# that, and between two questions
SETTLE_SECONDS = 120
QUESTION_SECONDS = 20
_POLL_SECONDS = 2
# For the names of VMs in a warning: remove-hooks must not wait for a libvirt
# that hangs in a hook
NAMES_SECONDS = 5

# libvirt runs the scripts in qemu.d since 6.5.0
MIN_LIBVIRT = (6, 5, 0)

# The bluevm-host command that installs or updates the hook
_ACTION_INSTALL = "install-hooks"
_VFIO_DRIVER = "vfio-pci"
# The drivers of a PCI function that the host does not use
_UNUSED = (None, "pci-stub")
# The codes of guard_domain() for a graphics card that a host driver has
_GPU_IN_USE = ("gpu-in-use-by-host", "gpu-in-use-other-maker")
_PCI_DEVICES = "/sys/bus/pci/devices"
# Two base classes of PCI functions, and a base class with its subclass
_CLASS_DISPLAY = 0x03
_CLASS_BRIDGE = 0x06
_CLASS_USB = 0x0C03


######################################
# What is in the package and on disk #
######################################


class PackagedHook:
    """
    The hook that blueVM brings along: its host ``path``, the bytes
    ``data`` with their ``sha256``, and the ``problem`` that keeps it from
    being installed, or None.
    """

    __slots__ = ("path", "data", "sha256", "problem")

    def __init__(self, path, data=None, sha256=None, problem=None):
        self.path = path
        self.data = data
        self.sha256 = sha256
        self.problem = problem


def packaged_hook(env):
    """The PackagedHook of this installation of blueVM"""
    path = env.packaged_hook_path
    try:
        data = env.hostfs.read_bytes(path)
    except (OSError, ValueError) as e:
        return PackagedHook(path, problem=_("it cannot be read: %s") % printable(e))
    first = "#!/usr/bin/python3 -IB\n%s %d\n" % (MARKER, qemuhook.HOOK_FORMAT)
    number = "\nHOOK_FORMAT = %d\n" % qemuhook.HOOK_FORMAT
    problem = None
    if not data.startswith(first.encode("ascii")) or number.encode("ascii") not in data:
        problem = _("it is not the hook of this version of blueVM.")
    return PackagedHook(path, data, hashlib.sha256(data).hexdigest(), problem)


class HookState:
    """
    What libvirt finds in /etc/libvirt/hooks.

    readable: False when only root can see it; nothing else is known then.
    unsafe: why the directories cannot be used, or None.
    names: {HOOKS_DIR or QEMU_D: the names in it, None when it is missing}.
    state: the FileState of HOOK_PATH.
    ours: that is a regular file with blueVM's marker; hook_format is the
    number in it, or None.
    label_ok: whether it has the SELinux label of the policy; None when
    restorecon gives no answer.
    strays: {path: size} of the executable .bluevm-* files in qemu.d, also
    of an unsafe one.
    others: {path: whether it is a copy of blueVM's hook} of everything
    else that libvirt runs for a VM.
    """

    def __init__(self):
        self.readable = True
        self.unsafe = None
        self.names = {}
        self.state = None
        self.ours = False
        self.hook_format = None
        self.label_ok = True
        self.strays = {}
        self.others = {}

    def is_dir(self, path):
        """True when the directory ``path``, HOOKS_DIR or QEMU_D, exists"""
        return self.names.get(path) is not None

    @property
    def exists(self):
        return self.state is not None and self.state.exists

    @property
    def size(self):
        """The bytes at HOOK_PATH"""
        return (self.state.size or 0) if self.exists else 0

    @property
    def executable(self):
        """True when libvirt runs the installed hook"""
        return self.ours and bool(self.state.mode & 0o111)

    @property
    def leftovers(self):
        """The ``strays`` that a killed bluevm-host left while it wrote the hook"""
        return [path for path in self.strays if is_temp_name(os.path.basename(path), HOOK_PATH)]

    @property
    def gone(self):
        """
        True when neither a hook nor what a killed bluevm-host left of one is
        there; False also when that is not known
        """
        return self.state is not None and not self.exists and not self.leftovers

    @property
    def copies(self):
        """The paths among ``others`` that are copies of blueVM's hook"""
        return [path for path, copy in self.others.items() if copy]


def _runs(env, path):
    """
    True when libvirt runs ``path``: a regular file, maybe behind a link,
    with any x bit. None when only root can tell.
    """
    try:
        st = env.hostfs.lstat(env.hostfs.resolve(path))
    except PermissionError:
        return None
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o111)


def _is_copy(env, path):
    """True when ``path`` has the marker of blueVM's hook"""
    try:
        return txn.has_marker(env.hostfs.read_bytes(path), MARKER)
    except (OSError, ValueError):
        return False


def _label_ok(env, path):
    if not env.labeler.enabled():
        return True
    try:
        return env.labeler.check(path)
    except (hostrun.CommandError, hostrun.ToolMissing) as e:
        log.info("The label of %s is not known: %s", path, e)
        return None


def _strays(env, names):
    """The HookState.strays among the ``names`` in qemu.d"""
    found = {}
    for name in names:
        path = QEMU_D + "/" + name
        if name.startswith(TEMP_PREFIX) and _runs(env, path):
            st = env.hostfs.lstat(path)
            if stat.S_ISREG(st.st_mode):
                found[path] = st.st_size
    return found


def hook_state(env):
    """The HookState of the host"""
    found = HookState()
    try:
        for directory in (HOOKS_DIR, QEMU_D):
            try:
                found.names[directory] = env.writer.list_dir(directory)
            except HostWriteError as e:
                if e.reason != "missing":
                    found.unsafe = str(e)
                    # HostWriter does not go in there, but libvirt does
                    found.strays = _strays(env, env.hostfs.listdir(QEMU_D))
                    return found
                found.names[directory] = None
        found.state = env.writer.state(HOOK_PATH)
    except PermissionError:
        found.readable = False
        return found
    if found.state.ftype == "file":
        data = env.hostfs.read_bytes(HOOK_PATH)
        found.ours = txn.has_marker(data, MARKER)
        match = _FORMAT_RE.search(data[:4096].decode("ascii", errors="replace"))
        found.hook_format = int(match.group(1)) if found.ours and match else None
        found.label_ok = _label_ok(env, HOOK_PATH)
    names = found.names[QEMU_D] or ()
    found.strays = _strays(env, names)
    for path in [LEGACY_HOOK] + [QEMU_D + "/" + name for name in names]:
        if path != HOOK_PATH and path not in found.strays and _runs(env, path):
            found.others[path] = _is_copy(env, path)
    return found


def _is_current(env, found, packaged):
    """True when the installed hook is the packaged one, as install-hooks leaves it"""
    state = found.state
    return (
        found.ours
        and state.sha256 == packaged.sha256
        and (state.mode, state.uid, state.gid) == (HOOK_MODE, env.trusted_uid, env.trusted_gid)
        and found.label_ok is not False
    )


#########
# Steps #
#########


def _self_test_errors(output):
    """
    What the self-test could not find out about the host, from its one line
    of JSON; ValueError when that is not what blueVM's hook prints
    """
    report = json.loads(output)
    inventory = report.get("inventory") if isinstance(report, dict) else None
    errors = inventory.get("errors") if isinstance(inventory, dict) else None
    if not isinstance(errors, list) or not isinstance(report.get("page_sizes_kib"), list):
        raise ValueError("unexpected output: %s" % output.strip())
    if report.get("hook_format") != qemuhook.HOOK_FORMAT:
        raise ValueError("unexpected hook format: %s" % report.get("hook_format"))
    return errors


class HookStep(txn.FileStep):
    """
    Write or remove blueVM's hook. A new one must also run: the self-test
    is the installed copy itself, started like libvirt starts it.
    """

    kind = "hook"

    def verify_applied(self, env):
        problems = super().verify_applied(env)
        if problems or self.remove:
            return problems
        try:
            errors = _self_test_errors(env.runner.run([HOOK_PATH, "--self-test"]).stdout)
        except (hostrun.CommandError, hostrun.ToolMissing, ValueError) as e:
            return [_("The self-test of the installed hook failed: %s") % printable(e)]
        text = _(
            "Warning: the hook does not know everything about the disks and keyboards of this "
            "host, so it refuses some VM devices (see 'bluevm-host check'): %(errors)s"
        ) % {"errors": "; ".join(printable(error) for error in errors)}
        if errors and text not in self.messages:
            self.messages.append(text)
        return []

    def preview_undo(self, env):
        changes = super().preview_undo(env)
        for change in changes:
            # As in the plan of install-hooks: for the reader it is a file
            change.kind = txn.FileStep.kind
        return changes

    def undo_notes(self, env):
        if self.before is None:
            return []
        if not self.remove:
            notes = [_("libvirt notices the change at the next VM start; it needs no reload.")]
            if not self.before.exists:
                notes += [_page_warning(entry, entry["uuid"]) for entry in _page_entries(env)]
            return notes
        if not self.before.exists:
            return []
        return [
            _(
                "If libvirt was started while the hook was away, it uses the hook only after its "
                "next start, or after 'sudo systemctl try-reload-or-restart %(unit)s'. Run that "
                "only while no VM is starting."
            )
            % {"unit": UNITS[0]}
        ]


def _active_state(env, unit):
    """systemd's ActiveState of ``unit``; "inactive" also when it does not exist"""
    tool = hostrun.resolve_tool(env, "systemctl")
    output = env.runner.run([tool, "show", "-p", "ActiveState", unit]).stdout
    name, _sep, value = output.strip().partition("=")
    if name != "ActiveState" or not value:
        raise txn.StepFailed(
            _("systemctl does not say whether %(unit)s runs: %(output)s")
            % {"unit": unit, "output": hostrun.one_line(output)}
        )
    return value


def _libvirt_runs(env):
    """Whether one of UNITS has a process, or None when systemctl does not say"""
    try:
        return any(_active_state(env, unit) not in _STOPPED for unit in UNITS)
    except (hostrun.CommandError, hostrun.ToolMissing, txn.StepFailed) as e:
        log.info("%s", e)
        return None


def _starting_vms(env):
    """
    (an open connection, the names of the VMs that are starting). libvirt
    does not answer this while a prepare hook runs.
    """
    import libvirt

    conn = env.connect()
    starting = []
    for dom in conn.listAllDomains():
        try:
            state = tuple(dom.state()[:2])
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
            # A transient VM that ended after the listing
            continue
        if state == (libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_STARTING_UP):
            starting.append(dom.name())
    return conn, starting


class ServiceReloadStep(txn.Step):
    """
    Let a running libvirt look for hooks again. Only the first hook needs
    that: libvirt remembers from its start, or from the last reload,
    whether there is any, but it looks for the files at every call. So the
    undo, which takes the hook away again, needs no reload either.

    A reload and the start of a VM block each other: systemd then ends one
    of them with an error. So this step waits until no VM is starting. It
    also needs an answer of libvirt first, because a daemon that has just
    been started ignores a reload.
    """

    kind = "service-reload"

    def __init__(self, units=UNITS):
        super().__init__()
        self.units = list(units)
        # The units that apply() reloaded
        self.reloaded = []

    def change(self):
        return _reload_change()

    def snapshot(self, env, txdir):
        """Nothing on disk changes"""

    def apply(self, env, txdir):
        self.untouched = True
        for unit in self.units:
            self._reload(env, unit)
        if not self.reloaded:
            self.messages.append(_("libvirt is not running now; it finds the hook when it starts."))

    def _reload(self, env, unit):
        argv = [hostrun.resolve_tool(env, "systemctl"), "try-reload-or-restart", unit]
        for again in (True, False):
            # An open connection keeps libvirt from stopping after two idle
            # minutes: its reload would then do nothing, with exit status 0
            conn = self._settled(env, unit)
            if conn is None:
                return
            self.untouched = False
            try:
                env.runner.run(argv, mutating=True)
            except hostrun.CommandError as e:
                if e.result.returncode == _NO_SUCH_UNIT:
                    return
                log.info("%s", e)
                if not again:
                    raise
            else:
                self.reloaded.append(unit)
                self.messages.append(
                    _("%(unit)s was reloaded; libvirt uses the hook from now on.") % {"unit": unit}
                )
                return

    def _settled(self, env, unit):
        """
        Wait until ``unit`` runs, answers, and starts no VM. The connection
        that got the answer, or None when the unit has no process.
        """
        begin = env.monotonic()
        while True:
            env.check_cancel()
            state = _active_state(env, unit)
            if state in _STOPPED:
                return None
            conn, reason = self._question(env)
            waited = env.monotonic() - begin
            if reason is None and state != "active":
                reason = _("%(unit)s is not ready: %(state)s") % {"unit": unit, "state": state}
            if reason is None:
                if waited >= 1:
                    text = _("Waited %(seconds)d s until no VM was starting.")
                    self.messages.append(text % {"seconds": waited})
                return conn
            log.info("Waiting with the reload of %s: %s", unit, reason)
            if waited >= SETTLE_SECONDS:
                raise txn.StepFailed(
                    _(
                        "libvirt could not be reloaded within %(seconds)d s, because a reload "
                        "can make a VM that is starting fail (%(reason)s). Try again when no VM "
                        "is starting."
                    )
                    % {"seconds": SETTLE_SECONDS, "reason": reason}
                )
            env.sleep(_POLL_SECONDS)

    @staticmethod
    def _question(env):
        """(connection, None) when no VM is starting, else (None, the reason to wait)"""
        try:
            conn, starting = env.call_with_deadline(lambda: _starting_vms(env), QUESTION_SECONDS)
        except Exception as e:
            # Whatever it is, nobody knows whether a VM is starting
            return None, _("libvirt gives no answer: %s") % printable(e).rstrip(".")
        if starting:
            names = ", ".join(printable(name) for name in sorted(starting))
            return None, _("these VMs are starting: %s") % names
        return conn, None

    def verify_applied(self, env):
        return [
            _("%(unit)s failed after the reload.") % {"unit": unit}
            for unit in self.reloaded
            if _active_state(env, unit) == "failed"
        ]

    def drift(self, env):
        return []

    def preview_undo(self, env):
        return []

    def undo(self, env, txdir):
        """See the class: what the other steps undo needs no reload"""

    def verify_undone(self, env):
        return []

    def history_lines(self):
        if not self.reloaded:
            return [_("No unit was reloaded")]
        return [_("Reloaded: %s") % ", ".join(self.reloaded)]

    def to_json(self):
        data = super().to_json()
        data.update(units=self.units, reloaded=self.reloaded)
        return data

    @classmethod
    def from_json(cls, data):
        for name in ("units", "reloaded"):
            value = data.get(name)
            if not isinstance(value, list) or not all(unit in UNITS for unit in value):
                raise txn.RecordInvalid(_("a reload step does not name the units of libvirt."))
        step = cls(data["units"])
        step.reloaded = list(data["reloaded"])
        step.load_status(data)
        return step


###############
# The changes #
###############


def _needs_root(what=HOOKS_DIR):
    return _("Needs root to check: %(what)s.") % {"what": what}


def _root_details(found, lines):
    """``lines``, which only root can tell, or nothing"""
    return lines if found.readable and found.unsafe is None else []


def _now(state):
    return [_("Now: %s") % txn.state_text(state.to_json())]


def _reload_change(details=()):
    names = " ".join(UNITS)
    return txn.Change(
        "service-reload",
        "service",
        "reload",
        names,
        {"units": list(UNITS)},
        _("Let a running libvirt look for hooks again (%(units)s)") % {"units": names},
        details=details,
    )


def _strays_change(found):
    pattern = TEMP_PREFIX + "*"
    text = _("Remove the executable files %(pattern)s in %(path)s, which libvirt would run")
    return txn.Change(
        "strays:" + QEMU_D,
        "strays",
        "remove",
        QEMU_D,
        {"pattern": pattern},
        text % {"pattern": pattern, "path": QEMU_D},
        details=_root_details(found, list(found.strays) or [_("There is none.")]),
    )


def _safe_dirs_text():
    text = _("%(path)s and %(top)s must be directories, no links, that only root can change.")
    return text % {"path": QEMU_D, "top": HOOKS_DIR}


def _unsafe_refusal(found, advice=""):
    fix = _safe_dirs_text() + " " + _("Repair that, then run the command again.")
    return txn.Refusal("unsafe-path", found.unsafe, fix + advice)


def _remove_by_hand(found):
    """The command that removes what is at HOOK_PATH"""
    option = "-r" if found.state.ftype == "dir" else "-f"
    return "sudo rm %s %s" % (option, HOOK_PATH)


def _copies_command(found):
    return "sudo rm -f " + " ".join(shlex.quote(path) for path in found.copies)


def _removal_command(found):
    """The command that removes the hook of blueVM, with what a killed bluevm-host left of one"""
    paths = [shlex.quote(path) for path in found.leftovers]
    return " ".join([txn.MANUAL_REMOVAL["remove-hooks"], *paths])


def _unfinished_removal(env):
    """The id of a remove-hooks that did not finish, or None; needs root"""
    for record in txn.TxStore(env).records():
        if record["operation"] == "remove-hooks" and record["state"] in txn.OPEN_STATES:
            return record["txid"]
    return None


def _removal_by_hand(env, result, had_hook):
    """
    For hostcli.Operation: the text and the command, None when there is
    nothing of blueVM for libvirt to run and nothing would bring it back.
    ``had_hook`` is True when this run found a hook of blueVM before it
    changed anything.
    """
    found = HookState()
    unfinished = None
    try:
        found = hook_state(env)
        if result is None and env.privileged:
            unfinished = _unfinished_removal(env)
    except Exception as e:
        # It may be what stopped remove-hooks. rm does not need to know.
        log.info("The state of the hook is not known: %s", e)
    if found.exists and not found.ours:
        return None
    incomplete = result is not None and result.exit_code == hostcli.EXIT_RESTORE_INCOMPLETE
    # What completes the restore brings back the hook that this run removed
    if found.gone and not (incomplete and had_hook):
        if unfinished is None:
            return None
        # The engine names the rollback first, which brings the hook back
        text = _("The hook is gone already. To leave it so, run this command:")
        return text, "sudo bluevm-host rollback %s --abandon" % unfinished
    if result is not None and result.manual_steps:
        text = _("To remove blueVM's hook files anyway, run the last command below too.")
    else:
        text = _("To remove the hook by hand, run this command:")
    return text, _removal_command(found)


def _common_notes(found):
    """What the plans of both commands say about a part of the host that they leave as it is"""
    notes = []
    if found.copies:
        text = _(
            "libvirt also runs these copies of blueVM's hook, which bluevm-host does not touch: "
            "%(paths)s. Remove them with '%(command)s'."
        )
        values = {"paths": ", ".join(found.copies), "command": _copies_command(found)}
        notes.append(text % values)
    if not found.readable:
        notes.append(_needs_root())
    return notes


def _foreign_refusal(found):
    return txn.Refusal(
        "foreign-hook",
        _("%(path)s was not written by bluevm-host; it is left as it is.") % {"path": HOOK_PATH},
        _("If nobody needs it, remove it with '%(command)s', then run the command again.")
        % {"command": _remove_by_hand(found)},
    )


#################
# install-hooks #
#################


class InstallFacts:
    """
    What plan_install() decides on.

    hook: the HookState; current: whether that is the ``packaged`` hook.
    container: a refusal or None. trusted: only root can change blueVM.
    version: libvirt's. running: whether a unit of UNITS runs, None when
    systemctl does not say. selinux: hostinspect.selinux_state(); access:
    the AccessDecision, or None.
    """

    def __init__(
        self, hook, packaged, current, container, trusted, version, running, selinux, access
    ):
        self.hook = hook
        self.packaged = packaged
        self.current = current
        self.container = container
        self.trusted = trusted
        self.version = version
        self.running = running
        self.selinux = selinux
        self.access = access


def install_hooks_operation():
    """The Operation of "install-hooks" (section 6.3)"""
    return hostcli.Operation(
        "install-hooks",
        _("Install the libvirt hook that reserves huge pages for blueVM VMs and guards the host"),
        inspect=inspect_install,
        plan=plan_install,
        add_arguments=_install_arguments,
        examples=((), ("--dry-run",)),
    )


def _install_arguments(parser):
    parser.add_argument(
        "--from-source",
        action="store_true",
        help=_("Install the hook also from a source tree that not only root can change"),
    )


def inspect_install(env, _args):
    """The InstallFacts of the host"""
    hook = hook_state(env)
    packaged = packaged_hook(env)
    return InstallFacts(
        hook,
        packaged,
        current=_is_current(env, hook, packaged),
        container=txn.container_refusal(env),
        trusted=all(
            hostrun.code_trusted(env, path) for path in (env.code_dir, env.packaged_hook_path)
        ),
        version=hostinspect.libvirt_version(env),
        running=_libvirt_runs(env),
        selinux=hostinspect.selinux_state(env.hostfs),
        access=hostinspect.hook_exec_access(env),
    )


def _version_text(version):
    return ".".join(str(part) for part in version)


def _libvirt_refusal(version):
    if version is not None and version >= MIN_LIBVIRT:
        return None
    if version is None:
        message = _("libvirt is not installed, or it does not tell its version.")
    else:
        message = _("libvirt %(version)s does not run hooks in %(path)s; %(needed)s does.") % {
            "version": _version_text(version),
            "path": QEMU_D,
            "needed": _version_text(MIN_LIBVIRT),
        }
    return txn.Refusal(
        "no-libvirt",
        message,
        _("Run 'bluevm-host check': its result about the libvirt service names the packages."),
    )


def _selinux_refusal(state, access):
    """The refusal when libvirt could not run the hook, or nobody can tell, or None"""
    if access is not None and access.denied and not access.permissive:
        return txn.Refusal(
            "selinux-hook-denied",
            _(
                "The SELinux policy does not let libvirt run hooks (denied: %(denied)s in the "
                "domain %(domain)s): with the hook installed, no VM could start."
            )
            % {"denied": ", ".join(access.denied), "domain": printable(access.domain)},
            _("Look for an update of the package selinux-policy. Do not weaken SELinux for this."),
        )
    if access is not None:
        if access.verified:
            return None
        message = _unverified_text(access)
    elif state == "disabled":
        return None
    else:
        message = _("The SELinux policy does not tell whether libvirt may run hooks.")
    return txn.Refusal(
        "selinux-hook-unverified",
        message,
        _("Look for an update of blueVM and of the package selinux-policy."),
    )


def _unverified_text(access):
    return _(
        "libvirt would run the hook in the SELinux domain %(domain)s, not %(expected)s; "
        "bluevm-host cannot verify that the hook works there."
    ) % {"domain": printable(access.domain), "expected": hostinspect.VIRTQEMUD_TYPE}


def _install_refusals(facts, args):
    found = facts.hook
    refusals = [facts.container, _libvirt_refusal(facts.version)]
    if found.unsafe is not None:
        refusals.append(_unsafe_refusal(found))
    elif found.exists and not found.ours:
        refusals.append(_foreign_refusal(found))
    if facts.packaged.problem is not None:
        refusals.append(
            txn.Refusal(
                "bad-package",
                _("The hook of this blueVM cannot be used: %(path)s: %(problem)s")
                % {"path": facts.packaged.path, "problem": facts.packaged.problem},
                _("Install blueVM again."),
            )
        )
    refusals.append(_selinux_refusal(facts.selinux, facts.access))
    # A file that is missing is not trusted either
    if not facts.trusted and not args.from_source and facts.packaged.data is not None:
        refusals.append(
            txn.Refusal(
                "from-source-required",
                _("Not only root can change %(path)s, and libvirt runs the hook as root.")
                % {"path": facts.packaged.path},
                _("Install the blueVM package, or add --from-source if you trust these files."),
            )
        )
    return [refusal for refusal in refusals if refusal is not None]


def _install_changes(facts):
    found = facts.hook
    changes = []
    for path in (HOOKS_DIR, QEMU_D):
        there = _("It is there.") if found.is_dir(path) else _("It is missing.")
        changes.append(
            txn.Change(
                "dir:" + path,
                "dir",
                "ensure",
                path,
                {"mode": HOOK_MODE},
                _("Create the directory %(path)s (%(mode)s root:root) if it is missing")
                % {"path": path, "mode": "%04o" % HOOK_MODE},
                details=_root_details(found, [there]),
            )
        )
    changes.append(_strays_change(found))
    changes.append(
        txn.Change(
            "file:" + HOOK_PATH,
            "file",
            "ensure",
            HOOK_PATH,
            {"sha256": facts.packaged.sha256, "mode": HOOK_MODE},
            _("Install the hook %(path)s (%(mode)s root:root)")
            % {"path": HOOK_PATH, "mode": "%04o" % HOOK_MODE},
            details=_root_details(found, _now(found.state) if found.state is not None else []),
        )
    )
    needless = [_("Not needed: libvirt knows the hook.")] if found.executable else []
    return changes + [_reload_change(_root_details(found, needless))]


def _install_steps(facts):
    """What has to be done now; [] when the hook is installed and nothing else is wrong"""
    found = facts.hook
    steps = [txn.DirStep(path, HOOK_MODE) for path in (HOOKS_DIR, QEMU_D) if not found.is_dir(path)]
    steps += [txn.FileStep(path, remove=True) for path in found.strays]
    if not facts.current:
        steps.append(HookStep(HOOK_PATH, facts.packaged.data, HOOK_MODE, MARKER))
        if not found.executable:
            steps.append(ServiceReloadStep())
    return steps


def _install_notes(facts):
    notes = [_("The hook acts only on VMs with blueVM metadata. Running VMs keep running.")]
    if facts.hook.executable:
        notes.append(_("libvirt uses the new hook from the next VM start on."))
    elif facts.running is False:
        notes.append(_("libvirt is not running now; it finds the hook when it starts."))
    else:
        notes.append(
            _(
                "Do not start a VM until this command has finished: libvirt has to be reloaded, "
                "which can make a VM that is starting fail. When one is starting already, the "
                "command waits up to %(seconds)d s for it."
            )
            % {"seconds": SETTLE_SECONDS}
        )
    return notes


def plan_install(facts, args):
    """The Plan of install-hooks. Pure."""
    found = facts.hook
    changes = _install_changes(facts)
    refusals = _install_refusals(facts, args)
    if refusals:
        return txn.Plan("install-hooks", changes, refusals=refusals, complete_view=found.readable)
    steps = _install_steps(facts) if found.readable else []
    satisfied = found.readable and not steps
    notes = [] if satisfied else _install_notes(facts)
    warnings = []
    if not facts.trusted:
        warnings.append(
            _("Not only root can change %(path)s, and libvirt runs the hook as root.")
            % {"path": facts.packaged.path}
        )
    return txn.Plan(
        "install-hooks",
        changes,
        steps,
        notes + _common_notes(found),
        warnings,
        complete_view=found.readable,
        backup_bytes=sum(found.strays.values()) + (0 if facts.current else found.size),
        satisfied=satisfied,
        record_fields={"from_source": bool(args.from_source)},
    )


################
# remove-hooks #
################


class RemoveFacts:
    """
    What plan_remove() decides on.

    hook: the HookState. container: a refusal or None. own_dirs: those of
    HOOKS_DIR and QEMU_D that bluevm-host made. entries: the ledger entries
    of VMs that may have huge pages from the hook. vm_names: {uuid: name or
    None}.
    """

    def __init__(self, hook, container, own_dirs, entries, vm_names):
        self.hook = hook
        self.container = container
        self.own_dirs = own_dirs
        self.entries = entries
        self.vm_names = vm_names


def remove_hooks_operation():
    """The Operation of "remove-hooks" (section 6.3)"""
    # Of this run: the engine inspects the host again while it holds the
    # setup lock, and must not wait for libvirt then
    names = {}
    had_hook = False

    def inspect(env, _args):
        nonlocal had_hook
        facts = inspect_remove(env, names)
        had_hook = facts.hook.ours
        return facts

    return hostcli.Operation(
        "remove-hooks",
        _("Remove the libvirt hook of blueVM, for example when VMs do not start because of it"),
        inspect=inspect,
        plan=plan_remove,
        examples=((), ("--dry-run",)),
        by_hand=lambda env, result: _removal_by_hand(env, result, had_hook),
    )


def own_directories(records):
    """The directories that bluevm-host made and did not remove again, by its ``records``"""
    own = set()
    for record in records:
        if record["state"] not in ("applied", "abandoned"):
            continue
        for step in record.get("steps") or ():
            if (step.get("kind"), step.get("status")) != ("dir", "applied"):
                continue
            if step.get("created"):
                own.add(step["path"])
            elif step.get("remove") and step.get("after") == {"exists": False}:
                own.discard(step["path"])
    return own


def _vm_names(env, uuids):
    """{uuid: name} for the VMs that libvirt finds in time"""
    import libvirt

    def lookup():
        conn = env.connect()
        names = {}
        for uuid in uuids:
            try:
                names[uuid] = conn.lookupByUUIDString(uuid).name()
            except libvirt.libvirtError as e:
                log.info("The name of the VM %s is not known: %s", uuid, e)
        return names

    try:
        return env.call_with_deadline(lookup, NAMES_SECONDS)
    except Exception as e:
        log.info("The names of the VMs are not known: %s", e)
        return {}


def _page_entries(env):
    """The ledger entries of VMs with huge pages that only the hook would give back"""
    try:
        files = env.ledger.files()
    except OSError as e:
        log.info("The ledgers could not be read: %s", e)
        return []
    entries = [item.entry for item in files if item.status == "valid"]
    return [
        entry
        for entry in entries
        if entry["kind"] == "vm"
        and (entry["added"] > 0 or entry["state"] in ("allocating", "releasing"))
    ]


def inspect_remove(env, vm_names):
    """The RemoveFacts of the host. ``vm_names`` keeps the names for the next call."""
    hook = hook_state(env)
    container = txn.container_refusal(env)
    own_dirs = own_directories(txn.TxStore(env).records()) if env.privileged else set()
    entries = _page_entries(env)
    # Only now, without the ledger lock: a hook may wait for it while libvirt
    # waits for the hook
    unknown = [entry["uuid"] for entry in entries if entry["uuid"] not in vm_names]
    if unknown:
        vm_names.update(dict.fromkeys(unknown))
        vm_names.update(_vm_names(env, unknown))
    return RemoveFacts(hook, container, own_dirs, entries, vm_names)


def _empty_own_dirs(facts):
    """The own directories that hold nothing but what remove-hooks removes, the inner one first"""
    found = facts.hook
    gone = {HOOK_PATH, *found.strays}
    for path in (QEMU_D, HOOKS_DIR):
        left = [name for name in found.names.get(path) or () if path + "/" + name not in gone]
        if found.is_dir(path) and path in facts.own_dirs and not left:
            gone.add(path)
    return [path for path in (QEMU_D, HOOKS_DIR) if path in gone]


def _remove_changes(facts, dirs):
    found = facts.hook
    remove = _("Remove %(path)s") % {"path": HOOK_PATH}
    now = _root_details(found, _now(found.state) if found.state is not None else [])
    changes = [
        txn.Change("file:" + HOOK_PATH, "file", "remove", HOOK_PATH, {}, remove, details=now),
        _strays_change(found),
    ]
    for path in (QEMU_D, HOOKS_DIR):
        if path in dirs:
            detail = _("It is removed.")
        elif not found.is_dir(path):
            detail = _("It is missing.")
        elif path not in facts.own_dirs:
            detail = _("It stays: no record says that bluevm-host made it.")
        else:
            detail = _("It stays: there is something else in it.")
        changes.append(
            txn.Change(
                "dir:" + path,
                "dir",
                "remove",
                path,
                {"when": "created-by-bluevm-and-empty"},
                _("Remove the directory %(path)s if bluevm-host made it and it is empty")
                % {"path": path},
                details=_root_details(found, [detail]),
            )
        )
    return changes


def _page_warning(entry, name):
    values = {"name": printable(name), "pages": entry["added"]}
    if entry["added"]:
        text = _(
            "%(pages)d huge pages are still reserved for the VM %(name)s, and only the hook gives "
            "them back when it stops."
        )
    else:
        text = _("Huge pages may still be reserved for the VM %(name)s.")
    advice = _("After the VM has stopped, run 'sudo bluevm-host hugepages free --stale'.")
    return text % values + " " + advice


def plan_remove(facts, _args):
    """The Plan of remove-hooks. Pure."""
    found = facts.hook
    dirs = _empty_own_dirs(facts) if found.unsafe is None else []
    changes = _remove_changes(facts, dirs)
    refusals = [facts.container] if facts.container is not None else []
    if found.unsafe is not None:
        by_hand = _("To remove only the hook, run '%(command)s'.") % {
            "command": _removal_command(found)
        }
        refusals.append(_unsafe_refusal(found, " " + by_hand))
    elif found.exists and not found.ours:
        refusals.append(_foreign_refusal(found))
    if refusals:
        return txn.Plan("remove-hooks", changes, refusals=refusals, complete_view=found.readable)
    steps = []
    if found.exists:
        # First: from here on no VM start waits for it or fails because of it
        steps.append(HookStep(HOOK_PATH, marker=MARKER, remove=True))
    steps += [txn.FileStep(path, remove=True) for path in found.strays]
    steps += [txn.DirStep(path, remove=True) for path in dirs]
    satisfied = found.readable and not steps
    warnings = [
        _page_warning(entry, facts.vm_names.get(entry["uuid"]) or entry["uuid"])
        for entry in facts.entries
    ]
    if satisfied:
        # "Nothing to do." shows only the notes
        notes, warnings = warnings, []
    else:
        notes = [
            _("libvirt stops using the hook at once, without a reload. Running VMs keep running."),
            _(
                "Without the hook, nobody reserves huge pages when a blueVM VM starts or checks "
                "that it takes no device that the host needs."
            ),
        ]
    return txn.Plan(
        "remove-hooks",
        changes,
        steps,
        notes + _common_notes(found),
        warnings,
        complete_view=found.readable,
        backup_bytes=sum(found.strays.values()) + found.size,
        satisfied=satisfied,
    )


##########
# Checks #
##########


def _libvirt_timeout(error):
    """The result of "check" for a libvirt that gives no answer (section 4.4)"""
    return CheckResult(
        hostcli.CHECK_LIBVIRT,
        STATUS_ERROR,
        _("libvirt connection"),
        printable(error),
        _("libvirt is busy; a VM may be starting. Try again later."),
    )


def _pci_kind(function):
    """A short name for what a PCI function is"""
    names = {0x0104: "RAID", 0x0106: "SATA", 0x0107: "SAS", 0x0108: "NVMe", _CLASS_USB: "USB"}
    return names.get((function["pci_class"] or 0) >> 8) or _("PCI device")


def _is_class(function, number):
    """True when the base class of a PCI function is ``number``"""
    return function["pci_class"] is not None and function["pci_class"] >> 16 == number


def _is_usb(function):
    return (function["pci_class"] or 0) >> 8 == _CLASS_USB


def _card_kind(function):
    """What a function of a graphics card is, for a sentence"""
    if _is_class(function, _CLASS_DISPLAY):
        return _("display function")
    names = {
        0x0403: _("audio function"),
        _CLASS_USB: _("USB controller"),
        0x0C80: _("serial bus controller"),
    }
    return names.get((function["pci_class"] or 0) >> 8) or _("function")


def check_host_devices(env, _conn):
    """What the hook keeps from the VMs, a note; WARNING when it cannot know all of it"""
    inventory = qemuhook.host_inventory(env.hostfs)
    lines = []
    for bdf in sorted({*inventory.storage_pci, *inventory.input_pci}):
        function = env.pool_io.pci_function(bdf)
        # Bridges on the way to a disk are no devices that a VM could get
        if _is_class(function, _CLASS_BRIDGE):
            continue
        reasons = inventory.storage_pci.get(bdf, []) + inventory.input_pci.get(bdf, [])
        lines.append("%s %s: %s" % (bdf, _pci_kind(function), ", ".join(reasons)))
    for device in inventory.storage_usb:
        name = "USB %04x:%04x" % (device["vendor"], device["product"])
        lines.append("%s: %s" % (name, ", ".join(device["what"])))
    status = STATUS_INFO
    if inventory.errors:
        status = STATUS_WARNING
        lines.append(
            _("The hook refuses VM devices it cannot classify: %(errors)s")
            % {"errors": "; ".join(inventory.errors)}
        )
    detail = "\n".join(printable(line) for line in lines)
    return [
        CheckResult(
            CHECK_HOST_DEVICES,
            status,
            _("Devices that stay with the host"),
            detail or _("No disk or keyboard of this host was found."),
            note=status == STATUS_INFO,
        )
    ]


# domain-guard


def _blue_domains(conn):
    """[(name, inactive XML)] of the defined VMs with blueVM's metadata, by name"""
    import libvirt

    found = []
    for dom in conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_PERSISTENT):
        try:
            xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
            # Undefined after the listing
            continue
        if qemuhook.find_marker(xml.encode("utf-8")):
            found.append((dom.name(), xml))
    return sorted(found)


def _volume_path(conn, pool, volume):
    """The path of a storage volume, or None when libvirt does not know it"""
    import libvirt

    try:
        return conn.storagePoolLookupByName(pool).storageVolLookupByName(volume).path()
    except libvirt.libvirtError as e:
        log.info("The volume %s of the pool %s was not found: %s", volume, pool, e)
        return None


def _slot(bdf):
    """The slot of a PCI function: "0000:01:00" of 0000:01:00.0"""
    return bdf.rpartition(".")[0]


def _take_out(names):
    return _("Take the device out of the VM: '%(edit)s'") % names


class _Findings:
    """The lines of one result, with the worst status and the advice of all"""

    _ORDER = (STATUS_OK, STATUS_INFO, STATUS_WARNING, STATUS_ERROR)

    def __init__(self):
        self.status = STATUS_OK
        self.lines = []
        self.advice = []

    def add(self, status, line, advice=None):
        self.status = max(self.status, status, key=self._ORDER.index)
        self.lines.append(line)
        if advice and advice not in self.advice:
            self.advice.append(advice)


class _DomainGuard:
    """
    Check 7 for the VMs of ``conn``. ``timeout`` is the LibvirtTimeout of a
    question; libvirt gets no other one after it.
    """

    def __init__(self, env, conn):
        self.env = env
        self.conn = conn
        self.timeout = None
        self.inventory = qemuhook.host_inventory(env.hostfs)
        self._functions = {}

    def ask(self, question):
        """The answer of question(), or None after a timeout"""
        if self.timeout is None:
            try:
                return self.env.call_with_deadline(question, hostrun.LIBVIRT_DEADLINE_SECONDS)
            except hostrun.LibvirtTimeout as e:
                self.timeout = e
        return None

    def function(self, bdf):
        if bdf not in self._functions:
            self._functions[bdf] = self.env.pool_io.pci_function(bdf)
        return self._functions[bdf]

    def _cards(self, domain):
        """
        The graphics cards that the VM takes: {slot: None, or why the card
        has to go because blueVM cannot bind it at boot}. Only the VM's own
        devices count: a CPU with graphics can have a USB controller in the
        slot of its display.
        """
        cards = {}
        for bdf, _origin, _managed in domain.pci_hostdevs:
            if _is_class(self.function(bdf), _CLASS_DISPLAY):
                cards[_slot(bdf)] = self._never_bound(domain, bdf)
        return cards

    def _never_bound(self, domain, card):
        """The answer of _cards() for the display function ``card``"""
        slot = _slot(card)
        if self.function(card)["vendor"] == VENDOR_NVIDIA:
            # Like setup-vfio, which refuses the card then: the whole slot
            # counts, also what the VM leaves out
            return usb_card_reason() if self._has_host_usb(slot) else None
        if all(self._is_ready(bdf) for bdf in self._taken(domain, slot)):
            # Somebody else binds it
            left = self._left_with_host(domain, slot)
            if not left:
                return None
            if any(_is_usb(self.function(bdf)) for bdf in left):
                return usb_card_reason()
        return _("blueVM binds only NVIDIA cards to vfio-pci at boot.")

    @staticmethod
    def _taken(domain, slot):
        """The functions of ``slot`` that the VM takes"""
        return [bdf for bdf, _origin, _managed in domain.pci_hostdevs if _slot(bdf) == slot]

    def _not_ready(self, slot):
        """The functions of ``slot`` that libvirt does not give to a VM as they are"""
        functions = ["%s.%d" % (slot, number) for number in range(8)]
        return [bdf for bdf in functions if not self._is_ready(bdf)]

    def _has_host_usb(self, slot):
        """True when ``slot`` has a USB controller that libvirt does not give to a VM as it is"""
        functions = [self.function(bdf) for bdf in self._not_ready(slot)]
        return any(is_host_usb(each["pci_class"], each["driver"]) for each in functions)

    def _iommu_group(self, bdf):
        return self.env.hostfs.readlink_basename("%s/%s/iommu_group" % (_PCI_DEVICES, bdf))

    def _left_with_host(self, domain, slot):
        """
        The functions of ``slot`` that keep their host driver while the VM
        takes something else of their IOMMU group
        """
        taken = self._taken(domain, slot)
        groups = {self._iommu_group(bdf) for bdf in taken}
        return [
            bdf
            for bdf in self._not_ready(slot)
            if bdf not in taken
            and self.function(bdf)["driver"] not in _UNUSED
            and self._iommu_group(bdf) in groups
        ]

    def result(self, name, xml):
        """The CheckResult of the VM ``name``"""
        found = _Findings()
        # The name in a command, and in a text
        names = {"name": printable(name), "edit": "sudo virsh edit " + shlex.quote(name)}
        try:
            domain = qemuhook.parse_domain(xml)
        except qemuhook.HookError as e:
            found.add(STATUS_ERROR, e.reason())
        else:
            self._volumes(found, names, domain)
            self._root_only(found, domain)
            cards = self._cards(domain)
            refused = self._guard(found, names, domain, cards)
            self._start(found, names, domain, refused, cards)
            self._split(found, names, domain, cards)
            self._managed(found, names, domain, cards)
        return CheckResult(
            CHECK_DOMAIN_GUARD_PREFIX + name,
            found.status,
            _("Devices of the VM %(name)s") % names,
            "\n".join(found.lines) or _("Passes the hook's guard"),
            "\n".join(found.advice) or None,
        )

    def _volumes(self, found, names, domain):
        """Add the paths of the storage volumes, which the hook cannot look up, to ``domain``"""
        sources = domain.volume_sources
        if not sources:
            return
        paths = self.ask(lambda: [_volume_path(self.conn, *source) for source in sources])
        if paths is None:
            # Not a volume that is missing: the result about libvirt says why
            text = _("The volumes of %(name)s were not looked up; the hook does not check volumes")
            found.add(STATUS_INFO, text % names)
            return
        for (pool, volume), path in zip(sources, paths):
            if path is None:
                text = _(
                    "%(name)s uses the volume %(volume)s of pool %(pool)s, which check could not "
                    "look up; the hook does not check volumes"
                )
                values = {"volume": printable(volume), "pool": printable(pool)}
                found.add(STATUS_WARNING, text % dict(names, **values))
            elif path.startswith("/dev/"):
                domain.block_sources.append((path, "disk volume"))
            elif path.startswith("/"):
                # An image, or a link in a directory pool that leads to a disk
                domain.image_sources.append((path, "disk volume"))

    def _root_only(self, found, domain):
        """
        Add the disks and images that only root can look up, and take them
        out of ``domain``: the guard would call an image there missing, and
        a disk unknown to the host
        """
        if self.env.privileged:
            return
        for sources in (domain.block_sources, domain.image_sources):
            for source in list(sources):
                try:
                    self.env.hostfs.resolve(source[0])
                except PermissionError:
                    found.add(STATUS_INFO, _needs_root(printable(source[0])))
                    sources.remove(source)
                except (OSError, ValueError):
                    # The guard knows what that means
                    pass

    def _guard(self, found, names, domain, cards):
        """
        Add what the hook would refuse, with an advice for this place: that
        of the hook can be to run this check. Returns the PCI functions
        among it.
        """
        functions = {bdf: self.function(bdf) for bdf, _origin, _managed in domain.pci_hostdevs}
        sources = qemuhook.classify_sources(domain, self.env.hostfs)
        refused = set()
        for error in qemuhook.guard_domain(domain, self.inventory, functions, sources):
            # A graphics card has "bdf", any other function "PCI device 0000:01:00.0"
            source = error.fields.get("source", "")
            bdf = error.fields.get("bdf") or source.removeprefix("PCI device ")
            if error.code in _GPU_IN_USE:
                advice = self._bind_advice(names, bdf, cards)
            elif error.code == "boot-vga":
                advice = self._boot_advice(names, bdf, cards)
            elif error.code == "host-boot-share":
                advice = _("Share it read-only, or take the share out of the VM: '%(edit)s'")
                advice %= names
            else:
                advice = _take_out(names)
            found.add(STATUS_ERROR, error.reason(), advice)
            refused.add(bdf)
        return refused

    def _start(self, found, names, domain, refused, cards):
        """Add the PCI devices that keep libvirt from starting the VM"""
        for bdf, origin, managed in domain.pci_hostdevs:
            function = self.function(bdf)
            values = dict(names, bdf=bdf, driver=printable(function["driver"] or _("none")))
            if bdf in refused:
                continue
            if not function["exists"]:
                text = _("libvirt cannot start %(name)s: the PCI device %(bdf)s is not there")
                found.add(STATUS_ERROR, text % values)
            elif origin == "disk nvme":
                text = _(
                    "%(name)s uses the NVMe controller %(bdf)s as a disk: libvirt takes this "
                    "controller from the host at every start, also with managed='no'"
                )
                found.add(STATUS_WARNING, text % values)
            elif not managed and not self._is_ready(bdf):
                text = _(
                    "libvirt refuses to start %(name)s until %(bdf)s is on vfio-pci (driver: "
                    "%(driver)s)"
                )
                advice = self._bind_advice(names, bdf, cards)
                found.add(STATUS_ERROR, text % values, advice)

    def _is_ready(self, bdf):
        """True when libvirt gives the function to a VM as it is"""
        # The kernel makes vfio-dev for every driver of the VFIO family
        directory = "%s/%s/vfio-dev" % (_PCI_DEVICES, bdf)
        return self.function(bdf)["driver"] == _VFIO_DRIVER or self.env.hostfs.isdir(directory)

    @staticmethod
    def _take_card_out(names, reason):
        """The advice for a graphics card with a ``reason`` of _cards()"""
        # Not managed='yes', which would only bring the warning of _managed()
        text = _(
            "Take this card out of the VM: '%(edit)s'. Do not detach it by hand ('virsh "
            "nodedev-detach') while the host runs; that is the runtime detach blueVM avoids."
        )
        return reason + " " + text % names

    def _bind_advice(self, names, bdf, cards):
        """How the function ``bdf`` gets to vfio-pci, or that the VM cannot have it"""
        slot = _slot(bdf)
        if cards.get(slot):
            return self._take_card_out(names, cards[slot])
        if slot in cards:
            return _(
                "Follow the advice of 'Passthrough GPU binding' above and restart. Do not detach "
                "the card by hand ('virsh nodedev-detach') while the host runs; that is the "
                "runtime detach blueVM avoids."
            )
        if self.function(bdf)["driver"] not in _UNUSED:
            # As the wizard, which starts no VM that takes a device from a
            # host driver, whatever "managed" says
            return _take_out(names)
        text = _(
            "Set managed='yes' on this device, so that libvirt binds it to vfio-pci when the VM "
            "starts, or take it out of the VM: '%(edit)s'"
        )
        return text % names

    def _split(self, found, names, domain, cards):
        """Add what the VM leaves with the host of its graphics cards"""
        for slot in cards:
            for bdf in self._left_with_host(domain, slot):
                function = self.function(bdf)
                text = _(
                    "%(name)s leaves the %(kind)s %(bdf)s of its graphics card with the host "
                    "(driver: %(driver)s), but a VM can use the IOMMU group of the card only when "
                    "the host uses nothing in it"
                )
                values = dict(
                    names,
                    bdf=bdf,
                    kind=_card_kind(function),
                    driver=printable(function["driver"]),
                )
                found.add(STATUS_WARNING, text % values, self._bind_advice(names, bdf, cards))

    def _boot_advice(self, names, bdf, cards):
        """What to do about the graphics card ``bdf`` that is the boot display"""
        if self.function(bdf)["vendor"] != VENDOR_NVIDIA:
            return _take_out(names)
        reason = cards.get(_slot(bdf))
        if reason:
            # First what the user cannot change, as in the wizard
            return self._take_card_out(names, reason)
        return _("Make the integrated graphics the primary display in the firmware settings.")

    def _managed(self, found, names, domain, cards):
        """Add the graphics cards that libvirt may take from their host driver"""
        slots = {}
        for bdf, origin, managed in domain.pci_hostdevs:
            # Nothing binds the USB controller of a card at boot, so
            # managed='no' would keep the VM from starting
            usb = _is_usb(self.function(bdf))
            if managed and origin != "disk nvme" and _slot(bdf) in cards and not usb:
                slots.setdefault(_slot(bdf), []).append(bdf)
        for slot, functions in slots.items():
            text = _(
                "%(name)s passes %(bdf)s with managed='yes', so when the VM starts while early "
                "binding is not active, for example after an escape or fallback boot or after "
                "remove-vfio and a restart, libvirt can take it from its host driver."
            )
            values = dict(names, bdf=", ".join(functions))
            if cards[slot]:
                # The next advice, once the whole card has managed='no' as in
                # the profiles
                advice = self._take_card_out(names, cards[slot])
            else:
                advice = _(
                    "Set managed='no' on the VM's GPU hostdevs, as current blueVM profiles do "
                    "('%(edit)s')."
                )
                advice %= names
            found.add(STATUS_WARNING, text % values, advice)


def check_domain_guard(env, conn):
    """
    One result for each defined blueVM VM: whether it would take something
    that the host needs, and whether libvirt can start it
    """
    if conn is None:
        return []
    guard = _DomainGuard(env, conn)
    results = [
        guard.result(name, xml) for name, xml in guard.ask(lambda: _blue_domains(conn)) or ()
    ]
    if guard.timeout is not None:
        results.append(_libvirt_timeout(guard.timeout))
    return results


# hook


def _unfinished_first(env):
    """The records that have to be closed before install-hooks runs, as sentences"""
    store = txn.TxStore(env)
    try:
        entries = store.entries() if env.privileged else store.journal()
    except (txn.JournalUnreadable, HostWriteError) as e:
        # The check "setup-transactions" reports it
        log.info("%s", e)
        return []
    sentences = []
    for entry in entries:
        if entry["state"] in txn.OPEN_STATES:
            command = "sudo bluevm-host rollback " + entry["txid"]
        elif entry["state"] == "invalid":
            command = "sudo bluevm-host rollback %s --abandon" % entry["txid"]
        else:
            continue
        text = _("First finish %(txid)s with '%(command)s'.")
        sentences.append(text % {"txid": entry["txid"], "command": command})
    return sentences


def _install_advice(env, *before):
    """What to do until install-hooks works, with the sentences ``before`` it"""
    run = _("Run '%(command)s'.") % {"command": "sudo bluevm-host install-hooks"}
    return " ".join([*_unfinished_first(env), *before, run])


def _version_lines(found, packaged):
    """The format and the content of the installed and of a usable packaged hook"""
    text = _("format %(format)s, sha256 %(sha256)s")
    installed = _("none")
    if found.exists:
        number = found.hook_format if found.hook_format is not None else _("unknown")
        installed = text % {"format": number, "sha256": found.state.sha256}
    lines = [_("Installed: %s") % installed]
    if packaged.problem is None:
        values = {"format": qemuhook.HOOK_FORMAT, "sha256": packaged.sha256}
        lines.append(_("Packaged: %s") % (text % values))
    return lines


def _file_problem(env, found, packaged):
    """(status, detail, advice, action) for the file at HOOK_PATH, or None"""
    names = {"path": HOOK_PATH, "state": txn.state_text(found.state.to_json())}
    if found.exists and not found.ours:
        if _runs(env, HOOK_PATH):
            text = _(
                "%(path)s is not the hook of blueVM; libvirt runs it when any VM starts or stops."
            )
        else:
            text = _("%(path)s is not the hook of blueVM, so the hook is not installed.")
        advice = _("If nobody needs it, remove it with '%(command)s'.") % {
            "command": _remove_by_hand(found)
        }
        return STATUS_ERROR, text % names, _install_advice(env, advice), None
    status = STATUS_WARNING
    if found.exists and not found.executable:
        status = STATUS_ERROR
        text = _("libvirt does not run the hook of blueVM, because it is not executable: %(state)s")
    elif found.exists and (found.state.uid != env.trusted_uid or found.state.mode & 0o022):
        status = STATUS_ERROR
        text = _("Not only root can change %(path)s, and libvirt runs it as root: %(state)s")
    elif found.label_ok is False:
        text = _("%(path)s does not have the SELinux label of the policy.")
    elif packaged.problem is not None:
        # There is nothing to compare the installed hook with
        return None
    elif not found.exists:
        text = _("The hook of blueVM is not installed.")
    elif found.state.sha256 != packaged.sha256:
        text = _("The installed hook is not that of this version of blueVM.")
    elif not _is_current(env, found, packaged):
        text = _("The owner or the mode of %(path)s is not that of the package: %(state)s")
    else:
        return None
    detail = "\n".join([text % names] + _version_lines(found, packaged))
    if packaged.problem is not None:
        # Until then install-hooks refuses
        return status, detail, _install_advice(env, _("Install blueVM again.")), None
    return status, detail, _install_advice(env), _ACTION_INSTALL


def _package_problem(packaged):
    """(status, detail, advice) for a hook that install-hooks refuses, or None"""
    if packaged.problem is None:
        return None
    text = _("The hook of this blueVM cannot be used: %(path)s: %(problem)s")
    values = {"path": packaged.path, "problem": packaged.problem}
    return STATUS_WARNING, text % values, _("Install blueVM again.")


def _run_dir_problem(env):
    """What is wrong with the directories of the ledgers below /run, or None"""
    for path, mode in ((qemuhook.RUN_DIR, 0o755), (qemuhook.LEDGER_DIR, 0o700)):
        try:
            st = env.hostfs.lstat(path)
        except OSError:
            # The hook makes a missing one
            return None
        found = (stat.S_ISDIR(st.st_mode), st.st_uid, stat.S_IMODE(st.st_mode))
        if found != (True, env.trusted_uid, mode):
            return _(
                "%(path)s is not a directory of root with the mode %(mode)s; the hook needs it "
                "for the huge pages of the VMs."
            ) % {"path": path, "mode": "%04o" % mode}
    return None


def check_hook(env, _conn):
    """Whether the packaged hook is installed, and what else libvirt runs beside it"""
    found = hook_state(env)
    results = []

    def add(status, detail, advice=None, action=None, note=False):
        title = _("libvirt hook of blueVM")
        results.append(CheckResult(CHECK_HOOK, status, title, detail, advice, action, note))

    if not found.readable:
        add(STATUS_INFO, _needs_root())
    elif found.unsafe is not None:
        # No button: install-hooks refuses until then
        advice = _install_advice(env, _safe_dirs_text(), _("Repair that."))
        add(STATUS_ERROR, found.unsafe, advice)
    else:
        packaged = packaged_hook(env)
        for problem in (_file_problem(env, found, packaged), _package_problem(packaged)):
            if problem is not None:
                add(*problem)
        if not results and found.label_ok is None:
            add(STATUS_INFO, _("The SELinux label of %(path)s is not known.") % {"path": HOOK_PATH})
    if found.strays:
        header = _("libvirt runs these leftover files at every start and stop of a VM:")
        run = _("Run 'sudo bluevm-host remove-hooks', then 'sudo bluevm-host install-hooks'.")
        add(
            STATUS_ERROR,
            "\n".join([header] + [printable(path) for path in found.strays]),
            " ".join([*_unfinished_first(env), run]),
            # It refuses unsafe directories
            _ACTION_INSTALL if found.unsafe is None else None,
        )
    if found.copies:
        header = _("libvirt runs these copies of the hook of blueVM as well:")
        add(
            STATUS_WARNING,
            "\n".join([header] + [printable(path) for path in found.copies]),
            _("Remove them: '%(command)s'") % {"command": _copies_command(found)},
        )
    problem = _run_dir_problem(env)
    if problem is not None:
        add(STATUS_WARNING, problem, _("Restart the computer: the directories are made at boot."))
    if not results:
        text = _("%(path)s is installed and current (format %(format)d).")
        add(STATUS_OK, text % {"path": HOOK_PATH, "format": found.hook_format})
    others = [path for path, copy in found.others.items() if not copy]
    if others:
        header = _(
            "libvirt runs these other hooks as well. When a hook fails, the VM does not start, "
            "and only the message of the last one that failed is shown:"
        )
        add(STATUS_INFO, "\n".join([header] + [printable(path) for path in others]), note=True)
    return results


# selinux-hooks


def _denied_finding(state, access, installed):
    """The finding when a domain that is not permissive may not run the hook"""
    enforcing = state == "enforcing"
    if installed and enforcing:
        text = _("libvirt cannot run hooks; every VM start fails while %(path)s exists")
    elif installed:
        text = _(
            "libvirt runs hooks only because SELinux is permissive now. When it is enforcing "
            "again, every VM start fails while %(path)s exists"
        )
    else:
        text = _(
            "The loaded SELinux policy does not let libvirt run hooks, so 'bluevm-host "
            "install-hooks' refuses (selinux-hook-denied)."
        )
    lines = [text % {"path": HOOK_PATH}]
    if installed is None and enforcing:
        lines.append(
            _(
                "If %(path)s exists, every VM start fails; run 'sudo bluevm-host check' to see "
                "whether it does."
            )
            % {"path": HOOK_PATH}
        )
    values = {"domain": printable(access.domain), "denied": ", ".join(access.denied)}
    lines.append(_("Denied in the domain %(domain)s: %(denied)s") % values)
    advice = _("Run 'sudo bluevm-host remove-hooks'.") if installed else None
    return STATUS_ERROR if installed and enforcing else STATUS_WARNING, lines, advice, False


def _selinux_finding(state, access, installed):
    """
    (status, detail lines, advice, whether an INFO is a complete answer).
    ``installed`` is whether libvirt runs something at HOOK_PATH, None when
    only root can tell.
    """
    if access is None and state == "disabled":
        text = _("SELinux is disabled, so it does not keep libvirt from running hooks.")
        return STATUS_INFO, [text], None, True
    if access is None or not access.verified and (access.permissive or not access.denied):
        lines = [_("The SELinux policy does not tell whether libvirt may run hooks.")]
        if access is not None:
            lines = [_unverified_text(access)]
        if installed is not False:
            lines.append(
                _(
                    "If VM starts fail with a blueVM hook error, run 'sudo bluevm-host "
                    "remove-hooks'."
                )
            )
        return STATUS_INFO, lines, None, False
    if access.denied and not access.permissive:
        return _denied_finding(state, access, installed)
    values = {"domain": printable(access.domain), "denied": ", ".join(access.denied)}
    if access.denied:
        text = _(
            "The SELinux policy has no rule that lets libvirt run hooks (%(denied)s). They run "
            "because the policy makes the domain %(domain)s permissive. Fedora may change that; "
            "then no VM starts while the hook is installed, and 'sudo bluevm-host remove-hooks' "
            "is the way out."
        )
        return STATUS_INFO, [text % values], None, True
    text = _("The SELinux policy lets libvirt run hooks in the domain %(domain)s.")
    return STATUS_OK, [text % values], None, False


def check_selinux_hooks(env, _conn):
    """Whether SELinux lets libvirt run the hook; no advice ever weakens SELinux"""
    status, lines, advice, note = _selinux_finding(
        hostinspect.selinux_state(env.hostfs),
        hostinspect.hook_exec_access(env),
        _runs(env, HOOK_PATH),
    )
    title = _("SELinux and libvirt hooks")
    return [CheckResult(CHECK_SELINUX_HOOKS, status, title, "\n".join(lines), advice, note=note)]
