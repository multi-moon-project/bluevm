# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of the setup wizard window (virtManager/bluevm/wizard.py and
ui/bluevm-wizard.ui; Phase 3, slice W4) that need no display: the .ui file,
the five pages and their checks, the worker threads, the confirmations and
Create.

The window class is the real one on the stand-ins of tests/bluevm_gtkstub.py.
A _Session is one use of the window: it clicks and reads only what the user
can use and see. Behind the window are the real functions of
virtinst.bluevm.wizard, on a libvirt test-driver connection and a fake host
tree (_Host). The Host Check results are synthetic, and so is the preview of
the summary page, unless a test asks for the real one. What would open
folders of this computer is a recorder, and so is the file chooser.

Without the GTK 3 typelibs tests/conftest.py collects no test from this
file, without a skip.
"""

# pylint: disable=protected-access
# The window class of the tests gets the methods of the real class at
# runtime (on_fake_base()), and the stand-ins those of the real GTK classes:
# pylint sees neither.
# pylint: disable=no-member
# An empty list is compared with [] on purpose: "not x" also passes for None.
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import dataclasses
import logging
import os
import re
import threading
import types
import xml.etree.ElementTree as ET

import libvirt
import pytest

from tests import bluevm_gtkstub as gtkstub
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_testutil import (
    GPU_ADDRESSES,
    IMAGES,
    OTHER_ISO,
    SECOND_GPU_ADDRESSES,
    VARIANT_MAIN,
    VARIANT_NONQEMU,
    VARIANT_REMOTE,
    VARIANT_SESSION,
    VIRTIO_WIN_ISO,
    WINDOWS_ISO,
    FakeHostTree,
    forbid_real_access,
    libvirt_error,
    topo,
    wizard_conn,
)
from virtinst.bluevm import provisioning, wizard
from virtinst.bluevm.hostcheck import (
    CHECK_IOMMU,
    CHECK_NESTED,
    STATUS_ERROR,
    STATUS_INFO,
    STATUS_OK,
    STATUS_WARNING,
    CheckResult,
)
from virtinst.bluevm.plan import PROFILE_BALANCED, PROFILE_DEFAULT, PROFILE_VM_GIB
from virtinst.bluevm.profile import DEFAULT_VM_NAME, looking_glass_shmem_mib
from virtinst.bluevm.wizard import (
    DISK_EXISTING,
    DISK_NEW,
    MEMORY_CUSTOM,
    PAGE_GPU,
    PAGE_HOST,
    PAGE_MEDIA,
    PAGE_RESOURCES,
    PAGE_SUMMARY,
    PAGES,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    AccessProblem,
    CreateError,
    CreateResult,
    Problem,
)

(
    Gdk,
    GLib,
    GObject,
    Gtk,
    vmmconfig,
    vmmconnection,
    vmmconnmanager,
    vmmerror,
    vmmstoragepool,
    uihostcheck,
    uiwindow,
    uiwizard,
) = gtkstub.import_ui_modules(
    "gi.repository.Gdk",
    "gi.repository.GLib",
    "gi.repository.GObject",
    "gi.repository.Gtk",
    "virtManager.config",
    "virtManager.connection",
    "virtManager.connmanager",
    "virtManager.error",
    "virtManager.object.storagepool",
    "virtManager.bluevm.hostcheck",
    "virtManager.bluevm.window",
    "virtManager.bluevm.wizard",
)

_children = gtkstub.children
_last = gtkstub.last
_rec = gtkstub.rec
_state = gtkstub.state
_visible = gtkstub.visible

UIFILE = os.path.join(gtkstub.UIDIR, "bluevm-wizard.ui")
APU = "amd-6c12t-apu.xml"  # One L3 cache: only the strategy "default"
RYZEN = "amd-12c24t.xml"  # Two L3 caches: "l3", which is recommended, and "default"
GIB = 1024 * 1024 * 1024
GIB_KIB = 1024 * 1024
GPU, GPU_AUDIO = GPU_ADDRESSES
GPU_2, GPU_2_AUDIO = SECOND_GPU_ADDRESSES
USED_DISK = IMAGES + "used.qcow2"  # The disk of plain-vm
BUSY_DISK = IMAGES + "busy.qcow2"  # The disk of the running busy-vm
ISO_IN_HOME = "/home/user/Downloads/win.iso"
HOME_DIRS = ["/home/user", "/home/user/Downloads"]

ERASE_NOTE = "Windows Setup can erase everything on this disk image."
IDLE_LINE = (False, None, "")
RESOURCES_HINT = (
    "Change the name, the memory or the CPU cores on this page, then click Forward again."
)
MEDIA_HINT = "Correct the files or the disk on this page, then click Forward again."
OTHER_ISO_WARNING = (
    "Warning: '%s' does not look like the virtio-win ISO. If it has no virtio storage driver, "
    "Windows Setup cannot see the disk of the VM. The virtio-win ISO has that driver."
)
GPU_HINT = "Change the GPU or the display on this page, then click Forward again."
GPU_READY = "Every function of this GPU is bound to vfio-pci: the VM can take it."
CARD_VM_TEXT = "The VM '%s' uses this card too. Only one of them can run at a time."
# What the page adds about the VMs of the fixture with the GPU at 0000:01:00.0
CARD_NOTES = "".join(
    "\nInformation: " + CARD_VM_TEXT % ("win11-" + name)
    for name in ("badrecord", "futurerecord", "mismatch", "newer", "norecord", "recorded")
)

# The widgets of the wizard (section 5.3 of docs/rancangan/FASE3-WIZARD.md)
_WIDGETS = {
    "vmm-bluevm-wizard": Gtk.Window,
    "wizard-header": Gtk.Label,
    "wizard-pages": Gtk.Notebook,
    "wizard-busy-box": Gtk.Box,
    "wizard-spinner": Gtk.Spinner,
    "wizard-busy": Gtk.Label,
    "wizard-cancel": Gtk.Button,
    "wizard-back": Gtk.Button,
    "wizard-forward": Gtk.Button,
    "wizard-create": Gtk.Button,
    "host-summary-icon": Gtk.Image,
    "host-summary": Gtk.Label,
    "host-list": Gtk.ListBox,
    "host-conn-problem": Gtk.Label,
    "host-open": Gtk.Button,
    "host-recheck": Gtk.Button,
    "mem-default": Gtk.RadioButton,
    "mem-balanced": Gtk.RadioButton,
    "mem-custom": Gtk.RadioButton,
    "mem-custom-gib": Gtk.SpinButton,
    "mem-host-keeps": Gtk.Label,
    "mem-warnings": Gtk.Label,
    "cpu-strategy": Gtk.ComboBoxText,
    "cpu-cores": Gtk.SpinButton,
    "cpu-summary": Gtk.Label,
    "cpu-warnings": Gtk.Label,
    "vm-name": Gtk.Entry,
    "vm-name-hint": Gtk.Label,
    "iso-windows": Gtk.Entry,
    "iso-windows-browse": Gtk.Button,
    "iso-windows-pool": Gtk.Button,
    "iso-virtio": Gtk.Entry,
    "iso-virtio-browse": Gtk.Button,
    "iso-virtio-pool": Gtk.Button,
    "iso-warnings": Gtk.Label,
    "media-help": Gtk.Label,
    "disk-new": Gtk.RadioButton,
    "disk-existing": Gtk.RadioButton,
    "disk-pool": Gtk.ComboBoxText,
    "disk-size": Gtk.SpinButton,
    "disk-pool-free": Gtk.Label,
    "disk-growth-ack": Gtk.CheckButton,
    "disk-warnings": Gtk.Label,
    "disk-path": Gtk.Entry,
    "disk-browse": Gtk.Button,
    "disk-erase-note": Gtk.Label,
    "disk-shared-ack": Gtk.CheckButton,
    "gpu-list": Gtk.ListBox,
    "gpu-none": Gtk.RadioButton,
    "gpu-not-offered": Gtk.Label,
    "gpu-readiness": Gtk.Label,
    "display-lg": Gtk.RadioButton,
    "display-direct": Gtk.RadioButton,
    "lg-resolution": Gtk.ComboBoxText,
    "display-lg-prereq": Gtk.Label,
    "display-direct-note": Gtk.Label,
    "summary-resources": Gtk.Label,
    "summary-disk": Gtk.Label,
    "summary-changes": Gtk.Label,
    "summary-kept": Gtk.Label,
    "summary-before-start": Gtk.ListBox,
    "summary-start-warning": Gtk.Label,
    "summary-next": Gtk.Label,
    "summary-warnings": Gtk.ListBox,
    "summary-host": Gtk.ListBox,
    "summary-problems": Gtk.ListBox,
    "summary-access": Gtk.Label,
    "summary-fix-access": Gtk.Button,
}
_PAGE_WIDGETS = ["page-host", "page-resources", "page-media", "page-gpu", "page-summary"]


@pytest.fixture(autouse=True)
def _forbid_real_access_fixture(monkeypatch):
    """T-09: no test reaches upstream's real path access check or fix"""
    forbid_real_access(monkeypatch)


#######################
# The host and the UI #
#######################

_FakeWizard = gtkstub.on_fake_base(uiwizard.vmmBlueVMWizard)

# The real functions of the worker registry by "module.name"
_REAL = {
    "%s.%s" % (module.__name__.rsplit(".", 1)[-1], name): func
    for (module, name), func in gtkstub.REAL_WORKERS.items()
}


class _Host:
    """
    What is behind the wizard: the functions that its workers call, the real
    ones on a fresh test-driver connection and a fake host tree, whose GPU
    at 0000:01:00.0 uses ``driver``. Tests change:

    results: the Host Check results
    facts: {HostFacts field: value} on top of what gather_host_facts() reads
    preview: {CreatePreview field: value} on top of a synthetic preview, or
    None for the real build_preview()
    user: the user that QEMU runs as
    closed: {path: [folders that this user may not search]}
    unfixable: {folder: the error when blueVM opens it}
    """

    def __init__(self, tmp_path, driver="nouveau", variant=VARIANT_MAIN, topology=APU):
        self.conn = wizard_conn(variant)
        self.tree = FakeHostTree(tmp_path / "host")
        self.set_driver(driver)
        self.topology = topo(topology)
        self.results = [_result(check_id) for check_id in wizard.CREATE_BLOCKING_CHECKS]
        self.facts = {}
        self.preview = {}
        self.user = "qemu"
        self.closed = {}
        self.unfixable = {}
        # The (folders, user) that blueVM opened
        self.opened = []

    def set_driver(self, driver, boot_vga="0"):
        self.tree.fixture_device("0000:01:00.0", driver, boot_vga)
        audio = "snd_hda_intel" if driver == "nouveau" else driver
        self.tree.fixture_device("0000:01:00.1", audio)

    def functions(self):
        """The functions for install_recorders(): the wizard never calls the others"""
        funcs = {
            name: func
            for name, func in _REAL.items()
            if name.startswith("wizard.")
            or name in ("provisioning.readiness_items", "provisioning.read_record")
        }
        funcs.update(
            {
                "hostcheck.run_host_checks": lambda conn: list(self.results),
                "wizard.gather_host_facts": self._gather_host_facts,
                "wizard.build_preview": self._build_preview,
                "wizard.find_access_problems": self._find_access_problems,
                "wizard.fix_access": self._fix_access,
            }
        )
        return funcs

    def _gather_host_facts(self, conn):
        facts = _REAL["wizard.gather_host_facts"](
            conn, hostfs=self.tree.hostfs, topology=self.topology
        )
        return dataclasses.replace(facts, **self.facts)

    def _build_preview(self, conn, choices, facts, results):
        if self.preview is None:
            return _REAL["wizard.build_preview"](
                conn, choices, facts, results, hostfs=self.tree.hostfs
            )
        access = [AccessProblem(path, self.user, list(dirs)) for path, dirs in self.closed.items()]
        return _preview(choices, **dict({"access_problems": access}, **self.preview))

    def _find_access_problems(self, conn, paths, checker):
        def check(_conn, path):
            return types.SimpleNamespace(user=self.user, fixlist=self.closed.get(path, []))

        assert checker is None, "The real checker"
        return _REAL["wizard.find_access_problems"](conn, paths, checker=check)

    def _fix_access(self, problems, ignored_dirs):
        def fix(folders, user):
            self.opened.append((folders, user))
            done = [folder for folder in folders if folder not in self.unfixable]
            for path, dirs in list(self.closed.items()):
                self.closed[path] = [folder for folder in dirs if folder not in done]
                if not self.closed[path]:
                    del self.closed[path]
            return {folder: self.unfixable[folder] for folder in folders if folder not in done}

        return _REAL["wizard.fix_access"](problems, ignored_dirs=ignored_dirs, fixer=fix)


