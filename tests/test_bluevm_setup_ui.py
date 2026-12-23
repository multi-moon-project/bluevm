# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of the Setup tab (virtManager/bluevm/setup.py and ui/bluevm-setup.ui;
Phase 3, slice W5) that need no display: the .ui file, the list of VMs, the
checklist and its answers, Start, the other actions with their
confirmations, and the signals of libvirt.

The page class is the real one on the stand-ins of tests/bluevm_gtkstub.py.
A _Session is one use of the page: it clicks and reads only what the user
can use and see. Behind the page is a _Host: the VMs of a libvirt
test-driver connection, which the page reads with the real functions of
virtinst.bluevm.provisioning. The functions that start or change a VM are
stubs, which only write down the change for the page to read back.

Without the GTK 3 typelibs tests/conftest.py collects no test from this
file, without a skip.
"""

# pylint: disable=protected-access
# The page class of the tests gets the methods of the real class at runtime
# (on_fake_base()), and the stand-ins those of the real GTK classes: pylint
# sees neither.
# pylint: disable=no-member
# An empty list is compared with [] on purpose: "not x" also passes for None.
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import dataclasses
import datetime
import logging
import os
import re
import time
import types
import xml.etree.ElementTree as ET

import libvirt
import pytest

from tests import bluevm_gtkstub as gtkstub
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_testutil import (
    EXISTING_DISK,
    STATIC_UUIDS,
    VARIANT_MAIN,
    VARIANT_REMOTE,
    WINDOWS_ISO,
    FakeHostTree,
    forbid_real_access,
    libvirt_error,
    reference_options,
    wizard_conn,
)
from virtinst.bluevm import provisioning, wizard
from virtinst.bluevm.hostcheck import (
    STATUS_ERROR,
    STATUS_INFO,
    STATUS_OK,
    STATUS_WARNING,
    CheckResult,
)
from virtinst.bluevm.profile import build_guest, parse_guest
from virtinst.bluevm.provisioning import (
    ACTION_FINALIZE,
    ACTION_START,
    KIND_ACTION,
    KIND_CONFIRM,
    KIND_REPORT,
    KIND_RESULT,
    PROVISIONING_PREFIX,
    PROVISIONING_XMLNS,
    REPORT_ON,
    RESULT_PASS,
    STAGE_DISPLAY,
    STAGE_DONE,
    STAGE_DRIVERS,
    STAGE_FINALIZE,
    STAGE_INSTALL,
    STAGE_SECURITY,
    STAGE_TESTING,
    STAGES,
    STEP_FINALIZE,
    STEP_START_INSTALL,
    VALUE_DONE,
    AccessFix,
    ActionError,
    CreatedVolume,
    DiscardResult,
    FinalizationResult,
    GateChanged,
    GateItem,
    LastError,
    NotBlueVMError,
    RecordError,
    RestoreResult,
    SetupVM,
    StartGate,
    StartResult,
)

(
    GObject,
    Gtk,
    Pango,
    vmmerror,
    uihostcheck,
    uimenu,
    uisetup,
    uiwindow,
    uiwizard,
) = gtkstub.import_ui_modules(
    "gi.repository.GObject",
    "gi.repository.Gtk",
    "gi.repository.Pango",
    "virtManager.error",
    "virtManager.bluevm.hostcheck",
    "virtManager.bluevm.menu",
    "virtManager.bluevm.setup",
    "virtManager.bluevm.window",
    "virtManager.bluevm.wizard",
)

_children = gtkstub.children
_last = gtkstub.last
_rec = gtkstub.rec
_state = gtkstub.state
_visible = gtkstub.visible

UIFILE = os.path.join(gtkstub.UIDIR, "bluevm-setup.ui")
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-22T10:00:00Z"
# The UUIDs of the VMs that the tests define
VM_A = "b1e0a000-0000-4000-8000-0000000000a1"
VM_B = "b1e0a000-0000-4000-8000-0000000000b2"
VM_C = "b1e0a000-0000-4000-8000-0000000000c3"
GPU = "0000:01:00.0"
GPU_AUDIO = "0000:01:00.1"
LOG_FILE = "~/.cache/virt-manager/virt-manager.log"

IDLE_LINE = (False, None, "")
READING_LINE = (True, None, "Reading the blueVM VMs of this connection...")
SAVING_LINE = (True, None, "Saving your answer...")
CHECKING_LINE = (True, None, "Checking the host...")
STARTING_LINE = (True, None, "Starting the VM. This can take a moment...")
RUNNING = libvirt.VIR_DOMAIN_RUNNING
SHUTOFF = libvirt.VIR_DOMAIN_SHUTOFF

_ACTIONS = {
    "setup-start": "Start",
    "setup-console": "Open Console",
    "setup-force-off": "Force Off",
    "setup-finalize": "Finalize",
    "setup-restore-display": "Restore Setup Display",
    "setup-reset": "Reset Setup Record",
    "setup-start-over": "Start Over",
}
# The widgets of the page (section 5.8 of docs/rancangan/FASE3-WIZARD.md),
# and what W5 added to them
_WIDGETS = {
    "setup-top-box": Gtk.Box,
    "setup-vm-combo": Gtk.ComboBoxText,
    "setup-new": Gtk.Button,
    "setup-empty": Gtk.Label,
    "setup-banner": Gtk.Box,
    "setup-banner-icon": Gtk.Image,
    "setup-banner-text": Gtk.Label,
    "setup-state": Gtk.Label,
    "setup-error": Gtk.Label,
    "setup-blocking": Gtk.ListBox,
    "setup-fix-access": Gtk.Button,
    "setup-host-check": Gtk.Button,
    "setup-stages": Gtk.ListBox,
    "setup-steps-title": Gtk.Label,
    "setup-steps-note": Gtk.Label,
    "setup-steps": Gtk.Box,
    "setup-display-hint": Gtk.Label,
    "setup-result": Gtk.Label,
    "setup-access-fixes": Gtk.Expander,
    "setup-access-fixes-text": Gtk.Label,
    "setup-spinner": Gtk.Spinner,
    "setup-busy-icon": Gtk.Image,
    "setup-busy": Gtk.Label,
    "setup-retry": Gtk.Button,
    "setup-actions": Gtk.ButtonBox,
}
_WIDGETS.update(dict.fromkeys(_ACTIONS, Gtk.Button))

_ANSWERS = {
    KIND_ACTION: VALUE_DONE,
    KIND_CONFIRM: VALUE_DONE,
    KIND_REPORT: REPORT_ON,
    KIND_RESULT: RESULT_PASS,
}


@pytest.fixture(autouse=True)
def _forbid_real_access_fixture(monkeypatch):
    """T-09: no test reaches upstream's real path access check or fix"""
    forbid_real_access(monkeypatch)


#######################
# The host and the UI #
#######################

_FakeSetup = gtkstub.on_fake_base(uisetup.vmmBlueVMSetup)

# The real functions of the worker registry by "module.name"
_REAL = {
    "%s.%s" % (module.__name__.rsplit(".", 1)[-1], name): func
    for (module, name), func in gtkstub.REAL_WORKERS.items()
}


class _Host:
    """
    What is behind the page: the blueVM VMs that the test defines on a fresh
    test-driver connection, and the functions of the worker registry. Those
    that change a VM are stubs, which write the result of the real function
    to the test connection. Tests change:

    results: the Host Check results
    items: the GateItems of the start gate
    tree: a FakeHostTree, for the real start gate instead of ``items``
    closed: with a ``tree``, {path: the folders that QEMU cannot search}
    denied: {folder: the error when blueVM opens it for QEMU}
    fail: {function name: [the exceptions of its next calls]}
    notices: the notices of the next actions
    may_remain: what a deleted VM leaves on the host
    """

    def __init__(self, variant=VARIANT_MAIN):
        self.conn = wizard_conn(variant)
        self.uuids = []
        self.results = []
        self.items = []
        self.tree = None
        self.closed = {}
        self.denied = {}
        self.fail = {}
        self.notices = []
        self.may_remain = []
        # The start gates that the page got
        self.gates = []

    # The VMs

    def dom(self, uuid):
        return self.conn.lookupByUUIDString(uuid)

    def guest(self, uuid):
        return parse_guest(self.conn, self.dom(uuid).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))

    def record(self, uuid):
        return provisioning.read_record_state(self.conn, self.dom(uuid))[0]

    def plant(self, uuid, record):
        """Store ``record``, or a text that is no record, without a check"""
        text = record if isinstance(record, str) else provisioning.record_to_xml(record)
        self.dom(uuid).setMetadata(
            libvirt.VIR_DOMAIN_METADATA_ELEMENT,
            text,
            PROVISIONING_PREFIX,
            PROVISIONING_XMLNS,
            libvirt.VIR_DOMAIN_AFFECT_CONFIG,
        )

    def define(
        self, name, uuid, stage=STAGE_INSTALL, looking_glass=True, edit=(None, None), **changes
    ):
        """
        Define a VM whose setup reached ``stage``: each step before it is
        answered. ``edit`` is (old, new) for the text of its XML, and
        ``changes`` are fields of its record.
        """
        options = reference_options(looking_glass, name=name)
        guest = build_guest(self.conn, options)
        guest.uuid = uuid
        record = provisioning.new_record(guest, options, now=NOW)
        stages = list(STAGES) + [STAGE_DONE]
        for definition in provisioning.step_definitions(provisioning.display_mode(guest)):
            if stages.index(definition.stage) < stages.index(stage):
                record = record.with_step(definition.step_id, _ANSWERS[definition.kind], NOW)
        if stages.index(stage) > stages.index(STAGE_FINALIZE):
            provisioning.apply_plan(guest, provisioning.plan_finalization(guest, record))
        xml = guest.get_xml()
        old, new = edit
        if old:
            assert old in xml
            xml = xml.replace(old, new)
        self.conn.defineXML(xml)
        self.uuids.append(uuid)
        self.plant(uuid, dataclasses.replace(record, **changes))
        return self

    def answer(self, uuid, step_id, value, **kwargs):
        """Another client answers a step"""
        self.plant(uuid, self.record(uuid).with_step(step_id, value, **kwargs))

    def show_static(self, *names):
        """The page gets these VMs of the fixture too"""
        self.uuids += [STATIC_UUIDS[name] for name in names]
        return self

    # The functions of the workers

    def functions(self):
        """The functions for install_recorders(): the page never calls the others"""
        funcs = {
            "hostcheck.run_host_checks": lambda conn: list(self.results),
            "provisioning.list_setup_vms": self._list_setup_vms,
            "provisioning.evaluate_start_gate": self._evaluate_start_gate,
            "provisioning.read_record": _REAL["provisioning.read_record"],
            "provisioning.update_record": self._update_record,
            "provisioning.start_vm": self._start_vm,
            "provisioning.force_off": lambda conn, dom, record: dom.destroy(),
            "provisioning.apply_finalization": self._apply_finalization,
            "provisioning.restore_setup_display": self._restore_setup_display,
            "provisioning.discard_vm": self._discard_vm,
            "provisioning.reset_record": self._reset_record,
            "wizard.fix_access": self._fix_access,
        }
        return {name: self._failing(name.split(".")[1], func) for name, func in funcs.items()}

    def _failing(self, name, func):
        def call(*args, **kwargs):
            if self.fail.get(name):
                raise self.fail[name].pop(0)
            return func(*args, **kwargs)

        return call

    def _list_setup_vms(self, conn):
        # Without the other VMs of the fixture
        found = _REAL["provisioning.list_setup_vms"](conn)
        return [vm for vm in found if vm.uuid in self.uuids]

    def _evaluate_start_gate(self, conn, dom, guest, record, results):
        if self.tree is not None:
            gate = _REAL["provisioning.evaluate_start_gate"](
                conn,
                dom,
                guest,
                record,
                results,
                hostfs=self.tree.hostfs,
                checker=self._check_access,
            )
        else:
            state = GateItem("start-vm-state", STATUS_OK, "VM state", "The VM is shut off.")
            gate = StartGate([state] + self.items, needs_ack=conn.is_remote())
        self.gates.append(gate)
        return gate

    def _check_access(self, _conn, path):
        """In place of DeviceDisk.check_path_search"""
        return types.SimpleNamespace(user="qemu", uid=107, fixlist=self.closed.get(path, []))

    def _fix_access(self, problems):
        def open_folders(folders, user):
            assert user == "qemu"
            errors = {folder: self.denied[folder] for folder in folders if folder in self.denied}
            for path, closed in self.closed.items():
                self.closed[path] = [
                    folder for folder in closed if folder in errors or folder not in folders
                ]
            return errors

        return _REAL["wizard.fix_access"](problems, fixer=open_folders)

    def _update_record(self, conn, dom, change):
        assert conn is self.conn
        record = change(self.record(dom.UUIDString()))
        self.plant(dom.UUIDString(), record)
        return record

    def _start_vm(self, conn, dom, record, shown_gate_ignore, *, acknowledged):
        assert acknowledged or not conn.is_remote()
        dom.create()
        self.plant(record.uuid, record.with_step(STEP_START_INSTALL, VALUE_DONE).without_error())
        return StartResult(record, list(self.notices), False)

    def _apply_finalization(self, conn, dom, record):
        guest = self.guest(record.uuid)
        provisioning.apply_plan(guest, provisioning.plan_finalization(guest, record))
        conn.defineXML(guest.get_xml())
        self.plant(dom.UUIDString(), record.with_step(STEP_FINALIZE, VALUE_DONE))
        return FinalizationResult(True, list(self.notices))

    def _restore_setup_display(self, conn, dom, record):
        guest = self.guest(record.uuid)
        guest.devices.video[0].model = record.setup_video
        conn.defineXML(guest.get_xml())
        self.plant(dom.UUIDString(), record.without_step(STEP_FINALIZE))
        return RestoreResult(record.setup_video, list(self.notices))

    def _discard_vm(self, conn, dom, record, *, delete_volume):
        assert conn is self.conn
        notices = ["The VM '%s' was deleted." % dom.name()] + self.notices
        dom.undefine()
        fixes = provisioning.access_fix_lines(record)
        return DiscardResult(True, "full", list(self.may_remain), delete_volume, notices, fixes)

    def _reset_record(self, conn, dom):
        assert conn is self.conn
        guest = self.guest(dom.UUIDString())
        self.plant(guest.uuid, provisioning.adopt_record(guest, NOW))


class _Dialogs:
    """
    The confirmations that the page showed (``shown``), and the answers of
    the user to the next ones: (OK, tick the check button). ``meanwhile`` is
    what happens while a dialog is open. Like _Dialogs of
    test_bluevm_wizard_ui.py, for the same dialog class.
    """

    def __init__(self):
        self.shown = []
        self.answers = []
        self.meanwhile = None

    def run(self, dialog, *args, **kwargs):
        """In place of vmmErrorDialog._simple_dialog()"""
        real = vmmerror.vmmErrorDialog._simple_dialog
        call = gtkstub.bind(real, dialog, *args, **kwargs).arguments
        assert not call["text2"]
        scroll, *checks = _children(call["widget"])
        ((label,),) = [_children(viewport) for viewport in _children(scroll)]
        self.shown.append(
            types.SimpleNamespace(
                kind=(call["dialog_type"], call["buttons"]),
                parent=dialog.get_parent(),
                text=call["text1"],
                details=label.get_text(),
                checkbox=_rec(checks[0]).args[0] if checks else None,
            )
        )
        if not self.answers:
            pytest.fail("Unexpected confirmation: %s" % call["text1"])
        response, tick = self.answers.pop(0)
        if tick:
            checks[0].clicked()
        if self.meanwhile:
            self.meanwhile()
        return response


