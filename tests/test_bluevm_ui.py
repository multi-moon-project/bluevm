# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of the blueVM GTK UI (virtManager/bluevm) that need no display: the
texts, icons and result rows of the Host Check page, Host Check runs and the
reaction of the page to connection state changes, its checks through
bluevm-host and the dialog of its Fix buttons, the blueVM menu of the
manager window, the blueVM window, its signal handlers, its one instance per
connection and its cleanup, the blueVM .ui files, and the import of each
virtManager/bluevm module without a display. The summary line and the
status names of the page come from the GTK-free virtinst.bluevm.hostcheck
and are tested in tests/test_bluevm_hostcheck.py.

The UI modules are imported for real, so PyGObject with the GTK 3 typelibs
(virt-manager's own dependencies) must be installed. Without them
tests/conftest.py collects no test from this file, without a skip.

No widget is created. The real methods of the page and of the window run on
the stand-ins of tests/bluevm_gtkstub.py: a stand-in vmmGObjectUI base
class, whose builder loads the .ui file into stand-in objects. A stand-in
object refuses what an object of its real GTK class refuses, as far as
FakeObject lists it, keeps its state in a private record that the code under
test cannot reach through a public attribute, and does what GTK 3 does for
the calls that it models, show_all() included. Worker threads and idle
callbacks run when the test says so, and an idle callback that returns a
true value runs again, like in GLib. Nothing starts bluevm-host or pkexec:
the FakeSpawn of tests/bluevm_fakes.py answers for them, or runs bluevm-host
in this process on a fake host.

The stand-ins are tested here too: against the real GTK, GLib, Pango and
virt-manager classes as far as those work without a display (signatures,
argument checks, properties, signal flags, Gtk.Adjustment and
Gtk.EntryBuffer), and against what GTK 3.24 does with a display for the
rest.
"""

# pylint: disable=protected-access
# The fake page and window classes get the methods of the real classes at
# runtime (on_fake_base()), and the stand-ins those of the real GTK
# classes: pylint sees neither.
# pylint: disable=no-member
# An empty list is compared with [] on purpose: "not x" also passes for None.
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import collections
import errno
import fnmatch
import functools
import glob
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
import types
import xml.etree.ElementTree as ET
from decimal import Decimal
from fractions import Fraction

import libvirt
import pytest

from virtinst.bluevm import hostcheck
from virtinst.bluevm import hostcli
from virtinst.bluevm import hostclient
from virtinst.bluevm import hostfs
from virtinst.bluevm import txn
from virtinst.bluevm.hostcheck import CheckResult

from tests import bluevm_fakes as fakes
from tests import bluevm_gtkstub as gtkstub
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

# Gtk and virtManager only through import_ui_modules(), which keeps GTK away
# from the display of the machine: this file must not rely on another one
# having imported them first
(
    Atk,
    Gdk,
    GLib,
    GObject,
    Gtk,
    Pango,
    baseclass,
    vmmasyncjob,
    vmmconfig,
    vmmconnection,
    vmmdomain,
    vmmerror,
    vmmstoragebrowse,
    uihostcheck,
    uihostsetup,
    uimenu,
    uisetup,
    uiwindow,
    uiwizard,
) = gtkstub.import_ui_modules(
    "gi.repository.Atk",
    "gi.repository.Gdk",
    "gi.repository.GLib",
    "gi.repository.GObject",
    "gi.repository.Gtk",
    "gi.repository.Pango",
    "virtManager.baseclass",
    "virtManager.asyncjob",
    "virtManager.config",
    "virtManager.connection",
    "virtManager.object.domain",
    "virtManager.error",
    "virtManager.storagebrowse",
    "virtManager.bluevm.hostcheck",
    "virtManager.bluevm.hostsetup",
    "virtManager.bluevm.menu",
    "virtManager.bluevm.setup",
    "virtManager.bluevm.window",
    "virtManager.bluevm.wizard",
)

# The stand-ins under the names that they had in this file, which the tests
# of later phases use (T-17)
_UIDIR = gtkstub.UIDIR
_bind = gtkstub.bind
_property_specs = gtkstub.property_specs
_check_property = gtkstub.check_property
_check_signal = gtkstub.check_signal
_ui_class = gtkstub.ui_class
_UI_BOOLEANS = gtkstub.UI_BOOLEANS
_ui_boolean = gtkstub.ui_boolean
_type_name = gtkstub.type_name
_INT_RANGES = gtkstub.INT_RANGES
_GFLOAT_MAX = gtkstub.GFLOAT_MAX
_check_argument = gtkstub.check_argument
_check_arguments = gtkstub.check_arguments
_NUMBER_TYPES = gtkstub.NUMBER_TYPES
_property_value = gtkstub.property_value
_modelled_properties = gtkstub.modelled_properties
_Record = gtkstub.Record
_FakeObject = gtkstub.FakeObject
_FakeProps = gtkstub.FakeProps
_FakeIconTheme = gtkstub.FakeIconTheme
_FakeClass = gtkstub.FakeClass
_FakeGtk = gtkstub.FakeGtk
_FakeBuilder = gtkstub.FakeBuilder
_FakeGObjectUI = gtkstub.FakeGObjectUI
_on_fake_base = gtkstub.on_fake_base
_run_thread = gtkstub.run_thread
_run_idle = gtkstub.run_idle
_rec = gtkstub.rec
_state = gtkstub.state
_visible = gtkstub.visible
_children = gtkstub.children
_last = gtkstub.last
_count = gtkstub.count
_hidden = gtkstub.hidden
_emit = gtkstub.emit
_FakeConn = gtkstub.FakeConn
_FakeConnManager = gtkstub.FakeConnManager
_FakeEngine = gtkstub.FakeEngine
_FakeErr = gtkstub.FakeErr

OK = hostcheck.STATUS_OK
WARNING = hostcheck.STATUS_WARNING
ERROR = hostcheck.STATUS_ERROR
INFO = hostcheck.STATUS_INFO

_NOT_ACTIVE = (
    "The connection is not active. Connect it in the main window to run the Host Check, and enter "
    "the password within 30 seconds when a window asks for it."
)
_CONNECTING = "Connecting... The Host Check runs when the connection is active."
_CHECKING = "Checking the host..."


def _result(status, title="Title", detail="Detail.", advice=None):
    return CheckResult("check", status, title, detail, advice)


# The real Host Check page and its Fix dialog, Setup tab and blueVM window on
# the stand-in vmmGObjectUI
_FakePage = _on_fake_base(uihostcheck.vmmBlueVMHostCheck)
_FakeHostSetup = _on_fake_base(uihostsetup.vmmBlueVMHostSetup)
_FakeSetup = _on_fake_base(uisetup.vmmBlueVMSetup)
_FakeWindow = _on_fake_base(uiwindow.vmmBlueVM)


class _FakeManager(gtkstub.FakeManager):
    """The stand-in with a list of VMs, of which ``vm``, a FakeDomain, is selected"""

    def __init__(self, conn, vm=None):
        gtkstub.FakeManager.__init__(self, conn)
        self._vm = vm

    def current_vm(self):
        return self._vm


def _fake_ui(monkeypatch):
    """
    Put stand-ins where the blueVM UI modules use the vmmGObjectUI base
    class, Gtk, the window class (show_instance() makes a window with
    vmmBlueVM(conn)), the vmmEngine and the vmmConnectionManager, a
    recorder in place of each pure function that reads libvirt or the host,
    and a FakeConfig. No connection is one to this computer, so nothing
    runs bluevm-host. Returns the engine, with one window counted, the
    connection manager, the recorders and the config.
    """
    monkeypatch.setattr(uihostcheck, "vmmGObjectUI", _FakeGObjectUI)
    monkeypatch.setattr(uihostcheck, "Gtk", _FakeGtk())
    monkeypatch.setattr(uihostsetup, "vmmGObjectUI", _FakeGObjectUI)
    monkeypatch.setattr(uihostsetup, "Gtk", _FakeGtk())
    monkeypatch.setattr(uihostsetup, "vmmBlueVMHostSetup", _FakeHostSetup)
    monkeypatch.setattr(hostfs, "local_hostfs", lambda conn: None)
    monkeypatch.setattr(uisetup, "vmmGObjectUI", _FakeGObjectUI)
    monkeypatch.setattr(uisetup, "Gtk", _FakeGtk())
    monkeypatch.setattr(uiwindow, "vmmGObjectUI", _FakeGObjectUI)
    monkeypatch.setattr(uiwindow, "vmmBlueVMHostCheck", _FakePage)
    monkeypatch.setattr(uiwindow, "vmmBlueVMSetup", _FakeSetup)
    monkeypatch.setattr(uiwindow, "vmmBlueVM", _FakeWindow)
    # show_instance() keeps the windows in the class
    monkeypatch.setattr(_FakeWindow, "_instances", None)
    engine = _FakeEngine(windows=1)
    monkeypatch.setattr(uiwindow.vmmEngine, "_instance", engine)
    connmanager = _FakeConnManager({})
    monkeypatch.setattr(uimenu.vmmConnectionManager, "_instance", connmanager)
    recorders = gtkstub.install_recorders(monkeypatch)
    config = gtkstub.install_config(monkeypatch)
    return types.SimpleNamespace(
        engine=engine, connmanager=connmanager, recorders=recorders, config=config
    )


def _new_page(monkeypatch, conn, visible=True):
    """
    The Host Check page of ``conn`` in a shown or hidden blueVM window, set
    up by the real vmmBlueVMHostCheck.__init__()
    """
    _fake_ui(monkeypatch)
    return _FakePage(conn, _FakeObject(Gtk.Window, visible=visible))


def _new_window(monkeypatch, conn):
    """
    The blueVM window of ``conn`` and its pages, set up by their real
    __init__() methods: hidden, like a new window
    """
    _fake_ui(monkeypatch)
    return _FakeWindow(conn)


def _status(page):
    """
    The status line of the Host Check page: (busy, the status icon name or
    None while the icon is hidden, the text, whether Run Again can be
    clicked)
    """
    spinner = page.widget("hostcheck-spinner")
    # The spinner turns while it is shown
    assert _state(spinner, "active") == _visible(spinner)
    icon = page.widget("hostcheck-status-icon")
    icon_name = _rec(icon).last.get("set_from_icon_name", ("",))[0] if _visible(icon) else None
    (text,) = _rec(page.widget("hostcheck-status")).last.get("set_text", (None,))
    return _visible(spinner), icon_name, text, _state(page.widget("hostcheck-run"), "sensitive")


def _rows(page):
    """The accessible names of the rows in the result list of the page"""
    rows = _children(page.widget("hostcheck-list"))
    return [_last(_rec(row).accessible, "set_name")[0] for row in rows]


def _change_state(page, state):
    """The connection of ``page`` changes to ``state``: the status line then"""
    _rec(page.conn).state = state
    page.conn.emit("state-changed")
    return _status(page)


#################
# The stand-ins #
#################

# The stand-ins of virt-manager objects and their real classes
_VIRT_MANAGER_STAND_INS = (
    (gtkstub.FakeConn, vmmconnection.vmmConnection),
    (gtkstub.FakeDomain, vmmdomain.vmmDomain),
    (gtkstub.FakeConnManager, uimenu.vmmConnectionManager),
    (gtkstub.FakeEngine, uiwindow.vmmEngine),
    (gtkstub.FakeErr, vmmerror.vmmErrorDialog),
    (gtkstub.FakeConfig, vmmconfig.vmmConfig),
    (gtkstub.FakeAsyncJob, vmmasyncjob.vmmAsyncJob),
    (gtkstub.FakeStorageBrowser, vmmstoragebrowse.vmmStorageBrowser),
)

# The parameters of a stand-in method that binds its arguments to the
# signature of the real method when it is called
_BOUND_AT_CALL = [
    ("self", "POSITIONAL_OR_KEYWORD", False),
    ("args", "VAR_POSITIONAL", False),
    ("kwargs", "VAR_KEYWORD", False),
]

# The GTK behaviors that the Phase 3 pages need (FASE3-WIZARD 6.6)
_NEW_BEHAVIOURS = (
    (Gtk.Entry, "get_text"),
    (Gtk.Entry, "set_text"),
    (Gtk.ToggleButton, "get_active"),
    (Gtk.ToggleButton, "set_active"),
    (Gtk.CheckButton, "get_active"),
    (Gtk.CheckButton, "set_active"),
    (Gtk.RadioButton, "get_active"),
    (Gtk.RadioButton, "set_active"),
    (Gtk.ComboBoxText, "append"),
    (Gtk.ComboBoxText, "remove_all"),
    (Gtk.ComboBoxText, "get_active_id"),
    (Gtk.ComboBoxText, "set_active_id"),
    (Gtk.SpinButton, "set_range"),
    (Gtk.SpinButton, "get_value_as_int"),
    (Gtk.SpinButton, "set_value"),
    (Gtk.Notebook, "set_current_page"),
    (Gtk.Notebook, "get_current_page"),
    (Gtk.ListBox, "remove"),
    (Gtk.ListBox, "select_row"),
    (Gtk.ListBox, "get_selected_row"),
    (Gtk.Label, "get_text"),
    (Gtk.Expander, "set_expanded"),
)


def _stand_in_methods(cls):
    """
    The public functions, staticmethods and classmethods of the class
    ``cls`` and of its bases, by name: what the code under test can call
    """
    methods = {}
    seen = set()
    for klass in cls.__mro__[:-1]:
        for name, value in vars(klass).items():
            if name.startswith("_") or name in seen:
                continue
            seen.add(name)
            if inspect.isfunction(value) or isinstance(value, (staticmethod, classmethod)):
                methods[name] = value
    return methods


def _parameters(value):
    """The parameters of a function, staticmethod or classmethod (inspect_parameters())"""
    if isinstance(value, (staticmethod, classmethod)):
        value = value.__func__
    return gtkstub.inspect_parameters(value)


def _self_attributes(tree):
    """The names that the code of the ast ``tree`` assigns as self.<name>"""
    return {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    }


def _real_names(cls):
    """
    The public names of the real class ``cls``: its attributes and those
    that the methods of its Python classes (the MRO) assign to self
    """
    names = set(dir(cls))
    for klass in cls.__mro__:
        try:
            source = inspect.getsource(klass)
        except (OSError, TypeError):
            # A class of C, such as GObject.Object
            continue
        names |= _self_attributes(ast.parse(textwrap.dedent(source)))
    return {name for name in names if not name.startswith("_")}


def _source_names(path, class_name):
    """
    The public names of the class ``class_name`` of the Python file
    ``path``, for a module that cannot be imported: what its body defines
    and what its methods assign to self, besides what it inherits
    """
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            names = _self_attributes(node)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(item.name)
                elif isinstance(item, ast.Assign):
                    names |= {target.id for target in item.targets if isinstance(target, ast.Name)}
            return {name for name in names if not name.startswith("_")}
    raise LookupError("No class %s in %s" % (class_name, path))


def _public(obj):
    return {name for name in dir(obj) if not name.startswith("_")}


class _SignalLog:
    """
    Records the emissions of the signals that watch() connects, of
    stand-ins or of real objects, in their order: (name, signal, what
    ``probe()`` returns then, if there is a probe, then the arguments of the
    signal)
    """

    def __init__(self):
        self.entries = []

    def watch(self, obj, signal, name, probe=None):
        obj.connect(signal, self._handler, (name, signal, probe))

    def _handler(self, *args):
        name, signal, probe = args[-1]
        values = (probe(),) if probe else ()
        self.entries.append((name, signal) + values + args[1:-1])

    def take(self):
        """The entries since the last take()"""
        entries = list(self.entries)
        del self.entries[:]
        return entries


def _outcome(func, *args):
    """What a call of ``func`` does: "ok", or the type and message of its exception"""
    try:
        func(*args)
    except Exception as e:
        return type(e), str(e)
    return "ok"


def _write_ui(tmp_path, content):
    """A .ui file with the objects ``content``: its path"""
    uifile = tmp_path / "bluevm-test.ui"
    uifile.write_text("<interface>%s</interface>" % content, encoding="utf-8")
    return str(uifile)


def test_bluevm_ui_stand_ins(tmp_path):
    """
    The stand-ins refuse what the real objects refuse, so that a test fails
    where the app would
    """
    fake_gtk = _FakeGtk()
    box = fake_gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    box.set_border_width(6)
    assert _last(box, "set_border_width") == (6,)
    # A method that the real class lacks, or arguments that do not fit it
    with pytest.raises(AttributeError):
        box.set_bogus(6)
    with pytest.raises(TypeError):
        box.set_border_width()
    with pytest.raises(TypeError):
        box.pack_start(fake_gtk.Label())
    # A property that the real class lacks, a value of the wrong type, and
    # positional arguments
    with pytest.raises(TypeError):
        fake_gtk.Box(bogus=12)
    with pytest.raises(TypeError):
        fake_gtk.Box(spacing="12")
    with pytest.raises(TypeError):
        fake_gtk.Box(spacing=None)
    with pytest.raises(TypeError):
        fake_gtk.Box(12)
    # A signal that the real class lacks, and a handler that is no function
    with pytest.raises(TypeError):
        box.connect("bogus-signal", print)
    with pytest.raises(TypeError):
        box.connect("destroy", "print")
    # No made-up return values and no made-up effects: Gtk.Menu.append() is
    # valid GTK, but without a behavior here it would add nothing
    with pytest.raises(NotImplementedError):
        box.get_spacing()
    with pytest.raises(NotImplementedError):
        fake_gtk.Menu().append(fake_gtk.MenuItem())
    with pytest.raises(NotImplementedError):
        fake_gtk.main_quit()
    # A widget is in one container at a time
    label = fake_gtk.Label()
    box.add(label)
    with pytest.raises(AssertionError):
        fake_gtk.Box().add(label)
    # Constructor functions take the arguments of the real ones
    image = fake_gtk.Image.new_from_icon_name("dialog-warning", Gtk.IconSize.BUTTON)
    assert _rec(image).cls is Gtk.Image
    assert _rec(image).args == ("dialog-warning", Gtk.IconSize.BUTTON)
    with pytest.raises(TypeError):
        fake_gtk.Image.new_from_icon_name("dialog-warning")

    # vmmGObjectUI.__init__(self, filename, windowname, builder=None, topwin=None)
    topwin = _FakeObject(Gtk.Window)
    page = _FakeGObjectUI("bluevm-hostcheck.ui", None, topwin=topwin)
    assert page.topwin is topwin
    # A topwin passed positionally is the builder: widget(None) raises
    # TypeError, like the real Gtk.Builder.get_object(None)
    with pytest.raises(TypeError):
        _FakeGObjectUI("bluevm-hostcheck.ui", None, topwin)
    with pytest.raises(TypeError):
        _FakeGObjectUI("bluevm-window.ui", "vmm-bluevm", None, None, None)
    window = _FakeGObjectUI("bluevm-window.ui", "vmm-bluevm")
    assert window.topwin is window.widget("vmm-bluevm")
    assert not window.is_visible()

    # The builder refuses what Gtk.Builder refuses (a property or a signal
    # that the class lacks, a handler that connect_signals() lacks) and,
    # stricter than Gtk.Builder, which only warns, a boolean that it cannot
    # parse
    uifile = tmp_path / "bluevm-test.ui"
    template = '<interface><object class="GtkButton" id="button">%s</object></interface>'
    for error, content in (
        (TypeError, '<property name="bogus">1</property>'),
        (TypeError, '<signal name="bogus" handler="on_button"/>'),
        (ValueError, '<property name="visible">maybe</property>'),
    ):
        uifile.write_text(template % content, encoding="utf-8")
        with pytest.raises(error):
            _FakeBuilder(str(uifile))
    uifile.write_text(template % '<signal name="clicked" handler="on_button"/>', encoding="utf-8")
    builder = _FakeBuilder(str(uifile))
    with pytest.raises(AttributeError):
        builder.connect_signals({})
    builder.connect_signals({"on_button": print})
    assert _rec(builder.get_object("button")).signals == {"clicked": [(print, ())]}
    assert builder.get_object("bogus") is None
    with pytest.raises(TypeError):
        builder.get_object(None)

    # The stand-ins of virt-manager objects have only methods of the real
    # classes, with their parameters (inspect.signature()), their own and
    # the ones that they inherit. A method that takes (*args, **kwargs)
    # binds them to the real signature when it is called
    # (test_bluevm_ui_stand_in_err()).
    for fake, real in _VIRT_MANAGER_STAND_INS:
        methods = _stand_in_methods(fake)
        assert methods, fake.__name__
        for name, value in methods.items():
            real_value = inspect.getattr_static(real, name, None)
            assert real_value is not None, (fake.__name__, name)
            if _parameters(value) != _BOUND_AT_CALL:
                assert _parameters(value) == _parameters(real_value), (fake.__name__, name)
    # The code under test makes a storage browser itself
    assert _parameters(gtkstub.FakeStorageBrowser.__init__) == _parameters(
        vmmstoragebrowse.vmmStorageBrowser.__init__
    )

    # The tables of the GTK behaviors agree with the real GTK classes: each
    # modelled method, constructor, property and signal exists there and
    # takes the same arguments, and each class handler runs when the real
    # signal runs it
    assert gtkstub.check_model() == []
    # The behaviors that the Phase 3 pages need (FASE3-WIZARD 6.6), each on
    # a class that has the method; the other tests here check what they do
    for cls, name in _NEW_BEHAVIOURS:
        assert callable(getattr(cls, name, None)), (cls.__name__, name)
        assert callable(gtkstub.FakeObject(cls)._behavior(name)), (cls.__name__, name)


def test_bluevm_ui_stand_in_attributes(monkeypatch):
    """
    A virt-manager stand-in has no public attribute that its real class
    lacks, neither a method nor a value: what it records is in its private
    record (rec()), so that the code under test cannot use it
    """
    conn = _FakeConn("active")
    vm = gtkstub.FakeDomain(conn, "win11", "uuid-1")
    gtkstub.install_storage_browser(monkeypatch)
    instances = [
        (conn, vmmconnection.vmmConnection),
        (vm, vmmdomain.vmmDomain),
        (_FakeConnManager({}), uimenu.vmmConnectionManager),
        (_FakeEngine(windows=1), uiwindow.vmmEngine),
        (_FakeErr(), vmmerror.vmmErrorDialog),
        (gtkstub.FakeConfig(), vmmconfig.vmmConfig),
        (
            gtkstub.FakeAsyncJob(print, [], print, [], "Title", "Text", None),
            vmmasyncjob.vmmAsyncJob,
        ),
        (gtkstub.FakeStorageBrowser(conn), vmmstoragebrowse.vmmStorageBrowser),
        (_FakeGObjectUI(None, None), baseclass.vmmGObjectUI),
    ]
    assert {type(fake) for fake, _real in instances} >= {
        fake for fake, _real in _VIRT_MANAGER_STAND_INS
    }
    for fake, real in instances:
        assert _public(fake) - _real_names(real) == set(), type(fake).__name__
    # vmmVMWindow and vmmManager abort the process on import without a
    # display: their source and the names of vmmGObjectUI
    base = _real_names(baseclass.vmmGObjectUI)
    for fake, filename, class_name in (
        (gtkstub.install_vmwindow(monkeypatch)(vm), "vmwindow.py", "vmmVMWindow"),
        (_FakeManager(conn), "manager.py", "vmmManager"),
    ):
        path = os.path.join(utils.TOPDIR, "virtManager", filename)
        assert _public(fake) - _source_names(path, class_name) - base == set(), class_name
    # What the stand-ins record is in their records
    assert _public(_rec(conn)) >= {"state", "uri", "vms", "priority_ticks", "signals"}
    assert _rec(_FakeErr()).calls == []
    # The check sees a public value that the real class lacks
    monkeypatch.setattr(conn, "calls", [], raising=False)
    assert _public(conn) - _real_names(vmmconnection.vmmConnection) == {"calls"}


def test_bluevm_ui_stand_in_state():
    """
    A stand-in keeps its state out of its namespace: the code under test
    must use the GTK API, like with a real widget
    """
    fake_gtk = _FakeGtk()
    box = fake_gtk.Box()
    label = fake_gtk.Label()
    box.add(label)
    # A GTK widget has none of these attributes: AttributeError in the app
    for name in ("children", "visible", "sensitive", "parent", "calls", "signals", "cls"):
        with pytest.raises(AttributeError):
            getattr(box, name)
    # A real widget would keep these as plain Python attributes that change
    # nothing (the widget stays hidden): the stand-in refuses them
    for name, value in (
        ("visible", True),
        ("sensitive", False),
        ("set_visible", print),
        ("props", None),
    ):
        with pytest.raises(AttributeError):
            setattr(box, name, value)
    assert not box.get_visible()
    # A field of the C struct of the class has no stand-in
    with pytest.raises(NotImplementedError):
        getattr(fake_gtk.Spinner(), "parent")
    assert box.get_children() == [label]
    assert label.get_parent() is box

    # props has the properties of the real class, like in PyGObject: the
    # modelled ones can be read, every writable one can be written
    assert box.props.visible is False
    box.props.visible = True
    assert box.get_visible()
    box.props.no_show_all = True
    assert box.get_no_show_all()
    assert box.get_property("sensitive") is True
    box.set_property("sensitive", False)
    assert box.props.sensitive is False
    box.props.spacing = 3
    assert _last(box, "set_property") == ("spacing", 3)
    with pytest.raises(NotImplementedError):
        getattr(box.props, "spacing")
    # Names that are no property, values of the wrong type, and properties
    # that cannot be written
    with pytest.raises(AttributeError):
        getattr(box.props, "bogus")
    with pytest.raises(AttributeError):
        box.props.bogus = 1
    with pytest.raises(TypeError):
        box.get_property("bogus")
    with pytest.raises(TypeError):
        box.props.spacing = "3"
    window = fake_gtk.Window()
    with pytest.raises(TypeError):
        window.props.has_toplevel_focus = True
    with pytest.raises(TypeError):
        window.props.type = Gtk.WindowType.POPUP


def test_bluevm_ui_stand_in_arguments():
    """
    The stand-ins refuse the arguments of GI methods that PyGObject refuses
    (_check_argument()), and take the ones that it takes
    """
    fake_gtk = _FakeGtk()
    box = fake_gtk.Box()
    label = fake_gtk.Label()
    row = fake_gtk.ListBoxRow()
    accessible = row.get_accessible()
    image = fake_gtk.Image()
    item = fake_gtk.MenuItem()
    listbox = fake_gtk.ListBox()
    for error, method, args in (
        # None where the argument is not nullable
        (TypeError, box.set_border_width, (None,)),
        (TypeError, label.set_text, (None,)),
        (TypeError, label.set_markup, (None,)),
        (TypeError, row.set_name, (None,)),
        (TypeError, accessible.set_name, (None,)),
        (TypeError, accessible.set_description, (None,)),
        (TypeError, image.set_valign, (None,)),
        (TypeError, box.pack_start, (None, False, False, 0)),
        (TypeError, fake_gtk.Window().set_title, (None,)),
        (TypeError, fake_gtk.IconTheme.get_default().has_icon, (None,)),
        (TypeError, fake_gtk.MenuItem.new_with_mnemonic, (None,)),
        # The wrong basic type
        (TypeError, box.set_border_width, ("6",)),
        (TypeError, label.set_xalign, ("0",)),
        (TypeError, label.set_text, (5,)),
        (TypeError, label.set_text, (b"text",)),
        (TypeError, fake_gtk.MenuItem.new_with_mnemonic, (5,)),
        (TypeError, fake_gtk.Image.new_from_icon_name, ("dialog-warning", "button")),
        # Numbers out of range
        (OverflowError, box.set_border_width, (-1,)),
        (OverflowError, box.set_border_width, (2**32,)),
        (OverflowError, label.set_xalign, (1e300,)),
        # Objects of the wrong class, and a callback that is no function
        (TypeError, box.pack_start, ("label", False, False, 0)),
        (TypeError, box.pack_start, (_FakeObject(Atk.Object), False, False, 0)),
        (TypeError, item.set_submenu, (label,)),
        (TypeError, listbox.set_header_func, (5, None)),
    ):
        with pytest.raises(error):
            method(*args)
    # The messages of PyGObject, which count self
    with pytest.raises(TypeError, match="^Argument 1 does not allow None as a value$"):
        row.set_name(None)
    with pytest.raises(TypeError, match="^Argument 2 does not allow None as a value$"):
        image.set_from_icon_name("dialog-warning", None)
    with pytest.raises(TypeError, match="^Argument 0 does not allow None as a value$"):
        fake_gtk.MenuItem.new_with_mnemonic(None)
    # A refused call is not recorded
    assert [name for name, _args in _rec(row).calls] == ["get_accessible"]

    # Like PyGObject: a gboolean takes any value, a number of another type
    # is converted, a nullable argument takes None, and an enum is checked
    # for None only (GTK takes "start" for Gtk.Align.START)
    label.set_visible(None)
    label.set_selectable("yes")
    box.set_border_width(6.7)
    box.set_border_width(True)
    label.set_xalign(1)
    # A gfloat takes infinities and NaN: only a finite number can overflow
    label.set_xalign(float("inf"))
    label.set_xalign(float("-inf"))
    label.set_xalign(float("nan"))
    label.set_tooltip_text(None)
    image.set_from_icon_name(None, Gtk.IconSize.BUTTON)
    image.set_valign("start")
    item.set_submenu(None)
    listbox.set_header_func(None, None)
    fake_gtk.Image.new_from_icon_name(None, Gtk.IconSize.BUTTON)
    box.pack_start(label, None, "", True)
    assert not _visible(label)
    assert _children(box) == [label]


def test_bluevm_ui_stand_in_show_all(tmp_path):
    """
    show(), show_all() and set_no_show_all() like in GTK 3, and the flags
    of a .ui file. _hidden() lists what GTK would not draw.
    """
    fake_gtk = _FakeGtk()
    outer = fake_gtk.Box()
    inner = fake_gtk.Box()
    leaf = fake_gtk.Label()
    no_show = fake_gtk.Box()
    no_show_leaf = fake_gtk.Label()
    inner.add(leaf)
    no_show.add(no_show_leaf)
    no_show.set_no_show_all(True)
    outer.add(inner)
    outer.add(no_show)
    # show() shows the widget only
    outer.show()
    assert _hidden(outer) == [inner, no_show]
    # show_all() shows its children too, but neither a widget with
    # no-show-all nor what is in it
    outer.show_all()
    assert _visible(leaf)
    assert _hidden(outer) == [no_show]
    no_show.show_all()
    assert _hidden(outer) == [no_show]
    no_show.show()
    assert _hidden(outer) == [no_show_leaf]
    # present() shows the window only: what is in it keeps its own flags
    window = fake_gtk.Window()
    window.add(fake_gtk.Box())
    window.present()
    assert _hidden(window) == _children(window)
    # destroy() takes a widget out of its container and hides it before the
    # handlers of "destroy" run, and hides a shown window (GTK 3.24.52,
    # recorded under Xvfb)
    log = _SignalLog()
    log.watch(leaf, "destroy", "leaf", lambda: (leaf.get_visible(), leaf.get_parent()))
    log.watch(window, "destroy", "window", window.get_visible)
    leaf.destroy()
    window.destroy()
    assert log.take() == [("leaf", "destroy", (False, None)), ("window", "destroy", False)]
    assert _children(inner) == []
    assert not _visible(leaf)
    assert not _visible(window)

    # A menu item shows the items of its submenu too. The menu itself shows
    # when it pops up.
    item = fake_gtk.MenuItem.new_with_mnemonic("_Menu")
    menu = fake_gtk.Menu()
    menu_item = fake_gtk.MenuItem()
    menu.add(menu_item)
    item.set_submenu(menu)
    item.show_all()
    assert _visible(item)
    assert _visible(menu_item)
    assert not _visible(menu)
    assert item.get_submenu() is menu
    # The items of a submenu are drawn when it pops up, whatever the flag
    # of the menu itself: a hidden one counts
    assert _hidden(item) == []
    menu_item.hide()
    assert _hidden(item) == [menu_item]

    # The flags of a .ui file, booleans as Gtk.Builder reads them, and a
    # submenu, which is no child of its menu item
    uifile = tmp_path / "bluevm-test.ui"
    uifile.write_text(
        """<interface>
  <object class="GtkBox" id="box">
    <property name="visible">yes</property>
    <child><object class="GtkLabel" id="label"/></child>
    <child>
      <object class="GtkButton" id="button">
        <property name="visible">1</property>
        <property name="sensitive">False</property>
      </object>
    </child>
    <child>
      <object class="GtkMenuBar" id="menubar">
        <property name="visible">TRUE</property>
        <property name="no_show_all">t</property>
        <child>
          <object class="GtkMenuItem" id="item">
            <child type="submenu"><object class="GtkMenu" id="menu"/></child>
          </object>
        </child>
      </object>
    </child>
  </object>
</interface>
""",
        encoding="utf-8",
    )
    builder = _FakeBuilder(str(uifile))
    assert _hidden(builder.get_object("box")) == [
        builder.get_object("label"),
        builder.get_object("item"),
    ]
    assert not builder.get_object("button").get_sensitive()
    assert builder.get_object("menubar").get_no_show_all()
    assert builder.get_object("item").get_submenu() is builder.get_object("menu")
    assert not _children(builder.get_object("item"))


# A window like the blueVM window, for test_bluevm_ui_stand_in_destroy()
_DESTROY_UI = """
<object class="GtkWindow" id="window">
  <child><object class="GtkBox" id="vbox">
    <child><object class="GtkMenuBar" id="menubar">
      <child><object class="GtkMenuItem" id="file">
        <child type="submenu"><object class="GtkMenu" id="menu">
          <child><object class="GtkMenuItem" id="view"/></child>
          <child><object class="GtkSeparatorMenuItem" id="sep"/></child>
          <child><object class="GtkMenuItem" id="close"/></child>
        </object></child>
        <child><object class="GtkLabel" id="file-label"/></child>
      </object></child>
      <child><object class="GtkMenuItem" id="help"/></child>
    </object></child>
    <child><object class="GtkBox" id="content">
      <child><object class="GtkNotebook" id="notebook">
        <child><object class="GtkBox" id="page0">
          <child><object class="GtkLabel" id="leaf"/></child>
        </object></child>
        <child type="tab"><object class="GtkLabel" id="tab0"/></child>
        <child><object class="GtkBox" id="page1">
          <child><object class="GtkScrolledWindow" id="scroll">
            <child><object class="GtkViewport" id="viewport">
              <child><object class="GtkListBox" id="list">
                <child><object class="GtkListBoxRow" id="row0">
                  <child><object class="GtkLabel" id="row0-label"/></child>
                </object></child>
                <child><object class="GtkListBoxRow" id="row1"/></child>
                <child><object class="GtkLabel" id="wrapped"/></child>
              </object></child>
            </object></child>
          </object></child>
        </object></child>
        <child><object class="GtkBox" id="page2"/></child>
      </object></child>
    </object></child>
    <child><object class="GtkButtonBox" id="bbox">
      <child><object class="GtkButton" id="button"/></child>
    </object></child>
  </object></child>
</object>
"""


def test_bluevm_ui_stand_in_destroy(tmp_path):
    """
    destroy() like GTK 3.24.52 (recorded under Xvfb, FASE3-WIZARD 6.6): the
    widget leaves its container and is hidden, its "destroy" handlers run,
    then what is in it is destroyed in the order of GTK (the submenu of a
    menu item before its child, the menu leaving its item before its items,
    the pages of a notebook with their tab labels, the rows of a list),
    without the signals of a removal while the container is in
    destruction; then the handlers of the widget are disconnected
    """
    builder = _FakeBuilder(_write_ui(tmp_path, _DESTROY_UI))
    get = builder.get_object
    window, notebook, listbox, file_item = get("window"), get("notebook"), get("list"), get("file")
    window.show_all()
    notebook.set_current_page(1)
    listbox.select_row(get("row0"))
    wrapper = get("wrapped").get_parent()

    def name(widget):
        return "wrapper" if widget is wrapper else (_rec(widget).ui_id if widget else None)

    def page_state():
        return notebook.get_current_page(), notebook.get_n_pages()

    def row_state(row):
        return lambda: (name(listbox.get_selected_row()), row.is_selected())

    extras = {
        "file": lambda: name(file_item.get_submenu()),
        "menu": lambda: name(file_item.get_submenu()),
        "view": lambda: name(file_item.get_submenu()),
        "close": lambda: name(file_item.get_submenu()),
        "notebook": page_state,
        "tab0": page_state,
        "page0": page_state,
        "page1": page_state,
        "page2": page_state,
        "list": lambda: name(listbox.get_selected_row()),
        "row0": row_state(get("row0")),
        "row1": row_state(get("row1")),
        "wrapper": row_state(wrapper),
    }
    widgets = list(_rec(builder).objects.values()) + [wrapper]
    log = _SignalLog()
    for widget in widgets:
        extra = extras.get(name(widget))

        def probe(widget=widget, extra=extra):
            gone = _rec(widget).parent is None and not _visible(widget)
            values = (gone, [name(child) for child in _children(widget)])
            return values + ((extra(),) if extra else ())

        log.watch(widget, "destroy", name(widget), probe)
    log.watch(notebook, "page-removed", "notebook", page_state)
    log.watch(notebook, "switch-page", "notebook")
    log.watch(listbox, "row-selected", "list")
    log.watch(listbox, "selected-rows-changed", "list")
    window.destroy()
    assert log.take() == [
        ("window", "destroy", (True, ["vbox"])),
        ("vbox", "destroy", (True, ["menubar", "content", "bbox"])),
        ("menubar", "destroy", (True, ["file", "help"])),
        ("file", "destroy", (True, ["file-label"], "menu")),
        # The menu is still the submenu while its handlers run, and leaves
        # its item before its items are destroyed
        ("menu", "destroy", (True, ["view", "sep", "close"], "menu")),
        ("view", "destroy", (True, [], None)),
        ("sep", "destroy", (True, [])),
        ("close", "destroy", (True, [], None)),
        ("file-label", "destroy", (True, [])),
        ("help", "destroy", (True, [])),
        ("content", "destroy", (True, ["notebook"])),
        ("notebook", "destroy", (True, ["page0", "page1", "page2"], (1, 3))),
        # A page leaves, its tab label is destroyed, "page-removed", then
        # the page is destroyed; no page becomes the current one
        ("tab0", "destroy", (True, [], (0, 2))),
        ("notebook", "page-removed", (0, 2), get("page0"), 0),
        ("page0", "destroy", (True, ["leaf"], (0, 2))),
        ("leaf", "destroy", (True, [])),
        ("notebook", "page-removed", (-1, 1), get("page1"), 0),
        ("page1", "destroy", (True, ["scroll"], (-1, 1))),
        ("scroll", "destroy", (True, ["viewport"])),
        ("viewport", "destroy", (True, ["list"])),
        ("list", "destroy", (True, ["row0", "row1", "wrapper"], "row0")),
        ("row0", "destroy", (True, ["row0-label"], (None, True))),
        ("row0-label", "destroy", (True, [])),
        ("row1", "destroy", (True, [], (None, False))),
        ("wrapper", "destroy", (True, ["wrapped"], (None, False))),
        ("wrapped", "destroy", (True, [])),
        ("notebook", "page-removed", (-1, 0), get("page2"), 0),
        ("page2", "destroy", (True, [], (-1, 0))),
        ("bbox", "destroy", (True, ["button"])),
        ("button", "destroy", (True, [])),
    ]
    for widget in widgets:
        assert _rec(widget).parent is None, name(widget)
        assert not _visible(widget), name(widget)
        assert _children(widget) == [], name(widget)
    assert file_item.get_submenu() is None
    assert get("menu").get_attach_widget() is None
    assert (notebook.get_current_page(), notebook.get_n_pages()) == (-1, 0)
    assert notebook.get_nth_page(0) is None
    assert listbox.get_selected_row() is None
    assert get("row0").is_selected()
    # GObject disconnected every handler: a destroyed widget can be
    # destroyed again, and only a handler connected since then runs
    get("button").clicked()
    window.destroy()
    assert log.take() == []
    log.watch(window, "destroy", "again")
    window.destroy()
    assert log.take() == [("again", "destroy")]

    fake_gtk = _FakeGtk()
    # destroy() of a widget in destruction does nothing, also from the
    # handler of a child; a child that a handler destroyed first is not
    # destroyed again
    outer, inner, leaf = fake_gtk.Box(), fake_gtk.Box(), fake_gtk.Label()
    outer.add(inner)
    inner.add(leaf)
    seen = []
    outer.connect("destroy", lambda widget: (seen.append("outer"), widget.destroy()))
    inner.connect("destroy", lambda widget: (seen.append("inner"), outer.destroy()))
    leaf.connect("destroy", lambda widget: seen.append("leaf"))
    outer.destroy()
    assert seen == ["outer", "inner", "leaf"]
    outer, first, second = fake_gtk.Box(), fake_gtk.Label(), fake_gtk.Label()
    outer.add(first)
    outer.add(second)
    seen = []
    outer.connect("destroy", lambda _widget: (seen.append("outer"), second.destroy()))
    first.connect("destroy", lambda _widget: seen.append("first"))
    second.connect("destroy", lambda _widget: seen.append("second"))
    outer.destroy()
    assert seen == ["outer", "second", "first"]

    # A submenu destroyed on its own leaves its item before its items are
    # destroyed; a menu item destroys its submenu
    item, submenu, subitem = fake_gtk.MenuItem(), fake_gtk.Menu(), fake_gtk.MenuItem()
    submenu.add(subitem)
    item.set_submenu(submenu)
    assert submenu.get_attach_widget() is item
    seen = []
    submenu.connect("destroy", lambda _widget: seen.append(("menu", item.get_submenu())))
    subitem.connect("destroy", lambda _widget: seen.append(("item", item.get_submenu())))
    submenu.destroy()
    assert seen == [("menu", submenu), ("item", None)]
    assert (item.get_submenu(), submenu.get_attach_widget()) == (None, None)
    item2, submenu2 = fake_gtk.MenuItem(), fake_gtk.Menu()
    item2.set_submenu(submenu2)
    seen = []
    item2.connect("destroy", lambda _widget: seen.append(("item", item2.get_submenu())))
    submenu2.connect("destroy", lambda _widget: seen.append(("menu", item2.get_submenu())))
    item2.destroy()
    assert seen == [("item", submenu2), ("menu", submenu2)]
    assert item2.get_submenu() is None
    # set_submenu() moves the attachment; GTK only warns about a menu that
    # is attached to another item and keeps it there, the stand-in refuses
    menu3, other_item = fake_gtk.Menu(), fake_gtk.MenuItem()
    item.set_submenu(menu3)
    item.set_submenu(None)
    assert (item.get_submenu(), menu3.get_attach_widget()) == (None, None)
    item.set_submenu(menu3)
    with pytest.raises(AssertionError):
        other_item.set_submenu(menu3)
    assert (menu3.get_attach_widget(), other_item.get_submenu()) == (item, None)
    # GTK puts a menu in a popup window of its own, which the stand-in does
    # not model
    with pytest.raises(NotImplementedError):
        menu3.get_parent()

    # A page destroyed on its own: GTK switches to another page first,
    # which the stand-in does not model
    pages = fake_gtk.Notebook()
    page = fake_gtk.Box(visible=True)
    pages.add(page)
    with pytest.raises(NotImplementedError):
        page.destroy()

    # "page-removed" gives the number that the page has when it leaves: a
    # "destroy" handler of the notebook that destroys the last page first,
    # or one of the first page that destroys the last one (GTK 3.24.52
    # under Xvfb)
    def removed(holder_index):
        notebook = fake_gtk.Notebook()
        pages = [fake_gtk.Box(visible=True) for _index in range(3)]
        for page in pages:
            notebook.add(page)
        names = {page: "p%d" % index for index, page in enumerate(pages)}
        seen = []
        notebook.connect(
            "page-removed", lambda _notebook, page, num: seen.append((names[page], num))
        )
        holder = notebook if holder_index is None else pages[holder_index]
        holder.connect("destroy", lambda _widget: pages[2].destroy())
        notebook.destroy()
        return seen

    assert removed(None) == [("p2", 2), ("p0", 0), ("p1", 0)]
    assert removed(0) == [("p0", 0), ("p2", 1), ("p1", 0)]

    # Radio buttons (GTK 3.24.52 under Xvfb): the destroyed button leaves
    # its group after its handlers, a member left alone gets
    # "group-changed" first, and nobody turns active
    radios = {key: fake_gtk.RadioButton() for key in "abc"}
    radios["b"].join_group(radios["a"])
    radios["c"].join_group(radios["a"])
    radios["b"].set_active(True)
    names = {radio: key for key, radio in radios.items()}

    def group(key):
        return [names[radio] for radio in radios[key].get_group()]

    log = _SignalLog()
    for key, radio in radios.items():
        log.watch(radio, "destroy", key, functools.partial(group, key))
        log.watch(radio, "group-changed", key, functools.partial(group, key))
        log.watch(radio, "toggled", key)
    radios["b"].destroy()
    assert log.take() == [("b", "destroy", ["c", "b", "a"]), ("b", "group-changed", [])]
    assert (group("a"), group("b"), group("c")) == (["c", "a"], [], ["c", "a"])
    assert [radio.get_active() for radio in radios.values()] == [False, True, False]
    radios["c"].destroy()
    assert log.take() == [
        ("c", "destroy", ["c", "a"]),
        ("a", "group-changed", ["a"]),
        ("c", "group-changed", []),
    ]
    radios["a"].destroy()
    assert log.take() == [("a", "destroy", ["a"])]
    assert group("a") == []
    # A radio button leaves its group before what is in it is destroyed
    box, first, label = fake_gtk.Box(), fake_gtk.RadioButton(), fake_gtk.Label()
    second = fake_gtk.RadioButton.new_from_widget(first)
    first.add(label)
    box.add(first)
    box.add(second)
    for widget, key in ((first, "r1"), (second, "r2"), (label, "r1-label")):
        log.watch(widget, "destroy", key)
    for widget, key in ((first, "r1"), (second, "r2")):
        log.watch(widget, "group-changed", key)
    box.destroy()
    assert log.take() == [
        ("r1", "destroy"),
        ("r2", "group-changed"),
        ("r1", "group-changed"),
        ("r1-label", "destroy"),
        ("r2", "destroy"),
    ]
    # A destroyed button has no group: join_group() gives the source a new
    # one first, and clicking turns an inactive one active
    lone, joining = fake_gtk.RadioButton(), fake_gtk.RadioButton()
    lone.destroy()
    joining.join_group(lone)
    assert joining.get_group() == [joining, lone]
    assert (lone.get_active(), joining.get_active()) == (True, False)
    third, fourth = fake_gtk.RadioButton(), fake_gtk.RadioButton()
    fourth.join_group(third)
    fourth.set_active(True)
    fourth.destroy()
    fourth.clicked()
    assert (fourth.get_active(), fourth.get_group()) == (True, [])
    third.destroy()
    assert not third.get_active()
    third.clicked()
    assert third.get_active()

    # What the dispose of a class drops before "destroy": a combo box its
    # model, an entry its buffer; a spin button shows "" until its value
    # changes, which the stand-in does not model
    combo = fake_gtk.ComboBoxText()
    combo.append("a", "A")
    combo.append("b", "B")
    combo.set_active(1)
    entry = fake_gtk.Entry()
    entry.set_max_length(5)
    entry.set_text("abc")
    spin = fake_gtk.SpinButton.new_with_range(0, 10, 0.5)
    spin.set_value(4)
    log = _SignalLog()
    log.watch(combo, "destroy", "combo", lambda: (combo.get_active(), combo.get_active_text()))
    log.watch(combo, "changed", "combo")
    log.watch(entry, "destroy", "entry", lambda: (entry.get_text(), entry.get_max_length()))
    log.watch(entry, "changed", "entry")
    log.watch(spin, "destroy", "spin", lambda: (spin.get_value(), spin.get_digits()))
    log.watch(spin, "value-changed", "spin")
    for widget in (combo, entry, spin):
        widget.destroy()
    assert log.take() == [
        ("combo", "destroy", (-1, None)),
        ("entry", "destroy", ("", 0)),
        ("spin", "destroy", (4.0, 1)),
    ]
    combo.set_active(-1)
    for call in (
        combo.get_active_id,
        functools.partial(combo.set_active, 0),
        functools.partial(combo.append_text, "C"),
        combo.remove_all,
        spin.get_text,
    ):
        with pytest.raises(NotImplementedError):
            call()
    # A handler connected after the destroy runs
    log.watch(entry, "changed", "entry", entry.get_text)
    entry.set_text("x")
    assert log.take() == [("entry", "changed", "x")]
    spin.get_adjustment().set_value(7)
    assert spin.get_value() == 7.0
    assert log.take() == []

    # The rest of the modelled state stays; get_accessible() gives a new
    # Atk.Object, and a row loses its header when it leaves its list
    label = fake_gtk.Label(label="x")
    accessible = label.get_accessible()
    accessible.set_name("named")
    spinner, expander, toggle = fake_gtk.Spinner(), fake_gtk.Expander(), fake_gtk.ToggleButton()
    spinner.start()
    expander.set_expanded(True)
    toggle.set_active(True)
    toggle.set_sensitive(False)
    for widget in (label, spinner, expander, toggle):
        widget.destroy()
    assert label.get_accessible() is not accessible
    assert _last(accessible, "set_name") == ("named",)
    assert label.get_text() == "x"
    assert spinner.get_property("active")
    assert expander.get_expanded()
    assert toggle.get_active()
    assert not toggle.get_sensitive()
    rows_box = fake_gtk.ListBox()
    rows = [fake_gtk.ListBoxRow() for _index in range(3)]
    for row in rows:
        rows_box.add(row)
        row.set_header(fake_gtk.Label())
    rows_box.remove(rows[0])
    rows[1].destroy()
    rows_box.destroy()
    assert [row.get_header() for row in rows] == [None, None, None]


def test_bluevm_ui_stand_in_idle():
    """
    The stand-in main loop runs an idle callback again while it returns a
    true value, like GLib
    """
    ui = _FakeGObjectUI(None, None)
    returns = [True, True, False]
    ui.idle_add(returns.pop, 0)
    _run_idle(ui)
    assert len(ui._idles) == 1
    _run_idle(ui)
    assert len(ui._idles) == 1
    _run_idle(ui)
    assert not ui._idles
    assert not returns


def test_bluevm_ui_import_ui_modules(monkeypatch, tmp_path):
    """
    import_ui_modules() imports while the environment has no display, and
    restores the environment afterwards. GTK in this process has no
    display, whatever DISPLAY and WAYLAND_DISPLAY say.
    """
    assert gtkstub.no_display_environ(
        {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "GDK_BACKEND": "wayland", "HOME": "/h"}
    ) == {"GDK_BACKEND": "x11", "NO_AT_BRIDGE": "1", "HOME": "/h"}

    (tmp_path / "bluevm_env_probe.py").write_text(
        "import os\nENVIRON = dict(os.environ)\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-99")
    monkeypatch.delenv("GDK_BACKEND", raising=False)
    monkeypatch.setenv("NO_AT_BRIDGE", "0")
    try:
        (probe,) = gtkstub.import_ui_modules("bluevm_env_probe")
    finally:
        sys.modules.pop("bluevm_env_probe", None)
    # While the module was imported
    assert "DISPLAY" not in probe.ENVIRON
    assert "WAYLAND_DISPLAY" not in probe.ENVIRON
    assert probe.ENVIRON["GDK_BACKEND"] == "x11"
    assert probe.ENVIRON["NO_AT_BRIDGE"] == "1"
    # Afterwards
    assert os.environ["DISPLAY"] == ":99"
    assert os.environ["WAYLAND_DISPLAY"] == "wayland-99"
    assert "GDK_BACKEND" not in os.environ
    assert os.environ["NO_AT_BRIDGE"] == "0"
    assert Gdk.Display.get_default() is None


class _Floaty:
    """A number that converts to float only"""

    def __float__(self):
        return 1.5


class _Inty:
    """A number that converts to int, through __index__ only"""

    def __index__(self):
        return 3


# GI argument values: numbers of each kind and size, characters, strings,
# bytes and other objects
_GI_VALUES = (
    0,
    1,
    True,
    -100,
    200,
    2**15,
    2**31,
    2**40,
    2**63,
    2**64,
    -(2**63) - 1,
    2**1024,
    6.7,
    -0.5,
    1e39,
    1e300,
    -1e300,
    float("inf"),
    float("-inf"),
    float("nan"),
    1j,
    Decimal("1.5"),
    Fraction(1, 2),
    _Floaty(),
    _Inty(),
    "1",
    "a",
    "\u00e9",
    "\u20ac",
    "ab",
    "",
    b"1",
    b"ab",
    b"",
    b"\xff",
    b"\x80",
    bytearray(b"1"),
    None,
    object(),
)


def test_bluevm_ui_stand_in_numbers():
    """
    _check_argument() raises what PyGObject raises for numbers, characters
    and strings, with the same messages: compared with real GI calls that
    need no display, the setters of GObject.Value and the constructors of
    GLib.Variant, for every integer type, gfloat, gdouble, gboolean and
    utf8. A gfloat takes infinities and NaN, only a finite number out of
    its range overflows (UI-TESTS-3).
    """
    calls = []
    for name, gtype in (
        ("set_schar", GObject.TYPE_CHAR),
        ("set_uchar", GObject.TYPE_UCHAR),
        ("set_int", GObject.TYPE_INT),
        ("set_uint", GObject.TYPE_UINT),
        ("set_int64", GObject.TYPE_INT64),
        ("set_uint64", GObject.TYPE_UINT64),
        ("set_float", GObject.TYPE_FLOAT),
        ("set_double", GObject.TYPE_DOUBLE),
        ("set_boolean", GObject.TYPE_BOOLEAN),
        ("set_string", GObject.TYPE_STRING),
    ):
        # The value is argument 1, after the GValue
        calls.append((getattr(GObject.Value, name), 1, getattr(GObject.Value(gtype), name)))
    for name in (
        "new_byte",
        "new_int16",
        "new_uint16",
        "new_int32",
        "new_uint32",
        "new_int64",
        "new_uint64",
        "new_double",
        "new_boolean",
        "new_string",
    ):
        function = getattr(GLib.Variant, name)
        calls.append((function, 0, function))
    tags = set()
    for real, index, call in calls:
        (arg,) = getattr(real, "__func__", real).get_arguments()
        tags.add(arg.get_type_info().get_tag_as_string())
        for value in _GI_VALUES:
            expected = _outcome(call, value)
            assert _outcome(_check_argument, arg, index, value) == expected, (real, value)
    assert set(_INT_RANGES) | {"gfloat", "gdouble", "gboolean", "utf8"} <= tags

    # An object argument: the real Gtk.TextBuffer.new(table) takes a
    # Gtk.TextTagTable or None. The stand-ins take a stand-in of the class
    # and name a stand-in of another class like a real object of it.
    (arg,) = Gtk.TextBuffer.new.get_arguments()
    for value in _GI_VALUES + (Gtk.Adjustment(), _FakeObject):
        expected = _outcome(Gtk.TextBuffer.new, value)
        assert _outcome(_check_argument, arg, 0, value) == expected, value
    _check_argument(arg, 0, _FakeObject(Gtk.TextTagTable))
    expected = _outcome(Gtk.TextBuffer.new, Gtk.Adjustment())
    assert _outcome(_check_argument, arg, 0, _FakeObject(Gtk.Adjustment)) == expected
    assert expected[1].endswith("but got gi.overrides.Gtk.Adjustment")

    # The same on a stand-in: Gtk.Label.set_xalign() takes a gfloat
    label = _FakeGtk().Label()
    for value in (float("inf"), float("-inf"), float("nan"), 0.5, 3.4e38):
        label.set_xalign(value)
    with pytest.raises(OverflowError, match="^1e[+]39 not in range "):
        label.set_xalign(1e39)
    assert _count(label, "set_xalign") == 5


def test_bluevm_ui_stand_in_properties():
    """
    _property_value() keeps what GObject keeps, compared with real objects
    that need no display. GObject only warns about a number out of the
    range of a property or NaN, and keeps the old value: _property_value()
    raises ValueError for them. What PyGObject refuses, _property_value()
    refuses with the same exception and message; an enum takes a member, a
    number that int() turns into a member, or a nick, C name or Python name
    in any case.
    """
    wrap = Gtk.WrapMode
    for cls, name, value, expected in (
        (Gtk.EntryBuffer, "max-length", 3, 3),
        (Gtk.EntryBuffer, "max-length", 65535, 65535),
        (Gtk.EntryBuffer, "max-length", 2.9, 2),
        (Gtk.EntryBuffer, "max-length", True, 1),
        (Gtk.EntryBuffer, "max-length", 70000, ValueError),
        (Gtk.EntryBuffer, "max-length", -1, ValueError),
        (Gtk.EntryBuffer, "max-length", "3", TypeError),
        (Gtk.EntryBuffer, "max-length", None, TypeError),
        (Gtk.EntryBuffer, "text", "abc", "abc"),
        (Gtk.EntryBuffer, "text", 3, TypeError),
        (Gtk.Adjustment, "lower", -5, -5.0),
        (Gtk.Adjustment, "upper", 1e300, 1e300),
        (Gtk.Adjustment, "page-size", -5, -5.0),
        (Gtk.Adjustment, "lower", float("nan"), ValueError),
        (Gtk.Adjustment, "upper", float("inf"), ValueError),
        (Gtk.Adjustment, "lower", "1", TypeError),
        (Gtk.Adjustment, "lower", None, TypeError),
        (Gtk.TextTag, "wrap-mode", wrap.WORD, wrap.WORD),
        (Gtk.TextTag, "wrap-mode", 3, wrap.WORD_CHAR),
        (Gtk.TextTag, "wrap-mode", True, wrap.CHAR),
        (Gtk.TextTag, "wrap-mode", 1.0, wrap.CHAR),
        (Gtk.TextTag, "wrap-mode", 3.5, wrap.WORD_CHAR),
        (Gtk.TextTag, "wrap-mode", -0.0, wrap.NONE),
        (Gtk.TextTag, "wrap-mode", Decimal("2"), wrap.WORD),
        (Gtk.TextTag, "wrap-mode", Fraction(4, 2), wrap.WORD),
        (Gtk.TextTag, "wrap-mode", _Inty(), wrap.WORD_CHAR),
        (Gtk.TextTag, "wrap-mode", Gtk.Justification.CENTER, wrap.WORD),
        (Gtk.TextTag, "wrap-mode", "char", wrap.CHAR),
        (Gtk.TextTag, "wrap-mode", "WORD", wrap.WORD),
        (Gtk.TextTag, "wrap-mode", "Word-Char", wrap.WORD_CHAR),
        (Gtk.TextTag, "wrap-mode", "word_char", wrap.WORD_CHAR),
        (Gtk.TextTag, "wrap-mode", "GTK_WRAP_WORD", wrap.WORD),
        (Gtk.TextTag, "wrap-mode", "gtk_wrap_none", wrap.NONE),
        (Gtk.TextTag, "wrap-mode", 9, TypeError),
        (Gtk.TextTag, "wrap-mode", -1, TypeError),
        (Gtk.TextTag, "wrap-mode", 9.5, TypeError),
        (Gtk.TextTag, "wrap-mode", 2**31, OverflowError),
        (Gtk.TextTag, "wrap-mode", -(2**40), OverflowError),
        (Gtk.TextTag, "wrap-mode", float("nan"), TypeError),
        (Gtk.TextTag, "wrap-mode", float("inf"), TypeError),
        (Gtk.TextTag, "wrap-mode", 1j, TypeError),
        (Gtk.TextTag, "wrap-mode", _Floaty(), TypeError),
        (Gtk.TextTag, "wrap-mode", "bogus", TypeError),
        (Gtk.TextTag, "wrap-mode", "word ", TypeError),
        (Gtk.TextTag, "wrap-mode", "2", TypeError),
        (Gtk.TextTag, "wrap-mode", "", TypeError),
        (Gtk.TextTag, "wrap-mode", b"word", TypeError),
        (Gtk.TextTag, "wrap-mode", None, TypeError),
        (Gtk.TextTag, "editable", "yes", True),
        (Gtk.TextTag, "editable", 0, False),
        (Gtk.TextTag, "left-margin", 7, 7),
        (Gtk.TextTag, "left-margin", -1, ValueError),
        (Gtk.TextTag, "left-margin", b"7", TypeError),
        (Gtk.TextTag, "family", "Monospace", "Monospace"),
        (Gtk.TextTag, "family", None, None),
        (Gtk.TextTag, "family", b"Monospace", TypeError),
        (Gtk.TextTag, "family", Decimal("1"), TypeError),
        (Gtk.CellRendererSpin, "adjustment", None, None),
        (Gtk.CellRendererSpin, "adjustment", Gtk.TextTagTable(), TypeError),
        (Gtk.CellRendererSpin, "adjustment", 3, TypeError),
        (Gtk.CellRendererSpin, "adjustment", "x", TypeError),
        (Gtk.CellRendererCombo, "model", Gtk.Adjustment(), TypeError),
        (Gtk.CellRendererCombo, "model", object(), TypeError),
    ):
        real = cls()
        spec = _property_specs(cls)[name]
        old = real.get_property(name)
        outcome = _outcome(real.set_property, name, value)
        if expected in (TypeError, OverflowError):
            assert outcome[0] is expected, (name, value, outcome)
            assert _outcome(_property_value, spec, value) == outcome, (name, value)
        elif expected is ValueError:
            # GObject warns and keeps the old value
            assert outcome == "ok", (name, value, outcome)
            assert real.get_property(name) == old, (name, value)
            with pytest.raises(ValueError, match="invalid or out of range"):
                _property_value(spec, value)
        else:
            assert outcome == "ok", (name, value, outcome)
            assert real.get_property(name) == expected, (name, value)
            assert _property_value(spec, value) == expected, (name, value)

    # A stand-in goes where an object of its class goes, and is refused
    # like one, with the same message, where it does not
    for cls, name, real_value, fake in (
        (Gtk.CellRendererSpin, "adjustment", Gtk.Adjustment(), _FakeObject(Gtk.Adjustment)),
        (Gtk.CellRendererSpin, "adjustment", Gtk.TextTagTable(), _FakeObject(Gtk.TextTagTable)),
        (Gtk.CellRendererCombo, "model", Gtk.ListStore(str), _FakeObject(Gtk.ListStore)),
        (Gtk.CellRendererCombo, "model", Gtk.Adjustment(), _FakeObject(Gtk.Adjustment)),
        (Gtk.EntryBuffer, "max-length", Gtk.Adjustment(), _FakeObject(Gtk.Adjustment)),
        (Gtk.TextTag, "family", Gtk.Adjustment(), _FakeObject(Gtk.Adjustment)),
        (Gtk.TextTag, "wrap-mode", Gtk.Adjustment(), _FakeObject(Gtk.Adjustment)),
    ):
        spec = _property_specs(cls)[name]
        expected = _outcome(cls().set_property, name, real_value)
        assert _outcome(_property_value, spec, fake) == expected, (cls, name, fake)
        if expected == "ok":
            assert _property_value(spec, fake) is fake
    # GObject takes any value as a boolean: a stand-in has no stand-in truth
    with pytest.raises(NotImplementedError):
        _property_value(_property_specs(Gtk.TextTag)["editable"], _FakeObject(Gtk.Adjustment))

    # The modelled properties can be read, with the defaults of the real
    # ones; the others raise NotImplementedError
    assert set(_modelled_properties(Gtk.Box)) == {"visible", "sensitive", "no-show-all"}
    assert "active" in _modelled_properties(Gtk.Spinner)
    assert "max-length" not in _modelled_properties(Gtk.SpinButton)
    for cls in (Gtk.Entry, Gtk.SpinButton, Gtk.Label, Gtk.ComboBoxText, Gtk.Expander):
        widget = _FakeObject(cls)
        for name in _modelled_properties(cls):
            spec = _property_specs(cls)[name]
            value = widget.get_property(name)
            if not isinstance(value, _FakeObject):
                assert value == spec.get_default_value(), (cls.__name__, name)
        with pytest.raises(NotImplementedError):
            widget.get_property("width-request")
    # A property that GTK changes in a way that the stand-ins do not model
    with pytest.raises(NotImplementedError):
        _FakeObject(Gtk.Entry, buffer=_FakeObject(Gtk.EntryBuffer))
    with pytest.raises(NotImplementedError):
        _FakeObject(Gtk.SpinButton).set_max_length(3)
    with pytest.raises(NotImplementedError):
        _FakeObject(Gtk.ComboBoxText, has_entry=True)
    assert not _FakeObject(Gtk.ComboBoxText, has_entry=False).get_has_entry()
    # None: gtk_entry_set_text() refuses it with a critical warning, here a
    # ValueError; gtk_label_set_label() takes it as ""
    entry = _FakeObject(Gtk.Entry, text="x")
    with pytest.raises(ValueError):
        entry.props.text = None
    assert entry.get_text() == "x"
    label = _FakeObject(Gtk.Label, label="x")
    label.props.label = None
    assert label.get_label() == ""


def test_bluevm_ui_stand_in_builder_values(tmp_path):
    """
    FakeBuilder and _ui_value() read the values of a .ui file like
    Gtk.Builder, compared with the real Gtk.Builder on objects that need no
    display: booleans, integers, floating point numbers, enums and strings,
    the properties of an object in the order of the file, and an object
    reference to an object of a later element
    """
    for cls, name, text in (
        (Gtk.TextTag, "wrap-mode", "word"),
        (Gtk.TextTag, "wrap-mode", "GTK_WRAP_CHAR"),
        (Gtk.TextTag, "wrap-mode", "3"),
        (Gtk.TextTag, "editable", "yes"),
        (Gtk.TextTag, "editable", "False"),
        (Gtk.TextTag, "editable", "t"),
        (Gtk.TextTag, "editable", "0"),
        (Gtk.TextTag, "left-margin", "12"),
        (Gtk.TextTag, "left-margin", "+7"),
        (Gtk.TextTag, "rise", "-3"),
        (Gtk.TextTag, "rise", "0"),
        (Gtk.TextTag, "scale", "1.5"),
        (Gtk.TextTag, "scale", "2"),
        (Gtk.TextTag, "scale", "1e2"),
        (Gtk.TextTag, "family", "Monospace"),
        (Gtk.Adjustment, "lower", "-.5"),
        (Gtk.Adjustment, "lower", "+3.25"),
        (Gtk.Adjustment, "lower", "-2E-1"),
        (Gtk.Adjustment, "lower", "7."),
    ):
        real = Gtk.Builder()
        real.add_from_string(
            '<interface><object class="Gtk%s" id="obj"><property name="%s">%s</property>'
            "</object></interface>" % (cls.__name__, name, text)
        )
        spec = _property_specs(cls)[name]
        expected = real.get_object("obj").get_property(name)
        assert gtkstub.ui_value(spec, text) == expected, (name, text)
    # Gtk.Builder of GTK 3.24 only warns about a text that it cannot parse
    # or a value that the property refuses, and keeps the default (None
    # below): the stand-ins refuse such a text (ValueError). They do not
    # read the numbers that Gtk.Builder reads in its own way
    # (NotImplementedError): hexadecimal, octal, trailing text, whitespace,
    # infinities and NaN.
    for name, text, real_value, error in (
        ("wrap-mode", "bogus", None, ValueError),
        ("wrap-mode", "9", None, ValueError),
        ("editable", "maybe", None, ValueError),
        ("editable", "", None, ValueError),
        ("editable", "Yes ", None, ValueError),
        ("left-margin", "x", None, NotImplementedError),
        ("left-margin", "12abc", 12, NotImplementedError),
        ("left-margin", " 12", 12, NotImplementedError),
        ("left-margin", "0x10", 16, NotImplementedError),
        ("left-margin", "010", 8, NotImplementedError),
        ("scale", "1.5x", 1.5, NotImplementedError),
        ("scale", " 2", 2.0, NotImplementedError),
        ("scale", "inf", None, NotImplementedError),
        ("scale", "nan", None, NotImplementedError),
    ):
        real = Gtk.Builder()
        real.add_from_string(
            '<interface><object class="GtkTextTag" id="tag"><property name="%s">%s</property>'
            "</object></interface>" % (name, text)
        )
        spec = _property_specs(Gtk.TextTag)[name]
        if real_value is None:
            real_value = spec.get_default_value()
        assert real.get_object("tag").get_property(name) == real_value, (name, text)
        with pytest.raises(error):
            gtkstub.ui_value(spec, text)
    # Gtk.Builder refuses an unknown property or signal, and so does
    # FakeBuilder (with the TypeError of PyGObject)
    for element in ('<property name="bogus">1</property>', '<signal name="bogus" handler="h"/>'):
        content = '<object class="GtkTextTag" id="tag">%s</object>' % element
        with pytest.raises(GLib.Error):
            Gtk.Builder().add_from_string("<interface>%s</interface>" % content)
        with pytest.raises(TypeError):
            _FakeBuilder(_write_ui(tmp_path, content))

    # The order of the properties, an adjustment that a later element
    # names, and clamping
    content = """
<object class="GtkAdjustment" id="early">
  <property name="value">24</property><property name="upper">256</property>
</object>
<object class="GtkAdjustment" id="late">
  <property name="upper">256</property><property name="lower">1</property>
  <property name="value">24</property><property name="step_increment">1</property>
</object>
<object class="GtkAdjustment" id="clamped">
  <property name="upper">100</property><property name="page-size">10</property>
  <property name="value">500</property>
</object>
<object class="GtkAdjustment" id="floats">
  <property name="upper">1e3</property><property name="value">2.5</property>
  <property name="page_increment">.5</property>
</object>"""
    real = Gtk.Builder()
    real.add_from_string("<interface>%s</interface>" % content)
    fake = _FakeBuilder(_write_ui(tmp_path, content))
    for object_id in ("early", "late", "clamped", "floats"):
        for name in ("value", "lower", "upper", "step-increment", "page-increment", "page-size"):
            expected = real.get_object(object_id).get_property(name)
            assert fake.get_object(object_id).get_property(name) == expected, (object_id, name)


def test_bluevm_ui_stand_in_signals():
    """
    Signals of the stand-ins: only the signals of the real class, emitted
    with their arguments; the class handler runs before the handlers of
    connect() for a RUN_FIRST signal and after them for a RUN_LAST one, and
    an emission runs the handlers that were connected when it started. A
    signal that GTK emits in a modelled call but that the stand-ins never
    emit cannot be connected.
    """
    fake_gtk = _FakeGtk()
    button = fake_gtk.Button()
    notebook = fake_gtk.Notebook()
    # connect() checks the signal and the handler, and returns a handle
    assert isinstance(button.connect("clicked", print), int)
    with pytest.raises(TypeError):
        button.connect("bogus", print)
    with pytest.raises(TypeError):
        button.connect(5, print)
    with pytest.raises(TypeError):
        button.connect("clicked", "print")
    # emit() takes the arguments of the real signal
    with pytest.raises(TypeError):
        _emit(button, "clicked", 1)
    with pytest.raises(TypeError):
        _emit(notebook, "switch-page", fake_gtk.Label())
    with pytest.raises(TypeError):
        _emit(button, "bogus")
    for widget, signal in (
        (button, "notify"),
        (button, "notify::visible"),
        (button, "show"),
        (button, "hide"),
        (button, "map"),
        (button, "parent-set"),
        (fake_gtk.Box(), "add"),
        (fake_gtk.Box(), "remove"),
        (fake_gtk.Entry(), "insert-text"),
        (fake_gtk.Entry(), "delete-text"),
        (fake_gtk.SpinButton(), "changed"),
        (fake_gtk.SpinButton(), "output"),
        (notebook, "page-added"),
        (fake_gtk.Adjustment(), "value-changed"),
    ):
        with pytest.raises(NotImplementedError):
            widget.connect(signal, print)
    # The result of emit() is the one of the last handler
    window = fake_gtk.Window()
    window.connect("delete-event", _handled)
    assert _emit(window, "delete-event", None) is True

    # RUN_FIRST: the handlers see the toggled state
    toggle = fake_gtk.ToggleButton()
    log = _SignalLog()
    log.watch(toggle, "clicked", "t", toggle.get_active)
    toggle.clicked()
    assert log.take() == [("t", "clicked", True)]
    # RUN_LAST: the handlers see the old page and the old state
    first, second = fake_gtk.Label(visible=True), fake_gtk.Label(visible=True)
    notebook.add(first)
    notebook.add(second)
    log.watch(notebook, "switch-page", "nb", notebook.get_current_page)
    notebook.set_current_page(1)
    assert log.take() == [("nb", "switch-page", 0, second, 1)]
    assert notebook.get_current_page() == 1
    expander = fake_gtk.Expander()
    log.watch(expander, "activate", "x", expander.get_expanded)
    _emit(expander, "activate")
    assert log.take() == [("x", "activate", False)]
    assert expander.get_expanded()

    # Like GLib, a handler that a handler connects runs from the next
    # emission on: the same as with a real Gtk.Adjustment, which needs no
    # display
    def late_handlers(obj, signal):
        names = []

        def first(*_args):
            names.append("first")
            if names.count("first") == 1:
                obj.connect(signal, lambda *_args: names.append("late"))

        obj.connect(signal, first)
        emissions = []
        for _index in range(2):
            obj.emit(signal)
            emissions.append(list(names))
            del names[:]
        return emissions

    expected = late_handlers(Gtk.Adjustment(), "value-changed")
    assert expected == [["first"], ["first", "late"]]
    assert late_handlers(fake_gtk.Button(), "clicked") == expected

    # The same rules for the virt-manager stand-ins
    conn = _FakeConn("active")
    with pytest.raises(TypeError):
        conn.connect("bogus", print)
    with pytest.raises(TypeError):
        conn.connect("vm-added", "print")
    with pytest.raises(TypeError):
        conn.emit("vm-added")
    with pytest.raises(TypeError):
        conn.emit("state-changed", None)
    with pytest.raises(ValueError):
        conn.disconnect(12345)
    # The connections of the connection manager: a copy on each read, like
    # the property of vmmConnectionManager
    connmanager = _FakeConnManager({"test:///a": conn})
    assert connmanager.conns == {"test:///a": conn}
    assert connmanager.conns is not _rec(connmanager).conns
    connmanager.conns.clear()
    assert connmanager.conns == {"test:///a": conn}
    # connect_opt_out() of the connection manager: its real signals only
    connmanager = _FakeConnManager({})
    with pytest.raises(TypeError):
        connmanager.connect_opt_out("bogus", print)
    assert not GObject.signal_lookup("bogus", uimenu.vmmConnectionManager)
    # It returns a handle, like the real one
    assert isinstance(connmanager.connect_opt_out("conn-removed", print), int)
    assert GObject.signal_lookup("conn-removed", uimenu.vmmConnectionManager)
    assert _rec(connmanager).handlers == [("conn-removed", print, ())]
    # A handler that returns a true value is disconnected after it ran, like
    # with vmmGObject.connect_opt_out(); it gets its user data
    connmanager = _FakeConnManager({})
    calls = []

    def once(_connmanager, uri, tag):
        calls.append((uri, tag))
        return True

    def always(_connmanager, uri, tag):
        calls.append((uri, tag))

    first = connmanager.connect_opt_out("conn-removed", once, "once")
    assert connmanager.connect_opt_out("conn-removed", always, "always") != first
    connmanager.emit("conn-removed", "test:///a")
    connmanager.emit("conn-removed", "test:///b")
    assert calls == [("test:///a", "once"), ("test:///a", "always"), ("test:///b", "always")]
    assert _rec(connmanager).handlers == [("conn-removed", always, ("always",))]


def _handled(*_args):
    return True


def test_bluevm_ui_stand_in_destroy_in_emission():
    """
    A handler that destroys the emitting widget, or its container, ends the
    emission like in GLib: destroy() disconnects every handler of the
    widget, and a handler that is disconnected while an emission runs does
    not run in it (GTK 3.24.52 under Xvfb, and live against a real
    Gtk.Adjustment, whose run_dispose() needs no display). Only a handler
    connected since then runs on the next emission.
    """
    fake_gtk = _FakeGtk()

    def disposed(obj, signal, dispose, run):
        ran = []
        obj.connect(signal, lambda *_args: (ran.append("first"), dispose()))
        obj.connect(signal, lambda *_args: ran.append("second"))
        run()
        ran.append("|")
        run()
        obj.connect(signal, lambda *_args: ran.append("new"))
        run()
        return ran

    adjustment = Gtk.Adjustment()
    expected = disposed(
        adjustment,
        "value-changed",
        adjustment.run_dispose,
        functools.partial(adjustment.emit, "value-changed"),
    )
    assert expected == ["first", "|", "new"]
    button = fake_gtk.Button()
    assert disposed(button, "clicked", button.destroy, button.clicked) == expected
    # The handler destroys the box of its button, or a toggle button
    # destroys itself in "toggled" (GTK 3.24.52 under Xvfb)
    box, button = fake_gtk.Box(), fake_gtk.Button()
    box.add(button)
    assert disposed(button, "clicked", box.destroy, button.clicked) == expected
    toggle = fake_gtk.ToggleButton()

    def switch():
        toggle.set_active(not toggle.get_active())

    assert disposed(toggle, "toggled", toggle.destroy, switch) == expected
    # The handlers of another widget that the handler destroyed are gone too
    box, first, second = fake_gtk.Box(), fake_gtk.Button(), fake_gtk.Button()
    box.add(first)
    box.add(second)
    ran = []
    first.connect("clicked", lambda _button: (ran.append("b1"), box.destroy()))
    first.connect("clicked", lambda _button: ran.append("b1-second"))
    second.connect("clicked", lambda _button: ran.append("b2"))
    first.clicked()
    second.clicked()
    assert ran == ["b1"]
    # destroy() from a "destroy" handler does nothing: the later "destroy"
    # handlers still run, and the handlers go after the emission
    ran = []
    button = fake_gtk.Button()
    button.connect("destroy", lambda widget: (ran.append("first"), widget.destroy()))
    button.connect("destroy", lambda _widget: ran.append("second"))
    button.destroy()
    assert ran == ["first", "second"]
    button.destroy()
    assert ran == ["first", "second"]


def test_bluevm_ui_stand_in_toggles(tmp_path):
    """
    Toggle and check buttons like GTK 3.24 (recorded under Xvfb):
    set_active() emits "clicked" only when the state changes, the class
    handler of "clicked" toggles the state and emits "toggled" before the
    handlers of "clicked" run, clicked() toggles too and toggled() only
    emits "toggled"
    """
    fake_gtk = _FakeGtk()
    for name in ("ToggleButton", "CheckButton"):
        button = getattr(fake_gtk, name)(label="c")
        log = _SignalLog()
        log.watch(button, "toggled", "c", button.get_active)
        log.watch(button, "clicked", "c", button.get_active)
        assert button.get_active() is False
        button.set_active(True)
        assert log.take() == [("c", "toggled", True), ("c", "clicked", True)]
        button.set_active(True)
        assert log.take() == []
        button.set_active(0)
        assert log.take() == [("c", "toggled", False), ("c", "clicked", False)]
        button.set_active(5)
        assert log.take() == [("c", "toggled", True), ("c", "clicked", True)]
        _emit(button, "clicked")
        assert log.take() == [("c", "toggled", False), ("c", "clicked", False)]
        button.clicked()
        assert log.take() == [("c", "toggled", True), ("c", "clicked", True)]
        button.toggled()
        assert log.take() == [("c", "toggled", True)]
        button.props.active = True
        assert log.take() == []
        assert button.get_active() is True
    assert fake_gtk.ToggleButton(active=True).get_active()
    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            '<object class="GtkCheckButton" id="c">'
            '<property name="active">True</property></object>'
            '<object class="GtkToggleButton" id="t">'
            '<property name="active">yes</property></object>',
        )
    )
    assert builder.get_object("c").get_active()
    assert builder.get_object("t").get_active()


def test_bluevm_ui_stand_in_radios(tmp_path):
    """
    Radio buttons like GTK 3.24 (recorded under Xvfb): a new button is
    active in a group of its own; clicking an inactive one activates it and
    clicks the active one of its group, and the only active button of a
    group stays active; joining a group emits "group-changed" and
    deactivates the button; Gtk.Builder sets the properties in the order of
    the file
    """
    fake_gtk = _FakeGtk()
    log = _SignalLog()
    r1 = fake_gtk.RadioButton(label="r1")
    assert r1.get_active() is True
    r2 = fake_gtk.RadioButton.new_with_label_from_widget(r1, "r2")

    def pair():
        return r1.get_active(), r2.get_active()

    assert pair() == (True, False)
    for button, name in ((r1, "r1"), (r2, "r2")):
        log.watch(button, "toggled", name, pair)
        log.watch(button, "clicked", name, pair)
    r2.set_active(True)
    assert log.take() == [
        ("r1", "toggled", (False, True)),
        ("r1", "clicked", (False, True)),
        ("r2", "toggled", (False, True)),
        ("r2", "clicked", (False, True)),
    ]
    # The only active button of its group stays active
    r2.set_active(False)
    assert log.take() == [("r2", "clicked", (False, True))]
    r2.set_active(True)
    assert log.take() == []
    _emit(r1, "clicked")
    assert log.take() == [
        ("r2", "toggled", (True, False)),
        ("r2", "clicked", (True, False)),
        ("r1", "toggled", (True, False)),
        ("r1", "clicked", (True, False)),
    ]
    _emit(r1, "clicked")
    assert log.take() == [("r1", "clicked", (True, False))]
    r3 = fake_gtk.RadioButton(group=r1, label="r3")

    def triple():
        return r1.get_active(), r2.get_active(), r3.get_active()

    assert triple() == (True, False, False)
    assert log.take() == []
    log.watch(r3, "toggled", "r3", triple)
    log.watch(r1, "group-changed", "r1")
    log.watch(r3, "group-changed", "r3")
    r3.set_active(True)
    assert log.take() == [
        ("r1", "toggled", (False, False)),
        ("r1", "clicked", (False, False)),
        ("r3", "toggled", (False, False, True)),
    ]
    r3.join_group(None)
    assert log.take() == [("r3", "group-changed")]
    assert triple() == (False, False, True)
    assert (len(r1.get_group()), len(r3.get_group())) == (2, 1)
    r3.join_group(r1)
    assert log.take() == [("r3", "group-changed")]
    assert triple() == (False, False, True)
    assert r1.get_group() == [r3, r2, r1]
    r4 = fake_gtk.RadioButton.new_from_widget(None)
    r5 = fake_gtk.RadioButton.new_with_mnemonic_from_widget(r4, "_r5")
    assert (r4.get_active(), r5.get_active()) == (True, False)
    assert fake_gtk.RadioButton.new(None).get_active()
    # A list as the group crashes PyGObject: the stand-ins refuse it
    with pytest.raises(RuntimeError):
        fake_gtk.RadioButton.new_with_label([r4], "r6")
    with pytest.raises(RuntimeError):
        r5.set_group([r4])
    r5.set_group(None)
    assert (r4.get_group(), r5.get_group()) == ([r4], [r5])

    # Joining and leaving groups, with every signal watched
    log = _SignalLog()
    r1 = fake_gtk.RadioButton(label="r1")
    r2 = fake_gtk.RadioButton.new_from_widget(r1)
    assert r1.get_group() == r2.get_group() == [r2, r1]
    r3 = fake_gtk.RadioButton(label="r3")
    for button, name in ((r1, "r1"), (r2, "r2"), (r3, "r3")):
        log.watch(button, "toggled", name, triple)
        log.watch(button, "clicked", name, triple)
        log.watch(button, "group-changed", name)
    r3.join_group(r1)
    assert log.take() == [
        ("r3", "group-changed"),
        ("r3", "toggled", (True, False, False)),
        ("r3", "clicked", (True, False, False)),
    ]
    assert r1.get_group() == [r3, r2, r1]
    r3.join_group(None)
    assert log.take() == [
        ("r3", "group-changed"),
        ("r3", "toggled", (True, False, True)),
        ("r3", "clicked", (True, False, True)),
    ]
    r1.join_group(None)
    assert log.take() == [("r1", "group-changed"), ("r2", "group-changed")]
    assert (len(r1.get_group()), len(r2.get_group())) == (1, 1)
    assert triple() == (True, False, True)
    r1.join_group(r2)
    assert log.take() == [
        ("r1", "group-changed"),
        ("r2", "group-changed"),
        ("r1", "clicked", (True, False, True)),
    ]
    assert triple() == (True, False, True)

    # A .ui file: the properties in the order of the file, and a group
    # that names a later radio button at the end
    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            """
<object class="GtkBox" id="box">
  <child><object class="GtkRadioButton" id="a"><property name="label">a</property></object></child>
  <child><object class="GtkRadioButton" id="b"><property name="label">b</property>
    <property name="group">a</property></object></child>
  <child><object class="GtkRadioButton" id="c"><property name="label">c</property>
    <property name="active">True</property><property name="group">a</property></object></child>
  <child><object class="GtkRadioButton" id="d"><property name="label">d</property>
    <property name="group">a</property><property name="active">True</property></object></child>
  <child><object class="GtkRadioButton" id="e"><property name="label">e</property>
    <property name="group">f</property></object></child>
  <child><object class="GtkRadioButton" id="f"><property name="label">f</property>
    <property name="active">False</property></object></child>
</object>""",
        )
    )
    assert {name: builder.get_object(name).get_active() for name in "abcdef"} == {
        "a": False,
        "b": False,
        "c": False,
        "d": True,
        "e": False,
        "f": True,
    }
    assert len(builder.get_object("a").get_group()) == 4
    assert len(builder.get_object("e").get_group()) == 2
    # An object id that the file lacks
    with pytest.raises(ValueError, match="Invalid object ID"):
        _FakeBuilder(
            _write_ui(
                tmp_path,
                '<object class="GtkRadioButton" id="a"><property name="group">z</property>'
                "</object>",
            )
        )


def test_bluevm_ui_stand_in_entry(tmp_path):
    """
    Entries like GTK 3.24: set_text() emits "changed" once, and nothing for
    the same text; the maximum length cuts the text, like the real
    Gtk.EntryBuffer that keeps the text of an entry
    """
    fake_gtk = _FakeGtk()
    entry = fake_gtk.Entry()
    log = _SignalLog()
    log.watch(entry, "changed", "e", entry.get_text)
    entry.set_text("abc")
    assert log.take() == [("e", "changed", "abc")]
    entry.set_text("abc")
    assert log.take() == []
    entry.set_text("")
    assert log.take() == [("e", "changed", "")]
    entry.props.text = "p"
    assert log.take() == [("e", "changed", "p")]
    entry.set_text("abcdef")
    log.take()
    entry.set_max_length(2)
    assert log.take() == [("e", "changed", "ab")]
    assert fake_gtk.Entry(text="init").get_text() == "init"
    assert fake_gtk.Entry(text="abcdef", max_length=2).get_text() == "ab"

    buffer = Gtk.EntryBuffer()
    entry = fake_gtk.Entry()
    for method, value in (
        ("set_max_length", 3),
        ("set_text", "abcdef"),
        ("set_max_length", 2),
        ("set_max_length", 0),
        ("set_text", "abcdef"),
        ("set_max_length", 70000),
        ("set_max_length", -3),
        ("set_text", "\u00e9t\u00e9"),
        ("set_max_length", 1),
    ):
        getattr(entry, method)(value)
        if method == "set_text":
            buffer.set_text(value, -1)
        else:
            buffer.set_max_length(value)
        assert entry.get_text() == buffer.get_text(), (method, value)
        assert entry.get_max_length() == buffer.get_max_length(), (method, value)

    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            '<object class="GtkEntry" id="e"><property name="text" translatable="yes">hello'
            "</property></object>",
        )
    )
    assert builder.get_object("e").get_text() == "hello"


def test_bluevm_ui_stand_in_combo(tmp_path):
    """
    Gtk.ComboBoxText like GTK 3.24 (recorded under Xvfb): appending and
    inserting emit nothing and keep the active row; set_active() and
    set_active_id() emit "changed" when the active row changes, also to
    none; removing emits "changed" while no row is active; the items of a
    .ui file come before its properties
    """
    fake_gtk = _FakeGtk()
    combo = fake_gtk.ComboBoxText()
    log = _SignalLog()

    def active():
        return combo.get_active(), combo.get_active_id()

    log.watch(combo, "changed", "cb", active)
    assert active() == (-1, None)
    combo.append("a", "A")
    combo.append("b", "B")
    combo.append(None, "C")
    assert log.take() == []
    assert active() == (-1, None)
    assert combo.set_active_id("b") is True
    assert log.take() == [("cb", "changed", (1, "b"))]
    assert combo.set_active_id("b") is True
    assert log.take() == []
    assert combo.set_active_id("x") is False
    assert log.take() == []
    assert active() == (1, "b")
    assert combo.set_active_id(None) is True
    assert log.take() == [("cb", "changed", (-1, None))]
    assert combo.set_active_id(None) is True
    assert log.take() == []
    combo.set_active(2)
    assert log.take() == [("cb", "changed", (2, None))]
    assert combo.get_active_text() == "C"
    combo.set_active(5)
    assert log.take() == [("cb", "changed", (-1, None))]
    combo.set_active(-1)
    assert log.take() == []
    with pytest.raises(ValueError):
        combo.set_active(-2)
    combo.remove_all()
    assert log.take() == [("cb", "changed", (-1, None))] * 3
    for index, changes in ((0, 3), (1, 2), (2, 1)):
        for row_id in "abc":
            combo.append(row_id, row_id.upper())
        combo.set_active(index)
        log.take()
        combo.remove_all()
        assert log.take() == [("cb", "changed", (-1, None))] * changes
        assert combo.get_active() == -1
    combo.remove_all()
    assert log.take() == []
    combo.append("a", "A")
    combo.set_active_id("a")
    log.take()
    combo.append("b", "B")
    assert log.take() == []
    assert combo.get_active() == 0
    combo.props.active_id = "b"
    assert log.take() == [("cb", "changed", (1, "b"))]

    combo = fake_gtk.ComboBoxText()
    log.watch(combo, "changed", "cb", active)
    combo.set_active(1)
    assert log.take() == [("cb", "changed", (-1, None))]
    for row_id in "abcde":
        combo.append(row_id, row_id.upper())
    assert log.take() == []
    assert combo.get_active() == -1
    combo.set_active(2)
    log.take()
    combo.remove(0)
    assert log.take() == []
    assert active() == (1, "c")
    combo.remove(1)
    assert log.take() == [("cb", "changed", (-1, None))]
    combo.remove(10)
    assert log.take() == []
    combo.set_active(0)
    log.take()
    combo.remove(2)
    assert log.take() == []
    assert combo.get_active() == 0
    combo.insert(0, "z", "Z")
    assert active() == (1, "b")
    combo.prepend("y", "Y")
    combo.append_text("T")
    combo.insert_text(0, "U")
    assert log.take() == []
    assert _rec(combo).rows == [
        (None, "U"),
        ("y", "Y"),
        ("z", "Z"),
        ("b", "B"),
        ("d", "D"),
        (None, "T"),
    ]
    assert (combo.get_active(), combo.get_active_text()) == (3, "B")
    # The one renderer of its texts
    (cell,) = combo.get_cells()
    assert _rec(cell).cls is Gtk.CellRendererText
    assert combo.get_cells()[0] is cell
    duplicates = fake_gtk.ComboBoxText()
    duplicates.append("a", "A")
    duplicates.append("a", "A2")
    assert duplicates.set_active_id("a") is True
    assert duplicates.get_active() == 0
    # An entry or a model of its own is not modelled
    with pytest.raises(NotImplementedError):
        fake_gtk.ComboBoxText(has_entry=True)
    with pytest.raises(NotImplementedError):
        fake_gtk.ComboBoxText.new_with_entry()
    with pytest.raises(NotImplementedError):
        combo.get_model()

    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            """
<object class="GtkComboBoxText" id="c0">
  <property name="active">1</property>
  <items><item id="x">X</item><item id="y" translatable="yes">Y</item><item>Z</item></items>
</object>
<object class="GtkComboBoxText" id="c1">
  <items><item id="x">X</item><item id="y">Y</item></items>
  <property name="active">1</property>
</object>
<object class="GtkComboBoxText" id="c2">
  <property name="active">5</property>
  <items><item id="x">X</item></items>
</object>
<object class="GtkComboBoxText" id="c3">
  <property name="active_id">nope</property>
  <items><item id="x">X</item></items>
</object>
<object class="GtkComboBoxText" id="c4"><property name="active">0</property></object>
<object class="GtkComboBoxText" id="c5">
  <property name="active_id">y</property>
  <items><item id="x">X</item><item id="y">Y</item></items>
</object>""",
        )
    )
    assert [builder.get_object("c%d" % index).get_active() for index in range(6)] == [
        1,
        1,
        -1,
        -1,
        -1,
        1,
    ]
    assert builder.get_object("c0").get_active_id() == "y"
    assert _rec(builder.get_object("c0")).rows == [("x", "X"), ("y", "Y"), (None, "Z")]


def test_bluevm_ui_stand_in_spin(tmp_path):
    """
    Spin buttons like GTK 3.24 (recorded under Xvfb), and their adjustments
    like the real Gtk.Adjustment: the value is clamped to the range, NaN
    and a change within 1e-10 change nothing, set_range() clamps the value
    first, get_value_as_int() rounds halves up, and the spin button emits
    "value-changed" when the value of its adjustment changes
    """
    fake_gtk = _FakeGtk()
    log = _SignalLog()
    spin = fake_gtk.SpinButton()
    log.watch(spin, "value-changed", "s", spin.get_value)
    assert (spin.get_value(), spin.get_value_as_int(), spin.get_range()) == (0.0, 0, (0.0, 0.0))
    for call, args, value, changes in (
        (spin.set_value, (5,), 0.0, []),
        (spin.set_range, (1, 10), 1.0, [1.0]),
        (spin.set_value, (5,), 5.0, [5.0]),
        (spin.set_value, (5,), 5.0, []),
        (spin.set_value, (20,), 10.0, [10.0]),
        (spin.set_value, (10.4,), 10.0, []),
        (spin.set_range, (1, 4), 4.0, [4.0]),
        (spin.set_range, (1, 4), 4.0, []),
        (spin.set_range, (5, 1), 5.0, [5.0]),
    ):
        call(*args)
        assert spin.get_value() == value, (call, args)
        assert log.take() == [("s", "value-changed", change) for change in changes], (call, args)
    assert spin.get_range() == (5.0, 1.0)
    spin.set_range(1, 4)
    for value, rounded in ((2.5, 3), (2.4, 2), (2.6, 3), (3.5, 4), (1.5, 2)):
        spin.set_value(value)
        assert (spin.get_value(), spin.get_value_as_int()) == (value, rounded)
    spin.set_range(-5, 5)
    for value, rounded in ((-2.5, -2), (-2.4, -2), (-2.6, -3)):
        spin.set_value(value)
        assert spin.get_value_as_int() == rounded
    log.take()
    spin.props.value = 3
    assert log.take() == [("s", "value-changed", 3.0)]
    spin.set_range(0, 100)
    spin.get_adjustment().set_page_size(10)
    log.take()
    spin.set_value(95)
    assert log.take() == [("s", "value-changed", 90.0)]
    spin.get_adjustment().set_page_size(0)
    spin.set_value(float("nan"))
    assert log.take() == []
    spin.set_value(float("inf"))
    assert log.take() == [("s", "value-changed", 100.0)]
    spin.set_value(3)
    log.take()
    spin.set_value(3 + 1e-12)
    assert log.take() == []
    spin.get_adjustment().set_value(4)
    assert log.take() == [("s", "value-changed", 4.0)]
    spin.get_adjustment().set_upper(2)
    assert log.take() == []
    assert spin.get_value() == 4.0
    spin.set_digits(2)
    assert log.take() == [("s", "value-changed", 4.0)]
    assert spin.get_text() == "4.00"
    # The same digits again change nothing (GTK 3.24.52 under Xvfb)
    spin.set_digits(2)
    assert log.take() == []

    ranged = fake_gtk.SpinButton.new_with_range(2, 8, 1)
    assert (ranged.get_value(), ranged.get_range(), ranged.get_digits()) == (2.0, (2.0, 8.0), 0)
    assert ranged.get_increments() == (1.0, 10.0)
    assert fake_gtk.SpinButton.new_with_range(0, 1, 0.05).get_digits() == 2
    with pytest.raises(ValueError):
        fake_gtk.SpinButton.new_with_range(8, 2, 1)
    plain = fake_gtk.SpinButton.new(None, 1, 0)
    assert (plain.get_value(), plain.get_range()) == (0.0, (0.0, 0.0))
    other = fake_gtk.SpinButton()
    log.watch(other, "value-changed", "s3", other.get_value)
    other.set_adjustment(fake_gtk.Adjustment(value=3, lower=0, upper=10, step_increment=1))
    assert log.take() == [("s3", "value-changed", 3.0)]
    other.set_adjustment(other.get_adjustment())
    assert log.take() == [("s3", "value-changed", 3.0)]
    # GTK drops the sign of a negative zero in a way that the stand-ins do
    # not model
    other.set_range(-1, 1)
    other.set_value(-0.0001)
    with pytest.raises(NotImplementedError):
        other.get_text()

    # The adjustment of the stand-ins against the real Gtk.Adjustment: the
    # value after each call, and how often it changed
    real = Gtk.Adjustment()
    real_log = _SignalLog()
    real_log.watch(real, "value-changed", "a", real.get_value)
    fake = fake_gtk.Adjustment()
    watcher = fake_gtk.SpinButton(adjustment=fake)
    log = _SignalLog()
    log.watch(watcher, "value-changed", "a", fake.get_value)
    for method, args in (
        ("configure", (5, 0, 10, 1, 10, 0)),
        ("set_value", (50,)),
        ("set_value", (50,)),
        ("set_value", (float("nan"),)),
        ("set_value", (-3,)),
        ("set_value", (float("nan"),)),
        ("set_page_size", (4,)),
        ("set_value", (8,)),
        ("set_lower", (2,)),
        ("set_upper", (1,)),
        ("set_value", (5,)),
        ("configure", (7, 0, 20, 1, 10, 0)),
        ("configure", (7, 0, 20, 2, 5, 0)),
        ("set_value", (float("inf"),)),
        ("set_value", (float("-inf"),)),
        ("configure", (3, 5, 1, 1, 1, 0)),
    ):
        getattr(real, method)(*args)
        getattr(fake, method)(*args)
        for name in ("value", "lower", "upper", "page-size"):
            assert fake.get_property(name) == real.get_property(name), (method, args, name)
        assert log.take() == real_log.take(), (method, args)
    for value, lower, upper in ((50, 0, 10), (-5, 0, 10), (5, 0, 10)):
        expected = Gtk.Adjustment.new(value, lower, upper, 1, 10, 0).get_value()
        assert fake_gtk.Adjustment.new(value, lower, upper, 1, 10, 0).get_value() == expected
        expected = Gtk.Adjustment(value=value, lower=lower, upper=upper).get_value()
        assert fake_gtk.Adjustment(value=value, lower=lower, upper=upper).get_value() == expected

    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            """
<object class="GtkAdjustment" id="adj"><property name="upper">256</property>
  <property name="lower">1</property><property name="value">24</property>
  <property name="step_increment">1</property></object>
<object class="GtkAdjustment" id="adj2"><property name="value">24</property>
  <property name="upper">256</property></object>
<object class="GtkAdjustment" id="adj3"><property name="upper">100</property>
  <property name="value">50</property><property name="page_size">10</property></object>
<object class="GtkSpinButton" id="spin"><property name="adjustment">adj</property></object>
<object class="GtkSpinButton" id="spin2"><property name="adjustment">adj2</property></object>
<object class="GtkSpinButton" id="spin3"><property name="value">300</property>
  <property name="adjustment">adj</property></object>
<object class="GtkSpinButton" id="spin4"><property name="adjustment">adj</property>
  <property name="value">300</property></object>
<object class="GtkSpinButton" id="spin5"><property name="adjustment">adj9</property>
  <property name="value">7</property></object>
<object class="GtkAdjustment" id="adj9"><property name="upper">10</property>
  <property name="value">2</property></object>
<object class="GtkSpinButton" id="spin6"><property name="adjustment">adj3</property></object>
<object class="GtkSpinButton" id="spin7"/>
<object class="GtkSpinButton" id="spin8"><property name="digits">2</property>
  <property name="value">0.5</property></object>""",
        )
    )
    assert {
        name: builder.get_object(name).get_value()
        for name in ("spin", "spin2", "spin3", "spin4", "spin5", "spin6", "spin7", "spin8")
    } == {
        "spin": 256.0,
        "spin2": 0.0,
        "spin3": 256.0,
        "spin4": 256.0,
        "spin5": 2.0,
        "spin6": 50.0,
        "spin7": 0.0,
        "spin8": 0.0,
    }


def test_bluevm_ui_stand_in_notebook(tmp_path):
    """
    Notebooks like GTK 3.24 (recorded under Xvfb): the first visible page
    becomes the current one, "switch-page" runs its handlers before the
    switch, which goes only to a visible page; a hidden current page gives
    way to the next visible one, else to the one before it
    """
    fake_gtk = _FakeGtk()
    log = _SignalLog()
    notebook = fake_gtk.Notebook()
    pages = []
    for index in range(3):
        page = fake_gtk.Label(label="p%d" % index)
        page.show()
        notebook.add(page)
        pages.append(page)
    log.watch(notebook, "switch-page", "nb", notebook.get_current_page)
    assert (notebook.get_current_page(), notebook.get_n_pages()) == (0, 3)
    for action, current, switches in (
        (functools.partial(notebook.set_current_page, 2), 2, [(0, 2)]),
        (functools.partial(notebook.set_current_page, 2), 2, []),
        # A negative number is the last page
        (functools.partial(notebook.set_current_page, 0), 0, [(2, 0)]),
        (functools.partial(notebook.set_current_page, -1), 2, [(0, 2)]),
        (functools.partial(notebook.set_current_page, 0), 0, [(2, 0)]),
        (functools.partial(notebook.set_current_page, -7), 2, [(0, 2)]),
        (functools.partial(notebook.set_current_page, -1), 2, []),
        (functools.partial(notebook.set_current_page, 5), 2, []),
        (pages[1].hide, 2, []),
        (functools.partial(notebook.set_current_page, 1), 2, [(2, 1)]),
        (pages[2].hide, 0, [(2, 0)]),
        (pages[0].hide, 0, []),
        (pages[1].show, 1, [(0, 1)]),
        (functools.partial(setattr, notebook.props, "page", 0), 1, [(1, 0)]),
    ):
        action()
        assert notebook.get_current_page() == current, action
        expected = [("nb", "switch-page", seen, pages[num], num) for seen, num in switches]
        assert log.take() == expected, action
    assert notebook.get_nth_page(-1) is pages[2]
    assert notebook.get_nth_page(3) is None
    assert notebook.page_num(pages[1]) == 1
    assert notebook.page_num(fake_gtk.Label()) == -1
    with pytest.raises(NotImplementedError):
        notebook.remove(pages[0])
    # A hidden current page with visible pages on both sides gives way to
    # the next one (GTK 3.24.52 under Xvfb)
    middle = fake_gtk.Notebook()
    for page in (fake_gtk.Label(visible=True) for _index in range(3)):
        middle.add(page)
    middle.set_current_page(1)
    log.watch(middle, "switch-page", "nb3", middle.get_current_page)
    middle.get_nth_page(1).hide()
    assert log.take() == [("nb3", "switch-page", 1, middle.get_nth_page(2), 2)]
    assert middle.get_current_page() == 2

    hidden = fake_gtk.Notebook()
    log.watch(hidden, "switch-page", "nb2", hidden.get_current_page)
    first = fake_gtk.Label()
    hidden.add(first)
    assert log.take() == [("nb2", "switch-page", -1, first, 0)]
    assert hidden.get_current_page() == -1
    second = fake_gtk.Label(visible=True)
    hidden.add(second)
    assert log.take() == [("nb2", "switch-page", -1, second, 1)]
    assert (hidden.get_current_page(), hidden.get_n_pages()) == (1, 2)
    hidden.set_current_page(-5)
    assert hidden.get_current_page() == 1
    late = fake_gtk.Notebook()
    pages = [fake_gtk.Label(), fake_gtk.Label()]
    for page in pages:
        late.add(page)
    assert late.get_current_page() == -1
    pages[1].show()
    assert late.get_current_page() == 1

    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            """
<object class="GtkNotebook" id="nb">
  <property name="page">1</property>
  <child><object class="GtkLabel" id="n0"><property name="label">0</property></object></child>
  <child type="tab"><object class="GtkLabel" id="t0"><property name="visible">True</property>
  </object></child>
  <child><object class="GtkLabel" id="n1"><property name="visible">True</property></object></child>
  <child><object class="GtkLabel" id="n2"><property name="visible">True</property></object></child>
</object>
<object class="GtkNotebook" id="nb2">
  <property name="page">2</property>
  <child><object class="GtkLabel" id="m0"><property name="visible">True</property></object></child>
  <child><object class="GtkLabel" id="m1"><property name="visible">True</property></object></child>
  <child><object class="GtkLabel" id="m2"><property name="visible">True</property></object></child>
</object>""",
        )
    )
    notebook = builder.get_object("nb")
    assert (notebook.get_current_page(), notebook.get_n_pages()) == (1, 3)
    assert builder.get_object("nb2").get_current_page() == 0
    # A tab label has the notebook as parent, but is no page (GTK 3.24.52
    # under Xvfb)
    tab = builder.get_object("t0")
    assert tab.get_parent() is notebook
    assert tab not in notebook.get_children()
    assert _rec(builder.get_object("n0")).tab_label is tab
    # GTK shows and hides a tab label with its page while the notebook
    # shows its tabs, also when show_all() shows the page (GTK 3.24.52 under
    # Xvfb), which the stand-in does not model: it refuses to tell whether
    # a tab label is visible, and to set a tab label. A page and a widget
    # in a tab label are no tab labels.
    assert builder.get_object("n1").get_visible()
    for read in (
        tab.get_visible,
        tab.is_visible,
        functools.partial(tab.get_property, "visible"),
        lambda: tab.props.visible,
        functools.partial(_visible, tab),
    ):
        with pytest.raises(NotImplementedError):
            read()
    for call in (
        functools.partial(notebook.set_tab_label, builder.get_object("n1"), fake_gtk.Label()),
        functools.partial(notebook.set_tab_label_text, builder.get_object("n1"), "1"),
        functools.partial(notebook.set_action_widget, fake_gtk.Button(), Gtk.PackType.END),
    ):
        with pytest.raises(NotImplementedError):
            call()
    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            """
<object class="GtkNotebook" id="nb3">
  <child><object class="GtkLabel" id="q0"/></child>
  <child type="tab"><object class="GtkBox" id="qt">
    <child><object class="GtkLabel" id="ql"><property name="visible">True</property></object>
    </child>
  </object></child>
</object>""",
        )
    )
    assert builder.get_object("ql").get_visible()
    assert builder.get_object("ql").get_parent() is builder.get_object("qt")
    with pytest.raises(NotImplementedError):
        builder.get_object("qt").get_visible()


def test_bluevm_ui_stand_in_listbox(tmp_path):
    """
    List boxes like GTK 3.24 (recorded under Xvfb): selecting emits
    "row-selected" and "selected-rows-changed" when the selection changes,
    removing or destroying the selected row leaves the list without a
    selected row (the row itself stays selected), the mode NONE unselects
    and selects nothing, and a widget that is no row goes into a new row
    """
    fake_gtk = _FakeGtk()
    log = _SignalLog()
    listbox = fake_gtk.ListBox()
    rows = [fake_gtk.ListBoxRow() for _index in range(3)]
    for row in rows:
        listbox.add(row)
    log.watch(listbox, "row-selected", "lb", listbox.get_selected_row)
    log.watch(listbox, "selected-rows-changed", "lb")
    assert listbox.get_selection_mode() == Gtk.SelectionMode.SINGLE
    assert listbox.get_selected_row() is None

    def selected(row):
        return [("lb", "row-selected", row, row), ("lb", "selected-rows-changed")]

    for action, changes in (
        (functools.partial(listbox.select_row, rows[0]), selected(rows[0])),
        (functools.partial(listbox.select_row, rows[0]), []),
        (functools.partial(listbox.select_row, rows[1]), selected(rows[1])),
        (functools.partial(listbox.select_row, None), selected(None)),
        (functools.partial(listbox.select_row, None), []),
        (functools.partial(rows[2].set_selectable, False), []),
        (functools.partial(listbox.select_row, rows[2]), []),
        (functools.partial(listbox.select_row, rows[1]), selected(rows[1])),
        (functools.partial(listbox.remove, rows[1]), selected(None)),
        (functools.partial(listbox.remove, rows[2]), []),
        (functools.partial(listbox.select_row, rows[0]), selected(rows[0])),
        (rows[0].destroy, selected(None)),
    ):
        action()
        assert log.take() == changes, action
    assert rows[1].get_parent() is None
    assert listbox.get_children() == []
    # The removed row stays selected (GTK 3.24.52 under Xvfb): in a list
    # again, select_row() does nothing for it until the list unselects it
    assert rows[1].is_selected()
    other = fake_gtk.ListBox()
    spare = fake_gtk.ListBoxRow()
    other.add(rows[1])
    other.add(spare)
    log.watch(other, "row-selected", "other", other.get_selected_row)
    other.select_row(rows[1])
    assert log.take() == []
    assert other.get_selected_row() is None
    other.select_row(spare)
    assert log.take() == [("other", "row-selected", spare, spare)]
    assert not rows[1].is_selected()
    other.select_row(rows[1])
    assert log.take() == [("other", "row-selected", rows[1], rows[1])]
    row = fake_gtk.ListBoxRow()
    listbox.add(row)
    listbox.select_row(row)
    log.take()
    listbox.set_selection_mode(Gtk.SelectionMode.NONE)
    assert log.take() == selected(None)
    listbox.select_row(row)
    assert log.take() == []
    assert not row.is_selected()
    listbox.set_selection_mode(Gtk.SelectionMode.BROWSE)
    listbox.select_row(row)
    log.take()
    listbox.unselect_all()
    assert log.take() == []
    listbox.select_row(None)
    assert log.take() == selected(None)
    with pytest.raises(NotImplementedError):
        listbox.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
    # A row of another list, or no row of this one: GTK only warns
    with pytest.raises(AssertionError):
        listbox.select_row(fake_gtk.ListBoxRow())
    with pytest.raises(AssertionError):
        listbox.remove(fake_gtk.ListBoxRow())

    listbox = fake_gtk.ListBox()
    rows = [fake_gtk.ListBoxRow() for _index in range(3)]
    for row in rows:
        listbox.add(row)
    log.watch(listbox, "row-selected", "lb", listbox.get_selected_row)
    log.watch(listbox, "selected-rows-changed", "lb")
    listbox.select_row(rows[1])
    log.take()
    # GTK keeps an unselectable row as the selected row, silently
    rows[1].set_selectable(False)
    assert log.take() == []
    assert listbox.get_selected_row() is rows[1]
    assert not rows[1].is_selected()
    listbox.select_row(rows[0])
    assert log.take() == selected(rows[0])
    listbox.set_selection_mode(Gtk.SelectionMode.BROWSE)
    listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
    assert log.take() == []
    assert listbox.get_selected_row() is rows[0]
    assert (listbox.get_row_at_index(2), listbox.get_row_at_index(3)) == (rows[2], None)
    assert rows[2].get_index() == 2
    label = fake_gtk.Label(label="x")
    listbox.add(label)
    wrapper = label.get_parent()
    assert _rec(wrapper).cls is Gtk.ListBoxRow
    assert _visible(wrapper)
    assert listbox.get_children()[-1] is wrapper
    first = fake_gtk.Label(label="y")
    listbox.insert(first, 0)
    assert _children(listbox.get_children()[0]) == [first]
    # Destroying the list destroys its rows in their order, after the
    # handlers of the list, and without "row-selected": the list is in
    # destruction. The selected row stays selected (GTK 3.24.52 under Xvfb).
    kids = listbox.get_children()
    selected_row = listbox.get_selected_row()
    assert selected_row in kids
    destroyed = _SignalLog()
    destroyed.watch(listbox, "destroy", "list")
    for index, kid in enumerate(kids):
        destroyed.watch(kid, "destroy", index)
    listbox.destroy()
    assert log.take() == []
    assert destroyed.take() == [("list", "destroy")] + [
        (index, "destroy") for index in range(len(kids))
    ]
    assert listbox.get_children() == []
    assert listbox.get_selected_row() is None
    assert all(kid.get_parent() is None and not _visible(kid) for kid in kids)
    assert selected_row.is_selected()

    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            '<object class="GtkListBox" id="l"><property name="selection_mode">none</property>'
            '</object><object class="GtkListBox" id="l2"><property name="selection-mode">'
            "GTK_SELECTION_BROWSE</property></object>",
        )
    )
    assert builder.get_object("l").get_selection_mode() == Gtk.SelectionMode.NONE
    assert builder.get_object("l2").get_selection_mode() == Gtk.SelectionMode.BROWSE


def test_bluevm_ui_stand_in_focus():
    """
    The focus of a window (GTK 3.24.52 under Xvfb): an insensitive widget
    does not get it, and a combo box only through grab_focus(), which passes
    it on to its button. The window has none after its widget, or a
    container of it, became insensitive, was hidden, removed or destroyed.
    """
    window = _FakeObject(Gtk.Window)
    box = _FakeObject(Gtk.Box)
    button = _FakeObject(Gtk.CheckButton)
    combo = _FakeObject(Gtk.ComboBoxText)
    window.add(box)
    box.add(button)
    box.add(combo)
    assert _rec(window).focus is None
    button.grab_focus()
    assert _rec(window).focus is button
    combo.grab_focus()
    assert _rec(window).focus is combo
    window.set_focus(button)
    assert _rec(window).focus is button
    with pytest.raises(AssertionError):
        window.set_focus(combo)

    # Insensitive itself, or in an insensitive container
    combo.set_sensitive(False)
    combo.grab_focus()
    assert _rec(window).focus is button
    combo.set_sensitive(True)
    combo.grab_focus()
    assert _rec(window).focus is combo
    window.set_focus(None)
    assert _rec(window).focus is None
    box.set_sensitive(False)
    button.grab_focus()
    window.set_focus(button)
    assert _rec(window).focus is None
    box.set_sensitive(True)

    # The focus is lost at once, and does not come back
    window.show_all()
    for widget, other in ((button, combo), (combo, button)):
        for container in (widget, box, window):
            widget.grab_focus()
            other.set_sensitive(False)
            assert _rec(window).focus is widget
            container.set_sensitive(False)
            assert _rec(window).focus is None
            for changed in (other, container):
                changed.set_sensitive(True)
            assert _rec(window).focus is None
        for container in (widget, box):
            widget.grab_focus()
            container.hide()
            assert _rec(window).focus is None
            container.show()
            assert _rec(window).focus is None
    # A window that hides keeps it
    button.grab_focus()
    window.hide()
    assert _rec(window).focus is button
    box.remove(button)
    assert _rec(window).focus is None
    frame = _FakeObject(Gtk.Frame)
    box.add(frame)
    frame.set_label_widget(button)
    button.grab_focus()
    assert _rec(window).focus is button
    frame.set_label_widget(None)
    assert _rec(window).focus is None
    combo.grab_focus()
    box.destroy()
    assert _rec(window).focus is None
    # A widget outside a window changes nothing
    _FakeObject(Gtk.Entry).grab_focus()
    # What the stand-ins do not model: a label takes the focus only while
    # it is selectable
    with pytest.raises(NotImplementedError):
        _FakeObject(Gtk.Label).grab_focus()


def test_bluevm_ui_stand_in_label(tmp_path):
    """
    get_text() of a label like GTK 3.24 (recorded under Xvfb): without
    markup and mnemonics, through the real Pango for markup. Markup that
    Pango cannot parse is a ValueError (GTK warns and keeps the old text).
    """
    fake_gtk = _FakeGtk()
    label = fake_gtk.Label()
    for method, text, expected in (
        ("set_text", "a_b <c> &amp;", ("a_b <c> &amp;", "a_b <c> &amp;", False, False)),
        ("set_markup", "<b>x</b> &amp; y_z", ("x & y_z", "<b>x</b> &amp; y_z", True, False)),
        ("set_text_with_mnemonic", "_File __x", ("File _x", "_File __x", False, True)),
        ("set_markup_with_mnemonic", "_Bold <b>x</b>", ("Bold x", "_Bold <b>x</b>", True, True)),
        ("set_label", "<i>z</i>_q", ("zq", "<i>z</i>_q", True, True)),
        ("set_text_with_mnemonic", "ab_", ("ab", "ab_", False, True)),
    ):
        getattr(label, method)(text)
        shown = (
            label.get_text(),
            label.get_label(),
            label.get_use_markup(),
            label.get_use_underline(),
        )
        assert shown == expected, (method, text)
    label.set_text("t")
    label.set_label("<i>z</i>_q")
    assert label.get_text() == "<i>z</i>_q"
    label.set_use_underline(True)
    assert label.get_text() == "<i>z</i>q"
    label.set_use_markup(True)
    assert label.get_text() == "zq"
    label.set_markup("<b>ok</b>")
    with pytest.raises(ValueError):
        label.set_markup("<b>bad")
    assert (label.get_text(), label.get_label()) == ("ok", "<b>ok</b>")
    label.set_text("a < b")
    with pytest.raises(ValueError):
        label.set_use_markup(True)
    assert (label.get_text(), label.get_use_markup()) == ("a < b", False)
    with pytest.raises(NotImplementedError):
        label.set_markup('<a href="https://example.org">link</a>')
    assert fake_gtk.Label.new("new text").get_text() == "new text"
    assert fake_gtk.Label.new_with_mnemonic("_Mnem").get_text() == "Mnem"
    assert fake_gtk.Label(label="<b>p</b>", use_markup=True).get_text() == "p"
    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            '<object class="GtkLabel" id="l"><property name="label" translatable="yes">'
            "_Default: &lt;b&gt;24&lt;/b&gt; GiB</property>"
            '<property name="use_underline">True</property>'
            '<property name="use_markup">True</property></object>',
        )
    )
    assert builder.get_object("l").get_text() == "Default: 24 GiB"


def test_bluevm_ui_stand_in_expander(tmp_path):
    """
    Expanders like GTK 3.24: set_expanded() changes the state, the class
    handler of "activate" toggles it after the handlers run
    """
    fake_gtk = _FakeGtk()
    expander = fake_gtk.Expander()
    assert expander.get_expanded() is False
    expander.set_expanded(True)
    assert expander.get_expanded()
    expander.set_expanded(False)
    assert not expander.get_expanded()
    log = _SignalLog()
    log.watch(expander, "activate", "x", expander.get_expanded)
    _emit(expander, "activate")
    assert log.take() == [("x", "activate", False)]
    assert expander.get_expanded()
    with pytest.raises(NotImplementedError):
        expander.connect("notify::expanded", print)
    assert fake_gtk.Expander(expanded=True).get_expanded()
    builder = _FakeBuilder(
        _write_ui(
            tmp_path,
            '<object class="GtkExpander" id="x"><property name="expanded">True</property></object>',
        )
    )
    assert builder.get_object("x").get_expanded()


# A frame or an expander whose label child comes first, with markup, or
# last, with a mnemonic, for test_bluevm_ui_stand_in_frame()
_LABEL_FIRST_UI = (
    '<object class="%s" id="f"><child type="label"><object class="GtkLabel" id="c">'
    '<property name="label">&lt;b&gt;Head&lt;/b&gt;</property>'
    '<property name="use_markup">True</property></object></child>'
    '<child><object class="GtkBox" id="b"/></child></object>'
)
_LABEL_LAST_UI = (
    '<object class="%s" id="f"><child><object class="GtkBox" id="b"/></child>'
    '<child type="label"><object class="GtkLabel" id="c">'
    '<property name="label">_Head</property><property name="use_underline">True</property>'
    "</object></child></object>"
)


def test_bluevm_ui_stand_in_frame(tmp_path):
    """
    The label widget of a frame or an expander like GTK 3.24.52 (recorded
    under Xvfb): a label child of a .ui file, set_label_widget(),
    set_label() and the label property set it. Its parent is the frame or
    the expander, get_children() lists it after the child, show_all() shows
    it, destroy() destroys it after the child, and remove() takes it out
    without destroying it. get_label() of a frame gives the text of a
    Gtk.Label label widget, the one of an expander its label with markup and
    mnemonics.
    """
    fake_gtk = _FakeGtk()

    def load(content, *names):
        builder = _FakeBuilder(_write_ui(tmp_path, content))
        return [builder.get_object(name) for name in names]

    def destroy_state(widget, container):
        return widget.get_parent(), container.get_label_widget(), widget.get_visible()

    for cls, content, text in (
        ("GtkFrame", _LABEL_FIRST_UI, "Head"),
        ("GtkFrame", _LABEL_LAST_UI, "Head"),
        ("GtkExpander", _LABEL_FIRST_UI, "<b>Head</b>"),
        ("GtkExpander", _LABEL_LAST_UI, "_Head"),
    ):
        container, label, child = load(content % cls, "f", "c", "b")
        assert label.get_parent() is container, cls
        assert container.get_children() == [child, label], cls
        assert _children(container) == [child, label], cls
        assert container.get_label_widget() is label, cls
        assert container.get_property("label-widget") is label, cls
        assert container.get_label() == text, cls
        assert not label.get_visible(), cls
        log = _SignalLog()
        for widget, key in ((container, "f"), (child, "b"), (label, "c")):
            log.watch(widget, "destroy", key, functools.partial(destroy_state, widget, container))
        container.destroy()
        assert log.take() == [
            ("f", "destroy", (None, label, False)),
            ("b", "destroy", (None, label, False)),
            ("c", "destroy", (None, None, False)),
        ], cls
        assert (container.get_label_widget(), container.get_children()) == (None, []), cls

    for cls in ("GtkFrame", "GtkExpander"):
        # remove() takes the label widget out without destroying it
        container, label, child = load(_LABEL_LAST_UI % cls, "f", "c", "b")
        log = _SignalLog()
        log.watch(label, "destroy", "c")
        container.remove(label)
        assert (label.get_parent(), container.get_label_widget()) == (None, None)
        assert container.get_children() == [child]
        assert container.get_label() is None
        container.set_label_widget(label)
        assert (label.get_parent(), container.get_children()) == (container, [child, label])
        assert log.take() == []
        label.destroy()
        assert log.take() == [("c", "destroy")]
        assert (container.get_label_widget(), container.get_children()) == (None, [child])
        container.remove(child)
        assert container.get_children() == []

        # set_label() makes a new shown Gtk.Label without markup and
        # mnemonics; the old one leaves, and is not destroyed
        container, label, child = load(_LABEL_LAST_UI % cls, "f", "c", "b")
        log.watch(label, "destroy", "c")
        container.set_label("<i>x</i>_y")
        made = container.get_label_widget()
        assert made is not label
        assert _rec(made).cls is Gtk.Label
        assert (label.get_parent(), made.get_parent()) == (None, container)
        assert made.get_visible()
        assert (made.get_label(), made.get_use_markup(), made.get_use_underline()) == (
            "<i>x</i>_y",
            False,
            False,
        )
        assert container.get_label() == "<i>x</i>_y"
        assert container.get_children() == [child, made]
        container.set_label(None)
        assert (container.get_label_widget(), made.get_parent(), container.get_label()) == (
            None,
            None,
            None,
        )
        other = fake_gtk.Button()
        container.set_label_widget(other)
        assert (container.get_label_widget(), container.get_label()) == (other, None)
        assert container.get_children() == [child, other]
        assert log.take() == []

        # The label property of a .ui file, and show_all()
        (container,) = load(
            '<object class="%s" id="f"><property name="label">Prop _l</property>'
            '<child><object class="GtkBox" id="b"/></child></object>' % cls,
            "f",
        )
        made = container.get_label_widget()
        assert (made.get_visible(), made.get_label(), container.get_label()) == (
            True,
            "Prop _l",
            "Prop _l",
        )
        window, container, label = load(
            '<object class="GtkWindow" id="w"><child>%s</child></object>' % (_LABEL_LAST_UI % cls),
            "w",
            "f",
            "c",
        )
        assert not label.get_visible()
        window.show_all()
        assert label.get_visible()
        assert container.get_visible()
        assert _hidden(window) == []
        label.hide()
        assert _hidden(window) == [label]

        # GTK only warns about a second child, and refuses a label widget
        # that has a parent, also the label widget itself, with a critical
        # warning: the stand-in raises
        container = getattr(fake_gtk, cls[3:])()
        first = fake_gtk.Box()
        container.add(first)
        with pytest.raises(AssertionError):
            container.add(fake_gtk.Box())
        assert container.get_children() == [first]
        boxed = fake_gtk.Label()
        fake_gtk.Box().add(boxed)
        with pytest.raises(AssertionError):
            container.set_label_widget(boxed)
        own = fake_gtk.Label()
        container.set_label_widget(own)
        with pytest.raises(AssertionError):
            container.set_label_widget(own)
        assert (container.get_label_widget(), own.get_parent()) == (own, container)

    # An expander gives use-markup and use-underline to its label widget
    # when they change, and to a label of set_label()
    expander, label = load(_LABEL_LAST_UI % "GtkExpander", "f", "c")
    assert (expander.get_use_markup(), expander.get_use_underline()) == (False, False)
    expander.set_use_markup(True)
    assert (label.get_use_markup(), label.get_label(), expander.get_label()) == (
        True,
        "_Head",
        "_Head",
    )
    # No change: the label widget keeps its own use-underline
    expander.set_use_underline(False)
    assert (label.get_use_underline(), label.get_text()) == (True, "Head")
    expander.set_label("<b>new</b>_x")
    made = expander.get_label_widget()
    assert (made.get_use_markup(), made.get_use_underline(), made.get_text()) == (
        True,
        False,
        "new_x",
    )
    assert expander.get_label() == "<b>new</b>_x"
    expander.set_use_underline(True)
    assert (made.get_use_underline(), made.get_text()) == (True, "newx")
    plain = fake_gtk.Label(label="<i>p</i>")
    expander.set_label_widget(plain)
    assert (plain.get_use_markup(), plain.get_use_underline(), expander.get_label()) == (
        False,
        False,
        "<i>p</i>",
    )
    expander.set_use_markup(False)
    assert (plain.get_use_markup(), expander.get_use_markup()) == (False, False)

    # The constructors with a label
    for make, expected in (
        (functools.partial(fake_gtk.Frame.new, "F_r"), ("F_r", False, False, "F_r")),
        (functools.partial(fake_gtk.Frame, label="F_p"), ("F_p", False, False, "F_p")),
        (functools.partial(fake_gtk.Expander.new, "E_x"), ("E_x", False, False, "E_x")),
        (
            functools.partial(fake_gtk.Expander.new_with_mnemonic, "_Ex"),
            ("_Ex", False, True, "_Ex"),
        ),
        (
            functools.partial(fake_gtk.Expander, label="<b>m</b>", use_markup=True),
            ("<b>m</b>", True, False, "<b>m</b>"),
        ),
        (
            functools.partial(fake_gtk.Expander, use_markup=True, label="<b>m</b>"),
            ("<b>m</b>", True, False, "<b>m</b>"),
        ),
    ):
        widget = make()
        made = widget.get_label_widget()
        assert (made.get_parent(), made.get_visible()) == (widget, True), make
        shown = (made.get_label(), made.get_use_markup(), made.get_use_underline())
        assert shown + (widget.get_label(),) == expected, make
    assert fake_gtk.Frame.new(None).get_label_widget() is None

    # Gtk.Builder only warns about a child type that the class does not
    # take, and puts the object nowhere: the stand-in raises, as for every
    # other child type and internal child that it does not model
    for content in (
        '<object class="GtkBox" id="f"><child type="tab"><object class="GtkLabel" id="c"/>'
        "</child></object>",
        '<object class="GtkBox" id="f"><child type="label"><object class="GtkLabel" id="c"/>'
        "</child></object>",
        '<object class="GtkBox" id="f"><child type="submenu"><object class="GtkMenu" id="c"/>'
        "</child></object>",
        '<object class="GtkDialog" id="f"><child internal-child="vbox">'
        '<object class="GtkBox" id="c"/></child></object>',
        '<object class="GtkComboBox" id="f"><child internal-child="entry">'
        '<object class="GtkEntry" id="c"/></child></object>',
    ):
        with pytest.raises(NotImplementedError):
            _FakeBuilder(_write_ui(tmp_path, content))
    # An internal child is refused as one, also where the class takes an
    # ordinary child, and "selection" only counts for a tree view
    for cls, internal in (("Box", "vbox"), ("Frame", "accessible-x"), ("Box", "selection")):
        content = (
            '<object class="Gtk%s" id="f"><child internal-child="%s">'
            '<object class="GtkLabel" id="c"/></child></object>' % (cls, internal)
        )
        message = 'No stand-in for <child internal-child="%s"> of %s' % (internal, cls)
        with pytest.raises(NotImplementedError, match=re.escape(message)):
            _FakeBuilder(_write_ui(tmp_path, content))
        load(content.replace(' internal-child="%s"' % internal, ""), "f", "c")
    # The selection of a tree view (ui/manager.ui) is no widget: get_object()
    # gives it, and the stand-in models no tree view method that reads it
    tree, selection = load(
        '<object class="GtkTreeView" id="f"><child internal-child="selection">'
        '<object class="GtkTreeSelection" id="c"/></child></object>',
        "f",
        "c",
    )
    assert _rec(selection).cls is Gtk.TreeSelection
    with pytest.raises(NotImplementedError):
        tree.get_selection()
    # GTK puts a widget that is no Gtk.Scrollable in a viewport of its own,
    # and makes a label child for the label of a button or a menu item
    # (GTK 3.24.52 under Xvfb), which the stand-in does not model
    scrolled = fake_gtk.ScrolledWindow()
    with pytest.raises(NotImplementedError):
        scrolled.add(fake_gtk.Box())
    viewport = fake_gtk.Viewport()
    scrolled.add(viewport)
    assert scrolled.get_children() == [viewport]
    for widget in (
        fake_gtk.Button(label="_OK"),
        fake_gtk.CheckButton(label="_On"),
        fake_gtk.MenuItem(label="_File"),
        fake_gtk.Button.new_with_mnemonic("_OK"),
    ):
        with pytest.raises(NotImplementedError):
            widget.get_children()


# What GTK 3.24.52 does with a new widget of a property or a method (all of
# them that take a widget, recorded under Xvfb), for
# test_bluevm_ui_stand_in_widget_tree(). These put it into the widget tree,
# or attach the menu: (class, property, class of the widget)
_TREE_PROPERTIES = (
    ("Label", "parent", "Box"),
    ("Box", "child", "Label"),
    ("Button", "image", "Image"),
    ("HeaderBar", "custom-title", "Label"),
    ("ImageMenuItem", "image", "Image"),
    ("Menu", "attach-widget", "Button"),
    ("MenuButton", "popover", "Popover"),
    ("MenuButton", "popup", "Menu"),
    ("MenuToolButton", "menu", "Menu"),
    ("MessageDialog", "image", "Image"),
    ("Popover", "relative-to", "Button"),
    ("StackSwitcher", "stack", "Stack"),
    ("ToolButton", "icon-widget", "Image"),
    ("ToolButton", "label-widget", "Label"),
    ("ToolItemGroup", "label-widget", "Label"),
    ("TreeViewColumn", "widget", "Label"),
)
# The classes that GTK makes with children of their own (get_children() of
# a new one), and the containers that do not take the widget of add() as
# their own child (the others take it, such as a Gtk.MenuButton, which
# drops its arrow for it)
_OWN_CHILDREN_CLASSES = (
    "AboutDialog AppChooserDialog AppChooserWidget Assistant ColorButton ColorChooserDialog "
    "ColorChooserWidget ColorSelection ColorSelectionDialog Dialog FileChooserButton "
    "FileChooserDialog FileChooserWidget FontButton FontChooserDialog FontChooserWidget "
    "FontSelection FontSelectionDialog InfoBar LockButton MenuButton MenuToolButton "
    "MessageDialog ModelButton PlacesSidebar RadioToolButton RecentChooserDialog "
    "RecentChooserMenu RecentChooserWidget ScaleButton SearchBar ShortcutsShortcut "
    "StackSidebar Statusbar ToggleToolButton ToolButton VolumeButton"
).split()
_ADD_ELSEWHERE_CLASSES = (
    "AboutDialog ActionBar AppChooserButton AppChooserDialog Assistant ColorButton "
    "ColorChooserDialog ColorSelectionDialog ComboBox ComboBoxText Dialog FileChooserDialog "
    "FlowBox FontButton FontChooserDialog FontSelectionDialog IconView LockButton "
    "MenuToolButton MessageDialog ModelButton PlacesSidebar PopoverMenu RadioToolButton "
    "RecentChooserDialog ScaleButton SearchBar SeparatorToolItem ShortcutsGroup "
    "ShortcutsSection ShortcutsShortcut ShortcutsWindow StackSidebar ToggleToolButton "
    "ToolButton TreeView VolumeButton"
).split()


def test_bluevm_ui_stand_in_widget_tree(tmp_path):
    """
    What GTK 3.24.52 puts into its widget tree, or into a widget of its own
    (recorded under Xvfb), raises NotImplementedError where the stand-ins do
    not model it: the properties of _TREE_PROPERTIES by every route, the
    methods that do the same, get_children() of a widget that GTK makes
    with children of its own and add() to a container that does not take
    the widget as its own child. The property "submenu" attaches the menu
    like set_submenu(); setters that only link two widgets stay recorded.
    Where GTK only warns and adds nothing, for a child of another class of
    a menu, a tool bar or a tool palette and a third child of a Gtk.Paned,
    the stand-in raises AssertionError.
    """
    fake_gtk = _FakeGtk()

    def load(content, *names):
        builder = _FakeBuilder(_write_ui(tmp_path, content))
        return [builder.get_object(name) for name in names]

    def untouched(*widgets):
        return all(_rec(w).parent is None and _rec(w).attach_widget is None for w in widgets)

    for cls_name, name, value_name in _TREE_PROPERTIES:
        cls, attr = getattr(fake_gtk, cls_name), name.replace("-", "_")
        value = getattr(fake_gtk, value_name)()
        with pytest.raises(NotImplementedError):
            cls(**{attr: value})
        obj = cls()
        with pytest.raises(NotImplementedError):
            obj.set_property(name, value)
        with pytest.raises(NotImplementedError):
            setattr(obj.props, attr, value)
        if hasattr(getattr(Gtk, cls_name), "set_" + attr):
            with pytest.raises(NotImplementedError):
                getattr(obj, "set_" + attr)(value)
        assert untouched(value), (cls_name, name)
    for content in (
        '<object class="GtkButton" id="f"><property name="image">c</property></object>'
        '<object class="GtkImage" id="c"/>',
        '<object class="GtkImage" id="c"/>'
        '<object class="GtkButton" id="f"><property name="image">c</property></object>',
        '<object class="GtkLabel" id="c"/><object class="GtkHeaderBar" id="f">'
        '<property name="custom_title">c</property></object>',
    ):
        with pytest.raises(NotImplementedError):
            _FakeBuilder(_write_ui(tmp_path, content))

    # The methods with no property that put a widget into the widget tree;
    # a notebook does it with a menu label once it has a popup
    for cls_name, name, args in (
        ("Window", "set_titlebar", (fake_gtk.HeaderBar(),)),
        ("ApplicationWindow", "set_help_overlay", (fake_gtk.ShortcutsWindow(),)),
        ("Box", "set_center_widget", (fake_gtk.Label(),)),
        ("ActionBar", "set_center_widget", (fake_gtk.Label(),)),
        ("ListBox", "set_placeholder", (fake_gtk.Label(),)),
        ("Notebook", "set_menu_label", (fake_gtk.Label(), fake_gtk.Label())),
        ("Notebook", "set_menu_label_text", (fake_gtk.Label(), "menu")),
        ("Toolbar", "set_drop_highlight_item", (fake_gtk.ToolButton(), 0)),
        ("Tooltip", "set_custom", (fake_gtk.Label(),)),
    ):
        with pytest.raises(NotImplementedError):
            getattr(getattr(fake_gtk, cls_name)(), name)(*args)
        assert untouched(args[0]), name

    # The property "submenu" is the submenu of set_submenu()
    item, menu = fake_gtk.MenuItem(), fake_gtk.Menu()
    item.set_property("submenu", menu)
    assert (item.get_submenu(), item.get_property("submenu")) == (menu, menu)
    assert menu.get_attach_widget() is item
    item.props.submenu = None
    assert (item.get_submenu(), menu.get_attach_widget()) == (None, None)
    made = fake_gtk.MenuItem(submenu=menu)
    assert (made.get_submenu(), menu.get_attach_widget()) == (menu, made)
    item, menu = load(
        '<object class="GtkMenuItem" id="f"><property name="submenu">c</property></object>'
        '<object class="GtkMenu" id="c"/>',
        "f",
        "c",
    )
    assert (item.get_submenu(), menu.get_attach_widget()) == (menu, item)

    # Setters that link two widgets without changing the tree are recorded
    label, entry, window, other = (
        fake_gtk.Label(),
        fake_gtk.Entry(),
        fake_gtk.Window(),
        fake_gtk.Window(),
    )
    label.set_mnemonic_widget(entry)
    window.set_transient_for(other)
    window.set_attached_to(entry)
    tool_item, proxy = fake_gtk.ToolItem(), fake_gtk.MenuItem()
    tool_item.set_proxy_menu_item("probe", proxy)
    fake_gtk.Window(transient_for=other)
    assert untouched(entry, other, proxy)
    assert gtkstub.last(label, "set_mnemonic_widget") == (entry,)

    # Widgets that GTK makes with children of their own, and containers
    # that do not take the widget of add() as their own child; the others
    # do, as before
    for cls_name in _OWN_CHILDREN_CLASSES:
        with pytest.raises(NotImplementedError):
            getattr(fake_gtk, cls_name)().get_children()
    for cls_name in _ADD_ELSEWHERE_CLASSES:
        child = fake_gtk.Label()
        with pytest.raises(NotImplementedError):
            getattr(fake_gtk, cls_name)().add(child)
        assert untouched(child), cls_name
    for container, args in (
        (fake_gtk.ActionBar(), (fake_gtk.Label(),)),
        (fake_gtk.FlowBox(), (fake_gtk.Label(), -1)),
    ):
        with pytest.raises(NotImplementedError):
            (container.pack_start if len(args) == 1 else container.insert)(*args)
        assert untouched(args[0])
    for cls_name in ("Box", "Window", "MenuButton", "Revealer", "Stack", "Grid", "HeaderBar"):
        container, child = getattr(fake_gtk, cls_name)(), fake_gtk.Label()
        container.add(child)
        assert child.get_parent() is container, cls_name
        if cls_name != "MenuButton":
            assert container.get_children() == [child], cls_name
    menu, toolbar = fake_gtk.Menu(), fake_gtk.Toolbar()
    menu.add(fake_gtk.MenuItem())
    toolbar.add(fake_gtk.ToolButton())
    palette, group = fake_gtk.ToolPalette(), fake_gtk.ToolItemGroup()
    palette.add(group)
    group.add(fake_gtk.ToolButton())
    assert [len(w.get_children()) for w in (menu, toolbar, palette, group)] == [1, 1, 1, 1]

    # GTK refuses a child of another class with a critical warning, and a
    # third child of a Gtk.Paned with a warning, and adds nothing: the
    # stand-in raises
    for container, child in (
        (fake_gtk.MenuBar(), fake_gtk.Label()),
        (menu, fake_gtk.Label()),
        (toolbar, fake_gtk.Label()),
        (group, fake_gtk.Label()),
        (palette, fake_gtk.Label()),
        (palette, fake_gtk.ToolButton()),
    ):
        with pytest.raises(AssertionError):
            container.add(child)
        assert untouched(child)
    with pytest.raises(AssertionError):
        menu.insert(fake_gtk.Label(), 0)
    paned, first, second = fake_gtk.Paned(), fake_gtk.Label(), fake_gtk.Label()
    paned.add(first)
    paned.add(second)
    with pytest.raises(AssertionError):
        paned.add(fake_gtk.Label())
    assert paned.get_children() == [first, second]


###########################################
# The stand-ins of virt-manager objects   #
###########################################


class _Listener:
    """An object whose methods handle signals"""

    def __init__(self):
        self.seen = []

    def changed(self, *args):
        self.seen.append(args)


def test_bluevm_ui_stand_in_conn():
    """
    FakeConn and FakeDomain: the real status methods of vmmDomain on the
    stand-in, the VMs of a connection with "vm-added" and "vm-removed",
    and disconnect_by_obj() like vmmGObject, which disconnects only the
    methods of the object
    """
    conn = _FakeConn("active")
    vm = gtkstub.FakeDomain(conn, "win11", "uuid-1")
    assert vm.conn is conn
    assert (vm.get_name(), vm.get_uuid()) == ("win11", "uuid-1")
    assert vm.status() == libvirt.VIR_DOMAIN_SHUTOFF
    assert vm.is_shutoff()
    assert not vm.is_active()
    gtkstub.set_domain_state(vm, libvirt.VIR_DOMAIN_RUNNING)
    assert vm.is_active()
    # vmmDomain counts NOSTATE as running
    gtkstub.set_domain_state(vm, libvirt.VIR_DOMAIN_NOSTATE)
    assert vm.status() == libvirt.VIR_DOMAIN_RUNNING
    with pytest.raises(NotImplementedError):
        vm.get_xmlobj()
    with pytest.raises(AttributeError):
        getattr(vm, "bogus")

    log = _SignalLog()
    log.watch(conn, "vm-added", "conn")
    log.watch(conn, "vm-removed", "conn")
    other = gtkstub.FakeDomain(conn, "other", "uuid-2", libvirt.VIR_DOMAIN_RUNNING)
    gtkstub.add_vm(conn, vm)
    gtkstub.add_vm(conn, other)
    assert log.take() == [("conn", "vm-added", vm), ("conn", "vm-added", other)]
    assert conn.list_vms() == [vm, other]
    # A new list on each call, like the one of vmmConnection
    conn.list_vms().clear()
    assert conn.list_vms() == [vm, other]
    assert conn.get_vm_by_name("other") is other
    assert conn.get_vm_by_name("bogus") is None
    gtkstub.remove_vm(conn, vm)
    assert log.take() == [("conn", "vm-removed", vm)]
    assert conn.list_vms() == [other]
    conn.schedule_priority_tick(pollvm=True)
    assert _rec(conn).priority_ticks == [{"pollvm": True}]
    with pytest.raises(TypeError):
        conn.schedule_priority_tick(True)  # pylint: disable=too-many-function-args
    # A method of vmmConnection that the stand-in lacks, and one that
    # vmmConnection lacks too
    with pytest.raises(NotImplementedError):
        conn.get_net_by_name("default")
    with pytest.raises(AttributeError):
        getattr(conn, "get_vm")

    # disconnect_by_obj(): the methods of the object only
    owner = _Listener()
    stranger = _Listener()
    handle = vm.connect("state-changed", owner.changed)
    vm.connect("state-changed", stranger.changed)
    log.watch(vm, "state-changed", "vm")
    vm.disconnect_by_obj(owner)
    gtkstub.set_domain_state(vm, libvirt.VIR_DOMAIN_SHUTOFF)
    assert (owner.seen, stranger.seen) == ([], [(vm,)])
    assert log.take() == [("vm", "state-changed")]
    with pytest.raises(ValueError):
        vm.disconnect(handle)
    vm.disconnect_by_obj(log)
    gtkstub.set_domain_state(vm, libvirt.VIR_DOMAIN_RUNNING)
    assert log.take() == []
    assert len(stranger.seen) == 2
    # A handler that an earlier one disconnects does not run
    late = _Listener()

    def drop_late(src):
        src.disconnect_by_obj(late)

    vm.connect("state-changed", drop_late)
    vm.connect("state-changed", late.changed)
    gtkstub.set_domain_state(vm, libvirt.VIR_DOMAIN_SHUTOFF)
    assert late.seen == []
    assert len(stranger.seen) == 3


def test_bluevm_ui_stand_in_err(monkeypatch):
    """
    FakeErr: each method binds the arguments of the real vmmErrorDialog
    method and records what the dialog shows, compared with the real
    show_err(), warn_chkbox() and err_chkbox() on a stand-in dialog; a
    question returns its scripted answer and fails the test without one
    """
    shown = []

    class _Dialog:
        """Stand-in for the dialog of the real vmmErrorDialog"""

        def __init__(self, parent, flags, message_type, buttons):
            self.kind = (parent, flags, message_type, buttons)

        def show_dialog(
            self, primary_text, secondary_text="", title="", details="", chktext="", modal=True
        ):
            # FakeErr records no modality
            del modal
            shown.append((self.kind, primary_text, secondary_text, title, details, chktext))
            return [True, False] if chktext else False

    monkeypatch.setattr(vmmerror, "_errorDialog", _Dialog)

    for args, kwargs in (
        (("Summary",), {}),
        (("Failed",), {"details": "Leftover: /tmp/x"}),
        (("Failed",), {"details": "Failed: /tmp/x"}),
        (("Failed",), {"details": RuntimeError("boom")}),
        (("Failed", "Details"), {"title": "Title"}),
        (("Note",), {"details": "x", "dialog_type": Gtk.MessageType.WARNING}),
        (("Failed",), {"details": "Long text", "text2": "Why"}),
    ):
        fake = _FakeErr()
        assert fake.show_err(*args, **kwargs) is False
        vmmerror.vmmErrorDialog.show_err(fake, *args, **kwargs)
        _kind, summary, text2, title, details, _chktext = shown.pop()
        call = ("show_err", summary, details, title) + ((text2,) if "text2" in kwargs else ())
        assert _rec(fake).calls == [call], (args, kwargs)
    # The traceback of the exception being handled
    fake = _FakeErr()
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        fake.show_err("Failed")
        vmmerror.vmmErrorDialog.show_err(fake, "Failed")
    details = shown.pop()[4]
    assert _rec(fake).calls == [("show_err", "Failed", details, "")]
    assert "RuntimeError: boom" in details
    # What the stand-in does not record
    with pytest.raises(NotImplementedError):
        fake.show_err("x", buttons=Gtk.ButtonsType.OK)
    with pytest.raises(NotImplementedError):
        fake.show_info("x", widget=_FakeObject(Gtk.Label))
    with pytest.raises(NotImplementedError):
        fake.show_info("x", buttons=Gtk.ButtonsType.CLOSE)

    # Checkbox dialogs: the buttons that the dialog shows, and [response,
    # checked] with a checkbox text
    for method, kwargs, answer in (
        ("warn_chkbox", {"chktext": "Do not ask"}, (True, False)),
        ("warn_chkbox", {}, False),
        ("err_chkbox", {"chktext": "x", "buttons": Gtk.ButtonsType.YES_NO}, (True, False)),
        ("err_chkbox", {"text2": "Why"}, False),
    ):
        fake = _FakeErr(answers=[(method, answer)])
        result = getattr(fake, method)("Text", **kwargs)
        real = getattr(vmmerror.vmmErrorDialog, method)(fake, "Text", **kwargs)
        assert result == real, (method, kwargs)
        (_parent, _flags, _type, buttons), text1, text2, _title, _details, chktext = shown.pop()
        assert _rec(fake).calls == [(method, text1, text2, chktext, buttons)], (method, kwargs)
    with pytest.raises(TypeError):
        _FakeErr().warn_chkbox("Text", title="Title")

    # Every method binds the arguments of the real one, and a refused call
    # is not recorded
    fake = _FakeErr()
    for method in ("val_err", "show_err", "show_info", "yes_no", "ok_cancel"):
        with pytest.raises(TypeError):
            getattr(fake, method)()
        with pytest.raises(TypeError):
            getattr(fake, method)("Text", bogus=1)
    assert _rec(fake).calls == []
    # The scripted answers, the defaults of the real signatures, and the
    # real chkbox_helper()
    fake = _FakeErr(
        answers=[
            ("yes_no", True),
            ("ok_cancel", False),
            ("warn_chkbox", (True, True)),
        ]
    )
    assert fake.val_err("Bad", "Fix it") is False
    assert fake.yes_no("Really?") is True
    assert fake.ok_cancel("Sure?", "Details") is False
    prompts = []
    assert fake.chkbox_helper(lambda: True, prompts.append, "Go on?") is True
    assert prompts == [False]
    assert fake.show_info("Done") is False
    assert _rec(fake).calls == [
        ("val_err", "Bad", "Fix it", "Input Error"),
        ("yes_no", "Really?", None, None),
        ("ok_cancel", "Sure?", "Details", None),
        ("warn_chkbox", "Go on?", None, "Don't ask me again", Gtk.ButtonsType.YES_NO),
        ("show_info", "Done", None, ""),
    ]
    assert _rec(fake).answers == []
    title = inspect.signature(vmmerror.vmmErrorDialog.val_err).parameters["title"].default
    assert title == "Input Error"
    # A question without its answer fails the test, whatever the code under
    # test catches
    assert not issubclass(pytest.fail.Exception, Exception)
    for answers, method, kwargs in (
        ([], "yes_no", {}),
        ([("ok_cancel", True)], "yes_no", {}),
        ([("yes_no", "yes")], "yes_no", {}),
        ([("warn_chkbox", True)], "warn_chkbox", {"chktext": "x"}),
        ([("warn_chkbox", (True, True, True))], "warn_chkbox", {"chktext": "x"}),
        ([("err_chkbox", (True, "yes"))], "err_chkbox", {"chktext": "x"}),
        ([("warn_chkbox", (True, True))], "warn_chkbox", {}),
    ):
        with pytest.raises(pytest.fail.Exception):
            getattr(_FakeErr(answers=answers), method)("Q", **kwargs)
    # Names of the real class that the stand-in lacks
    with pytest.raises(NotImplementedError):
        _FakeErr().browse_local("Title")
    with pytest.raises(AttributeError):
        getattr(_FakeErr(), "bogus")


def test_bluevm_ui_stand_in_config(monkeypatch):
    """
    FakeConfig: the real get_perms_fix_ignore() and add_perms_fix_ignore()
    of vmmConfig on stand-in settings, which give copies like GSettings;
    install_config() gives it to every stand-in window
    """
    config = gtkstub.FakeConfig()
    assert config.get_perms_fix_ignore() == []
    config.add_perms_fix_ignore(["/a", "/b"])
    config.add_perms_fix_ignore(["/b", "/c"])
    assert config.get_perms_fix_ignore() == ["/a", "/b", "/c"]
    config.get_perms_fix_ignore().append("/x")
    assert config.get_perms_fix_ignore() == ["/a", "/b", "/c"]
    with pytest.raises(TypeError):
        config.add_perms_fix_ignore()
    with pytest.raises(NotImplementedError):
        config.get_confirm_forcepoweroff()
    assert gtkstub.FakeConfig({"/paths/perms-fix-ignore": ["/y"]}).get_perms_fix_ignore() == ["/y"]

    ui = _FakeGObjectUI(None, None)
    with pytest.raises(AssertionError, match="install_config"):
        getattr(ui, "config")
    installed = gtkstub.install_config(monkeypatch)
    assert ui.config is installed
    assert _FakeGObjectUI(None, None).config is installed


def test_bluevm_ui_stand_in_async_jobs(monkeypatch):
    """
    FakeAsyncJob: the arguments of the real vmmAsyncJob, the callback runs
    through the real cb_wrapper() when the test says so, and
    simple_async_noshow() finishes through the real _simple_async_done_cb(),
    which calls finish_cb() after an error too (T-02)
    """
    real_class = vmmasyncjob.vmmAsyncJob
    module = types.ModuleType("bluevm_page")
    module.vmmAsyncJob = real_class
    jobs = gtkstub.install_async_jobs(monkeypatch, module)
    assert vmmasyncjob.vmmAsyncJob is gtkstub.FakeAsyncJob
    assert module.vmmAsyncJob is gtkstub.FakeAsyncJob
    finished = []

    def finish(error, details, *args):
        finished.append((error, details, args))

    def work(asyncjob, *values):
        assert isinstance(asyncjob, gtkstub.FakeAsyncJob)
        finished.append(("work",) + values)

    def failing(*_ignore):
        raise RuntimeError("boom")

    def own_error(asyncjob):
        asyncjob.set_error("Could not create", "Left over: /tmp/x")

    with pytest.raises(TypeError):
        gtkstub.FakeAsyncJob(work, [1], finish, [])
    # The real one adds the arguments to a list
    with pytest.raises(TypeError):
        gtkstub.FakeAsyncJob(work, (1,), finish, [], "Title", "Text", None)
    job = gtkstub.FakeAsyncJob(work, [1, 2], finish, ["x"], "Title", "Text", None)
    assert not job.can_cancel()
    assert job.show_progress
    assert job.get_meter() is job.get_meter()
    job.run()
    assert jobs == [job]
    # A job runs only after install_recorders(), like a worker
    with pytest.raises(AssertionError, match="install_recorders"):
        gtkstub.run_job(jobs)
    assert jobs == [job]
    gtkstub.install_recorders(monkeypatch)
    assert not finished
    gtkstub.run_job(jobs)
    assert finished == [("work", 1, 2), (None, None, ("x",))]
    assert jobs == []
    cancel = gtkstub.FakeAsyncJob(
        work, [], finish, [], "Title", "Text", None, show_progress=False, cancel_cb=(print, 1)
    )
    assert cancel.can_cancel()
    assert not cancel.show_progress
    assert (cancel.cancel_cb, cancel.cancel_args) == (print, [cancel, 1])

    del finished[:]
    for callback, error in ((failing, "boom"), (own_error, "Could not create")):
        gtkstub.FakeAsyncJob(callback, [], finish, [], "Title", "Text", None).run()
        gtkstub.run_job(jobs)
        assert len(finished) == 1, finished
        got, details, args = finished[0]
        del finished[:]
        assert (got, args) == (error, ())
        if callback is failing:
            assert details.startswith("Traceback (most recent call last):")
            assert "RuntimeError: boom" in details
        else:
            assert details == "Left over: /tmp/x"

    # simple_async_noshow(): errorcb gets the error, then finish_cb() runs
    parent = types.SimpleNamespace(topwin=None, err=_FakeErr())
    done = []

    def errorcb(error, details):
        done.append(("errorcb", error, "RuntimeError: boom" in details))

    def finish_cb():
        done.append(("finish",))

    gtkstub.FakeAsyncJob.simple_async_noshow(
        failing, [], parent, "Could not do it", errorcb=errorcb, finish_cb=finish_cb
    )
    assert len(jobs) == 1, jobs
    assert not jobs[0].show_progress
    gtkstub.run_job(jobs)
    assert done == [("errorcb", "boom", True), ("finish",)]
    # Without errorcb the parent shows the error with its details
    del done[:]
    gtkstub.FakeAsyncJob.simple_async_noshow(
        failing, [], parent, "Could not do it", finish_cb=finish_cb
    )
    gtkstub.run_job(jobs)
    assert done == [("finish",)]
    ((method, summary, details, title),) = _rec(parent.err).calls
    assert (method, summary, title) == ("show_err", "Could not do it: boom", "")
    assert "RuntimeError: boom" in details
    # simplecb=False: the callback gets the job too; simple_async() shows
    # the progress
    del finished[:]
    gtkstub.FakeAsyncJob.simple_async_noshow(work, [7], parent, "Intro", simplecb=False)
    gtkstub.FakeAsyncJob.simple_async(work, [8], parent, "Title", "Text", "Intro", simplecb=False)
    assert [job.show_progress for job in jobs] == [False, True]
    gtkstub.run_job(jobs)
    gtkstub.run_job(jobs)
    assert finished == [("work", 7), ("work", 8)]
    assert len(_rec(parent.err).calls) == 1


def test_bluevm_ui_stand_in_storage_browser(monkeypatch):
    """
    FakeStorageBrowser: the signatures of the real vmmStorageBrowser, its
    calls recorded, and the real _finish() when the user chooses a path
    """
    with pytest.raises(AssertionError, match="install_storage_browser"):
        gtkstub.FakeStorageBrowser(_FakeConn("active"))
    real_class = vmmstoragebrowse.vmmStorageBrowser
    module = types.ModuleType("bluevm_page")
    module.vmmStorageBrowser = real_class
    made = gtkstub.install_storage_browser(monkeypatch, module)
    assert vmmstoragebrowse.vmmStorageBrowser is gtkstub.FakeStorageBrowser
    assert module.vmmStorageBrowser is gtkstub.FakeStorageBrowser
    conn = _FakeConn("active")
    browser = module.vmmStorageBrowser(conn)
    assert made == [browser]
    chosen = []

    def finish(src, path):
        chosen.append((src, path))

    parent = _FakeObject(Gtk.Window)
    browser.set_browse_reason(browser.REASON_ISO_MEDIA)
    browser.set_vm_name("win11")
    browser.set_finish_cb(finish)
    browser.show(parent)
    gtkstub.choose_path(browser, "/var/lib/libvirt/images/win11.iso")
    assert chosen == [(browser, "/var/lib/libvirt/images/win11.iso")]
    assert _rec(browser).calls == [
        ("set_browse_reason", real_class.REASON_ISO_MEDIA),
        ("set_vm_name", "win11"),
        ("set_finish_cb", finish),
        ("show", parent),
        ("close",),
    ]
    for name in ("REASON_IMAGE", "REASON_ISO_MEDIA", "REASON_FLOPPY_MEDIA", "REASON_FS"):
        assert getattr(browser, name) == getattr(real_class, name)
    # Without a finish callback the browser only closes
    other = module.vmmStorageBrowser(conn)
    gtkstub.choose_path(other, "/x.iso")
    assert _rec(other).calls == [("close",)]
    assert len(chosen) == 1
    with pytest.raises(TypeError):
        browser.show()
    with pytest.raises(NotImplementedError):
        browser.widget("pool-list")


def test_bluevm_ui_stand_in_vmwindow(monkeypatch):
    """
    FakeVMWindow: virtManager.vmwindow aborts the process on import
    without a display, so the signatures of vmmVMWindow are read from its
    source with ast (T-01), and the stand-in goes into sys.modules for the
    import in a handler
    """
    path = os.path.join(utils.TOPDIR, "virtManager", "vmwindow.py")
    for name in ("get_instance", "__init__", "activate_console_page", "show"):
        params, decorators = gtkstub.ast_parameters(path, "vmmVMWindow", name)
        fake = inspect.getattr_static(gtkstub.FakeVMWindow, name)
        assert _parameters(fake) == params, name
        assert isinstance(fake, classmethod) == ("classmethod" in decorators), name
    with pytest.raises(LookupError):
        gtkstub.ast_parameters(path, "vmmVMWindow", "bogus")

    window_class = gtkstub.install_vmwindow(monkeypatch)
    from virtManager.vmwindow import vmmVMWindow

    assert vmmVMWindow is window_class
    conn = _FakeConn("active")
    vm = gtkstub.FakeDomain(conn, "win11", "uuid-1")
    other = gtkstub.FakeDomain(conn, "other", "uuid-2")
    win = vmmVMWindow.get_instance(None, vm)
    assert vmmVMWindow.get_instance(None, vm) is win
    assert vmmVMWindow.get_instance(None, other) is not win
    win.activate_console_page()
    win.show()
    assert _rec(window_class).calls == [
        ("get_instance", None, vm),
        ("get_instance", None, vm),
        ("get_instance", None, other),
        ("activate_console_page", vm),
        ("show", vm),
    ]
    with pytest.raises(TypeError):
        vmmVMWindow.get_instance(vm)  # pylint: disable=no-value-for-parameter
    # Each install starts afresh
    assert _rec(gtkstub.install_vmwindow(monkeypatch)).calls == []


def test_bluevm_ui_stand_in_workers(monkeypatch):
    """
    The worker guard (T-16): the registry lists every pure function that a
    GTK module calls and that reads libvirt or the host, each exists in its
    module, and no worker, job or recorder without a result reaches one
    """
    # The registry of FASE3-WIZARD 6.6 (worker guard)
    assert {module: set(names) for module, names in gtkstub.WORKER_FUNCTIONS.items()} == {
        "virtinst.bluevm.hostcheck": {"run_host_checks"},
        "virtinst.bluevm.provisioning": {
            "list_setup_vms",
            "evaluate_start_gate",
            "readiness_items",
            "start_vm",
            "force_off",
            "apply_finalization",
            "restore_setup_display",
            "discard_vm",
            "update_record",
            "reset_record",
            "read_record",
        },
        "virtinst.bluevm.wizard": {
            "refresh_pools",
            "gather_host_facts",
            "check_page",
            "build_preview",
            "create_vm",
            "find_access_problems",
            "fix_access",
            "suggest_vm_name",
            "suggest_volume_name",
        },
    }
    # test_bluevm_gtkguard.py reads the registry with ast, from the literal:
    # nothing changes it after that
    from tests import test_bluevm_gtkguard

    assert test_bluevm_gtkguard._worker_functions() == gtkstub.WORKER_FUNCTIONS
    # Each function of a module that exists is in it; a module of a later
    # slice joins when it exists
    assert gtkstub.MISSING_WORKERS == []
    names = sorted("%s.%s" % (module.__name__, name) for module, name in gtkstub.REAL_WORKERS)
    assert "virtinst.bluevm.hostcheck.run_host_checks" in names
    for module, name in gtkstub.REAL_WORKERS:
        assert name in gtkstub.WORKER_FUNCTIONS[module.__name__]

    ui = _FakeGObjectUI(None, None)
    ran = []
    ui._start_thread(target=ran.append, args=["x"])
    with pytest.raises(AssertionError, match="install_recorders"):
        _run_thread(ui)
    assert ran == []
    with pytest.raises(AssertionError, match="install_recorders"):
        gtkstub.run_job([])
    recorders = gtkstub.install_recorders(
        monkeypatch, {"hostcheck.run_host_checks": lambda conn, hostfs=None: ["result", conn]}
    )
    assert sorted(recorders) == sorted(
        "%s.%s" % (module.__name__.rsplit(".", 1)[-1], name)
        for module, name in gtkstub.REAL_WORKERS
    )
    _run_thread(ui)
    assert ran == ["x"]
    assert hostcheck.run_host_checks is recorders["hostcheck.run_host_checks"]
    assert hostcheck.run_host_checks("backend") == ["result", "backend"]
    # The arguments as the real signature binds them, with the defaults
    assert recorders["hostcheck.run_host_checks"].calls == [{"conn": "backend", "hostfs": None}]
    with pytest.raises(TypeError):
        hostcheck.run_host_checks()  # pylint: disable=no-value-for-parameter
    with pytest.raises(TypeError):
        hostcheck.run_host_checks("backend", bogus=1)  # pylint: disable=unexpected-keyword-arg
    assert len(recorders["hostcheck.run_host_checks"].calls) == 1
    with pytest.raises(AssertionError, match="No registry functions"):
        gtkstub.install_recorders(monkeypatch, {"bogus.function": print})

    # A recorder without a result fails the test, whatever the code under
    # test catches
    def sample(conn, name=None):
        return conn, name

    recorder = gtkstub.Recorder(sample)
    with pytest.raises(pytest.fail.Exception, match="sample"):
        recorder("c")
    assert recorder.calls == [{"conn": "c", "name": None}]
    with pytest.raises(TypeError):
        recorder()


def test_bluevm_ui_stand_in_worker_guard(monkeypatch):
    """
    The worker guard fails while any single registry function is the real
    one, not only while all are: each one on its own fails run_thread()
    and run_job() until its recorder is back
    """
    ui = _FakeGObjectUI(None, None)
    ran = []
    recorders = gtkstub.install_recorders(monkeypatch)
    gtkstub.check_workers()
    modules = {module.__name__ for module, _name in gtkstub.REAL_WORKERS}
    assert {"virtinst.bluevm.hostcheck", "virtinst.bluevm.provisioning"} <= modules
    for (module, name), real in gtkstub.REAL_WORKERS.items():
        key = "%s.%s" % (module.__name__.rsplit(".", 1)[-1], name)
        message = re.escape("call the real %s.%s: install_recorders()" % (module.__name__, name))
        monkeypatch.setattr(module, name, real)
        ui._start_thread(target=ran.append, args=[key])
        with pytest.raises(AssertionError, match=message):
            _run_thread(ui)
        with pytest.raises(AssertionError, match=message):
            gtkstub.run_job([])
        assert ran == []
        monkeypatch.setattr(module, name, recorders[key])
        _run_thread(ui)
        assert ran == [key]
        del ran[:]


def test_bluevm_ui_stand_in_worker_registry(monkeypatch, tmp_path):
    """
    The registry leaves out a module that does not exist yet (a later
    slice) and lists the names that a module lacks, but reports a module
    that fails on an import of its own instead of leaving it out
    """
    package = tmp_path / "bluevm_w3_registry"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "ready.py").write_text("def work(conn):\n    return conn\n\n\nVALUE = 1\n", "utf-8")
    (package / "broken.py").write_text("import bluevm_w3_registry_dependency\n", "utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        monkeypatch.setattr(
            gtkstub,
            "WORKER_FUNCTIONS",
            {
                "bluevm_w3_registry.ready": ("work", "VALUE", "absent"),
                "bluevm_w3_registry.later": ("work",),
            },
        )
        workers, missing = gtkstub._real_workers()
        ready = sys.modules["bluevm_w3_registry.ready"]
        assert workers == {(ready, "work"): ready.work}
        assert missing == ["bluevm_w3_registry.ready.VALUE", "bluevm_w3_registry.ready.absent"]
        assert "bluevm_w3_registry.later" not in sys.modules
        monkeypatch.setattr(gtkstub, "WORKER_FUNCTIONS", {"bluevm_w3_registry.broken": ("work",)})
        with pytest.raises(ModuleNotFoundError) as caught:
            gtkstub._real_workers()
        assert caught.value.name == "bluevm_w3_registry_dependency"
    finally:
        for name in list(sys.modules):
            if name == "bluevm_w3_registry" or name.startswith("bluevm_w3_registry."):
                del sys.modules[name]


def test_bluevm_ui_stand_in_worker_by_name(monkeypatch):
    """
    A GTK module that got a registry function by name keeps the real one,
    which no recorder replaces: the worker guard fails for it, wherever the
    module keeps it (FASE3-WIZARD 5.2 rule 2). The GTK modules of blueVM
    call them as module attributes.
    """
    ui = _FakeGObjectUI(None, None)
    ui._start_thread(target=list)
    gtkstub.install_recorders(monkeypatch)
    loaded = [name for name in sys.modules if name.startswith(gtkstub.GTK_PACKAGE + ".")]
    assert {"virtManager.bluevm.hostcheck", "virtManager.bluevm.menu"} <= set(loaded)
    assert "virtManager.bluevm.window" in loaded
    assert gtkstub.kept_workers() == []
    gtkstub.check_workers()
    real = gtkstub.REAL_WORKERS[(hostcheck, "run_host_checks")]
    worker = "virtinst.bluevm.hostcheck.run_host_checks"
    module = types.ModuleType("virtManager.bluevm.zz_by_name")
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def default(run=real):
        return run

    def kwdefault(*, run=real):
        return run

    class Page:
        worker_method = staticmethod(real)

        def handler(self, run=real):
            return self, run

        @staticmethod
        def build(run=real):
            return run

    class Holder:
        build = classmethod(real)
        value = property(real)

    class Outer:
        class Inner:
            run = staticmethod(real)

    @functools.wraps(real)
    def wrapped(*args, **kwargs):
        return real(*args, **kwargs)

    @functools.wraps(wrapped)
    def rewrapped(*args, **kwargs):
        return wrapped(*args, **kwargs)

    for cls in (Page, Holder, Outer, Outer.Inner):
        cls.__module__ = module.__name__
    for attr, value, where in (
        ("run_host_checks", real, "zz_by_name.run_host_checks"),
        ("run", real, "zz_by_name.run"),
        ("RUN", functools.partial(real, None), "zz_by_name.RUN"),
        ("ACTIONS", {"run": real}, "zz_by_name.ACTIONS"),
        ("STEPS", [print, real], "zz_by_name.STEPS"),
        ("default", default, "zz_by_name.default() (a default argument)"),
        ("kwdefault", kwdefault, "zz_by_name.kwdefault() (a default argument)"),
        ("Page", Page, "zz_by_name.Page.handler() (a default argument)"),
        ("PAIR", (print, real), "zz_by_name.PAIR"),
        ("KINDS", frozenset([real]), "zz_by_name.KINDS"),
        ("NAMES", {real: "Run"}, "zz_by_name.NAMES"),
        ("BOUND", types.MethodType(real, object()), "zz_by_name.BOUND"),
        ("Holder", Holder, "zz_by_name.Holder.build"),
        ("Outer", Outer, "zz_by_name.Outer.Inner.run"),
        ("WRAPPED", wrapped, "zz_by_name.WRAPPED"),
        ("REWRAPPED", rewrapped, "zz_by_name.REWRAPPED"),
        (
            "NESTED",
            staticmethod(functools.partial(types.MethodType(rewrapped, object()), None)),
            "zz_by_name.NESTED",
        ),
    ):
        monkeypatch.setattr(module, attr, value, raising=False)
        expected = ["virtManager.bluevm.%s keeps the real %s" % (where, worker)]
        if attr == "Page":
            expected += [
                "virtManager.bluevm.zz_by_name.Page.worker_method keeps the real %s" % worker,
                "virtManager.bluevm.zz_by_name.Page.build() (a default argument) keeps the real "
                "%s" % worker,
            ]
        if attr == "Holder":
            expected += ["virtManager.bluevm.zz_by_name.Holder.value keeps the real %s" % worker]
        assert sorted(gtkstub.kept_workers()) == sorted(expected), attr
        with pytest.raises(AssertionError, match=re.escape("5.2 rule 2")):
            _run_thread(ui)
        with pytest.raises(AssertionError, match=re.escape(expected[0])):
            gtkstub.run_job([])
        monkeypatch.delattr(module, attr)
    assert gtkstub.kept_workers() == []
    # The package module itself
    package = sys.modules[gtkstub.GTK_PACKAGE]
    monkeypatch.setattr(package, "RUN", real, raising=False)
    assert gtkstub.kept_workers() == ["virtManager.bluevm.RUN keeps the real %s" % worker]
    with pytest.raises(AssertionError, match=re.escape("5.2 rule 2")):
        _run_thread(ui)
    monkeypatch.delattr(package, "RUN")
    assert gtkstub.kept_workers() == []
    # A registry function that a decorator of functools.wraps() wrapped is
    # found as it is
    with monkeypatch.context() as patch:
        patch.setitem(gtkstub.REAL_WORKERS, (hostcheck, "decorated"), wrapped)
        patch.setattr(module, "KEPT", wrapped, raising=False)
        assert gtkstub.kept_workers() == [
            "virtManager.bluevm.zz_by_name.KEPT keeps the real "
            "virtinst.bluevm.hostcheck.decorated"
        ]
    assert gtkstub.kept_workers() == []
    # The recorder itself, a module outside the package and a class of
    # another module are no by-name copies
    monkeypatch.setattr(module, "run", hostcheck.run_host_checks, raising=False)
    other = types.ModuleType("virtManager.bluevmx")
    other.run = real
    monkeypatch.setitem(sys.modules, other.__name__, other)
    imported = type("Imported", (), {"run": staticmethod(real), "__module__": "virtinst.bluevm.x"})
    monkeypatch.setattr(module, "Imported", imported, raising=False)
    assert gtkstub.kept_workers() == []
    _run_thread(ui)


###########################
# Host Check page: texts  #
###########################


def test_bluevm_ui_shared_texts():
    # The status line and the status names come from the GTK-free
    # virtinst.bluevm.hostcheck, where tests/test_bluevm_hostcheck.py tests
    # them (HC-UI-1): the page must not keep copies of its own
    assert uihostcheck.summarize is hostcheck.summarize
    assert uihostcheck.status_text is hostcheck.status_text


def test_bluevm_ui_status_icons():
    def theme_with(*names):
        return lambda name: name in names

    choose = uihostcheck.choose_icon_name
    assert choose(OK, theme_with("emblem-default", "object-select-symbolic")) == "emblem-default"
    # Adwaita 45 and later has no emblem-default
    assert choose(OK, theme_with("object-select-symbolic")) == "object-select-symbolic"
    assert choose(WARNING, theme_with("dialog-warning")) == "dialog-warning"
    assert choose(ERROR, theme_with("dialog-error-symbolic")) == "dialog-error-symbolic"
    # No icon of the status in the theme: the preferred name
    assert choose(INFO, theme_with()) == "dialog-information"
    # Unknown statuses get the information icons
    assert choose("bogus", theme_with("dialog-information")) == "dialog-information"


def test_bluevm_ui_row_texts():
    detail = "d < e & 'f' \"g\"\nsecond line"
    result = _result(WARNING, title="A & B <c>", detail=detail, advice="h > i & <j>")
    markup = uihostcheck.result_markup(result)
    assert markup == (
        "d &lt; e &amp; &apos;f&apos; &quot;g&quot;\nsecond line\n"
        "<i>How to fix: h &gt; i &amp; &lt;j&gt;</i>"
    )
    # Valid Pango markup that shows the text as it is. The text is the
    # second to last item: some PyGObject versions also return the boolean.
    shown = Pango.parse_markup(markup, -1, "\0")[-2]
    assert shown == detail + "\nHow to fix: h > i & <j>"

    # Screen readers get the status and title as the row name, and the
    # detail and advice as its description (HC-UI-6)
    assert uihostcheck.accessible_name(result) == "Warning: A & B <c>"
    assert uihostcheck.accessible_description(result) == shown

    plain = _result(OK, detail="KVM works.")
    assert uihostcheck.result_markup(plain) == "KVM works."
    assert uihostcheck.accessible_description(plain) == "KVM works."
    empty = _result(INFO, detail=None)
    assert uihostcheck.result_markup(empty) == ""
    assert uihostcheck.accessible_description(empty) == ""


def test_bluevm_ui_inactive_text():
    assert uihostcheck.inactive_text(False) == _NOT_ACTIVE
    # The connection is being opened: no need to connect it (HC-UI-5)
    assert uihostcheck.inactive_text(True) == _CONNECTING


##########################
# Host Check page: rows  #
##########################


def test_bluevm_ui_result_row(monkeypatch):
    """The real _build_row() on stand-in widgets"""
    monkeypatch.setattr(uihostcheck, "Gtk", _FakeGtk(icons=("dialog-warning-symbolic",)))
    result = CheckResult("vfio", WARNING, "A & B", "vfio-pci is not loaded.", "Load it.")
    row = uihostcheck._build_row(result)

    # Screen readers announce the status and title of a focused row and read
    # the detail and advice as its description (HC-UI-6)
    assert _rec(row).cls is Gtk.ListBoxRow
    accessible = _rec(row).accessible
    assert _last(accessible, "set_name") == (uihostcheck.accessible_name(result),)
    description = uihostcheck.accessible_description(result)
    assert description == "vfio-pci is not loaded.\nHow to fix: Load it."
    assert _last(accessible, "set_description") == (description,)
    assert _last(row, "set_name") == ("vfio",)
    # Shown with everything in it: the list shows its rows, but not what
    # is in them. Neither activatable nor selectable: the list has no
    # selection.
    assert _visible(row)
    assert _hidden(row) == []
    assert _last(row, "set_activatable") == (False,)
    assert _last(row, "set_selectable") == (False,)

    (box,) = _children(row)
    icon, textbox = _children(box)
    title, text = _children(textbox)
    # The status icon that the icon theme has, named for screen readers
    assert _rec(icon).args == ("dialog-warning-symbolic", Gtk.IconSize.LARGE_TOOLBAR)
    assert _last(_rec(icon).accessible, "set_name") == ("Warning",)
    # The status name is the tooltip of the icon as well
    assert _last(icon, "set_tooltip_text") == ("Warning",)
    assert _last(title, "set_markup") == ("<b>A &amp; B</b>",)
    # The detail and advice can be selected, to copy a command
    assert _last(text, "set_markup") == (uihostcheck.result_markup(result),)
    assert _last(text, "set_selectable") == (True,)
    # The title and the text start at the left and wrap long lines, between
    # words or inside a long word such as a path
    for label in (title, text):
        assert _last(label, "set_xalign") == (0,)
        assert _last(label, "set_line_wrap") == (True,)
        assert _last(label, "set_line_wrap_mode") == (Pango.WrapMode.WORD_CHAR,)


def test_bluevm_ui_list_header(monkeypatch):
    """The real header function of the result list: a line between two rows"""
    monkeypatch.setattr(uihostcheck, "Gtk", _FakeGtk())
    first = _FakeObject(Gtk.ListBoxRow)
    second = _FakeObject(Gtk.ListBoxRow)
    uihostcheck._list_header_cb(first, None)
    assert _last(first, "set_header") == (None,)

    uihostcheck._list_header_cb(second, first)
    (separator,) = _last(second, "set_header")
    assert _rec(separator).cls is Gtk.Separator
    # show_all() of the list does not show the headers of its rows
    assert _visible(separator)
    # GTK calls the function again when rows change: the row keeps its line
    uihostcheck._list_header_cb(second, first)
    assert _count(second, "set_header") == 1


#################################################
# Host Check page: connection state and results #
#################################################


def test_bluevm_ui_conn_states(monkeypatch):
    """The real state handling of the page and the real helpers it calls"""
    inactive = (False, "dialog-information", _NOT_ACTIVE, False)
    connecting = (False, "dialog-information", _CONNECTING, False)
    checking = (True, None, _CHECKING, False)
    page = _new_page(monkeypatch, _FakeConn("active"))
    page._show_results([_result(WARNING)])

    # Disconnected: the status line says so and the results go
    assert _change_state(page, "disconnected") == inactive
    assert _rows(page) == []
    # Connecting again: the text changes too (HC-UI-5)
    assert _change_state(page, "connecting") == connecting
    # state-changed without a new state (a new connection name, for example)
    assert _change_state(page, "connecting") == connecting
    # Active again: the checks of the shown window run
    assert _change_state(page, "active") == checking
    assert len(page._threads) == 1
    # state-changed while active: no second run
    assert _change_state(page, "active") == checking
    assert len(page._threads) == 1
    assert not page._run_pending
    # A failed connection attempt
    assert _change_state(page, "connecting") == connecting
    assert _change_state(page, "disconnected") == inactive

    # The checks of a hidden window run when it is shown, not before
    hidden = _new_page(monkeypatch, _FakeConn("connecting"), visible=False)
    before = _status(hidden)
    assert _change_state(hidden, "active") == before
    assert not hidden._threads
    assert _change_state(hidden, "disconnected") == inactive


def test_bluevm_ui_page_init(monkeypatch):
    """The real vmmBlueVMHostCheck.__init__() on a stand-in builder"""
    # Opened while the connection is not active: the status line says so,
    # and whether it is being connected (HC-UI-5)
    disconnected = _new_page(monkeypatch, _FakeConn("disconnected"))
    assert _status(disconnected) == (False, "dialog-information", _NOT_ACTIVE, False)
    connecting = _new_page(monkeypatch, _FakeConn("connecting"))
    assert _status(connecting) == (False, "dialog-information", _CONNECTING, False)

    # Active: nothing to show yet, the window runs the checks when it is
    # shown
    conn = _FakeConn("active")
    page = _new_page(monkeypatch, conn)
    assert _status(page) == (False, None, None, True)
    # The .ui file shows everything but the offer to check as root, the
    # spinner and the status icon
    assert _hidden(page.top_box) == [
        page.widget("hostcheck-root-box"),
        page.widget("hostcheck-spinner"),
        page.widget("hostcheck-status-icon"),
    ]
    assert not page._threads
    assert page.top_box is page.widget("hostcheck-top-box")
    resultlist = page.widget("hostcheck-list")
    assert _last(resultlist, "set_header_func") == (uihostcheck._list_header_cb, None)
    # The page follows the state of the connection
    assert _rec(conn).signals == {"state-changed": [page._conn_state_changed_cb]}
    # Run Again fetches the host capabilities again: the host may have
    # changed since the connection was opened
    _emit(page.widget("hostcheck-run"), "clicked")
    assert _rec(conn).caps_invalidated == 1
    assert len(page._threads) == 1


def test_bluevm_ui_show_results(monkeypatch):
    """The real _show_results() and _build_row() on stand-in widgets"""
    page = _new_page(monkeypatch, _FakeConn("active"))
    page._show_results([CheckResult("kvm", ERROR, "KVM", "No KVM.")])
    old_rows = _children(page.widget("hostcheck-list"))
    results = [
        CheckResult("kvm", OK, "KVM", "KVM works."),
        CheckResult("nested", INFO, "Nested", "Not checked."),
    ]
    page._show_results(results)

    assert page._results is results
    # The rows of the results replace the old ones
    assert _rows(page) == ["OK: KVM", "Information: Nested"]
    assert [_rec(row).parent for row in old_rows] == [None]
    # The status line is the one of summarize(): a check that was not run
    # is no pass (HC-UI-1)
    status, text = hostcheck.summarize(results)
    assert status == INFO
    assert _status(page) == (False, "dialog-information", text, True)


def test_bluevm_ui_page_run(monkeypatch):
    """
    Host Check runs on the real methods of the page: run_checks(), the
    worker, _checks_done_cb() and the helpers that show the results and the
    status line (HC-UI-1, HC-UI-8). run_host_checks() is a stand-in, and the
    worker thread and the idle callback run when the test says so. GLib
    calls an idle callback again while it returns a true value: after each
    run of _checks_done_cb() no callback may be left.
    """
    conn = _FakeConn("active")
    page = _new_page(monkeypatch, conn)
    results = [
        CheckResult("kvm", OK, "KVM", "KVM works."),
        CheckResult("iommu", WARNING, "IOMMU", "The IOMMU is off.", "Turn it on."),
    ]
    backends = []
    failures = []

    def run_host_checks(backend):
        backends.append(backend)
        if failures:
            raise failures.pop()
        return results

    monkeypatch.setattr(hostcheck, "run_host_checks", run_host_checks)
    checking = (True, None, _CHECKING, False)
    done = (False, "dialog-warning", hostcheck.summarize(results)[1], True)

    page.run_checks()
    # Busy: no status icon, the spinner turns and Run Again waits
    assert _status(page) == checking
    _run_thread(page)
    assert backends == [_rec(conn).backend]
    # The results show in the main loop, not in the worker thread
    assert _status(page) == checking
    assert _rows(page) == []
    _run_idle(page)
    assert not page._idles
    # Every result, and the status line of summarize() (HC-UI-1)
    assert _rows(page) == ["OK: KVM", "Warning: IOMMU"]
    assert _status(page) == done
    assert page._results is results
    # The rows show with everything in them, the spinner does not. Root
    # would see no more: this is no connection to this computer.
    assert _hidden(page.top_box) == [
        page.widget("hostcheck-root-box"),
        page.widget("hostcheck-spinner"),
    ]

    # Run Again: the old results go while the checks run
    _emit(page.widget("hostcheck-run"), "clicked")
    assert _status(page) == checking
    assert _rows(page) == []
    assert page._results is None
    # A run asked for while the worker runs starts when the worker returns,
    # instead of the results of the worker (HC-UI-8)
    page.run_checks()
    assert len(page._threads) == 1
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert len(page._threads) == 1
    assert _status(page) == checking
    assert _rows(page) == []
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert _status(page) == done
    assert len(_rows(page)) == 2

    # Disconnected while the worker runs: its results are dropped (HC-UI-8)
    page.run_checks()
    inactive = _change_state(page, "disconnected")
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert _status(page) == inactive == (False, "dialog-information", _NOT_ACTIVE, False)
    assert _rows(page) == []

    # A failed run: the status line says why
    failures.append(RuntimeError("no libvirt"))
    _change_state(page, "active")
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert _status(page) == (False, "dialog-error", "The Host Check failed: no libvirt", True)
    assert _rows(page) == []

    # Disconnected and active again while the worker runs: the new
    # connection asks for a run, which starts when the worker returns, and
    # the results of the worker are dropped. The page must not stay busy
    # without a worker (HC-UI-8).
    page.run_checks()
    _change_state(page, "disconnected")
    assert _change_state(page, "active") == checking
    assert len(page._threads) == 1
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert len(page._threads) == 1
    assert _status(page) == checking
    assert _rows(page) == []
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert _status(page) == done
    assert len(_rows(page)) == 2

    # A run asked for while the worker runs goes with a disconnect. Active
    # again while the window is hidden: the returning worker starts no run,
    # the window runs the checks when it is shown (HC-UI-8)
    page.run_checks()
    page.run_checks()
    assert _change_state(page, "disconnected") == inactive
    page.topwin.hide()
    assert _change_state(page, "active") == inactive
    _run_thread(page)
    _run_idle(page)
    assert not page._idles
    assert not page._threads
    assert _status(page) == inactive
    assert _rows(page) == []
    page.topwin.show()

    # Cleaned up (the real cleanup()) while the worker runs: nothing is
    # shown any more
    page.run_checks()
    _run_thread(page)
    status = page.widget("hostcheck-status")
    page.cleanup()
    calls = len(_rec(status).calls)
    _run_idle(page)
    assert not page._idles
    assert len(_rec(status).calls) == calls
    assert not page._threads
    assert not _rec(conn).signals["state-changed"]


def test_bluevm_ui_run_inactive(monkeypatch):
    """
    run_checks() while the connection is not active, as when the blueVM
    window of a disconnected connection is shown: the status line says so
    and no worker starts (HC-UI-5)
    """
    for state, text in (("disconnected", _NOT_ACTIVE), ("connecting", _CONNECTING)):
        inactive = (False, "dialog-information", text, False)
        win = _new_window(monkeypatch, _FakeConn(state))
        page = win._hostcheck
        win.show()
        assert _status(page) == inactive
        assert not page._threads
        # A later run, Run Again for example, starts nothing either
        page.run_checks()
        assert _status(page) == inactive
        assert not page._threads
        assert _rows(page) == []


################################
# Host Check page: bluevm-host #
################################

_TXID = "20261221T101500Z-install-hooks-0001"
_ASK_CHECK = (
    "Enter the administrator password in the window that opens, or cancel that window. "
    "The check only reads."
)
_NO_PKEXEC = (
    "blueVM is running from a source tree; set BLUEVM_DEV_PKEXEC=1 to run this checkout as root."
)


def _offer(action, check_id="check", title="Title", advice="Advice.", note=False):
    """A result that names the command ``action`` of bluevm-host"""
    return CheckResult(check_id, WARNING, title, "Detail.", advice, action, note)


def _answer(code, **fields):
    """An answer of bluevm-host for a FakeSpawn: exit status ``code`` and a JSON object"""
    return code, json.dumps(dict(fields, format=hostcli.JSON_FORMAT)), ""


def _failed(message, code=hostcli.EXIT_ERROR, **fields):
    """The answer of a run of bluevm-host that ended with the error ``message``"""
    return _answer(code, error={"code": "error", "message": message}, **fields)


def _checked(results, complete=True):
    """What "bluevm-host check --json" answers: ``complete`` is True for root"""
    fields = hostcli.check_json(results)
    return _answer(hostcli.check_exit_code(results), complete_view=complete, **fields)


class _NoJournal:
    """The HostFS of a computer on which bluevm-host has changed nothing"""

    def read_bytes(self, hostpath):
        raise FileNotFoundError(hostpath)


class _LocalPage:
    """
    The Host Check page of a local connection, and the dialog of its Fix
    buttons. bluevm-host runs through a FakeSpawn: on the fake host of
    ``env``, or with ``answers``. The page itself finds the results ``own``.
    """

    def __init__(self, monkeypatch, env=None, answers=(), own=None):
        self.page = _new_page(monkeypatch, _FakeConn("active"))
        self.engine = uiwindow.vmmEngine.get_instance()
        self.own = [CheckResult("kvm", OK, "KVM", "KVM works.")] if own is None else own
        self.spawn = fakes.FakeSpawn(env, answers)
        monkeypatch.setattr(hostclient, "default_spawn", self.spawn)
        # Else nothing in a checkout may run as root
        monkeypatch.setenv("BLUEVM_DEV_PKEXEC", "1")
        # The HostFS of a real local connection reads this computer
        monkeypatch.setattr(hostfs, "local_hostfs", lambda conn: object())
        user = (lambda: fakes.user_env(env).hostfs) if env else _NoJournal
        monkeypatch.setattr(uihostsetup, "HostFS", user)
        monkeypatch.setattr(hostcheck, "run_host_checks", self._run_host_checks)
        # The calls of a text buffer that the stand-ins do not model
        for name, method in (
            ("set_text", lambda _buffer, _text, _length: None),
            ("get_start_iter", lambda _buffer: "start"),
            ("place_cursor", lambda _buffer, _where: None),
        ):
            monkeypatch.setitem(gtkstub._METHODS, (Gtk.TextBuffer, name), method)

    def _run_host_checks(self, conn, **kwargs):
        if kwargs:
            # bluevm-host in this process, with the HostFS of the fake host
            return gtkstub.REAL_WORKERS[hostcheck, "run_host_checks"](conn, **kwargs)
        return list(self.own)

    @property
    def dialog(self):
        return self.page._hostsetup

    def settle(self):
        """Run every worker thread and idle callback of the page and of the dialog"""
        for _round in range(9):
            busy = [ui for ui in (self.page, self.dialog) if ui and (ui._threads or ui._idles)]
            if not busy:
                return
            for ui in busy:
                while ui._threads:
                    _run_thread(ui)
                _run_idle(ui)
        raise AssertionError("There is always more to run")

    def check(self):
        """Run Again, up to the results"""
        _emit(self.page.widget("hostcheck-run"), "clicked")
        self.settle()

    def check_as_root(self):
        """Check as Administrator..., while the password window is open"""
        assert _visible(self.page.widget("hostcheck-root-box"))
        button = self.page.widget("hostcheck-root-run")
        assert _state(button, "sensitive")
        _emit(button, "clicked")

    def commands(self):
        """The runs of bluevm-host since the last call: "$" stands for a user, "#" for root"""
        calls = [argv for argv, _kwargs in self.spawn.calls]
        del self.spawn.calls[:]
        return [
            " ".join(["#"] + argv[3:] if argv[0] == hostclient.PKEXEC else ["$"] + argv[1:])
            for argv in calls
        ]

    def fixes(self):
        """The Fix buttons by the title of their result"""
        found = {}
        for row in _children(self.page.widget("hostcheck-list")):
            (box,) = _children(row)
            _icon, textbox, *buttons = _children(box)
            for button in buttons:
                (markup,) = _last(_children(textbox)[0], "set_markup")
                found[Pango.parse_markup(markup, -1, "\0")[-2]] = button
        return found

    def fix(self, title):
        """Click the Fix button of a result"""
        assert _state(self.page.widget("hostcheck-list"), "sensitive")
        _emit(self.fixes()[title], "clicked")

    def click(self, name):
        """Click a button of the dialog that a user could click"""
        button = self.dialog.widget("hostsetup-" + name)
        assert (_visible(button), _state(button, "sensitive")) == (True, True), name
        _emit(button, "clicked")


@pytest.mark.parametrize(
    ("result", "fix"),
    [
        (_offer(None), None),
        (_offer("install-hooks"), ("install-hooks", [])),
        (_offer("setup-iommu"), ("setup-iommu", [])),
        # A complete answer, nothing to fix
        (_offer("install-hooks", note=True), None),
        # A command that the client knows but the GUI does not offer
        (_offer("remove-hooks"), None),
        # Not before the hardware test (H-9)
        (_offer("setup-vfio", "gpu-binding:0000:01:00.0"), None),
        (_offer("rollback", title="Change " + _TXID, advice="Run 'x %s'." % _TXID), [_TXID]),
        (_offer("rollback", advice="Run 'x %s --abandon'." % _TXID), [_TXID]),
        (_offer("rollback", title="Change " + _TXID, advice=None), [_TXID]),
        # Which one is it?
        (_offer("rollback", title=_TXID, advice=_TXID[:-1] + "2"), None),
        (_offer("rollback"), None),
        (_offer("rollback", advice="Run 'x %s1'." % _TXID), None),
        (_offer("rollback", advice="Run 'x 1%s'." % _TXID), None),
    ],
)
def test_bluevm_ui_fix_for(result, fix):
    """The Fix that a result of bluevm-host gets: only for what GUI_ACTIONS allows"""
    if isinstance(fix, list):
        fix = ("rollback", fix)
    assert uihostcheck.fix_for(result) == fix


def test_bluevm_ui_fix_commands(monkeypatch):
    """
    Each command that GUI_ACTIONS knows, also one that it does not allow
    yet, has a text that says what it does, and the client accepts its
    arguments
    """
    results = [
        _offer("install-hooks"),
        _offer("rollback", advice=_TXID),
        _offer("setup-iommu"),
        _offer("setup-vfio", "gpu-binding:0000:0a:00.1"),
    ]
    # The owner starts setup-looking-glass, no check
    offered = set(hostclient.GUI_ACTIONS) - {"setup-looking-glass"}
    assert {result.action for result in results} == offered
    described = {}
    for result in results:
        monkeypatch.setitem(hostclient.GUI_ACTIONS, result.action, True)
        fix = uihostcheck.fix_for(result)
        words = [fix.command] + fix.args
        argv = hostclient.build_argv(fix.command, fix.args, False, helper="bluevm-host")
        assert argv == ["bluevm-host"] + words + ["--dry-run", "--json"]
        described[" ".join(words)] = uihostsetup.describe(fix)
        # Nobody but root can read the record of a change, or look into the
        # boot images. What the others miss is in the answer to Apply.
        needs_root = fix.command in ("rollback", "setup-vfio")
        assert uihostsetup.needs_root(fix) == needs_root
        if needs_root:
            reason, twice = uihostsetup.ask_first(fix).message.split(". ", 1)
            assert reason.startswith("Only root can read ")
            assert twice == _TWICE.split(". ", 1)[1]

    assert {command: title for command, (title, _text) in described.items()} == {
        "install-hooks": "Install the hook of blueVM",
        "rollback " + _TXID: "Undo an unfinished change",
        "setup-iommu": "Turn on the IOMMU",
        "setup-vfio --gpu 0000:0a:00.1": "Keep a graphics card for VMs",
    }
    texts = [text for _title, text in described.values()]
    # A VM that starts meanwhile fails, or runs without the hook
    assert texts[0].endswith("Do not start a VM until the installation has finished.")
    assert "The change %s was not finished when the Host Check looked." % _TXID in texts[1]
    # The journal cannot tell a change that still runs from one that broke off
    assert "If bluevm-host is still running, wait until it has finished." in texts[1]
    # What works until then is in the result of the page
    assert texts[1].endswith("If it was interrupted, this undoes what it has changed.")
    assert "after the next restart" in texts[2]
    assert "holds the graphics card 0000:0a:00.1: " in texts[3]


def test_bluevm_ui_fix_button(monkeypatch):
    """The Fix button is the last thing in the row of its result, and says which one it is"""
    monkeypatch.setattr(uihostcheck, "Gtk", _FakeGtk())
    result = _offer("install-hooks", title="A & B")
    button = uihostcheck._build_fix_button(result)
    row = uihostcheck._build_row(result, button)
    assert _rec(button).cls is Gtk.Button
    assert _rec(button).args == ("Fix...",)
    # A screen reader reads it without the row
    assert _last(_rec(button).accessible, "set_name") == ("Fix: A & B",)
    # As high as its text, not as the row
    assert _last(button, "set_valign") == (Gtk.Align.CENTER,)
    (box,) = _children(row)
    assert _children(box)[2:] == [button]
    assert _hidden(row) == []


def test_bluevm_ui_setup_checks(monkeypatch):
    """
    With a local connection the results of bluevm-host follow those of the
    page, and the status line counts them together. What the GUI may fix
    has a button.
    """
    ui = _LocalPage(monkeypatch)
    results = [
        # The page has this one itself
        CheckResult("kvm", ERROR, "Other KVM", "Another answer."),
        _offer("install-hooks", "hook", "Hook"),
        _offer("setup-vfio", "gpu-binding:0000:01:00.0", "GPU"),
        CheckResult("selinux-hooks", INFO, "SELinux", "This is all right.", note=True),
        CheckResult("hugepages", INFO, "Huge pages", "Needs root to check: pages."),
    ]
    ui.spawn.answers += [_checked(results, complete=False), _checked(results[3:4])]
    ui.page.run_checks()
    # Nothing waits for a program in the main loop
    assert ui.commands() == []
    ui.settle()
    assert ui.commands() == ["$ check --setup-only --json"]
    assert _rows(ui.page) == [
        "OK: KVM",
        "Warning: Hook",
        "Warning: GPU",
        "Information: SELinux",
        "Information: Huge pages",
    ]
    assert list(ui.fixes()) == ["Hook"]
    text = "2 checks have warnings. 1 check could not be completed: Huge pages."
    assert _status(ui.page) == (False, "dialog-warning", text, True)
    # Only root can answer the last one
    assert _hidden(ui.page.top_box) == [ui.page.widget("hostcheck-spinner")]

    # A note is no open question, and there is nothing left for root
    ui.check()
    assert _rows(ui.page) == ["OK: KVM", "Information: SELinux"]
    assert _status(ui.page) == (False, "emblem-default", "No problems found.", True)
    assert _hidden(ui.page.top_box)[0] is ui.page.widget("hostcheck-root-box")


@pytest.mark.parametrize(
    ("remote", "test", "local"),
    [(False, False, True), (True, False, False), (False, True, False), (True, True, False)],
)
def test_bluevm_ui_fix_local_only(monkeypatch, remote, test, local):
    """
    bluevm-host works on this computer: only for a connection to it, by the
    rule of hostfs.local_hostfs(), does the page run it and offer a Fix
    """
    local_hostfs = hostfs.local_hostfs
    ui = _LocalPage(monkeypatch, own=[_offer("install-hooks", "hook", "Hook")])
    monkeypatch.setattr(hostfs, "local_hostfs", local_hostfs)
    monkeypatch.setattr(hostfs, "HostFS", object)
    _rec(ui.page.conn).backend = types.SimpleNamespace(
        is_remote=lambda: remote, is_test=lambda: test, is_really_test=lambda: test
    )
    ui.spawn.answers.append(_checked([], complete=False))
    ui.check()
    assert _rows(ui.page) == ["Warning: Hook"]
    assert ui.commands() == (["$ check --setup-only --json"] if local else [])
    assert list(ui.fixes()) == (["Hook"] if local else [])
    assert _visible(ui.page.widget("hostcheck-root-box")) == local


@pytest.mark.parametrize(
    ("answer", "problem", "logged"),
    [
        (FileNotFoundError(2, "No such file"), "Could not start bluevm-host: [Errno 2]", False),
        (
            subprocess.TimeoutExpired("bluevm-host", 120),
            "bluevm-host did not answer within 120 seconds.",
            False,
        ),
        (
            (1, "", "Traceback\nImportError: \x1b[1mno module\n"),
            "(exit status 1). Details: ImportError: \\x1b[1mno module",
            False,
        ),
        (_failed("Unexpected error: disk."), "computer: Unexpected error: disk.", False),
        # Never seen: an answer without results
        (_answer(0, complete_view=False), "computer: 'results'", True),
        (RuntimeError(), "computer: RuntimeError", True),
    ],
)
def test_bluevm_ui_setup_checks_missing(monkeypatch, caplog, answer, problem, logged):
    """
    Without an answer of bluevm-host the page still has its own results, and
    a row says what is missing. It is an open question, and no offer to run
    bluevm-host as root follows from it.
    """
    ui = _LocalPage(monkeypatch, answers=[answer], own=[_offer("install-hooks", "hook", "Hook")])
    ui.check()
    assert _rows(ui.page) == ["Warning: Hook", "Information: Setup checks"]
    row = _children(ui.page.widget("hostcheck-list"))[1]
    (text,) = _last(_rec(row).accessible, "set_description")
    assert text.startswith("bluevm-host did not check what it can set up on this computer: ")
    assert problem in text
    assert _status(ui.page)[2] == (
        "1 check has a warning. 1 check could not be completed: Setup checks."
    )
    assert not _visible(ui.page.widget("hostcheck-root-box"))
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert [record.getMessage() for record in errors] == ["The setup checks failed"] * logged


def test_bluevm_ui_setup_checks_printable(monkeypatch):
    """
    bluevm-host hands over texts of the host as they are: a control
    character in one neither breaks the markup of its row nor plays a line
    of its own
    """
    result = CheckResult(
        "gpu",
        ERROR,
        "A <b>\x1b[31m & B",
        "one\x00two\nthree\u2028four\x0bfive",
        "Run\x07 'x' & \u202ey",
        "setup-iommu",
    )
    ui = _LocalPage(monkeypatch, answers=[_checked([result])])
    ui.check()
    assert _rows(ui.page) == ["OK: KVM", "Error: A <b>\\x1b[31m & B"]
    assert list(ui.fixes()) == ["A <b>\\x1b[31m & B"]
    row = _children(ui.page.widget("hostcheck-list"))[1]
    _icon, textbox, _button = _children(_children(row)[0])
    (markup,) = _last(_children(textbox)[1], "set_markup")
    assert Pango.parse_markup(markup, -1, "\0")[-2] == (
        "one\\x00two\nthree\\u2028four\\x0bfive\nHow to fix: Run\\x07 'x' & \\u202ey"
    )


def test_bluevm_ui_root_check(monkeypatch):
    """Check as Administrator...: one run as root answers what only root can read"""
    user = [CheckResult("hook", INFO, "Hook", "Needs root to check: /etc/libvirt/hooks.")]
    root = [CheckResult("kvm", OK, "KVM", "KVM works."), _offer("install-hooks", "hook", "Hook")]
    ui = _LocalPage(monkeypatch, answers=[_checked(user, complete=False), _checked(root)])
    ui.check()
    assert _rows(ui.page) == ["OK: KVM", "Information: Hook"]
    assert ui.fixes() == {}
    assert ui.commands() == ["$ check --setup-only --json"]

    ui.check_as_root()
    # Only the status line changes while the password window is open, and
    # nothing else can be clicked
    assert _rows(ui.page) == ["OK: KVM", "Information: Hook"]
    assert _status(ui.page) == (True, None, _ASK_CHECK, False)
    for name in ("hostcheck-root-run", "hostcheck-list"):
        assert not _state(ui.page.widget(name), "sensitive")
    # Reading the host does not keep the app running
    assert _rec(ui.engine).windows == 1
    ui.settle()
    assert ui.commands() == ["# check --json"]
    assert _rows(ui.page) == ["OK: KVM", "Warning: Hook"]
    assert _status(ui.page) == (False, "dialog-warning", "1 check has a warning.", True)
    assert not _visible(ui.page.widget("hostcheck-root-box"))
    assert list(ui.fixes()) == ["Hook"]
    assert _state(ui.page.widget("hostcheck-list"), "sensitive")

    # Run Again asks for no password
    ui.spawn.answers.append(_checked(user, complete=False))
    ui.check()
    assert ui.commands() == ["$ check --setup-only --json"]
    assert _rows(ui.page) == ["OK: KVM", "Information: Hook"]
    assert _state(ui.page.widget("hostcheck-root-run"), "sensitive")


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("cancelled", "Authentication was cancelled."),
        (
            "wrong-password",
            "Not authorized, or pkexec is missing. Details: Error executing command as another "
            "user: Not authorized",
        ),
        (_failed("Unexpected error: disk."), "Unexpected error: disk."),
        ((-9, "", ""), "bluevm-host gave no usable answer (exit status -9)."),
        (RuntimeError("broken"), "The Host Check failed: broken"),
        (None, _NO_PKEXEC),
    ],
)
def test_bluevm_ui_root_check_fails(monkeypatch, answer, problem):
    """Without an answer for root the results stay, with the reason and the offer"""
    results = [_offer("install-hooks", "hook", "Hook")]
    ui = _LocalPage(monkeypatch, answers=[_checked(results, complete=False), answer])
    ui.check()
    if answer is None:
        # An installed blueVM needs no opt-in
        monkeypatch.delenv("BLUEVM_DEV_PKEXEC")
    ui.check_as_root()
    ui.settle()
    assert _rows(ui.page) == ["OK: KVM", "Warning: Hook"]
    text = problem + "\n1 check has a warning."
    assert _status(ui.page) == (False, "dialog-warning", text, True)
    for name in ("hostcheck-root-run", "hostcheck-list"):
        assert _state(ui.page.widget(name), "sensitive")
    assert list(ui.fixes()) == ["Hook"]
    # The user tries again
    ui.commands()
    monkeypatch.setenv("BLUEVM_DEV_PKEXEC", "1")
    ui.spawn.answers[:] = [_checked([])]
    ui.check_as_root()
    ui.settle()
    assert ui.commands() == ["# check --json"]
    assert _status(ui.page) == (False, "emblem-default", "No problems found.", True)


def test_bluevm_ui_root_check_interrupted(monkeypatch):
    """What happens while the password window is open decides, not the answer that follows"""
    user = _checked([CheckResult("hook", INFO, "Hook", "?")], complete=False)
    root = _checked([_offer("install-hooks", "hook", "Hook")])
    ui = _LocalPage(monkeypatch, answers=[user, root, user])
    ui.check()

    # The Host Check tab came to the front again: a new run, without root
    ui.check_as_root()
    ui.page.run_checks()
    assert _rows(ui.page) == []
    ui.settle()
    assert ui.commands() == [
        "$ check --setup-only --json",
        "# check --json",
        "$ check --setup-only --json",
    ]
    assert _rows(ui.page) == ["OK: KVM", "Information: Hook"]

    # Disconnected
    ui.check_as_root()
    inactive = _change_state(ui.page, "disconnected")
    assert inactive == (False, "dialog-information", _NOT_ACTIVE, False)
    assert not _visible(ui.page.widget("hostcheck-root-box"))
    ui.spawn.answers.append(root)
    ui.settle()
    assert _status(ui.page) == inactive
    assert _rows(ui.page) == []

    # Cleaned up: nothing is left to show it
    ui.spawn.answers += [user, "cancelled"]
    _change_state(ui.page, "active")
    ui.settle()
    ui.check_as_root()
    status = ui.page.widget("hostcheck-status")
    ui.page.cleanup()
    calls = len(_rec(status).calls)
    ui.settle()
    assert not ui.spawn.answers
    assert len(_rec(status).calls) == calls


#################################
# The dialog of the Fix buttons #
#################################

_SETUP_IOMMU = uihostcheck.Fix("setup-iommu", [])
_ROLLBACK = uihostcheck.Fix("rollback", [_TXID])

_READ_IT = "Nothing has changed yet. Read what Apply does to this computer:"
_READ_AGAIN = (
    "The plan has changed since you read it, so nothing was changed. Read the new plan before "
    "you click Apply again."
)
_CANNOT = "bluevm-host cannot make this change now. Nothing was changed."
_NOTHING_TO_DO = "There is nothing to do."
_NOTHING_LEFT = "There is nothing left to undo."
_CORRECT_LIST = (
    "If the Host Check still lists this change as unfinished, run this command in a terminal. It "
    "corrects the list and changes nothing else:\n  sudo bluevm-host rollback "
)
_FINISHED = "bluevm-host has finished this change in the meantime. There is nothing to undo."
_RESTORED = "This did not work. Everything is as it was before you clicked Apply."
_NOT_RESTORED = "This is not finished. Run the commands below in a terminal, in this order."
_NOT_KNOWN = "blueVM does not know whether anything was changed."
_HISTORY = (
    "Before you do anything else, run this command in a terminal. It lists the changes and how "
    "each one ended:\n  sudo bluevm-host history"
)
_TWICE = (
    "Only root can read what has to be undone. blueVM asks for the administrator password twice: "
    "now to show the changes, which changes nothing, and again after you click Apply."
)
_ASK_PLAN = (
    "Enter the administrator password in the window that opens, or cancel that window. "
    "bluevm-host only reads now."
)
_ASK_APPLY = (
    "Enter the administrator password in the window that opens. Cancel that window to change "
    "nothing. Once the change runs, it cannot be cancelled, and it goes on when blueVM is closed."
)
_NOT_AUTHORIZED = (
    "Not authorized, or pkexec is missing. Details: Error executing command as another user: "
    "Not authorized"
)


def _plan(text="Add it.", operation="setup-iommu", changes=1, **fields):
    """The "plan" field of bluevm-host for ``changes`` changes that say ``text``"""
    changes = [
        txn.Change("%s:%d" % (text, number), "file", "ensure", "/a", summary=text)
        for number in range(changes)
    ]
    return hostcli.plan_json(txn.Plan(operation, changes, **fields))


def _result_field(state, *messages, steps=()):
    """The "result" field of bluevm-host for a run that ended in ``state``"""
    return hostcli.result_json(txn.TxResult(state, _TXID, None, messages, steps))


# What bluevm-host answers in the dialog tests
_PLAN = _plan()
_NEW_PLAN = _plan("Add that.")
_EMPTY_PLAN = _plan(changes=0, notes=["The IOMMU is on."])
_REFUSED_PLAN = _plan(refusals=[txn.Refusal("grubby", "grubby is missing.", "Install it.")])
_REFUSED_TEXT = "Refused (grubby): grubby is missing.\n  How to fix: Install it."
_BUSY = "Another bluevm-host is still working; nothing was changed."
_APPLIED = _answer(0, plan=_PLAN, result=_result_field("applied", "Applied as x.", "Undo: y"))

_Shown = collections.namedtuple("_Shown", "icon message text buttons notes")


def _shown(dialog):
    """
    What the dialog shows: the status icon name ("busy" for the spinner,
    None for neither), the status text, the long text, {button: whether it
    can be clicked}, and the notes below the long text
    """

    def widget(name):
        return dialog.widget("hostsetup-" + name)

    busy = _visible(widget("spinner"))
    # The spinner turns while it is shown
    assert _state(widget("spinner"), "active") == busy
    icon = "busy" if busy else None
    if _visible(widget("icon")):
        assert not busy
        icon, _size = _last(widget("icon"), "set_from_icon_name")
    text = _last(widget("buffer"), "set_text")[0]
    # No empty frame
    assert _visible(widget("scroll")) == bool(text)
    buttons = {}
    for button in _children(widget("buttons")):
        if _visible(button):
            record = _rec(button)
            (label,) = record.last.get("set_label", [record.ui_properties["label"]])
            buttons[label.replace("_", "")] = _state(button, "sensitive")
    notes = [name for name in ("apply-note", "restart") if _visible(widget(name))]
    return _Shown(icon, _last(widget("status"), "set_text")[0], text, buttons, notes)


def _focus(dialog):
    """The id of the widget that gets the keys"""
    return _rec(_rec(dialog.topwin).focus).ui_id


def _reference_host(tmp_path):
    """The HostEnv of root on the reference host before any setup"""
    env = fakes.make_env(tmp_path, connect=fakes.reference_connect())
    fakes.SysfsBuilder(env.root, env).reference_host(fresh=True)
    return env


def _intel_host(tmp_path):
    """The same with an Intel processor, whose IOMMU needs a kernel parameter"""
    env = _reference_host(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.cpu("GenuineIntel")
    builder.remove("/sys/firmware/acpi/tables/IVRS")
    builder.acpi_table("DMAR")
    for name in os.listdir(builder.local("/sys/kernel/iommu_groups")):
        builder.remove("/sys/kernel/iommu_groups/" + name)
    return env


def test_bluevm_ui_plan_text():
    """
    A plan in full: the warnings, the changes with their details, and the
    notes. Nothing in it that is not printable reaches the text.
    """
    changes = [
        txn.Change("file:/a", "file", "ensure", "/a", {}, "Create /a", "+one\n+t\x1b[31mwo\n"),
        txn.Change("file:/b", "file", "remove", "/b", {}, "Remove /b\x07", details=["1", "2"]),
    ]
    fields = {"warnings": ["Look \u202eout."], "notes": ["Restart.", "Needs root: /c\u2028."]}
    plan = hostcli.plan_json(txn.Plan("install-hooks", changes, **fields))
    assert uihostsetup.plan_text(plan) == (
        "Warning: Look \\u202eout.\n\n"
        "Create /a\n"
        "    +one\n"
        "    +t\\x1b[31mwo\n\n"
        "Remove /b\\x07\n"
        "    1\n"
        "    2\n\n"
        "Restart.\n\n"
        "Needs root: /c\\u2028."
    )
    # What cannot be done says why, and nothing else
    refusals = [
        txn.Refusal("busy", "Another\x00one works.", "Wait \x1b for it."),
        txn.Refusal("no-entry", "No entry."),
    ]
    plan = hostcli.plan_json(txn.Plan("install-hooks", changes, refusals=refusals, **fields))
    assert uihostsetup.plan_text(plan) == (
        "Refused (busy): Another\\x00one works.\n"
        "  How to fix: Wait \\x1b for it.\n\n"
        "Refused (no-entry): No entry."
    )


def test_bluevm_ui_plan_text_complete(tmp_path):
    """
    The dialog shows every line that "bluevm-host --dry-run" prints in a
    terminal but the headings and the digest: for real plans of each command,
    as a normal user and as root see them
    """

    def lines(text):
        return [line.strip() for line in text.splitlines() if line.strip()]

    env = _reference_host(tmp_path / "amd")
    intel = _intel_host(tmp_path / "intel")
    assert fakes.run_cli(intel, ["install-hooks", "--yes"])[0] == hostcli.EXIT_OK
    [txid] = fakes.txid_dirs(intel.root)
    seen = set()
    for host, words in (
        (env, ["install-hooks"]),
        (env, ["setup-vfio", "--gpu", "0000:01:00.0"]),
        # Refused: this one shows the desktop
        (env, ["setup-vfio", "--gpu", "0000:0a:00.0"]),
        (intel, ["setup-iommu", "--iommu-pt"]),
        (intel, ["rollback", txid]),
    ):
        views = [host] if words[0] == "rollback" else [host, fakes.user_env(host)]
        for view in views:
            _code, text, _err = fakes.run_cli(view, words + ["--dry-run"])
            heading, *printed = lines(text)
            if words[0] == "rollback":
                # The dialog names the change in its own words
                assert heading.startswith("Roll back " + txid)
                printed.pop(0)
            _code, text, _err = fakes.run_cli(view, words + ["--dry-run", "--json"])
            plan = json.loads(text)["plan"]
            if not plan["refusals"]:
                assert printed.pop() == "Plan: " + plan["digest"]
            # The text may need scrolling: the warnings come first
            warnings = [line for line in printed if line.startswith("Warning: ")]
            printed = warnings + [line for line in printed if line not in warnings]
            assert lines(uihostsetup.plan_text(plan)) == printed, (words, view.euid)
            for part in [plan] + plan["changes"]:
                seen.update(key for key, value in part.items() if value)
    assert {"refusals", "warnings", "notes", "changes", "summary", "diff", "details"} <= seen


def _fields(answer):
    """An Answer of hostsetup.py as (status, message, text, plan, the names of its true flags)"""
    flags = {name for name in ("restart", "again", "ran") if getattr(answer, name)}
    return answer.status, answer.message, answer.text, answer.plan, flags


_ROLLBACK_PLAN = _plan("Remove it.", operation="rollback")
_ONLY_THE_RECORD = _plan(operation="rollback", changes=0, notes=["Only the record is closed."])
_ROLLBACK_REFUSED = _plan(
    operation="rollback", changes=0, refusals=[txn.Refusal("no", "It is not possible.")]
)
_ROLLBACK_REFUSED_TEXT = "Refused (no): It is not possible."
_CLOSED = _result_field("rolled-back", "Nothing to do: it is undone.")


@pytest.mark.parametrize(
    ("fix", "answer", "expected"),
    [
        (_SETUP_IOMMU, _answer(0, plan=_PLAN, result=None), (INFO, _READ_IT, "Add it.", _PLAN)),
        (
            _SETUP_IOMMU,
            _answer(8, plan=_REFUSED_PLAN, result=None),
            (ERROR, _CANNOT, _REFUSED_TEXT, None),
        ),
        (
            _SETUP_IOMMU,
            _answer(0, plan=_EMPTY_PLAN, result=None),
            (OK, _NOTHING_TO_DO, "The IOMMU is on.", None),
        ),
        # A rollback has a record to close, also when nothing else is left
        (
            _ROLLBACK,
            _answer(0, plan=_ONLY_THE_RECORD, result=_result_field("applying")),
            (INFO, _READ_IT, "Only the record is closed.", _ONLY_THE_RECORD),
        ),
        (
            _ROLLBACK,
            _answer(8, plan=_ROLLBACK_REFUSED, result=_result_field("applying")),
            (ERROR, _CANNOT, _ROLLBACK_REFUSED_TEXT, None),
        ),
        (_SETUP_IOMMU, _failed("No\x1b."), (WARNING, "No\\x1b.\nNothing was changed.", "", None)),
        (
            _SETUP_IOMMU,
            (0, "[]", ""),
            (
                WARNING,
                "bluevm-host gave no usable answer (exit status 0).\nNothing was changed.",
                "",
                None,
            ),
        ),
        (
            _SETUP_IOMMU,
            OSError("no\nway"),
            (WARNING, "Could not start bluevm-host: no\\x0away\nNothing was changed.", "", None),
        ),
        (_SETUP_IOMMU, _answer(0), (WARNING, "'plan'\nNothing was changed.", "", None)),
        (_SETUP_IOMMU, RuntimeError(), (WARNING, "RuntimeError\nNothing was changed.", "", None)),
    ],
)
def test_bluevm_ui_read_plan(monkeypatch, fix, answer, expected):
    """
    read_plan(): what the dialog shows for each answer to the dry run. The
    host is the same afterwards, and without a password the Fix button is
    all that it takes to try again: no flag is set.
    """
    ui = _LocalPage(monkeypatch, answers=[answer])
    found = uihostsetup.read_plan(fix)
    assert _fields(found) == expected + (set(),)
    prompt = "#" if fix is _ROLLBACK else "$"
    assert ui.commands() == [" ".join([prompt, fix.command] + fix.args + ["--dry-run", "--json"])]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # The change was only running when the page listed it as unfinished
        (
            _answer(0, plan=_ROLLBACK_PLAN, result=_result_field("applied")),
            (OK, _FINISHED, "", None),
        ),
        (
            _answer(8, plan=_ROLLBACK_REFUSED, result=_result_field("applied")),
            (OK, _FINISHED, "", None),
        ),
        # No record is left to undo, which the journal may not know yet
        (
            _answer(0, plan=None, result=_CLOSED),
            (
                OK,
                _NOTHING_LEFT,
                "Nothing to do: it is undone.\n\n" + _CORRECT_LIST + _TXID,
                None,
            ),
        ),
        (
            _answer(8, plan=_ROLLBACK_REFUSED, result=_result_field(None)),
            (ERROR, _CANNOT, _ROLLBACK_REFUSED_TEXT + "\n\n" + _CORRECT_LIST + _TXID, None),
        ),
    ],
)
def test_bluevm_ui_read_plan_old_page(monkeypatch, answer, expected):
    """The change is not unfinished any more: the dialog says so, and the page is read again"""
    _LocalPage(monkeypatch, answers=[answer])
    assert _fields(uihostsetup.read_plan(_ROLLBACK)) == expected + ({"ran"},)


@pytest.mark.parametrize(
    ("listed", "text"),
    [
        ("applying", _CORRECT_LIST + _TXID),
        ("rolling-back", _CORRECT_LIST + _TXID),
        ("applied", ""),
        (None, ""),
        ("unreadable", ""),
    ],
)
def test_bluevm_ui_finished_list(monkeypatch, listed, text):
    """
    The change has ended well. Only while the journal still lists it as
    unfinished, the dialog names the command that corrects the journal: with
    a correct one the same command offers to undo the change.
    """

    def read_history(_hostfs):
        if listed == "unreadable":
            raise txn.JournalUnreadable("It is damaged.")
        other = {"txid": "20261221T101500Z-setup-vfio-00ff", "state": "applying"}
        return [other] + ([{"txid": _TXID, "state": listed}] if listed else [])

    result = _result_field("applied")
    answers = [_answer(code, plan=_ROLLBACK_PLAN, result=result) for code in (0, 10)]
    _LocalPage(monkeypatch, answers=answers)
    monkeypatch.setattr(hostclient, "read_history", read_history)
    preview = uihostsetup.read_plan(_ROLLBACK)
    change = uihostsetup.make_change(_ROLLBACK, _ROLLBACK_PLAN)
    assert _fields(preview) == _fields(change) == (OK, _FINISHED, text, None, {"ran"})


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("cancelled", "Authentication was cancelled."),
        ("wrong-password", _NOT_AUTHORIZED),
        (_failed("Unexpected error: disk."), "Unexpected error: disk."),
        (PermissionError(1, "Not permitted"), "[Errno 1] Not permitted"),
        (None, _NO_PKEXEC),
    ],
)
def test_bluevm_ui_read_plan_as_root(monkeypatch, answer, problem):
    """The plan of a rollback needs root: the user can ask again after a cancelled password"""
    _LocalPage(monkeypatch, answers=[answer])
    if answer is None:
        monkeypatch.delenv("BLUEVM_DEV_PKEXEC")
    found = uihostsetup.read_plan(_ROLLBACK)
    message = problem + "\nNothing was changed."
    assert _fields(found) == (WARNING, message, "", None, {"again"})


def test_bluevm_ui_read_plan_warning(monkeypatch):
    """A plan with a warning has the warning icon"""
    plan = _plan(warnings=["Look out."])
    _LocalPage(monkeypatch, answers=[_answer(0, plan=plan, result=None)])
    found = uihostsetup.read_plan(_SETUP_IOMMU)
    assert _fields(found) == (WARNING, _READ_IT, "Warning: Look out.\n\nAdd it.", plan, set())


@pytest.mark.parametrize(
    ("answer", "expected", "flags"),
    [
        # Exit status 0 alone is no success
        (_APPLIED, (OK, "The change was made.", "Applied as x.\nUndo: y", None), "ran"),
        (
            _answer(0, plan=_plan(reboot_required=True), result=_result_field("applied", "Done.")),
            (OK, "The change was made.", "Done.", None),
            "ran restart",
        ),
        (
            _answer(0, plan=_PLAN, result=_result_field("rolled-back", "It is\x1b undone.")),
            (OK, "The change is undone.", "It is\\x1b undone.", None),
            "ran",
        ),
        (
            _answer(0, plan=_plan(reboot_required=True), result=_CLOSED),
            (OK, "The change is undone.", "Nothing to do: it is undone.", None),
            "ran restart",
        ),
        # ... by somebody else, before this one made a plan
        (
            _answer(0, plan=None, result=_CLOSED),
            (OK, "The change is undone.", "Nothing to do: it is undone.", None),
            "ran",
        ),
        (
            _answer(0, plan=_plan(changes=0, reboot_required=True, notes=["On."]), result=None),
            (INFO, "There was nothing to do.", "On.", None),
            "ran",
        ),
        (
            _answer(0, plan=None, result=_result_field("interrupted", "Nothing to do: closed.")),
            (INFO, "There was nothing to do.", "Nothing to do: closed.", None),
            "ran",
        ),
        (_answer(0, plan=None, result=None), (ERROR, _NOT_KNOWN, _HISTORY, None), "ran"),
        # Another plan: before the lock, under it, and one that cannot be made
        (
            _failed("The plan changed.", 10, plan=_NEW_PLAN, result=None),
            (WARNING, _READ_AGAIN, "Add that.", _NEW_PLAN),
            "ran",
        ),
        (
            _answer(10, plan=_NEW_PLAN, result=_result_field(None, "The plan changed.")),
            (WARNING, _READ_AGAIN, "Add that.", _NEW_PLAN),
            "ran",
        ),
        (
            _answer(10, plan=_REFUSED_PLAN, result=_result_field(None, "Refused.")),
            (ERROR, _CANNOT, _REFUSED_TEXT, None),
            "ran",
        ),
        (
            _answer(10, plan=_EMPTY_PLAN, result=_result_field(None, "The plan changed.")),
            (OK, _NOTHING_TO_DO, "The IOMMU is on.", None),
            "ran",
        ),
        (
            _answer(8, plan=_REFUSED_PLAN, result=None),
            (ERROR, _CANNOT, _REFUSED_TEXT, None),
            "ran",
        ),
        # Nothing has happened: the same plan can be tried again
        (
            _answer(11, plan=_PLAN, result=_result_field(None, _BUSY)),
            (WARNING, _BUSY, "Add it.", _PLAN),
            "again ran",
        ),
        (
            "cancelled",
            (WARNING, "Authentication was cancelled.\nNothing was changed.", "Add it.", _PLAN),
            "again",
        ),
        (
            "wrong-password",
            (WARNING, _NOT_AUTHORIZED + "\nNothing was changed.", "Add it.", _PLAN),
            "again",
        ),
        (
            IsADirectoryError(21, "Is a directory"),
            (
                WARNING,
                "Could not start bluevm-host: [Errno 21] Is a directory\nNothing was changed.",
                "Add it.",
                _PLAN,
            ),
            "again",
        ),
        # Undone, and not completely undone: what is left to do comes first
        (
            _answer(6, plan=_PLAN, result=_result_field("failed-restored", "It failed: x")),
            (WARNING, _RESTORED, "It failed: x", None),
            "ran",
        ),
        (
            _answer(
                7,
                plan=_PLAN,
                result=_result_field(
                    "failed", "It failed:", "x", "Finish with:", steps=["sudo a\x1b", "sudo b"]
                ),
            ),
            (
                ERROR,
                _NOT_RESTORED,
                "Finish with:\n  sudo a\\x1b\n  sudo b\n\nIt failed:\nx",
                None,
            ),
            "ran",
        ),
        # ... unless a repair by hand has to come before the last command
        (
            _answer(
                7,
                plan=_PLAN,
                result=_result_field(
                    "failed", "Repair x.", "Finish with:", steps=["sudo a", "sudo b --abandon"]
                ),
            ),
            (
                ERROR,
                _NOT_RESTORED,
                "Repair x.\nFinish with:\n  sudo a\n  sudo b --abandon",
                None,
            ),
            "ran",
        ),
        # Nobody knows how these ended
        (
            _failed("Unexpected error: disk."),
            (ERROR, _NOT_KNOWN, "Unexpected error: disk.\n\n" + _HISTORY, None),
            "ran",
        ),
        (
            _failed("Needs root.", 9, plan=_PLAN, result=None),
            (ERROR, _NOT_KNOWN, "Needs root.\n\n" + _HISTORY, None),
            "ran",
        ),
        (
            (-9, "", "Killed\n"),
            (
                ERROR,
                _NOT_KNOWN,
                "bluevm-host gave no usable answer (exit status -9). Details: Killed\n\n"
                + _HISTORY,
                None,
            ),
            "ran",
        ),
        # What it did last is not why it ended
        (
            (-9, "", hostcli.PROGRESS_PREFIX + "Building the boot image for 7.1.\n"),
            (
                ERROR,
                _NOT_KNOWN,
                "bluevm-host gave no usable answer (exit status -9).\n\n" + _HISTORY,
                None,
            ),
            "ran",
        ),
        (
            _answer(12, plan=_PLAN, result=_result_field("applied", "A new status.")),
            (ERROR, _NOT_KNOWN, "A new status.\n\n" + _HISTORY, None),
            "ran",
        ),
        (
            PermissionError(1, "Operation not permitted"),
            (ERROR, _NOT_KNOWN, "[Errno 1] Operation not permitted\n\n" + _HISTORY, None),
            "ran",
        ),
        (
            RuntimeError(),
            (ERROR, _NOT_KNOWN, "RuntimeError\n\n" + _HISTORY, None),
            "ran",
        ),
    ],
)
def test_bluevm_ui_make_change(monkeypatch, answer, expected, flags):
    """
    make_change(): what the dialog shows for each way in which Apply can
    end. It confirms the plan that the user has seen, and no other.
    """
    ui = _LocalPage(monkeypatch, answers=[answer])
    found = uihostsetup.make_change(_SETUP_IOMMU, _PLAN)
    assert _fields(found) == expected + (set(flags.split()),)
    assert ui.commands() == ["# setup-iommu --yes --json --expect-plan " + _PLAN["digest"]]


@pytest.mark.parametrize(
    ("answer", "expected", "flags"),
    [
        # The change was only running: nobody has agreed to undo it now
        (
            _answer(10, plan=_ROLLBACK_PLAN, result=_result_field("applied", "It changed.")),
            (OK, _FINISHED, "", None),
            "ran",
        ),
        (
            _answer(8, plan=_ROLLBACK_REFUSED, result=_result_field("applied")),
            (OK, _FINISHED, "", None),
            "ran",
        ),
        # Still unfinished, and there is something else to undo by now
        (
            _answer(10, plan=_ROLLBACK_PLAN, result=_result_field("applying", "It changed.")),
            (WARNING, _READ_AGAIN, "Remove it.", _ROLLBACK_PLAN),
            "ran",
        ),
        # Another one works, perhaps on this change: no Apply before the plan
        # is read again
        (
            _answer(11, plan=_ONLY_THE_RECORD, result=_result_field("applying", _BUSY)),
            (WARNING, _BUSY, "", None),
            "again ran",
        ),
    ],
)
def test_bluevm_ui_make_change_rollback(monkeypatch, answer, expected, flags):
    """A rollback undoes the unfinished change that the user has read about, and nothing else"""
    ui = _LocalPage(monkeypatch, answers=[answer])
    found = uihostsetup.make_change(_ROLLBACK, _ONLY_THE_RECORD)
    assert _fields(found) == expected + (set(flags.split()),)
    command = "# rollback %s --yes --json --expect-plan %s"
    assert ui.commands() == [command % (_TXID, _ONLY_THE_RECORD["digest"])]


def test_bluevm_ui_make_change_root_view(monkeypatch):
    """
    Root can find more than the user whose plan the dialog showed: the
    warnings and notes that are new come with the result, each once
    """
    notes = ["Known note.", "New note\x1b.", "Restart."]
    result = _result_field("applied", "Applied as x.", "Restart.")
    answers = [
        _answer(0, plan=_plan(warnings=["Known.", "New\x1b."], notes=notes), result=result),
        _answer(0, plan=_plan(warnings=["Known."], notes=notes), result=result),
    ]
    _LocalPage(monkeypatch, answers=answers)
    shown = _plan(warnings=["Known."], notes=["Known note.", "Needs root: /c."])
    story = "Applied as x.\nRestart.\n\nNew note\\x1b."
    found = uihostsetup.make_change(_SETUP_IOMMU, shown)
    text = "Warning: New\\x1b.\n\n" + story
    assert _fields(found) == (WARNING, "The change was made.", text, None, {"ran"})
    found = uihostsetup.make_change(_SETUP_IOMMU, shown)
    assert _fields(found) == (OK, "The change was made.", story, None, {"ran"})


def test_bluevm_ui_make_change_unavailable(monkeypatch):
    """bluevm-host that may not run as root changes nothing"""
    ui = _LocalPage(monkeypatch)
    monkeypatch.delenv("BLUEVM_DEV_PKEXEC")
    found = uihostsetup.make_change(_ROLLBACK, _PLAN)
    message = _NO_PKEXEC + "\nNothing was changed."
    assert _fields(found) == (WARNING, message, "Add it.", _PLAN, {"again"})
    assert ui.commands() == []


def test_bluevm_ui_setup_log(monkeypatch, caplog):
    """
    What should never happen is in the log with its traceback: the dialog
    shows only the text. A program that cannot start is no such error.
    """
    missing = FileNotFoundError(2, "No such file")
    ui = _LocalPage(
        monkeypatch, answers=[missing, RuntimeError("one"), missing, PermissionError(1, "two")]
    )
    for _time in range(2):
        uihostsetup.read_plan(_SETUP_IOMMU)
    for _time in range(2):
        uihostsetup.make_change(_SETUP_IOMMU, _PLAN)
    assert not ui.spawn.answers
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert [str(record.exc_info[1]) for record in errors] == ["one", "[Errno 1] two"]


def _open_dialog(monkeypatch, *answers, fix="IOMMU"):
    """
    A page with the Fix buttons "IOMMU" and "Unfinished", and the dialog
    of ``fix``. The answers are those after the check.
    """
    results = [
        _offer("setup-iommu", "iommu-params", "IOMMU"),
        _offer("rollback", "setup-transactions", "Unfinished", "Run 'x %s'." % _TXID),
    ]
    ui = _LocalPage(monkeypatch, answers=[_checked(results), *answers])
    ui.check()
    ui.fix(fix)
    ui.commands()
    return ui


def test_bluevm_ui_setup_dialog(monkeypatch):
    """
    From the Fix button to the result: the dialog reads the plan, shows it
    in full, and changes the host only after Apply. The page checks the
    host again, and the restart comes last.
    """
    plan = _plan(notes=["A note."], reboot_required=True)
    results = [_offer("setup-iommu", "iommu-params", "IOMMU")]
    ui = _LocalPage(
        monkeypatch,
        answers=[
            _checked(results),
            _answer(0, plan=plan, result=None),
            _answer(0, plan=plan, result=_result_field("applied", "Applied as x.")),
            _checked([CheckResult("iommu-params", OK, "IOMMU", "It is on.")]),
        ],
    )
    ui.check()
    assert ui.dialog is None
    ui.commands()

    ui.fix("IOMMU")
    dialog = ui.dialog
    assert dialog.is_visible()
    # Above the blueVM window, which cannot be used meanwhile
    assert _last(dialog.topwin, "set_transient_for") == (ui.page.topwin,)
    assert _rec(dialog.topwin).ui_properties["modal"] == "True"
    title, text = uihostsetup.describe(_SETUP_IOMMU)
    assert _last(dialog.widget("hostsetup-title"), "set_text") == (title,)
    assert _last(dialog.widget("hostsetup-summary"), "set_text") == (text,)
    # The plan needs no password, and the dialog can be closed meanwhile
    reading = ("busy", "Reading what has to be changed...", "", {"Cancel": True}, [])
    assert _shown(dialog) == reading
    assert _last(dialog.topwin, "set_deletable") == (True,)
    assert _focus(dialog) == "hostsetup-cancel"
    assert ui.commands() == []
    ui.settle()
    assert ui.commands() == ["$ setup-iommu --dry-run --json"]
    ready = {"Cancel": True, "Apply": True}
    text = "Add it.\n\nA note."
    assert _shown(dialog) == ("dialog-information", _READ_IT, text, ready, ["apply-note"])
    assert _last(_rec(dialog.widget("hostsetup-icon")).accessible, "set_name") == ("Information",)
    # Enter does nothing in the text
    assert _focus(dialog) == "hostsetup-text"

    ui.click("apply")
    waiting = {"Cancel": False, "Apply": False}
    assert _shown(dialog) == ("busy", _ASK_APPLY, text, waiting, ["apply-note"])
    assert ui.commands() == []
    ui.settle()
    assert ui.commands() == [
        "# setup-iommu --yes --json --expect-plan " + _PLAN["digest"],
        "$ check --setup-only --json",
    ]
    done = ("emblem-default", "The change was made.", "Applied as x.", {"Close": True})
    assert _shown(dialog) == done + (["restart"],)
    # What the page shows is new as well
    assert _rows(ui.page) == ["OK: KVM", "OK: IOMMU"]
    assert ui.fixes() == {}
    # The restart comes after everything else, and nothing here does it
    names = [_rec(widget).ui_id for widget in _children(dialog.widget("hostsetup-box"))]
    assert names[-2:] == ["hostsetup-restart", "hostsetup-buttons"]

    ui.click("cancel")
    assert not dialog.is_visible()
    # The next Fix uses the same dialog and starts from the beginning
    ui.spawn.answers += [_checked(results), _answer(8, plan=_REFUSED_PLAN, result=None)]
    ui.check()
    ui.fix("IOMMU")
    assert ui.dialog is dialog
    assert _shown(dialog) == reading
    ui.settle()
    # Nothing to apply
    assert _shown(dialog) == ("dialog-error", _CANNOT, _REFUSED_TEXT, {"Close": True}, [])


def test_bluevm_ui_setup_not_cancellable(monkeypatch):
    """
    While bluevm-host works as root nothing closes the dialog, starts
    another run or lets the app exit: a change that goes on behind a closed
    window would look cancelled
    """
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    ui.settle()
    dialog = ui.dialog
    windows = _rec(ui.engine).windows
    ui.click("apply")
    waiting = _shown(dialog)
    assert waiting.buttons == {"Cancel": False, "Apply": False}
    assert _last(dialog.topwin, "set_deletable") == (False,)
    # The app stays, also when the last window closes
    assert _rec(ui.engine).windows == windows + 1

    # The delete-event: a true value keeps the window
    assert dialog.close(dialog.topwin, None) == 1
    escape = types.SimpleNamespace(keyval=Gdk.KEY_Escape)
    _emit(dialog.topwin, "key-press-event", escape)
    assert _emit(dialog.topwin, "delete-event", None) == 1
    # Another Fix, if one could be clicked
    presented = _count(dialog.topwin, "present")
    dialog.show(ui.page.topwin, _ROLLBACK)
    assert _count(dialog.topwin, "present") == presented + 1
    assert dialog.is_visible()
    assert _shown(dialog) == waiting
    assert _last(dialog.widget("hostsetup-title"), "set_text") == ("Turn on the IOMMU",)
    assert len(dialog._threads) == 1

    ui.spawn.answers += [_APPLIED, _checked([])]
    ui.settle()
    assert ui.commands()[1].startswith("# setup-iommu --yes ")
    assert _shown(dialog).message == "The change was made."
    assert _last(dialog.topwin, "set_deletable") == (True,)
    assert _rec(ui.engine).windows == windows
    _emit(dialog.topwin, "key-press-event", escape)
    assert not dialog.is_visible()
    # Closed: still handled, and nothing more to do
    assert dialog.close(dialog.topwin, None) == 1


@pytest.mark.parametrize(
    ("answer", "problem", "ran"),
    [
        ("cancelled", "Authentication was cancelled.\nNothing was changed.", False),
        ("wrong-password", _NOT_AUTHORIZED + "\nNothing was changed.", False),
        (_answer(11, plan=_PLAN, result=_result_field(None, _BUSY)), _BUSY, True),
    ],
)
def test_bluevm_ui_setup_apply_again(monkeypatch, answer, problem, ran):
    """
    The user has no password, or another bluevm-host works: the plan stays,
    and Apply can be clicked again. The page checks the host again only
    when bluevm-host has run.
    """
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    ui.settle()
    ui.commands()
    dialog = ui.dialog
    placed = _count(dialog.widget("hostsetup-buffer"), "place_cursor")
    ui.spawn.answers += [answer] + [_checked([])] * ran
    ui.click("apply")
    ui.settle()
    assert ui.commands()[1:] == ["$ check --setup-only --json"] * ran
    ready = {"Cancel": True, "Apply": True}
    assert _shown(dialog) == ("dialog-warning", problem, "Add it.", ready, ["apply-note"])
    # The text is the same, so it stays where the user has scrolled it
    assert _count(dialog.widget("hostsetup-buffer"), "place_cursor") == placed

    ui.spawn.answers += [_APPLIED, _checked([])]
    ui.click("apply")
    ui.settle()
    assert ui.commands()[0] == "# setup-iommu --yes --json --expect-plan " + _PLAN["digest"]
    assert _shown(dialog).message == "The change was made."
    # A new text starts at its first line
    buffer_calls = [name for name, _args in _rec(dialog.widget("hostsetup-buffer")).calls]
    assert buffer_calls[-3:] == ["set_text", "get_start_iter", "place_cursor"]
    assert _last(dialog.widget("hostsetup-vadjustment"), "set_value") == (0,)


@pytest.mark.parametrize(
    ("answer", "icon", "message"),
    [
        (
            _answer(6, plan=_PLAN, result=_result_field("failed-restored", "It failed: x")),
            "dialog-warning",
            _RESTORED,
        ),
        (
            _answer(7, plan=_PLAN, result=_result_field("failed", "x", "Finish:", steps=["y"])),
            "dialog-error",
            _NOT_RESTORED,
        ),
        ((-9, "", ""), "dialog-error", _NOT_KNOWN),
    ],
)
def test_bluevm_ui_setup_apply_fails(monkeypatch, answer, icon, message):
    """
    A change that failed cannot simply be tried again: the dialog can only be
    closed, and the page has checked what the host is like now
    """
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None), answer, _checked([]))
    ui.settle()
    ui.commands()
    ui.click("apply")
    ui.settle()
    shown = _shown(ui.dialog)
    assert (shown.icon, shown.message) == (icon, message)
    assert (shown.buttons, shown.notes) == ({"Close": True}, [])
    assert ui.commands()[1:] == ["$ check --setup-only --json"]
    assert _rows(ui.page) == ["OK: KVM"]


def test_bluevm_ui_setup_plan_changed(monkeypatch):
    """
    The plan is another one by the time of Apply: nothing changes, the
    dialog shows the new plan and waits, and Apply confirms that one
    """
    changed = _failed("The plan changed.", 10, plan=_NEW_PLAN, result=None)
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    ui.settle()
    ui.commands()
    ui.spawn.answers += [changed, _checked([])]
    ui.click("apply")
    ui.settle()
    ready = {"Cancel": True, "Apply": True}
    shown = ("dialog-warning", _READ_AGAIN, "Add that.", ready, ["apply-note"])
    assert _shown(ui.dialog) == shown
    # Only the user goes on
    ui.settle()
    assert ui.commands() == [
        "# setup-iommu --yes --json --expect-plan " + _PLAN["digest"],
        "$ check --setup-only --json",
    ]
    ui.spawn.answers += [_APPLIED, _checked([])]
    ui.click("apply")
    ui.settle()
    assert ui.commands()[0] == "# setup-iommu --yes --json --expect-plan " + _NEW_PLAN["digest"]


def test_bluevm_ui_setup_rollback(monkeypatch):
    """
    Only root can read what a rollback does: the dialog says why it asks for
    the password twice before the first window opens
    """
    ui = _open_dialog(monkeypatch, fix="Unfinished")
    dialog = ui.dialog
    windows = _rec(ui.engine).windows
    ask = ("dialog-information", _TWICE, "", {"Cancel": True, "Show Changes": True}, [])
    assert _shown(dialog) == ask
    assert _focus(dialog) == "hostsetup-cancel"
    assert dialog._threads == []

    # The user has no password
    ui.spawn.answers.append("cancelled")
    ui.click("show")
    waiting = {"Cancel": False, "Show Changes": False}
    assert _shown(dialog) == ("busy", _ASK_PLAN, "", waiting, [])
    assert _last(dialog.topwin, "set_deletable") == (False,)
    assert _rec(ui.engine).windows == windows + 1
    dialog.close()
    assert dialog.is_visible()
    ui.settle()
    assert ui.commands() == ["# rollback %s --dry-run --json" % _TXID]
    message = "Authentication was cancelled.\nNothing was changed."
    assert _shown(dialog) == ("dialog-warning", message, "") + ask[3:]
    assert _rec(ui.engine).windows == windows

    # ... and then finds it
    unfinished = _answer(0, plan=_ROLLBACK_PLAN, result=_result_field("applying"))
    undone = _answer(0, plan=_ROLLBACK_PLAN, result=_result_field("rolled-back", "It is undone."))
    ui.spawn.answers += [unfinished, undone, _checked([])]
    ui.click("show")
    ui.settle()
    ready = {"Cancel": True, "Apply": True}
    assert _shown(dialog) == (
        "dialog-information",
        _READ_IT,
        "Remove it.",
        ready,
        ["apply-note"],
    )
    ui.click("apply")
    assert _shown(dialog).message == _ASK_APPLY
    ui.settle()
    assert ui.commands() == [
        "# rollback %s --dry-run --json" % _TXID,
        "# rollback %s --yes --json --expect-plan %s" % (_TXID, _ROLLBACK_PLAN["digest"]),
        "$ check --setup-only --json",
    ]
    done = ("emblem-default", "The change is undone.", "It is undone.", {"Close": True}, [])
    assert _shown(dialog) == done


def test_bluevm_ui_setup_rollback_busy(monkeypatch):
    """
    Another bluevm-host works, perhaps on the change that the rollback would
    undo: the plan is read again, and there is no Apply when the change has
    been finished meanwhile
    """
    ui = _open_dialog(
        monkeypatch,
        _answer(0, plan=_ROLLBACK_PLAN, result=_result_field("applying")),
        _answer(11, plan=_ROLLBACK_PLAN, result=_result_field("applying", _BUSY)),
        _checked([]),
        fix="Unfinished",
    )
    ui.click("show")
    ui.settle()
    ui.click("apply")
    ui.settle()
    ready = {"Cancel": True, "Show Changes": True}
    assert _shown(ui.dialog) == ("dialog-warning", _BUSY, "", ready, [])
    assert _focus(ui.dialog) == "hostsetup-cancel"
    ui.commands()

    results = [CheckResult("setup-transactions", OK, "Changes", "All finished.")]
    finished = _answer(0, plan=_ROLLBACK_PLAN, result=_result_field("applied"))
    ui.spawn.answers += [finished, _checked(results)]
    ui.click("show")
    ui.settle()
    assert _shown(ui.dialog) == ("emblem-default", _FINISHED, "", {"Close": True}, [])
    # The page still listed the change as unfinished
    assert ui.commands() == [
        "# rollback %s --dry-run --json" % _TXID,
        "$ check --setup-only --json",
    ]
    assert _rows(ui.page) == ["OK: KVM", "OK: Changes"]


def test_bluevm_ui_setup_closed_while_reading(monkeypatch):
    """A plan that comes after the user has closed the dialog, or opened another one, is dropped"""
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    dialog = ui.dialog
    windows = _rec(ui.engine).windows
    ui.click("cancel")
    assert not dialog.is_visible()
    ui.fix("Unfinished")
    shown = _shown(dialog)
    assert shown.message == _TWICE
    ui.settle()
    assert ui.commands() == ["$ setup-iommu --dry-run --json"]
    assert _shown(dialog) == shown
    # The dialog belongs to the other Fix now
    ui.spawn.answers.append("cancelled")
    ui.click("show")
    ui.settle()
    assert ui.commands() == ["# rollback %s --dry-run --json" % _TXID]

    # Two workers: the plan of the older one does not replace the newer one
    ui.click("cancel")
    ui.spawn.answers += [
        _answer(0, plan=_PLAN, result=None),
        _answer(0, plan=_NEW_PLAN, result=None),
    ]
    ui.fix("IOMMU")
    ui.click("cancel")
    ui.fix("IOMMU")
    assert len(dialog._threads) == 2
    _run_thread(dialog)
    _run_idle(dialog)
    assert _shown(dialog).icon == "busy"
    _run_thread(dialog)
    _run_idle(dialog)
    assert _shown(dialog).text == "Add that."
    # A reader keeps no window
    assert _rec(ui.engine).windows == windows


def test_bluevm_ui_setup_shown_twice(monkeypatch):
    """
    Assistive technology can click another Fix behind the modal dialog: a
    plan that is still read for the first one never gets to the second one
    """
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    ui.fix("Unfinished")
    ui.settle()
    ask = ("dialog-information", _TWICE, "", {"Cancel": True, "Show Changes": True}, [])
    assert _shown(ui.dialog) == ask

    ui.spawn.answers += [
        _answer(0, plan=_PLAN, result=None),
        _answer(0, plan=_NEW_PLAN, result=None),
    ]
    ui.fix("IOMMU")
    ui.fix("IOMMU")
    _run_thread(ui.dialog)
    _run_idle(ui.dialog)
    assert _shown(ui.dialog).icon == "busy"
    ui.settle()
    assert _shown(ui.dialog).text == "Add that."


@pytest.mark.parametrize("answer", [_APPLIED, "cancelled"])
def test_bluevm_ui_setup_cleanup(monkeypatch, answer):
    """
    The connection goes away while bluevm-host works as root: the change
    goes on, nobody shows its result, and the app may exit after it
    """
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None))
    ui.settle()
    ui.commands()
    dialog = ui.dialog
    windows = _rec(ui.engine).windows
    ui.spawn.answers.append(answer)
    ui.click("apply")
    status = dialog.widget("hostsetup-status")
    ui.page.cleanup()
    assert ui.dialog is None
    assert dialog.topwin is None
    assert _rec(ui.engine).windows == windows + 1
    calls = len(_rec(status).calls)
    _run_thread(dialog)
    _run_idle(dialog)
    assert not dialog._idles
    assert ui.commands() == ["# setup-iommu --yes --json --expect-plan " + _PLAN["digest"]]
    assert _rec(ui.engine).windows == windows
    assert len(_rec(status).calls) == calls
    assert not ui.page._threads


def test_bluevm_ui_setup_disconnected(monkeypatch):
    """The page of a connection that has closed meanwhile starts no check after Apply"""
    ui = _open_dialog(monkeypatch, _answer(0, plan=_PLAN, result=None), _APPLIED)
    ui.settle()
    ui.commands()
    ui.click("apply")
    inactive = _change_state(ui.page, "disconnected")
    ui.settle()
    assert _shown(ui.dialog).message == "The change was made."
    assert ui.commands() == ["# setup-iommu --yes --json --expect-plan " + _PLAN["digest"]]
    assert _status(ui.page) == inactive


###########################################
# The page and the dialog on a whole host #
###########################################


def _history(env):
    """(command, state) of each change of the fake host, as a normal user reads it"""
    return [
        (entry["operation"], entry["state"])
        for entry in hostclient.read_history(fakes.user_env(env).hostfs)
    ]


def _crash(env, words, point, **where):
    """The computer goes off while bluevm-host runs ``words``: the HostEnv after the next start"""
    env.faults.at(point, crash=True, **where)
    fakes.run_cli(env, words, expect_crash=True)
    return fakes.recover(env.faults.frozen)


def _unfinished(ui):
    """The titles of the rows that offer to undo an unfinished change"""
    return [title for title in ui.fixes() if title.startswith("Unfinished change ")]


def _setup_result(ui, title):
    """The description of the row ``title`` of the page: its detail and advice"""
    for row in _children(ui.page.widget("hostcheck-list")):
        accessible = _rec(row).accessible
        if _last(accessible, "set_name")[0].partition(": ")[2] == title:
            return _last(accessible, "set_description")[0]
    raise LookupError(title)


def test_bluevm_ui_flow_hooks(monkeypatch, tmp_path):
    """
    The hook of a new computer, from the check as root to the hook in its
    place: bluevm-host runs on a fake host
    """
    env = _reference_host(tmp_path)
    before = fakes.host_tree(env.root)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    title = "libvirt hook of blueVM"
    assert "Information: " + title in _rows(ui.page)
    assert _setup_result(ui, title) == "Needs root to check: /etc/libvirt/hooks."
    assert ui.fixes() == {}

    ui.check_as_root()
    ui.settle()
    assert "Warning: " + title in _rows(ui.page)
    # The graphics card has none before the hardware test (H-9), and its row
    # still names the command
    assert list(ui.fixes()) == [title]
    gpu = "Passthrough GPU binding at 0000:01:00.0"
    assert 'Run "sudo bluevm-host setup-vfio" and restart.' in _setup_result(ui, gpu)
    # Root checks the rest of the host too, but no row shows it twice
    names = [_last(row, "set_name")[0] for row in _children(ui.page.widget("hostcheck-list"))]
    assert {"kvm", "firmware", "hook"} < set(names)
    assert len(names) == len(set(names))
    ui.commands()

    ui.fix(title)
    ui.settle()
    shown = _shown(ui.dialog)
    assert shown.message == _READ_IT
    assert shown.text.startswith("Create the directory /etc/libvirt/hooks (0755 root:root) ")
    assert "\n\nInstall the hook /etc/libvirt/hooks/qemu.d/bluevm (0755 root:root)\n" in shown.text
    assert "\n\nDo not start a VM until this command has finished: " in shown.text
    assert ui.commands() == ["$ install-hooks --dry-run --json"]
    assert _history(env) == []
    assert fakes.host_tree(env.root) == before

    ui.click("apply")
    ui.settle()
    [txid] = fakes.txid_dirs(env.root)
    shown = _shown(ui.dialog)
    assert shown.message == "The change was made."
    assert shown.text.split("\n")[-2:] == [
        "Applied as %s." % txid,
        "Undo: sudo bluevm-host rollback " + txid,
    ]
    assert shown.notes == []
    assert _history(env) == [("install-hooks", "applied")]
    assert os.access(os.path.join(env.root, "etc/libvirt/hooks/qemu.d/bluevm"), os.X_OK)
    apply, check = ui.commands()
    assert re.fullmatch("# install-hooks --yes --json --expect-plan sha256:[0-9a-f]{64}", apply)
    assert check == "$ check --setup-only --json"
    # Only root can see it
    assert "Information: " + title in _rows(ui.page)
    ui.check_as_root()
    ui.settle()
    assert "OK: " + title in _rows(ui.page)
    assert ui.fixes() == {}


def test_bluevm_ui_flow_hook_copy(monkeypatch, tmp_path):
    """
    Only root sees that libvirt also runs a copy of the hook, and that does
    not change what the user confirms: the dialog says it with the result
    """
    env = _reference_host(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    with open(builder.local(env.packaged_hook_path), "rb") as f:
        builder.write("/etc/libvirt/hooks/qemu.d/bluevm.bak", f.read(), mode=0o755)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    ui.check_as_root()
    ui.settle()
    ui.fix("libvirt hook of blueVM")
    ui.settle()
    shown = _shown(ui.dialog)
    assert "Needs root to check: /etc/libvirt/hooks." in shown.text
    assert "bluevm.bak" not in shown.text
    ui.click("apply")
    ui.settle()
    shown = _shown(ui.dialog)
    assert shown.message == "The change was made."
    note = shown.text.split("\n\n")[-1]
    assert note.startswith("libvirt also runs these copies of blueVM's hook, ")
    assert "'sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm.bak'" in note


def test_bluevm_ui_flow_iommu(monkeypatch, tmp_path):
    """The kernel parameter that turns the IOMMU on: it takes effect after a restart"""
    env = _intel_host(tmp_path)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    title = "IOMMU kernel parameters"
    assert list(ui.fixes()) == [title]
    ui.fix(title)
    ui.settle()
    assert _shown(ui.dialog).text.startswith("Change the kernel parameters: add intel_iommu=on\n")

    # The user closes the password window first
    ui.spawn.answers.append("cancelled")
    ui.click("apply")
    ui.settle()
    assert _history(env) == []
    ui.click("apply")
    ui.settle()
    shown = _shown(ui.dialog)
    assert shown.message == "The change was made."
    assert shown.text.startswith("If the computer does not start after the restart:\n1. ")
    assert shown.notes == ["restart"]
    assert _history(env) == [("setup-iommu", "applied")]
    # The page asks for the restart too, and has nothing more to fix
    assert "Warning: Restart to apply setup-iommu" in _rows(ui.page)
    assert ui.fixes() == {}


def test_bluevm_ui_flow_rollback(monkeypatch, tmp_path):
    """
    The computer went off while bluevm-host changed the kernel parameters,
    and the first attempt to undo it does not get to the end: the dialog
    has the commands, and the page offers the rollback until it is done
    """

    def arguments():
        return {
            entry["id"]: sorted(entry["options"].split())
            for entry in fakes.FakeGrubby(env).entries()
        }

    env = _intel_host(tmp_path)
    before = arguments()
    env = _crash(env, ["setup-iommu", "--yes"], "runner:after", path="*--update-kernel*")
    assert arguments() != before
    [txid] = fakes.txid_dirs(env.root)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    title = "Unfinished change %s (setup-iommu, applying)" % txid
    assert title in ui.fixes()
    ui.fix(title)
    ui.click("show")
    ui.settle()
    shown = _shown(ui.dialog)
    assert shown.text.startswith("Change the kernel parameters: remove intel_iommu=on\n")

    grubby = fakes.FakeGrubby(env)
    grubby.script(unwritable=[grubby.ENTRIES + "/*"])
    ui.click("apply")
    ui.settle()
    shown = _shown(ui.dialog)
    assert (shown.icon, shown.message) == ("dialog-error", _NOT_RESTORED)
    steps, story = shown.text.split("\n\n")
    assert steps.split("\n") == [
        "Finish with these commands:",
        '  sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on"',
        "  sudo restorecon /etc/default/grub /etc/kernel/cmdline",
        "  sudo bluevm-host rollback " + txid,
    ]
    assert story.startswith("The previous state was not restored completely:\n")
    assert _history(env) == [("setup-iommu", "rollback-failed")]
    ui.click("cancel")

    # The cause is gone: the same way again
    grubby.script(unwritable=[])
    ui.commands()
    ui.fix("Unfinished change %s (setup-iommu, rollback-failed)" % txid)
    ui.click("show")
    ui.settle()
    ui.click("apply")
    ui.settle()
    assert [line.split(" --expect-plan ")[0] for line in ui.commands()] == [
        "# rollback %s --dry-run --json" % txid,
        "# rollback %s --yes --json" % txid,
        "$ check --setup-only --json",
    ]
    assert _shown(ui.dialog).message == "The change is undone."
    assert _history(env) == [("setup-iommu", "rolled-back")]
    assert arguments() == before
    assert _unfinished(ui) == []


@pytest.mark.parametrize(
    ("command", "until"),
    [
        ("install-hooks", "page"),
        ("install-hooks", "plan"),
        ("setup-iommu", "plan"),
        ("setup-iommu", "busy"),
    ],
)
def test_bluevm_ui_flow_finished_meanwhile(monkeypatch, tmp_path, command, until):
    """
    A change still runs in a terminal when the page lists it as unfinished.
    It ends well before the user reads what its rollback does, after that,
    or after an Apply that found it running: nothing undoes it.
    """
    env = _intel_host(tmp_path) if command == "setup-iommu" else _reference_host(tmp_path)
    seams = {name: getattr(env, name) for name in ("clock", "rand_hex", "connect", "disk_free")}
    terminal = fakes.make_env(env.root, root=env.root, **seams)
    ui = _LocalPage(monkeypatch, env)
    transition = txn.Transaction.transition

    def meanwhile(tx, state, **fields):
        if state == "applied":
            # Every step is done, and the terminal still has the lock
            ui.check()
            [title] = _unfinished(ui)
            ui.fix(title)
            for button in {"page": [], "plan": ["show"], "busy": ["show", "apply"]}[until]:
                ui.click(button)
                ui.settle()
        transition(tx, state, **fields)

    monkeypatch.setattr(txn.Transaction, "transition", meanwhile)
    assert fakes.run_cli(terminal, [command, "--yes"])[0] == hostcli.EXIT_OK
    host = fakes.host_tree(env.root)
    ui.click("apply" if until == "plan" else "show")
    ui.settle()
    assert _shown(ui.dialog) == ("emblem-default", _FINISHED, "", {"Close": True}, [])
    assert _history(env) == [(command, "applied")]
    assert fakes.host_tree(env.root) == host
    assert _unfinished(ui) == []


@pytest.mark.parametrize("how", ["no record", "undone", "deleted", "applied"])
def test_bluevm_ui_flow_old_journal(monkeypatch, tmp_path, how):
    """
    The journal, which the page reads, lists a change as unfinished that has
    no record to undo any more, or that has ended well: the computer went
    off between two writes, or somebody deleted the record. The dialog names
    the command that helps.
    """
    env = _intel_host(tmp_path)
    change = ["setup-iommu", "--yes"]
    if how == "undone":
        fakes.run_cli(env, change)
        change = ["rollback", *fakes.txid_dirs(env.root), "--yes"]
        env = _crash(env, change, "rename", path=txn.JOURNAL, nth=2)
    elif how == "applied":
        env = _crash(env, change, "rename", path=txn.JOURNAL, nth=2)
    else:
        # The first write makes the record, the second one belongs to a step
        writes = 1 if how == "no record" else 2
        env = _crash(env, change, "rename", path="*/record.json", nth=writes)
    [txid] = fakes.txid_dirs(env.root)
    if how == "deleted":
        shutil.rmtree(os.path.join(env.root, txn.TxStore.txdir(txid)[1:]))
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    unfinished = _unfinished(ui)
    ui.fix(*unfinished)
    ui.click("show")
    ui.settle()
    shown = _shown(ui.dialog)
    messages = {"deleted": _CANNOT, "applied": _FINISHED}
    assert shown.message == messages.get(how, _NOTHING_LEFT)
    assert shown.text.endswith("\n\n" + _CORRECT_LIST + txid) is (how != "applied")
    assert shown.text.endswith(_CORRECT_LIST + txid)
    assert shown.buttons == {"Close": True}
    # Reading corrects nothing, and the page offers no other change
    assert list(ui.fixes()) == unfinished

    command = shown.text.rpartition("  sudo bluevm-host ")[2].split()
    codes = {"deleted": hostcli.EXIT_REFUSED, "applied": hostcli.EXIT_PLAN_CHANGED}
    host = fakes.host_tree(env.root)
    assert fakes.run_cli(env, command)[0] == codes.get(how, hostcli.EXIT_OK)
    assert fakes.host_tree(env.root) == host
    ui.click("cancel")
    ui.check()
    # A change that has ended well stays as it is
    done = how == "applied"
    assert list(ui.fixes()) == ([] if done else ["IOMMU kernel parameters"])
    assert (("setup-iommu", "applied") in _history(env)) is done


@pytest.mark.parametrize("problem", ["backup", "record"])
def test_bluevm_ui_flow_rollback_incomplete(monkeypatch, tmp_path, problem):
    """
    A rollback that the user has to finish. With a damaged backup the text
    says what to repair by hand before it names the command that closes the
    record. On a full disk everything is restored and only the record stays
    open, and the heading does not say anything else.
    """
    env = _reference_host(tmp_path)
    fakes.run_cli(env, ["install-hooks", "--yes"])
    hook = "etc/libvirt/hooks/qemu.d/bluevm"
    with open(os.path.join(env.root, hook), "a", encoding="utf-8") as f:
        f.write("# older\n")
    before = fakes.host_tree(env.root)
    env = _crash(env, ["install-hooks", "--yes"], "runner:before", path="*restorecon /" + hook)
    txid = fakes.txid_dirs(env.root)[-1]
    write_record = txn.TxStore._write_record

    def full_disk(store, record):
        if record["state"] == "rolled-back":
            raise OSError(errno.ENOSPC, "No space left on device")
        write_record(store, record)

    if problem == "record":
        monkeypatch.setattr(txn.TxStore, "_write_record", full_disk)
    else:
        backup = txn.TxStore.txdir(txid) + "/backup/0-0.bin"
        os.truncate(os.path.join(env.root, backup[1:]), 0)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    ui.fix(*_unfinished(ui))
    ui.click("show")
    ui.settle()
    ui.click("apply")
    ui.settle()
    shown = _shown(ui.dialog)
    assert (shown.icon, shown.message) == ("dialog-error", _NOT_RESTORED)
    command = "  sudo bluevm-host rollback " + txid
    lines = shown.text.split("\n")
    if problem == "record":
        assert fakes.host_tree(env.root) == before
        assert lines[:2] == ["Finish with these commands:", command]
        assert lines[-1].startswith("The previous state was restored, but the record of ")
    else:
        assert lines[-3].endswith(" cannot be used; repair /%s by hand first." % hook)
        assert lines[-2:] == ["Finish with these commands:", command + " --abandon"]


def test_bluevm_ui_flow_vfio(monkeypatch, tmp_path):
    """
    After the hardware test (H-9) True in GUI_ACTIONS is all that the Fix of
    the graphics card needs. Root reads its plan: nobody else can tell that
    the rescue image, which is the way back, cannot be read.
    """
    env = _reference_host(tmp_path)
    rescue = "/boot/initramfs-0-rescue-%s.img" % fakes.MACHINE_ID
    fakes.SysfsBuilder(env.root, env).write(rescue, b"damaged", mode=0o600)
    ui = _LocalPage(monkeypatch, env)
    ui.check()
    assert ui.fixes() == {}
    monkeypatch.setitem(hostclient.GUI_ACTIONS, "setup-vfio", True)
    ui.check()
    ui.commands()
    title = "Passthrough GPU binding at 0000:01:00.0"
    assert list(ui.fixes()) == [title]
    ui.fix(title)
    assert _shown(ui.dialog).buttons == {"Cancel": True, "Show Changes": True}
    ui.click("show")
    ui.settle()
    shown = _shown(ui.dialog)
    assert (shown.icon, shown.message) == ("dialog-warning", _READ_IT)
    assert shown.text.startswith(
        "Warning: lsinitrd cannot read %s.\n\n"
        "Warning: No boot entry is left without early binding. If the screen stays dark after a "
        "start: " % rescue
    )
    ui.click("apply")
    ui.settle()
    assert [line.split(" --expect-plan ")[0] for line in ui.commands()] == [
        "# setup-vfio --gpu 0000:01:00.0 --dry-run --json",
        "# setup-vfio --gpu 0000:01:00.0 --yes --json",
        "$ check --setup-only --json",
    ]
    shown = _shown(ui.dialog)
    # What the user has read is not new
    assert (shown.icon, shown.message) == ("emblem-default", "The change was made.")
    assert "Warning: " not in shown.text
    assert shown.notes == ["restart"]
    # Each step of the way back is a line of its own
    lines = shown.text.split("\n")
    start = lines.index("If the desktop does not come up after the restart:")
    assert [line[:3] for line in lines[start + 1 :]] == ["1. ", "2. ", "3. "]
    assert "Building the boot image" not in shown.text
    assert _history(env) == [("setup-vfio", "applied")]


###################
# The blueVM menu #
###################


def test_bluevm_ui_menu(monkeypatch):
    """The real setup_menu() on the menubar of the real ui/manager.ui"""
    monkeypatch.setattr(uimenu, "Gtk", _FakeGtk())
    manager = _FakeGObjectUI("manager.ui", "vmm-manager")
    menubar = manager.widget("menubar1")
    menus = _children(menubar)
    assert [_rec(menu).ui_properties["label"] for menu in menus] == [
        "_File",
        "_Edit",
        "_View",
        "_Help",
    ]

    uimenu.setup_menu(manager)
    (item,) = [menu for menu in _children(menubar) if menu not in menus]
    # The blueVM menu goes before Help, which stays the last menu
    assert _children(menubar) == menus[:-1] + [item, menus[-1]]
    assert _rec(item).args == ("_blueVM",)
    # Shown, and so are the items of its submenu: show_all() of a menu item
    # shows its submenu, show() would not
    assert _hidden(menubar) == []
    (submenu,) = _last(item, "set_submenu")
    assert all(_visible(entry) for entry in _children(submenu))
    # Each item gets the manager window
    assert [(_rec(entry).args[0], _rec(entry).signals) for entry in _children(submenu)] == [
        ("_Host Check...", {"activate": [(uimenu._host_check_cb, (manager,))]}),
        ("_New Windows VM...", {"activate": [(uimenu._new_vm_cb, (manager,))]}),
        ("Continue _Setup...", {"activate": [(uimenu._continue_setup_cb, (manager,))]}),
    ]


_MENU_ITEMS = (
    (uimenu._host_check_cb, "Host Check"),
    (uimenu._new_vm_cb, "New Windows VM"),
    (uimenu._continue_setup_cb, "Continue Setup"),
)


@pytest.mark.parametrize(("callback", "title"), _MENU_ITEMS)
def test_bluevm_ui_menu_host_check(monkeypatch, callback, title):
    """
    The real _host_check_cb() and the handlers of the other two items need a
    connection that is selected and active: else a message says what to do,
    and no window opens
    """
    env = _fake_ui(monkeypatch)
    monkeypatch.setattr(
        uiwizard.vmmBlueVMWizard, "show_instance", lambda *args: pytest.fail("The wizard opened")
    )

    def message(conn):
        manager = _FakeManager(conn)
        callback(None, manager)
        assert not _FakeWindow._instances
        ((method, text, hint, dialog_title),) = _rec(manager.err).calls
        assert (method, dialog_title) == ("val_err", title)
        return text, hint

    # No connection at all: nothing to select, add one first (HC-UI-3)
    assert message(None) == (
        "No connection is selected.",
        "Add a connection with File > Add Connection, then try again.",
    )
    # Connections, but none selected
    _rec(env.connmanager).conns = {"test:///x": _FakeConn("active"), "test:///y": None}
    assert message(None) == (
        "No connection is selected.",
        "Select a connection in the main window, then try again.",
    )
    # The selected connection is not active, or not yet, and so is the only
    # one, which nobody needs to select (gui-1)
    for state, hint in (
        (
            "disconnected",
            "Double-click it in the main window to connect it, and enter the password within 30 "
            "seconds when a window asks for it. Then try again.",
        ),
        ("connecting", "Wait until the main window shows it as connected, then try again."),
    ):
        conn = _FakeConn(state)
        assert message(conn) == ("The connection is not active.", hint)
        _rec(env.connmanager).conns = {"test:///x": conn}
        assert message(None) == ("The connection is not active.", hint)


@pytest.mark.parametrize(
    ("callback", "page"), [(uimenu._host_check_cb, 0), (uimenu._continue_setup_cb, 1)]
)
def test_bluevm_ui_menu_window(monkeypatch, callback, page):
    """
    "Host Check..." and "Continue Setup..." open the window of the selected
    connection on their page, through the real show_instance()
    """
    _fake_ui(monkeypatch)
    conn = _FakeConn("active")
    manager = _FakeManager(conn)
    callback(None, manager)
    assert not _rec(manager.err).calls
    (win,) = _FakeWindow._instances.values()
    assert win.conn is conn
    assert win.is_visible()
    pages = win.widget("bluevm-pages")
    assert pages.get_current_page() == page
    # The window is open on the other page: it changes to this one
    pages.set_current_page(1 - page)
    callback(None, manager)
    assert _FakeWindow._instances == {conn.get_uri(): win}
    assert pages.get_current_page() == page


@pytest.mark.parametrize("selected", [True, False])
def test_bluevm_ui_menu_new_vm(monkeypatch, selected):
    """New Windows VM... opens the wizard of the selected connection, or of the only one"""
    env = _fake_ui(monkeypatch)
    opened = []
    monkeypatch.setattr(
        uiwizard.vmmBlueVMWizard, "show_instance", lambda *args: opened.append(args)
    )
    conn = _FakeConn("active")
    _rec(env.connmanager).conns = {conn.get_uri(): conn}
    manager = _FakeManager(conn if selected else None)
    uimenu._new_vm_cb(None, manager)
    assert opened == [(manager, conn)]
    assert not _rec(manager.err).calls
    assert not _FakeWindow._instances


@pytest.mark.parametrize(
    ("callback", "page"), [(uimenu._host_check_cb, 0), (uimenu._continue_setup_cb, 1)]
)
def test_bluevm_ui_menu_only_conn(monkeypatch, callback, page):
    """
    gui-1: right after the start of virt-manager nothing is selected. With one
    connection the first click in the menu opens its window all the same.
    """
    env = _fake_ui(monkeypatch)
    conn = _FakeConn("active")
    _rec(env.connmanager).conns = {conn.get_uri(): conn}
    manager = _FakeManager(None)
    callback(None, manager)
    assert not _rec(manager.err).calls
    (win,) = _FakeWindow._instances.values()
    assert win.conn is conn
    assert win.widget("bluevm-pages").get_current_page() == page


def test_bluevm_ui_menu_selected_vm(monkeypatch):
    """
    gui-21: Continue Setup... asks the Setup tab for the VM that is selected
    in the main window, and the Host Check does not
    """
    _fake_ui(monkeypatch)
    conn = _FakeConn("active")
    vm = gtkstub.FakeDomain(conn, "win11", "uuid-of-vm")
    uimenu._continue_setup_cb(None, _FakeManager(conn, vm))
    (win,) = _FakeWindow._instances.values()
    assert win._setup._wanted == "uuid-of-vm"
    other = gtkstub.FakeDomain(conn, "win10", "uuid-of-other")
    uimenu._host_check_cb(None, _FakeManager(conn, other))
    assert win._setup._wanted == "uuid-of-vm"
    uimenu._continue_setup_cb(None, _FakeManager(conn, other))
    assert win._setup._wanted == "uuid-of-other"
    # Only the connection is selected: the tab keeps its VM
    uimenu._continue_setup_cb(None, _FakeManager(conn))
    assert win._setup._wanted == "uuid-of-other"


#####################
# The blueVM window #
#####################


def test_bluevm_ui_window_init(monkeypatch):
    """The real vmmBlueVM.__init__() on a stand-in builder"""
    env = _fake_ui(monkeypatch)
    conn = _FakeConn("active")
    win = _FakeWindow(conn)
    assert _rec(win.builder).filename == "bluevm-window.ui"
    # The window of the .ui file, hidden until show()
    assert win.topwin is win.widget("vmm-bluevm")
    assert not win.is_visible()
    # The Host Check page and the Setup tab of the connection, in the
    # notebook of the window
    pages = {"hostcheck": win._hostcheck, "setup": win._setup}
    boxes = []
    for name, page in pages.items():
        assert page.conn is conn
        assert page.topwin is win.topwin
        box = win.widget(name + "-align")
        assert _children(box) == [page.top_box]
        boxes.append(box)
    assert _children(win.widget("bluevm-pages")) == boxes
    assert tuple(pages) == uiwindow._PAGES
    assert [_ui_label("bluevm-window.ui", name + "-tab-label") for name in pages] == [
        "_Host Check",
        "_Setup",
    ]
    # The title names the connection and follows its state
    assert _last(win.topwin, "set_title") == ("QEMU/KVM - blueVM",)
    setup = win._setup
    assert _rec(conn).signals == {
        "state-changed": [
            win._hostcheck._conn_state_changed_cb,
            setup._conn_state_changed_cb,
            win._conn_state_changed_cb,
        ],
        "vm-added": [setup._vm_added_cb],
        "vm-removed": [setup._vm_removed_cb],
    }
    _rec(conn).pretty_desc = "QEMU/KVM: example.org"
    conn.emit("state-changed")
    assert _last(win.topwin, "set_title") == ("QEMU/KVM: example.org - blueVM",)
    # The window goes away with its connection, through the real
    # _cleanup_on_conn_removed(), and only with its own
    env.connmanager.emit("conn-removed", "test:///other")
    assert win.conn is conn
    env.connmanager.emit("conn-removed", conn.get_uri())
    assert win.conn is None
    assert _rec(conn).signals == {"state-changed": [], "vm-added": [], "vm-removed": []}


def test_bluevm_ui_window_show(monkeypatch):
    """The real show() and close() of the window"""
    env = _fake_ui(monkeypatch)
    win = _FakeWindow(_FakeConn("active"))
    page = win._hostcheck

    win.show()
    assert win.is_visible()
    # The .ui files show everything but the offer to check as root and the
    # status icon while the checks run: the window, its menu and the items
    # of the File menu, its notebook, the page and its buttons. The Setup tab
    # hides what depends on a VM until it has read the VMs.
    hidden = _hidden(win.topwin)
    assert hidden[:2] == [
        page.widget("hostcheck-root-box"),
        page.widget("hostcheck-status-icon"),
    ]
    names = {_rec(widget).ui_id for widget in hidden[2:]}
    assert {"setup-empty", "setup-scroll", "setup-start"} < names
    assert all(name.startswith("setup-") for name in names)
    # A shown blueVM window keeps virt-manager running when the manager
    # window closes, checks the host and reads the VMs
    assert _rec(env.engine).windows == 2
    assert len(page._threads) == 1
    assert len(win._setup._threads) == 1
    assert _status(page)[2] == _CHECKING
    # Shown again while it is shown: only brought to the front
    win.show()
    assert _count(win.topwin, "present") == 2
    assert _rec(env.engine).windows == 2
    assert len(page._threads) == 1
    assert len(win._setup._threads) == 1
    assert not page._run_pending

    win.close()
    assert _rec(env.engine).windows == 1


def test_bluevm_ui_window_pages(monkeypatch):
    """
    show() opens the page that the caller names and keeps the page without
    a name. A page that comes to the front reads again what it shows: the
    host may have changed since.
    """
    _fake_ui(monkeypatch)
    win = _FakeWindow(_FakeConn("active"))
    pages = win.widget("bluevm-pages")
    selected = []
    monkeypatch.setattr(win._setup, "select_vm", selected.append)

    def started():
        """The numbers of new workers of the two pages"""
        found = [len(win._hostcheck._threads), len(win._setup._threads)]
        del win._hostcheck._threads[:], win._setup._threads[:]
        # The checks ended: a run while they run waits for them
        win._hostcheck._worker_running = win._hostcheck._run_pending = False
        return found

    win.show(page="setup", vm_uuid="uuid-of-vm")
    assert pages.get_current_page() == 1
    assert selected == ["uuid-of-vm"]
    assert started() == [1, 1]
    win.show()
    assert pages.get_current_page() == 1
    assert selected == ["uuid-of-vm"]
    assert started() == [0, 0]
    # "Open Host Check" and the menu item, while the window is open. Run
    # Again is off during the check: the keyboard starts at the tab
    assert _rec(win.topwin).focus is None
    win.show(page="hostcheck")
    assert pages.get_current_page() == 0
    assert started() == [1, 0]
    assert _rec(win.topwin).focus is pages
    # A click on the tab
    pages.set_current_page(1)
    assert started() == [0, 1]
    pages.set_current_page(0)
    assert started() == [0, 0]

    # Hidden: nothing is read before the window shows
    win.close()
    pages.set_current_page(1)
    assert started() == [0, 0]
    win.show()
    assert pages.get_current_page() == 1
    assert started() == [1, 1]
    with pytest.raises(ValueError):
        win.show(page="bogus")


def test_bluevm_ui_window_wizard(monkeypatch):
    """New Windows VM... of the Setup tab opens the wizard of the connection"""
    win = _new_window(monkeypatch, _FakeConn("active"))
    opened = []
    monkeypatch.setattr(
        uiwizard.vmmBlueVMWizard, "show_instance", lambda *args: opened.append(args)
    )
    win.show(page="setup")
    win._setup.widget("setup-new").clicked()
    assert opened == [(win, win.conn)]


def test_bluevm_ui_window_close(monkeypatch):
    env = _fake_ui(monkeypatch)
    win = _FakeWindow(_FakeConn("active"))
    win.show()
    hidden = _count(win.topwin, "hide")

    # The delete-event handler: a true value means "handled", so GTK
    # hides the window instead of destroying it
    assert win.close(win.topwin, None) == 1
    assert not win.is_visible()
    assert _count(win.topwin, "hide") == hidden + 1
    assert _rec(env.engine).windows == 1

    # A second close request for the hidden window: still handled, the
    # window counter drops only once (HC-UI-2)
    assert win.close(win.topwin, None) == 1
    assert win.close() == 1
    assert _count(win.topwin, "hide") == hidden + 1
    assert _rec(env.engine).windows == 1


def test_bluevm_ui_window_instances(monkeypatch, caplog):
    """
    The real show_instance() and cleanup() of the window: one window per
    connection, shown by every call, and cleaned up with its pages when its
    connection goes away
    """
    env = _fake_ui(monkeypatch)
    conn = _FakeConn("active")
    other = _FakeConn("active", uri="test:///bluevm-other")
    manager = _FakeManager(conn)

    _FakeWindow.show_instance(manager, conn)
    (win,) = _FakeWindow._instances.values()
    assert _FakeWindow._instances == {"test:///bluevm": win}
    assert win.conn is conn
    assert win.is_visible()
    assert _rec(env.engine).windows == 2
    # The window of the connection again: the same one, brought to the front
    _FakeWindow.show_instance(manager, conn)
    assert _FakeWindow._instances == {"test:///bluevm": win}
    assert _count(win.topwin, "present") == 2
    assert _rec(env.engine).windows == 2
    # Another connection gets a window of its own
    _FakeWindow.show_instance(manager, other)
    (other_win,) = [window for window in _FakeWindow._instances.values() if window is not win]
    assert _FakeWindow._instances == {"test:///bluevm": win, "test:///bluevm-other": other_win}
    assert other_win.conn is other
    assert _rec(env.engine).windows == 3
    assert not _rec(manager.err).calls

    # The connection goes away: its window closes, and the window and its
    # pages let go of the connection and of their widgets
    pages = [win._hostcheck, win._setup]
    topwin = win.topwin
    env.connmanager.emit("conn-removed", "test:///bluevm")
    assert _FakeWindow._instances == {"test:///bluevm-other": other_win}
    assert win.conn is None
    assert win._hostcheck is None
    assert win._setup is None
    assert [page.conn for page in pages] == [None, None]
    assert [page.top_box for page in pages] == [None, None]
    assert _rec(conn).signals == {"state-changed": [], "vm-added": [], "vm-removed": []}
    assert not _visible(topwin)
    assert _count(topwin, "destroy") == 1
    assert _rec(env.engine).windows == 2
    # The window of the other connection stays
    assert other_win.conn is other
    assert other_win.is_visible()
    assert len(_rec(env.connmanager).handlers) == 1
    # cleanup() logs an error instead of raising it
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_bluevm_ui_window_menu_handlers(monkeypatch):
    """
    The handlers that the real vmmBlueVM.__init__() connects to the menu
    items, the Close button and the window of the .ui file, emitted like
    GTK emits them
    """
    # virtManager.manager cannot be imported without a display (graphwidgets
    # builds a Gtk.StyleContext on import): put a stand-in in its place
    parents = []
    shown = []

    class _Manager:
        @classmethod
        def get_instance(cls, parentobj):
            parents.append(parentobj)
            return cls()

        def show(self):
            shown.append(self)

    fake_module = types.ModuleType("virtManager.manager")
    fake_module.vmmManager = _Manager
    monkeypatch.setitem(sys.modules, "virtManager.manager", fake_module)
    win = _new_window(monkeypatch, _FakeConn("active"))

    def run(widget_id, signal, *args):
        """
        Emit ``signal`` of a widget while the window is shown: the result of
        the handler and what it did
        """
        engine = _FakeEngine(windows=2)
        monkeypatch.setattr(uiwindow.vmmEngine, "_instance", engine)
        win.topwin.show()
        hidden = _count(win.topwin, "hide")
        shown.clear()
        ret = _emit(win.widget(widget_id), signal, *args)
        done = []
        if _count(win.topwin, "hide") > hidden:
            done.append("close")
        if shown:
            done.append("view manager")
        if _rec(engine).exited:
            done.append("quit")
        return ret, done

    # File > View Manager brings the manager back (HC-UI-4); errors go to
    # the blueVM window
    assert run("bluevm-menu-view-manager", "activate") == (None, ["view manager"])
    assert parents == [win]
    # File > Quit quits virt-manager, it does not only close this window
    # (HC-UI-4)
    assert run("bluevm-menu-quit", "activate") == (None, ["quit"])
    # File > Close, the Close button and Escape close the window
    assert run("bluevm-menu-close", "activate")[1] == ["close"]
    assert run("bluevm-close", "clicked")[1] == ["close"]
    escape = types.SimpleNamespace(keyval=Gdk.KEY_Escape)
    assert run("vmm-bluevm", "key-press-event", escape)[1] == ["close"]
    # The delete-event handler says "handled", so GTK hides the window
    # instead of destroying it (HC-UI-2)
    assert run("vmm-bluevm", "delete-event", None) == (1, ["close"])


###################
# The .ui files   #
###################


def _ui_objects(filename, cls):
    root = ET.parse(os.path.join(_UIDIR, filename)).getroot()
    return [obj for obj in root.iter("object") if obj.get("class") == cls]


def _ui_label(filename, name):
    """The translatable label of the object ``name`` of a .ui file"""
    (prop,) = [
        obj.find("./property[@name='label']")
        for obj in ET.parse(os.path.join(_UIDIR, filename)).getroot().iter("object")
        if obj.get("id") == name
    ]
    assert prop.get("translatable") == "yes"
    return prop.text


def _ui_handlers(filename):
    """The handler names of the signals in a .ui file"""
    root = ET.parse(os.path.join(_UIDIR, filename)).getroot()
    return {signal.get("handler") for signal in root.iter("signal")}


def test_bluevm_ui_window_menu():
    """
    The File menu of the blueVM window, like the one of Connection Details.
    A menu item without visible=True stays hidden in GTK 3, and so does its
    accelerator: File > Quit and Ctrl+Q would not work.
    """
    items = []
    for obj in _ui_objects("bluevm-window.ui", "GtkMenuItem"):
        label = obj.find("./property[@name='label']")
        assert label.get("translatable") == "yes"
        signal = obj.find("./signal[@name='activate']")
        accel = obj.find("./accelerator")
        shown = obj.find("./property[@name='visible']")
        items.append(
            (
                label.text,
                signal.get("handler") if signal is not None else None,
                (accel.get("key"), accel.get("modifiers")) if accel is not None else None,
                gtkstub.ui_boolean(shown.text) if shown is not None else False,
            )
        )
    assert items == [
        ("_File", None, None, True),
        ("_View Manager", "on_bluevm_menu_view_manager_activate", None, True),
        ("_Close", "on_bluevm_menu_close_activate", ("w", "GDK_CONTROL_MASK"), True),
        ("_Quit", "on_bluevm_menu_quit_activate", ("q", "GDK_CONTROL_MASK"), True),
    ]


def test_bluevm_ui_signal_handlers(monkeypatch):
    """
    The real __init__() of the window, of its pages and of the Fix dialog
    connects every handler that its .ui file names, and no other
    """
    win = _new_window(monkeypatch, _FakeConn("active"))
    dialog = _FakeHostSetup(print)
    for builder in (win.builder, win._hostcheck.builder, win._setup.builder, dialog.builder):
        record = _rec(builder)
        handlers = _ui_handlers(record.filename)
        assert handlers
        assert set(record.handlers) == handlers, record.filename
        assert all(callable(handler) for handler in record.handlers.values())


def test_bluevm_ui_setup_widgets():
    """
    The layout of the Fix dialog: no more buttons than the texts of the
    dialog explain, a plan that can be selected and copied in full, and
    nothing that Enter would click
    """
    objects = {}
    root = ET.parse(os.path.join(_UIDIR, "bluevm-hostsetup.ui")).getroot()
    for obj in root.iter("object"):
        specs = _property_specs(_ui_class(obj.get("class")))
        properties = {}
        for prop in obj.findall("property"):
            name = prop.get("name").rsplit("::", 1)[-1]
            properties[name] = prop.text
            assert not specs[name].flags & GObject.ParamFlags.DEPRECATED, name
            if name in ("label", "title"):
                assert prop.get("translatable") == "yes", prop.text
        objects[obj.get("id")] = (obj.get("class"), properties)

    window = objects["vmm-bluevm-hostsetup"][1]
    # Nothing else in the app can be used meanwhile: no VM starts from it
    assert window["modal"] == "True"
    assert "visible" not in window
    text = objects["hostsetup-text"][1]
    assert (text["editable"], text["monospace"], text["can-focus"]) == ("False", "True", "True")
    # Tab goes on to the buttons
    assert text["accepts-tab"] == "False"
    # The text wraps, so nothing scrolls sideways. With the policy "never" it
    # would ask for the width that it has, and the window could only grow.
    assert text["wrap-mode"] == "word-char"
    assert "hscrollbar-policy" not in objects["hostsetup-scroll"][1]
    # What the dialog sets to 0 for a new text is what scrolls the text
    assert objects["hostsetup-scroll"][1]["vadjustment"] == "hostsetup-vadjustment"

    # The buttons stay at the bottom, also while no text fills the window
    (packing,) = root.findall(".//object[@id='hostsetup-buttons']/../packing")
    assert packing.find("property[@name='pack-type']").text == "end"
    buttons = [name for name, (cls, _properties) in objects.items() if cls == "GtkButton"]
    labels = [_ui_label("bluevm-hostsetup.ui", name) for name in buttons]
    assert labels == ["_Cancel", "_Show Changes", "_Apply"]
    assert not any("can-default" in properties for _cls, properties in objects.values())

    # What a text tells the user to click has that name
    with open(uihostsetup.__file__, encoding="utf-8") as f:
        texts = [
            call.args[0].value
            for call in ast.walk(ast.parse(f.read()))
            if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "_"
        ]
    assert "_Close" in texts
    clicked = set(re.findall(r"[Cc]lick ([A-Z]\w+(?: [A-Z]\w+)*)", "\n".join(texts)))
    assert clicked == {"Apply"}
    assert clicked <= {label.replace("_", "") for label in labels}


@pytest.mark.parametrize(
    ("filename", "wide", "status"),
    [
        ("bluevm-hostcheck.ui", "hostcheck-intro", "hostcheck-status"),
        ("bluevm-hostsetup.ui", "hostsetup-summary", "hostsetup-status"),
    ],
)
def test_bluevm_ui_long_messages(filename, wide, status):
    """
    A long message of bluevm-host pushes no button off the screen. GTK makes
    a window as high as its labels are at its smallest width, so a label
    that is always shown keeps that width up; and a long word is broken.
    """
    labels = {
        obj.get("id"): {prop.get("name"): prop.text for prop in obj.findall("property")}
        for obj in _ui_objects(filename, "GtkLabel")
    }
    assert (labels[wide]["visible"], labels[wide]["width-chars"]) == ("True", "60")
    assert (labels[status]["wrap"], labels[status]["wrap-mode"]) == ("True", "word-char")
    assert all(properties["wrap"] == "True" for properties in labels.values())


def test_bluevm_ui_setup_accessible_names():
    """
    Each widget of the Fix dialog that takes input, and the button of the
    run as root, has its id as its accessible name, which is not translated
    """
    objects = [
        obj
        for cls in ("GtkButton", "GtkTextView")
        for obj in _ui_objects("bluevm-hostsetup.ui", cls)
    ]
    assert len(objects) == 4
    objects += [
        obj
        for obj in _ui_objects("bluevm-hostcheck.ui", "GtkButton")
        if obj.get("id") == "hostcheck-root-run"
    ]
    assert len(objects) == 5
    for obj in objects:
        prop = obj.find(
            "child[@internal-child='accessible']/object"
            "/property[@name='AtkObject::accessible-name']"
        )
        assert (prop.text, prop.get("translatable")) == (obj.get("id"), None)


def test_bluevm_ui_files_registered():
    """
    blueVM .ui files are named ui/bluevm-*.ui (ARSITEKTUR rule 1, HC-UI-7),
    installed by ui/meson.build and translated through po/POTFILES.
    """
    names = [os.path.basename(path) for path in glob.glob(os.path.join(_UIDIR, "bluevm*.ui"))]
    assert {"bluevm-window.ui", "bluevm-hostcheck.ui", "bluevm-setup.ui"} <= set(names)
    assert "bluevm-hostsetup.ui" in names

    with open(os.path.join(_UIDIR, "meson.build"), encoding="utf-8") as f:
        meson = f.read()
    with open(os.path.join(utils.TOPDIR, "po", "POTFILES"), encoding="utf-8") as f:
        potfiles = f.read().splitlines()
    for name in names:
        assert fnmatch.fnmatch(name, "bluevm-*.ui"), name
        assert "'%s'" % name in meson, name
        assert "ui/%s" % name in potfiles, name


##########################
# Import without display #
##########################

# Imports the module sys.argv[1] like the app does, after virtManager.config,
# in the test environment of tests/__init__.py, then checks that GTK opened
# no display
_NO_DISPLAY_IMPORT = """
import importlib
import sys

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
import tests
import virtManager.config

importlib.import_module(sys.argv[1])
from gi.repository import Gdk

assert Gdk.Display.get_default() is None, "GTK opened a display"
"""


def test_bluevm_ui_no_display_imports():
    """
    Each module of virtManager/bluevm imports without a display, in a
    process of its own (T-01, FASE3-WIZARD 6.6): a module that imports
    virtManager.vmwindow or virtManager.createvm at module level aborts the
    process (SIGABRT), which would end a whole pytest run. The test globs
    the directory, so a new module joins it when it exists.
    """
    paths = sorted(glob.glob(os.path.join(utils.TOPDIR, "virtManager", "bluevm", "*.py")))
    names = []
    for path in paths:
        module = os.path.splitext(os.path.basename(path))[0]
        names.append(
            "virtManager.bluevm" if module == "__init__" else "virtManager.bluevm." + module
        )
    assert {"virtManager.bluevm", "virtManager.bluevm.setup", "virtManager.bluevm.window"} <= set(
        names
    )
    env = gtkstub.no_display_environ(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    assert "DISPLAY" not in env
    assert "WAYLAND_DISPLAY" not in env
    for name in names:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", _NO_DISPLAY_IMPORT, name],
            cwd=utils.TOPDIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, (name, proc.returncode, proc.stderr[-3000:])
    # And none in this process
    assert Gdk.Display.get_default() is None