class _Dialogs:
    """
    The confirmations that the window showed (``shown``), and the answers of
    the user to the next ones: (OK, tick the check button). ``meanwhile`` is
    what happens while a dialog is open.
    """

    def __init__(self, monkeypatch):
        self.shown = []
        self.answers = []
        self.meanwhile = None
        # What run() stands in for: the dialog, its Cancel button and the
        # widget that has the focus. The stand-ins refuse the signal because
        # they never emit it; run() does.
        self._dialog = gtkstub.FakeObject(Gtk.MessageDialog)
        self._cancel = gtkstub.FakeObject(Gtk.Button)
        self._focus = None
        monkeypatch.setitem(gtkstub._UNMODELLED_SIGNALS, (Gtk.Box, "map"), False)
        for cls, name, method in (
            (Gtk.Widget, "get_toplevel", lambda _widget: self._dialog),
            (Gtk.Dialog, "get_widget_for_response", self._widget_for_response),
            (Gtk.Widget, "grab_focus", self._grab_focus),
        ):
            monkeypatch.setitem(gtkstub._METHODS, (cls, name), method)

    def _widget_for_response(self, _dialog, response):
        assert response == Gtk.ResponseType.CANCEL
        return self._cancel

    def _grab_focus(self, widget):
        self._focus = widget

    def _enter(self, box, checks):
        """
        What Enter does in a dialog with ``box`` that just opened. In GTK 3
        a dialog shows its widgets and then, unless one has the focus,
        gives it to the first that takes it and is no label.
        """
        self._focus = None
        gtkstub.emit(box, "map")
        if self._focus is None:
            self._focus = (checks + [self._cancel])[0]
        return "cancel" if self._focus is self._cancel else "tick"

    def run(self, dialog, *args, **kwargs):
        """In place of vmmErrorDialog._simple_dialog()"""
        real = vmmerror.vmmErrorDialog._simple_dialog
        call = gtkstub.bind(real, dialog, *args, **kwargs).arguments
        assert not call["text2"]
        assert not call["title"]
        assert call["modal"]
        scroll, *checks = _children(call["widget"])
        ((label,),) = [_children(viewport) for viewport in _children(scroll)]
        assert all(_visible(widget) for widget in [call["widget"], scroll, label] + checks)
        self.shown.append(
            types.SimpleNamespace(
                kind=(call["dialog_type"], call["buttons"]),
                parent=dialog.get_parent(),
                text=call["text1"],
                label=label,
                details=label.get_text(),
                checkbox=_rec(checks[0]).args[0] if checks else None,
                enter=self._enter(call["widget"], checks),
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


class _Chooser:
    """
    The file chooser of the window: what it showed (``shown``), and what the
    user chooses in the next ones (``answers``), a path or None for Cancel.
    ``meanwhile`` is what happens while it is open, and ``downloads`` the
    Downloads folder of the user, None without one. The folder of the last
    file is the real setting of virt-manager.
    """

    def __init__(self, monkeypatch):
        self.shown = []
        self.answers = []
        self.meanwhile = None
        self.downloads = None
        for name in ("get_default_directory", "set_default_directory"):
            func = getattr(vmmconfig.vmmConfig, name)
            monkeypatch.setattr(gtkstub.FakeConfig, name, func, raising=False)
        monkeypatch.setattr(
            gtkstub.FakeErr,
            "browse_local",
            lambda err, *args, **kwargs: self._run(err, *args, **kwargs),
            raising=False,
        )
        glib = types.SimpleNamespace(
            UserDirectory=GLib.UserDirectory, get_user_special_dir=self._special_dir
        )
        monkeypatch.setattr(uiwizard, "GLib", glib)

    def _special_dir(self, directory):
        assert directory == GLib.UserDirectory.DIRECTORY_DOWNLOAD
        return self.downloads

    def _run(self, err, *args, **kwargs):
        """In place of vmmErrorDialog.browse_local()"""
        real = vmmerror.vmmErrorDialog.browse_local
        call = gtkstub.bind(real, err, *args, **kwargs).arguments
        assert call["dialog_type"] in (None, Gtk.FileChooserAction.OPEN)
        self.shown.append(
            types.SimpleNamespace(
                title=call["dialog_name"], folder=call["start_folder"], parent=err.get_parent()
            )
        )
        if not self.answers:
            pytest.fail("Unexpected file chooser: %s" % call["dialog_name"])
        path = self.answers.pop(0)
        if self.meanwhile:
            self.meanwhile()
        return path


class _Session:
    """
    One use of the wizard window ``win`` of a _Host: what the user does and
    sees, and what the window did. A method that clicks or changes a widget
    refuses one that the user cannot use, and one that reads gives nothing
    for a widget that the user does not see.
    """

    def __init__(self, monkeypatch, host, conn_state="active"):
        self.host = host
        self.conn = gtkstub.FakeConn(conn_state)
        _rec(self.conn).backend = host.conn
        # The uuids for on_created(), and the blueVM windows that were opened
        self.created = []
        self.opened = []
        # The storage pools that virt-manager read again, by name
        self.refreshed = []
        self.dialogs = _Dialogs(monkeypatch)
        self.chooser = _Chooser(monkeypatch)
        self.engine = gtkstub.FakeEngine(windows=1)
        self.connmanager = gtkstub.FakeConnManager({})

        monkeypatch.setattr(uiwizard, "vmmGObjectUI", gtkstub.FakeGObjectUI)
        monkeypatch.setattr(uiwizard, "vmmBlueVMWizard", _FakeWizard)
        monkeypatch.setattr(uiwizard, "Gtk", gtkstub.FakeGtk())
        monkeypatch.setattr(uihostcheck, "Gtk", gtkstub.FakeGtk())
        # show_instance() keeps the windows in the class
        monkeypatch.setattr(_FakeWizard, "_instances", None)
        monkeypatch.setattr(uiwizard.vmmEngine, "_instance", self.engine)
        monkeypatch.setattr(vmmconnmanager.vmmConnectionManager, "_instance", self.connmanager)
        monkeypatch.setattr(
            uiwizard.vmmBlueVMConfirm,
            "_simple_dialog",
            lambda dialog, *args, **kwargs: self.dialogs.run(dialog, *args, **kwargs),
        )
        monkeypatch.setattr(uiwindow, "vmmBlueVM", self._bluevm_window_class())
        self.recorders = gtkstub.install_recorders(monkeypatch, host.functions())
        self.config = gtkstub.install_config(
            monkeypatch, gtkstub.FakeConfig({"/paths/media-default": ""})
        )
        monkeypatch.setattr(gtkstub.FakeConn, "get_pool_by_name", self._pool_by_name, raising=False)
        self.jobs = gtkstub.install_async_jobs(monkeypatch, uiwizard)
        self.browsers = gtkstub.install_storage_browser(monkeypatch, uiwizard)
        self.win = _FakeWizard(self.conn)

    def _bluevm_window_class(self):
        real = uiwindow.vmmBlueVM.show_instance

        def show_instance(*args, **kwargs):
            self.opened.append(gtkstub.bind(real, *args, **kwargs).arguments)

        return types.SimpleNamespace(show_instance=show_instance)

    def _pool_by_name(self, name):
        return types.SimpleNamespace(refresh=lambda: self.refreshed.append(name))

    # What the user sees

    def widget(self, name):
        return self.win.widget(name)

    @property
    def page(self):
        return PAGES[self.widget("wizard-pages").get_current_page()]

    def is_open(self):
        return self.win.is_visible()

    def text(self, name):
        """The text of a label, None while the user does not see it"""
        label = self.widget(name)
        return label.get_text() if _is_drawn(label) else None

    def rows(self, name):
        """What the rows of a list say, [] while the user does not see the list"""
        listbox = self.widget(name)
        return [_row_text(row) for row in _children(listbox)] if _is_drawn(listbox) else []

    def can_use(self, name):
        return _can_use(self.widget(name))

    def sees(self, name):
        return _is_drawn(self.widget(name))

    def line(self):
        """The line above the buttons: (busy, the name of the icon or None, the text)"""
        spinner = self.widget("wizard-spinner")
        # The spinner turns while it is shown
        assert _state(spinner, "active") == _visible(spinner)
        icon = self.widget("wizard-busy-icon")
        icon_name = _last(icon, "set_from_icon_name")[0] if _visible(icon) else None
        return _visible(spinner), icon_name, self.text("wizard-busy")

    def focus(self):
        """The id of the widget that got the focus last"""
        return _rec(_last(self.win.topwin, "set_focus")[0]).ui_id

    def errors(self):
        """The calls of the error dialogs of the window (gtkstub.FakeErr)"""
        return _rec(self.win.err).calls

    # What the user does

    def click(self, name):
        assert self.can_use(name), "The user cannot click %s" % name
        self.widget(name).clicked()

    def write(self, name, text):
        assert self.can_use(name), "The user cannot write in %s" % name
        self.widget(name).set_text(text)

    def turn(self, name, value):
        assert self.can_use(name), "The user cannot change %s" % name
        self.widget(name).set_value(value)

    def choose(self, name, item_id):
        assert self.can_use(name), "The user cannot open %s" % name
        assert self.widget(name).set_active_id(item_id), "%s has no %s" % (name, item_id)

    def activate(self, name, index):
        """Click on a row of a list, or go to it with the arrow keys and press Space"""
        listbox = self.widget(name)
        row = _children(listbox)[index]
        assert _can_use(row), "The user cannot reach the row"
        # GTK makes a row that takes the focus and that can be activated
        assert not {"set_can_focus", "set_activatable"} & set(_rec(row).last)
        gtkstub.emit(listbox, "row-activated", row)

    def press(self, key):
        event = types.SimpleNamespace(keyval=Gdk.keyval_from_name(key))
        gtkstub.emit(self.win.topwin, "key-press-event", event)

    # What happens then

    def work(self):
        """The oldest worker ends, and the main loop gets its result"""
        gtkstub.run_thread(self.win)
        gtkstub.run_idle(self.win)

    def show(self):
        self.win.show(self.created.append)

    def open(self):
        """Open the wizard; the first checks end"""
        self.show()
        self.work()
        return self

    def forward(self):
        """Click Forward; the workers end"""
        self.click("wizard-forward")
        while self.win._threads:
            self.work()

    def goto(self, page):
        """Open the wizard and go to ``page`` with the suggested choices and the two ISO files"""
        if not self.is_open():
            self.open()
        while self.page != page:
            if self.page == PAGE_MEDIA:
                self.write("iso-windows", WINDOWS_ISO)
                self.write("iso-virtio", VIRTIO_WIN_ISO)
            before = self.page
            self.forward()
            assert self.page != before, self.errors()
        return self

    def set_conn_state(self, conn_state):
        _rec(self.conn).state = conn_state
        self.conn.emit("state-changed")

    def choices(self):
        """The WizardChoices that the window reads from its widgets"""
        return self.win._read_choices()

    def problems(self):
        """What the model says about the choices on the page"""
        check_page = _REAL["wizard.check_page"]
        facts = self.win._facts
        return check_page(self.host.conn, self.page, self.choices(), facts, self.host.results)

    def checked(self, page):
        """The WizardChoices that check_page() got last for ``page``"""
        calls = self.recorders["wizard.check_page"].calls
        return [call["choices"] for call in calls if call["page"] == page][-1]


@pytest.fixture(name="make")
def _make_fixture(monkeypatch, tmp_path):
    """make(...): the _Session of a new wizard window, with the arguments of _Host"""

    def make(conn_state="active", **kwargs):
        return _Session(monkeypatch, _Host(tmp_path, **kwargs), conn_state)

    return make


###########
# Helpers #
###########


def _is_drawn(widget):
    """Whether the user sees ``widget``: it and its containers show, on the current page too"""
    while widget is not None:
        parent = _rec(widget).parent
        if not _visible(widget):
            return False
        if parent is not None and issubclass(_rec(parent).cls, Gtk.Notebook):
            if parent.get_nth_page(parent.get_current_page()) is not widget:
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


def _row_text(row):
    """What a screen reader says about a row: (name, description)"""
    accessible = _rec(row).accessible
    return _last(accessible, "set_name")[0], _last(accessible, "set_description")[0]


def _result(check_id, status=STATUS_OK, detail="", advice=None, action=None):
    return CheckResult(check_id, status, "Title of %s" % check_id, detail, advice, action)


def _error(page, field, message):
    return Problem(page, field, SEVERITY_ERROR, message)


def _warning(page, field, message):
    return Problem(page, field, SEVERITY_WARNING, message)


def _messages(problems, severity=SEVERITY_ERROR):
    return [problem.message for problem in problems if problem.severity == severity]


def _gpu(addresses=(GPU, GPU_AUDIO), driver="vfio-pci", reason=None, name="A GPU"):
    """A GPUChoice, ready unless there is a ``reason`` against it"""
    functions = [
        wizard.FunctionInfo(addresses[0], name, 0x030000, True, driver),
        wizard.FunctionInfo(addresses[1], "Its audio", 0x040300, False, driver),
    ]
    return wizard.GPUChoice(addresses[0], name, functions, False, reason is None, reason)


def _pool(name, free_gib, **overrides):
    """A PoolInfo that can hold a new disk"""
    values = {
        "name": name,
        "uuid": "uuid-of-%s" % name,
        "pool_type": "dir",
        "target_path": "/pools/%s" % name,
        "capacity": 500 * GIB,
        "available": free_gib * GIB,
        "is_default": name == "default",
        "can_create_qcow2": True,
    }
    values.update(overrides)
    return wizard.PoolInfo(**values)


def _measure(monkeypatch, free):
    """
    Let a storage pool have the free space of its last refresh, as in libvirt.
    ``free`` maps a pool to the GiB that it has free now.
    """
    found = dict(free)
    real_info = libvirt.virStoragePool.info
    real_refresh = libvirt.virStoragePool.refresh

    def info(pool):
        state = real_info(pool)
        return state[:3] + [found[pool.name()] * GIB] if pool.name() in found else state

    def refresh(pool, flags=0):
        # A call that libvirt refuses measures nothing
        result = real_refresh(pool, flags)
        if pool.name() in free:
            found[pool.name()] = free[pool.name()]
        return result

    monkeypatch.setattr(libvirt.virStoragePool, "info", info)
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", refresh)


def _other_iso(tmp_path):
    """The path of an ISO image whose header does not name virtio-win"""
    image = tmp_path / "other.iso"
    image.write_bytes(bytes(16 * 2048) + b"\x01CD001\x01".ljust(2048, b"\0"))
    return str(image)


def _preview(choices, **overrides):
    """A CreatePreview without problems, warnings and readiness items"""
    values = dict.fromkeys(field.name for field in dataclasses.fields(wizard.CreatePreview))
    lists = "guest_warnings warnings install_only_text final_change_text kept_text readiness"
    values.update({name: [] for name in lists.split()})
    values.update(
        choices=dataclasses.replace(choices),
        new_volume=wizard.NewVolume(
            "default", "pool-uuid", "vm.qcow2", 80, IMAGES + "vm.qcow2", 100 * GIB
        ),
        resources_text=["The memory.", "The CPU."],
        disk_text=["The disk."],
        unguarded_start=False,
        host_items=[],
        access_problems=[],
        problems=[],
    )
    values.update(overrides)
    return wizard.CreatePreview(**values)


################
# The .ui file #
################


def _ui_objects():
    """The objects of bluevm-wizard.ui that have an id: {id: element}"""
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


def test_bluevm_wizard_ui_widgets():
    """
    bluevm-wizard.ui has the widgets of the design, five pages without tabs,
    a window that fits on a small screen, and fields where Enter clicks the
    default button
    """
    builder = gtkstub.FakeBuilder("bluevm-wizard.ui")
    classes = {name: _rec(builder.get_object(name)).cls for name in _WIDGETS}
    assert classes == _WIDGETS

    pages = builder.get_object("wizard-pages")
    assert [_rec(page).ui_id for page in _children(pages)] == _PAGE_WIDGETS
    assert _PAGE_WIDGETS == ["page-" + page for page in PAGES]
    assert _rec(pages).ui_properties["show-tabs"] == "False"
    window = _rec(builder.get_object("vmm-bluevm-wizard")).ui_properties
    assert window["title"] == "New Windows VM - blueVM"
    assert (window["default-width"], window["default-height"]) == ("760", "640")
    fields = [name for name, cls in _WIDGETS.items() if issubclass(cls, Gtk.Entry)]
    assert len(fields) == 7
    for name in fields:
        properties = _rec(builder.get_object(name)).ui_properties
        assert properties["activates-default"] == "True", name


def test_bluevm_wizard_ui_accessible_names():
    """
    Each widget of the design and each widget that takes input or holds rows
    has its id as its accessible name, which is not translated
    """
    interactive = (Gtk.Button, Gtk.Entry, Gtk.ComboBox, Gtk.ListBox, Gtk.Notebook)
    objects = _ui_objects()
    names = set(_WIDGETS)
    names.update(
        name
        for name, element in objects.items()
        if issubclass(gtkstub.ui_class(element.get("class")), interactive)
    )
    assert names > set(_WIDGETS)
    wrong = []
    for name in sorted(names):
        accessible = objects[name].find("child[@internal-child='accessible']/object")
        prop = (
            None if accessible is None else _ui_property(accessible, "AtkObject::accessible-name")
        )
        if prop is None or prop.text != name or prop.get("translatable"):
            wrong.append(name)
    assert wrong == []


def test_bluevm_wizard_ui_texts():
    """
    Every text of the .ui file is translatable and has no URL, about which
    xgettext warns. No class and no property is deprecated in GTK 3.
    """
    deprecated_class = re.compile(
        r"Gtk(Alignment|Arrow|Misc|Table|HandleBox|ImageMenuItem|StatusIcon"
        r"|[HV](Box|ButtonBox|Paned|Scale|Scrollbar|Separator))$"
    )
    not_translatable = []
    deprecated = []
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
    assert not_translatable == []
    assert deprecated == []


def test_bluevm_wizard_ui_mnemonics():
    """
    The keyboard reaches each button and field with Alt and a letter, and no
    letter stands for two widgets that show at the same time
    """
    objects = _ui_objects()
    parents = {
        child.get("id"): name
        for name, element in objects.items()
        for child in element.findall("child/object")
    }

    def page_of(name):
        while name is not None and name not in _PAGE_WIDGETS:
            name = parents.get(name)
        return name

    # (page or None, letter, the widget that it stands for)
    letters = []
    for name, element in objects.items():
        if _ui_text(element, "use-underline") == "True":
            letter = re.search(r"_(\w)", _ui_text(element, "label")).group(1).lower()
            target = _ui_text(element, "mnemonic-widget") or name
            letters.append((page_of(name), letter, target))

    fields = (Gtk.Button, Gtk.Entry, Gtk.ComboBox)
    reached = {target for _page, _letter, target in letters}
    # Nobody sees gpu-none
    assert reached | {"gpu-none"} == {
        name
        for name, element in objects.items()
        if issubclass(gtkstub.ui_class(element.get("class")), fields)
    }

    for page in _PAGE_WIDGETS:
        # Only one of the ticks belongs to the chosen kind of disk
        hidden = {"disk-shared-ack"}
        hidden.add("wizard-forward" if page == "page-summary" else "wizard-create")
        used = [
            letter
            for letter_page, letter, target in letters
            if letter_page in (page, None) and target not in hidden
        ]
        assert sorted(used) == sorted(set(used)), page


def _ui_labels(filename, *classes):
    """The labels in a .ui file as the user reads them, only of ``classes`` if there are any"""
    root = ET.parse(os.path.join(gtkstub.UIDIR, filename)).getroot()
    return {
        _ui_text(element, "label").replace("_", "").rstrip(".:")
        for element in root.iter("object")
        if _ui_text(element, "label")
        and (not classes or gtkstub.ui_class(element.get("class")) in classes)
    }


def _source_texts(module):
    """The texts for the user in the source of ``module``: what _() and ngettext() get"""
    with open(module.__file__, encoding="utf-8") as source:
        tree = ast.parse(source.read())
    return [
        arg.value
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) in ("_", "ngettext")
        for arg in call.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    ]


def test_bluevm_wizard_ui_named_widgets():
    """
    What a message tells the user to click, tick, fill in, choose or open
    has that name in the wizard, in the error dialog and in the main window
    """
    texts = _source_texts(uiwizard) + _source_texts(wizard)
    texts = "\n".join(texts + sorted(_ui_labels("bluevm-wizard.ui")))
    words = r"[A-Z]\w+(?: [A-Z]\w+)*"

    clicked = set(re.findall(r"[Cc]lick (%s)" % words, texts))
    assert clicked >= {"Check Again", "Create", "Fix Permissions", "Forward", "Try Again"}
    assert clicked <= _ui_labels("bluevm-wizard.ui", Gtk.Button)
    ticked = set(re.findall(r"[Tt]ick '(.+?)'(?=[ .])", texts))
    assert len(ticked) >= 2
    assert ticked <= _ui_labels("bluevm-wizard.ui", Gtk.CheckButton)
    fields = set(re.findall(r"in the field '(.+?)'", texts))
    assert fields == {"virtio-win ISO"}
    assert fields <= _ui_labels("bluevm-wizard.ui", Gtk.Label)
    assert "Choose Custom and at most" in texts
    assert "Custom" in _ui_labels("bluevm-wizard.ui", Gtk.RadioButton)
    assert "Open Details for the reason." in texts
    assert "Details" in _source_texts(vmmerror)

    paths = set(re.findall(r"choose (%s(?: > %s)+)" % (words, words), texts))
    assert paths >= {"File > Add Connection", "Edit > Connection Details > Storage"}
    menus = _ui_labels("manager.ui") | _ui_labels("host.ui")
    assert {name for menu_path in paths for name in menu_path.split(" > ")} <= menus


def test_bluevm_wizard_ui_wheel(make, monkeypatch):
    """
    The mouse wheel over a field changes no choice: the field leaves the
    event to the page, which scrolls
    """
    ui = make()
    stopped = []
    monkeypatch.setitem(
        gtkstub._METHODS,
        (Gtk.Widget, "stop_emission_by_name"),
        lambda widget, signal: stopped.append((_rec(widget).ui_id, signal)),
    )
    # GTK changes the value of these when they get the event
    fields = [
        name
        for name, element in _ui_objects().items()
        if issubclass(gtkstub.ui_class(element.get("class")), (Gtk.ComboBox, Gtk.SpinButton))
    ]
    assert len(fields) == 6
    for name in fields:
        handled = gtkstub.emit(ui.widget(name), "scroll-event", None)
        assert not handled, name
    assert stopped == [(name, "scroll-event") for name in fields]


def test_bluevm_wizard_ui_notes(make):
    """
    The page about the files says where they come from, and that blueVM
    downloads nothing; both displays name what they need and what they lack
    """
    ui = make()

    def text(name):
        return ui.widget(name).get_text()

    assert text("media-help") == (
        "blueVM downloads nothing. Get the Windows 11 ISO from "
        "https://www.microsoft.com/software-download/windows11 and the virtio-win ISO, the "
        "drivers that Windows Setup needs, from https://fedorapeople.org/groups/virt/virtio-win/"
        "direct-downloads/stable-virtio/virtio-win.iso. Then choose both files here."
    )
    for part in (
        "blueVM does not install it",
        "same version of the Looking Glass host in Windows",
        "a monitor or a dummy plug on the NVIDIA card",
        "write access for your user to the shared memory file",
        "the console window stays black",
    ):
        assert part in text("display-lg-prereq")
    for part in (
        "blueVM cannot pass USB devices through yet",
        "the keyboard and mouse work only in the console window",
        "an emulated second display",
        "HDMI or DisplayPort audio",
    ):
        assert part in text("display-direct-note")
    assert text("vm-name-hint") == "Letters, digits, dots, hyphens and underscores."
    assert "does not start it" in text("summary-next")


########################
# The window, the host #
########################


def test_bluevm_wizard_ui_handlers(make):
    """The window connects every handler that bluevm-wizard.ui names, and only those"""
    builder = _rec(make().win.builder)
    named = {handler for _obj, _signal, handler in builder.ui_signals}
    assert builder.filename == "bluevm-wizard.ui"
    assert set(builder.handlers) == named
    assert [name for name in named if not name.startswith("on_bluevm_wizard_")] == []


def test_bluevm_wizard_ui_open(make):
    """
    A new wizard is hidden. It opens on the host page and checks the host in
    a thread; Forward waits for the result.
    """
    ui = make()
    assert not ui.is_open()
    assert ui.win._threads == []

    ui.show()
    assert ui.is_open()
    assert _rec(ui.engine).windows == 2
    assert _last(ui.win.topwin, "set_title") == ("QEMU/KVM - New Windows VM - blueVM",)
    assert ui.page == PAGE_HOST
    assert ui.text("wizard-header") == "Step 1 of 5: Host check"
    assert ui.line() == (True, None, "Checking the host...")
    # Nothing was checked yet, so the page does not say that it was
    assert ui.text("host-summary") == ""
    assert not ui.sees("host-summary-icon")
    assert not ui.sees("host-ready")
    assert ui.can_use("wizard-cancel")
    assert not ui.can_use("wizard-forward")
    assert not ui.can_use("wizard-back")
    assert not ui.sees("wizard-create")
    assert not ui.can_use("host-recheck")

    # Shown again while it is open: no second check
    ui.show()
    assert len(ui.win._threads) == 1
    assert _rec(ui.engine).windows == 2

    ui.work()
    assert ui.line() == IDLE_LINE
    assert ui.can_use("wizard-forward")
    assert ui.can_use("host-recheck")
    assert ui.focus() == "wizard-forward"
    assert ui.text("host-summary") == "No problems found."
    assert _last(ui.widget("host-summary-icon"), "set_from_icon_name")[0] == "emblem-default"
    assert ui.text("host-ready").startswith("blueVM can create the VM on this host.")
    for name in ("host-conn-problem", "host-list", "host-problems"):
        assert not ui.sees(name), name
    # The functions of the model got the libvirt connection
    for name in (
        "hostcheck.run_host_checks",
        "wizard.refresh_pools",
        "wizard.gather_host_facts",
        "wizard.suggest_vm_name",
    ):
        assert [call["conn"] for call in ui.recorders[name].calls] == [ui.host.conn], name


def test_bluevm_wizard_ui_host_results(make):
    """
    The host page lists what the Host Check found, the worst first, and what
    passed only in the summary line. An error that Create does not need
    leaves Forward open.
    """
    ui = make()
    ui.host.results += [
        _result("info", STATUS_INFO, "Not known"),
        _result("<warning>", STATUS_WARNING, "A <b>warning</b>", advice="Do this & that"),
        _result(CHECK_IOMMU, STATUS_ERROR, "The IOMMU is off"),
        _result("warning-2", STATUS_WARNING, "Another"),
    ]
    ui.open()
    assert ui.text("host-summary") == (
        "1 check failed. 2 checks have warnings. 1 check could not be completed: Title of info."
    )
    assert _last(ui.widget("host-summary-icon"), "set_from_icon_name")[0] == "dialog-error"
    assert ui.rows("host-list") == [
        ("Error: Title of iommu", "The IOMMU is off"),
        ("Warning: Title of <warning>", "A <b>warning</b>\nHow to fix: Do this & that"),
        ("Warning: Title of warning-2", "Another"),
        ("Information: Title of info", "Not known"),
    ]
    assert ui.rows("host-problems") == []
    assert ui.can_use("wizard-forward")

    # The row shows the same, with the status as an icon and in words. Text
    # from elsewhere is no markup, and it can be copied.
    row = _children(ui.widget("host-list"))[1]
    ((icon, label),) = [_children(box) for box in _children(row)]
    assert _rec(icon).args[0] == "dialog-warning"
    assert _last(_rec(icon).accessible, "set_name") == ("Warning",)
    assert _last(label, "set_markup") == (
        "<b>Warning: Title of &lt;warning&gt;</b>\n"
        "A &lt;b&gt;warning&lt;/b&gt;\n<i>How to fix: Do this &amp; that</i>",
    )
    assert _last(label, "set_selectable") == (True,)
    assert _last(label, "set_line_wrap") == (True,)
    assert gtkstub.hidden(row) == []


@pytest.mark.parametrize("check_id", wizard.CREATE_BLOCKING_CHECKS)
def test_bluevm_wizard_ui_host_blocking_check(make, check_id):
    """
    A failed check that Create needs keeps Forward closed. The page says
    what is wrong and what to do; Check Again reads the host again, with new
    capabilities, and opens Forward.
    """
    ui = make()
    good = ui.host.results
    ui.host.results = [
        _result(check_id, STATUS_ERROR, "It is missing") if result.check_id == check_id else result
        for result in good
    ]
    ui.open()
    assert not ui.can_use("wizard-forward")
    assert not ui.sees("host-ready")
    assert ui.focus() == "host-recheck"
    # Not every problem can be fixed: it can be the graphics card itself
    assert ui.text("host-problems-label") == "blueVM cannot continue because of this:"
    assert ui.rows("host-problems") == [("Error: Title of %s: It is missing" % check_id, "")]
    # Without a detail the row is one plain text
    (row,) = _children(ui.widget("host-problems"))
    label = _children(_children(row)[0])[1]
    assert _last(label, "set_markup") == ("Error: Title of %s: It is missing" % check_id,)

    ui.host.results = good
    ui.click("host-recheck")
    assert _rec(ui.conn).caps_invalidated == 1
    # What the page said is gone at once
    assert ui.line() == (True, None, "Checking the host...")
    assert not ui.can_use("host-recheck")
    assert not ui.can_use("wizard-forward")
    assert ui.rows("host-problems") == []
    assert ui.rows("host-list") == []
    assert ui.text("host-summary") == ""
    assert not ui.sees("host-summary-icon")
    ui.work()
    assert ui.can_use("wizard-forward")
    assert ui.sees("host-ready")


@pytest.mark.parametrize("variant", [VARIANT_SESSION, VARIANT_NONQEMU])
def test_bluevm_wizard_ui_wrong_connection(make, variant):
    """
    On a user session or another hypervisor Forward stays closed. The page
    says once why, and how to get to the right connection.
    """
    ui = make(variant=variant).open()
    problem = wizard.gather_host_facts(ui.host.conn).conn_problem
    assert "qemu:///system" in problem
    assert ui.text("host-conn-problem") == (
        "Error: %s\nIn the main window, choose File > Add Connection and connect to QEMU/KVM. "
        "Then open this wizard on that connection." % problem
    )
    assert problem not in str(ui.rows("host-problems"))
    assert not ui.can_use("wizard-forward")
    assert not ui.sees("host-ready")
    ui.click("host-recheck")
    assert not ui.sees("host-conn-problem")
    ui.work()
    assert not ui.can_use("wizard-forward")


def test_bluevm_wizard_ui_remote_connection(make):
    """A remote system connection goes on: blueVM reads none of its host files"""
    ui = make(variant=VARIANT_REMOTE).goto(PAGE_GPU)
    assert ui.win._facts.is_remote
    assert not ui.win._facts.host_files_read
    assert "blueVM cannot see which host driver uses 0000:01:00.0." in ui.text("gpu-readiness")
    ui.forward()
    assert ui.page == PAGE_SUMMARY


def test_bluevm_wizard_ui_no_ready_gpu(make):
    """
    Without a GPU that is ready the wizard ends on the host page, which
    names each GPU with its reason: the GPU page stays closed
    """
    ui = make()
    ui.host.set_driver("nouveau", boot_vga="1")
    ui.open()
    assert not ui.can_use("wizard-forward")
    gpus = ui.win._facts.gpus
    assert [str(gpu.address) for gpu in gpus] == ["0000:01:00.0", "0000:04:00.0"]
    problem, *rows = ui.rows("host-problems")
    assert problem == (
        "Error: No NVIDIA GPU is ready for passthrough. The lines below say why.",
        "",
    )
    assert rows == [
        ("Error: %s at %s" % (gpu.name, gpu.address), gpu.not_ready_reason) for gpu in gpus
    ]
    assert "Make the integrated GPU the primary display" in rows[0][1]

    ui.host.set_driver("nouveau", boot_vga="0")
    ui.click("host-recheck")
    ui.work()
    assert ui.rows("host-problems") == []
    ui.forward()
    assert ui.page == PAGE_RESOURCES


def test_bluevm_wizard_ui_host_open(make):
    """Open Host Check shows that page of the blueVM window; the wizard stays open"""
    ui = make().open()
    ui.click("host-open")
    assert ui.opened == [
        {"parentobj": ui.win, "conn": ui.conn, "page": "hostcheck", "vm_uuid": None}
    ]
    assert ui.is_open()
    assert ui.can_use("wizard-forward")


###########
# Workers #
###########


def test_bluevm_wizard_ui_stale_result(make):
    """
    The user goes on while a check runs: the result of the old one counts no
    more, whatever it says
    """
    ui = make().goto(PAGE_RESOURCES)
    ui.write("vm-name", "two words")
    ui.click("wizard-forward")
    assert ui.line() == (True, None, "Checking your choices...")
    assert not ui.can_use("wizard-forward")
    assert ui.can_use("wizard-back")
    assert ui.can_use("wizard-cancel")
    # A change ends the check, and Forward can be clicked at once
    ui.write("vm-name", "one-word")
    assert ui.line() == IDLE_LINE
    ui.click("wizard-forward")
    ui.work()
    assert ui.page == PAGE_RESOURCES
    assert ui.errors() == []
    assert ui.line() == (True, None, "Checking your choices...")
    ui.work()
    assert ui.page == PAGE_MEDIA

    # Back during the check
    ui.click("wizard-forward")
    ui.click("wizard-back")
    assert ui.page == PAGE_RESOURCES
    assert ui.line() == IDLE_LINE
    ui.work()
    assert ui.page == PAGE_RESOURCES
    assert ui.errors() == []
    assert ui.can_use("wizard-forward")

    # Closed during the check, and opened again: only the new checks count
    ui.click("wizard-forward")
    _rec(ui.win.err).answers = [("yes_no", True)]
    ui.click("wizard-cancel")
    ui.show()
    ui.work()
    assert ui.page == PAGE_HOST
    assert not ui.can_use("wizard-forward")
    ui.work()
    assert ui.page == PAGE_HOST
    assert ui.can_use("wizard-forward")
    assert ui.win._threads == []


def test_bluevm_wizard_ui_change_during_a_check(make):
    """
    Whatever the user changes while the page is checked ends the check: the
    wizard never goes on with a choice that it did not check
    """

    def check_changes(changes):
        shown = len(ui.errors())
        for change, *args in changes:
            ui.click("wizard-forward")
            assert ui.line()[0], args
            change(*args)
            assert ui.line() == IDLE_LINE, args
            ui.work()
            assert (ui.page, len(ui.errors())) == (page, shown), args

    page = PAGE_RESOURCES
    ui = make(topology=RYZEN).goto(page)
    ui.click("mem-custom")
    check_changes(
        [
            (ui.write, "vm-name", "other"),
            (ui.turn, "mem-custom-gib", 9),
            (ui.click, "mem-balanced"),
            (ui.turn, "cpu-cores", 2),
            # Two cores in this split too: only the split changes
            (ui.choose, "cpu-strategy", "default"),
        ]
    )
    ui.forward()
    page = PAGE_MEDIA
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    small = ui.win._facts.pool("small")
    check_changes(
        [
            (ui.write, "iso-windows", WINDOWS_ISO),
            (ui.write, "iso-virtio", "/other.iso"),
            (ui.write, "iso-virtio", VIRTIO_WIN_ISO),
            (ui.turn, "disk-size", 500),
            (ui.click, "disk-growth-ack"),
            # The size for this pool: only the pool changes then
            (ui.turn, "disk-size", wizard.suggest_disk_gib(small)),
            (ui.choose, "disk-pool", small.uuid),
            (ui.click, "disk-existing"),
            (ui.write, "disk-path", USED_DISK),
        ]
    )
    ui.forward()
    assert ui.page == PAGE_MEDIA
    check_changes([(ui.click, "disk-shared-ack")])
    ui.forward()
    assert ui.page == PAGE_GPU


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (RuntimeError("libvirt is <b>gone</b>"), "libvirt is <b>gone</b>"),
        (KeyError(), "KeyError"),
    ],
)
def test_bluevm_wizard_ui_worker_error(make, caplog, error, text):
    """
    A check that fails says so above the buttons, without a traceback, which
    goes to the log. Nothing goes on until Try Again runs it once more.
    """
    caplog.set_level(logging.DEBUG, logger="virtinst")
    ui = make()
    gather = ui.recorders["wizard.gather_host_facts"].func

    def fail(_conn):
        raise error

    ui.recorders["wizard.gather_host_facts"].func = fail
    ui.open()
    line = (
        "blueVM could not finish this step: %s\nClick Try Again. If it fails again, "
        "~/.cache/virt-manager/virt-manager.log has the details." % text
    )
    assert ui.line() == (False, "dialog-error", line)
    assert ui.can_use("wizard-retry")
    assert ui.focus() == "wizard-retry"
    assert not ui.can_use("wizard-forward")
    assert "Traceback (most recent call last)" in caplog.text
    assert ui.errors() == []

    ui.recorders["wizard.gather_host_facts"].func = gather
    ui.click("wizard-retry")
    assert ui.line() == (True, None, "Checking the host...")
    assert not ui.sees("wizard-retry")
    ui.work()
    assert ui.line() == IDLE_LINE
    assert ui.can_use("wizard-forward")
    assert not ui.sees("wizard-retry")

    # What an earlier check found does not count any more
    assert ui.sees("host-ready")
    ui.recorders["wizard.gather_host_facts"].func = fail
    ui.click("host-recheck")
    assert not ui.sees("host-ready")
    ui.work()
    assert ui.sees("wizard-retry")
    assert not ui.sees("host-ready")
    assert not ui.can_use("wizard-forward")