class _Session:
    """
    One use of the page ``tab`` in a window, for a _Host: what the user does
    and sees, and what the page did. A method that clicks or answers refuses
    a widget that the user cannot use, and one that reads gives nothing for
    a widget that the user does not see.
    """

    def __init__(self, monkeypatch, host, conn_state="active"):
        self.host = host
        self.conn = gtkstub.FakeConn(conn_state)
        _rec(self.conn).backend = host.conn
        # The vmmDomains by UUID
        self.vms = {}
        for uuid in host.uuids:
            self.add_vm(uuid, emit=False)
        # How often the wizard was opened, and the other pages of the window
        self.wizards = 0
        self.pages = []
        self.dialogs = _Dialogs()
        self.engine = gtkstub.FakeEngine(windows=1)

        monkeypatch.setattr(uisetup, "vmmGObjectUI", gtkstub.FakeGObjectUI)
        for module in (uihostcheck, uisetup, uiwizard):
            monkeypatch.setattr(module, "Gtk", gtkstub.FakeGtk())
        monkeypatch.setattr(uisetup.vmmEngine, "_instance", self.engine)
        # vmmBlueVMConfirm may choose the first focus when its texts show,
        # which no stand-in does
        monkeypatch.setitem(gtkstub._UNMODELLED_SIGNALS, (Gtk.Box, "map"), False)
        monkeypatch.setattr(
            uiwizard.vmmBlueVMConfirm,
            "_simple_dialog",
            lambda dialog, *args, **kwargs: self.dialogs.run(dialog, *args, **kwargs),
        )
        monkeypatch.setattr(uiwindow, "vmmBlueVM", self._bluevm_window_class())
        self.recorders = gtkstub.install_recorders(monkeypatch, host.functions())
        gtkstub.install_config(monkeypatch)
        self.jobs = gtkstub.install_async_jobs(monkeypatch, uisetup)
        self.vmwindow = gtkstub.install_vmwindow(monkeypatch)

        self.topwin = gtkstub.FakeGtk().Window()
        self.tab = _FakeSetup(self.conn, self.topwin, self._open_wizard)
        self.topwin.add(self.tab.top_box)

    def _bluevm_window_class(self):
        real = uiwindow.vmmBlueVM.show_instance

        def show_instance(*args, **kwargs):
            self.pages.append(gtkstub.bind(real, *args, **kwargs).arguments)

        return types.SimpleNamespace(show_instance=show_instance)

    def _open_wizard(self):
        self.wizards += 1

    # What the user sees

    def widget(self, name):
        return self.tab.widget(name)

    def sees(self, name):
        return _is_drawn(self.widget(name))

    def can_use(self, name):
        return _can_use(self.widget(name))

    def text(self, name):
        """The text of a label, None while the user does not see it"""
        label = self.widget(name)
        return label.get_text() if _is_drawn(label) else None

    def rows(self, name):
        """What the rows of a list say, [] while the user does not see the list"""
        listbox = self.widget(name)
        return [_row_text(row) for row in _children(listbox)] if _is_drawn(listbox) else []

    def line(self):
        """The line above the buttons: (busy, the name of the icon or None, the text)"""
        spinner = self.widget("setup-spinner")
        # The spinner turns while it is shown
        assert _state(spinner, "active") == _visible(spinner)
        icon = self.widget("setup-busy-icon")
        icon_name = _last(icon, "set_from_icon_name")[0] if _visible(icon) else None
        return _visible(spinner), icon_name, self.text("setup-busy")

    def vm(self):
        """The UUID of the VM in the list of VMs"""
        return self.widget("setup-vm-combo").get_active_id()

    def vm_names(self):
        return [text for _uuid, text in _rec(self.widget("setup-vm-combo")).rows]

    def stages(self):
        """The state of each stage in the checklist"""
        return [text.split(": ")[1] for _name, text in self.rows("setup-stages")]

    def stage(self):
        """The stage whose steps show"""
        listbox = self.widget("setup-stages")
        return STAGES[_children(listbox).index(_rec(listbox).selected)]

    def _step_boxes(self):
        """{step id: (its box, the widget with its accessible name)}"""
        found = {}
        for box in _children(self.widget("setup-steps")):
            for widget in _walk(box):
                name = _accessible_name(widget) or ""
                if name.startswith("setup-step-") and _is_drawn(widget):
                    found[name[len("setup-step-") :]] = (box, widget)
        return found

    def steps(self):
        """The ids of the steps on display"""
        return list(self._step_boxes())

    def step(self, step_id):
        """The widget of a step: a check button, a combo box, or the label of an action"""
        return self._step_boxes()[step_id][1]

    def step_texts(self, step_id):
        """The texts of a step, from top to bottom"""
        box = self._step_boxes()[step_id][0]
        return [
            widget.get_text()
            for widget in _walk(box)
            if issubclass(_rec(widget).cls, Gtk.Label) and _is_drawn(widget)
        ]

    def answer(self, step_id):
        """What a step shows: whether it is ticked, or the text of its answer"""
        widget = self.step(step_id)
        if issubclass(_rec(widget).cls, Gtk.ComboBox):
            return widget.get_active_text()
        return widget.get_active()

    def can_answer(self):
        """The ids of the steps on display that the user can answer now"""
        return [
            step_id
            for step_id in self.steps()
            if not issubclass(_rec(self.step(step_id)).cls, Gtk.Label)
            and _can_use(self.step(step_id))
        ]

    def buttons(self):
        """The buttons of the actions on display: {id: (label, can be clicked, tooltip)}"""
        return {
            name: (
                _button_label(self.widget(name)),
                self.can_use(name),
                _last(self.widget(name), "set_tooltip_text")[0],
            )
            for name in _ACTIONS
            if self.sees(name)
        }

    def focus(self):
        """The id or the accessible name of the widget with the focus, or None"""
        widget = _rec(self.topwin).focus
        return None if widget is None else _rec(widget).ui_id or _accessible_name(widget)

    def errors(self):
        """The calls of the error dialogs of the page (gtkstub.FakeErr)"""
        return _rec(self.tab.err).calls

    def consoles(self):
        """The calls of the VM windows (gtkstub.FakeVMWindow): (method, VM name)"""
        return [(call[0], call[-1].get_name()) for call in _rec(self.vmwindow).calls]

    def calls(self, name):
        """The calls of a function of the worker registry"""
        modules = {"run_host_checks": "hostcheck", "fix_access": "wizard"}
        return self.recorders["%s.%s" % (modules.get(name, "provisioning"), name)].calls

    # What the user does

    def click(self, name):
        assert self.can_use(name), "The user cannot click %s" % name
        self.widget(name).clicked()

    def choose_vm(self, uuid):
        assert self.can_use("setup-vm-combo")
        assert self.widget("setup-vm-combo").set_active_id(uuid)

    def choose_stage(self, stage):
        listbox = self.widget("setup-stages")
        assert _can_use(listbox)
        listbox.select_row(_children(listbox)[STAGES.index(stage)])

    def tick(self, step_id):
        """Click the check button of a step"""
        assert _can_use(self.step(step_id)), "The user cannot click %s" % step_id
        self.step(step_id).clicked()

    def report(self, step_id, value):
        """Choose an answer of a report or a result"""
        assert _can_use(self.step(step_id)), "The user cannot open %s" % step_id
        assert self.step(step_id).set_active_id(value)

    def act(self, name, response=True, tick=False):
        """Click the button of an action and answer its confirmation"""
        self.dialogs.answers = [(response, tick)]
        self.click(name)

    # What happens then

    def work(self):
        """The oldest worker ends, and the main loop gets its result"""
        gtkstub.run_thread(self.tab)
        gtkstub.run_idle(self.tab)

    def settle(self):
        """Every job, worker and idle callback ends"""
        for _round in range(20):
            if self.jobs:
                gtkstub.run_job(self.jobs)
            elif self.tab._threads:
                gtkstub.run_thread(self.tab)
            elif not self.tab._idles:
                return self
            gtkstub.run_idle(self.tab)
        raise AssertionError("The page does not come to rest")

    def show(self):
        """The window shows the page"""
        self.topwin.show()
        self.tab.refresh()
        return self

    def open(self):
        """Show the page, and wait until it shows the setup"""
        return self.show().settle()

    # What libvirt does

    def add_vm(self, uuid, emit=True):
        """The connection sees a VM of the host"""
        dom = self.host.dom(uuid)
        state = RUNNING if dom.isActive() else SHUTOFF
        self.vms[uuid] = gtkstub.FakeDomain(self.conn, dom.name(), uuid, state)
        if emit:
            gtkstub.add_vm(self.conn, self.vms[uuid])
        else:
            _rec(self.conn).vms.append(self.vms[uuid])

    def remove_vm(self, uuid):
        """The connection sees that a VM is gone"""
        gtkstub.remove_vm(self.conn, self.vms.pop(uuid))

    def set_state(self, uuid, active):
        """The VM starts or stops, and the connection sees it"""
        dom = self.host.dom(uuid)
        if active and not dom.isActive():
            dom.create()
        elif not active and dom.isActive():
            dom.destroy()
        gtkstub.set_domain_state(self.vms[uuid], RUNNING if active else SHUTOFF)

    def set_conn_state(self, conn_state):
        _rec(self.conn).state = conn_state
        self.conn.emit("state-changed")


@pytest.fixture(name="make")
def _make_fixture(monkeypatch):
    """make(host, conn_state): the _Session of a new page for a _Host"""

    def make(host, conn_state="active"):
        return _Session(monkeypatch, host, conn_state)

    return make


###########
# Helpers #
###########


def _is_drawn(widget):
    """Whether the user sees ``widget``: it and its containers show"""
    while widget is not None:
        if not _visible(widget):
            return False
        parent = _rec(widget).parent
        if parent is not None and issubclass(_rec(parent).cls, Gtk.Expander):
            if _rec(parent).label_widget is not widget and not parent.get_expanded():
                return False
        widget = parent
    return True


def _can_use(widget):
    """Whether the mouse and the keyboard reach ``widget``"""
    if not _is_drawn(widget):
        return False
    while widget is not None:
        if not _state(widget, "sensitive"):
            return False
        widget = _rec(widget).parent
    return True


def _walk(widget):
    """``widget`` and everything in it, from top to bottom"""
    yield widget
    for child in _children(widget):
        yield from _walk(child)


def _button_label(button):
    """The label that the code gave ``button``, else the one of the .ui file"""
    record = _rec(button)
    return record.last.get("set_label", (record.ui_properties.get("label"),))[0]


def _accessible_name(widget):
    """The accessible name that the code gave ``widget``, or None"""
    accessible = _rec(widget).accessible
    return _rec(accessible).last.get("set_name", (None,))[0] if accessible is not None else None


def _row_text(row):
    """What a screen reader says about a row: (name, description)"""
    accessible = _rec(row).accessible
    return _last(accessible, "set_name")[0], _last(accessible, "set_description")[0]


def _item(status=STATUS_ERROR, check_id="start-network:default", **fields):
    """A GateItem of the start gate"""
    values = {"title": "Network 'default'", "detail": "It is not active."}
    values.update(fields)
    return GateItem(check_id, status, **values)


def _driver_item(address, driver="nouveau"):
    """The GateItem of a GPU function that a host driver uses"""
    return _item(
        check_id="start-gpu-driver:%s" % address,
        title="GPU function %s" % address,
        detail="The host driver %s uses %s." % (driver, address),
        advice="Bind the GPU to vfio-pci instead of %s." % driver,
        driver=driver,
    )


def _two_vms():
    """A _Host with a new VM and one whose Windows is installed"""
    host = _Host()
    host.define("win11-a", VM_A)
    host.define("win11-b", VM_B, STAGE_DRIVERS)
    return host


def _one_vm(stage=STAGE_INSTALL, variant=VARIANT_MAIN, **kwargs):
    return _Host(variant).define("win11-a", VM_A, stage, **kwargs)


def _on_ready_host(host, tmp_path):
    """``host`` with the real start gate on a host where nothing keeps the VM from starting"""
    host.tree = FakeHostTree(tmp_path / "host", free_pages=12288)
    host.tree.fixture_device(GPU, "vfio-pci", "0")
    host.tree.fixture_device(GPU_AUDIO, "vfio-pci")
    return host


def _with_closed_folders(host, tmp_path):
    """(``host`` on that host, where QEMU cannot open the first two files; the two paths)"""
    _on_ready_host(host, tmp_path)
    disk, iso, drivers = [disk.get_source_path() for disk in host.guest(VM_A).devices.disk]
    for path in (disk, iso, drivers):
        host.tree.write(path)
    host.closed = {disk: ["/home/user", "/home/user/VMs"], iso: ["/home/user"]}
    return host, (disk, iso)


################
# The .ui file #
################


def _ui_objects():
    """The objects of bluevm-setup.ui that have an id: {id: element}"""
    root = ET.parse(UIFILE).getroot()
    return {element.get("id"): element for element in root.iter("object") if element.get("id")}


def _ui_property(element, name):
    """The <property> element ``name`` of an object of the .ui file, or None"""
    for prop in element.findall("property"):
        if prop.get("name") == name:
            return prop
    return None


def _ui_text(element, name):
    prop = _ui_property(element, name)
    return prop.text if prop is not None else None


def test_bluevm_setup_ui_widgets():
    """bluevm-setup.ui has the widgets of the design"""
    builder = gtkstub.FakeBuilder("bluevm-setup.ui")
    classes = {name: _rec(builder.get_object(name)).cls for name in _WIDGETS}
    assert classes == _WIDGETS
    # The buttons keep their order, and Start Over is apart from the others
    buttons = [_rec(button).ui_id for button in _children(builder.get_object("setup-actions"))]
    assert buttons == list(_ACTIONS)
    assert _rec(builder.get_object("setup-top-box")).parent is None


def test_bluevm_setup_ui_accessible_names():
    """
    Each widget that takes input, holds rows or shows a text or an icon of
    this page has its id as its accessible name, which is not translated
    """
    classes = (Gtk.Button, Gtk.ComboBox, Gtk.Expander, Gtk.Image, Gtk.ListBox, Gtk.Spinner)
    objects = _ui_objects()
    names = {
        name
        for name, element in objects.items()
        if issubclass(gtkstub.ui_class(element.get("class")), classes)
    }
    names.update(name for name, cls in _WIDGETS.items() if cls is Gtk.Label)
    assert len(names) == 29
    wrong = []
    for name in sorted(names):
        accessible = objects[name].find("child[@internal-child='accessible']/object")
        prop = (
            None if accessible is None else _ui_property(accessible, "AtkObject::accessible-name")
        )
        if prop is None or prop.text != name or prop.get("translatable"):
            wrong.append(name)
    assert wrong == []


def test_bluevm_setup_ui_file_texts():
    """
    Every text of the .ui file is translatable and has no URL, about which
    xgettext warns. No class and no property is deprecated in GTK 3, and
    every long text wraps.
    """
    deprecated_class = re.compile(
        r"Gtk(Alignment|Arrow|Misc|Table|HandleBox|ImageMenuItem|StatusIcon"
        r"|[HV](Box|ButtonBox|Paned|Scale|Scrollbar|Separator))$"
    )
    not_translatable = []
    deprecated = []
    not_wrapped = []
    for name, element in _ui_objects().items():
        cls = gtkstub.ui_class(element.get("class"))
        if deprecated_class.match(element.get("class")):
            deprecated.append(name)
        for prop in element.findall("property"):
            prop_name = prop.get("name").rsplit("::", 1)[-1]
            if gtkstub.property_specs(cls)[prop_name].flags & GObject.ParamFlags.DEPRECATED:
                deprecated.append("%s: %s" % (name, prop_name))
            if prop_name in ("label", "title", "tooltip-text", "placeholder-text") and prop.text:
                if prop.get("translatable") != "yes" or "://" in prop.text:
                    not_translatable.append(name)
        if issubclass(cls, Gtk.Label) and _ui_text(element, "wrap") != "True":
            not_wrapped.append(name)
    assert not_translatable == []
    assert deprecated == []
    assert not_wrapped == ["setup-vm-label", "setup-access-fixes-label"]


def test_bluevm_setup_ui_mnemonics(make):
    """
    The keyboard reaches the widgets of the .ui file with Alt and a letter.
    No letter stands for two of them, or for a tab or the menu of the window.
    """
    objects = _ui_objects()
    window = ET.parse(os.path.join(gtkstub.UIDIR, "bluevm-window.ui")).getroot()
    objects.update({e.get("id"): e for e in window.iter("object") if e.get("id")})
    letters = {}
    # The items of an open menu have letters of their own
    menus = [element for element in objects.values() if element.get("class") == "GtkMenu"]
    in_menu = {item.get("id") for menu in menus for item in menu.iter("object")}
    for name, element in objects.items():
        if _ui_text(element, "use-underline") == "True" and name not in in_menu:
            letter = re.search(r"_(\w)", _ui_text(element, "label")).group(1).lower()
            letters.setdefault(letter, []).append(_ui_text(element, "mnemonic-widget") or name)
    assert {letter: names[0] for letter, names in letters.items()} == {
        "v": "setup-vm-combo",
        "n": "setup-new",
        "p": "setup-fix-access",
        "o": "setup-host-check",
        "t": "setup-retry",
        "h": "hostcheck-tab-label",
        "s": "setup-tab-label",
        "f": "bluevm-menu-file",
        "c": "bluevm-close",
    }
    assert [names for names in letters.values() if len(names) > 1] == []

    # The entry for the version of Windows has a letter too
    ui = make(_one_vm(STAGE_SECURITY)).open()
    (label,) = [
        widget
        for widget in _walk(ui.widget("setup-steps"))
        if issubclass(_rec(widget).cls, Gtk.Label) and _state(widget, "use-underline")
    ]
    assert _state(label, "label") == "Windows version and _build:"
    assert _accessible_name(_last(label, "set_mnemonic_widget")[0]) == "setup-build"


############
# The page #
############


def test_bluevm_setup_ui_handlers(make):
    """The page connects every handler that bluevm-setup.ui names, and only those"""
    builder = _rec(make(_one_vm()).tab.builder)
    named = {handler for _obj, _signal, handler in builder.ui_signals}
    assert builder.filename == "bluevm-setup.ui"
    assert set(builder.handlers) == named
    assert [name for name in named if not name.startswith("on_bluevm_setup_")] == []


def test_bluevm_setup_ui_open(make):
    """
    A new page reads nothing. When it shows, a worker reads the VMs, and the
    page says so; then it shows the setup of a VM.
    """
    ui = make(_one_vm())
    assert ui.tab._threads == []
    ui.topwin.show()
    for name in ("setup-empty", "setup-scroll"):
        assert not ui.sees(name), name
    assert ui.buttons() == {}

    ui.show()
    assert ui.line() == READING_LINE
    assert not ui.sees("setup-empty")
    assert not ui.can_use("setup-vm-combo")
    # The wizard can open all the same
    assert ui.can_use("setup-new")
    ui.work()
    assert ui.line() == IDLE_LINE
    assert ui.sees("setup-scroll")
    assert not ui.sees("setup-empty")
    assert ui.vm() == VM_A
    assert ui.text("setup-state") == "Install Windows. The VM is shut off."
    # The functions of the model got the libvirt connection
    for name in ("run_host_checks", "list_setup_vms", "evaluate_start_gate"):
        assert [call["conn"] for call in ui.calls(name)] == [ui.host.conn], name

    # Shown again: the page reads the VM again, and keeps what it shows
    ui.show()
    assert ui.line() == IDLE_LINE
    assert ui.sees("setup-scroll")
    assert ui.can_use("setup-start")
    ui.settle()
    assert len(ui.calls("list_setup_vms")) == 2


@pytest.mark.parametrize("state", ["disconnected", "connecting"])
def test_bluevm_setup_ui_inactive(make, state):
    """
    Without an active connection the page says why it shows no VM. It reads
    them when the connection becomes active.
    """
    ui = make(_one_vm(), state).open()
    texts = {
        "disconnected": (
            "The connection is not active. Connect it in the main window to continue the setup, "
            "and enter the password within 30 seconds when a window asks for it."
        ),
        "connecting": "Connecting... The setup shows when the connection is active.",
    }
    assert ui.line() == (False, "dialog-information", texts[state])
    icon = _rec(ui.widget("setup-busy-icon")).accessible
    assert _last(icon, "set_name") == ("Information",)
    for name in ("setup-empty", "setup-scroll", "setup-retry"):
        assert not ui.sees(name), name
    assert not ui.can_use("setup-new")
    assert not ui.can_use("setup-vm-combo")
    assert ui.calls("list_setup_vms") == []

    ui.set_conn_state("active")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.vm() == VM_A
    assert ui.can_use("setup-new")
    # A second signal for the same state changes nothing
    ui.set_conn_state("active")
    assert ui.settle().calls("list_setup_vms")[1:] == []


def test_bluevm_setup_ui_connection_closes(make):
    """
    The connection closes: nothing of the VM stays on the page, and the
    result of a worker that still ran does not come back
    """
    ui = make(_two_vms()).open()
    ui.show()
    ui.set_conn_state("disconnected")
    assert not ui.sees("setup-scroll")
    assert ui.buttons() == {}
    assert ui.line()[2].startswith("The connection is not active.")
    ui.settle()
    assert not ui.sees("setup-scroll")
    assert ui.line()[2].startswith("The connection is not active.")
    assert _rec(ui.vms[VM_A]).handlers == []

    ui.set_conn_state("active")
    ui.settle()
    assert ui.vm() == VM_A
    assert ui.can_use("setup-start")


