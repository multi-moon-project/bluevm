# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The Setup tab of the blueVM window (ui/bluevm-setup.ui): the way from a VM
that the wizard created to a finished Windows.

virtinst.bluevm.provisioning is the model: the setup record in the metadata
of the VM, the stages and steps, the start gate, the actions and their
confirmations. This page shows its SetupView and stores the answers of the
user in the record. What reads libvirt or the host runs in a worker thread,
and what changes the VM in a vmmAsyncJob, after its confirmation. A start
always checks the host again.

The functions that a worker needs are called as module attributes, such as
provisioning.start_vm(), so that tests can replace them.
"""

import collections
import dataclasses
import datetime
import functools
import shlex
import traceback
import typing

from gi.repository import Gtk
from gi.repository import Pango

import libvirt

from virtinst import log
from virtinst import xmlutil
from virtinst.bluevm import hostcheck
from virtinst.bluevm import provisioning
from virtinst.bluevm import wizard
from virtinst.bluevm.hostcheck import status_text
from virtinst.bluevm.profile import parse_guest
from virtinst.bluevm.wizard import format_size

from ..asyncjob import vmmAsyncJob
from ..baseclass import vmmGObjectUI
from ..engine import vmmEngine
from .hostcheck import status_icon_name
from .wizard import _build_row, _ignore_scroll_cb, _refresh_pool, _wrap_label, vmmBlueVMConfirm

_MIB = 1024 * 1024
# vmmErrorDialog cuts a text after this many characters
_DIALOG_CHARS = 512

# The button of each provisioning.ActionView
_ACTION_BUTTONS = {
    provisioning.ACTION_START: "setup-start",
    provisioning.ACTION_CONSOLE: "setup-console",
    provisioning.ACTION_FORCE_OFF: "setup-force-off",
    provisioning.ACTION_FINALIZE: "setup-finalize",
    provisioning.ACTION_RESTORE_DISPLAY: "setup-restore-display",
    provisioning.ACTION_RESET_RECORD: "setup-reset",
    provisioning.ACTION_START_OVER: "setup-start-over",
}
# The action that does a checklist step of KIND_ACTION
_STEP_ACTIONS = {
    provisioning.STEP_START_INSTALL: provisioning.ACTION_START,
    provisioning.STEP_FINALIZE: provisioning.ACTION_FINALIZE,
}
# The entry of a report or a result that has no answer
_NO_ANSWER = "none"

# What _start_worker() runs: func(backend, *args) in a thread, then
# done_cb(result) here. ``text`` shows meanwhile, unless it is None, and
# ``failed`` after an error. ``focus`` is the step or the button that gets
# the focus back.
_Worker = collections.namedtuple("_Worker", "text failed func args done_cb focus")

# What the Start confirmation needs besides the gate: the UUID and the Guest
# of the VM, and the memory that the host keeps, as text
_StartCheck = collections.namedtuple("_StartCheck", "uuid guest host_keeps")


@dataclasses.dataclass
class _Action:
    """
    A _Worker that runs as a vmmAsyncJob for the page of ``generation``, and
    how it ended. Each job has its own: one that outlives a lost connection
    must not end the next one.
    """

    worker: _Worker
    generation: int
    ok: bool = False
    # The model or libvirt said no. False for an error that nobody expected.
    refused: bool = True
    # The host is not the one any more for which the user confirmed the start
    host_changed: bool = False
    result: typing.Any = None


@dataclasses.dataclass
class _Loaded:
    """
    What _load() read: the SetupVM list, and for the VM to show its Guest,
    its record, its SetupView, the GateItems that block a start and the
    AccessProblems among them
    """

    vms: typing.List[provisioning.SetupVM]
    uuid: typing.Optional[str] = None
    guest: typing.Any = None
    record: typing.Optional[provisioning.ProvisioningRecord] = None
    record_state: str = provisioning.RECORD_NONE
    view: typing.Optional[provisioning.SetupView] = None
    blocking: typing.List[provisioning.GateItem] = dataclasses.field(default_factory=list)
    access_problems: typing.List[provisioning.AccessProblem] = dataclasses.field(
        default_factory=list
    )


###########
# Workers #
###########


def _choose_vm(vms, *uuids):
    """
    The UUID of the VM to show: the first one of ``uuids`` that ``vms`` (a
    SetupVM list) has, else the first VM whose setup is not finished
    """
    known = [vm.uuid for vm in vms]
    unfinished = [
        vm.uuid for vm in vms if vm.read_only_reason is None and vm.stage != provisioning.STAGE_DONE
    ]
    for uuid in list(uuids) + unfinished + known:
        if uuid in known:
            return uuid
    return None


def _load(backend, wanted, shown):
    """The _Loaded of the VM ``wanted``, or of ``shown`` when libvirt has no such VM"""
    vms = provisioning.list_setup_vms(backend)
    uuid = _choose_vm(vms, wanted, shown)
    if uuid is None:
        return _Loaded(vms)

    dom = backend.lookupByUUIDString(uuid)
    guest = parse_guest(backend, dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    record, record_state = provisioning.read_record_state(backend, dom)
    state, active = provisioning.domain_state(dom)
    live_guest = results = gate = None
    if active:
        live_guest = parse_guest(backend, dom.XMLDesc(0))
    else:
        # The whole gate, not only its readiness_items(): the page lists
        # everything that blocks a start before the user clicks Start
        results = hostcheck.run_host_checks(backend)
        gate = provisioning.evaluate_start_gate(backend, dom, guest, record, results)
    view = provisioning.evaluate(
        guest,
        record,
        state,
        active,
        record_state=record_state,
        readiness=gate.items if gate else None,
        results=results,
        live_guest=live_guest,
    )
    loaded = _Loaded(vms, uuid, guest, record, record_state, view)
    if gate:
        loaded.blocking = gate.blocking
        loaded.access_problems = gate.access_problems
    return loaded


def _store_answer(backend, uuid, step_id, value, build):
    """Store the answer ``value`` of a step. None takes the answer back."""

    def change(record):
        if value is None:
            return record.without_step(step_id)
        return record.with_step(step_id, value, build=build)

    provisioning.update_record(backend, backend.lookupByUUIDString(uuid), change)


def _read_vm(backend, uuid):
    """
    (virDomain, record) for a start. The record is read again: with an older
    one that has no steps, start_vm() would take this start for the first one
    and reset the firmware variables of an installed Windows.
    """
    dom = backend.lookupByUUIDString(uuid)
    record = provisioning.read_record(backend, dom)
    if record is None:
        raise provisioning.RecordError(_("This VM has no setup record."))
    return dom, record


def _host_keeps(backend, guest):
    """The memory that the host keeps while ``guest`` runs, as text, or None"""
    kept = backend.getInfo()[1] * _MIB - int(guest.memory or 0) * 1024
    return format_size(kept) if kept > 0 else None


def _check_start(backend, uuid):
    """(_StartCheck, StartGate) of a VM, from a new Host Check"""
    results = hostcheck.run_host_checks(backend)
    dom, record = _read_vm(backend, uuid)
    guest = provisioning.require_bluevm_domain(backend, dom, record.uuid).guest
    gate = provisioning.evaluate_start_gate(backend, dom, guest, record, results)
    return _StartCheck(uuid, guest, _host_keeps(backend, guest)), gate


def _start_vm(backend, uuid, gate, acknowledged):
    dom, record = _read_vm(backend, uuid)
    return provisioning.start_vm(backend, dom, record, gate, acknowledged=acknowledged)


def _fix_access(backend, uuid, problems):
    """
    Let QEMU search the folders of the AccessProblems: the AccessFixResult.
    The record names the folders with the way back, like after Create.
    """
    # Before anything changes: there is a record that can keep the way back
    dom, record = _read_vm(backend, uuid)
    result = wizard.fix_access(problems)
    fixes = result.access_fixes
    if fixes:
        try:
            provisioning.update_record(
                backend, dom, lambda current: current.with_access_fixes(fixes)
            )
        except Exception as e:
            undo = provisioning.access_fix_lines(record.with_access_fixes(fixes))
            raise provisioning.ActionError(
                _("blueVM changed the folder permissions, but could not store how to undo that."),
                "\n\n".join([str(e) or type(e).__name__] + undo),
            ) from e
    return result


def _force_off(backend, uuid):
    dom = backend.lookupByUUIDString(uuid)
    # A VM without a valid record can be stopped too
    record, _record_state = provisioning.read_record_state(backend, dom)
    provisioning.force_off(backend, dom, record)


# The next three get the record that the confirmation was made from: the
# user agreed to its changes and to the volume that it names. The functions
# themselves compare it with what libvirt has now.


def _finalize(backend, uuid, record):
    dom = backend.lookupByUUIDString(uuid)
    return provisioning.apply_finalization(backend, dom, record)


def _restore_display(backend, uuid, record):
    dom = backend.lookupByUUIDString(uuid)
    return provisioning.restore_setup_display(backend, dom, record)


def _start_over(backend, uuid, record, delete_volume):
    dom = backend.lookupByUUIDString(uuid)
    return provisioning.discard_vm(backend, dom, record, delete_volume=delete_volume)


def _reset_record(backend, uuid):
    provisioning.reset_record(backend, backend.lookupByUUIDString(uuid))


#########
# Texts #
#########


def _vm_text(vm):
    """A SetupVM in the list of VMs"""
    if vm.read_only_reason is None:
        return vm.name
    return _("%(name)s (read-only)") % {"name": vm.name}


def _state_text(loaded):
    """The stage and the state of the VM, and why blueVM does not change it"""
    view = loaded.view
    text = view.state_text
    if loaded.record is not None:
        text = _("%(stage)s. %(state)s") % {
            "stage": provisioning.stage_title(view.current_stage),
            "state": view.state_text,
        }
    if view.read_only_reason:
        text += "\n\n" + view.read_only_reason
    return text


def _last_error_text(error):
    """
    A provisioning.LastError, with its time in the time zone of the user.
    Older versions stored more than the reason of the hook.
    """
    actions = {
        provisioning.ACTION_START: _("Start"),
        provisioning.ACTION_FORCE_OFF: _("Force Off"),
        provisioning.ACTION_FINALIZE: _("Finalize"),
        provisioning.ACTION_RESTORE_DISPLAY: _("Restore Setup Display"),
        provisioning.ACTION_DISCARD: _("Start Over"),
    }
    when = datetime.datetime.strptime(error.at, "%Y-%m-%dT%H:%M:%SZ")
    when = when.replace(tzinfo=datetime.timezone.utc)
    try:
        time = when.astimezone().strftime("%x %H:%M")
    except OverflowError:
        # The time zone would leave the calendar, which only a damaged record
        # comes to
        time = when.strftime("%x %H:%M %Z")
    return _("The last try on this page failed: %(action)s, %(time)s.\n%(error)s") % {
        "action": actions.get(error.action, error.action),
        "time": time,
        "error": provisioning.hook_reason(error.text) or error.text,
    }


def _merge_fixes(items):
    """
    GateItems that one change on the host repairs, as one item: the
    functions of a GPU have the same title and the same advice, apart from
    the name of their host driver
    """
    groups = {}
    for item in items:
        advice = item.advice
        if not advice and item.action:
            advice = _("Run 'sudo bluevm-host %s' in a terminal.") % item.action
        item = dataclasses.replace(item, advice=advice)
        fix = (advice or "").replace(item.driver or "", "") or item.check_id
        groups.setdefault(fix, []).append(item)
    return [
        dataclasses.replace(
            group[0],
            title=", ".join(dict.fromkeys(item.title for item in group)),
            detail="\n".join(item.detail for item in group),
        )
        for group in groups.values()
    ]


def _paragraphs(*texts):
    return "\n\n".join(text for text in texts if text)


def _first_fit(*texts):
    """The first text that a dialog of vmmErrorDialog shows completely, else the last one"""
    return next((text for text in texts if len(text) <= _DIALOG_CHARS), texts[-1])


def _blocked_text(items):
    """What blocks a start, as completely as a dialog can show it"""
    hint = _("The Setup tab lists what keeps the VM from starting, and how to fix it.")
    problems = ["%s: %s" % (item.title, item.detail) for item in items]
    advice = [hostcheck.advice_text(item) for item in items]
    titles = "\n".join("- %s" % item.title for item in items)
    return _first_fit(
        _paragraphs(*[text for pair in zip(problems, advice) for text in pair], hint),
        _paragraphs(*problems, hint),
        _paragraphs(titles, hint),
        hint,
    )


def _reason_text(details):
    """
    What the dialog for a failed action shows besides its closed Details:
    what the hook of blueVM says, or all of them. When that does not fit,
    the last paragraph, where the model says what to do.
    """
    reason = provisioning.hook_reason(details) or details
    _first, *others = reason.split("\n\n")
    more = _("Open Details for the reason.")
    return _first_fit(reason, _paragraphs(more, *others[-1:]), more)


def _answers(kind):
    """(value, name) of each answer of a report or a result, in the order of the list"""
    if kind == provisioning.KIND_REPORT:
        return [
            (provisioning.REPORT_ON, _("On")),
            (provisioning.REPORT_OFF, _("Off")),
            (provisioning.REPORT_UNKNOWN, _("Unknown")),
        ]
    return [
        (provisioning.RESULT_PASS, _("Works")),
        (provisioning.RESULT_FAIL, _("Does not work")),
        (provisioning.RESULT_SKIP, _("Not tested")),
    ]


def _button_name(action):
    """The button of a provisioning.ActionView, as a text names it"""
    return action.label.rstrip(".")


def _action_hint(step, loaded):
    """What to do for an open step of KIND_ACTION, or why it cannot be done now"""
    name = _STEP_ACTIONS[step.definition.step_id]
    action = loaded.view.actions[name]
    if step.done or not action.visible:
        return ""
    if not action.enabled:
        return action.reason
    text = _("Click %(button)s below.")
    if name == provisioning.ACTION_START and loaded.blocking:
        # The list does not notice the fix, but Start checks again
        text = _(
            "First fix what keeps the VM from starting. The list above says how. Then click "
            "%(button)s below."
        )
    return text % {"button": _button_name(action)}


def _recorded_build(record):
    """The Windows version that the user typed with the newest report, or an empty text"""
    entries = [entry for entry in record.steps.values() if entry.build]
    return max(entries, key=lambda entry: entry.at).build if entries else ""


###########
# Widgets #
###########


def _set_accessible(widget, name, *texts):
    """The accessible name of a widget made here, and ``texts`` as its description"""
    accessible = widget.get_accessible()
    accessible.set_name(name)
    accessible.set_description("\n".join(text for text in texts if text))


def _small_label(text):
    label = Gtk.Label()
    label.set_markup("<small>%s</small>" % xmlutil.xml_escape(text))
    _wrap_label(label)
    return label


def _leave_list_cb(src, direction):
    """
    Tab leaves the list of stages from any row. GTK goes through the other
    rows and selects each one: the steps of the last stage would show, and
    the keyboard would never reach those of the current one.
    """
    is_tab = direction in (Gtk.DirectionType.TAB_FORWARD, Gtk.DirectionType.TAB_BACKWARD)
    if is_tab and src.get_focus_child() is not None:
        src.stop_emission_by_name("focus")
    return False


class vmmBlueVMSetup(vmmGObjectUI):
    """
    The Setup tab, embedded in the blueVM window ``topwin``: the blueVM VMs
    of ``conn`` (a vmmConnection) and the setup of the chosen one. The owner
    packs ``top_box`` and calls refresh() when the page shows.
    ``open_wizard_cb()`` opens the wizard for a new VM.
    """

    def __init__(self, conn, topwin, open_wizard_cb):
        vmmGObjectUI.__init__(self, "bluevm-setup.ui", None, topwin=topwin)
        self.conn = conn
        self.top_box = self.widget("setup-top-box")
        self._open_wizard_cb = open_wizard_cb
        self._confirm_dialog = vmmBlueVMConfirm(self.topwin)

        # The UUID of the chosen VM, and of the one that select_vm() asked
        # for, until libvirt has it
        self._uuid = None
        self._wanted = None
        # The _Loaded on display. None while a chosen VM is read.
        self._loaded = None
        # The (UUID, text) rows of the list of VMs
        self._vm_rows = []
        # The vmmDomain of the chosen VM: its "state-changed" is connected
        self._vm = None
        # The VM whose console opens as soon as the connection has it
        self._console_wanted = None

        # The stage whose steps show, and the (UUID, current stage) for
        # which it was chosen
        self._stage = None
        self._stage_for = None
        # Stage: (row, icon, state label)
        self._stage_rows = {}
        # The input widgets of the steps on display and the hint labels of
        # their actions, by step id, and the (UUID, stage, mode) of the steps
        self._step_widgets = {}
        self._step_hints = {}
        self._steps_for = None
        # "Windows version and build", also while another stage shows, and
        # its entry in the security stage
        self._build = ""
        self._build_entry = None
        # The GateItems in the list of what blocks a start, and the
        # AccessProblems that Fix Permissions repairs
        self._blocking = []
        self._access_problems = []

        # The code changes the lists of VMs and stages, not the user
        self._filling = False
        # The step widgets go back to what the record says: nothing to store
        self._reverting = False

        # Every worker gets a new generation. Results of an older one are dropped.
        self._generation = 0
        # An answer is stored, a start is checked or an action runs, until
        # the page shows the VM after it
        self._busy = False
        self._refresh_pending = False
        self._refresh_scheduled = False
        # The _Worker that failed, for Try Again
        self._failed = None
        self._focus = None

        self._conn_was_active = self.conn.is_active()

        # A long name must not make the window wider than the screen. In the
        # middle: the end of the text says when blueVM only reads the VM.
        for cell in self.widget("setup-vm-combo").get_cells():
            cell.set_property("ellipsize", Pango.EllipsizeMode.MIDDLE)
        self._init_stages()
        self._show_icon("setup-banner-icon", hostcheck.STATUS_WARNING)
        self._show_icon("setup-error-icon", hostcheck.STATUS_ERROR)
        # The page scrolls to the widget that gets the focus
        self.widget("setup-viewport").set_focus_vadjustment(self.widget("setup-vadjustment"))
        self.builder.connect_signals(
            {
                "on_bluevm_setup_vm_changed": self._vm_chosen_cb,
                "on_bluevm_setup_new_clicked": self._new_clicked_cb,
                "on_bluevm_setup_fix_access_clicked": self._fix_access_clicked_cb,
                "on_bluevm_setup_host_check_clicked": self._host_check_clicked_cb,
                "on_bluevm_setup_stages_focus": _leave_list_cb,
                "on_bluevm_setup_stage_selected": self._stage_selected_cb,
                "on_bluevm_setup_retry_clicked": self._retry_clicked_cb,
                "on_bluevm_setup_start_clicked": self._start_clicked_cb,
                "on_bluevm_setup_console_clicked": self._console_clicked_cb,
                "on_bluevm_setup_force_off_clicked": self._force_off_clicked_cb,
                "on_bluevm_setup_finalize_clicked": self._finalize_clicked_cb,
                "on_bluevm_setup_restore_display_clicked": self._restore_display_clicked_cb,
                "on_bluevm_setup_reset_clicked": self._reset_clicked_cb,
                "on_bluevm_setup_start_over_clicked": self._start_over_clicked_cb,
            }
        )
        self.conn.connect("state-changed", self._conn_state_changed_cb)
        self.conn.connect("vm-added", self._vm_added_cb)
        self.conn.connect("vm-removed", self._vm_removed_cb)

        if self._conn_was_active:
            self._show_vm()
        else:
            self._show_inactive()

    def _cleanup(self):
        # Drop the results of a worker that is still running
        self._generation += 1
        self._detach_vm()
        self.conn.disconnect_by_obj(self)
        self.conn = None
        self.top_box = None
        self._open_wizard_cb = None
        self._confirm_dialog = None
        self._loaded = None
        self._failed = None
        self._stage_rows = {}
        self._step_widgets = {}
        self._step_hints = {}
        self._build_entry = None

    ##############
    # Public API #
    ##############

    def refresh(self):
        """
        Read the VMs of the connection and the chosen VM again, in a worker
        thread. When the connection is not active, say so instead.
        """
        if not self.conn.is_active():
            self._show_inactive()
        elif self._busy:
            self._refresh_pending = True
        else:
            self._reload()

    def select_vm(self, uuid):
        """Show the VM ``uuid``, as soon as libvirt has it"""
        self._wanted = uuid
        if self.is_visible():
            self.refresh()

    ##########
    # Worker #
    ##########

    def _show_icon(self, name, status):
        icon = self.widget(name)
        icon.set_from_icon_name(status_icon_name(status), Gtk.IconSize.LARGE_TOOLBAR)
        icon.get_accessible().set_name(status_text(status))

    def _show_line(self, text, status=None, busy=False, retry=False):
        """
        The line above the buttons: what the page is doing, or an error with
        an icon for ``status``
        """
        spinner = self.widget("setup-spinner")
        spinner.set_visible(busy)
        if busy:
            spinner.start()
        else:
            spinner.stop()
        if status:
            self._show_icon("setup-busy-icon", status)
        self.widget("setup-busy-icon").set_visible(bool(status))
        self.widget("setup-busy").set_text(text)
        self.widget("setup-retry").set_visible(retry)

    def _set_busy(self, worker):
        """The user waits for ``worker``: nothing else can start meanwhile"""
        self._busy = True
        self._focus = worker.focus
        self._refresh_sensitivity()

    def _set_idle(self):
        self._busy = False
        self._show_line("")
        self._refresh_sensitivity()

    def _start_worker(self, worker):
        """Run a _Worker. The result of an older one does not count any more."""
        self._generation += 1
        if worker.text is not None:
            self._failed = None
            self._show_line(worker.text, busy=True)
        self._start_thread(
            target=self._worker_thread,
            name="blueVM setup",
            args=[self.conn.get_backend(), self._generation, worker],
        )

    def _worker_thread(self, backend, generation, worker):
        result = None
        error = None
        try:
            result = worker.func(backend, *worker.args)
        except Exception as e:
            log.exception("A worker of the blueVM Setup tab failed")
            error = e
        self.idle_add(self._worker_done_cb, generation, worker, result, error)

    def _worker_done_cb(self, generation, worker, result, error):
        if generation != self._generation:
            # The user went on, or the connection is gone
            return False
        if error is None:
            worker.done_cb(result)
        else:
            self._worker_failed(worker, error)
        return False

    def _worker_failed(self, worker, error):
        """
        The widgets show again what the record says, and the line above the
        buttons what did not work. The VM may be another one now: read it
        again, unless that is what failed.
        """
        # The user may type while the page refreshes itself
        is_waiting = self._busy or self._loaded is None
        self._failed = worker
        self._busy = False
        self._focus = None
        self._show_vm()
        text = _(
            "%(problem)s: %(error)s\n"
            "Click Try Again. If it fails again, ~/.cache/virt-manager/virt-manager.log has "
            "the details."
        ) % {"problem": worker.failed, "error": str(error) or type(error).__name__}
        self._show_line(text, hostcheck.STATUS_ERROR, retry=True)
        if is_waiting:
            self.widget("setup-retry").grab_focus()
        if worker.func is not _load:
            self._reload()

    def _retry_clicked_cb(self, src_ignore):
        worker = self._failed
        # The connection caches the host capabilities: fetch them again
        self.conn.invalidate_caps()
        if worker.func is _load:
            self._reload(quiet=False)
        else:
            self._set_busy(worker)
            self._start_worker(worker)

    ##################
    # The chosen VM  #
    ##################

    def _reload(self, quiet=True):
        """Read what the page shows. ``quiet``: say so only while no VM shows."""
        self._refresh_pending = False
        text = None
        if self._loaded is None or not quiet:
            text = _("Reading the blueVM VMs of this connection...")
        self._start_worker(
            _Worker(
                text,
                _("blueVM could not read the setup of the VM"),
                _load,
                [self._wanted, self._uuid],
                self._show_loaded,
                None,
            )
        )

    def _show_loaded(self, loaded):
        if loaded.uuid == self._wanted:
            self._wanted = None
        if self._failed is None or self._failed.func is _load or loaded.uuid != self._uuid:
            # Else the line still says which answer was not saved
            self._failed = None
            self._show_line("")
        self._uuid = loaded.uuid
        self._loaded = loaded
        self._busy = False
        self._fill_vms()
        self._follow_vm()
        self._show_vm()
        self._restore_focus()
        if self._refresh_pending:
            self._reload()

    def _show_inactive(self):
        """The connection is not active: show no VM, and say why"""
        # Drop the results of a worker that is still running
        self._generation += 1
        self._busy = False
        self._refresh_pending = False
        self._failed = None
        self._focus = None
        self._loaded = None
        self._console_wanted = None
        self._detach_vm()
        self._show_vm()
        if self.conn.is_connecting():
            text = _("Connecting... The setup shows when the connection is active.")
        else:
            text = _(
                "The connection is not active. Connect it in the main window to continue the "
                "setup, and enter the password within 30 seconds when a window asks for it."
            )
        self._show_line(text, hostcheck.STATUS_INFO)

    def _fill_vms(self):
        """The list of VMs. It changes only with the VMs: the user may have it open."""
        combo = self.widget("setup-vm-combo")
        rows = [(vm.uuid, _vm_text(vm)) for vm in self._loaded.vms]
        self._filling = True
        try:
            if rows != self._vm_rows:
                self._vm_rows = rows
                combo.remove_all()
                for uuid, text in rows:
                    combo.append(uuid, text)
            combo.set_active_id(self._uuid)
            combo.set_tooltip_text(combo.get_active_text())
        finally:
            self._filling = False

    def _find_vm(self, uuid):
        """The vmmDomain with ``uuid``, or None while the connection does not have it"""
        for vm in self.conn.list_vms():
            if vm.get_uuid() == uuid:
                return vm
        return None

    def _follow_vm(self):
        """Refresh the page when the state of the chosen VM changes, and of no other one"""
        vm = self._find_vm(self._uuid)
        if vm is self._vm:
            return
        self._detach_vm()
        self._vm = vm
        if vm is not None:
            vm.connect("state-changed", self._vm_state_changed_cb)

    def _detach_vm(self):
        if self._vm is not None:
            self._vm.disconnect_by_obj(self)
            self._vm = None

    def _set_text(self, name, text):
        """The text of a label, which shows only with a text"""
        label = self.widget(name)
        label.set_text(text or "")
        label.set_visible(bool(text))

    def _scroll_to_top(self):
        """To the last error and what keeps the VM from starting"""
        self.widget("setup-vadjustment").set_value(0)

    def _show_vm(self):
        """Show the _Loaded. Without one, the page shows nothing about a VM."""
        loaded = self._loaded
        view = loaded.view if loaded else None
        self.widget("setup-empty").set_visible(loaded is not None and view is None)
        self.widget("setup-scroll").set_visible(view is not None)
        for action, name in _ACTION_BUTTONS.items():
            button = self.widget(name)
            button.set_visible(view is not None and view.actions[action].visible)
            if view is not None:
                button.set_label(view.actions[action].label)
                button.set_tooltip_text(view.actions[action].reason)
        if view is not None:
            self._show_view(loaded, view)
        self._refresh_sensitivity()

    def _show_view(self, loaded, view):
        self._set_text("setup-banner-text", view.banner)
        self.widget("setup-banner").set_visible(bool(view.banner))
        self._set_text("setup-state", _state_text(loaded))
        error = view.last_error
        self._set_text("setup-error", _last_error_text(error) if error else None)
        self.widget("setup-error-box").set_visible(error is not None)
        # Without a Start button there is nothing to keep from starting
        can_try = view.actions[provisioning.ACTION_START].visible
        self._show_blocking(
            loaded.blocking if can_try else [], loaded.access_problems if can_try else []
        )
        # Without a valid record there are no answers to show
        self.widget("setup-checklist").set_visible(loaded.record is not None)
        if loaded.record is not None:
            self._show_checklist(loaded, view)
        self._set_text("setup-display-hint", view.display_hint)
        self._set_text("setup-result", view.result_text if loaded.record is not None else None)
        self._set_text("setup-access-fixes-text", "\n\n".join(view.access_fix_text))
        self.widget("setup-access-fixes").set_visible(bool(view.access_fix_text))

    def _show_blocking(self, items, access_problems):
        """
        The rows of what keeps the VM from starting, with the way to fix it,
        and the button for its AccessProblems
        """
        self._access_problems = access_problems
        self.widget("setup-fix-access").set_visible(bool(access_problems))
        if items != self._blocking:
            self._blocking = items
            listbox = self.widget("setup-blocking")
            for row in listbox.get_children():
                row.destroy()
            for item in _merge_fixes(items):
                listbox.add(_build_row(item))
        self.widget("setup-blocking-box").set_visible(bool(items))

    def _refresh_sensitivity(self):
        """What the user can do now"""
        active = self.conn.is_active()
        ready = active and not self._busy
        self.widget("setup-new").set_sensitive(active)
        self.widget("setup-vm-combo").set_sensitive(ready and bool(self._vm_rows))
        view = self._loaded.view if self._loaded else None
        if view is None:
            return
        for action, name in _ACTION_BUTTONS.items():
            self.widget(name).set_sensitive(ready and view.actions[action].enabled)
        self.widget("setup-fix-access").set_sensitive(ready)
        if self._loaded.record is None:
            return
        steps = self._shown_stage().steps
        for step in steps:
            if step.definition.step_id in self._step_widgets:
                self._step_widgets[step.definition.step_id].set_sensitive(ready and step.enabled)
        if self._build_entry is not None:
            self._build_entry.set_sensitive(any(step.enabled for step in steps))

    def _restore_focus(self):
        """
        Insensitive widgets lose the focus: give it back to the step or the
        button that the user clicked, or to the next one that can be used.
        The button that a step asks for comes before the others.
        """
        wanted, self._focus = self._focus, None
        if wanted is None:
            return
        names = [_ACTION_BUTTONS[_STEP_ACTIONS[step_id]] for step_id in self._step_hints]
        names += [*_ACTION_BUTTONS.values(), "setup-fix-access", "setup-new"]
        if wanted in names:
            # After a button no answer gets it: Windows Setup asks for a key
            # right after the start, and here that key would change the answer
            names.insert(0, wanted)
            steps = []
        else:
            steps = [self._step_widgets.get(wanted), self._build_entry]
            steps += self._step_widgets.values()
        for widget in steps + [self.widget(name) for name in names]:
            if widget is not None and widget.get_visible() and widget.get_sensitive():
                # Not Gtk.Window.set_focus(): a combo box passes the focus on
                # to its button
                widget.grab_focus()
                return

    #############
    # Checklist #
    #############

    def _init_stages(self):
        """The rows of the stages, which are the same for every VM"""
        listbox = self.widget("setup-stages")
        for stage in provisioning.STAGES:
            icon = Gtk.Image()
            title = Gtk.Label(label=provisioning.stage_title(stage))
            title.set_xalign(0)
            state = Gtk.Label()
            box = Gtk.Box(spacing=12)
            box.set_border_width(6)
            box.pack_start(icon, False, False, 0)
            box.pack_start(title, True, True, 0)
            box.pack_start(state, False, False, 0)
            row = Gtk.ListBoxRow()
            row.add(box)
            row.show_all()
            listbox.add(row)
            self._stage_rows[stage] = (row, icon, state)

    def _shown_stage(self):
        """The StageView whose steps show"""
        return self._loaded.view.stages[provisioning.STAGES.index(self._stage)]

    def _show_checklist(self, loaded, view):
        if self._stage_for is None or self._stage_for[0] != loaded.uuid:
            self._build = _recorded_build(loaded.record)
        if self._stage_for != (loaded.uuid, view.current_stage):
            # The setup went on or back: show the steps that are open now
            self._stage_for = (loaded.uuid, view.current_stage)
            is_done = view.current_stage == provisioning.STAGE_DONE
            self._stage = provisioning.STAGES[-1] if is_done else view.current_stage
        self._show_stages(view)
        self._show_steps(loaded, view)

    def _show_stages(self, view):
        for stage in view.stages:
            row, icon, state = self._stage_rows[stage.stage]
            if stage.complete:
                text, icon_name = _("Done"), status_icon_name(hostcheck.STATUS_OK)
            elif stage.stage == view.current_stage:
                text, icon_name = _("Now"), "go-next-symbolic"
            else:
                text, icon_name = _("Later"), "content-loading-symbolic"
            icon.set_from_icon_name(icon_name, Gtk.IconSize.LARGE_TOOLBAR)
            state.set_text(text)
            _set_accessible(row, "stage %s" % stage.stage, "%s: %s" % (stage.title, text))
        self._filling = True
        try:
            self.widget("setup-stages").select_row(self._stage_rows[self._stage][0])
        finally:
            self._filling = False

    def _show_steps(self, loaded, view):
        """The steps of the shown stage, with what the record says about them"""
        stage = self._shown_stage()
        self.widget("setup-steps-title").set_text(stage.title)
        is_later = not view.read_only_reason and not any(step.enabled for step in stage.steps)
        self._set_text(
            "setup-steps-note",
            (
                _("Finish '%(stage)s' first.")
                % {"stage": provisioning.stage_title(view.current_stage)}
                if is_later
                else None
            ),
        )
        self._reverting = True
        try:
            if self._steps_for != (loaded.uuid, stage.stage, view.mode):
                # Else the widgets stay: the user may be at one of them
                self._steps_for = (loaded.uuid, stage.stage, view.mode)
                self._build_steps(stage)
            for step in stage.steps:
                self._show_step(step, loaded)
        finally:
            self._reverting = False

    def _show_step(self, step, loaded):
        step_id = step.definition.step_id
        kind = step.definition.kind
        if kind == provisioning.KIND_CONFIRM:
            self._step_widgets[step_id].set_active(step.done)
        elif kind == provisioning.KIND_ACTION:
            state, hint = self._step_hints[step_id]
            state.set_text(
                _("%(status)s: %(title)s")
                % {
                    "status": _("Done") if step.done else _("To do"),
                    "title": step.definition.label,
                }
            )
            text = _action_hint(step, loaded)
            hint.set_text(text)
            hint.set_visible(bool(text))
        else:
            self._step_widgets[step_id].set_active_id(step.entry.value if step.done else _NO_ANSWER)

    def _build_steps(self, stage):
        box = self.widget("setup-steps")
        for child in box.get_children():
            child.destroy()
        self._step_widgets = {}
        self._step_hints = {}
        self._build_entry = None
        if stage.stage == provisioning.STAGE_SECURITY:
            box.pack_start(self._build_version_entry(), False, False, 0)
        for step in stage.steps:
            box.pack_start(self._build_step(step.definition), False, False, 0)
        box.show_all()

    def _build_version_entry(self):
        """The optional text that is stored with each report"""
        label = Gtk.Label.new_with_mnemonic(_("Windows version and _build:"))
        label.set_xalign(0)
        entry = Gtk.Entry()
        entry.set_max_length(provisioning.MAX_BUILD_CHARS)
        entry.set_text(self._build)
        entry.connect("changed", self._build_changed_cb)
        label.set_mnemonic_widget(entry)
        text = _(
            "Optional. Press Windows+R and type winver to see it. Fill it in first: blueVM "
            "stores it with each answer below."
        )
        _set_accessible(entry, "setup-build", _("Windows version and build"), text)

        self._build_entry = entry

        line = Gtk.Box(spacing=12)
        line.pack_start(label, False, False, 0)
        line.pack_start(entry, True, True, 0)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.pack_start(line, False, False, 0)
        box.pack_start(_small_label(text), False, False, 0)
        return box

    def _build_step(self, definition):
        """The label, the input and the help text of a StepDef"""
        step_id = definition.step_id
        name = "setup-step-%s" % step_id
        label = Gtk.Label(label=definition.label)
        _wrap_label(label)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        indent = 0
        if definition.kind == provisioning.KIND_CONFIRM:
            check = Gtk.CheckButton()
            check.add(label)
            check.connect("toggled", self._step_toggled_cb, step_id)
            _set_accessible(check, name, definition.label, definition.help_text)
            self._step_widgets[step_id] = check
            box.pack_start(check, False, False, 0)
            # Below the label of the check button
            indent = 24
        elif definition.kind == provisioning.KIND_ACTION:
            hint = Gtk.Label()
            _wrap_label(hint)
            _set_accessible(label, name, definition.help_text)
            self._step_hints[step_id] = (label, hint)
            box.pack_start(label, False, False, 0)
            box.pack_start(hint, False, False, 0)
        else:
            combo = Gtk.ComboBoxText()
            combo.append(_NO_ANSWER, _("Not answered yet"))
            for value, text in _answers(definition.kind):
                combo.append(value, text)
            combo.set_valign(Gtk.Align.START)
            combo.connect("changed", self._step_chosen_cb, step_id)
            combo.connect("scroll-event", _ignore_scroll_cb)
            label.set_mnemonic_widget(combo)
            _set_accessible(combo, name, definition.label, definition.help_text)
            self._step_widgets[step_id] = combo
            line = Gtk.Box(spacing=12)
            line.pack_start(label, True, True, 0)
            line.pack_start(combo, False, False, 0)
            box.pack_start(line, False, False, 0)
        if definition.help_text:
            help_label = _small_label(definition.help_text)
            help_label.set_margin_start(indent)
            box.pack_start(help_label, False, False, 0)
        return box

    def _stage_selected_cb(self, src_ignore, row):
        if self._filling or row is None:
            return
        self._stage = provisioning.STAGES[row.get_index()]
        self._show_steps(self._loaded, self._loaded.view)
        self._refresh_sensitivity()

    def _build_changed_cb(self, src):
        self._build = src.get_text()

    def _step_toggled_cb(self, src, step_id):
        if self._reverting:
            return
        self._answer(step_id, provisioning.VALUE_DONE if src.get_active() else None)

    def _step_chosen_cb(self, src, step_id):
        if self._reverting:
            return
        value = src.get_active_id()
        self._answer(step_id, None if value == _NO_ANSWER else value)

    def _answer(self, step_id, value):
        """Store an answer of the user. None: there is no answer any more."""
        worker = _Worker(
            _("Saving your answer..."),
            _("blueVM could not save your answer"),
            _store_answer,
            [self._uuid, step_id, value, self._build.strip() or None],
            self._answer_stored,
            step_id,
        )
        self._set_busy(worker)
        self._start_worker(worker)

    def _answer_stored(self, result_ignore):
        # Busy until the page shows what the record has now
        self._reload()

    ###########
    # Actions #
    ###########

    def _confirm(self, conf):
        """[response, checked] for a Confirmation about the chosen VM"""
        uuid = self._uuid
        response, checked = self._confirm_dialog.confirm(conf)
        if self.conn is None or not self.conn.is_active() or self._uuid != uuid:
            # The dialog runs the main loop: the VM or the connection is gone
            return [False, False]
        return [response, checked]

    def _run_action(self, worker):
        """Run a _Worker that changes the VM, as a vmmAsyncJob"""
        # A refresh that is still running would end the busy state
        self._generation += 1
        self._failed = None
        self._set_busy(worker)
        self._show_line(worker.text, busy=True)
        # The app exits when no window is left: not in the middle of a change
        vmmEngine.get_instance().increment_window_counter()
        action = _Action(worker, self._generation)
        vmmAsyncJob.simple_async_noshow(
            self._action_job,
            [action, self.conn.get_backend()],
            self,
            worker.failed,
            simplecb=False,
            errorcb=functools.partial(self._action_error_cb, action),
            finish_cb=functools.partial(self._action_done_cb, action),
        )

    @staticmethod
    def _action_job(asyncjob, action, backend):
        try:
            action.result = action.worker.func(backend, *action.worker.args)
        except provisioning.GateChanged as e:
            action.host_changed = True
            asyncjob.set_error(e.message, e.details)
            return
        except provisioning.ActionError as e:
            asyncjob.set_error(e.message, e.details)
            return
        except (provisioning.NotBlueVMError, provisioning.RecordError) as e:
            asyncjob.set_error(str(e), "")
            return
        except Exception as e:
            log.exception("An action of the blueVM Setup tab failed")
            action.refused = False
            asyncjob.set_error(str(e) or type(e).__name__, traceback.format_exc())
            return
        action.ok = True

    def _action_error_cb(self, action, error, details):
        if self.conn is None:
            # The connection was removed, and the window with it
            log.debug("An action of the blueVM Setup tab failed: %s\n%s", error, details)
            return
        if action.host_changed:
            # No error: _finish_action() asks again
            return
        if not action.refused:
            error = "%s: %s" % (action.worker.failed, error)
            # The details are a traceback
            text = _("Try again. If it fails again, Details has the text for a bug report.")
        else:
            text = _reason_text(details)
        self.err.show_err(error, details=details, text2=text or None)

    def _action_done_cb(self, action):
        """The job ended, also after an error"""
        engine = vmmEngine.get_instance()
        try:
            self._finish_action(action)
        finally:
            engine.decrement_window_counter()

    def _finish_action(self, action):
        if self.conn is None:
            # The connection was removed meanwhile
            return
        if not self.conn.is_active():
            self._show_inactive()
            return
        if action.generation != self._generation:
            # The connection was lost and came back, and the page went on
            # without this job: what keeps it busy now is something else
            self.refresh()
        elif action.host_changed:
            self._check_and_start(host_changed=True)
            return
        else:
            # Busy until the page shows the VM after the action
            self._reload()
        if action.ok:
            action.worker.done_cb(action.result)
        else:
            self._scroll_to_top()

    def _show_notices(self, notices, shown=()):
        """The notices of a result that the confirmation did not show already"""
        notices = [notice for notice in notices if notice not in shown]
        if notices:
            # Not modal: the user goes on without an answer to it
            self.err.show_info(notices[0], "\n\n".join(notices[1:]) or None, modal=False)

    def _open_console(self, uuid):
        vm = self._find_vm(uuid)
        if vm is None:
            # libvirt has the VM, but the connection did not see it yet
            self._console_wanted = uuid
            self.conn.schedule_priority_tick(pollvm=True)
            return
        self._console_wanted = None
        from ..vmwindow import vmmVMWindow

        window = vmmVMWindow.get_instance(self, vm)
        if window is None:
            # get_instance() said why
            return
        # The window may show its details page from an earlier look
        window.activate_console_page()
        window.show()

    #########
    # Start #
    #########

    def _start_clicked_cb(self, src_ignore):
        self._check_and_start()

    def _check_and_start(self, host_changed=False):
        """
        Check the VM and the host, and ask before the start. ``host_changed``:
        the user agreed to a start already, but the host changed since.
        """
        # The connection caches the host capabilities, and the host may have
        # changed since
        self.conn.invalidate_caps()
        worker = _Worker(
            _("Checking the host..."),
            _("blueVM could not check the host"),
            _check_start,
            [self._uuid],
            functools.partial(self._start_checked, host_changed),
            "setup-start",
        )
        self._set_busy(worker)
        self._start_worker(worker)

    def _start_checked(self, host_changed, found):
        check, gate = found
        self._set_idle()
        if not self.is_visible():
            # The user closed the window meanwhile: no question comes out of
            # nowhere. The page is read again when it opens.
            return
        if not gate.blocking:
            self._confirm_start(check, gate, host_changed)
            return

        self._show_blocking(gate.blocking, gate.access_problems)
        self._scroll_to_top()
        self.err.val_err(
            _("The VM cannot start yet."),
            _blocked_text(_merge_fixes(gate.blocking)),
            title=_("Start VM"),
        )
        self._start_ended()

    def _start_ended(self):
        """There is no start after all"""
        if self.conn is None:
            # A dialog runs the main loop: the connection was removed
            return
        self._restore_focus()
        self.refresh()

    def _confirm_start(self, check, gate, host_changed):
        """Ask before the start with ``gate``, a StartGate that does not block"""
        conf = provisioning.start_confirmation(check.guest, check.host_keeps, gate)
        if host_changed:
            conf.details.insert(0, provisioning.GateChanged(gate).message)
        # Read before the dialog, which runs the main loop: a connection that
        # was lost and came back shows no VM for a moment
        button = _button_name(self._loaded.view.actions[provisioning.ACTION_START])
        response, checked = self._confirm(conf)
        if response and conf.checkbox_required and not checked:
            self.err.val_err(
                _("The VM was not started."),
                _("Check the remote host first. Then click %(button)s again and tick the box.")
                % {"button": button},
                title=_("Start VM"),
            )
            response = False
        if not response:
            self._start_ended()
            return
        self._run_action(
            _Worker(
                _("Starting the VM. This can take a moment..."),
                _("blueVM could not start the VM"),
                _start_vm,
                [check.uuid, gate, checked],
                functools.partial(self._started, check.guest),
                "setup-start",
            )
        )

    def _started(self, guest, result):
        # Without events from libvirt the connection would see the running
        # VM only with its next regular poll. Of a VM that it knows, a tick
        # reads the state only together with the statistics.
        self.conn.schedule_priority_tick(pollvm=True, stats_update=True)
        self._show_notices(result.notices)
        if provisioning.has_emulated_display(guest):
            # The console opens last and has the keyboard: Windows Setup
            # waits only a few seconds for a key
            self._open_console(guest.uuid)

    #################
    # Other actions #
    #################

    def _fix_access_clicked_cb(self, src_ignore):
        uuid = self._uuid
        problems = self._access_problems
        # The question of the wizard. Here nothing asks by itself, so there is
        # no question to switch off, and no other file to choose either.
        conf = wizard.access_fix_confirmation(problems, ())
        conf.checkbox = None
        response, _checked = self._confirm(conf)
        if not response:
            return
        self._run_action(
            _Worker(
                _("Changing the folder permissions..."),
                _("blueVM could not change the folder permissions"),
                _fix_access,
                [uuid, problems],
                self._access_fixed,
                "setup-fix-access",
            )
        )

    def _access_fixed(self, result):
        if not result.errors:
            return
        folders = sorted(result.errors)
        command = ["sudo", "setfacl", "--modify", "user:%s:x" % result.user] + folders
        self.err.show_err(
            _("blueVM could not open every folder for QEMU."),
            details="\n\n".join(
                [
                    _("Run this in a terminal:"),
                    " ".join(shlex.quote(word) for word in command),
                    "\n".join("%s: %s" % (folder, result.errors[folder]) for folder in folders),
                ]
            ),
            text2=_(
                "Open Details and run the command there in a terminal. Then start the VM on this "
                "page."
            ),
        )

    def _console_clicked_cb(self, src_ignore):
        loaded = self._loaded
        if not loaded.view.console_after_start:
            response, _checked = self._confirm(provisioning.console_confirmation(loaded.guest))
            if not response:
                return
        self._open_console(loaded.uuid)

    def _force_off_clicked_cb(self, src_ignore):
        loaded = self._loaded
        response, _checked = self._confirm(provisioning.force_off_confirmation(loaded.guest))
        if not response:
            return
        self._run_action(
            _Worker(
                _("Forcing off the VM..."),
                _("blueVM could not force off the VM"),
                _force_off,
                [loaded.uuid],
                lambda result_ignore: None,
                "setup-force-off",
            )
        )

    def _finalize_clicked_cb(self, src_ignore):
        loaded = self._loaded
        conf = provisioning.finalize_confirmation(loaded.guest, loaded.view.finalization)
        response, _checked = self._confirm(conf)
        if not response:
            return
        self._run_action(
            _Worker(
                _("Changing the devices of the VM..."),
                _("blueVM could not change the devices"),
                _finalize,
                [loaded.uuid, loaded.record],
                lambda result: self._show_notices(result.notices, conf.details),
                "setup-finalize",
            )
        )

    def _restore_display_clicked_cb(self, src_ignore):
        loaded = self._loaded
        conf = provisioning.restore_display_confirmation(loaded.guest, loaded.record.setup_video)
        response, _checked = self._confirm(conf)
        if not response:
            return
        self._run_action(
            _Worker(
                _("Restoring the setup display..."),
                _("blueVM could not restore the setup display"),
                _restore_display,
                [loaded.uuid, loaded.record],
                lambda result: self._show_notices(result.notices),
                "setup-restore-display",
            )
        )

    def _reset_clicked_cb(self, src_ignore):
        loaded = self._loaded
        conf = provisioning.reset_record_confirmation(loaded.guest, loaded.record_state)
        response, _checked = self._confirm(conf)
        if not response:
            return
        self._run_action(
            _Worker(
                _("Starting a new setup record..."),
                _("blueVM could not start a new setup record"),
                _reset_record,
                [loaded.uuid],
                lambda result_ignore: None,
                "setup-reset",
            )
        )

    def _start_over_clicked_cb(self, src_ignore):
        loaded = self._loaded
        conf = provisioning.start_over_confirmation(loaded.guest, loaded.record)
        response, delete_volume = self._confirm(conf)
        if not response:
            return
        self._run_action(
            _Worker(
                _("Deleting the VM..."),
                _("blueVM could not delete the VM"),
                _start_over,
                [loaded.uuid, loaded.record, delete_volume],
                functools.partial(self._discarded, loaded.record.created_volume),
                "setup-start-over",
            )
        )

    def _discarded(self, volume, result):
        self.conn.schedule_priority_tick(pollvm=True)
        if result.volume_deleted:
            self.idle_add(_refresh_pool, self.conn, volume.pool)
        notices = list(result.notices)
        if result.may_remain:
            notices.append(
                _("This may remain on the host: %(items)s")
                % {"items": ", ".join(result.may_remain)}
            )
        if not result.access_fix_text:
            self._show_notices(notices)
            return
        opened = _(
            "QEMU can still search the folders that Fix Permissions opened. Open Details for the "
            "commands that undo this."
        )
        # The dialog of _show_notices() would cut the commands and break their lines
        self.err.show_err(
            notices[0],
            details=_paragraphs(*result.access_fix_text, *notices),
            text2=_paragraphs(*notices[1:], opened),
            dialog_type=Gtk.MessageType.INFO,
            modal=False,
        )

    ################
    # UI listeners #
    ################

    def _refresh_soon(self):
        """
        One refresh() for all signals of this moment: a connection that
        closes removes each VM first, while it is still active
        """
        if not self._refresh_scheduled:
            self._refresh_scheduled = True
            self.idle_add(self._refresh_soon_cb)

    def _refresh_soon_cb(self):
        self._refresh_scheduled = False
        if self.is_visible():
            self.refresh()
        return False

    def _vm_chosen_cb(self, src):
        uuid = src.get_active_id()
        if self._filling or uuid is None or uuid == self._uuid:
            return
        self._wanted = None
        self._uuid = uuid
        self._loaded = None
        self._failed = None
        self._follow_vm()
        self._show_vm()
        self._scroll_to_top()
        self._reload()

    def _new_clicked_cb(self, src_ignore):
        self._open_wizard_cb()

    def _host_check_clicked_cb(self, src_ignore):
        from .window import vmmBlueVM

        vmmBlueVM.show_instance(self, self.conn, page="hostcheck")

    def _vm_state_changed_cb(self, vm_ignore):
        self._refresh_soon()

    def _vm_added_cb(self, conn_ignore, vm):
        if vm.get_uuid() == self._console_wanted:
            self._open_console(vm.get_uuid())
        self._refresh_soon()

    def _vm_removed_cb(self, conn_ignore, vm_ignore):
        self._refresh_soon()

    def _conn_state_changed_cb(self, conn_ignore):
        active = self.conn.is_active()
        was_active = self._conn_was_active
        self._conn_was_active = active
        if not active:
            self._show_inactive()
        elif not was_active:
            self._refresh_soon()