def test_bluevm_wizard_ui_worker_error_of_choices(make):
    """
    libvirt fails while a page is checked: Try Again checks the same choices
    again, and a change takes the error away
    """
    ui = make().goto(PAGE_RESOURCES)
    recorder = ui.recorders["wizard.check_page"]
    check_page = recorder.func

    def fail(*_args, **_kwargs):
        raise RuntimeError("no answer")

    recorder.func = fail
    ui.write("vm-name", "my-windows")
    ui.forward()
    assert ui.page == PAGE_RESOURCES
    assert "no answer" in ui.line()[2]
    ui.write("vm-name", "windows")
    assert ui.line() == IDLE_LINE
    assert not ui.sees("wizard-retry")
    ui.forward()
    recorder.func = check_page
    ui.click("wizard-retry")
    ui.work()
    assert ui.page == PAGE_MEDIA
    assert ui.checked(PAGE_RESOURCES).name == "windows"


def test_bluevm_wizard_ui_refresh_in_worker(make):
    """
    POOL-1: libvirt reads the storage pools again each time before the facts
    are read. That can take a while, so only the threads ask for it.
    """
    ui = make()
    calls = []

    def record(name):
        recorder = ui.recorders["wizard." + name]
        func = recorder.func
        recorder.func = lambda *args: calls.append(name) or func(*args)

    for name in ("refresh_pools", "gather_host_facts", "check_page", "build_preview"):
        record(name)

    def in_thread(action, *args):
        """What the thread calls that ``action`` starts"""
        action(*args)
        # The main loop checks a page only with the facts that it has
        assert set(calls) <= {"check_page"}
        del calls[:]
        gtkstub.run_thread(ui.win)
        found = calls[:]
        del calls[:]
        gtkstub.run_idle(ui.win)
        assert set(calls) <= {"check_page"}
        del calls[:]
        return found

    new_facts = ["refresh_pools", "gather_host_facts"]
    assert in_thread(ui.show) == new_facts
    assert in_thread(ui.click, "host-recheck") == new_facts
    ui.goto(PAGE_MEDIA)
    del calls[:]
    # No ISO file: the check runs again with the new facts
    assert in_thread(ui.click, "wizard-forward") == ["check_page"] + new_facts + ["check_page"]
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    assert in_thread(ui.click, "wizard-forward") == ["check_page"]
    assert ui.page == PAGE_GPU
    assert in_thread(ui.click, "wizard-forward") == new_facts + ["build_preview"]
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_one_refresh(make):
    """
    POOL-1: Cancel does not wait for the worker. When the wizard is opened
    again meanwhile, the next worker lets the first refresh end.
    """
    ui = make()
    running = []
    both = threading.Event()
    seen = []

    def refresh(_conn):
        running.append(None)
        if len(running) > 1:
            both.set()
        seen.append(both.wait(0.2))
        running.pop()

    ui.recorders["wizard.refresh_pools"].func = refresh
    ui.show()
    ui.click("wizard-cancel")
    ui.show()
    threads = [
        threading.Thread(target=gtkstub.run_thread, args=[ui.win], daemon=True) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    # Each had its turn, and never while the other one ran
    assert seen == [False, False]
    gtkstub.run_idle(ui.win)
    assert ui.can_use("wizard-forward")


def test_bluevm_wizard_ui_refresh_error(make, monkeypatch):
    """POOL-1: libvirt cannot refresh the pools now. The wizard goes on with the old numbers."""

    def busy(_pool, _flags=0):
        raise libvirt_error(message="the pool has asynchronous jobs running")

    ui = make()
    free = wizard.gather_host_facts(ui.host.conn).pool("default").available
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", busy)
    ui.goto(PAGE_SUMMARY)
    assert ui.recorders["wizard.refresh_pools"].calls
    assert ui.errors() == []
    assert ui.win._facts.pool("default").available == free
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_refresh_bug(make):
    """
    POOL-1: a refresh that ends with an error of another kind, as when the
    connection is closed meanwhile, does not keep the next worker waiting
    """
    ui = make()
    recorder = ui.recorders["wizard.refresh_pools"]
    refresh_pools = recorder.func

    def fail(_conn):
        raise AttributeError("'NoneType' object has no attribute 'listAllStoragePools'")

    recorder.func = fail
    ui.open()
    assert ui.sees("wizard-retry")
    # With a closed lock Try Again would wait here without an end
    assert not ui.win._refresh_lock.locked()
    recorder.func = refresh_pools
    ui.click("wizard-retry")
    ui.work()
    assert ui.can_use("wizard-forward")


@pytest.mark.parametrize("page", [PAGE_RESOURCES, PAGE_MEDIA])
def test_bluevm_wizard_ui_error_gone(make, page):
    """
    An error that holds only for the old facts keeps nobody on the page. What
    it said about the other VMs with the disk image is gone too.
    """
    ui = make().goto(page)
    if page == PAGE_MEDIA:
        ui.write("iso-windows", WINDOWS_ISO)
        ui.write("iso-virtio", VIRTIO_WIN_ISO)
        ui.click("disk-existing")
        ui.write("disk-path", IMAGES + "existing.qcow2")
    old = ui.win._facts
    recorder = ui.recorders["wizard.check_page"]
    check_page = recorder.func

    def check(conn, name, choices, facts, results):
        if facts is old and not choices.disk_shared_ack:
            return [_error(name, None, "Another VM used it")]
        return check_page(conn, name, choices, facts, results)

    recorder.func = check
    ui.forward()
    assert ui.page == PAGES[PAGES.index(page) + 1]
    assert ui.errors() == []
    assert ui.win._facts is not old
    ui.click("wizard-back")
    assert "Another VM used it" not in str(ui.rows(page + "-problems"))
    if page == PAGE_MEDIA:
        assert ui.text("disk-erase-note") == ERASE_NOTE
        assert not ui.sees("disk-shared-ack")


@pytest.mark.parametrize(
    ("state", "line"),
    [
        (
            "disconnected",
            (
                False,
                "dialog-error",
                "The connection is not active. Connect it in the main window, and enter the "
                "password within 30 seconds when a window asks for it. Then blueVM checks the "
                "host again.",
            ),
        ),
        (
            "connecting",
            (
                False,
                "dialog-information",
                "Connecting... blueVM checks the host when the connection is active.",
            ),
        ),
    ],
)
def test_bluevm_wizard_ui_inactive_connection(make, state, line):
    """A wizard on an inactive connection says so and checks the host once it is active"""
    ui = make(conn_state=state)
    ui.show()
    assert ui.win._threads == []
    assert ui.line() == line
    assert not ui.can_use("wizard-forward")
    assert not ui.can_use("host-recheck")
    _rec(ui.conn).pretty_desc = "QEMU/KVM: other"
    ui.set_conn_state("active")
    assert _last(ui.win.topwin, "set_title") == ("QEMU/KVM: other - New Windows VM - blueVM",)
    assert ui.line() == (True, None, "Checking the host...")
    # The same state again: no second check
    ui.conn.emit("state-changed")
    assert len(ui.win._threads) == 1
    ui.work()
    assert ui.can_use("wizard-forward")


def test_bluevm_wizard_ui_connection_lost(make):
    """
    The connection goes away and comes back: a running check does not count,
    the wizard checks the host again, and the choices stay
    """
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.click("wizard-forward")
    ui.set_conn_state("disconnected")
    assert "The connection is not active." in ui.line()[2]
    ui.work()
    assert ui.page == PAGE_MEDIA
    assert not ui.can_use("wizard-forward")
    assert ui.can_use("wizard-back")
    assert ui.can_use("wizard-cancel")

    ui.set_conn_state("active")
    assert ui.page == PAGE_HOST
    assert ui.line() == (True, None, "Checking the host...")
    ui.work()
    assert ui.choices().install_iso == WINDOWS_ISO
    ui.goto(PAGE_GPU)

    # A hidden wizard does nothing
    _rec(ui.win.err).answers = [("yes_no", True)]
    ui.click("wizard-cancel")
    ui.set_conn_state("disconnected")
    ui.set_conn_state("active")
    assert ui.win._threads == []
    assert not ui.is_open()


##############
# Navigation #
##############


def test_bluevm_wizard_ui_pages(make):
    """
    Forward and Back go through the five pages. Create shows on the summary
    page only, and Enter goes to the next page but never creates the VM.
    """
    ui = make().open()
    titles = [
        "Host check",
        "Name, memory and CPU",
        "Windows files and disk",
        "GPU and display",
        "Summary",
    ]
    focus = ["wizard-forward", "vm-name", "iso-windows", "wizard-forward", "page-summary"]
    for number, page in enumerate(PAGES):
        ui.goto(page)
        is_last = page == PAGE_SUMMARY
        assert ui.text("wizard-header") == "Step %d of 5: %s" % (number + 1, titles[number])
        assert ui.focus() == focus[number]
        assert ui.can_use("wizard-back") == (number > 0)
        assert ui.sees("wizard-forward") == (not is_last)
        assert ui.sees("wizard-create") == is_last
        default = None if is_last else ui.widget("wizard-forward")
        assert _last(ui.win.topwin, "set_default") == (default,)
    assert ui.can_use("wizard-create")
    for page in reversed(PAGES[:-1]):
        ui.click("wizard-back")
        assert ui.page == page
    assert not ui.can_use("wizard-back")
    assert ui.errors() == []


def test_bluevm_wizard_ui_scrolls_to_focus(make):
    """A page that is taller than the window scrolls to the widget with the focus"""
    ui = make()
    for page in PAGES:
        assert _last(ui.widget(page + "-viewport"), "set_focus_vadjustment") == (
            ui.widget(page + "-vadjustment"),
        )


def test_bluevm_wizard_ui_validation_error(make):
    """
    An error keeps the user on the page: a dialog says what is wrong and
    what to do, the page lists it, and the field has the focus. The list
    goes away with the next change.
    """
    ui = make().goto(PAGE_RESOURCES)
    ui.write("vm-name", "my windows")
    (message,) = _messages(ui.problems())
    ui.forward()
    assert ui.errors() == [("val_err", message, RESOURCES_HINT, "Input Error")]
    assert ui.page == PAGE_RESOURCES
    assert ui.line() == IDLE_LINE
    assert ui.rows("resources-problems") == [("Error: " + message, "")]
    assert ui.focus() == "vm-name"
    assert ui.can_use("wizard-forward")

    ui.write("vm-name", "windows")
    assert ui.rows("resources-problems") == []
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert len(ui.errors()) == 1


def test_bluevm_wizard_ui_several_errors(make):
    """
    The dialog names the first of several errors and says that there are
    more: the page shows all of them
    """
    ui = make().goto(PAGE_MEDIA)
    missing = _messages(ui.problems())
    ui.forward()
    assert [message.split(".")[0] for message in missing] == [
        "Choose the Windows 11 ISO",
        "Choose the virtio-win ISO",
    ]
    ((method, message, hint, _title),) = ui.errors()
    assert (method, message) == ("val_err", missing[0])
    assert hint == "This page shows 1 more problem. " + MEDIA_HINT
    assert ui.rows("media-problems")[:2] == [("Error: " + message, "") for message in missing]
    assert ui.focus() == "iso-windows"

    ui.recorders["wizard.check_page"].func = lambda *_args: [
        _warning(PAGE_MEDIA, "disk_gib", "A warning"),
        _error(PAGE_MEDIA, "virtio_win_iso", "First"),
        _error(PAGE_MEDIA, "volume_name", "A field without a widget"),
        _error(PAGE_MEDIA, None, "No field"),
    ]
    ui.forward()
    assert ui.errors()[1][1:3] == ("First", "This page shows 2 more problems. " + MEDIA_HINT)
    # The worst first, and every one: the model decides what a page can say
    assert ui.rows("media-problems") == [
        ("Error: First", ""),
        ("Error: A field without a widget", ""),
        ("Error: No field", ""),
        ("Warning: A warning", ""),
    ]
    assert ui.focus() == "iso-virtio"


@pytest.mark.parametrize(
    ("page", "field", "focus", "hint"),
    [
        (PAGE_RESOURCES, "name", "vm-name", RESOURCES_HINT),
        (
            PAGE_RESOURCES,
            "memory_profile",
            "wizard-forward",
            "Choose Custom and at most 26 GiB of memory, then click Forward again.",
        ),
        (PAGE_RESOURCES, "cpu_strategy", "wizard-forward", RESOURCES_HINT),
        (PAGE_MEDIA, "install_iso", "iso-windows", MEDIA_HINT),
        (PAGE_MEDIA, "virtio_win_iso", "iso-virtio", MEDIA_HINT),
        (PAGE_MEDIA, "disk_gib", "disk-size", MEDIA_HINT),
        (PAGE_MEDIA, "pool_name", "wizard-forward", MEDIA_HINT),
        (PAGE_MEDIA, "new_in_a_later_version", "wizard-forward", MEDIA_HINT),
        (PAGE_GPU, "gpu_address", "wizard-forward", GPU_HINT),
    ],
)
def test_bluevm_wizard_ui_error_focus(make, page, field, focus, hint):
    """
    After an error the focus is in the field that it is about, if there is
    one, and the dialog says what to do
    """
    ui = make().goto(page)
    ui.recorders["wizard.check_page"].func = lambda *_args: [_error(page, field, "Wrong")]
    ui.forward()
    assert ui.page == page
    assert ui.focus() == focus
    assert ui.errors()[-1][:3] == ("val_err", "Wrong", hint)


def test_bluevm_wizard_ui_typed_number(make, monkeypatch):
    """
    Forward takes the focus before it reads the fields: in GTK 3 a number
    that was typed counts only when its field loses the focus, and Alt+F
    leaves the focus in the field
    """
    ui = make().goto(PAGE_RESOURCES)
    ui.click("mem-custom")

    def set_focus(_window, focus):
        if focus is not ui.widget("mem-custom-gib"):
            ui.widget("mem-custom-gib").set_value(9)

    monkeypatch.setitem(gtkstub._METHODS, (Gtk.Window, "set_focus"), set_focus)
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert ui.checked(PAGE_RESOURCES).custom_gib == 9


def test_bluevm_wizard_ui_back_drops_the_preview(make):
    """
    Back from the summary drops its preview: Create works only on a preview
    of the choices that the user sees
    """
    ui = make().goto(PAGE_SUMMARY)
    assert ui.can_use("wizard-create")
    ui.click("wizard-back")
    assert ui.win._preview is None
    ui.choose("lg-resolution", "3840x2160")
    ui.click("wizard-forward")
    # While the new preview is made
    assert ui.page == PAGE_SUMMARY
    assert ui.line() == (True, None, "Preparing the summary...")
    assert not ui.can_use("wizard-create")
    assert not ui.sees("summary-content")
    ui.work()
    assert ui.sees("summary-content")
    assert ui.can_use("wizard-create")
    previews = [call["choices"] for call in ui.recorders["wizard.build_preview"].calls]
    assert [(choices.lg_width, choices.lg_height) for choices in previews] == [
        (1920, 1080),
        (3840, 2160),
    ]
    assert ui.win._preview.choices.lg_width == 3840

    # Back while it is made: the summary page does not get the old result
    ui.click("wizard-back")
    ui.click("wizard-forward")
    ui.click("wizard-back")
    ui.work()
    assert ui.win._preview is None
    assert ui.page == PAGE_GPU


@pytest.mark.parametrize("how", ["wizard-cancel", "Escape", "delete-event"])
def test_bluevm_wizard_ui_cancel(make, how):
    """
    Cancel, Escape and the close button of the window close an unchanged
    wizard at once, and ask before they drop changed choices
    """

    def cancel(session):
        if how == "Escape":
            session.press("Escape")
        elif how == "delete-event":
            # True: GTK does not destroy the window
            assert session.widget("vmm-bluevm-wizard").emit(how, Gdk.Event())
        else:
            session.click(how)

    ui = make().goto(PAGE_RESOURCES)
    ui.press("a")
    assert ui.is_open()
    cancel(ui)
    assert not ui.is_open()
    assert _rec(ui.engine).windows == 1
    assert ui.errors() == []

    ui.goto(PAGE_RESOURCES)
    assert _rec(ui.engine).windows == 2
    ui.click("mem-balanced")
    _rec(ui.win.err).answers = [("yes_no", False)]
    cancel(ui)
    assert ui.errors() == [("yes_no", "Discard the choices for the new VM?", None, None)]
    assert ui.is_open()
    assert ui.page == PAGE_RESOURCES
    assert ui.choices().memory_profile == PROFILE_BALANCED
    ui.forward()
    assert ui.page == PAGE_MEDIA

    _rec(ui.win.err).answers = [("yes_no", True)]
    cancel(ui)
    assert not ui.is_open()
    assert _rec(ui.engine).windows == 1
    # The next wizard starts over
    ui.show()
    assert ui.page == PAGE_HOST
    assert not ui.can_use("wizard-forward")
    ui.work()
    assert ui.choices().memory_profile == PROFILE_DEFAULT


def test_bluevm_wizard_ui_cancel_before_the_facts(make):
    """While the first check runs there are no choices to lose"""
    ui = make()
    ui.show()
    ui.click("wizard-cancel")
    assert not ui.is_open()
    ui.work()
    assert ui.win._facts is None
    # Closing a closed window does not count twice
    assert ui.win.close() == 1
    assert _rec(ui.engine).windows == 1


@pytest.mark.parametrize(
    ("topology", "facts"),
    [
        (APU, {}),
        (RYZEN, {}),
        # The recommended CPU split is not the first of the list
        ("amd-8c16t-zen2-apu.xml", {}),
        (APU, {"pools": []}),
        (APU, {"pools": [_pool("small", 5), _pool("other", 500)]}),
        (APU, {"gpus": []}),
        (APU, {"gpus": [_gpu(reason="Not this one"), _gpu((GPU_2, GPU_2_AUDIO))]}),
        (APU, {"topology": None, "topology_error": "No topology"}),
        (APU, {"virtio_win_hint": wizard.VIRTIO_WIN_HINT}),
        (APU, {"host_memory_kib": None}),
        (APU, {"host_memory_kib": 6 * GIB_KIB}),
    ],
)
def test_bluevm_wizard_ui_suggestions(make, topology, facts):
    """
    What the new wizard suggests on each kind of host is no change of the
    user: Cancel does not ask
    """
    ui = make(topology=topology)
    ui.host.facts = facts
    ui.open()
    choices = ui.choices()
    assert choices == ui.win._suggested
    found = ui.win._facts
    pools = [pool for pool in found.pools if pool.can_create_qcow2]
    pool = pools[0] if pools else None
    recommended = [option for option in wizard.cpu_options(found.topology) if option.recommended]
    assert choices == wizard.WizardChoices(
        name=DEFAULT_VM_NAME,
        cpu_strategy=recommended[0].strategy if recommended else None,
        virtio_win_iso=found.virtio_win_hint,
        pool_name=pool.name if pool else None,
        pool_uuid=pool.uuid if pool else None,
        disk_gib=wizard.suggest_disk_gib(pool) if pool else wizard.DEFAULT_DISK_GIB,
        gpu_address=found.ready_gpus[0].address if found.ready_gpus else None,
    )
    ui.click("wizard-cancel")
    assert not ui.is_open()


def test_bluevm_wizard_ui_choices_round_trip(make):
    """The widgets show every choice that they can read"""
    ui = make(topology=RYZEN)
    ui.host.facts["gpus"] = [_gpu(), _gpu((GPU_2, GPU_2_AUDIO))]
    ui.host.facts["pools"] = [_pool("default", 500), _pool("other", 50)]
    ui.open()
    changed = wizard.WizardChoices(
        name="other",
        memory_profile=MEMORY_CUSTOM,
        custom_gib=9,
        cpu_strategy="default",
        max_vm_cores=3,
        install_iso="/a.iso",
        virtio_win_iso="/b.iso",
        disk_mode=DISK_EXISTING,
        pool_name="other",
        pool_uuid="uuid-of-other",
        disk_gib=200,
        disk_path="/c.qcow2",
        disk_growth_ack=True,
        disk_shared_ack=True,
        gpu_address=GPU_2,
        looking_glass=False,
        lg_width=2560,
        lg_height=1440,
    )
    fresh = wizard.WizardChoices()
    same = [
        field.name
        for field in dataclasses.fields(changed)
        if getattr(changed, field.name) == getattr(fresh, field.name)
    ]
    # The window never names the volume: the model suggests its name
    assert same == ["volume_name"]
    ui.win._set_choices(changed)
    assert ui.choices() == changed
    ui.win._set_choices(dataclasses.replace(changed, gpu_address=None))
    assert ui.choices().gpu_address is None
    ui.win._set_choices(ui.win._suggested)
    assert ui.choices() == ui.win._suggested


def test_bluevm_wizard_ui_choices_survive_new_facts(make):
    """
    After Check Again the choices of the user stay, and the others follow
    the new suggestions
    """
    ui = make()
    ui.host.facts["pools"] = [_pool("default", 100), _pool("other", 500)]
    ui.goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.click("wizard-back")
    ui.click("mem-balanced")
    ui.turn("cpu-cores", 2)
    ui.click("wizard-back")
    assert ui.choices().disk_gib == 80

    ui.host.facts["pools"] = [_pool("default", 90), _pool("other", 500)]
    ui.host.facts["virtio_win_hint"] = wizard.VIRTIO_WIN_HINT
    ui.recorders["wizard.suggest_vm_name"].func = lambda _conn: "win11-nvidia-2"
    ui.click("host-recheck")
    ui.work()
    choices = ui.choices()
    assert (choices.install_iso, choices.memory_profile) == (WINDOWS_ISO, PROFILE_BALANCED)
    assert choices.max_vm_cores == 2
    assert (choices.name, choices.disk_gib) == ("win11-nvidia-2", 70)
    assert choices.virtio_win_iso == wizard.VIRTIO_WIN_HINT

    # Undone changes are no changes
    ui.goto(PAGE_RESOURCES)
    ui.click("mem-default")
    ui.turn("cpu-cores", 5)
    ui.forward()
    ui.write("iso-windows", "")
    ui.click("wizard-cancel")
    assert not ui.is_open()
    assert ui.errors() == []


def test_bluevm_wizard_ui_new_facts_are_no_change(make):
    """
    The window fills its widgets again after Check Again: that is no change
    by the user, which would drop the result of a worker
    """
    ui = make()
    ui.host.facts["gpus"] = [_gpu(), _gpu((GPU_2, GPU_2_AUDIO))]
    ui.goto(PAGE_GPU)
    row = _children(ui.widget("gpu-list"))[1]
    _children(_children(row)[0])[0].clicked()
    for _page in range(3):
        ui.click("wizard-back")
    # Now each page gets another value
    ui.host.facts["pools"] = [_pool("other", 90)]
    ui.recorders["wizard.suggest_vm_name"].func = lambda _conn: "win11-nvidia-2"
    ui.click("host-recheck")
    generation = ui.win._generation
    ui.work()
    assert ui.win._generation == generation
    choices = ui.choices()
    assert (choices.name, choices.pool_name, choices.disk_gib) == ("win11-nvidia-2", "other", 70)
    assert choices.gpu_address == GPU_2


#################
# Resource page #
#################


def test_bluevm_wizard_ui_memory(make):
    """The memory buttons and the size field give the memory choice, and the page the plan"""
    ui = make().goto(PAGE_RESOURCES)
    for name, profile in (("mem-default", PROFILE_DEFAULT), ("mem-balanced", PROFILE_BALANCED)):
        label = _rec(ui.widget(name)).ui_properties["label"]
        assert "%d GiB for Windows" % PROFILE_VM_GIB[profile] in label
    assert ui.choices().memory_profile == PROFILE_DEFAULT
    assert "Memory: 24 GiB for Windows" in ui.text("mem-host-keeps")
    plan = wizard.memory_plan(ui.choices(), ui.win._facts)
    assert ui.text("mem-host-keeps") == wizard.memory_text(plan)
    assert not ui.can_use("mem-custom-gib")

    ui.click("mem-balanced")
    choices = ui.choices()
    assert (choices.memory_profile, choices.custom_gib) == (PROFILE_BALANCED, None)
    assert "Memory: 16 GiB for Windows" in ui.text("mem-host-keeps")

    ui.click("mem-custom")
    # 31 GiB in the host, 4 GiB of them for the host and 0.55 GiB for QEMU
    assert ui.widget("mem-custom-gib").get_range() == (4, 26)
    ui.turn("mem-custom-gib", 26)
    choices = ui.choices()
    assert (choices.memory_profile, choices.custom_gib) == (MEMORY_CUSTOM, 26)
    assert "Memory: 26 GiB for Windows" in ui.text("mem-host-keeps")
    warnings = wizard.memory_plan(choices, ui.win._facts).warnings
    assert warnings
    assert ui.text("mem-warnings") == "\n".join("Warning: " + text for text in warnings)
    ui.turn("mem-custom-gib", 12)
    assert ui.text("mem-warnings") is None
    ui.forward()
    assert ui.page == PAGE_MEDIA
    checked = ui.checked(PAGE_RESOURCES)
    assert (checked.memory_profile, checked.custom_gib) == (MEMORY_CUSTOM, 12)
    assert type(checked.custom_gib) is int  # pylint: disable=unidiomatic-typecheck


@pytest.mark.parametrize(
    ("host_gib", "max_gib", "hint"),
    [
        (24, 19, "Choose Custom and at most 19 GiB of memory, then click Forward again."),
        (9, 4, "Choose Custom and at most 4 GiB of memory, then click Forward again."),
        # Not even the smallest VM fits
        (8, 4, "No choice on this page can help: the host needs more memory."),
    ],
)
def test_bluevm_wizard_ui_too_much_memory(make, host_gib, max_gib, hint):
    """
    A host with less memory than the default profile needs: the page shows
    the error at once, and Forward says which size fits
    """
    ui = make()
    ui.host.facts["host_memory_kib"] = host_gib * GIB_KIB
    ui.goto(PAGE_RESOURCES)
    with pytest.raises(ValueError) as error:
        wizard.memory_plan(ui.choices(), ui.win._facts)
    assert ui.text("mem-host-keeps") is None
    assert ui.text("mem-warnings") == "Error: %s" % error.value
    ui.forward()
    assert ui.page == PAGE_RESOURCES
    assert ui.errors() == [("val_err", str(error.value), hint, "Input Error")]
    # The page has the error already
    assert ui.rows("resources-problems") == []
    ui.click("mem-custom")
    assert ui.widget("mem-custom-gib").get_range() == (4, max_gib)


def test_bluevm_wizard_ui_memory_display(make):
    """
    How much memory fits depends on the display, which the user chooses two
    pages later: the summary says which size fits, and the field takes no
    larger one any more. An error on the first page counts the display too.
    """
    ui = make()
    ui.host.preview = None
    # Room for 20 GiB with Looking Glass at 1920x1080 and for 19 GiB at 3840x2160
    ui.host.facts["host_memory_kib"] = 25176 * 1024
    ui.goto(PAGE_RESOURCES)
    ui.click("mem-custom")
    assert ui.widget("mem-custom-gib").get_range() == (4, 20)
    ui.turn("mem-custom-gib", 20)
    ui.goto(PAGE_GPU)
    ui.choose("lg-resolution", "3840x2160")
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    ((title, text),) = ui.rows("summary-problems")
    assert title == "Error: Name, memory and CPU"
    assert text.endswith("Choose 19 GiB or less.")
    assert not ui.can_use("wizard-create")
    assert ui.widget("mem-custom-gib").get_range() == (4, 19)

    while ui.page != PAGE_RESOURCES:
        ui.click("wizard-back")
    ui.click("mem-default")
    ui.forward()
    ((_method, message, hint, _title),) = ui.errors()
    assert message.endswith("Choose 19 GiB or less.")
    assert hint == "Choose Custom and at most 19 GiB of memory, then click Forward again."


def test_bluevm_wizard_ui_unknown_memory(make):
    """Without the size of the host memory the user can choose up to 256 GiB, with a warning"""
    ui = make()
    ui.host.facts["host_memory_kib"] = None
    ui.goto(PAGE_RESOURCES)
    ui.click("mem-custom")
    assert ui.widget("mem-custom-gib").get_range() == (4, 256)
    assert "The host keeps" not in ui.text("mem-host-keeps")
    (warning,) = _messages(ui.problems(), SEVERITY_WARNING)
    assert "blueVM could not read how much memory the host has" in warning
    assert ui.text("mem-warnings") == "Warning: " + warning
    ui.forward()
    assert ui.page == PAGE_MEDIA
    ui.click("wizard-back")
    assert ui.rows("resources-problems") == []


def test_bluevm_wizard_ui_cpu(make):
    """The CPU box offers the splits of this host only, and the core field follows the split"""
    ui = make(topology=RYZEN).goto(PAGE_RESOURCES)
    options = wizard.cpu_options(ui.host.topology)
    assert [(option.strategy, option.recommended) for option in options] == [
        ("l3", True),
        ("default", False),
    ]
    assert _rec(ui.widget("cpu-strategy")).rows == [
        ("l3", options[0].label + " (recommended)"),
        ("default", options[1].label),
    ]
    choices = ui.choices()
    assert (choices.cpu_strategy, choices.max_vm_cores) == ("l3", None)
    assert ui.widget("cpu-cores").get_range() == (1, 6)
    assert "CPU: 12 vCPUs (6 cores, 2 threads each)" in ui.text("cpu-summary")

    # As many cores as there are follow the split
    ui.choose("cpu-strategy", "default")
    assert ui.widget("cpu-cores").get_range() == (1, 11)
    choices = ui.choices()
    assert (choices.cpu_strategy, choices.max_vm_cores) == ("default", None)
    assert "(11 cores, 2 threads each)" in ui.text("cpu-summary")
    # A number that the user chose stays while it fits
    ui.turn("cpu-cores", 4)
    assert ui.choices().max_vm_cores == 4
    assert "CPU: 8 vCPUs (4 cores, 2 threads each)" in ui.text("cpu-summary")
    ui.choose("cpu-strategy", "l3")
    assert ui.choices().max_vm_cores == 4
    ui.choose("cpu-strategy", "default")
    ui.turn("cpu-cores", 8)
    ui.choose("cpu-strategy", "l3")
    assert ui.choices().max_vm_cores is None
    assert ui.widget("cpu-cores").get_value() == 6
    ui.forward()
    checked = ui.checked(PAGE_RESOURCES)
    assert (checked.cpu_strategy, checked.max_vm_cores) == ("l3", None)


def test_bluevm_wizard_ui_cpu_warnings(make):
    """The page shows the warnings of the CPU plan"""
    ui = make(topology="intel-hybrid-8p16e.xml").goto(PAGE_RESOURCES)
    warnings = wizard.cpu_plan(ui.choices(), ui.win._facts).warnings
    assert warnings
    assert ui.text("cpu-warnings") == "\n".join("Warning: " + text for text in warnings)
    ui.turn("cpu-cores", 2)
    assert ui.text("cpu-warnings") is None


def test_bluevm_wizard_ui_no_topology(make):
    """Without a CPU topology the page says so, and where to go"""
    ui = make()
    ui.host.facts.update(topology=None, topology_error="libvirt does not tell the CPU topology.")
    ui.goto(PAGE_RESOURCES)
    assert not ui.can_use("cpu-strategy")
    assert not ui.can_use("cpu-cores")
    assert ui.text("cpu-summary") is None
    assert ui.text("cpu-warnings") == "Error: libvirt does not tell the CPU topology."
    ui.forward()
    assert ui.page == PAGE_RESOURCES
    assert ui.errors()[0][1:3] == (
        "libvirt does not tell the CPU topology.",
        "Go back to the first page and click Check Again.",
    )


def test_bluevm_wizard_ui_name_in_use(make):
    """The name of another VM is refused with a free one"""
    ui = make().goto(PAGE_RESOURCES)
    assert ui.widget("vm-name").get_text() == DEFAULT_VM_NAME
    ui.write("vm-name", " plain-vm ")
    assert ui.choices().name == "plain-vm"
    ui.forward()
    ((_method, message, hint, _title),) = ui.errors()
    assert message.endswith("The name '%s' is free." % DEFAULT_VM_NAME)
    assert hint == RESOURCES_HINT


##############
# Media page #
##############


@pytest.mark.parametrize("entry", ["iso-windows", "iso-virtio"])
def test_bluevm_wizard_ui_browse_file(make, entry):
    """
    Browse of an ISO file opens the file chooser at once, which fills its
    own field; Cancel changes nothing
    """
    ui = make().goto(PAGE_MEDIA)
    expected = dict({"iso-windows": "", "iso-virtio": ""}, **{entry: ISO_IN_HOME})
    ui.chooser.answers = [ISO_IN_HOME, None]
    for _answer in range(2):
        ui.click(entry + "-browse")
        assert {name: ui.widget(name).get_text() for name in expected} == expected
        shown = ui.chooser.shown[-1]
        assert (shown.title, shown.parent) == ("Locate ISO media", ui.win.topwin)
    assert ui.chooser.answers == []
    assert ui.browsers == []


def test_bluevm_wizard_ui_browse_folder(make, monkeypatch, tmp_path):
    """
    The file chooser starts where the user finds the file: in the folder of
    the file in the field, else in the one of the last choice, else in
    Downloads. A folder that is gone or that the user cannot read counts for
    nothing.
    """
    downloads, last, own, gone = [
        str(tmp_path / name) for name in ("downloads", "last", "own", "gone")
    ]
    for folder in (downloads, last, own):
        os.mkdir(folder)
    ui = make().goto(PAGE_MEDIA)

    def start(entry, path=None):
        ui.chooser.answers = [path]
        ui.click(entry + "-browse")
        return ui.chooser.shown[-1].folder

    # Not every user has a Downloads folder
    assert start("iso-windows") is None
    ui.chooser.downloads = gone
    assert start("iso-windows") is None
    ui.chooser.downloads = downloads
    assert start("iso-windows") == downloads

    assert start("iso-windows", last + "/win.iso") == downloads
    assert start("iso-virtio") == last
    ui.write("iso-virtio", own + "/virtio-win.iso")
    assert start("iso-virtio") == own
    ui.write("iso-virtio", gone + "/virtio-win.iso")
    assert start("iso-virtio") == last
    # The dialogs of virt-manager for ISO files start there too
    assert ui.config.get_default_directory("media") == last
    os.rmdir(last)
    assert start("iso-virtio") == downloads

    # Like the folder of a pool. The patch is for root, who can read every folder.
    access = os.access
    monkeypatch.setattr(os, "access", lambda path, *args: path != own and access(path, *args))
    ui.write("iso-virtio", own + "/virtio-win.iso")
    assert start("iso-virtio") == downloads


def test_bluevm_wizard_ui_connection_lost_while_browsing(make):
    """
    The connection goes away while the file chooser is open: the file that
    the user chooses then changes nothing
    """
    ui = make().goto(PAGE_MEDIA)

    def reconnect():
        ui.set_conn_state("disconnected")
        ui.set_conn_state("active")

    ui.chooser.meanwhile = reconnect
    ui.chooser.answers = [ISO_IN_HOME]
    ui.click("iso-windows-browse")
    assert ui.page == PAGE_HOST
    assert ui.widget("iso-windows").get_text() == ""
    ui.work()
    while ui.page != PAGE_MEDIA:
        ui.forward()

    ui.chooser.meanwhile = lambda: ui.connmanager.emit("conn-removed", ui.conn.get_uri())
    ui.chooser.answers = [ISO_IN_HOME]
    ui.click("iso-windows-browse")
    assert ui.win.conn is None
    assert ui.errors() == []


def test_bluevm_wizard_ui_no_connection_after_browsing(make):
    """
    The connection is still away when the file chooser ends: the file stays
    in its field, and no check runs without libvirt
    """
    ui = make().goto(PAGE_MEDIA)
    ui.chooser.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.chooser.answers = [ISO_IN_HOME]
    ui.click("iso-windows-browse")
    assert ui.widget("iso-windows").get_text() == ISO_IN_HOME
    assert ui.win._threads == []
    assert "The connection is not active." in ui.line()[2]


@pytest.mark.parametrize(
    ("variant", "button", "entry", "reason", "path"),
    [
        (VARIANT_MAIN, "iso-windows-pool", "iso-windows", "REASON_ISO_MEDIA", WINDOWS_ISO),
        (VARIANT_MAIN, "iso-virtio-pool", "iso-virtio", "REASON_ISO_MEDIA", VIRTIO_WIN_ISO),
        (VARIANT_MAIN, "disk-browse", "disk-path", "REASON_IMAGE", USED_DISK),
        # A file of this computer is no use to another host
        (VARIANT_REMOTE, "iso-windows-browse", "iso-windows", "REASON_ISO_MEDIA", WINDOWS_ISO),
        (VARIANT_REMOTE, "iso-virtio-browse", "iso-virtio", "REASON_ISO_MEDIA", VIRTIO_WIN_ISO),
    ],
)
def test_bluevm_wizard_ui_browse_pools(make, variant, button, entry, reason, path):
    """
    The buttons for the storage pools let the storage browser fill their own
    field. On a remote host these are the Browse buttons, and no others show.
    Only an ISO file is checked at once.
    """
    ui = make(variant=variant).goto(PAGE_MEDIA)
    for name in ("iso-windows-pool", "iso-virtio-pool"):
        assert ui.sees(name) == (variant == VARIANT_MAIN)
    ui.click("disk-existing")
    assert ui.browsers == []
    ui.click(button)
    (browser,) = ui.browsers
    assert browser.conn is ui.conn
    calls = _rec(browser).calls
    assert ("set_vm_name", DEFAULT_VM_NAME) in calls
    assert ("set_browse_reason", getattr(gtkstub.FakeStorageBrowser, reason)) in calls
    assert calls[-1] == ("show", ui.win.topwin)
    gtkstub.choose_path(browser, path)
    paths = {
        name: ui.widget(name).get_text() for name in ("iso-windows", "iso-virtio", "disk-path")
    }
    assert paths == dict({"iso-windows": "", "iso-virtio": "", "disk-path": ""}, **{entry: path})
    assert bool(ui.win._threads) == (entry != "disk-path")
    assert ui.chooser.shown == []


def test_bluevm_wizard_ui_browser_is_shared(make):
    """
    The three buttons share one storage browser. It closes with the page
    that it would change, and with the window.
    """
    ui = make().goto(PAGE_MEDIA)
    ui.click("iso-windows-pool")
    ui.click("iso-virtio-pool")
    (browser,) = ui.browsers
    gtkstub.choose_path(browser, VIRTIO_WIN_ISO)
    assert ui.widget("iso-windows").get_text() == ""
    assert ui.widget("iso-virtio").get_text() == VIRTIO_WIN_ISO

    calls = _rec(browser).calls
    ui.click("iso-windows-pool")
    assert calls[-1] == ("show", ui.win.topwin)
    ui.click("wizard-back")
    assert calls[-1] == ("close",)
    ui.forward()
    ui.click("iso-windows-pool")
    ui.win.close()
    assert calls[-1] == ("close",)
    ui.win.cleanup()
    assert calls[-1] == ("cleanup",)


def test_bluevm_wizard_ui_pools(make):
    """
    A new disk goes into an active pool that can hold a qcow2 file: the
    default pool first, no logical and no inactive pool
    """
    ui = make().goto(PAGE_MEDIA)
    names = [name for _uuid, name in _rec(ui.widget("disk-pool")).rows]
    assert names[0] == "default"
    assert "small" in names
    assert "blockpool" in [pool.name for pool in ui.win._facts.pools]
    assert "blockpool" not in names
    assert "offline" not in names
    pool = ui.win._facts.pool("default")
    choices = ui.choices()
    assert (choices.disk_mode, choices.pool_name, choices.pool_uuid) == (
        DISK_NEW,
        "default",
        pool.uuid,
    )
    assert choices.disk_gib == wizard.suggest_disk_gib(pool)
    assert ui.text("disk-pool-free") == wizard.format_size(pool.available) + " free"

    # Another pool brings its own size and its own free space
    small = ui.win._facts.pool("small")
    ui.choose("disk-pool", small.uuid)
    choices = ui.choices()
    assert (choices.pool_name, choices.pool_uuid) == ("small", small.uuid)
    assert choices.disk_gib == wizard.suggest_disk_gib(small) != wizard.suggest_disk_gib(pool)
    assert ui.text("disk-pool-free").startswith(wizard.format_size(small.available))


def test_bluevm_wizard_ui_no_pool(make):
    """
    Without a pool for a new disk the page says how to get one, and Forward
    looks again
    """
    ui = make()
    ui.host.facts["pools"] = [_pool("vg", 100, pool_type="logical", can_create_qcow2=False)]
    ui.goto(PAGE_MEDIA)
    assert not ui.can_use("disk-pool")
    assert not ui.sees("disk-growth-ack")
    assert "Connection Details > Storage and start or add a pool" in ui.text("disk-pool-free")
    assert "click Forward here to look again" in ui.text("disk-pool-free")
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    (message,) = _messages(ui.problems())
    assert "storage pool" in message
    del ui.host.facts["pools"]
    ui.forward()
    assert ui.errors() == [("val_err", message, MEDIA_HINT, "Input Error")]
    # The user started a pool: it is there to choose, but nobody chose it
    assert ui.can_use("disk-pool")
    assert ui.choices().pool_name is None
    assert ui.text("disk-pool-free") is None
    default = ui.win._facts.pool("default")
    ui.choose("disk-pool", default.uuid)
    ui.forward()
    assert ui.page == PAGE_GPU
    assert ui.choices().disk_gib == wizard.suggest_disk_gib(default)


def test_bluevm_wizard_ui_pool_gone(make):
    """
    The chosen pool stopped since the facts were read: the error names it,
    and the box offers it no more. What the user chose besides stays.
    """
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.choose("disk-pool", ui.win._facts.pool("small").uuid)
    ui.turn("disk-size", 70)
    ui.host.conn.storagePoolLookupByName("small").destroy()
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert "The storage pool 'small' is not active" in ui.errors()[0][1]
    names = [name for _uuid, name in _rec(ui.widget("disk-pool")).rows]
    assert names[0] == "default"
    assert "small" not in names
    choices = ui.choices()
    assert (choices.pool_name, choices.pool_uuid) == (None, None)
    assert (choices.install_iso, choices.disk_gib) == (WINDOWS_ISO, 70)


def test_bluevm_wizard_ui_free_space(make, monkeypatch):
    """
    POOL-1: the user makes room for the disk while virt-manager runs. The
    next Forward counts it. So do Check Again, and the wizard when it is
    opened again.
    """
    free = {"default": 82}
    _measure(monkeypatch, free)
    ui = make().goto(PAGE_MEDIA)
    assert ui.text("disk-pool-free") == "82 GiB free"
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.turn("disk-size", 70)
    ui.forward()
    assert ui.errors()[0][1].startswith("The pool 'default' has 82 GiB free. A disk of 70 GiB")
    assert "Choose at most 62 GiB, or tick" in ui.errors()[0][1]

    # Not enough: the error and the page have the same new number
    free["default"] = 88
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert ui.errors()[1][1].startswith("The pool 'default' has 88 GiB free. A disk of 70 GiB")
    assert "Choose at most 68 GiB, or tick" in ui.errors()[1][1]
    assert ui.text("disk-pool-free") == "88 GiB free"

    free["default"] = 95
    ui.forward()
    assert ui.page == PAGE_GPU
    assert len(ui.errors()) == 2
    ui.click("wizard-back")
    assert ui.text("disk-pool-free") == "95 GiB free"
    assert not ui.sees("disk-growth-ack")

    free["default"] = 120
    ui.click("wizard-back")
    ui.click("wizard-back")
    ui.click("host-recheck")
    ui.work()
    ui.goto(PAGE_MEDIA)
    assert ui.text("disk-pool-free") == "120 GiB free"
    assert ui.choices().disk_gib == 70

    free["default"] = 148
    ui.win.close()
    ui.goto(PAGE_MEDIA)
    assert ui.text("disk-pool-free") == "148 GiB free"
    assert ui.choices().disk_gib == 128


def test_bluevm_wizard_ui_growth_tick(make):
    """
    The tick for a disk that can fill the storage shows only while the size
    exceeds the room of the pool, and counts only while it shows
    """
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    room = wizard.disk_room_gib(ui.win._facts.pool("default"))
    ui.turn("disk-size", room)
    assert not ui.sees("disk-growth-ack")
    ui.turn("disk-size", room + 1)
    assert ui.can_use("disk-growth-ack")
    assert not ui.choices().disk_growth_ack
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert "Choose at most %d GiB, or tick" % room in ui.errors()[0][1]
    assert ui.focus() == "disk-size"

    ui.click("disk-growth-ack")
    assert ui.can_use("disk-growth-ack")
    assert ui.choices().disk_growth_ack
    # A smaller disk needs no tick, and the next large one a new one
    ui.turn("disk-size", room)
    assert not ui.sees("disk-growth-ack")
    assert not ui.choices().disk_growth_ack
    ui.turn("disk-size", room + 1)
    assert ui.can_use("disk-growth-ack")
    assert not ui.choices().disk_growth_ack

    # The tick is for one pool
    ui.click("disk-growth-ack")
    small = ui.win._facts.pool("small")
    assert wizard.suggest_disk_gib(small) > wizard.disk_room_gib(small)
    ui.choose("disk-pool", small.uuid)
    assert ui.can_use("disk-growth-ack")
    assert not ui.choices().disk_growth_ack
    ui.click("disk-growth-ack")
    ui.forward()
    assert ui.page == PAGE_GPU
    checked = ui.checked(PAGE_MEDIA)
    assert (checked.pool_name, checked.disk_growth_ack) == ("small", True)
    ui.click("wizard-back")
    assert ui.choices().disk_growth_ack


@pytest.mark.parametrize(
    ("pool", "gib", "texts"),
    [
        ("default", 80, ["This pool is usually on the same file system as the host system."]),
        ("default", 50, ["Windows 11 needs a disk of at least 64 GiB.", "This pool is usually"]),
        ("default", 90, ["until less than 20 GiB is left for the host", "This pool is usually"]),
        ("small", 40, ["until less than 20 GiB is left for the host", "Windows Setup may refuse"]),
        ("isos", 64, []),
    ],
)
def test_bluevm_wizard_ui_disk_warnings(make, pool, gib, texts):
    """
    A warning does not keep the user on the page. So the page shows what
    the model warns about for a new disk before Forward, and not twice
    after Back.
    """
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.choose("disk-pool", ui.win._facts.pool(pool).uuid)
    ui.turn("disk-size", gib)
    if ui.sees("disk-growth-ack"):
        ui.click("disk-growth-ack")
    warnings = _messages(ui.problems(), SEVERITY_WARNING)
    assert len(warnings) == len(texts)
    for part, warning in zip(texts, warnings, strict=True):
        assert part in warning
    shown = "\n".join("Warning: " + warning for warning in warnings) or None
    assert ui.text("disk-warnings") == shown
    ui.forward()
    assert ui.page == PAGE_GPU
    ui.click("wizard-back")
    assert ui.text("disk-warnings") == shown
    assert ui.rows("media-problems") == []
    # They are about a new disk only
    ui.click("disk-existing")
    assert not ui.sees("disk-warnings")


def test_bluevm_wizard_ui_existing_disk(make):
    """
    An existing image: the note that Windows Setup can erase it shows from
    the start, and the fields of a new disk are gone
    """
    ui = make().goto(PAGE_MEDIA)
    assert ui.can_use("disk-pool")
    assert not ui.sees("disk-path")
    ui.click("disk-existing")
    assert ui.can_use("disk-path")
    assert ui.can_use("disk-browse")
    assert not ui.sees("disk-pool")
    assert ui.text("disk-erase-note") == ERASE_NOTE
    assert not ui.sees("disk-shared-ack")
    choices = ui.choices()
    assert (choices.disk_mode, choices.disk_path) == (DISK_EXISTING, None)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    (message,) = _messages(ui.problems())
    ui.forward()
    assert ui.errors() == [("val_err", message, MEDIA_HINT, "Input Error")]
    assert ui.focus() == "disk-path"

    ui.write("disk-path", IMAGES + "existing.qcow2")
    ui.forward()
    assert ui.page == PAGE_GPU
    assert ui.checked(PAGE_MEDIA).disk_path == IMAGES + "existing.qcow2"


def test_bluevm_wizard_ui_shared_tick(make):
    """
    The tick for the disk of another VM shows only after blueVM found that
    VM, and counts for this image only
    """
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.click("disk-existing")
    ui.write("disk-path", USED_DISK)
    assert not ui.sees("disk-shared-ack")
    ui.forward()
    assert ui.page == PAGE_MEDIA
    message = ui.errors()[0][1]
    assert "The VM 'plain-vm' also uses " + USED_DISK in message
    assert "Tick 'Use this disk anyway' only if you are sure." in message
    assert ui.text("disk-erase-note") == ERASE_NOTE + "\n" + message
    # The note has the error already
    assert message not in str(ui.rows("media-problems"))
    assert ui.can_use("disk-shared-ack")
    assert not ui.choices().disk_shared_ack

    ui.click("disk-shared-ack")
    assert ui.choices().disk_shared_ack
    assert ui.can_use("disk-shared-ack")
    # The tick is for this image
    ui.write("disk-path", IMAGES + "existing.qcow2")
    assert ui.text("disk-erase-note") == ERASE_NOTE
    assert not ui.sees("disk-shared-ack")
    assert not ui.choices().disk_shared_ack
    ui.write("disk-path", USED_DISK)
    ui.forward()
    assert ui.page == PAGE_MEDIA

    ui.click("disk-shared-ack")
    ui.forward()
    assert ui.page == PAGE_GPU
    checked = ui.checked(PAGE_MEDIA)
    assert (checked.disk_path, checked.disk_shared_ack) == (USED_DISK, True)
    ui.click("wizard-back")
    # Still there, so that the user can take it back
    assert ui.can_use("disk-shared-ack")
    assert ui.choices().disk_shared_ack
    ui.click("disk-shared-ack")
    ui.forward()
    assert ui.page == PAGE_MEDIA


def test_bluevm_wizard_ui_running_vm(make):
    """No tick helps with the disk of a running VM: the page offers none"""
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.click("disk-existing")
    ui.write("disk-path", BUSY_DISK)
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert "The VM 'busy-vm' is running and uses " + BUSY_DISK in ui.errors()[0][1]
    assert not ui.sees("disk-shared-ack")
    assert ui.text("disk-erase-note") == ERASE_NOTE


def test_bluevm_wizard_ui_wrong_iso(make, tmp_path):
    """
    A file that is no ISO image: Forward says so and stays on the page. No
    file is read while the user types.
    """
    ui = make().goto(PAGE_MEDIA)
    notes = tmp_path / "notes.txt"
    notes.write_text("milk, bread")
    checks = ui.recorders["wizard.check_page"].calls
    del checks[:]
    ui.write("iso-windows", str(notes))
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    assert (checks, ui.win._threads) == ([], [])
    ui.forward()
    assert ui.page == PAGE_MEDIA
    message = "'%s' is not an ISO image." % notes
    assert ui.errors() == [("val_err", message, MEDIA_HINT, "Input Error")]
    assert ui.rows("media-problems") == [("Error: " + message, "")]
    assert ui.focus() == "iso-windows"


@pytest.mark.parametrize("button", ["iso-virtio-browse", "iso-virtio-pool"])
def test_bluevm_wizard_ui_iso_warning(make, tmp_path, button):
    """
    Another ISO in the virtio-win field gives only a warning. The page shows
    it as soon as a button has filled the field, and not twice after Back.
    """
    iso = _other_iso(tmp_path)
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.chooser.answers = [iso]
    ui.click(button)
    for browser in ui.browsers:
        gtkstub.choose_path(browser, iso)
    # A thread reads the file
    assert ui.line() == (True, None, "Checking your choices...")
    assert not ui.sees("iso-warnings")
    ui.work()
    assert ui.line() == IDLE_LINE
    assert ui.text("iso-warnings") == OTHER_ISO_WARNING % iso

    ui.forward()
    assert ui.page == PAGE_GPU
    ui.click("wizard-back")
    assert ui.text("iso-warnings") == OTHER_ISO_WARNING % iso
    assert ui.rows("media-problems") == []
    assert ui.errors() == []


def test_bluevm_wizard_ui_iso_warning_typed(make, tmp_path):
    """
    Nothing reads the file of a path that the user types. So Forward stays
    on the page once, for a warning that the page did not show yet.
    """
    iso = _other_iso(tmp_path)
    ui = make().goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", iso)
    assert ui.win._threads == []
    assert not ui.sees("iso-warnings")
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert ui.text("iso-warnings") == OTHER_ISO_WARNING % iso
    assert ui.rows("media-problems") == []
    assert ui.focus() == "iso-virtio"
    assert ui.line() == (
        False,
        "dialog-warning",
        "Read the warning below the ISO files. Choose another file, or click Forward again to "
        "continue.",
    )
    assert ui.errors() == []
    ui.turn("disk-size", 70)
    assert ui.line() == IDLE_LINE
    assert ui.text("iso-warnings") == OTHER_ISO_WARNING % iso
    ui.forward()
    assert ui.page == PAGE_GPU


@pytest.mark.parametrize(
    ("entry", "left"), [("iso-windows", "virtio_win_iso"), ("iso-virtio", "install_iso")]
)
def test_bluevm_wizard_ui_iso_warning_of_a_field(make, entry, left):
    """
    A warning is about the file in one field: another path there takes it
    away, and one in the other field does not
    """
    ui = make().goto(PAGE_MEDIA)
    found = [_warning(PAGE_MEDIA, field, field) for field in ("install_iso", "virtio_win_iso")]
    ui.recorders["wizard.check_page"].func = lambda *_args: found
    ui.forward()
    assert ui.page == PAGE_MEDIA
    assert ui.text("iso-warnings") == "Warning: install_iso\nWarning: virtio_win_iso"
    assert ui.focus() == "iso-windows"
    ui.write(entry, OTHER_ISO)
    assert ui.text("iso-warnings") == "Warning: " + left


def test_bluevm_wizard_ui_media_worker(make):
    """
    The files, the volumes and the pools are looked up in the thread, and
    the facts only again after an error
    """
    ui = make().goto(PAGE_MEDIA)
    gathered = ui.recorders["wizard.gather_host_facts"].calls
    checks = ui.recorders["wizard.check_page"].calls
    del gathered[:], checks[:]
    ui.click("wizard-forward")
    assert checks == []
    assert gathered == []
    ui.work()
    assert checks
    assert len(gathered) == 1
    assert ui.page == PAGE_MEDIA
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.forward()
    assert ui.page == PAGE_GPU
    assert len(gathered) == 1


########################
# GPU and display page #
########################


def test_bluevm_wizard_ui_gpus(make):
    """
    Each GPU that is ready has a radio button and a line for each function
    with its driver. The others are named with the reason.
    """
    ui = make().goto(PAGE_GPU)
    gpu, other = ui.win._facts.gpus
    assert (gpu.ready, other.ready) == (True, False)
    title = "%s at 0000:01:00.0" % gpu.name
    lines = [
        "0000:01:00.0 %s, host driver nouveau" % gpu.name,
        "0000:01:00.1 %s, host driver snd_hda_intel" % gpu.functions[1].name,
    ]
    assert ui.rows("gpu-list") == [(title, "\n".join(lines))]
    (row,) = _children(ui.widget("gpu-list"))
    ((button, functions),) = [_children(box) for box in _children(row)]
    assert _rec(button).args[1] == title
    assert _state(button, "active")
    assert functions.get_text() == "\n".join(lines)
    assert ui.text("gpu-not-offered") == (
        "Not offered: %s at 0000:04:00.0. %s" % (other.name, other.not_ready_reason)
    )
    assert ui.choices().gpu_address == GPU


@pytest.mark.parametrize("on_row", [False, True])
def test_bluevm_wizard_ui_gpu_choice(make, on_row):
    """
    The user chooses one of several GPUs, with its button or anywhere on its
    row, and the page tells what that one needs
    """
    ui = make()
    second = _gpu((GPU_2, GPU_2_AUDIO), "vfio-pci", name="Second <GPU>")
    third = _gpu((GPU, GPU_AUDIO), None)
    third.functions[1].driver = ""
    ui.host.facts["gpus"] = [third, second]
    ui.goto(PAGE_GPU)
    assert ui.text("gpu-not-offered") is None
    assert ui.rows("gpu-list")[0][1] == (
        "0000:01:00.0 A GPU, host driver unknown\n0000:01:00.1 Its audio, no host driver"
    )
    first_button, button = [
        _children(_children(row)[0])[0] for row in _children(ui.widget("gpu-list"))
    ]
    assert _rec(button).args[1] == "Second <GPU> at 0000:04:00.0"
    assert ui.choices().gpu_address == GPU
    assert ui.text("gpu-readiness").startswith("Warning: ")
    if on_row:
        ui.activate("gpu-list", 1)
        # The row of the chosen GPU does not take the choice back
        ui.activate("gpu-list", 1)
    else:
        button.clicked()
    assert _state(button, "active")
    assert not _state(first_button, "active")
    assert ui.choices().gpu_address == GPU_2
    assert ui.text("gpu-readiness") == GPU_READY
    ui.forward()
    assert ui.recorders["wizard.build_preview"].calls[0]["choices"].gpu_address == GPU_2


def test_bluevm_wizard_ui_gpu_readiness(make):
    """
    While a host driver uses the GPU the page says what has to happen before
    the first start; once the functions are on vfio-pci it says so
    """
    ui = make().goto(PAGE_GPU)
    (warning,) = _messages(ui.problems(), SEVERITY_WARNING)
    assert "The host driver nouveau uses 0000:01:00.0." in warning
    assert ui.text("gpu-readiness") == "Warning: " + warning + CARD_NOTES
    # The other display changes nothing about the GPU
    ui.click("display-direct")
    assert ui.text("gpu-readiness") == "Warning: " + warning + CARD_NOTES

    ui.host.set_driver("vfio-pci")
    for _page in range(3):
        ui.click("wizard-back")
    ui.click("host-recheck")
    ui.work()
    ui.goto(PAGE_GPU)
    assert ui.text("gpu-readiness") == GPU_READY + CARD_NOTES
    assert not ui.choices().looking_glass


def test_bluevm_wizard_ui_gpu_vms(make):
    """
    The page and the summary say which other VMs have the chosen card, and
    whether one of them runs with it. That keeps nobody from a new VM.
    """

    def card(vms):
        return dataclasses.replace(_gpu(name="First"), vms=vms)

    ui = make()
    ui.host.preview = None
    second = _gpu((GPU_2, GPU_2_AUDIO), name="Second")
    ui.host.facts["gpus"] = [card({"games": True, "work": False}), second]
    ui.goto(PAGE_GPU)
    assert ui.text("gpu-readiness").splitlines() == [
        GPU_READY,
        "Information: %s It runs now." % (CARD_VM_TEXT % "games"),
        "Information: " + CARD_VM_TEXT % "work",
    ]
    # Nobody has the other card
    ui.activate("gpu-list", 1)
    assert ui.text("gpu-readiness") == GPU_READY
    ui.activate("gpu-list", 0)

    # The VM stopped since the first page
    ui.host.facts["gpus"] = [card({"games": False}), second]
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert ui.can_use("wizard-create")
    assert ui.text("summary-resources").splitlines()[2:4] == [
        "GPU: First at 0000:01:00.0, with its audio function 0000:01:00.1.",
        CARD_VM_TEXT % "games",
    ]
    ui.click("wizard-back")
    assert ui.text("gpu-readiness") == GPU_READY + "\nInformation: " + CARD_VM_TEXT % "games"


@pytest.mark.parametrize(
    ("others", "is_back", "hint"),
    [
        ([_gpu(name="First")], False, GPU_HINT),
        # Nothing to choose on this page
        ([], True, "Go back to the first page and click Check Again."),
    ],
)
def test_bluevm_wizard_ui_gpu_gone(make, others, is_back, hint):
    """
    The chosen GPU is not ready any more when the summary is made. The
    window does not choose another one, also not after Check Again: the
    user does, and Create works again.
    """
    ui = make()
    ui.host.preview = None
    chosen = _gpu((GPU_2, GPU_2_AUDIO), name="Second")
    ui.host.facts["gpus"] = others + [chosen]
    ui.goto(PAGE_GPU)
    ui.activate("gpu-list", len(others))
    assert ui.choices().gpu_address == GPU_2
    gone = _gpu((GPU_2, GPU_2_AUDIO), reason="It is gone.", name="Second")
    ui.host.facts["gpus"] = others + [gone]
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert not ui.can_use("wizard-create")
    message = "Second at 0000:04:00.0 is not ready for passthrough: It is gone."
    assert message in str(ui.rows("summary-problems"))

    ui.click("wizard-back")
    assert ui.choices().gpu_address is None
    assert not ui.sees("gpu-none")
    assert ui.text("gpu-not-offered") == "Not offered: Second at 0000:04:00.0. It is gone."
    message = "Choose the NVIDIA GPU for the VM."
    assert ui.text("gpu-readiness") == "Error: " + message
    ui.forward()
    assert ui.page == PAGE_GPU
    assert ui.errors() == [("val_err", message, hint, "Input Error")]
    assert len(ui.rows("gpu-list")) == len(others)

    if is_back:
        ui.host.facts["gpus"] = [chosen]
    while ui.page != PAGE_HOST:
        ui.click("wizard-back")
    ui.click("host-recheck")
    ui.work()
    ui.goto(PAGE_GPU)
    assert ui.choices().gpu_address is None
    ui.activate("gpu-list", 0)
    assert ui.choices().gpu_address == (others or [chosen])[0].address
    assert ui.text("gpu-readiness") == GPU_READY
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_gpu_error(make):
    """
    An error of the GPU page keeps the user there, without a thread, and
    shows until the next change, which checks the page again
    """
    ui = make().goto(PAGE_GPU)
    for message, change, *args in (
        ("The GPU is gone.", ui.choose, "lg-resolution", "2560x1440"),
        ("It is gone again.", ui.click, "display-direct"),
    ):
        found = [_error(PAGE_GPU, "gpu_address", message)]
        ui.recorders["wizard.check_page"].func = lambda *_args, found=found: found
        ui.click("wizard-forward")
        assert ui.win._threads == []
        assert ui.errors()[-1] == ("val_err", message, GPU_HINT, "Input Error")
        assert ui.page == PAGE_GPU
        assert ui.rows("gpu-problems") == [("Error: " + message, "")]
        change(*args)
        assert ui.rows("gpu-problems") == [], args
        assert ui.text("gpu-readiness") == "Error: " + message + CARD_NOTES


def test_bluevm_wizard_ui_display(make):
    """
    Looking Glass has a resolution with the shared memory that it takes, the
    monitor has none; each has its note on the page
    """
    ui = make().goto(PAGE_GPU)
    assert _rec(ui.widget("lg-resolution")).rows == [
        (
            "%dx%d" % size,
            "%d x %d (%d MiB of shared memory)" % (size + (looking_glass_shmem_mib(*size),)),
        )
        for size in wizard.LG_RESOLUTIONS
    ]
    assert ui.sees("display-lg-prereq")
    assert ui.sees("display-direct-note")
    choices = ui.choices()
    assert (choices.looking_glass, choices.lg_width, choices.lg_height) == (True, 1920, 1080)
    ui.choose("lg-resolution", "2560x1440")
    ui.click("display-direct")
    assert not ui.can_use("lg-resolution")
    assert not ui.choices().looking_glass
    ui.click("display-lg")
    assert ui.can_use("lg-resolution")
    ui.forward()
    choices = ui.recorders["wizard.build_preview"].calls[0]["choices"]
    assert (choices.looking_glass, choices.lg_width, choices.lg_height) == (True, 2560, 1440)


################
# Summary page #
################


def test_bluevm_wizard_ui_summary(make):
    """Every text of the preview has its place on the summary page"""
    ui = make()
    ui.host.preview = {
        "resources_text": ["Memory: 24 GiB", "CPU: 10 vCPUs"],
        "disk_text": ["A new 80 GiB volume <b>", "The host has less space."],
        "warnings": ["First warning", "Second warning"],
        "install_only_text": ["The DVD drive sda with win.iso", "The emulated VGA display"],
        "final_change_text": ["Remove both DVD drives"],
        "kept_text": ["TPM 2.0", "The USB 3 controller"],
        "readiness": [
            provisioning.GateItem("start-hugepages", STATUS_OK, "Huge pages", "Enough"),
            provisioning.GateItem("start-hostdev:1", STATUS_INFO, "GPU", "Not checked"),
            provisioning.GateItem(
                "start-gpu-driver:0000:01:00.0", STATUS_ERROR, "GPU driver", "nouveau", "Do this"
            ),
        ],
        "unguarded_start": True,
        "host_items": [_result(CHECK_NESTED, STATUS_WARNING, "Nested is off")],
    }
    ui.goto(PAGE_SUMMARY)
    assert ui.text("summary-resources") == "Memory: 24 GiB\nCPU: 10 vCPUs"
    assert ui.text("summary-disk") == "A new 80 GiB volume <b>\nThe host has less space."
    assert ui.rows("summary-warnings") == [
        ("Warning: First warning", ""),
        ("Warning: Second warning", ""),
    ]
    assert ui.text("summary-changes") == (
        "Only during the installation:\n"
        "- The DVD drive sda with win.iso\n"
        "- The emulated VGA display\n"
        "What blueVM changes after the installation:\n"
        "- Remove both DVD drives"
    )
    assert ui.text("summary-kept") == "- TPM 2.0\n- The USB 3 controller"
    assert ui.text("summary-before-start-label") == "Before the first start"
    assert ui.rows("summary-before-start") == [
        ("Error: GPU driver", "nouveau\nHow to fix: Do this"),
        ("Information: GPU", "Not checked"),
        ("OK: Huge pages", "Enough"),
    ]
    preview = ui.win._preview
    assert ui.text("summary-start-text") == preview.before_start_text
    assert "it cannot start until these are fixed" in preview.before_start_text
    # SAF-03
    assert ui.text("summary-start-warning") == preview.start_warning
    assert "Start this VM only with blueVM's Start button." in preview.start_warning
    assert ui.rows("summary-host") == [("Warning: Title of nested", "Nested is off")]
    assert "The Setup tab then guides the first start" in ui.text("summary-next")
    assert not ui.sees("summary-access")
    assert not ui.sees("summary-fix-access")
    assert not ui.sees("summary-problems")
    # What is only wrong with the start does not block Create
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_summary_sections(make):
    """A section without a text or a row does not show, also when the last preview had one"""
    ui = make()
    ui.host.preview = {
        "warnings": ["A warning"],
        "kept_text": ["TPM 2.0"],
        "install_only_text": ["The emulated VGA display"],
        "readiness": [provisioning.GateItem("start-hugepages", STATUS_OK, "Huge pages", "Enough")],
        "host_items": [_result(CHECK_NESTED, STATUS_WARNING)],
        "problems": [_error(PAGE_MEDIA, "disk_path", "Wrong disk")],
    }
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    sections = "problems warnings kept changes before-start host access".split()
    assert [name for name in sections if not ui.sees("summary-%s-box" % name)] == []
    assert ui.text("summary-changes") == (
        "Only during the installation:\n- The emulated VGA display"
    )
    assert ui.text("summary-start-text") is None
    assert ui.text("summary-start-warning") is None
    _rec(ui.widget("summary-vadjustment")).properties["value"] = 90.0

    ui.host.preview = {}
    ui.host.closed = {}
    ui.click("wizard-back")
    ui.forward()
    assert [name for name in sections if ui.sees("summary-%s-box" % name)] == []
    assert ui.sees("summary-resources-box")
    assert ui.sees("summary-disk-box")
    # A new summary starts at its top
    assert ui.widget("summary-vadjustment").get_value() == 0


def test_bluevm_wizard_ui_summary_problems(make):
    """
    Problems keep Create closed. The summary names the page of each one and
    says to go back.
    """
    ui = make()
    ui.host.preview["problems"] = [
        _error(PAGE_MEDIA, "volume_name", "The volume exists."),
        _error(PAGE_SUMMARY, None, "The guest cannot be built."),
    ]
    ui.goto(PAGE_SUMMARY)
    assert not ui.can_use("wizard-create")
    assert ui.text("summary-problems-label") == "Go back and correct these first:"
    assert ui.rows("summary-problems") == [
        ("Error: Windows files and disk", "The volume exists."),
        ("Error: Summary", "The guest cannot be built."),
    ]
    ui.host.preview["problems"] = []
    ui.click("wizard-back")
    ui.forward()
    assert ui.can_use("wizard-create")
    assert ui.rows("summary-problems") == []


def test_bluevm_wizard_ui_summary_facts(make):
    """
    The preview is made from new host facts: a driver or a pool can have
    changed since the first page
    """
    ui = make().goto(PAGE_GPU)
    ui.host.set_driver("vfio-pci")
    ui.forward()
    call = ui.recorders["wizard.build_preview"].calls[-1]
    assert [function.driver for function in call["facts"].gpu(GPU).functions] == ["vfio-pci"] * 2
    assert call["conn"] is ui.host.conn
    assert call["results"] == ui.host.results
    ui.click("wizard-back")
    assert ui.text("gpu-readiness") == GPU_READY + CARD_NOTES


def test_bluevm_wizard_ui_summary_free_space(make, monkeypatch):
    """
    POOL-1: a download took the room for the disk while the wizard was open.
    The summary says so, and not only Create.
    """
    free = {"default": 110}
    _measure(monkeypatch, free)
    ui = make()
    ui.host.preview = None
    ui.goto(PAGE_GPU)
    assert ui.choices().disk_gib == 90
    free["default"] = 100
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert not ui.can_use("wizard-create")
    ((title, text),) = ui.rows("summary-problems")
    assert title == "Error: Windows files and disk"
    assert text.startswith("The pool 'default' has 100 GiB free. A disk of 90 GiB can grow")
    assert "Choose at most 80 GiB, or tick" in text
    ui.click("wizard-back")
    ui.click("wizard-back")
    assert ui.text("disk-pool-free") == "100 GiB free"
    ui.turn("disk-size", 80)
    ui.goto(PAGE_SUMMARY)
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_summary_ends_a_tick(make):
    """
    The pool has more free space when the summary is made, so the tick for a
    disk that can fill it goes. That is no change by the user, which would
    drop the summary: Create works.
    """
    ui = make().goto(PAGE_MEDIA)
    pool = ui.win._facts.pool("default")
    ui.turn("disk-size", wizard.disk_room_gib(pool) + 1)
    ui.click("disk-growth-ack")
    ui.goto(PAGE_GPU)
    ui.host.facts["pools"] = [dataclasses.replace(pool, available=pool.available + GIB)]
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert not ui.choices().disk_growth_ack
    assert ui.can_use("wizard-create")


def test_bluevm_wizard_ui_summary_worker_error(make):
    """A preview that fails leaves no summary and no Create; Try Again makes it"""
    ui = make().goto(PAGE_GPU)
    recorder = ui.recorders["wizard.build_preview"]
    build_preview = recorder.func

    def fail(*_args, **_kwargs):
        raise RuntimeError("no preview")

    recorder.func = fail
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert "no preview" in ui.line()[2]
    assert not ui.sees("summary-content")
    assert not ui.can_use("wizard-create")
    recorder.func = build_preview
    ui.click("wizard-retry")
    ui.work()
    assert ui.can_use("wizard-create")
    assert ui.sees("summary-content")


###############
# Path access #
###############

_ACCESS_TEXT = (
    "QEMU runs as user qemu and cannot open %s, because it may not search these folders: %s."
)
_FIX_TEXT = "Click Fix Permissions to let QEMU search these folders."


def test_bluevm_wizard_ui_fix_access(make):
    """
    Fix Permissions asks first. OK opens the folders in the thread, makes
    the summary again and keeps the folders for the record of the new VM.
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    text = _ACCESS_TEXT % (ISO_IN_HOME, ", ".join(HOME_DIRS))
    assert ui.text("summary-access") == "%s\n%s" % (text, _FIX_TEXT)
    # The VM can be created all the same
    assert ui.can_use("wizard-create")

    fix_access = ui.recorders["wizard.fix_access"]
    ui.dialogs.answers = [(False, False)]
    ui.click("summary-fix-access")
    (dialog,) = ui.dialogs.shown
    assert dialog.text == "Let QEMU read %s?" % ISO_IN_HOME
    assert dialog.kind == (Gtk.MessageType.WARNING, Gtk.ButtonsType.OK_CANCEL)
    assert dialog.parent is ui.win.topwin
    assert dialog.checkbox == "Don't ask about these folders again"
    assert dialog.enter == "cancel"
    assert text in dialog.details
    assert "setfacl -x user:qemu FOLDER" in dialog.details
    # The folder of the storage pool is the other way
    assert "copy the ISO or the disk image into the storage pool folder " in dialog.details
    assert "/bluevm-images," in dialog.details
    assert fix_access.calls == []
    assert ui.win._threads == []
    assert ui.can_use("summary-fix-access")
    assert ui.can_use("wizard-create")

    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    assert ui.line() == (True, None, "Changing the folder permissions...")
    assert not ui.can_use("wizard-create")
    assert not ui.can_use("summary-fix-access")
    assert ui.host.opened == []
    ui.work()
    assert ui.host.opened == [(HOME_DIRS, "qemu")]
    assert fix_access.calls[0]["ignored_dirs"] == []
    assert ui.line() == (True, None, "Preparing the summary...")
    ui.work()
    assert not ui.sees("summary-access")
    assert not ui.sees("summary-fix-access")
    assert ui.can_use("wizard-create")
    assert ui.config.get_perms_fix_ignore() == []
    assert ui.win._access_fixes == [provisioning.AccessFix(folder, "qemu") for folder in HOME_DIRS]


@pytest.mark.parametrize("response", [False, True])
def test_bluevm_wizard_ui_fix_access_dont_ask(make, response):
    """
    The tick "Don't ask" takes the button away and leaves the warning, with
    the other way to go. With OK the folders are opened this time.
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS, WINDOWS_ISO: ["/other"]}
    ui.config.add_perms_fix_ignore(["/other"])
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(response, True)]
    ui.click("summary-fix-access")
    # The dialog asks about the folders that the user did not ignore yet
    assert ISO_IN_HOME in ui.dialogs.shown[0].text
    assert WINDOWS_ISO not in ui.dialogs.shown[0].text
    assert sorted(ui.config.get_perms_fix_ignore()) == sorted(["/other"] + HOME_DIRS)
    if response:
        while ui.win._threads:
            ui.work()
        assert ui.host.opened == [(HOME_DIRS, "qemu")]
        assert ui.recorders["wizard.fix_access"].calls[0]["ignored_dirs"] == ["/other"]
        assert ISO_IN_HOME not in ui.text("summary-access")
    else:
        assert ui.host.opened == []
        assert ui.win._threads == []
        assert ISO_IN_HOME in ui.text("summary-access")
    assert WINDOWS_ISO in ui.text("summary-access")
    assert not ui.sees("summary-fix-access")
    assert ui.text("summary-access").endswith(
        "You chose not to be asked about these folders. Copy the files into the folder of a "
        "storage pool instead, which needs administrator rights, and choose them there."
    )
    assert _FIX_TEXT not in ui.text("summary-access")