def test_bluevm_setup_ui_cleanup(make):
    """
    The page goes away while a worker runs: it keeps no handler at the
    connection and the VM, and drops the result
    """
    ui = make(_one_vm()).open()
    ui.show()
    ui.tab.cleanup()
    assert _rec(ui.conn).handlers == []
    assert _rec(ui.vms[VM_A]).handlers == []
    gtkstub.run_thread(ui.tab)
    gtkstub.run_idle(ui.tab)
    assert ui.tab.conn is None


def test_bluevm_setup_ui_load_fails(make):
    """
    The VMs cannot be read: the page says so, with the error, and Try Again
    reads them. The error and its traceback are in the log.
    """
    host = _one_vm()
    ui = make(host)
    host.fail["list_setup_vms"] = [libvirt_error(message="no <b>answer</b>")]
    ui.open()
    assert ui.line() == (
        False,
        "dialog-error",
        "blueVM could not read the setup of the VM: no <b>answer</b>\n"
        "Click Try Again. If it fails again, %s has the details." % LOG_FILE,
    )
    assert ui.focus() == "setup-retry"
    assert not ui.sees("setup-scroll")
    ui.click("setup-retry")
    assert ui.line() == READING_LINE
    assert not ui.sees("setup-retry")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.vm() == VM_A

    # The same while a VM shows: it stays. An error without a text still has
    # a name.
    host.fail["evaluate_start_gate"] = [RuntimeError()]
    ui.open()
    assert "blueVM could not read the setup of the VM: RuntimeError\n" in ui.line()[2]
    assert ui.sees("setup-scroll")
    ui.click("setup-retry")
    assert ui.line() == READING_LINE
    ui.settle()
    assert ui.line() == IDLE_LINE


def test_bluevm_setup_ui_load_fails_focus(make):
    """
    Only somebody who waits for the page is taken to Try Again: the user may
    type while the page refreshes itself
    """
    host = _one_vm(STAGE_SECURITY)
    ui = make(host).open()
    ui.tab._build_entry.grab_focus()
    host.fail["evaluate_start_gate"] = [RuntimeError("lost")] * 2
    ui.open()
    assert ui.sees("setup-retry")
    assert ui.focus() == "setup-build"
    # The answer is stored, but the page cannot show it
    ui.report("tpm", "on")
    ui.settle()
    assert host.record(VM_A).step("tpm").value == "on"
    assert "blueVM could not read the setup of the VM: lost" in ui.line()[2]
    assert ui.focus() == "setup-retry"


def test_bluevm_setup_ui_load_fails_log(make, caplog):
    host = _one_vm()
    ui = make(host)
    host.fail["list_setup_vms"] = [RuntimeError("for the log")]
    with caplog.at_level(logging.DEBUG, logger="virtinst"):
        ui.open()
    (record,) = [record for record in caplog.records if record.exc_info]
    assert str(record.exc_info[1]) == "for the log"


####################
# The list of VMs  #
####################


def test_bluevm_setup_ui_vms(make):
    """
    The list has the blueVM VMs of the connection, by name, and says which
    ones blueVM only reads. The first one whose setup is not finished shows.
    """
    host = _Host()
    host.define("win11-z", VM_A)
    host.define("win11-b", VM_B)
    host.define("win11-a", VM_C, STAGE_DONE)
    host.show_static("win11-newer", "win11-norecord")
    ui = make(host).open()
    assert ui.vm_names() == [
        "win11-a",
        "win11-b",
        "win11-newer (read-only)",
        "win11-norecord (read-only)",
        "win11-z",
    ]
    assert ui.vm() == VM_B
    assert ui.text("setup-state") == "Install Windows. The VM is shut off."


def test_bluevm_setup_ui_long_vm_name(make):
    """
    A long name does not make the window wider than the screen: the list
    leaves out the middle of the text, and its tooltip has all of it
    """
    name = "win11-" + "x" * 193
    host = _Host().define(name, VM_A)
    host.define("win11-z", VM_B)
    ui = make(host).open()
    combo = ui.widget("setup-vm-combo")
    (cell,) = combo.get_cells()
    assert _last(cell, "set_property") == ("ellipsize", Pango.EllipsizeMode.MIDDLE)
    assert _last(combo, "set_tooltip_text") == (name,)
    ui.choose_vm(VM_B)
    ui.settle()
    assert _last(combo, "set_tooltip_text") == ("win11-z",)
    for uuid in (VM_A, VM_B):
        host.dom(uuid).undefine()
    ui.open()
    assert _last(combo, "set_tooltip_text") == (None,)


def test_bluevm_setup_ui_choose_vm():
    """
    The VM on display: the wanted one, else the one that showed, else the
    first unfinished one, else the first one
    """

    def vm(uuid, stage=STAGE_INSTALL, reason=None):
        return SetupVM("name", uuid, 1, "ok", stage, reason)

    vms = [vm("done", STAGE_DONE), vm("copied", reason="A copy"), vm("new"), vm("next")]
    choose = uisetup._choose_vm
    assert choose(vms, None, None) == "new"
    assert choose(vms, "done", "next") == "done"
    assert choose(vms, "gone", "next") == "next"
    assert choose(vms, "gone", "gone too") == "new"
    assert choose(vms[:2], None, None) == "done"
    assert choose([], "gone", None) is None


def test_bluevm_setup_ui_no_vms(make):
    """
    Without a blueVM VM the page says how to get one: New Windows VM opens
    the wizard. The VM that the wizard then creates shows.
    """
    host = _Host()
    ui = make(host).open()
    assert ui.text("setup-empty") == (
        "No blueVM VM on this connection yet. Click New Windows VM to create one."
    )
    assert _button_label(ui.widget("setup-new")) == "_New Windows VM..."
    assert not ui.sees("setup-scroll")
    assert not ui.can_use("setup-vm-combo")
    assert ui.buttons() == {}
    assert ui.line() == IDLE_LINE
    assert ui.calls("run_host_checks") == []
    ui.click("setup-new")
    assert ui.wizards == 1

    host.define("win11-a", VM_A)
    ui.tab.select_vm(VM_A)
    ui.settle()
    assert not ui.sees("setup-empty")
    assert ui.vm() == VM_A
    assert ui.can_use("setup-start")


def test_bluevm_setup_ui_select_vm(make):
    """
    select_vm() shows a VM: at once while the page is open, or when it
    opens, and as soon as libvirt has it. The user can choose another one.
    """
    host = _two_vms()
    ui = make(host)
    ui.tab.select_vm(VM_B)
    assert ui.tab._threads == []
    ui.open()
    assert ui.vm() == VM_B
    assert ui.text("setup-state") == "Drivers and updates. The VM is shut off."
    ui.tab.select_vm(VM_A)
    ui.settle()
    assert ui.vm() == VM_A

    # libvirt does not have it yet: the page keeps the VM that it shows
    ui.tab.select_vm(VM_C)
    ui.settle()
    assert ui.vm() == VM_A
    host.define("win11-c", VM_C)
    ui.add_vm(VM_C)
    ui.settle()
    assert ui.vm() == VM_C
    # Once it showed, the page stays where the user goes
    ui.choose_vm(VM_B)
    ui.settle()
    ui.open()
    assert ui.vm() == VM_B


def test_bluevm_setup_ui_select_other_vm(make):
    """
    gui-21: Continue Setup... passes on the VM that is selected in the main
    window. When blueVM did not set it up, the page shows the VM that it
    showed last, else the first one whose setup is not finished.
    """
    host = _two_vms()
    ui = make(host)
    plain = STATIC_UUIDS["plain-vm"]
    assert host.dom(plain).name() == "plain-vm"
    ui.tab.select_vm(plain)
    ui.open()
    assert ui.vm() == VM_A
    ui.choose_vm(VM_B)
    ui.settle()
    ui.tab.select_vm(plain)
    ui.settle()
    assert ui.vm() == VM_B
    assert "plain-vm" not in ui.vm_names()


def test_bluevm_setup_ui_select_vm_too_late(make):
    """The user chose another VM while the page waited for the new one: that one stays"""
    host = _two_vms()
    ui = make(host).open()
    ui.tab.select_vm(VM_C)
    ui.settle()
    ui.choose_vm(VM_B)
    ui.settle()
    host.define("win11-c", VM_C)
    ui.add_vm(VM_C)
    ui.settle()
    assert ui.vm_names() == ["win11-a", "win11-b", "win11-c"]
    assert ui.vm() == VM_B


def test_bluevm_setup_ui_select_vm_once(make):
    """A VM that showed, went away and comes back does not take the page again"""
    host = _two_vms()
    ui = make(host)
    ui.tab.select_vm(VM_B)
    ui.open()
    xml = host.dom(VM_B).XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)
    host.dom(VM_B).undefine()
    ui.remove_vm(VM_B)
    ui.settle()
    assert ui.vm() == VM_A
    host.conn.defineXML(xml)
    ui.add_vm(VM_B)
    ui.settle()
    assert ui.vm_names() == ["win11-a", "win11-b"]
    assert ui.vm() == VM_A


def test_bluevm_setup_ui_choose_another_vm(make):
    """
    The user chooses another VM: nothing of the first one stays, and the
    result of a worker for it is dropped
    """
    host = _two_vms()
    host.items = [_item()]
    ui = make(host).open()
    assert ui.rows("setup-blocking") != []
    ui.widget("setup-vadjustment").set_upper(1000)
    ui.widget("setup-vadjustment").set_value(90)
    ui.show()

    ui.choose_vm(VM_B)
    assert not ui.sees("setup-scroll")
    assert ui.buttons() == {}
    assert ui.line() == READING_LINE
    # The other one can be chosen at once
    assert ui.can_use("setup-vm-combo")
    assert ui.widget("setup-vadjustment").get_value() == 0
    # The worker for the first VM ends last
    first, second = ui.tab._threads
    ui.tab._threads[:] = [second, first]
    ui.work()
    assert ui.text("setup-state") == "Drivers and updates. The VM is shut off."
    ui.work()
    assert ui.vm() == VM_B
    assert ui.text("setup-state") == "Drivers and updates. The VM is shut off."

    # The same VM again: nothing to read
    ui.widget("setup-vm-combo").set_active_id(VM_B)
    assert ui.tab._threads == []


def test_bluevm_setup_ui_vm_is_gone(make):
    """The VM on display is deleted: the next one shows, or none"""
    host = _two_vms()
    ui = make(host).open()
    ui.choose_vm(VM_B)
    ui.settle()
    host.dom(VM_B).undefine()
    ui.remove_vm(VM_B)
    ui.settle()
    assert ui.vm_names() == ["win11-a"]
    assert ui.vm() == VM_A
    host.dom(VM_A).undefine()
    ui.remove_vm(VM_A)
    ui.settle()
    assert ui.vm_names() == []
    assert ui.sees("setup-empty")
    assert ui.buttons() == {}


def test_bluevm_setup_ui_list_stays(make):
    """
    A refresh leaves the rows of the list alone while the VMs are the same:
    the user may have it open
    """
    ui = make(_two_vms()).open()
    combo = ui.widget("setup-vm-combo")
    assert gtkstub.count(combo, "remove_all") == 1
    ui.open()
    assert gtkstub.count(combo, "remove_all") == 1
    ui.host.define("win11-c", VM_C)
    ui.open()
    assert gtkstub.count(combo, "remove_all") == 2
    assert ui.vm() == VM_A


#################
# The checklist #
#################


@pytest.mark.parametrize("stage", list(STAGES) + [STAGE_DONE])
def test_bluevm_setup_ui_stages(make, stage):
    """
    The checklist says which stages are done, which one is open now, and
    which ones come later, and shows the steps of the open one
    """
    ui = make(_one_vm(stage)).open()
    view = ui.tab._loaded.view
    assert view.current_stage == stage
    index = (list(STAGES) + [STAGE_DONE]).index(stage)
    states = ["Done"] * index + ["Now"] + ["Later"] * len(STAGES)
    states = states[: len(STAGES)]
    assert ui.rows("setup-stages") == [
        ("stage %s" % name, "%s: %s" % (provisioning.stage_title(name), state))
        for name, state in zip(STAGES, states)
    ]
    # The row shows the same: an icon, the title and the state in words
    icons = {"Done": "emblem-default", "Now": "go-next-symbolic"}
    for row, name, state in zip(_children(ui.widget("setup-stages")), STAGES, states):
        icon, title, state_label = _children(_children(row)[0])
        assert _last(icon, "set_from_icon_name")[0] == icons.get(state, "content-loading-symbolic")
        assert title.get_text() == provisioning.stage_title(name)
        assert state_label.get_text() == state
        assert gtkstub.hidden(row) == []

    shown = STAGES[-1] if stage == STAGE_DONE else stage
    assert ui.stage() == shown
    assert ui.text("setup-steps-title") == provisioning.stage_title(shown)
    assert ui.steps() == [
        step.definition.step_id for step in view.stages[STAGES.index(shown)].steps
    ]
    assert not ui.sees("setup-steps-note")
    assert ui.text("setup-state").startswith(provisioning.stage_title(stage) + ". ")
    assert ui.text("setup-result") == view.result_text


@pytest.mark.parametrize("looking_glass", [True, False], ids=["looking-glass", "direct"])
def test_bluevm_setup_ui_steps(make, looking_glass):
    """
    Each step of the checklist shows its text, its help and its answer. A
    confirmation is a check button, a report or a result a list of answers,
    and an action a text.
    """
    ui = make(_one_vm(looking_glass=looking_glass)).open()
    mode = provisioning.DISPLAY_LG if looking_glass else provisioning.DISPLAY_DIRECT
    seen = []
    for stage in STAGES:
        ui.choose_stage(stage)
        for definition in provisioning.step_definitions(mode):
            if definition.stage != stage:
                continue
            seen.append(definition.step_id)
            widget = ui.step(definition.step_id)
            texts = ui.step_texts(definition.step_id)
            description = [definition.label, definition.help_text]
            if definition.kind == KIND_CONFIRM:
                assert _rec(widget).cls is Gtk.CheckButton
                assert not widget.get_active()
            elif definition.kind == KIND_ACTION:
                assert _rec(widget).cls is Gtk.Label
                description = [definition.help_text]
                assert texts.pop(0) == "To do: %s" % definition.label
                texts.insert(0, definition.label)
                if definition.step_id == STEP_START_INSTALL:
                    assert texts.pop(1) == "Click Start Windows Installation below."
            else:
                assert _rec(widget).cls is Gtk.ComboBoxText
                assert widget.get_active_text() == "Not answered yet"
                names = {
                    KIND_REPORT: ["On", "Off", "Unknown"],
                    KIND_RESULT: ["Works", "Does not work", "Not tested"],
                }
                assert [text for _id, text in _rec(widget).rows] == ["Not answered yet"] + names[
                    definition.kind
                ]
            assert texts == [text for text in (definition.label, definition.help_text) if text]
            # A screen reader gets the help too
            assert _last(_rec(widget).accessible, "set_description") == (
                "\n".join(text for text in description if text),
            )
            for label in _walk(ui._step_boxes()[definition.step_id][0]):
                if issubclass(_rec(label).cls, Gtk.Label):
                    assert _last(label, "set_line_wrap") == (True,), definition.step_id
        assert ui.sees("setup-steps-note") == (stage != STAGE_INSTALL)
    assert seen == [definition.step_id for definition in provisioning.step_definitions(mode)]
    assert ("lg-client" in seen) == looking_glass
    assert ("monitor" in seen) != looking_glass


def test_bluevm_setup_ui_other_stages(make):
    """
    The steps of an earlier stage can still be changed. Those of a later
    one only show, with the stage that comes first.
    """
    ui = make(_one_vm(STAGE_DRIVERS)).open()
    ui.choose_stage(STAGE_INSTALL)
    assert ui.text("setup-steps-title") == "Install Windows"
    assert ui.step_texts("start-install") == [
        "Done: Start the VM for the Windows installation",
        "blueVM checks the host first. The console window opens when the VM runs.",
    ]
    steps = ["boot-from-dvd", "storage-driver", "windows-installed"]
    assert ui.can_answer() == steps
    assert all(ui.answer(step_id) for step_id in steps)
    assert not ui.sees("setup-steps-note")

    ui.choose_stage(STAGE_SECURITY)
    assert ui.text("setup-steps-note") == "Finish 'Drivers and updates' first."
    assert ui.steps() == ["secure-boot", "tpm", "vbs", "hvci"]
    assert ui.can_answer() == []
    assert not _can_use(ui.tab._build_entry)
    # A refresh leaves the user where they are
    ui.open()
    assert ui.stage() == STAGE_SECURITY
    assert ui.text("setup-steps-title") == "Security"


def test_bluevm_setup_ui_tick(make):
    """
    A tick is stored in the record. Meanwhile nothing else can be clicked;
    then the page shows what the record says, and the focus is back.
    """
    host = _one_vm()
    host.answer(VM_A, STEP_START_INSTALL, VALUE_DONE)
    ui = make(host).open()
    ui.tick("boot-from-dvd")
    assert ui.line() == SAVING_LINE
    assert not ui.can_use("setup-start")
    assert not ui.can_use("setup-vm-combo")
    assert ui.can_answer() == []
    assert ui.can_use("setup-new")
    ui.work()
    (call,) = ui.calls("update_record")
    assert call["conn"] is host.conn
    assert call["dom"].UUIDString() == VM_A
    assert host.record(VM_A).step("boot-from-dvd").value == VALUE_DONE
    # Busy until the page shows the record
    assert ui.line() == SAVING_LINE
    assert not ui.can_use("setup-start")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.answer("boot-from-dvd")
    assert not ui.answer("storage-driver")
    assert ui.can_use("setup-start")
    assert ui.focus() == "setup-step-boot-from-dvd"

    # Without the tick the entry goes
    ui.tick("boot-from-dvd")
    ui.settle()
    assert host.record(VM_A).step("boot-from-dvd") is None
    assert not ui.answer("boot-from-dvd")
    assert len(ui.calls("update_record")) == 2


def test_bluevm_setup_ui_tick_other_client(make):
    """An answer changes its step only: what another client stored meanwhile stays"""
    host = _one_vm(STAGE_DRIVERS)
    ui = make(host).open()
    host.answer(VM_A, "nvidia-driver", VALUE_DONE)
    ui.tick("guest-tools")
    ui.settle()
    assert ui.answer("nvidia-driver")
    host.answer(VM_A, "windows-update", VALUE_DONE)
    ui.choose_stage(STAGE_DRIVERS)
    ui.tick("guest-tools")
    ui.settle()
    steps = host.record(VM_A).steps
    assert [step_id for step_id in ui.steps() if step_id in steps] == [
        "nvidia-driver",
        "windows-update",
    ]


@pytest.mark.parametrize(
    ("stage", "step_id", "value", "text"),
    [
        (STAGE_SECURITY, "tpm", "on", "On"),
        (STAGE_SECURITY, "vbs", "off", "Off"),
        (STAGE_SECURITY, "hvci", "unknown", "Unknown"),
        (STAGE_TESTING, "test-audio", "pass", "Works"),
        (STAGE_TESTING, "test-gpu", "fail", "Does not work"),
        (STAGE_TESTING, "test-network", "skip", "Not tested"),
    ],
)
def test_bluevm_setup_ui_report(make, stage, step_id, value, text):
    """An answer of a list is stored as its value, and can be taken back"""
    ui = make(_one_vm(stage)).open()
    ui.report(step_id, value)
    ui.settle()
    assert ui.host.record(VM_A).step(step_id).value == value
    assert ui.answer(step_id) == text
    assert ui.focus() == "setup-step-%s" % step_id
    ui.report(step_id, "none")
    ui.settle()
    assert ui.host.record(VM_A).step(step_id) is None
    assert ui.answer(step_id) == "Not answered yet"


def test_bluevm_setup_ui_scroll(make):
    """The mouse wheel over a list of answers changes nothing: the page may scroll there"""
    ui = make(_one_vm(STAGE_TESTING)).open()
    for step_id in ui.steps():
        ((handler, _data),) = _rec(ui.step(step_id)).signals["scroll-event"]
        assert handler is uisetup._ignore_scroll_cb
    stopped = []
    combo = types.SimpleNamespace(stop_emission_by_name=stopped.append)
    # The event goes on to the page
    assert uisetup._ignore_scroll_cb(combo, None) is False
    assert stopped == ["scroll-event"]


def test_bluevm_setup_ui_tab_key(make):
    """
    The keyboard reaches the steps of the stage on display: Tab enters the
    list of stages and leaves it again, and the arrow keys choose a stage
    """
    ui = make(_one_vm()).open()
    ((handler, _data),) = _rec(ui.widget("setup-stages")).signals["focus"]
    assert handler is uisetup._leave_list_cb
    stopped = []
    direction = Gtk.DirectionType

    def press(key, row):
        """Whether the list leaves ``key`` to the page, with the focus on ``row``"""
        del stopped[:]
        listbox = types.SimpleNamespace(
            get_focus_child=lambda: row, stop_emission_by_name=stopped.append
        )
        # GTK goes on to the next widget when nobody took the focus
        assert handler(listbox, key) is False
        return stopped == ["focus"]

    for key in (direction.TAB_FORWARD, direction.TAB_BACKWARD):
        assert not press(key, None)
        assert press(key, "row")
    for key in (direction.UP, direction.DOWN):
        assert not press(key, "row")


def test_bluevm_setup_ui_build(make):
    """
    The version of Windows is stored with each report after it. The page
    keeps it while other stages show, and has it again from the record.
    """
    host = _one_vm(STAGE_SECURITY)
    ui = make(host).open()
    entry = ui.tab._build_entry
    assert _accessible_name(entry) == "setup-build"
    assert _last(_rec(entry).accessible, "set_description") == (
        "Windows version and build\nOptional. Press Windows+R and type winver to see it. Fill "
        "it in first: blueVM stores it with each answer below.",
    )
    assert entry.get_text() == ""
    assert _state(entry, "max-length") == provisioning.MAX_BUILD_CHARS
    ui.report("secure-boot", "on")
    ui.settle()
    assert host.record(VM_A).step("secure-boot").build is None
    entry.set_text(" 24H2 26100.2605 ")
    # The entry can be used while an answer is stored, and nothing overwrites it
    ui.report("tpm", "on")
    assert _can_use(entry)
    ui.settle()
    assert host.record(VM_A).step("tpm").build == "24H2 26100.2605"
    assert ui.tab._build_entry is entry
    assert entry.get_text() == " 24H2 26100.2605 "
    ui.choose_stage(STAGE_INSTALL)
    ui.choose_stage(STAGE_SECURITY)
    assert ui.tab._build_entry is not entry
    assert ui.tab._build_entry.get_text() == " 24H2 26100.2605 "

    # Another window of the application: the newest one in the record
    host.answer(VM_A, "vbs", "on", now="2099-01-01T00:00:00Z", build="26200.1")
    other = make(host).open()
    assert other.tab._build_entry.get_text() == "26200.1"


def test_bluevm_setup_ui_build_of_another_vm(make):
    """The version belongs to one VM"""
    host = _one_vm(STAGE_SECURITY)
    host.define("win11-b", VM_B, STAGE_SECURITY)
    ui = make(host).open()
    ui.tab._build_entry.set_text("26100.1")
    ui.choose_vm(VM_B)
    ui.settle()
    assert ui.tab._build_entry.get_text() == ""


def test_bluevm_setup_ui_next_stage(make):
    """
    The last answer of a stage: the page goes on to the next stage, and the
    focus to its first step
    """
    ui = make(_one_vm(STAGE_DISPLAY)).open()
    ui.tick("lg-host")
    ui.settle()
    assert ui.stage() == STAGE_DISPLAY
    ui.tick("lg-client")
    ui.settle()
    assert ui.stage() == STAGE_SECURITY
    assert ui.stages() == ["Done"] * 3 + ["Now", "Later", "Later"]
    assert ui.text("setup-state").startswith("Security. ")
    assert ui.focus() == "setup-build"
    for step_id in ("secure-boot", "tpm", "vbs", "hvci"):
        ui.report(step_id, "on")
        ui.settle()
    # The next step is a button
    assert ui.stage() == STAGE_FINALIZE
    assert ui.step_texts(STEP_FINALIZE)[1] == "Click Finalize below."
    assert ui.focus() == "setup-finalize"

    # An answer taken back in an earlier stage makes that one current
    ui.choose_stage(STAGE_DISPLAY)
    ui.tick("lg-host")
    ui.settle()
    assert ui.stage() == STAGE_DISPLAY
    assert ui.stages() == ["Done", "Done", "Now", "Done", "Later", "Later"]
    assert not ui.sees("setup-finalize")


def test_bluevm_setup_ui_store_fails(make):
    """
    An answer that cannot be stored: the function is called once, the step
    shows again what the record says, and the page says which answer is not
    saved. Try Again stores it.
    """
    host = _two_vms()
    ui = make(host).open()
    host.fail["update_record"] = [ActionError("Only a <b>newer</b> blueVM can do this")] * 2
    ui.tick("boot-from-dvd")
    assert ui.answer("boot-from-dvd")
    ui.work()
    assert not ui.answer("boot-from-dvd")
    ui.settle()
    assert len(ui.calls("update_record")) == 1
    assert not ui.answer("boot-from-dvd")
    error = (
        False,
        "dialog-error",
        "blueVM could not save your answer: Only a <b>newer</b> blueVM can do this\n"
        "Click Try Again. If it fails again, %s has the details." % LOG_FILE,
    )
    assert ui.line() == error
    assert ui.focus() == "setup-retry"
    # The page can be used
    assert ui.can_use("setup-start")
    assert "boot-from-dvd" in ui.can_answer()
    ui.open()
    assert ui.line() == error

    ui.click("setup-retry")
    assert ui.line() == SAVING_LINE
    assert not ui.can_use("setup-start")
    ui.settle()
    assert ui.line() == error
    ui.click("setup-retry")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.answer("boot-from-dvd")
    assert ui.focus() == "setup-step-boot-from-dvd"
    assert len(ui.calls("update_record")) == 3

    # The answer of a list too
    host.fail["update_record"] = [ActionError("No")]
    ui.choose_vm(VM_B)
    ui.settle()
    ui.tick("guest-tools")
    ui.settle()
    assert not ui.answer("guest-tools")
    # It belongs to this VM: another one is not to blame
    ui.choose_vm(VM_A)
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert not ui.sees("setup-retry")


def test_bluevm_setup_ui_report_fails(make):
    """The same for the answer of a list"""
    host = _one_vm(STAGE_SECURITY)
    host.answer(VM_A, "tpm", "off")
    ui = make(host).open()
    host.fail["update_record"] = [ActionError("No")]
    ui.report("tpm", "on")
    ui.settle()
    assert len(ui.calls("update_record")) == 1
    assert ui.answer("tpm") == "Off"
    assert "blueVM could not save your answer: No" in ui.line()[2]


def test_bluevm_setup_ui_store_and_load_fail(make):
    """
    libvirt does not answer at all: the step still shows what the record
    said, and Try Again reads the VM
    """
    host = _one_vm()
    ui = make(host).open()
    host.fail["update_record"] = [libvirt_error(message="lost")]
    host.fail["list_setup_vms"] = [libvirt_error(message="still lost")]
    ui.tick("boot-from-dvd")
    ui.settle()
    assert not ui.answer("boot-from-dvd")
    assert "blueVM could not read the setup of the VM: still lost" in ui.line()[2]
    # The page can be used: every action checks the VM itself
    assert ui.can_use("setup-start")
    assert "boot-from-dvd" in ui.can_answer()
    ui.click("setup-retry")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert len(ui.calls("update_record")) == 1


def test_bluevm_setup_ui_store_fails_vm_gone(make):
    """The VM is deleted while an answer is stored: the page shows the next VM"""
    host = _two_vms()
    ui = make(host).open()
    ui.tick("boot-from-dvd")
    host.dom(VM_A).undefine()
    ui.settle()
    assert ui.vm() == VM_B
    assert ui.answer("guest-tools") is False
    # Nothing to try again: that VM is gone
    assert ui.line() == IDLE_LINE


#############
# The state #
#############

_START = ("Start VM...", True, None)
_INSTALL = ("Start Windows Installation...", True, None)
_IS_RUNNING = ("Start VM...", False, "The VM is running.")
_CONSOLE = ("Open Console", True, None)
_FORCE_OFF = ("Force Off...", True, None)
_SHUT_DOWN_FIRST = "Shut down Windows first (Start > Power > Shut down)."


@pytest.mark.parametrize(
    ("stage", "active", "expected"),
    [
        (
            STAGE_INSTALL,
            False,
            {"setup-start": _INSTALL, "setup-start-over": ("Start Over...", True, None)},
        ),
        (
            STAGE_INSTALL,
            True,
            {
                "setup-start": _IS_RUNNING,
                "setup-console": _CONSOLE,
                "setup-force-off": _FORCE_OFF,
                "setup-start-over": ("Start Over...", False, "Shut down the VM first."),
            },
        ),
        (STAGE_DRIVERS, False, {"setup-start": _START}),
        (
            STAGE_FINALIZE,
            False,
            {"setup-start": _START, "setup-finalize": ("Finalize...", True, None)},
        ),
        (
            STAGE_FINALIZE,
            True,
            {
                "setup-start": _IS_RUNNING,
                "setup-console": _CONSOLE,
                "setup-force-off": _FORCE_OFF,
                "setup-finalize": ("Finalize...", False, _SHUT_DOWN_FIRST),
            },
        ),
        (
            STAGE_TESTING,
            False,
            {
                "setup-start": _START,
                "setup-restore-display": ("Restore Setup Display...", True, None),
            },
        ),
        (
            STAGE_DONE,
            True,
            {
                "setup-start": _IS_RUNNING,
                "setup-console": _CONSOLE,
                "setup-force-off": _FORCE_OFF,
                "setup-restore-display": ("Restore Setup Display...", False, _SHUT_DOWN_FIRST),
            },
        ),
    ],
)
def test_bluevm_setup_ui_buttons(make, stage, active, expected):
    """
    The page has the buttons that fit the stage and the state of the VM. One
    that cannot be used now says why.
    """
    ui = make(_one_vm(stage))
    ui.set_state(VM_A, active)
    ui.open()
    assert ui.buttons() == expected
    # Nobody starts a VM that runs: the host is not checked
    assert (ui.calls("evaluate_start_gate") == []) == active
    assert (ui.calls("run_host_checks") == []) == active


def test_bluevm_setup_ui_action_step(make):
    """
    A step that asks for a button names it, or says why it cannot be clicked
    now. Another client that starts the VM does the first step.
    """
    ui = make(_one_vm()).open()
    label = "Start the VM for the Windows installation"
    texts = ui.step_texts(STEP_START_INSTALL)
    assert texts[:2] == ["To do: " + label, "Click Start Windows Installation below."]
    ui.set_state(VM_A, True)
    ui.settle()
    assert ui.step_texts(STEP_START_INSTALL) == ["Done: " + label] + texts[2:]

    ui = make(_one_vm(STAGE_FINALIZE)).open()
    assert ui.step_texts(STEP_FINALIZE)[1] == "Click Finalize below."
    ui.set_state(VM_A, True)
    ui.settle()
    assert ui.step_texts(STEP_FINALIZE)[1] == _SHUT_DOWN_FIRST
    assert ui.buttons()["setup-finalize"] == ("Finalize...", False, _SHUT_DOWN_FIRST)


@pytest.mark.parametrize(
    ("name", "reset", "reason"),
    [
        ("win11-norecord", "Set Up This VM...", "blueVM has no setup record for this VM yet."),
        ("win11-badrecord", "Reset Setup Record...", "This VM's setup record is not valid."),
        ("win11-mismatch", "Reset Setup Record...", "This setup record belongs to another VM"),
        ("win11-futurerecord", None, "This VM's setup record was written by a newer blueVM."),
        ("win11-newer", None, "The VM 'win11-newer' was created by a newer blueVM"),
    ],
)
def test_bluevm_setup_ui_read_only(make, name, reset, reason):
    """
    A VM without a valid record: the page says why it does not change it,
    and shows no checklist. It offers a new record where that helps.
    """
    ui = make(_Host().show_static(name)).open()
    assert ui.vm_names() == ["%s (read-only)" % name]
    assert ui.text("setup-state").startswith("The VM is shut off.\n\n" + reason)
    assert ui.buttons() == ({"setup-reset": (reset, True, None)} if reset else {})
    for widget in ("setup-checklist", "setup-result", "setup-blocking-box"):
        assert not ui.sees(widget), widget
    # It can still be stopped, and its window opened
    ui.set_state(STATIC_UUIDS[name], True)
    ui.settle()
    assert ui.text("setup-state").startswith("The VM is running.\n\n" + reason)
    expected = {"setup-console": _CONSOLE}
    if name != "win11-newer":
        expected["setup-force-off"] = _FORCE_OFF
    if reset:
        expected["setup-reset"] = (reset, True, None)
    assert ui.buttons() == expected


def test_bluevm_setup_ui_read_only_focus(make, tmp_path):
    """
    A VM that this page cannot start has no Fix Permissions either: after an
    action the focus goes to the next button that the user sees
    """
    name = "win11-futurerecord"
    host = _on_ready_host(_Host().show_static(name), tmp_path)
    disk = host.guest(STATIC_UUIDS[name]).devices.disk[0].get_source_path()
    host.tree.write(disk)
    host.closed = {disk: ["/bluevm-vms"]}
    ui = make(host).open()
    assert host.gates[-1].access_problems
    ui.set_state(STATIC_UUIDS[name], True)
    ui.settle()
    ui.act("setup-force-off")
    ui.settle()
    assert ui.buttons() == {}
    assert ui.focus() == "setup-new"


def test_bluevm_setup_ui_newer_marker(make):
    """
    A VM of a newer blueVM with a record that this one can read: the page
    shows its answers, and changes nothing
    """
    host = _one_vm(STAGE_SECURITY, edit=('version="1" profile=', 'version="2" profile='))
    ui = make(host).open()
    assert ui.vm_names() == ["win11-a (read-only)"]
    assert ui.text("setup-state").startswith("Security. The VM is shut off.\n\nThe VM 'win11-a'")
    assert ui.stages() == ["Done"] * 3 + ["Now", "Later", "Later"]
    assert ui.steps() == ["secure-boot", "tpm", "vbs", "hvci"]
    assert ui.can_answer() == []
    # No stage has to be finished first
    assert not ui.sees("setup-steps-note")
    ui.choose_stage(STAGE_DISPLAY)
    assert ui.answer("lg-client")
    assert ui.can_answer() == []
    assert ui.buttons() == {}


def test_bluevm_setup_ui_paused(make):
    """A paused VM: the page says what to do about it"""
    ui = make(_one_vm(STAGE_DRIVERS))
    ui.set_state(VM_A, True)
    ui.host.dom(VM_A).suspend()
    ui.open()
    assert ui.text("setup-state").startswith("Drivers and updates. The VM is paused. A VM often")
    assert "force it off" in ui.text("setup-state")
    assert ui.can_use("setup-force-off")


def test_bluevm_setup_ui_result(make):
    """When every step is answered, the page lists what does not work yet"""
    host = _one_vm(STAGE_DONE)
    ui = make(host).open()
    claim = "\n\nblueVM did not check anything inside Windows; these are your answers."
    assert ui.text("setup-result") == (
        "Setup finished. Everything you checked was reported working." + claim
    )
    ui.choose_stage(STAGE_SECURITY)
    ui.report("tpm", "off")
    ui.settle()
    assert ui.text("setup-result") == (
        "All steps are answered, but 1 item is not confirmed as working:\n- TPM 2.0: off" + claim
    )
    assert ui.text("setup-state") == "Done. The VM is shut off."
    assert ui.stage() == STAGE_SECURITY


def test_bluevm_setup_ui_banner(make):
    """
    While a host driver has the GPU, a banner warns about the other ways to
    start the VM
    """
    # libvirt takes the GPU from a host driver only for a managed device
    host = _one_vm(edit=('managed="no"', 'managed="yes"'))
    host.items = [_driver_item(GPU, "<b>nouveau</b>")]
    ui = make(host).open()
    assert ui.text("setup-banner-text") == (
        "Do not start this VM with virt-manager's Run button, virsh or autostart: they skip "
        "blueVM's checks. The host driver <b>nouveau</b> still uses the GPU, and a start now can "
        "freeze the desktop. Use the Start button on this page."
    )
    icon = ui.widget("setup-banner-icon")
    assert _is_drawn(icon)
    assert _last(icon, "set_from_icon_name")[0] == "dialog-warning"
    assert _last(_rec(icon).accessible, "set_name") == ("Warning",)
    # The hook of the host guards every start
    host.results = [CheckResult("hook", STATUS_OK, "Hook", "")]
    ui.open()
    assert not ui.sees("setup-banner")
    host.results = []
    host.items = []
    ui.open()
    assert not ui.sees("setup-banner")