def test_bluevm_wizard_ui_fix_access_ignored_folder(make):
    """
    blueVM asks about a path while one of its folders is not ignored, and
    leaves the ignored one alone
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.config.add_perms_fix_ignore(HOME_DIRS[:1])
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.work()
    assert ui.host.opened == [(HOME_DIRS[1:], "qemu")]
    ui.work()
    assert not ui.sees("summary-fix-access")
    assert _ACCESS_TEXT % (ISO_IN_HOME, HOME_DIRS[0]) in ui.text("summary-access")


def test_bluevm_wizard_ui_fix_access_errors(make):
    """
    A folder that cannot be opened: the dialog names it with the error, and
    says what to do instead. The others are kept for the record.
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.host.unfixable = {HOME_DIRS[1]: "Operation not permitted"}
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.work()
    ((method, summary, details, _title),) = ui.errors()
    assert method == "show_err"
    assert summary.startswith("blueVM could not open every folder for QEMU. Copy the files")
    assert details.endswith("\n\n%s: Operation not permitted" % HOME_DIRS[1])
    assert ui.win._access_fixes == [provisioning.AccessFix(HOME_DIRS[0], "qemu")]

    # The user closes the first folder again, and lets blueVM open both: the
    # record gets one entry for each
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.host.unfixable = {}
    ui.work()
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.work()
    assert ui.host.opened == [(HOME_DIRS, "qemu")] * 2
    assert [fix.dir for fix in ui.win._access_fixes] == HOME_DIRS