def test_bluevm_setup_ui_display_hint(make):
    """While a Looking Glass VM runs, the page has the address for the client"""
    # The test driver gives no port to a VM that starts
    port = ('port="-1" tlsPort="-1" autoport="yes"', 'port="5905" autoport="no"')
    host = _one_vm(STAGE_TESTING, edit=port)
    ui = make(host).open()
    assert not ui.sees("setup-display-hint")
    ui.set_state(VM_A, True)
    ui.settle()
    assert ui.text("setup-display-hint") == (
        "Looking Glass client: SPICE at 127.0.0.1, port 5905\n"
        'The console window has no picture now and only says "Connecting to graphical console for '
        'guest". Windows shows in the Looking Glass client.'
    )
    ui.set_state(VM_A, False)
    ui.settle()
    assert not ui.sees("setup-display-hint")


def test_bluevm_setup_ui_access_fixes(make):
    """The folders that blueVM opened for QEMU, with the commands to undo that"""
    fixes = [AccessFix("/home/<b>user</b>", "qemu"), AccessFix("/home/user/My ISOs", "qemu")]
    ui = make(_one_vm(access_fixes=fixes)).open()
    expander = ui.widget("setup-access-fixes")
    assert ui.sees("setup-access-fixes")
    assert expander.get_label() == "Folder permissions blueVM changed"
    # The user opens it
    assert ui.text("setup-access-fixes-text") is None
    expander.set_expanded(True)
    lines = provisioning.access_fix_lines(ui.host.record(VM_A))
    assert ui.text("setup-access-fixes-text") == "\n\n".join(lines)
    assert "/home/<b>user</b>: blueVM let the user qemu search this folder." in lines[0]
    assert "setfacl -x user:qemu '/home/user/My ISOs'" in lines[1]

    ui = make(_one_vm()).open()
    assert not ui.sees("setup-access-fixes")


@pytest.fixture(name="jakarta")
def _jakarta_fixture(monkeypatch):
    """The time zone of the user is 7 hours ahead of UTC"""
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "WIB-7")
        time.tzset()
        yield
    time.tzset()


@pytest.mark.usefixtures("jakarta")
def test_bluevm_setup_ui_last_error(make):
    """
    The error of the last action stays on the page, in the time of the user,
    until an action works. Its text is no markup.
    """
    error = LastError(ACTION_START, "2026-12-21T23:30:00Z", "QEMU: <b>no</b> & more")
    host = _one_vm(last_error=error)
    ui = make(host).open()
    when = datetime.datetime(2026, 12, 22, 6, 30).strftime("%x %H:%M")
    assert ui.text("setup-error") == (
        "The last try on this page failed: Start, %s.\nQEMU: <b>no</b> & more" % when
    )
    icon = ui.widget("setup-error-icon")
    assert _is_drawn(icon)
    assert _last(icon, "set_from_icon_name")[0] == "dialog-error"
    ui.act("setup-start")
    ui.settle()
    assert not ui.sees("setup-error")
    assert not ui.sees("setup-error-icon")


def test_bluevm_setup_ui_last_error_running(make):
    """
    gui-19: the start failed on this page, and then it worked in the main
    window. When nothing was stored while the VM ran, the error is back
    after its stop, so it does not call that try the last one of all.
    """
    host = _one_vm(last_error=LastError(ACTION_START, NOW, "QEMU said no."))
    ui = make(host).open()
    error = ui.text("setup-error")
    assert error.startswith("The last try on this page failed: Start, ")
    ui.set_state(VM_A, True)
    ui.settle()
    assert not ui.sees("setup-error")
    assert not ui.sees("setup-error-icon")
    ui.set_state(VM_A, False)
    ui.settle()
    assert ui.sees("setup-error")
    assert ui.text("setup-error") == error


@pytest.mark.parametrize(
    ("zone", "when"), [("WIB-7", "9999-12-31T23:59:59Z"), ("EST5", "0001-01-01T00:00:00Z")]
)
def test_bluevm_setup_ui_last_error_time(make, monkeypatch, zone, when):
    """
    A damaged record has a time at the edge of the calendar, which has no
    time in the zone of the user: the page shows it as it is stored
    """
    host = _one_vm(last_error=LastError(ACTION_START, when, "It failed."))
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", zone)
            time.tzset()
            ui = make(host).open()
    finally:
        time.tzset()
    stored = datetime.datetime.fromisoformat(when).strftime("%x %H:%M")
    assert ui.text("setup-error") == (
        "The last try on this page failed: Start, %s UTC.\nIt failed." % stored
    )
    assert ui.can_use("setup-start")


@pytest.mark.parametrize("action", provisioning._ERROR_ACTIONS)
def test_bluevm_setup_ui_last_error_actions(action):
    """The error names its action like the button does"""
    names = {
        "start": "Start",
        "force-off": "Force Off",
        "finalize": "Finalize",
        "restore-display": "Restore Setup Display",
        "discard": "Start Over",
    }
    assert names[action] in _ACTIONS.values()
    text = uisetup._last_error_text(LastError(action, NOW, "It failed."))
    assert text.startswith("The last try on this page failed: %s, " % names[action])
    assert text.endswith(".\nIt failed.")


def test_bluevm_setup_ui_last_error_of_hook():
    """
    gui-3: an older version stored the whole text of libvirt. The page shows
    what the hook said.
    """
    text = uisetup._last_error_text(LastError(ACTION_START, NOW, _HOOK_ERROR))
    assert text.split("\n")[1:] == ["The memory is full: close applications."]


def test_bluevm_setup_ui_blocking(make):
    """
    What keeps the VM from starting shows before the user clicks Start, with
    the way to fix it. Functions of the GPU with the same fix are one row.
    """
    host = _one_vm()
    host.items = [
        _driver_item(GPU),
        _driver_item(GPU_AUDIO, "snd_hda_intel"),
        _item(detail="<i>Not</i> active & stopped", advice="Start it."),
        _item(check_id="iommu", title="IOMMU", detail="It is off.", action="prepare iommu"),
        _item(check_id="start-disk:sda", title="Disk sda", detail="It is a host disk."),
        _item(check_id="start-disk:sdb", title="Disk sdb", detail="It is a host disk."),
        _item(STATUS_WARNING, "start-hugepages", title="Huge pages", detail="Too few."),
    ]
    ui = make(host).open()
    assert ui.text("setup-blocking-label") == "This keeps the VM from starting:"
    assert ui.rows("setup-blocking") == [
        (
            "Error: GPU function 0000:01:00.0, GPU function 0000:01:00.1",
            "The host driver nouveau uses 0000:01:00.0.\n"
            "The host driver snd_hda_intel uses 0000:01:00.1.\n"
            "How to fix: Bind the GPU to vfio-pci instead of nouveau.",
        ),
        ("Error: Network 'default'", "<i>Not</i> active & stopped\nHow to fix: Start it."),
        (
            "Error: IOMMU",
            "It is off.\nHow to fix: Run 'sudo bluevm-host prepare iommu' in a terminal.",
        ),
        ("Error: Disk sda", "It is a host disk."),
        ("Error: Disk sdb", "It is a host disk."),
    ]
    # The step says so too, instead of a button that would refuse
    assert ui.step_texts("start-install")[1] == (
        "First fix what keeps the VM from starting. The list above says how. Then click Start "
        "Windows Installation below."
    )
    # Start checks again: it can be clicked
    assert ui.can_use("setup-start")
    assert not ui.sees("setup-fix-access")
    ui.click("setup-host-check")
    ((_window, page),) = [(call["conn"], call["page"]) for call in ui.pages]
    assert page == "hostcheck"
    assert ui.pages[0]["conn"] is ui.conn

    # The rows stay while they say the same: the user may be copying a command
    rows = _children(ui.widget("setup-blocking"))
    ui.open()
    assert _children(ui.widget("setup-blocking")) == rows
    host.items = host.items[2:3]
    ui.open()
    assert [name for name, _text in ui.rows("setup-blocking")] == ["Error: Network 'default'"]
    host.items = []
    ui.open()
    assert not ui.sees("setup-blocking-box")
    assert ui.step_texts("start-install")[1] == "Click Start Windows Installation below."

    # Without a Start button there is nothing to keep from starting
    host.items = [_item()]
    host.uuids = []
    host.show_static("win11-norecord")
    ui.open()
    assert not ui.sees("setup-blocking-box")


#########
# Start #
#########


def test_bluevm_setup_ui_start(make):
    """
    Start checks the host again, asks with the texts of the model, and
    starts the VM in a job. Then the console window opens, and the notices
    show. Until the page shows the running VM nothing else can be clicked.
    """
    host = _one_vm()
    host.items = [
        _item(STATUS_WARNING, title="Huge pages", detail="Too few.", advice="Reserve <b>them</b>."),
        _item(STATUS_INFO, "start-hostdev", title="PCI device", detail="Not read."),
    ]
    host.notices = ["A <b>notice</b>", "Another one", "A third one"]
    ui = make(host).open()
    record = host.record(VM_A)
    before = len(ui.calls("run_host_checks"))
    ui.click("setup-start")
    # The connection caches what libvirt says about the host
    assert _rec(ui.conn).caps_invalidated == 1
    assert ui.line() == CHECKING_LINE
    assert not any(can_use for _label, can_use, _reason in ui.buttons().values())
    assert not ui.can_use("setup-vm-combo")
    assert ui.can_answer() == []

    ui.dialogs.answers = [(True, False)]
    ui.work()
    assert len(ui.calls("run_host_checks")) == before + 1
    (dialog,) = ui.dialogs.shown
    confirmation = provisioning.start_confirmation(host.guest(VM_A), "7.0 GiB", host.gates[-1])
    assert dialog.text == "Start 'win11-a' and give it the NVIDIA GPU?"
    assert dialog.details == "\n\n".join(confirmation.details)
    assert "The host keeps about 7.0 GiB." in dialog.details
    assert "Huge pages: Too few.\nHow to fix: Reserve <b>them</b>." in dialog.details
    assert dialog.kind == (Gtk.MessageType.WARNING, Gtk.ButtonsType.OK_CANCEL)
    assert dialog.checkbox is None
    assert dialog.parent is ui.topwin

    # The app does not exit while the job runs, also when the window closes
    assert ui.line() == STARTING_LINE
    assert not ui.can_use("setup-start")
    assert _rec(ui.engine).windows == 2
    assert ui.calls("start_vm") == []
    (job,) = ui.jobs
    assert not job.show_progress
    gtkstub.run_job(ui.jobs)
    assert _rec(ui.engine).windows == 1
    (call,) = ui.calls("start_vm")
    assert call["conn"] is host.conn
    assert call["dom"].UUIDString() == VM_A
    assert call["record"] == record
    assert call["shown_gate"] is host.gates[-1]
    assert call["acknowledged"] is False
    window = [
        ("get_instance", "win11-a"),
        ("activate_console_page", "win11-a"),
        ("show", "win11-a"),
    ]
    assert ui.consoles() == window
    assert _rec(ui.vmwindow).calls[0][1] is ui.tab
    # The console window waits for the connection to see that the VM runs
    assert _rec(ui.conn).priority_ticks == [{"pollvm": True, "stats_update": True}]
    assert ui.errors() == [("show_info", "A <b>notice</b>", "Another one\n\nA third one", "")]

    assert ui.line() == STARTING_LINE
    assert not ui.can_use("setup-console")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.text("setup-state") == "Install Windows. The VM is running."
    assert ui.step_texts("start-install")[0].startswith("Done: ")
    # Start cannot be clicked any more. No answer gets the focus: Windows
    # Setup asks for a key now, and here that key would change the answer.
    assert ui.focus() == "setup-console"
    assert ui.consoles() == window


@pytest.mark.parametrize("looking_glass", [True, False], ids=["looking-glass", "direct"])
def test_bluevm_setup_ui_start_finalized(make, looking_glass):
    """
    gui-13: the finalized Looking Glass VM has no picture for the console
    window, so none opens. Without Looking Glass it is still the keyboard
    and the mouse of Windows.
    """
    ui = make(_one_vm(STAGE_TESTING, looking_glass=looking_glass)).open()
    ui.host.notices = ["A notice"]
    ui.act("setup-start")
    ui.settle()
    assert ui.host.dom(VM_A).isActive()
    assert ui.errors() == [("show_info", "A notice", None, "")]
    assert ui.consoles()[-1:] == ([] if looking_glass else [("show", "win11-a")])


def test_bluevm_setup_ui_start_other_display(make):
    """
    The VM that starts decides about the console window, and not the page,
    which does not notice when another program changes the devices
    """
    host = _one_vm(STAGE_TESTING)
    ui = make(host).open()
    guest = host.guest(VM_A)
    assert guest.devices.video[0].model == "none"
    guest.devices.video[0].model = "vga"
    host.conn.defineXML(guest.get_xml())
    ui.act("setup-start")
    ui.settle()
    assert ui.consoles()[-1] == ("show", "win11-a")


def test_bluevm_setup_ui_start_host_check(make):
    """The start gate gets what the Host Check found, for the page and for a start"""
    host = _one_vm()
    host.results = [CheckResult("kvm", "KVM", STATUS_OK, "It works.")]
    ui = make(host).open()
    assert [call["results"] for call in ui.calls("evaluate_start_gate")] == [host.results]
    host.results = [CheckResult("kvm", "KVM", STATUS_ERROR, "It is gone.")]
    ui.click("setup-start")
    ui.dialogs.answers = [(False, False)]
    ui.work()
    assert ui.calls("evaluate_start_gate")[-1]["results"] == host.results
    assert len(ui.calls("evaluate_start_gate")) == 2


def test_bluevm_setup_ui_start_notices_not_modal(make, monkeypatch):
    """
    A notice does not keep the user from the console window, which opens
    after it: Windows Setup waits only a few seconds for a key
    """
    host = _one_vm()
    host.notices = ["A notice"]
    ui = make(host).open()
    shown = []

    def show_info(*args, **kwargs):
        real = vmmerror.vmmErrorDialog.show_info
        call = gtkstub.bind(real, ui.tab.err, *args, **kwargs).arguments
        shown.append((call["modal"], ui.consoles()))

    monkeypatch.setattr(ui.tab.err, "show_info", show_info)
    ui.act("setup-start")
    ui.settle()
    assert shown == [(False, [])]
    assert ui.consoles()[-1] == ("show", "win11-a")


def test_bluevm_setup_ui_start_blocked(make, monkeypatch):
    """
    A blocking item: no question and no start. The dialog has the problem
    and the way to fix it, and so has the page, already behind the dialog.
    """
    host = _one_vm()
    ui = make(host).open()
    assert not ui.sees("setup-blocking-box")
    ui.widget("setup-vadjustment").set_upper(1000)
    ui.widget("setup-vadjustment").set_value(90)
    host.items = [
        _item(detail="<i>Not</i> active & stopped", advice="Start it."),
        _item(STATUS_WARNING, "start-hugepages", title="Huge pages", detail="Too few."),
    ]
    behind = []
    val_err = ui.tab.err.val_err

    def show_val_err(*args, **kwargs):
        behind.append((ui.rows("setup-blocking"), ui.widget("setup-vadjustment").get_value()))
        return val_err(*args, **kwargs)

    monkeypatch.setattr(ui.tab.err, "val_err", show_val_err)
    ui.click("setup-start")
    ui.settle()
    assert behind == [(ui.rows("setup-blocking"), 0)]
    assert ui.dialogs.shown == []
    assert ui.jobs == []
    assert ui.calls("start_vm") == []
    hint = "The Setup tab lists what keeps the VM from starting, and how to fix it."
    assert ui.errors() == [
        (
            "val_err",
            "The VM cannot start yet.",
            "Network 'default': <i>Not</i> active & stopped\n\nHow to fix: Start it.\n\n" + hint,
            "Start VM",
        )
    ]
    assert [name for name, _text in ui.rows("setup-blocking")] == ["Error: Network 'default'"]
    assert ui.widget("setup-vadjustment").get_value() == 0
    assert ui.line() == IDLE_LINE
    assert ui.focus() == "setup-start"
    # The user fixed it
    host.items = []
    ui.act("setup-start")
    ui.settle()
    assert len(ui.calls("start_vm")) == 1
    assert host.dom(VM_A).isActive()


def test_bluevm_setup_ui_start_cancel(make):
    """
    Cancel starts nothing, and the page can be used again. It shows what the
    check found: nothing keeps the VM from starting any more.
    """
    host = _one_vm()
    host.items = [_item()]
    ui = make(host).open()
    assert ui.rows("setup-blocking") != []
    host.items = []
    ui.act("setup-start", response=False)
    ui.settle()
    assert ui.rows("setup-blocking") == []
    assert len(ui.dialogs.shown) == 1
    assert ui.jobs == []
    assert ui.calls("start_vm") == []
    assert ui.consoles() == []
    assert ui.errors() == []
    assert ui.line() == IDLE_LINE
    assert ui.can_use("setup-start")
    assert ui.focus() == "setup-start"
    assert _rec(ui.engine).windows == 1


def test_bluevm_setup_ui_start_check_fails(make):
    """The check itself fails: the page says so, and Try Again checks again"""
    host = _one_vm()
    ui = make(host).open()
    host.fail["run_host_checks"] = [libvirt_error(message="no answer")]
    ui.click("setup-start")
    ui.settle()
    assert ui.line()[1:] == (
        "dialog-error",
        "blueVM could not check the host: no answer\n"
        "Click Try Again. If it fails again, %s has the details." % LOG_FILE,
    )
    assert ui.dialogs.shown == []
    ui.dialogs.answers = [(True, False)]
    assert _rec(ui.conn).caps_invalidated == 1
    ui.click("setup-retry")
    # The user may have changed the host since
    assert _rec(ui.conn).caps_invalidated == 2
    assert ui.line() == CHECKING_LINE
    ui.settle()
    assert len(ui.calls("start_vm")) == 1
    assert ui.consoles()[-1] == ("show", "win11-a")


def test_bluevm_setup_ui_start_window_closed(make):
    """
    The user closes the window while the host is checked: no question and no
    message come out of nowhere, and nothing starts
    """
    host = _one_vm()
    ui = make(host).open()
    for items in ([], [_item()]):
        host.items = items
        ui.click("setup-start")
        ui.topwin.hide()
        ui.settle()
        assert ui.dialogs.shown == []
        assert ui.errors() == []
        assert ui.calls("start_vm") == []
        ui.open()
        assert ui.line() == IDLE_LINE
        assert ui.can_use("setup-start")
        assert ui.sees("setup-blocking-box") == bool(items)