def test_bluevm_wizard_ui_fix_access_then_back(make):
    """
    Back while the folders are opened: the wizard stays on the page, and
    still knows the folders for the record
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.click("wizard-back")
    ui.work()
    assert ui.page == PAGE_GPU
    assert ui.win._threads == []
    assert [fix.dir for fix in ui.win._access_fixes] == HOME_DIRS


def test_bluevm_wizard_ui_fix_access_twice(make):
    """
    The record of the new VM gets the folders of every Fix Permissions, also
    of one for a file that the user chose before
    """
    ui = make()
    other = "/srv/iso"
    for closed in ({ISO_IN_HOME: HOME_DIRS}, {other + "/win.iso": [other]}):
        ui.host.closed = closed
        ui.goto(PAGE_SUMMARY)
        ui.dialogs.answers = [(True, False)]
        ui.click("summary-fix-access")
        while ui.win._threads:
            ui.work()
        ui.click("wizard-back")
    fixes = [provisioning.AccessFix(folder, "qemu") for folder in HOME_DIRS + [other]]
    assert ui.win._access_fixes == fixes
    ui.goto(PAGE_SUMMARY)
    ui.recorders["wizard.create_vm"].func = _created()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.recorders["wizard.create_vm"].calls[0]["access_fixes"] == fixes


def test_bluevm_wizard_ui_fix_access_other_host(make):
    """
    A host where QEMU runs as another user, which cannot reach the default
    pool either: the texts name that user, and the folder of another pool
    that can hold the file. A volume group cannot.
    """
    ui = make()
    ui.host.user = "libvirt-qemu"
    ui.host.closed = {IMAGES + "win.iso": [IMAGES.rstrip("/")]}
    ui.goto(PAGE_SUMMARY)
    assert ui.text("summary-access").startswith("QEMU runs as user libvirt-qemu and cannot open")
    pools = [(pool.name, pool.can_create_qcow2) for pool in ui.win._facts.pools]
    assert pools[:3] == [("default", True), ("blockpool", False), ("isos", True)]
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    (dialog,) = ui.dialogs.shown
    assert "setfacl --modify user:libvirt-qemu:x" in dialog.details
    assert "into the storage pool folder %s," % ui.win._facts.pool("isos").target_path in (
        dialog.details
    )
    ui.work()
    assert ui.host.opened == [([IMAGES.rstrip("/")], "libvirt-qemu")]


def test_bluevm_wizard_ui_connection_lost_in_a_dialog(make):
    """The connection goes away while a confirmation is open: OK does nothing any more"""
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    assert ui.win._threads == []
    assert ui.host.opened == []
    assert "The connection is not active." in ui.line()[2]

    ui.dialogs.meanwhile = None
    ui.set_conn_state("active")
    ui.work()
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.meanwhile = lambda: ui.set_conn_state("disconnected")
    ui.dialogs.answers = [(True, False)]
    ui.click("wizard-create")
    assert ui.jobs == []
    assert ui.can_use("wizard-cancel")


##########
# Create #
##########


def _create(ui):
    """Click Create and OK: the async job"""
    ui.dialogs.answers = [(True, False)]
    ui.click("wizard-create")
    (job,) = ui.jobs
    return job


def _created(*notices):
    """A create_vm() that makes a VM"""
    return lambda *_args, **_kwargs: CreateResult("vm", "uuid-of-vm", None, [], list(notices))


def _failing(error):
    """A create_vm() that raises ``error``"""

    def create_vm(*_args, **_kwargs):
        raise error

    return create_vm


def test_bluevm_wizard_ui_create_cancel(make):
    """Create asks first, with the texts of the model; Cancel does nothing"""
    ui = make().goto(PAGE_SUMMARY)
    confirmation = wizard.create_confirmation(ui.win._preview)
    ui.dialogs.answers = [(False, False)]
    ui.click("wizard-create")
    (dialog,) = ui.dialogs.shown
    assert dialog.text == "Create the VM '%s'?" % DEFAULT_VM_NAME == confirmation.text
    assert dialog.details == "\n\n".join(confirmation.details)
    assert "does not start it" in dialog.details
    assert dialog.checkbox is None
    assert dialog.enter == "cancel"
    assert dialog.parent is ui.win.topwin
    assert ui.jobs == []
    assert ui.recorders["wizard.create_vm"].calls == []
    assert ui.can_use("wizard-create")
    assert ui.page == PAGE_SUMMARY


def test_bluevm_wizard_ui_create_without_access(make):
    """
    gui-10: the question before Create says that the first start fails without
    the permissions, and names the button that gives them while there is one
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(False, False)]
    ui.click("wizard-create")
    *_others, problem, hint = ui.dialogs.shown[-1].details.split("\n\n")
    assert problem == (
        "QEMU runs as user qemu and may not search a folder above %s: the first start fails until "
        "QEMU can read %s." % (ISO_IN_HOME, ISO_IN_HOME)
    )
    assert hint == "Click Cancel, then Fix Permissions."
    assert ui.can_use("summary-fix-access")

    # The user does not want to be asked about the folders: no button
    ui.dialogs.answers = [(False, True)]
    ui.click("summary-fix-access")
    ui.dialogs.answers = [(False, False)]
    ui.click("wizard-create")
    assert ui.dialogs.shown[-1].details.split("\n\n")[-1] == problem