def test_bluevm_setup_ui_start_reads_the_record(make):
    """
    The start gets the record that the VM has now: with an older one that
    has no steps, it would reset the firmware variables of Windows
    """
    host = _one_vm()
    ui = make(host).open()
    host.answer(VM_A, STEP_START_INSTALL, VALUE_DONE)
    ui.dialogs.meanwhile = lambda: host.answer(VM_A, "boot-from-dvd", VALUE_DONE)
    ui.act("setup-start")
    ui.settle()
    assert STEP_START_INSTALL in ui.calls("evaluate_start_gate")[-1]["record"].steps
    (call,) = ui.calls("start_vm")
    assert list(call["record"].steps) == [STEP_START_INSTALL, "boot-from-dvd"]


def test_bluevm_setup_ui_stored_devices(make):
    """
    While the VM runs, the page shows what the next start will use: another
    program gave the finalized VM an emulated display again
    """
    host = _one_vm(STAGE_TESTING)
    host.dom(VM_A).create()
    ui = make(host).open()
    assert ui.stage() == STAGE_TESTING
    guest = host.guest(VM_A)
    assert guest.devices.video[0].model == "none"
    guest.devices.video[0].model = "vga"
    host.conn.defineXML(guest.get_xml())
    ui.open()
    assert ui.stage() == STAGE_FINALIZE
    assert ui.sees("setup-finalize")


@pytest.mark.parametrize("record", ["", "no record", "<provisioning/>"])
def test_bluevm_setup_ui_start_without_record(make, record):
    """The record is gone or damaged meanwhile: no start, and the page says why"""
    host = _one_vm()
    ui = make(host).open()
    if record:
        host.plant(VM_A, record if record.startswith("<") else "<provisioning>x</provisioning>")
    else:
        host.dom(VM_A).setMetadata(
            libvirt.VIR_DOMAIN_METADATA_ELEMENT,
            None,
            PROVISIONING_PREFIX,
            PROVISIONING_XMLNS,
            libvirt.VIR_DOMAIN_AFFECT_CONFIG,
        )
    ui.click("setup-start")
    ui.settle()
    assert ui.dialogs.shown == []
    assert ui.calls("start_vm") == []
    text = "This VM has no setup record." if not record else "The setup record is not valid"
    assert "blueVM could not check the host: " + text in ui.line()[2]
    assert "setup-start" not in ui.buttons()
    assert ui.can_use("setup-reset")


# The hook of blueVM refuses a start: longer than what a dialog shows
_HOOK_ERROR = (
    "Hook script execution failed: internal error: Child process (%s /etc/libvirt/hooks/qemu.d/"
    "bluevm win11-a prepare begin -) unexpected exit status 1: blueVM hook: the memory is full: "
    "close applications." % ("LC_ALL=C " * 50)
)


@pytest.mark.parametrize(
    ("error", "summary", "details", "shown"),
    [
        (
            ActionError("The VM did not start.", "QEMU: <b>no</b> & more\n\nRun the check again."),
            "The VM did not start.",
            "QEMU: <b>no</b> & more\n\nRun the check again.",
            "QEMU: <b>no</b> & more\n\nRun the check again.",
        ),
        (
            ActionError("The VM did not start.", "QEMU " * 200 + "\n\nRun the check again."),
            "The VM did not start.",
            "QEMU " * 200 + "\n\nRun the check again.",
            "Open Details for the reason.\n\nRun the check again.",
        ),
        (
            ActionError("The VM did not start.", "QEMU " * 200),
            "The VM did not start.",
            "QEMU " * 200,
            "Open Details for the reason.",
        ),
        (
            ActionError("The VM did not start.", _HOOK_ERROR + "\nMore\n\nNot saved."),
            "The VM did not start.",
            _HOOK_ERROR + "\nMore\n\nNot saved.",
            "The memory is full: close applications.",
        ),
        (ActionError("The VM is already running."), "The VM is already running.", "", None),
        (NotBlueVMError("Not a blueVM VM."), "Not a blueVM VM.", "", None),
        (RecordError("The record is gone."), "The record is gone.", "", None),
    ],
    ids=["short", "long", "long-alone", "hook", "no-details", "not-bluevm", "no-record"],
)
def test_bluevm_setup_ui_start_fails(make, error, summary, details, shown):
    """
    A start that fails: the dialog has the reason and the next step, and no
    console window opens (T-02). Of a refusal of the hook it shows what the
    hook says, and Details has everything (gui-3).
    """
    host = _one_vm()
    host.fail["start_vm"] = [error]
    ui = make(host).open()
    ui.widget("setup-vadjustment").set_upper(1000)
    ui.widget("setup-vadjustment").set_value(90)
    ui.act("setup-start")
    ui.settle()
    ((method, text, long_text, _title, *text2),) = ui.errors()
    assert (method, text) == ("show_err", summary)
    # The dialog puts the summary before details that do not have it
    assert long_text == "%s\n\n%s" % (summary, details)
    assert "Traceback" not in long_text
    assert text2 == ([shown] if shown else [])
    assert ui.consoles() == []
    assert len(ui.calls("start_vm")) == 1
    assert _rec(ui.engine).windows == 1
    assert ui.line() == IDLE_LINE
    assert ui.can_use("setup-start")
    assert ui.focus() == "setup-start"
    # The error of the record is at the top of the page
    assert ui.widget("setup-vadjustment").get_value() == 0


def test_bluevm_setup_ui_start_fails_after_a_success(make):
    """The success of the action before does not count: no console window opens"""
    host = _one_vm()
    ui = make(host).open()
    ui.act("setup-start")
    ui.settle()
    ui.act("setup-force-off")
    ui.settle()
    before = ui.consoles()
    assert before[-1] == ("show", "win11-a")
    host.fail["start_vm"] = [ActionError("The VM did not start.")]
    ui.act("setup-start")
    ui.settle()
    assert ui.errors()[-1][:2] == ("show_err", "The VM did not start.")
    assert ui.consoles() == before


def test_bluevm_setup_ui_start_unexpected_error(make, caplog):
    """
    An error that nobody expected: the dialog names the action, says to try
    again, and its details are the text for a bug report
    """
    host = _one_vm()
    host.fail["start_vm"] = [RuntimeError("<b>lost</b>"), ZeroDivisionError()]
    ui = make(host).open()
    for name in ("<b>lost</b>", "ZeroDivisionError"):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="virtinst"):
            ui.act("setup-start")
            ui.settle()
        method, summary, details, _title, text2 = ui.errors()[-1]
        assert (method, summary) == ("show_err", "blueVM could not start the VM: " + name)
        assert "Traceback" in details
        assert text2 == ("Try again. If it fails again, Details has the text for a bug report.")
        assert [record for record in caplog.records if record.exc_info] != []
        assert ui.consoles() == []
        assert ui.can_use("setup-start")
    assert _rec(ui.engine).windows == 1


HOST_CHANGED = GateChanged(StartGate([_item(STATUS_WARNING)]))


def test_bluevm_setup_ui_start_gate_changed(make):
    """
    The host changed after the question: the page checks the VM and the host
    again, and asks again, with what is new in both. It opens no console
    window before.
    """
    host = _one_vm()
    host.fail["start_vm"] = [HOST_CHANGED]
    ui = make(host).open()

    def changed():
        host.items = [_item(STATUS_WARNING, "iommu", title="IOMMU", detail="New.")]
        guest = host.guest(VM_A)
        guest.memory = guest.currentMemory = 4 * 1024 * 1024
        host.conn.defineXML(guest.get_xml())
        ui.dialogs.meanwhile = None

    ui.dialogs.meanwhile = changed
    ui.act("setup-start")
    ui.work()
    gtkstub.run_job(ui.jobs)
    # That is no error, and nothing else can start meanwhile
    assert ui.errors() == []
    assert ui.consoles() == []
    assert ui.line() == CHECKING_LINE
    assert not ui.can_use("setup-start")
    assert _rec(ui.conn).caps_invalidated == 2
    ui.dialogs.answers = [(True, False)]
    ui.settle()
    first, second = ui.dialogs.shown
    assert HOST_CHANGED.message not in first.details
    assert "24 GiB of memory is locked" in first.details
    assert "The host keeps about 7.0 GiB." in first.details
    assert second.text == first.text
    assert second.details.startswith(HOST_CHANGED.message + "\n\n")
    assert "IOMMU: New." in second.details
    assert "4 GiB of memory is locked" in second.details
    assert "The host keeps about 27.0 GiB." in second.details
    assert [call["shown_gate"] for call in ui.calls("start_vm")] == host.gates[1:3]
    assert ui.consoles()[-1] == ("show", "win11-a")
    assert _rec(ui.engine).windows == 1
    # The next start is a new one
    ui.act("setup-force-off")
    ui.settle()
    ui.act("setup-start", response=False)
    ui.settle()
    assert HOST_CHANGED.message not in ui.dialogs.shown[-1].details


def test_bluevm_setup_ui_start_gate_changed_blocked(make):
    """By then the VM cannot start any more: no second question, but what blocks it"""
    host = _one_vm()
    host.fail["start_vm"] = [HOST_CHANGED]
    ui = make(host).open()
    ui.act("setup-start")
    ui.work()
    host.items = [_item()]
    ui.settle()
    assert len(ui.dialogs.shown) == 1
    assert len(ui.calls("start_vm")) == 1
    assert [call[:2] for call in ui.errors()] == [("val_err", "The VM cannot start yet.")]
    assert ui.rows("setup-blocking") != []
    assert ui.can_use("setup-start")


def test_bluevm_setup_ui_start_gate_changed_check_fails(make):
    """The second check fails: Try Again leads to the second question"""
    host = _one_vm()
    host.fail["start_vm"] = [HOST_CHANGED]
    ui = make(host).open()
    ui.act("setup-start")
    ui.work()
    host.fail["run_host_checks"] = [RuntimeError("no answer")]
    ui.settle()
    assert "blueVM could not check the host: no answer" in ui.line()[2]
    assert len(ui.dialogs.shown) == 1
    ui.dialogs.answers = [(True, False)]
    ui.click("setup-retry")
    ui.settle()
    assert ui.dialogs.shown[1].details.startswith(HOST_CHANGED.message)
    assert len(ui.calls("start_vm")) == 2
    assert host.dom(VM_A).isActive()


def test_bluevm_setup_ui_start_gate_changed_cancel(make):
    """Cancel in the second question: no start"""
    host = _one_vm()
    ui = make(host).open()
    host.fail["start_vm"] = [HOST_CHANGED]
    ui.act("setup-start")
    ui.work()
    ui.dialogs.answers = [(False, False)]
    ui.settle()
    assert len(ui.dialogs.shown) == 2
    assert len(ui.calls("start_vm")) == 1
    assert ui.consoles() == []
    assert ui.line() == IDLE_LINE
    assert ui.can_use("setup-start")
    assert ui.focus() == "setup-start"


def test_bluevm_setup_ui_start_gate_changed_window_closed(make):
    """
    The user closed the window meanwhile: no question comes out of nowhere,
    and nothing starts. The page is ready when it opens again.
    """
    host = _one_vm()
    ui = make(host).open()
    host.fail["start_vm"] = [HOST_CHANGED]
    ui.act("setup-start")
    ui.work()
    ui.topwin.hide()
    ui.settle()
    assert len(ui.dialogs.shown) == 1
    assert len(ui.calls("start_vm")) == 1
    assert ui.errors() == []
    ui.open()
    assert ui.can_use("setup-start")
    assert ui.line() == IDLE_LINE


def test_bluevm_setup_ui_start_remote(make):
    """
    On a remote host the start needs the tick that the user checked it. OK
    without the tick says so, and starts nothing.
    """
    ui = make(_one_vm(variant=VARIANT_REMOTE)).open()
    ui.act("setup-start")
    ui.settle()
    (dialog,) = ui.dialogs.shown
    assert dialog.checkbox.startswith("I checked on the remote host that it keeps its own display")
    assert ui.calls("start_vm") == []
    assert ui.jobs == []
    assert ui.errors() == [
        (
            "val_err",
            "The VM was not started.",
            "Check the remote host first. Then click Start Windows Installation again and tick "
            "the box.",
            "Start VM",
        )
    ]
    assert ui.can_use("setup-start")
    assert ui.focus() == "setup-start"
    # Cancel needs no word about the tick
    ui.act("setup-start", response=False, tick=True)
    ui.settle()
    assert ui.calls("start_vm") == []
    assert len(ui.errors()) == 1

    ui.act("setup-start", tick=True)
    ui.settle()
    (call,) = ui.calls("start_vm")
    assert call["acknowledged"] is True
    assert call["shown_gate"].needs_ack
    assert ui.consoles()[-1] == ("show", "win11-a")


def test_bluevm_setup_ui_start_real_gate(make, tmp_path):
    """
    With the real start gate: a GPU on a host driver blocks the start, with
    the texts of the model. On vfio-pci the VM starts.
    """
    host = _one_vm()
    host.tree = FakeHostTree(tmp_path / "host", free_pages=12288)
    host.tree.fixture_device(GPU, "nouveau", "0")
    host.tree.fixture_device(GPU_AUDIO, "snd_hda_intel")
    ui = make(host).open()
    # gui-9: one row for the card, by its name, with the command
    ((name, text),) = ui.rows("setup-blocking")
    assert name.endswith("NVIDIA GeForce RTX 3070 Ti (0000:01:00)")
    problems = [
        "The host driver nouveau uses 0000:01:00.0, and libvirt does not take it for this VM.",
        "The host driver snd_hda_intel uses 0000:01:00.1, and libvirt does not take it for this "
        "VM.",
    ]
    fix = (
        "How to fix: Run 'sudo bluevm-host setup-vfio' in a terminal, then restart the computer. "
        "The blueVM guide explains the step in 'Prepare the GPU for the VM'."
    )
    assert text == "\n".join([*problems, fix])
    ui.click("setup-start")
    ui.settle()
    ((method, text, blocked, _title),) = ui.errors()
    assert (method, text) == ("val_err", "The VM cannot start yet.")
    # The dialog has all of it
    assert blocked == "\n\n".join(
        [
            "NVIDIA GeForce RTX 3070 Ti (0000:01:00): " + "\n".join(problems),
            fix,
            "The Setup tab lists what keeps the VM from starting, and how to fix it.",
        ]
    )
    assert len(blocked) <= 512
    assert ui.dialogs.shown == []

    host.tree.fixture_device(GPU, "vfio-pci", "0")
    host.tree.fixture_device(GPU_AUDIO, "vfio-pci")
    ui.act("setup-start")
    ui.settle()
    assert host.gates[-1].blocking == []
    assert len(ui.calls("start_vm")) == 1
    assert not ui.sees("setup-blocking-box")


def test_bluevm_setup_ui_iso_gone(make, tmp_path):
    """The page names an ISO of the record that is gone before the user clicks Start"""
    host = _on_ready_host(_one_vm(), tmp_path)
    host.conn.storageVolLookupByPath(WINDOWS_ISO).delete()
    ui = make(host).open()
    ((name, text),) = ui.rows("setup-blocking")
    assert name == "Error: DVD drive sda"
    assert "The Windows ISO %s is gone." % WINDOWS_ISO in text


def test_bluevm_setup_ui_fix_access(make, tmp_path):
    """
    gui-10: QEMU cannot open files of the VM. The page says so before the
    start. One button opens the folders after the question of the wizard,
    the record keeps the way back, and the page checks again.
    """
    host, (disk, iso) = _with_closed_folders(_one_vm(), tmp_path)
    ui = make(host).open()
    ((name, text),) = ui.rows("setup-blocking")
    assert name == "Error: Disk vda, DVD drive sda"
    assert text.split("\n") == [
        "QEMU runs as user qemu and cannot open %s, because it may not search these folders: "
        "/home/user, /home/user/VMs." % disk,
        "QEMU runs as user qemu and cannot open %s, because it may not search these folders: "
        "/home/user." % iso,
        "How to fix: Click Fix Permissions to let QEMU search these folders.",
    ]
    assert _button_label(ui.widget("setup-fix-access")) == "Fix _Permissions..."

    ui.act("setup-fix-access", response=False)
    ui.settle()
    (dialog,) = ui.dialogs.shown
    problems = host.gates[-1].access_problems
    assert [problem.path for problem in problems] == [disk, iso]
    assert dialog.text == "Let QEMU read %s, %s?" % (disk, iso)
    assert dialog.details == "\n\n".join(wizard.access_fix_confirmation(problems, ()).details)
    # Nothing asks by itself here, so there is no question to switch off
    assert dialog.checkbox is None
    assert ui.calls("fix_access") == []
    assert ui.can_use("setup-fix-access")

    ui.act("setup-fix-access")
    assert ui.line() == (True, None, "Changing the folder permissions...")
    assert not ui.can_use("setup-fix-access")
    assert not ui.can_use("setup-start")
    ui.settle()
    (call,) = ui.calls("fix_access")
    assert call["problems"] == problems
    assert host.closed == {disk: [], iso: []}
    record = host.record(VM_A)
    assert record.access_fixes == [
        AccessFix("/home/user", "qemu"),
        AccessFix("/home/user/VMs", "qemu"),
    ]
    assert ui.errors() == []
    assert ui.line() == IDLE_LINE
    assert not ui.sees("setup-blocking-box")
    assert ui.focus() == "setup-start"
    assert ui.sees("setup-access-fixes")
    ui.widget("setup-access-fixes").set_expanded(True)
    lines = provisioning.access_fix_lines(record)
    assert ui.text("setup-access-fixes-text") == "\n\n".join(lines)
    ui.act("setup-start")
    ui.settle()
    assert host.dom(VM_A).isActive()


def test_bluevm_setup_ui_fix_access_at_start(make, tmp_path):
    """The folder closes while the page shows: Start finds it, and offers the same button"""
    host, (_disk, iso) = _with_closed_folders(_one_vm(), tmp_path)
    closed, host.closed = host.closed, {}
    ui = make(host).open()
    assert not ui.sees("setup-fix-access")
    host.closed = {iso: closed[iso]}
    ui.click("setup-start")
    ui.work()
    ((method, text, blocked, _title),) = ui.errors()
    assert (method, text) == ("val_err", "The VM cannot start yet.")
    assert "How to fix: Click Fix Permissions to let QEMU search these folders." in blocked
    # Already behind the dialog
    assert ui.sees("setup-fix-access")
    ui.settle()
    ui.act("setup-fix-access")
    ui.settle()
    assert host.record(VM_A).access_fixes == [AccessFix("/home/user", "qemu")]
    assert not ui.sees("setup-fix-access")


def test_bluevm_setup_ui_fix_access_fails(make, tmp_path):
    """
    A folder of another user stays closed: the page has the command for it,
    and the record has only what blueVM changed
    """
    host, _paths = _with_closed_folders(_one_vm(), tmp_path)
    host.denied = {"/home/user/VMs": "Operation not permitted"}
    ui = make(host).open()
    ui.act("setup-fix-access")
    ui.settle()
    summary = "blueVM could not open every folder for QEMU."
    assert ui.errors() == [
        (
            "show_err",
            summary,
            summary + "\n\nRun this in a terminal:\n\n"
            "sudo setfacl --modify user:qemu:x /home/user/VMs\n\n"
            "/home/user/VMs: Operation not permitted",
            "",
            "Open Details and run the command there in a terminal. Then start the VM on this page.",
        )
    ]
    assert host.record(VM_A).access_fixes == [AccessFix("/home/user", "qemu")]
    ((name, text),) = ui.rows("setup-blocking")
    assert name == "Error: Disk vda"
    assert "folders: /home/user/VMs." in text
    assert ui.can_use("setup-fix-access")

    # The command is for a shell. A second try gives no second entry.
    host.denied = {"/home/user/My VMs; x": "no"}
    host.closed = {path: ["/home/user", "/home/user/My VMs; x"] for path in host.closed}
    ui.open()
    ui.act("setup-fix-access")
    ui.settle()
    details = ui.errors()[-1][2]
    assert "\nsudo setfacl --modify user:qemu:x '/home/user/My VMs; x'\n" in details
    assert host.record(VM_A).access_fixes == [AccessFix("/home/user", "qemu")]


def test_bluevm_setup_ui_fix_access_not_stored(make, tmp_path):
    """The record cannot be written: the way back is in the message"""
    host, _paths = _with_closed_folders(_one_vm(), tmp_path)
    ui = make(host).open()
    host.fail["update_record"] = [libvirt_error(message="read only")]
    ui.act("setup-fix-access")
    ui.settle()
    ((method, summary, details, _title, _text2),) = ui.errors()
    assert method == "show_err"
    assert summary == (
        "blueVM changed the folder permissions, but could not store how to undo that."
    )
    assert "read only" in details
    for folder in ("/home/user", "/home/user/VMs"):
        assert "%s: blueVM let the user qemu search this folder." % folder in details
        assert "setfacl -x user:qemu %s," % folder in details
    assert not ui.sees("setup-fix-access")


def test_bluevm_setup_ui_fix_access_without_record(make, tmp_path):
    """Without a record there is no place for the way back: nothing changes"""
    host, _paths = _with_closed_folders(_one_vm(), tmp_path)
    ui = make(host).open()
    host.plant(VM_A, "<provisioning>x</provisioning>")
    ui.act("setup-fix-access")
    ui.settle()
    assert ui.calls("fix_access") == []
    ((method, summary, *_others),) = ui.errors()
    assert method == "show_err"
    assert summary.startswith("The setup record is not valid")
    # Without a Start button there is nothing to fix either
    assert not ui.sees("setup-fix-access")


def test_bluevm_setup_ui_host_keeps():
    """The memory that the host keeps, or nothing where the VM needs more than there is"""

    def keeps(host_mib, vm_kib):
        backend = types.SimpleNamespace(getInfo=lambda: ["x86_64", host_mib, 12, 0, 1, 1, 6, 2])
        return uisetup._host_keeps(backend, types.SimpleNamespace(memory=vm_kib))

    assert keeps(32768, 24 * 1024 * 1024) == "8 GiB"
    assert keeps(24576, 24 * 1024 * 1024) is None
    assert keeps(16384, 24 * 1024 * 1024) is None


#################
# Other actions #
#################

_VOLUME = CreatedVolume("default", "win.qcow2", "/bluevm-images/win.qcow2", EXISTING_DISK)


@pytest.mark.parametrize(
    ("stage", "active", "button", "name", "title", "busy", "focus"),
    [
        (
            STAGE_INSTALL,
            True,
            "setup-force-off",
            "force_off",
            "Force off 'win11-a'?",
            "Forcing off the VM...",
            "setup-start",
        ),
        (
            STAGE_FINALIZE,
            False,
            "setup-finalize",
            "apply_finalization",
            "Change the devices of 'win11-a'?",
            "Changing the devices of the VM...",
            "setup-start",
        ),
        (
            STAGE_TESTING,
            False,
            "setup-restore-display",
            "restore_setup_display",
            "Give 'win11-a' the emulated vga display again?",
            "Restoring the setup display...",
            "setup-finalize",
        ),
        (
            STAGE_INSTALL,
            False,
            "setup-start-over",
            "discard_vm",
            "Delete the VM 'win11-a'?",
            "Deleting the VM...",
            "setup-new",
        ),
    ],
    ids=["force-off", "finalize", "restore-display", "start-over"],
)
def test_bluevm_setup_ui_actions(make, stage, active, button, name, title, busy, focus):
    """
    Each action asks first. Cancel does nothing. OK runs the action in a
    job, while nothing else can be clicked, and the page shows the VM after
    it. An error shows with its reason, and the action can be tried again.
    The focus then goes to the button for the next thing to do.
    """
    host = _one_vm(stage)
    ui = make(host)
    ui.set_state(VM_A, active)
    ui.open()
    before = ui.buttons()
    ui.act(button, response=False)
    (dialog,) = ui.dialogs.shown
    assert dialog.text == title
    assert dialog.kind == (Gtk.MessageType.WARNING, Gtk.ButtonsType.OK_CANCEL)
    assert ui.jobs == []
    assert ui.tab._threads == []
    assert ui.calls(name) == []
    assert ui.buttons() == before

    # The first try fails
    host.fail[name] = [ActionError("It did not work.", "The reason.\n\nWhat to do.")]
    ui.act(button)
    assert ui.line() == (True, None, busy)
    assert not any(can_use for _label, can_use, _reason in ui.buttons().values())
    assert ui.can_answer() == []
    assert not ui.can_use("setup-vm-combo")
    assert _rec(ui.engine).windows == 2
    ui.settle()
    assert ui.errors() == [
        (
            "show_err",
            "It did not work.",
            "It did not work.\n\nThe reason.\n\nWhat to do.",
            "",
            "The reason.\n\nWhat to do.",
        )
    ]
    assert ui.buttons() == before
    assert ui.line() == IDLE_LINE
    assert ui.focus() == button
    assert _rec(ui.engine).windows == 1

    ui.act(button)
    ui.settle()
    assert len(ui.calls(name)) == 2
    call = ui.calls(name)[-1]
    assert call["conn"] is host.conn
    assert call["dom"].UUIDString() == VM_A
    assert call["record"].uuid == VM_A
    assert ui.line() == IDLE_LINE
    assert button not in ui.buttons()
    assert ui.focus() == focus
    # Only the VM that is gone needs a word
    deleted = ("show_info", "The VM 'win11-a' was deleted.", None, "")
    assert ui.errors()[1:] == ([deleted] if button == "setup-start-over" else [])
    assert _rec(ui.engine).windows == 1
    assert ui.consoles() == []


def test_bluevm_setup_ui_force_off(make):
    """
    Force Off says what it does. It also stops a VM whose record is not
    valid, or whose record another client changed.
    """
    host = _one_vm().show_static("win11-badrecord")
    ui = make(host)
    uuid = STATIC_UUIDS["win11-badrecord"]
    ui.set_state(uuid, True)
    ui.tab.select_vm(uuid)
    ui.open()
    ui.act("setup-force-off")
    ui.settle()
    assert "like pulling the power cable" in ui.dialogs.shown[0].details
    assert ui.calls("force_off")[0]["record"] is None
    assert not host.dom(uuid).isActive()
    assert ui.errors() == []
    assert ui.text("setup-state").startswith("The VM is shut off.")
    # The next thing to do has the focus
    assert ui.focus() == "setup-reset"


def test_bluevm_setup_ui_finalize(make):
    """
    Finalize shows the changes of the plan, and changes only what the user
    saw: the function gets the record of the page. What was in the question
    does not come again as a notice.
    """
    host = _one_vm(STAGE_FINALIZE)
    ui = make(host).open()
    plan = ui.tab._loaded.view.finalization
    record = ui.tab._loaded.record
    assert plan.changes != []
    host.notices = list(plan.notices) + ["Only <now>"]
    ui.act("setup-finalize")
    gtkstub.run_job(ui.jobs)
    details = ui.dialogs.shown[0].details
    for text in [change.text for change in plan.changes] + plan.notices:
        assert text in details
    assert "BitLocker" in details
    assert ui.calls("apply_finalization")[0]["record"] is record
    assert ui.errors() == [("show_info", "Only <now>", None, "")]
    ui.settle()
    assert ui.stage() == STAGE_TESTING
    assert ui.text("setup-state") == "Testing. The VM is shut off."
    assert ui.can_use("setup-restore-display")


def test_bluevm_setup_ui_finalize_direct(make):
    """In monitor mode the plan says why the emulated display stays, once"""
    host = _one_vm(STAGE_FINALIZE, looking_glass=False)
    ui = make(host).open()
    notices = ui.tab._loaded.view.finalization.notices
    assert notices != []
    host.notices = list(notices)
    ui.act("setup-finalize")
    ui.settle()
    assert notices[0] in ui.dialogs.shown[0].details
    assert ui.errors() == []


def test_bluevm_setup_ui_restore_display(make):
    """Restore Setup Display goes back to the finalize stage"""
    host = _one_vm(STAGE_TESTING)
    host.notices = ["A notice"]
    ui = make(host).open()
    record = ui.tab._loaded.record
    ui.act("setup-restore-display")
    ui.settle()
    assert "Finalize again afterwards." in ui.dialogs.shown[0].details
    # The one that the question was made from
    assert ui.calls("restore_setup_display")[0]["record"] is record
    assert ui.stage() == STAGE_FINALIZE
    assert ui.can_use("setup-finalize")
    assert ui.errors() == [("show_info", "A notice", None, "")]


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("win11-norecord", "Start a setup record for 'win11-norecord'?"),
        (
            "win11-mismatch",
            "Start a new setup record for 'win11-mismatch'? blueVM forgets the checklist answers.",
        ),
    ],
)
def test_bluevm_setup_ui_reset(make, name, title):
    """A new record, after the question: the checklist shows, without answers"""
    ui = make(_Host().show_static(name)).open()
    ui.act("setup-reset", response=False)
    assert ui.dialogs.shown[0].text == title
    assert ui.dialogs.shown[0].details == "The VM itself does not change."
    assert ui.calls("reset_record") == []
    ui.act("setup-reset")
    ui.settle()
    (call,) = ui.calls("reset_record")
    assert call["dom"].UUIDString() == STATIC_UUIDS[name]
    assert ui.vm_names() == [name]
    assert ui.sees("setup-checklist")
    assert ui.stage() == STAGE_INSTALL
    assert ui.can_use("setup-start")
    # An adopted record cannot show that Windows is not installed
    assert not ui.sees("setup-start-over")


@pytest.mark.parametrize("tick", [False, True])
def test_bluevm_setup_ui_start_over(make, monkeypatch, tick):
    """
    Start Over deletes the VM. The disk that blueVM created goes only with
    the tick, and virt-manager then reads its pool again. The page then
    shows the next VM, so the notice has the name of the one that is gone
    (gui-12).
    """
    refreshed = []
    monkeypatch.setattr(
        gtkstub.FakeConn,
        "get_pool_by_name",
        lambda _conn, name: types.SimpleNamespace(refresh=lambda: refreshed.append(name)),
        raising=False,
    )
    host = _one_vm(created_volume=_VOLUME)
    host.define("win11-b", VM_B, STAGE_DRIVERS)
    host.notices = ["Kept <something>"]
    host.may_remain = ["/nvram/<a>.fd", "the TPM state"]
    ui = make(host).open()
    record = ui.tab._loaded.record
    ui.act("setup-start-over", tick=tick)
    gtkstub.run_job(ui.jobs)
    (dialog,) = ui.dialogs.shown
    assert dialog.checkbox == ("Also delete the disk volume blueVM created: %s" % _VOLUME.path)
    assert "its firmware variables (NVRAM) and its TPM state" in dialog.details
    (call,) = ui.calls("discard_vm")
    assert call["delete_volume"] is tick
    # The record of the question: it names the volume to delete
    assert call["record"] is record
    assert record.created_volume == _VOLUME
    # The main window should drop the VM soon
    assert _rec(ui.conn).priority_ticks == [{"pollvm": True}]
    assert ui.errors() == [
        (
            "show_info",
            "The VM 'win11-a' was deleted.",
            "Kept <something>\n\nThis may remain on the host: /nvram/<a>.fd, the TPM state",
            "",
        )
    ]
    ui.settle()
    assert refreshed == ([_VOLUME.pool] if tick else [])
    assert ui.vm_names() == ["win11-b"]
    assert ui.text("setup-state").startswith("Drivers and updates. ")
    # The connection sees it later
    ui.remove_vm(VM_A)
    ui.settle()
    assert ui.vm() == VM_B


def test_bluevm_setup_ui_start_over_own_disk(make):
    """A disk that the user chose: no tick, and it is never deleted"""
    ui = make(_one_vm()).open()
    ui.act("setup-start-over")
    ui.settle()
    (dialog,) = ui.dialogs.shown
    assert dialog.checkbox is None
    assert "blueVM never deletes disk images you chose yourself." in dialog.details
    assert ui.calls("discard_vm")[0]["delete_volume"] is False
    assert ui.errors() == [("show_info", "The VM 'win11-a' was deleted.", None, "")]
    assert ui.sees("setup-empty")
    assert ui.buttons() == {}


def test_bluevm_setup_ui_start_over_access(make, monkeypatch):
    """
    gui-11: the folders that Fix Permissions opened stay open, so the notice
    has the commands to undo that, in one piece
    """
    host = _one_vm(access_fixes=[AccessFix("/home/user/%s" % name, "qemu") for name in "ab"])
    host.notices = ["The disk was kept."]
    host.may_remain = ["the TPM state"]
    lines = provisioning.access_fix_lines(host.record(VM_A))
    shown = []
    show_err = gtkstub.FakeErr.show_err

    def record_err(err, *args, **kwargs):
        shown.append(kwargs)
        return show_err(err, *args, **kwargs)

    monkeypatch.setattr(gtkstub.FakeErr, "show_err", record_err)
    ui = make(host).open()
    ui.act("setup-start-over")
    ui.settle()
    ((method, text, details, _title, more),) = ui.errors()
    assert (method, text) == ("show_err", "The VM 'win11-a' was deleted.")
    others = ["The disk was kept.", "This may remain on the host: the TPM state"]
    # What Details is for comes first there, and nobody has to scroll to it
    assert details == "\n\n".join([*lines, text, *others])
    assert "setfacl -x user:qemu /home/user/b, and chmod o-x /home/user/b" in details
    opened = (
        "QEMU can still search the folders that Fix Permissions opened. Open Details for the "
        "commands that undo this."
    )
    assert more == "\n\n".join([*others, opened])
    # It is no error, and the user goes on without an answer to it
    ((kind, modal),) = [(call["dialog_type"], call["modal"]) for call in shown]
    assert (kind, modal) == (Gtk.MessageType.INFO, False)
    assert ui.sees("setup-empty")


def test_bluevm_setup_ui_start_over_refused(make):
    """
    The stored record says now that Windows is installed: the refusal of
    the model shows, and the page shows the new record
    """
    host = _one_vm()
    ui = make(host).open()
    host.answer(VM_A, "windows-installed", VALUE_DONE)
    host.fail["discard_vm"] = [
        ActionError("The setup record stored in this VM does not allow Start Over.")
    ]
    ui.act("setup-start-over")
    ui.settle()
    assert ui.errors()[0][1] == "The setup record stored in this VM does not allow Start Over."
    assert not ui.sees("setup-start-over")
    assert ui.answer("windows-installed")


def test_bluevm_setup_ui_connection_lost_in_a_dialog(make):
    """The connection goes away while a question is open: OK does nothing any more"""
    ui = make(_one_vm()).open()
    ui.dialogs.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.act("setup-start-over")
    ui.settle()
    assert ui.jobs == []
    assert ui.calls("discard_vm") == []
    assert ui.line()[2].startswith("The connection is not active.")

    ui.set_conn_state("active")
    ui.settle()
    ui.dialogs.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.act("setup-start")
    ui.settle()
    assert ui.calls("start_vm") == []
    assert ui.line()[2].startswith("The connection is not active.")
    assert ui.errors() == []


@pytest.mark.parametrize("tick", [False, True])
def test_bluevm_setup_ui_connection_back_in_a_dialog(make, tick):
    """
    The connection was lost while the question was open, but it is back when
    the user answers: the answer counts, also while the page shows no VM
    """
    ui = make(_one_vm(variant=VARIANT_REMOTE)).open()

    def lost_and_back():
        ui.set_conn_state("disconnected")
        ui.set_conn_state("active")
        assert not ui.sees("setup-start")

    ui.dialogs.meanwhile = lost_and_back
    ui.act("setup-start", tick=tick)
    ui.settle()
    messages = [] if tick else [("val_err", "The VM was not started.")]
    assert [call[:2] for call in ui.errors()] == messages
    assert len(ui.calls("start_vm")) == int(tick)
    assert ui.can_use("setup-start") != tick
    assert ui.line() == IDLE_LINE


def test_bluevm_setup_ui_vm_gone_in_a_dialog(make):
    """The VM is deleted while a question is open: OK does not act on the next VM"""
    host = _two_vms()
    ui = make(host).open()

    def deleted():
        host.dom(VM_A).undefine()
        ui.remove_vm(VM_A)
        ui.settle()

    ui.dialogs.meanwhile = deleted
    ui.act("setup-start-over")
    assert ui.vm() == VM_B
    assert ui.jobs == []
    assert ui.calls("discard_vm") == []


@pytest.mark.parametrize("button", ["setup-start", "setup-start-over"])
def test_bluevm_setup_ui_cleanup_in_a_dialog(make, button):
    """The connection is removed while a question is open: nothing runs"""
    ui = make(_one_vm()).open()
    ui.dialogs.meanwhile = ui.tab.cleanup
    ui.act(button)
    ui.settle()
    assert ui.jobs == []
    assert ui.calls("start_vm") + ui.calls("discard_vm") == []
    assert ui.tab.conn is None