def test_bluevm_wizard_ui_create(make):
    """
    Create runs in an async job, while the wizard cannot be used or closed.
    Afterwards the wizard closes, and on_created() gets the uuid.
    """
    ui = make()
    ui.host.closed = {ISO_IN_HOME: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.work()
    ui.work()
    preview = ui.win._preview
    job = _create(ui)
    assert (job._call["title"], job._call["parent"]) == ("Creating the VM", ui.win.topwin)
    assert "'%s'" % DEFAULT_VM_NAME in job._call["text"]
    assert "not started" in job._call["text"]
    assert job.show_progress
    assert not ui.can_use("wizard-cancel")
    assert not ui.can_use("wizard-create")
    ui.press("Escape")
    assert gtkstub.emit(ui.win.topwin, "delete-event", Gdk.Event())
    assert ui.is_open()
    assert ui.errors() == []

    ui.recorders["wizard.create_vm"].func = _created("A notice")
    gtkstub.run_job(ui.jobs)
    (call,) = ui.recorders["wizard.create_vm"].calls
    assert call["conn"] is ui.host.conn
    assert call["preview"] is preview
    assert call["meter"] is job.get_meter()
    assert call["access_fixes"] == [provisioning.AccessFix(folder, "qemu") for folder in HOME_DIRS]
    assert ui.created == ["uuid-of-vm"]
    assert not ui.is_open()
    assert ui.errors() == [("show_info", "A notice", None, "")]
    assert _rec(ui.conn).priority_ticks == [{"pollvm": True}]
    assert _rec(ui.engine).windows == 1

    # The next wizard starts over, and the folders are in the record of the
    # first VM
    ui.goto(PAGE_SUMMARY)
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.recorders["wizard.create_vm"].calls[1]["access_fixes"] == []
    assert ui.created == ["uuid-of-vm"] * 2


def test_bluevm_wizard_ui_create_keeps_the_app(make, monkeypatch):
    """
    The app exits when its last window closes: the wizard is counted until
    on_created() has opened the next window
    """
    ui = make()
    _rec(ui.engine).windows = 0
    counts = []
    decrement = ui.engine.decrement_window_counter

    def count():
        decrement()
        counts.append(_rec(ui.engine).windows)

    monkeypatch.setattr(ui.engine, "decrement_window_counter", count)
    ui.goto(PAGE_SUMMARY)
    ui.win.show(lambda _uuid: ui.engine.increment_window_counter())
    ui.recorders["wizard.create_vm"].func = _created()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    # The wizard closed, then the window of on_created() took over
    assert counts == [1, 1]

    # Also when that window cannot be opened
    def fail(_uuid):
        raise RuntimeError("no window")

    ui.goto(PAGE_SUMMARY)
    ui.win.show(fail)
    _create(ui)
    with pytest.raises(RuntimeError):
        gtkstub.run_job(ui.jobs)
    assert _rec(ui.engine).windows == 1
    assert not ui.is_open()


def test_bluevm_wizard_ui_create_opens_the_bluevm_window(make):
    """
    Without on_created() the blueVM window opens after Create, on the Setup
    tab with the new VM
    """
    ui = make()
    ui.win.show()
    ui.work()
    ui.goto(PAGE_SUMMARY)
    ui.recorders["wizard.create_vm"].func = _created()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.opened == [
        {"parentobj": ui.win, "conn": ui.conn, "page": "setup", "vm_uuid": "uuid-of-vm"}
    ]
    assert not ui.is_open()


def test_bluevm_wizard_ui_create_error(make):
    """
    A failed Create, after one that worked: the dialog says what to do next,
    and its details have the reason and everything that was left over,
    without a traceback. The wizard makes the summary again, and Create can
    be tried again.
    """
    ui = make().goto(PAGE_SUMMARY)
    ui.recorders["wizard.create_vm"].func = _created()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.created == ["uuid-of-vm"]
    ui.goto(PAGE_SUMMARY)
    ui.recorders["wizard.create_vm"].func = _failing(
        CreateError("blueVM could not create it.", "libvirt's reason", ["Left 1.", "Left 2."])
    )
    _create(ui)
    gtkstub.run_job(ui.jobs)
    summary = (
        "blueVM could not create it.\nOpen Details for the reason. Go back to change your "
        "choices, or click Create to try again."
    )
    details = summary + "\n\nlibvirt's reason\n\nLeft 1.\n\nLeft 2."
    assert ui.errors() == [("show_err", summary, details, "")]
    assert "Traceback" not in details
    # What was left over can be the new disk
    ui.refreshed = []
    gtkstub.run_idle(ui.win)
    assert ui.refreshed == ["default"]
    assert ui.created == ["uuid-of-vm"]
    assert ui.is_open()
    assert ui.page == PAGE_SUMMARY
    assert len(_rec(ui.conn).priority_ticks) == 1
    # An insensitive window has no focus: it gets one after it can be used
    calls = _rec(ui.win.topwin).calls
    sensitive = max(i for i, call in enumerate(calls) if call == ("set_sensitive", (True,)))
    assert ("set_focus", (ui.widget("page-summary"),)) in calls[sensitive:]
    assert ui.can_use("wizard-cancel")
    assert ui.can_use("wizard-back")
    # The pool can have less space than the summary says
    assert ui.line() == (True, None, "Preparing the summary...")
    assert not ui.can_use("wizard-create")
    ui.work()
    ui.recorders["wizard.create_vm"].func = _created()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.created == ["uuid-of-vm"] * 2


@pytest.mark.parametrize(
    ("error", "tracebacks", "message", "reason"),
    [
        # Nothing to say but the message: no traceback of the handled exception
        (CreateError("It failed."), 0, "It failed.", None),
        (RuntimeError("a bug <b>"), 1, "a bug <b>", "RuntimeError: a bug <b>"),
        (RuntimeError(), 1, "blueVM could not create the VM.", "RuntimeError"),
    ],
)
def test_bluevm_wizard_ui_create_unexpected_error(make, error, tracebacks, message, reason):
    """An unexpected error shows its traceback in the details, as a bug report"""
    ui = make().goto(PAGE_SUMMARY)
    ui.recorders["wizard.create_vm"].func = _failing(error)
    job = _create(ui)
    gtkstub.run_job(ui.jobs)
    # show_err() adds the traceback itself when it gets None
    assert job._error_info[1] is not None
    ((method, summary, details, _title),) = ui.errors()
    assert method == "show_err"
    assert summary.split("\n")[0] == message
    assert details.count("Traceback (most recent call last)") == tracebacks
    if reason:
        assert details.strip().endswith(reason)
    assert ui.is_open()
    # The user can give up now: the two ISO files are the choices to discard
    _rec(ui.win.err).answers = [("yes_no", True)]
    ui.click("wizard-cancel")
    assert not ui.is_open()


@pytest.mark.parametrize("error", [None, CreateError("It failed.")])
def test_bluevm_wizard_ui_connection_lost_in_create(make, error):
    """The connection goes away and comes back while the VM is created"""
    ui = make().goto(PAGE_SUMMARY)
    preview = ui.win._preview
    ui.recorders["wizard.create_vm"].func = _failing(error) if error else _created()
    _create(ui)
    ui.set_conn_state("disconnected")
    gtkstub.run_job(ui.jobs)
    # Create works on what the user confirmed, not on what the window has now
    assert ui.recorders["wizard.create_vm"].calls[0]["preview"] is preview
    if not error:
        assert ui.created == ["uuid-of-vm"]
        assert not ui.is_open()
        return
    # Nothing is read from a connection that is gone
    assert ui.win._threads == []
    assert ui.page == PAGE_SUMMARY
    assert ui.can_use("wizard-cancel")
    assert not ui.can_use("wizard-create")
    assert "The connection is not active." in ui.line()[2]
    ui.set_conn_state("active")
    ui.work()
    ui.goto(PAGE_SUMMARY)

    _create(ui)
    ui.set_conn_state("disconnected")
    ui.set_conn_state("active")
    assert ui.page == PAGE_HOST
    gtkstub.run_job(ui.jobs)
    assert ui.focus() == "wizard-forward"
    # Only the check of the host runs
    assert len(ui.win._threads) == 1
    assert ui.line()[2] == "Checking the host..."


@pytest.mark.parametrize("error", [None, CreateError("It failed.")])
def test_bluevm_wizard_ui_connection_removed_in_create(make, error):
    """
    The user removes the connection while the VM is created: the wizard is
    gone, but an error still shows
    """
    ui = make().goto(PAGE_SUMMARY)
    finish = _failing(error) if error else _created("A notice")

    def create_vm(*args, **kwargs):
        ui.connmanager.emit("conn-removed", ui.conn.get_uri())
        return finish(*args, **kwargs)

    ui.recorders["wizard.create_vm"].func = create_vm
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert ui.win.conn is None
    assert ui.win.topwin is None
    assert ui.created == []
    assert ui.win._threads == []
    assert _rec(ui.engine).windows == 1
    shown = [(call[0], call[1].split("\n")[0]) for call in ui.errors()]
    assert shown == ([("show_err", "It failed.")] if error else [])


#################
# Confirmations #
#################


def test_bluevm_wizard_ui_confirm(make):
    """
    vmmBlueVMConfirm shows the whole text of a confirmation, also one that
    vmmErrorDialog would cut after 512 characters, and gives the answer
    """
    ui = make()
    details = ["First " + "a" * 600, "Second <b> & " + "b" * 600, "The end: how to undo it"]
    confirm = ui.win._confirm_dialog.confirm
    ui.dialogs.answers = [(True, True), (False, True), (True, False)]
    conf = provisioning.Confirmation("Do it <b>?", details, "Don't ask again")
    assert confirm(conf) == [True, True]
    assert confirm(conf) == [False, True]
    assert confirm(dataclasses.replace(conf, checkbox=None)) == [True, False]
    with_box, _again, without_box = ui.dialogs.shown
    assert with_box.text == "Do it <b>?"
    assert with_box.details == "\n\n".join(details) == without_box.details
    assert (with_box.checkbox, without_box.checkbox) == ("Don't ask again", None)
    # Not the checkbox, which the user would tick unread
    assert (with_box.enter, without_box.enter) == ("cancel", "cancel")
    # Commands in the text can be copied; long lines wrap, a long text scrolls
    label = with_box.label
    assert _last(label, "set_selectable") == (True,)
    assert _last(label, "set_line_wrap") == (True,)
    scroll = _rec(_rec(label).parent).parent
    assert _last(scroll, "set_policy") == (Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    assert _last(scroll, "set_max_content_height") == (400,)


#############################
# One window per connection #
#############################


def test_bluevm_wizard_ui_instances(make):
    """
    show_instance() keeps one wizard for each connection, with the last
    on_created(), and makes a new one when the connection was removed
    """
    ui = make()
    ui.win.cleanup()
    show = uiwizard.vmmBlueVMWizard.show_instance
    show(None, ui.conn, on_created=ui.created.append)
    (win,) = _FakeWizard._instances.values()
    assert win.is_visible()
    assert win.conn is ui.conn
    other = gtkstub.FakeConn("disconnected", "test:///other")
    show(None, other)
    assert len(_FakeWizard._instances) == 2
    show(None, ui.conn)
    assert _FakeWizard._instances == {
        "test:///bluevm": win,
        "test:///other": _FakeWizard._instances["test:///other"],
    }
    assert win._on_created == win._show_created_vm
    assert _rec(ui.engine).windows == 3

    ui.connmanager.emit("conn-removed", "test:///other")
    assert list(_FakeWizard._instances) == ["test:///bluevm"]
    assert win.is_visible()
    ui.connmanager.emit("conn-removed", "test:///bluevm")
    assert _FakeWizard._instances == {}
    assert _rec(ui.engine).windows == 1
    show(None, ui.conn)
    assert _FakeWizard._instances["test:///bluevm"] is not win


def test_bluevm_wizard_ui_show_error(make, monkeypatch):
    """An error on the way to the window is shown by the window that asked for it"""
    ui = make()

    def fail(*_args):
        raise RuntimeError("no window")

    monkeypatch.setattr(_FakeWizard, "show", fail)
    manager = gtkstub.FakeManager(ui.conn)
    uiwizard.vmmBlueVMWizard.show_instance(manager, ui.conn)
    ((method, summary, _details, _title),) = _rec(manager.err).calls
    assert (method, summary) == ("show_err", "Error launching the blueVM wizard: no window")
    with pytest.raises(RuntimeError):
        uiwizard.vmmBlueVMWizard.show_instance(None, ui.conn)


def test_bluevm_wizard_ui_cleanup(make):
    """
    The connection is removed while a check runs: the window goes away and
    listens to the connection no more, and the result of the check is
    dropped
    """
    ui = make().goto(PAGE_RESOURCES)
    ui.click("wizard-forward")
    topwin = ui.win.topwin
    ui.connmanager.emit("conn-removed", "test:///another")
    assert ui.is_open()
    ui.connmanager.emit("conn-removed", ui.conn.get_uri())
    assert not ui.is_open()
    assert _rec(topwin).destroyed
    assert _rec(ui.engine).windows == 1
    assert _rec(ui.conn).signals == {"state-changed": []}
    assert ui.win.conn is None
    assert ui.win.builder is None
    ui.work()
    assert ui.win._idles == []


##############
# End to end #
##############


def test_bluevm_wizard_ui_create_new_disk(make):
    """
    The whole way with the real model on the test driver: a new disk, the
    folders of the ISO file opened for QEMU, and a VM that is not started
    """
    ui = make()
    ui.host.preview = None
    ui.host.closed = {WINDOWS_ISO: HOME_DIRS}
    ui.goto(PAGE_SUMMARY)
    assert "Memory: 24 GiB for Windows" in ui.text("summary-resources")
    assert "A new 80 GiB qcow2 volume 'win11-nvidia.qcow2'" in ui.text("summary-disk")
    assert "Error: " in str(ui.rows("summary-before-start"))
    assert "TPM 2.0" in ui.text("summary-kept")
    assert WINDOWS_ISO in ui.text("summary-access")
    ui.dialogs.answers = [(True, False)]
    ui.click("summary-fix-access")
    ui.work()
    ui.work()
    assert ui.text("summary-access") is None

    details = "\n\n".join(wizard.create_confirmation(ui.win._preview).details)
    # vmmErrorDialog would cut it
    assert len(details) > 512
    _create(ui)
    assert ui.dialogs.shown[-1].details == details
    gtkstub.run_idle(ui.win)
    assert ui.refreshed == []
    gtkstub.run_job(ui.jobs)
    assert not ui.is_open()
    vm = ui.host.conn.lookupByName(DEFAULT_VM_NAME)
    assert ui.created == [vm.UUIDString()]
    assert not vm.isActive()
    # Now virt-manager can learn of the new volume
    gtkstub.run_idle(ui.win)
    assert ui.refreshed == ["default"]
    pool = ui.host.conn.storagePoolLookupByName("default")
    assert pool.storageVolLookupByName("win11-nvidia.qcow2").info()[1] == 80 * GIB
    record = _REAL["provisioning.read_record"](ui.host.conn, vm)
    assert record.access_fixes == [provisioning.AccessFix(folder, "qemu") for folder in HOME_DIRS]

    # The next wizard suggests the next free name
    ui.open()
    assert ui.choices().name == "win11-nvidia-2"


def test_bluevm_wizard_ui_create_existing_disk(make):
    """
    The whole way with the real model: an image that another VM has too, the
    monitor on the card and a memory size of the user
    """
    ui = make(driver="vfio-pci")
    ui.host.preview = None
    ui.goto(PAGE_RESOURCES)
    ui.write("vm-name", "windows")
    ui.click("mem-custom")
    ui.turn("mem-custom-gib", 8)
    ui.goto(PAGE_MEDIA)
    ui.write("iso-windows", WINDOWS_ISO)
    ui.write("iso-virtio", VIRTIO_WIN_ISO)
    ui.click("disk-existing")
    ui.write("disk-path", USED_DISK)
    ui.forward()
    ui.click("disk-shared-ack")
    ui.forward()
    ui.click("display-direct")
    ui.forward()
    assert ui.page == PAGE_SUMMARY
    assert ui.rows("summary-problems") == []
    assert "Memory: 8 GiB for Windows" in ui.text("summary-resources")
    assert "The VM 'plain-vm' also uses " + USED_DISK in ui.text("summary-disk")
    assert ui.text("summary-start-warning") is None
    _create(ui)
    assert "Windows Setup can erase everything on " + USED_DISK in ui.dialogs.shown[0].details
    assert "The VM 'plain-vm' also uses it." in ui.dialogs.shown[0].details
    gtkstub.run_job(ui.jobs)
    vm = ui.host.conn.lookupByName("windows")
    assert ui.created == [vm.UUIDString()]
    xml = vm.XMLDesc(0)
    assert USED_DISK in xml
    assert "<memory unit='KiB'>%d</memory>" % (8 * GIB_KIB) in xml
    gtkstub.run_idle(ui.win)
    assert ui.refreshed == []


class _PoolConn:
    """
    The pools of the libvirt connection ``backend`` for the lookups of the
    real vmmConnection, without events: a refresh takes effect at once
    """

    list_pools = vmmconnection.vmmConnection.list_pools
    get_pool_by_name = vmmconnection.vmmConnection.get_pool_by_name
    get_vol_by_path = vmmconnection.vmmConnection.get_vol_by_path
    using_storage_pool_events = False

    def __init__(self, backend):
        self._backend = backend
        self._objects = vmmconnection._ObjectList()
        for pool in backend.listAllStoragePools(0):
            obj = vmmstoragepool.vmmStoragePool(self, pool, pool.name())
            obj.tick()
            self._objects.add(obj)

    def get_backend(self):
        return self._backend


def test_bluevm_wizard_ui_refresh_pool(monkeypatch, caplog):
    """
    With the real pool object: only a refresh tells virt-manager about a
    volume that blueVM made or deleted. Its Delete dialog looks for the file
    of a disk like this, and leaves behind what it does not find.
    """
    now = staticmethod(lambda func, *args, **kwargs: func(*args, **kwargs))
    monkeypatch.setattr(vmmstoragepool.vmmStoragePool, "idle_add", now)
    backend = wizard_conn()
    conn = _PoolConn(backend)
    assert conn.get_vol_by_path(USED_DISK)
    pool = backend.storagePoolLookupByName("default")
    volume = pool.createXML("<volume><name>new.qcow2</name><capacity>1</capacity></volume>")
    path = volume.path()
    assert conn.get_vol_by_path(path) is None
    uiwizard._refresh_pool(conn, "default")
    assert conn.get_vol_by_path(path)
    volume.delete()
    assert conn.get_vol_by_path(path)
    uiwizard._refresh_pool(conn, "default")
    assert conn.get_vol_by_path(path) is None

    # Not worth a dialog
    caplog.set_level(logging.DEBUG, logger="virtinst")
    uiwizard._refresh_pool(conn, "gone")
    assert "Error refreshing the storage pool gone" in caplog.text


def test_bluevm_wizard_ui_create_after_a_change(make):
    """
    Another VM takes the name after the summary was made: Create refuses,
    says why, and the new summary shows it
    """
    ui = make()
    ui.host.preview = None
    ui.goto(PAGE_SUMMARY)
    ui.host.conn.defineXML(
        "<domain type='test'><name>%s</name><memory>1024</memory><os><type>hvm</type></os>"
        "</domain>" % DEFAULT_VM_NAME
    )
    _create(ui)
    gtkstub.run_job(ui.jobs)
    ((method, summary, details, _title),) = ui.errors()
    assert method == "show_err"
    assert "click Create to try again" in summary
    assert "Traceback" not in details
    ui.work()
    assert not ui.can_use("wizard-create")
    name, reason = ui.rows("summary-problems")[0]
    assert name == "Error: Name, memory and CPU"
    assert "The name 'win11-nvidia-2' is free." in reason


def test_bluevm_wizard_ui_create_missing_file(make, monkeypatch):
    """
    POOL-1: a file of another pool is deleted by hand after the summary was
    made, so Create refuses. Its message says to click Create again, and that
    is enough: the wizard refreshes the pools for the new summary.
    """
    ui = make()
    ui.host.preview = None
    ui.goto(PAGE_SUMMARY)
    describe = libvirt.virStorageVol.XMLDesc
    refresh = libvirt.virStoragePool.refresh

    def no_file(vol, *args):
        if vol.path() == OTHER_ISO:
            raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_VOL, "no storage vol " + OTHER_ISO)
        return describe(vol, *args)

    def read_folder(pool, flags=0):
        if pool.name() == "isos":
            pool.storageVolLookupByName("other.iso").delete(0)
        return refresh(pool, flags)

    monkeypatch.setattr(libvirt.virStorageVol, "XMLDesc", no_file)
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", read_folder)
    _create(ui)
    gtkstub.run_job(ui.jobs)
    ((_method, summary, details, _title),) = ui.errors()
    assert details.endswith("no storage vol " + OTHER_ISO)
    ui.work()
    _create(ui)
    gtkstub.run_job(ui.jobs)
    assert len(ui.errors()) == 1
    assert ui.created == [ui.host.conn.lookupByName(DEFAULT_VM_NAME).UUIDString()]
    assert "Nothing was created or changed. Click Create again. If that fails too" in summary