def test_bluevm_setup_ui_action_ends_without_connection(make):
    """
    The connection closes, or is removed, while an action runs: its end
    opens nothing, and the app may exit again
    """
    host = _two_vms()
    ui = make(host).open()
    ui.act("setup-start")
    ui.work()
    ui.set_conn_state("disconnected")
    ui.settle()
    assert len(ui.calls("start_vm")) == 1
    assert _rec(ui.engine).windows == 1
    assert ui.consoles() == []
    assert ui.line()[2].startswith("The connection is not active.")

    # Removed: also the error of an action has no window any more
    host.dom(VM_A).destroy()
    for error in (None, ActionError("It did not work."), RuntimeError("Lost")):
        ui = make(host).open()
        ui.choose_vm(VM_B)
        ui.settle()
        host.fail["start_vm"] = [error] if error else []
        ui.act("setup-start")
        ui.work()
        ui.tab.cleanup()
        gtkstub.run_job(ui.jobs)
        assert _rec(ui.engine).windows == 1
        assert ui.consoles() == []
        assert ui.errors() == []
        if host.dom(VM_B).isActive():
            host.dom(VM_B).destroy()


def _start_and_reconnect(ui):
    """
    Start the VM. The connection is lost and comes back while the job still
    runs: the job.
    """
    ui.act("setup-start")
    ui.work()
    start = ui.jobs.pop()
    ui.set_conn_state("disconnected")
    ui.set_conn_state("active")
    ui.settle()
    assert ui.line() == IDLE_LINE
    assert ui.can_use("setup-start")
    return start


def test_bluevm_setup_ui_action_outlives_the_connection(make):
    """The connection was lost and is back before the VM runs: its console window opens"""
    ui = make(_one_vm()).open()
    start = _start_and_reconnect(ui)
    gtkstub.run_job([start])
    ui.settle()
    assert ui.consoles()[-1] == ("show", "win11-a")
    assert ui.text("setup-state") == "Install Windows. The VM is running."
    assert ui.line() == IDLE_LINE
    assert _rec(ui.engine).windows == 1


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (None, ("show_info", "Started")),
        (HOST_CHANGED, None),
        (ActionError("The VM did not start."), ("show_err", "The VM did not start.")),
    ],
    ids=["started", "host-changed", "failed"],
)
def test_bluevm_setup_ui_two_actions(make, error, message):
    """
    The user goes on with another VM while a start from before still runs.
    Each action ends with its own result, and the page stays busy until the
    second one ended.
    """
    host = _two_vms()
    host.define("win11-c", VM_C)
    host.fail["start_vm"] = [error] if error else []
    ui = make(host).open()
    start = _start_and_reconnect(ui)
    ui.choose_vm(VM_C)
    ui.settle()
    ui.act("setup-start-over")
    assert _rec(ui.engine).windows == 3
    host.notices = ["Started"]
    gtkstub.run_job([start])
    messages = [message] if message else []
    assert [call[:2] for call in ui.errors()] == messages
    consoles = [name for method, name in ui.consoles() if method == "show"]
    assert consoles == ([] if error else ["win11-a"])
    assert ui.line() == (True, None, "Deleting the VM...")
    assert ui.tab._threads == []
    assert not any(can_use for _label, can_use, _reason in ui.buttons().values())
    assert _rec(ui.engine).windows == 2

    host.notices = []
    ui.settle()
    deleted = ("show_info", "The VM 'win11-c' was deleted.")
    assert [call[:2] for call in ui.errors()] == [*messages, deleted]
    # Neither asked again
    assert len(ui.dialogs.shown) == 2
    assert ui.vm_names() == ["win11-a", "win11-b"]
    assert ui.line() == IDLE_LINE
    assert _rec(ui.engine).windows == 1


def test_bluevm_setup_ui_action_ends_during_an_answer(make):
    """The same while an answer is stored: the user still learns that it was not"""
    host = _two_vms()
    ui = make(host).open()
    start = _start_and_reconnect(ui)
    ui.choose_vm(VM_B)
    ui.settle()
    host.fail["update_record"] = [RuntimeError("no answer")]
    ui.tick("guest-tools")
    gtkstub.run_job([start])
    assert ui.line() == SAVING_LINE
    ui.settle()
    assert "blueVM could not save your answer: no answer" in ui.line()[2]
    assert ui.can_use("setup-retry")
    assert not ui.answer("guest-tools")


def test_bluevm_setup_ui_engine_counter(make, monkeypatch):
    """The app may exit after an action, also when showing its result fails"""
    ui = make(_one_vm()).open()

    def fail(_uuid, _result):
        raise RuntimeError("no window")

    monkeypatch.setattr(ui.tab, "_started", fail)
    ui.act("setup-start")
    ui.work()
    assert _rec(ui.engine).windows == 2
    with pytest.raises(RuntimeError, match="no window"):
        gtkstub.run_job(ui.jobs)
    assert _rec(ui.engine).windows == 1


###############
# The console #
###############


def test_bluevm_setup_ui_console(make):
    """Open Console shows the window of the VM on its console page"""
    ui = make(_two_vms())
    ui.set_state(VM_B, True)
    ui.open()
    ui.choose_vm(VM_B)
    ui.settle()
    ui.click("setup-console")
    assert ui.consoles() == [
        ("get_instance", "win11-b"),
        ("activate_console_page", "win11-b"),
        ("show", "win11-b"),
    ]
    assert ui.dialogs.shown == []


def test_bluevm_setup_ui_console_without_picture(make):
    """
    gui-13: the VM runs without an emulated display. Open Console asks
    first, because the console would only take the keyboard and the mouse
    away from Looking Glass.
    """
    host = _one_vm(STAGE_DONE)
    ui = make(host)
    ui.set_state(VM_A, True)
    # Another program gave the VM a display for its next start
    guest = host.guest(VM_A)
    guest.devices.video[0].model = "vga"
    host.conn.defineXML(guest.get_xml())
    ui.open()
    ui.act("setup-console", response=False)
    (dialog,) = ui.dialogs.shown
    assert dialog.text == "Open the console of 'win11-a'?"
    assert dialog.details == "\n\n".join(provisioning.console_confirmation(guest).details)
    assert ui.consoles() == []
    ui.act("setup-console")
    assert ui.consoles()[-1] == ("show", "win11-a")

    # The connection is lost while the question shows
    ui.dialogs.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.act("setup-console")
    ui.settle()
    assert len(ui.consoles()) == 3


def test_bluevm_setup_ui_console_later(make):
    """
    The connection did not see the new VM yet: it looks now, and the console
    window opens as soon as it has the VM, once
    """
    host = _one_vm()
    ui = make(host)
    vm = ui.vms[VM_A]
    _rec(ui.conn).vms.remove(vm)
    ui.open()
    ui.act("setup-start")
    ui.settle()
    assert host.dom(VM_A).isActive()
    assert ui.consoles() == []
    # The second one is for a VM that the connection does not have
    assert _rec(ui.conn).priority_ticks == [
        {"pollvm": True, "stats_update": True},
        {"pollvm": True},
    ]
    host.define("win11-c", VM_C)
    ui.add_vm(VM_C)
    ui.settle()
    assert ui.consoles() == []
    ui.add_vm(VM_A)
    assert ui.consoles()[-1] == ("show", "win11-a")
    ui.settle()
    assert ui.consoles()[1:] == [("activate_console_page", "win11-a"), ("show", "win11-a")]
    ui.remove_vm(VM_A)
    ui.add_vm(VM_A)
    assert len(ui.consoles()) == 3


def test_bluevm_setup_ui_console_later_lost(make):
    """The connection closes before it has the VM: no window opens when it is back"""
    ui = make(_one_vm())
    vm = ui.vms[VM_A]
    _rec(ui.conn).vms.remove(vm)
    ui.open()
    ui.act("setup-start")
    ui.settle()
    ui.set_conn_state("disconnected")
    ui.set_conn_state("active")
    ui.settle()
    gtkstub.add_vm(ui.conn, vm)
    ui.settle()
    assert ui.consoles() == []


def test_bluevm_setup_ui_console_refused(make, monkeypatch):
    """The VM window cannot be made: get_instance() says why, and nothing more happens"""
    ui = make(_one_vm())
    ui.set_state(VM_A, True)
    ui.open()
    monkeypatch.setattr(ui.vmwindow, "get_instance", classmethod(lambda cls, parent, vm: None))
    ui.click("setup-console")
    assert ui.consoles() == []


###########
# Signals #
###########


def test_bluevm_setup_ui_state_changed(make):
    """
    The VM on display starts or stops: the page reads it again. Another VM
    changes nothing, also the one that showed before (T-16).
    """
    ui = make(_two_vms()).open()
    ui.set_state(VM_A, True)
    ui.settle()
    assert ui.text("setup-state") == "Install Windows. The VM is running."
    ui.set_state(VM_B, True)
    assert ui.tab._idles == ui.tab._threads == []

    ui.choose_vm(VM_B)
    ui.settle()
    assert _rec(ui.vms[VM_A]).handlers == []
    ui.set_state(VM_A, False)
    assert ui.tab._idles == ui.tab._threads == []
    ui.set_state(VM_B, False)
    ui.settle()
    assert ui.text("setup-state") == "Drivers and updates. The VM is shut off."
    # One handler, however often the page was read
    ui.open()
    ui.open()
    assert len(_rec(ui.vms[VM_B]).handlers) == 1


def test_bluevm_setup_ui_vm_added_and_removed(make):
    """The list of VMs follows the connection, with one read for all signals of a moment"""
    host = _two_vms()
    ui = make(host).open()
    reads = len(ui.calls("list_setup_vms"))
    host.define("win11-c", VM_C)
    ui.add_vm(VM_C)
    ui.set_state(VM_A, True)
    ui.settle()
    assert ui.vm_names() == ["win11-a", "win11-b", "win11-c"]
    assert ui.vm() == VM_A
    assert len(ui.calls("list_setup_vms")) == reads + 1
    host.dom(VM_C).undefine()
    ui.remove_vm(VM_C)
    ui.settle()
    assert ui.vm_names() == ["win11-a", "win11-b"]


def test_bluevm_setup_ui_hidden(make):
    """A page that nobody sees reads nothing, and is up to date when it shows"""
    host = _two_vms()
    ui = make(host).open()
    reads = len(ui.calls("list_setup_vms"))
    ui.topwin.hide()
    ui.set_state(VM_A, True)
    ui.settle()
    assert len(ui.calls("list_setup_vms")) == reads
    ui.open()
    assert ui.text("setup-state") == "Install Windows. The VM is running."
    # Hidden between the signal and the main loop
    ui.set_state(VM_A, False)
    ui.topwin.hide()
    ui.settle()
    assert len(ui.calls("list_setup_vms")) == reads + 1


def test_bluevm_setup_ui_signal_while_busy(make):
    """
    A signal while an answer is stored or an action runs waits for its end:
    it does not end the busy state
    """
    ui = make(_one_vm()).open()
    ui.act("setup-start")
    ui.work()
    ui.set_state(VM_A, True)
    gtkstub.run_idle(ui.tab)
    assert ui.tab._threads == []
    assert ui.line() == STARTING_LINE
    assert not ui.can_use("setup-start")
    reads = len(ui.calls("list_setup_vms"))
    gtkstub.run_job(ui.jobs)
    # The page is read after the action anyway. A signal after that needs
    # one more read: the first one may be too old.
    assert len(ui.tab._threads) == 1
    ui.set_state(VM_A, False)
    gtkstub.run_idle(ui.tab)
    assert len(ui.tab._threads) == 1
    assert ui.line() == STARTING_LINE
    ui.settle()
    assert len(ui.calls("list_setup_vms")) == reads + 2
    assert ui.line() == IDLE_LINE
    assert ui.text("setup-state") == "Install Windows. The VM is shut off."

    ui.tick("boot-from-dvd")
    ui.show()
    assert len(ui.tab._threads) == 1
    assert ui.line() == SAVING_LINE
    ui.settle()
    assert ui.answer("boot-from-dvd")


@pytest.mark.parametrize("button", ["setup-start", "setup-start-over"])
def test_bluevm_setup_ui_old_refresh_while_busy(make, button):
    """A refresh that still runs when an action starts does not end the busy state either"""
    ui = make(_one_vm()).open()
    ui.show()
    ui.act(button)
    ui.work()
    if button == "setup-start":
        ui.work()
    assert len(ui.jobs) == 1
    assert ui.tab._threads == []
    assert ui.line()[0]
    assert not any(can_use for _label, can_use, _reason in ui.buttons().values())
    ui.settle()
    assert ui.line() == IDLE_LINE


#########
# Texts #
#########


def test_bluevm_setup_ui_markup(make):
    """Names and texts of libvirt and the record are no markup (SAF-13)"""
    host = _Host()
    name = "win&11 <b>"
    error = LastError(ACTION_FINALIZE, NOW, "<i>libvirt</i> & more")
    host.define(name, VM_A, last_error=error)
    host.items = [_item(title="<b>Net</b> & co", detail="<i>Off</i>", advice="Use <this> & that")]
    ui = make(host).open()
    assert ui.vm_names() == [name]
    assert ui.text("setup-error").endswith("<i>libvirt</i> & more")
    assert ui.rows("setup-blocking") == [
        ("Error: <b>Net</b> & co", "<i>Off</i>\nHow to fix: Use <this> & that")
    ]
    ((_icon, label),) = [
        _children(box) for box in _children(_children(ui.widget("setup-blocking"))[0])
    ]
    assert label.get_text() == "Error: <b>Net</b> & co\n<i>Off</i>\nHow to fix: Use <this> & that"
    # No help text has such a character now
    assert uisetup._small_label("Press <Enter> & wait").get_text() == "Press <Enter> & wait"
    host.items = []
    ui.act("setup-start", response=False)
    ui.settle()
    assert ui.dialogs.shown[0].text == "Start '%s' and give it the NVIDIA GPU?" % name


def _translated_texts(path):
    """The texts that a source file gives _()"""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    return [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_"
    ]


def _labels(uifile):
    """The labels of a .ui file as a text names them, by id"""
    root = ET.parse(os.path.join(gtkstub.UIDIR, uifile)).getroot()
    labels = {element.get("id"): _ui_text(element, "label") for element in root.iter("object")}
    return {name: _named(label) for name, label in labels.items() if label}


def _named(label):
    return label.replace("_", "").rstrip(".")


def test_bluevm_setup_ui_named_widgets(make):
    """
    The texts name the buttons, the tab, the menu item and the expander as
    the user sees them
    """
    page = _labels("bluevm-setup.ui")
    manager = _labels("manager.ui")
    (details,) = [text for text in _translated_texts(vmmerror.__file__) if text == "Details"]
    labels = {
        page["setup-retry"],
        page["setup-new"],
        "%s tab" % _labels("bluevm-window.ui")["setup-tab-label"],
        "%s > %s" % (manager["menuitem4"], manager["open_connection"]),
        details,
    }
    texts = list(page.values())
    for module in (uimenu, uisetup, uiwindow):
        texts += _translated_texts(module.__file__)
    words = r"[A-Z]\w+(?: [A-Z]\w+)*"
    pattern = r"[Cc]lick (%s)|([A-Z]\w+ tab)\b|(%s > %s)|\b(Details)\b" % ((words,) * 3)
    names = {name for text in texts for match in re.findall(pattern, text) for name in match}
    assert names - {""} == labels

    # The model names the buttons of this page too
    host = _one_vm(STAGE_TESTING).define("win11-b", VM_B)
    ui = make(host.show_static("win11-norecord", "win11-badrecord")).open()
    ui.set_state(VM_B, True)
    buttons = set()
    for uuid in host.uuids:
        ui.choose_vm(uuid)
        ui.settle()
        buttons.update(_named(label) for label, _can_use, _reason in ui.buttons().values())
    buttons.add(page["setup-fix-access"])
    texts = _translated_texts(provisioning.__file__)
    buttons.add(page["setup-new"])
    # And this choice in the wizard
    buttons.add(_labels("bluevm-wizard.ui")["disk-existing"])
    for name in (
        "Fix Permissions",
        "Force Off",
        "New Windows VM",
        "Reset Setup Record",
        "Restore Setup Display",
        "Set Up This VM",
        "Use an existing disk image file",
    ):
        assert name in buttons
        assert [text for text in texts if name in text and _named(text) != name] != []
    # The fields of virt-manager's own page about the memory
    for name in ("Current allocation", "Maximum allocation"):
        assert name + ":" in _labels("details.ui").values()
        assert [text for text in texts if name in text] != []


def test_bluevm_setup_ui_blocked_text():
    """
    The dialog about what blocks a start cuts long texts: it has the
    problems with their fixes, or as much as fits, and names the list
    """
    blocked_text = uisetup._blocked_text
    hint = "The Setup tab lists what keeps the VM from starting, and how to fix it."
    short = [
        _item(title="A", detail="Off.", advice="Turn it on."),
        _item(title="B", detail="Gone."),
    ]
    assert blocked_text(short) == "A: Off.\n\nHow to fix: Turn it on.\n\nB: Gone.\n\n" + hint
    long_advice = [
        _item(title="A", detail="Off.", advice="x" * 500),
        _item(title="B", detail="Gone."),
    ]
    assert blocked_text(long_advice) == "A: Off.\n\nB: Gone.\n\n" + hint
    long_detail = [_item(title="A", detail="x" * 500), _item(title="B", detail="Gone.")]
    assert blocked_text(long_detail) == "- A\n- B\n\n" + hint
    assert blocked_text([_item(title="x" * 500)]) == hint
    # A text that just fits
    room = 512 - len("A: \n\n" + hint)
    assert blocked_text([_item(title="A", detail="x" * room)]) == "A: %s\n\n%s" % ("x" * room, hint)
    assert blocked_text([_item(title="A", detail="x" * (room + 1))]) == "- A\n\n" + hint


def test_bluevm_setup_ui_reason_text():
    """An error dialog shows the reason, or what to do next and where the reason is"""
    reason_text = uisetup._reason_text
    more = "Open Details for the reason."
    assert reason_text("") == ""
    assert reason_text("Short.") == "Short."
    assert reason_text("x" * 512) == "x" * 512
    assert reason_text("x" * 513) == more
    # The last paragraph of the model says what to do
    assert reason_text("x" * 513 + "\n\nNot this.\n\nDo that.") == more + "\n\nDo that."
    assert reason_text("x" * 513 + "\n\n" + "y" * 513) == more
    # What the hook says is all that counts
    assert reason_text(_HOOK_ERROR + "\n\nDo that.") == "The memory is full: close applications."
    assert reason_text("blueVM hook: " + "x" * 513 + "\n\nDo that.") == more
