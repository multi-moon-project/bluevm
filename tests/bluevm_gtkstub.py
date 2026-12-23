# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Stand-ins for GTK objects and virt-manager objects, shared by the blueVM GTK
test files: tests/test_bluevm_ui.py and every tests/test_bluevm_*_ui.py
(tests/conftest.py, _is_bluevm_gtk_test()). With them the real methods of
the blueVM UI classes run without a display, without libvirt and without
the host. tests/test_bluevm_ui.py tests the stand-ins against the real
classes.

- import_ui_modules() imports Gtk and virt-manager modules while the
  environment has no display (no_display_environ()). Every GTK test file
  imports them through it, so no file relies on another having run first.
- A GTK stand-in (FakeObject, made by FakeGtk and FakeBuilder) refuses what
  an object of its real GTK class refuses, as far as FakeObject lists it,
  keeps its state in a private record (rec()) that the code under test
  cannot reach through a public attribute, and does what GTK 3 does for the
  calls that it models. A call that it does not model raises
  NotImplementedError: it makes up no return values and no effects.
- FakeGObjectUI stands in for vmmGObjectUI. Worker threads, idle callbacks
  and async jobs run when the test says so: run_thread(), run_idle() and
  run_job(). A worker runs only after install_recorders() replaced every
  pure function that reads libvirt or the host (WORKER_FUNCTIONS), and
  only while no loaded virtManager.bluevm module keeps one of them that it
  got by name (check_workers()).
- The virt-manager stand-ins (FakeConn, FakeDomain, FakeConnManager,
  FakeEngine, FakeErr, FakeManager, FakeConfig, FakeAsyncJob,
  FakeStorageBrowser, FakeVMWindow) have only methods of the real classes,
  bound to their signatures, and no public attribute that the real classes
  lack: what they record is in a private record (rec()).
"""

# pylint: disable=protected-access
# The stand-ins get the methods of the real GTK classes at runtime, and the
# fake UI classes those of the real blueVM classes: pylint sees neither.
# pylint: disable=no-member

import ast
import copy
import functools
import importlib
import inspect
import math
import os
import re
import sys
import traceback
import types
import xml.etree.ElementTree as ET

import gi
import libvirt
import pytest

import virtinst.progress

from tests import utils

UIDIR = os.path.join(utils.TOPDIR, "ui")


##################################
# Imports of GTK and virtManager #
##################################

# The environment variables that decide which display GTK opens
_DISPLAY_VARIABLES = ("DISPLAY", "WAYLAND_DISPLAY", "GDK_BACKEND", "NO_AT_BRIDGE")


def no_display_environ(environ):
    """
    A copy of the environment ``environ`` without a display for GTK: no
    DISPLAY and no WAYLAND_DISPLAY, the X11 backend, which finds no display
    without DISPLAY (the Wayland backend would still try the default
    socket), and no accessibility bus
    """
    clean = {
        name: value for name, value in environ.items() if name not in ("DISPLAY", "WAYLAND_DISPLAY")
    }
    clean["GDK_BACKEND"] = "x11"
    clean["NO_AT_BRIDGE"] = "1"
    return clean


def import_ui_modules(*names):
    """
    Import the modules ``names``, such as "gi.repository.Gtk" or
    "virtManager.bluevm.window", and return them in that order. GTK 3
    initializes on its first import and opens the default display when it
    finds one: the tests need none, so the environment has no display
    (no_display_environ()) while the modules are imported, and is restored
    afterwards. virtManager.config is imported before the other virtManager
    modules, like virtmanager.py does: else baseclass and lib.inspection
    import each other while half initialized.
    """
    saved = {name: os.environ.get(name) for name in _DISPLAY_VARIABLES}
    clean = no_display_environ(os.environ)
    try:
        for name in _DISPLAY_VARIABLES:
            if name in clean:
                os.environ[name] = clean[name]
            else:
                os.environ.pop(name, None)
        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")
        importlib.import_module("gi.repository.Gtk")
        if any(name.split(".")[0] == "virtManager" for name in names):
            importlib.import_module("virtManager.config")
        return tuple(importlib.import_module(name) for name in names)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


(
    Atk,
    GLib,
    GObject,
    Gtk,
    Pango,
    baseclass,
    vmmasyncjob,
    vmmconfig,
    vmmconnection,
    vmmconnmanager,
    vmmdomain,
    vmmengine,
    vmmerror,
    vmmstoragebrowse,
) = import_ui_modules(
    # Gtk loads Atk, so Atk needs no require_version()
    "gi.repository.Atk",
    "gi.repository.GLib",
    "gi.repository.GObject",
    "gi.repository.Gtk",
    "gi.repository.Pango",
    "virtManager.baseclass",
    "virtManager.asyncjob",
    "virtManager.config",
    "virtManager.connection",
    "virtManager.connmanager",
    "virtManager.object.domain",
    "virtManager.engine",
    "virtManager.error",
    "virtManager.storagebrowse",
)


###############################################
# Properties, signals and arguments of GTK 3 #
###############################################


def bind(func, *args, **kwargs):
    """
    The arguments of a call of ``func``, bound like Python binds them and
    with the defaults: TypeError for arguments that do not fit
    """
    bound = inspect.signature(func).bind(*args, **kwargs)
    bound.apply_defaults()
    return bound


@functools.lru_cache(maxsize=None)
def property_specs(cls):
    """
    The GParamSpecs of the properties of the real GObject class ``cls``, by
    name. list_properties() also initializes the class, which registers its
    signals for GObject.signal_lookup().
    """
    return {spec.name: spec for spec in cls.list_properties()}


def check_property(cls, name):
    """The GParamSpec of property ``name``: TypeError like PyGObject's if ``cls`` lacks it"""
    spec = property_specs(cls).get(name.replace("_", "-"))
    if spec is None:
        raise TypeError("gobject `%s' doesn't support property `%s'" % (cls.__gtype__.name, name))
    return spec


def check_signal(cls, detailed_signal):
    """TypeError like PyGObject's if ``cls`` has no signal ``detailed_signal``"""
    property_specs(cls)
    if not GObject.signal_lookup(detailed_signal.split("::")[0], cls):
        raise TypeError("%s: unknown signal name: %s" % (cls.__gtype__.name, detailed_signal))


def signal_query(cls, detailed_signal):
    """
    The flags (GObject.SignalFlags) and the parameter types of the signal
    ``detailed_signal`` of ``cls``: TypeError like check_signal() if there
    is no such signal
    """
    check_signal(cls, detailed_signal)
    # A SignalQuery, or a plain tuple in older PyGObject versions
    query = GObject.signal_query(detailed_signal.split("::")[0], cls)
    return query[3], tuple(query[5])


def ui_class(name):
    """The real class of a class name in a .ui file: GtkBox is Gtk.Box, AtkObject Atk.Object"""
    for prefix, module in (("Gtk", Gtk), ("Atk", Atk)):
        if name.startswith(prefix):
            return getattr(module, name[len(prefix) :])
    raise ValueError("No real class for %s" % name)


# Gtk.Builder reads these texts of a .ui file as booleans, in any case
UI_BOOLEANS = {"1": True, "y": True, "t": True, "yes": True, "true": True}
UI_BOOLEANS.update({"0": False, "n": False, "f": False, "no": False, "false": False})


def ui_boolean(text):
    """A boolean of a .ui file: ValueError for a text that Gtk.Builder refuses"""
    value = UI_BOOLEANS.get((text or "").lower())
    if value is None:
        raise ValueError("Could not parse boolean '%s'" % text)
    return value


def enum_value(enum, value):
    """
    ``value`` (a member, a number, a nick or a name) as a member of the GEnum
    class ``enum``
    """
    if isinstance(value, str):
        for member in enum.__enum_values__.values():
            if value in (member.value_nick, member.value_name):
                return member
        raise ValueError("Could not parse enum: '%s'" % value)
    return enum(int(value))


# The numbers of a .ui file that the stand-ins read: decimal integers, and
# floating point numbers without hexadecimal digits, infinities or NaN
_UI_INTEGER = re.compile(r"^[+-]?(0|[1-9][0-9]*)$")
_UI_FLOAT = re.compile(r"^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?$")
_INTEGER_TYPES = (
    GObject.TYPE_CHAR,
    GObject.TYPE_UCHAR,
    GObject.TYPE_INT,
    GObject.TYPE_UINT,
    GObject.TYPE_LONG,
    GObject.TYPE_ULONG,
    GObject.TYPE_INT64,
    GObject.TYPE_UINT64,
)


def ui_value(spec, text):
    """
    The value of the property ``spec`` (a GParamSpec) that the text
    ``text`` of a .ui file gives, read like Gtk.Builder reads it: ValueError
    for a text that Gtk.Builder refuses, NotImplementedError for one that
    the stand-ins do not read (an octal or hexadecimal number, for example)
    """
    fundamental = GObject.type_fundamental(spec.value_type)
    text = text or ""
    if fundamental == GObject.TYPE_BOOLEAN:
        return ui_boolean(text)
    if fundamental in _INTEGER_TYPES:
        if not _UI_INTEGER.match(text):
            raise NotImplementedError("No stand-in for the integer '%s' of a .ui file" % text)
        return int(text)
    if fundamental in (GObject.TYPE_FLOAT, GObject.TYPE_DOUBLE):
        if not _UI_FLOAT.match(text):
            raise NotImplementedError("No stand-in for the number '%s' of a .ui file" % text)
        return float(text)
    if fundamental == GObject.TYPE_ENUM:
        if _UI_INTEGER.match(text):
            return enum_value(spec.value_type.pytype, int(text))
        return enum_value(spec.value_type.pytype, text)
    if fundamental == GObject.TYPE_STRING:
        return text
    raise NotImplementedError("No stand-in for .ui values of the type %s" % spec.value_type.name)


def tp_name(value):
    """
    The C name (tp_name) of the type of ``value``, which PyGObject's
    "Must be ..." errors use: the class name of a Python class
    ("Fraction"), but "decimal.Decimal" for a type of a C extension. Python
    has no attribute for it; the error of str.join() names it. A stand-in
    has the tp_name of its real class.
    """
    if isinstance(value, FakeObject):
        return rec(value).cls.__name__
    if not isinstance(value, str):
        try:
            # Not an f-string: str.join() raises for what is no str
            "".join([value])  # noqa: FLY002
        except TypeError as e:
            found = re.fullmatch(r"sequence item 0: expected str instance, (.+) found", str(e))
            if found:
                return found.group(1)
    return type(value).__name__


def type_name(value):
    """
    The type of ``value`` as PyGObject names it when an object argument
    has the wrong class: the __module__ of ``value``, if it has one, and
    the tp_name of its type ("gi.overrides.Gtk.Adjustment", "object"). A
    stand-in is named like an object of its real class.
    """
    if isinstance(value, FakeObject):
        cls = rec(value).cls
        return "%s.%s" % (cls.__module__, cls.__name__)
    module = getattr(value, "__module__", None)
    name = tp_name(value)
    return "%s.%s" % (module, name) if isinstance(module, str) else name


# The integer types of GObject introspection and their ranges
INT_RANGES = {
    "gint8": (-(2**7), 2**7 - 1),
    "guint8": (0, 2**8 - 1),
    "gint16": (-(2**15), 2**15 - 1),
    "guint16": (0, 2**16 - 1),
    "gint32": (-(2**31), 2**31 - 1),
    "guint32": (0, 2**32 - 1),
    "gint64": (-(2**63), 2**63 - 1),
    "guint64": (0, 2**64 - 1),
}
# The largest gfloat
GFLOAT_MAX = 3.4028234663852886e38


def is_number(value):
    """
    Whether PyGObject takes ``value`` as a number (PyNumber_Check()): a
    complex number, or an object whose type converts to int or float
    """
    if isinstance(value, complex):
        return True
    return any(hasattr(type(value), name) for name in ("__index__", "__int__", "__float__"))


def check_argument(arg, index, value):
    """
    Raise what PyGObject raises for ``value`` as the GI argument ``arg``
    (an ArgInfo; argument ``index`` of the call, counting self):

    - TypeError for None where ArgInfo.may_be_null() is false, except for a
      gboolean, which takes any value
    - for an integer: TypeError for a value that is no number (is_number())
      and for one that int() refuses, such as an infinity, NaN or a complex
      number, and OverflowError for an integer out of the range of its
      type. A gint8 or a guint8 also takes a str or bytes of one byte, as
      its byte (signed for a gint8); other str or bytes are a TypeError.
    - for a gfloat or a gdouble: TypeError for a value that is no number,
      what float() raises, and OverflowError for a finite gfloat out of its
      range: infinities and NaN are no overflow
    - TypeError for a value that is no str for a utf8 string, or no str or
      bytes for a file name
    - TypeError for a value that is no stand-in of the class of an object
      argument (or of a subclass), and for a callback that cannot be called

    Other types, such as enums, flags, structs, arrays and lists, are
    checked for None only.
    """
    type_info = arg.get_type_info()
    tag = type_info.get_tag_as_string()
    if value is None:
        if tag != "gboolean" and not arg.may_be_null():
            raise TypeError("Argument %d does not allow None as a value" % index)
    elif tag in INT_RANGES:
        if tag in ("gint8", "guint8") and isinstance(value, (str, bytes)):
            raw = value.encode("utf-8") if isinstance(value, str) else value
            if len(raw) != 1:
                raise TypeError("Must be a single character")
            number = raw[0] - 256 if tag == "gint8" and raw[0] > 127 else raw[0]
        else:
            if not is_number(value):
                raise TypeError("Must be number, not %s" % tp_name(value))
            try:
                number = int(value)
            except (OverflowError, TypeError, ValueError):
                raise TypeError("expected int argument") from None
        low, high = INT_RANGES[tag]
        if not low <= number <= high:
            raise OverflowError("%s not in range %s to %s" % (number, low, high))
    elif tag in ("gfloat", "gdouble"):
        if not is_number(value):
            raise TypeError("Must be number, not %s" % tp_name(value))
        number = float(value)
        if tag == "gfloat" and math.isfinite(number) and not -GFLOAT_MAX <= number <= GFLOAT_MAX:
            raise OverflowError("%s not in range %s to %s" % (number, -GFLOAT_MAX, GFLOAT_MAX))
    elif tag == "utf8" and not isinstance(value, str):
        raise TypeError("Must be string, not %s" % tp_name(value))
    elif tag == "filename" and not isinstance(value, (str, bytes)):
        raise TypeError("Must be bytes, not %s" % tp_name(value))
    elif tag == "interface":
        info = type_info.get_interface()
        kind = type(info).__name__
        if kind in ("ObjectInfo", "InterfaceInfo"):
            namespace, name = info.get_namespace(), info.get_name()
            expected = getattr(importlib.import_module("gi.repository." + namespace), name)
            if not (isinstance(value, FakeObject) and issubclass(rec(value).cls, expected)):
                raise TypeError(
                    "argument %s: Expected %s.%s, but got %s"
                    % (arg.get_name(), namespace, name, type_name(value))
                )
        elif kind == "CallbackInfo" and not callable(value):
            raise TypeError("Callback needs to be a function or method not %s" % tp_name(value))


def check_arguments(real, bound):
    """
    Raise what PyGObject raises for the arguments ``bound`` (bound like
    Python binds them, with the defaults) of a call of the GI function
    ``real``: check_argument() for each of them. A Python override, such
    as Gtk.Builder.connect_signals(), has no GI arguments: binding its
    arguments checks only how many there are.
    """
    info = getattr(real, "__func__", real)
    if not hasattr(info, "get_arguments"):
        return
    names = list(bound.signature.parameters)
    for arg in info.get_arguments():
        name = arg.get_name()
        # Python passes no destroy notify, no array length and the like
        if name in bound.arguments:
            check_argument(arg, names.index(name), bound.arguments[name])


# The fundamental types of the properties that take no None
NUMBER_TYPES = (
    GObject.TYPE_CHAR,
    GObject.TYPE_UCHAR,
    GObject.TYPE_INT,
    GObject.TYPE_UINT,
    GObject.TYPE_LONG,
    GObject.TYPE_ULONG,
    GObject.TYPE_INT64,
    GObject.TYPE_UINT64,
    GObject.TYPE_FLOAT,
    GObject.TYPE_DOUBLE,
    GObject.TYPE_ENUM,
    GObject.TYPE_FLAGS,
)


def _out_of_range(spec, value):
    return ValueError("value %r is invalid or out of range for property '%s'" % (value, spec.name))


def _enum_property_value(spec, value):
    """
    ``value`` as the enum property ``spec`` keeps it, converted like
    PyGObject 3.56 converts it (recorded): a str names a member by its
    nick, its C name or its Python name, in any case; a number goes through
    int() and must be a member of the enum; anything else is a TypeError
    """
    enum = spec.value_type.pytype
    if isinstance(value, str):
        wanted = value.lower()
        for member in enum.__enum_values__.values():
            if wanted in (
                member.value_nick.lower(),
                member.value_name.lower(),
                member.name.lower(),
            ):
                return member
        raise TypeError("could not convert string")
    if not is_number(value):
        raise TypeError("enum values must be strings or ints")
    try:
        number = int(value)
    except (OverflowError, TypeError, ValueError):
        raise TypeError("expected int argument") from None
    low, high = INT_RANGES["gint32"]
    if not low <= number <= high:
        raise OverflowError("%s not in range %s to %s" % (number, low, high))
    if number not in enum.__enum_values__:
        raise TypeError("Expected a %s, but got %s" % (gi_name(spec.value_type), tp_name(value)))
    return enum(number)


@functools.lru_cache(maxsize=None)
def gi_name(gtype):
    """
    The name of the GType ``gtype`` in the errors of PyGObject: the
    namespace and the name of its introspection data ("Gtk.Adjustment"),
    found through its Python class or, before PyGObject made that class,
    in the loaded namespaces; else the GType name
    """
    info = getattr(gtype.pytype, "__info__", None)
    repository = gi.Repository.get_default()
    for namespace in () if info else repository.get_loaded_namespaces():
        for candidate in repository.get_infos(namespace):
            if hasattr(candidate, "get_g_type") and candidate.get_g_type() == gtype:
                info = candidate
    if info is None:
        return gtype.name
    return "%s.%s" % (info.get_namespace(), info.get_name())


def _object_property_value(spec, value):
    """
    ``value`` (None, an object or a stand-in) as the object or interface
    property ``spec`` keeps it: TypeError like PyGObject's for anything
    else and for an object whose class is no ``spec.value_type``
    """
    if isinstance(value, FakeObject):
        gtype = rec(value).cls.__gtype__
    elif isinstance(value, GObject.Object):
        gtype = type(value).__gtype__
    else:
        gtype = None
    if value is None or (gtype and GObject.type_is_a(gtype, spec.value_type)):
        return value
    raise TypeError(
        "argument self: Expected %s, but got %s" % (gi_name(spec.value_type), type_name(value))
    )


def property_value(spec, value):
    """
    ``value`` as the property ``spec`` (a GParamSpec) keeps it, converted
    like PyGObject converts the value of set_property(), of the props
    attribute and of the properties of a constructor: TypeError with
    PyGObject's message for None or a stand-in where a number goes, for
    what is no str where a string goes, for an object or a stand-in whose
    class is no ``spec.value_type`` and for what GObject.Value() refuses;
    an enum as _enum_property_value() converts it. GObject only warns about
    a number out of the range of the property (NaN included) and keeps the
    old value: ValueError here. A stand-in where a flags value, a boolean
    or a boxed value goes: NotImplementedError.
    """
    fundamental = GObject.type_fundamental(spec.value_type)
    if fundamental in (GObject.TYPE_OBJECT, GObject.TYPE_INTERFACE):
        return _object_property_value(spec, value)
    if fundamental == GObject.TYPE_ENUM:
        return _enum_property_value(spec, value)
    if fundamental in NUMBER_TYPES and (
        value is None or (fundamental != GObject.TYPE_FLAGS and isinstance(value, FakeObject))
    ):
        raise TypeError("Must be number, not %s" % tp_name(value))
    if fundamental == GObject.TYPE_STRING and not isinstance(value, (str, type(None))):
        raise TypeError("Must be string, not %s" % tp_name(value))
    if isinstance(value, FakeObject):
        raise NotImplementedError("No stand-in for %r as a %s" % (value, spec.value_type.name))
    value = GObject.Value(spec.value_type, value).get_value()
    minimum = getattr(spec, "minimum", None)
    maximum = getattr(spec, "maximum", None)
    if minimum is not None and maximum is not None and not minimum <= value <= maximum:
        raise _out_of_range(spec, value)
    return value


#####################
# GTK 3 stand-ins   #
#####################

# What the stand-ins refuse to model, in the tables below
REFUSED = "refused"
_CONSTRUCT_FLAGS = GObject.ParamFlags.CONSTRUCT | GObject.ParamFlags.CONSTRUCT_ONLY


def _lookup(table, cls, name):
    """The entry of ``table`` for ``name`` of the first class in the MRO of ``cls`` that has one"""
    for klass in cls.__mro__:
        entry = table.get((klass, name))
        if entry is not None:
            return entry
    return None


class Record:
    """
    The state of a stand-in object (FakeObject) of the real class ``cls``,
    out of the namespace of the stand-in: tests read it with rec()
    """

    def __init__(self, cls):
        self.cls = cls
        # The arguments of the constructor function that made the object,
        # such as Gtk.Image.new_from_icon_name()
        self.args = ()
        # Its id and its properties (as text, by name) in a .ui file
        self.ui_id = None
        self.ui_properties = {}
        # (method name, arguments) of each method call, and the arguments of
        # the last call of each method, as the real signature binds them
        self.calls = []
        self.last = {}
        # The values of the stored properties (_PROPERTIES), by name
        self.properties = {}
        # The widget tree: container children, the container, the submenu
        # of a menu item, the menu item of a submenu (get_attach_widget()),
        # the tab label of a notebook page (a <child type="tab"> of a .ui
        # file, whose parent is the notebook, but which is no page), the
        # label widget of a frame or an expander (its parent is the frame or
        # the expander, and get_children() lists it after the child), the
        # header of a list box row (set_header()), and the Atk.Object of
        # get_accessible()
        self.children = []
        self.parent = None
        self.submenu = None
        self.attach_widget = None
        self.tab_label = None
        self.label_widget = None
        self.header = None
        self.accessible = None
        # destroy(): whether the widget is in destruction now
        # (gtk_widget_in_destruction()), and whether it was destroyed
        self.in_destruction = False
        self.destroyed = False
        # Signal name: [(handler, user data)]
        self.signals = {}
        # The state of some classes: the group of a radio button (a list
        # that its members share, newest first, like the GSList of GTK), the
        # rows ([(id, text)]) and the cell renderers of a Gtk.ComboBoxText,
        # the spin buttons of an adjustment, the current page of a notebook,
        # the selected row of a list box (get_selected_row()), whether a
        # list box row is selected (is_selected()) and the widget that has
        # the focus of a window
        self.group = None
        self.rows = None
        self.cells = None
        self.spins = None
        self.current = None
        self.selected = None
        self.row_selected = False
        self.focus = None


class FakeObject:
    """
    Stand-in for an object of the real GObject class ``cls`` (Gtk.Box,
    Atk.Object, ...) that needs no display. Its state is in a Record that
    is no attribute of the real class, so the code under test cannot read
    or write stand-in state that a real object lacks.

    Like an object of ``cls`` it refuses:

    - reading an attribute that ``cls`` lacks (AttributeError: a GTK widget
      has no ``children`` or ``visible`` attribute). A field of the C
      struct, such as Gtk.Spinner.parent, is NotImplementedError.
    - every attribute write (AttributeError). A real widget would keep
      ``widget.visible = True`` as a plain Python attribute that changes
      nothing.
    - a method call whose arguments do not bind to the signature of the
      real method (TypeError), and for a GI method what check_argument()
      lists: None that the argument does not allow, a value of the wrong
      basic type, a number out of range, an object of the wrong class and
      a callback that cannot be called. Enums, flags, structs, arrays and
      lists are checked for None only; Python overrides, such as
      Gtk.Builder.connect_signals(), and builtins such as connect() for
      how many arguments they get only.
    - constructor properties that ``cls`` lacks or whose value has the
      wrong type, and unknown signals (TypeError).

    It models what GTK 3 does where a behavior is defined here: _METHODS
    for the methods of some classes, the generic _do_<method>() behaviors,
    and _PROPERTIES for properties, which also gives get_<property>() and
    set_<property>(). That covers containers, show(), show_all(),
    set_no_show_all(), hide(), present(), visible, sensitive, the spinner,
    submenus, list row headers, signals and their class handlers
    (_CLASS_HANDLERS), accessibles, get_property() and set_property(),
    entries, toggle, check and radio buttons, Gtk.ComboBoxText, spin
    buttons and adjustments, notebooks, list boxes and their rows, labels,
    expanders, the label widgets of frames and expanders, and the focus
    that a window gives a button, an entry, a combo box or a notebook. A
    set_*() method of ``cls`` that returns nothing and has no behavior here
    sets only its own property: the call is recorded and nothing else
    changes. Any other method needs a behavior here, else calling it raises
    NotImplementedError: the stand-in makes up no return values and no
    effects. What a table marks REFUSED raises NotImplementedError too,
    because GTK would change modelled state in a way that the stand-in
    does not model, such as the setters and the properties that put a
    widget into the widget tree (a title bar, the image of a button, a
    placeholder, a popover: _PROPERTIES and _METHODS). So do a .ui child
    of a type that the stand-in does not model (FakeBuilder), a widget that
    is no Gtk.Scrollable added to a Gtk.ScrolledWindow (GTK puts it in a
    viewport of its own), reading the visibility of a tab label (GTK
    changes it with its page and the show-tabs property of the notebook),
    get_children() of a button or a menu item (GTK makes a label child for
    its label) and of a widget that GTK makes with children of its own,
    such as a dialog (_MADE_WITH_CHILDREN), and adding a child to a
    container that GTK does not make its parent, such as a combo box, a
    dialog or a Gtk.FlowBox (_ADDS_ELSEWHERE). ``props`` reads and writes the
    properties of ``cls`` like the one of PyGObject; only the modelled
    properties can be read.

    It is stricter than GTK where GTK only warns about a bug of the caller:
    it raises for removing a widget that is no child, for adding a second
    child to a Gtk.Bin, a third one to a Gtk.Paned, a child of another
    class to a menu, a tool bar or a tool palette (_CHILD_CLASSES) or a
    widget that is in a container already, for a label widget of a frame or
    an expander that has a parent, for selecting a row of another list, for
    markup that Pango cannot parse, and for a call that would crash
    PyGObject (Gtk.RadioButton.set_group()
    with a list). It refuses to connect a signal that GTK emits inside a
    call that the stand-in models but that the stand-in never emits
    (_UNMODELLED_SIGNALS and every "notify"). destroy() does what GTK 3
    does to the modelled state, in the order of GTK (_destroy()): the
    widget leaves its container and is hidden, its "destroy" handlers run,
    then what is in it is destroyed (children, the label widget of a frame
    or an expander, the submenu of a menu item), and its handlers are
    disconnected, also for an emission that is running (emit()).
    """

    __slots__ = ("_record",)

    def __init__(self, cls, **properties):
        record = Record(cls)
        object.__setattr__(self, "_record", record)
        _init_state(self)
        items = [(check_property(cls, name), value) for name, value in properties.items()]
        # Construct properties first, like g_object_new(), then the others
        # in their order
        for spec, value in sorted(items, key=lambda item: not item[0].flags & _CONSTRUCT_FLAGS):
            _write_property(self, spec, value)

    def __repr__(self):
        record = self._record
        return "<stand-in %s %s>" % (record.cls.__gtype__.name, record.ui_id or hex(id(self)))

    def __setattr__(self, name, value):
        raise AttributeError(
            "'%s' object: the stand-in refuses to set the attribute '%s', use the GTK API"
            % (self._record.cls.__name__, name)
        )

    def __delattr__(self, name):
        raise AttributeError(
            "'%s' object: the stand-in refuses to delete the attribute '%s'"
            % (self._record.cls.__name__, name)
        )

    @property
    def props(self):
        return FakeProps(self)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        record = self._record
        real = getattr(record.cls, name, None)
        if real is None:
            raise AttributeError("'%s' object has no attribute '%s'" % (record.cls.__name__, name))
        if not callable(real):
            # A field of the C struct, such as Gtk.Spinner.parent
            raise NotImplementedError(
                "No stand-in for the field %s.%s" % (record.cls.__name__, name)
            )
        behavior = self._behavior(name)
        try:
            signature = inspect.signature(real)
        except (TypeError, ValueError):
            # Builtins such as GObject.Object.connect() have none
            signature = None
        # A set_*() method that returns nothing sets only its own property
        setter = (
            name.startswith("set_")
            and signature is not None
            and signature.return_annotation is None
        )

        def method(*args, **kwargs):
            if signature is not None:
                bound = signature.bind(self, *args, **kwargs)
                bound.apply_defaults()
                check_arguments(real, bound)
                args, kwargs = bound.args[1:], bound.kwargs
            if behavior is REFUSED:
                raise NotImplementedError(
                    "The stand-in does not model %s.%s()" % (record.cls.__name__, name)
                )
            if behavior is None and not setter:
                raise NotImplementedError(
                    "No stand-in behavior for %s.%s()" % (record.cls.__name__, name)
                )
            record.calls.append((name, args))
            record.last[name] = args
            return behavior(*args, **kwargs) if behavior else None

        return method

    def _behavior(self, name):
        """
        The behavior of the method ``name`` of the real class: a callable,
        REFUSED, or None when the stand-in models none
        """
        cls = self._record.cls
        found = _lookup(_METHODS, cls, name)
        if found is REFUSED:
            return REFUSED
        if found is not None:
            return functools.partial(found, self)
        generic = getattr(self, "_do_" + name, None)
        if generic is not None:
            return generic
        if name.startswith(("get_", "set_")):
            model = _lookup(_PROPERTIES, cls, name[4:].replace("_", "-"))
            if model is REFUSED:
                return REFUSED
            if model is not None:
                function = model.getter if name.startswith("get_") else model.setter
                if function is not None:
                    return functools.partial(function, self)
        return None

    def _adopt(self, child, position=-1):
        cls = self._record.cls
        if issubclass(cls, _ADDS_ELSEWHERE):
            raise NotImplementedError(
                "No stand-in for a child of a %s: GTK puts it into a widget of its own, "
                "or nowhere" % cls.__name__
            )
        # GTK refuses a widget that is in a container already, a child of
        # another class (_CHILD_CLASSES) and a third child of a Gtk.Paned
        child_record = child._record
        assert child_record.parent is None, "%r is in %r already" % (child, child_record.parent)
        for kind, needed in _CHILD_CLASSES:
            if issubclass(cls, kind):
                assert issubclass(child_record.cls, needed), "%r takes no %r" % (self, child)
        if issubclass(cls, Gtk.Paned):
            assert len(self._record.children) < 2, "%r cannot have more than 2 children" % self
        kids = self._record.children
        child_record.parent = self
        if not 0 <= position <= len(kids):
            position = len(kids)
        kids.insert(position, child)

    def _do_add(self, widget):
        _container_add(self, widget)

    def _do_pack_start(self, child, *ignore):
        self._adopt(child)

    def _do_insert(self, child, position):
        if issubclass(self._record.cls, Gtk.ListBox):
            _listbox_insert(self, child, position)
        else:
            self._adopt(child, position)

    def _do_remove(self, widget):
        _container_remove(self, widget)

    def _do_get_children(self):
        cls = self._record.cls
        # GTK makes a label child for the label of a button or a menu item
        # (GTK 3.24.52 under Xvfb), and other widgets with children of their
        # own (_MADE_WITH_CHILDREN), which the stand-in does not model
        if issubclass(cls, (Gtk.Button, Gtk.MenuItem) + _MADE_WITH_CHILDREN):
            raise NotImplementedError("No stand-in for the children of a %s" % cls.__name__)
        return children(self)

    def _do_get_parent(self):
        if issubclass(self._record.cls, Gtk.Menu):
            # GTK puts every Gtk.Menu in a popup Gtk.Window of its own
            # (GTK 3.24.52 under Xvfb), which the stand-in does not model
            raise NotImplementedError("No stand-in for the popup window of a Gtk.Menu")
        return self._record.parent

    def _do_destroy(self):
        _destroy(self)

    def _do_get_accessible(self):
        record = self._record
        if record.accessible is None:
            record.accessible = FakeObject(Atk.Object)
        return record.accessible

    def _do_connect(self, detailed_signal, handler, *data):
        if not isinstance(detailed_signal, str):
            raise TypeError(
                "GObject.connect() argument 1 must be str, not %s" % type(detailed_signal).__name__
            )
        cls = self._record.cls
        check_signal(cls, detailed_signal)
        name = detailed_signal.split("::")[0]
        if name == "notify" or _lookup(_UNMODELLED_SIGNALS, cls, name):
            raise NotImplementedError(
                "The stand-in of %s never emits %s: GTK emits it in calls that the stand-in "
                "models" % (cls.__name__, detailed_signal)
            )
        if not callable(handler):
            raise TypeError("second argument must be callable")
        self._record.signals.setdefault(detailed_signal, []).append((handler, data))
        return len(self._record.calls)

    def _do_emit(self, detailed_signal, *args):
        return emit(self, detailed_signal, *args)

    def _do_show(self):
        _set_visible(self, True)

    def _do_show_all(self):
        # gtk_widget_show_all() of GTK 3: nothing for a widget with
        # no-show-all; a menu item shows its submenu too; a Gtk.Menu shows
        # its items, but not itself (it shows when it pops up); a frame or
        # an expander shows its label widget after its child
        record = self._record
        if record.properties["no-show-all"]:
            return
        if record.submenu is not None:
            record.submenu._do_show_all()
        for child in children(self):
            child._do_show_all()
        if not issubclass(record.cls, Gtk.Menu):
            _set_visible(self, True)

    def _do_hide(self):
        _set_visible(self, False)

    def _do_present(self):
        # A window shows, its children keep their own visibility
        _set_visible(self, True)

    def _do_start(self):
        self._record.properties["active"] = True

    def _do_stop(self):
        self._record.properties["active"] = False

    def _do_set_submenu(self, submenu):
        _menu_item_set_submenu(self, submenu)

    def _do_get_submenu(self):
        return self._record.submenu

    def _do_get_attach_widget(self):
        return self._record.attach_widget

    def _do_set_header(self, header):
        self._record.header = header

    def _do_get_header(self):
        return self._record.header

    def _spec(self, name):
        """The GParamSpec of the property ``name``: TypeError like GObject's if there is none"""
        spec = property_specs(self._record.cls).get(name.replace("_", "-"))
        if spec is None:
            raise TypeError(
                "object of type `%s' does not have property `%s'"
                % (self._record.cls.__gtype__.name, name)
            )
        return spec

    def _do_get_property(self, property_name):
        spec = self._spec(property_name)
        if not spec.flags & GObject.ParamFlags.READABLE:
            raise TypeError("property '%s' is not readable" % spec.name)
        model = _lookup(_PROPERTIES, self._record.cls, spec.name)
        if model is REFUSED or model is None or model.getter is None:
            raise NotImplementedError(
                "No stand-in value for the property %s of %s"
                % (spec.name, self._record.cls.__name__)
            )
        return model.getter(self)

    def _do_set_property(self, property_name, value):
        spec = self._spec(property_name)
        if not spec.flags & GObject.ParamFlags.WRITABLE:
            raise TypeError("property '%s' is not writable" % spec.name)
        if spec.flags & GObject.ParamFlags.CONSTRUCT_ONLY:
            raise TypeError("property '%s' can only be set in constructor" % spec.name)
        _write_property(self, spec, value)


class FakeProps:
    """
    ``props`` of a stand-in, like the one of PyGObject: AttributeError for
    a name that is no property of the real class (list_properties()), else
    get_property() and set_property() of the stand-in
    """

    __slots__ = ("_owner",)

    def __init__(self, owner):
        object.__setattr__(self, "_owner", owner)

    def _name(self, name):
        spec = property_specs(rec(self._owner).cls).get(name.replace("_", "-"))
        if spec is None:
            raise AttributeError("'gi._gi.GProps' object has no attribute '%s'" % name)
        return spec.name

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._owner.get_property(self._name(name))

    def __setattr__(self, name, value):
        self._owner.set_property(self._name(name), value)


def _write_property(obj, spec, value):
    """
    Set the property ``spec`` of the stand-in ``obj`` like
    g_object_set_property(): property_value() checks the value, then the
    setter of _PROPERTIES runs. An unmodelled property changes nothing.
    """
    value = property_value(spec, value)
    cls = obj._record.cls
    model = _lookup(_PROPERTIES, cls, spec.name)
    if model is REFUSED:
        raise NotImplementedError(
            "No stand-in for the property %s of %s" % (spec.name, cls.__name__)
        )
    if model is not None and model.setter is not None:
        model.setter(obj, value)


##############################
# What the stand-ins model   #
##############################


class _Property:
    """
    How the stand-ins model a property: getter(obj) reads it, setter(obj,
    value) sets it like the C setter of GTK does, and a stored property
    keeps its value in Record.properties, with the default of the real
    property
    """

    __slots__ = ("getter", "setter", "stored")

    def __init__(self, getter=None, setter=None, stored=False):
        self.getter = getter
        self.setter = setter
        self.stored = stored


def _stored(name, convert=None, setter=None):
    """A stored property: the setter ``setter``, else one that keeps ``convert(value)``"""

    def get_stored(obj):
        return obj._record.properties[name]

    def set_stored(obj, value):
        obj._record.properties[name] = convert(value) if convert else value

    return _Property(get_stored, setter or set_stored, stored=True)


def _init_state(obj):
    """The state of a new object: the defaults of the stored properties, and per class"""
    record = obj._record
    cls = record.cls
    for name, spec in property_specs(cls).items():
        model = _lookup(_PROPERTIES, cls, name)
        if model is not REFUSED and model is not None and model.stored:
            record.properties[name] = spec.get_default_value()
    if issubclass(cls, Gtk.RadioButton):
        # gtk_radio_button_init(): a group of its own, and active
        record.group = [obj]
        record.properties["active"] = True
    if issubclass(cls, Gtk.ComboBoxText):
        record.rows = []
        # gtk_combo_box_text_constructed() packs one
        record.cells = [FakeObject(Gtk.CellRendererText)]
    if issubclass(cls, Gtk.Adjustment):
        record.spins = []
    if issubclass(cls, Gtk.SpinButton):
        # gtk_spin_button_init(): an adjustment from 0 to 0
        adjustment = FakeObject(Gtk.Adjustment)
        adjustment._record.spins.append(obj)
        record.properties["adjustment"] = adjustment


# Widgets and containers


def _is_tab_label(obj):
    """Whether ``obj`` is a tab label: a notebook is its parent, but it is no page of it"""
    parent = obj._record.parent
    return (
        parent is not None
        and issubclass(parent._record.cls, Gtk.Notebook)
        and obj not in parent._record.children
    )


def _get_visible(obj):
    """
    gtk_widget_get_visible(). The stand-in refuses it for a tab label: GTK
    3.24.52 (under Xvfb) shows and hides a tab label with its page when the
    notebook shows its tabs, after the .ui file set its flag, and leaves
    it alone when the notebook does not, which the stand-in does not model
    """
    if _is_tab_label(obj):
        raise NotImplementedError("No stand-in for the visibility of a tab label of a Gtk.Notebook")
    return obj._record.properties["visible"]


def _set_visible(obj, is_visible):
    """gtk_widget_set_visible(); a notebook follows the visibility of its pages"""
    record = obj._record
    is_visible = bool(is_visible)
    if record.properties["visible"] == is_visible:
        return
    record.properties["visible"] = is_visible
    parent = record.parent
    if parent is not None and not is_visible:
        # A window that hides keeps its focus
        _lose_focus(obj)
    # A tab label has the notebook as parent too, but is no page
    if (
        parent is not None
        and issubclass(parent._record.cls, Gtk.Notebook)
        and obj in parent._record.children
    ):
        _notebook_page_visible(parent, obj)


def _container_add(container, widget):
    """
    gtk_container_add() of GTK 3 for the class of ``container``. GTK only
    warns about a second child of a Gtk.Bin, and adds nothing: the
    stand-in refuses it. A Gtk.ScrolledWindow puts a widget that is no
    Gtk.Scrollable in a Gtk.Viewport of its own, which the stand-in does
    not model, like the containers of _ADDS_ELSEWHERE (FakeObject._adopt()).
    """
    record = container._record
    cls = record.cls
    if issubclass(cls, Gtk.ListBox):
        _listbox_insert(container, widget, -1)
    elif issubclass(cls, Gtk.Notebook):
        _notebook_add(container, widget)
    else:
        if issubclass(cls, Gtk.ScrolledWindow) and not issubclass(
            widget._record.cls, Gtk.Scrollable
        ):
            raise NotImplementedError(
                "No stand-in for the viewport that a Gtk.ScrolledWindow puts around a %s"
                % widget._record.cls.__name__
            )
        if issubclass(cls, Gtk.Bin):
            assert not record.children, "%r can only contain one widget, it has %r" % (
                container,
                record.children[0],
            )
        container._adopt(widget)


def _container_remove(container, widget):
    """
    gtk_container_remove() of GTK 3 for the class of ``container``: the
    label widget of a frame or an expander leaves it like with
    set_label_widget(None)
    """
    record = container._record
    if issubclass(record.cls, Gtk.Notebook) and not record.in_destruction:
        # GTK switches to another page first, which the stand-in does not
        # model: only the destruction of the notebook removes pages
        raise NotImplementedError("No stand-in for removing a page of a Gtk.Notebook")
    # GTK only warns: the stand-in refuses it
    assert widget._record.parent is container, "%r is not in %r" % (widget, container)
    _lose_focus(widget)
    if record.label_widget is widget:
        _set_label_widget(container, None)
    elif issubclass(record.cls, Gtk.Notebook):
        _notebook_remove(container, widget)
    elif issubclass(record.cls, Gtk.ListBox):
        _listbox_remove(container, widget)
    else:
        record.children.remove(widget)
        widget._record.parent = None


def _destroy(widget):
    """
    gtk_widget_destroy() of GTK 3.24.52 (recorded under Xvfb), on the
    modelled state: nothing for a widget in destruction (a "destroy" handler
    that destroys its widget, or its container, again). Else the dispose of
    its class drops what it drops first (_dispose_state()), the widget
    leaves its container and is hidden, its "destroy" handlers run, then the
    class handler (_destroy_class_handler()) destroys what is in it, and
    then GObject disconnects every handler of the widget: an emission that
    runs, such as the "clicked" whose handler destroyed the widget, runs
    none of them any more (emit()). A destroyed widget can be destroyed
    again: only the handlers connected since then run.
    """
    record = widget._record
    if record.in_destruction:
        return
    _dispose_state(widget)
    if record.parent is not None:
        _container_remove(record.parent, widget)
    record.properties["visible"] = False
    record.in_destruction = True
    try:
        emit(widget, "destroy")
    finally:
        record.in_destruction = False
    # g_object_real_dispose(): g_signal_handlers_destroy()
    record.signals.clear()


def _dispose_state(widget):
    """
    What the dispose of the class of ``widget`` drops before "destroy", of
    the modelled state, without signals: a Gtk.ComboBoxText its model (no
    active row; the stand-in refuses the methods that need the model), a
    Gtk.Entry its buffer (an empty text without a maximum length; a spin
    button refuses get_text(): GTK shows "" until the value changes)
    """
    record = widget._record
    record.destroyed = True
    if issubclass(record.cls, Gtk.ComboBoxText):
        record.rows = None
        record.cells = []
        record.properties["active"] = -1
    if issubclass(record.cls, Gtk.Entry) and not issubclass(record.cls, Gtk.SpinButton):
        record.properties["text"] = ""
        record.properties["max-length"] = 0


def _destroy_class_handler(widget):
    """
    The class handler of "destroy" (RUN_CLEANUP, after the handlers of
    connect()), down the class chain of GTK 3: a radio button leaves its
    group (gtk_radio_button_destroy()), a menu item destroys its submenu
    (gtk_menu_item_destroy()), a menu leaves its menu item
    (gtk_menu_destroy()), a container destroys its children in their order
    (gtk_container_destroy(); one that a handler took out or destroyed is
    gone already), then the label widget of a frame or an expander that it
    has then, and the widget drops its accessible
    (gtk_widget_real_destroy(): get_accessible() gives a new one)
    """
    record = widget._record
    if issubclass(record.cls, Gtk.RadioButton):
        _radio_leave_group(widget)
    if record.submenu is not None:
        _destroy(record.submenu)
    if record.attach_widget is not None:
        _menu_detach(widget)
    for child in list(record.children):
        if child._record.parent is widget:
            _destroy(child)
    if record.label_widget is not None:
        _destroy(record.label_widget)
    record.accessible = None


def _menu_item_set_submenu(item, submenu):
    """
    gtk_menu_item_set_submenu(): the old submenu leaves the item, the new
    one is attached to it (get_attach_widget()). GTK only warns about a
    menu that is attached elsewhere, and keeps it there while the item
    names it as its submenu: the stand-in refuses it.
    """
    record = item._record
    if record.submenu is submenu:
        return
    if submenu is not None:
        attached = submenu._record.attach_widget
        assert attached is None, "%r is attached to %r already" % (submenu, attached)
    if record.submenu is not None:
        _menu_detach(record.submenu)
    if submenu is not None:
        record.submenu = submenu
        submenu._record.attach_widget = item


def _menu_item_get_submenu(item):
    return item._record.submenu


def _menu_detach(menu):
    """gtk_menu_detach(): the menu leaves the menu item it is the submenu of"""
    menu_record = menu._record
    menu_record.attach_widget._record.submenu = None
    menu_record.attach_widget = None


# Buttons, toggle, check and radio buttons


def _button_clicked(obj):
    """gtk_button_clicked(): "clicked", with the class handler of the class"""
    emit(obj, "clicked")


def _toggle_toggled(obj):
    """gtk_toggle_button_toggled(): "toggled" only, the state stays"""
    emit(obj, "toggled")


def _toggle_set_active(obj, active):
    """gtk_toggle_button_set_active(): "clicked" when the state changes"""
    if obj._record.properties["active"] != bool(active):
        emit(obj, "clicked")


def _toggle_clicked(obj):
    """The class handler of "clicked" of a Gtk.ToggleButton: toggle, then "toggled\" """
    props = obj._record.properties
    props["active"] = not props["active"]
    emit(obj, "toggled")


def _radio_clicked(obj):
    """
    The class handler of "clicked" of a Gtk.RadioButton: an active button
    turns inactive only if another one of its group is active; an inactive
    one turns active and clicks the first other active one of its group
    """
    record = obj._record
    # A destroyed radio button has no group
    others = [button for button in record.group or [] if button is not obj]
    if record.properties["active"]:
        if not any(button._record.properties["active"] for button in others):
            return
        record.properties["active"] = False
    else:
        record.properties["active"] = True
        for button in others:
            if button._record.properties["active"]:
                emit(button, "clicked")
                break
    emit(obj, "toggled")


def _radio_set_group(obj, members):
    """
    gtk_radio_button_set_group() with the group ``members`` (the list of a
    group, or None): leave the old group, join the new one, emit
    "group-changed", and set_active(True) only without a group
    """
    record = obj._record
    if members is not None and obj in members:
        return
    old = record.group
    old_singleton = None
    if old is not None:
        old.remove(obj)
        if len(old) == 1:
            old_singleton = old[0]
    new_singleton = members[0] if members is not None and len(members) == 1 else None
    joined = members is not None and len(members) > 0
    if members is None:
        members = []
    members.insert(0, obj)
    record.group = members
    emit(obj, "group-changed")
    for singleton in (old_singleton, new_singleton):
        if singleton is not None:
            emit(singleton, "group-changed")
    _toggle_set_active(obj, not joined)


def _radio_set_group_property(obj, member):
    """The property "group": the group of the radio button ``member``"""
    _radio_set_group(obj, member._record.group if member is not None else None)


def _radio_set_group_method(obj, group):
    if group:
        # PyGObject frees the list that it passes, which GTK keeps: the
        # process crashes later
        raise RuntimeError(
            "Gtk.RadioButton.set_group() with a list crashes PyGObject: use join_group()"
        )
    _radio_set_group(obj, None)


def _radio_join_group(obj, group_source):
    """
    gtk_radio_button_join_group(): a source without a group (destroyed)
    gets a group of its own first, then ``obj`` joins it
    """
    if group_source is not None and group_source._record.group is None:
        _radio_set_group(group_source, None)
    _radio_set_group(obj, group_source._record.group if group_source is not None else None)


def _radio_get_group(obj):
    return list(obj._record.group or [])


def _radio_leave_group(obj):
    """
    gtk_radio_button_destroy(): ``obj`` leaves its group and has none, a
    member left alone gets "group-changed", then ``obj`` does if it had a
    group of more than one. Nobody turns active.
    """
    record = obj._record
    group = record.group
    if group is None:
        return
    was_in_group = len(group) > 1
    group.remove(obj)
    record.group = None
    if len(group) == 1:
        emit(group[0], "group-changed")
    if was_in_group:
        emit(obj, "group-changed")


def _new_radio(cls, group, *_label):
    """Gtk.RadioButton.new() and its variants with a label: refuse a list, it crashes PyGObject"""
    if group:
        raise RuntimeError(
            "Gtk.RadioButton.new*() with a list crashes PyGObject: use new*_from_widget()"
        )
    return FakeObject(cls)


def _new_radio_from_widget(cls, radio_group_member, *_label):
    obj = FakeObject(cls)
    if radio_group_member is not None:
        _radio_set_group(obj, radio_group_member._record.group)
    return obj


# Entries


def _entry_set_text(obj, text):
    """
    gtk_entry_set_text(): nothing for the same text, else "changed" once.
    GTK refuses None (props.text = None) with a critical warning: here a
    ValueError.
    """
    if text is None:
        raise ValueError("gtk_entry_set_text: assertion 'text != NULL' failed")
    props = obj._record.properties
    old = props["text"]
    text = str(text)
    if text == old:
        return
    if props["max-length"] > 0:
        text = text[: props["max-length"]]
    props["text"] = text
    if old or text:
        emit(obj, "changed")


def _entry_set_max_length(obj, length):
    """gtk_entry_set_max_length(): a longer text is cut, with "changed\" """
    props = obj._record.properties
    length = min(max(int(length), 0), 65535)
    props["max-length"] = length
    if 0 < length < len(props["text"]):
        props["text"] = props["text"][:length]
        emit(obj, "changed")


# Labels


def _strip_mnemonic(text):
    """
    The text of a label with use-underline and without markup: "_x" is
    "x", "__" is "_" and a "_" at the end goes
    """
    out = []
    index = 0
    while index < len(text):
        if text[index] == "_":
            out.append(text[index + 1 : index + 2])
            index += 2
        else:
            out.append(text[index])
            index += 1
    return "".join(out)


def _label_get_text(obj):
    """gtk_label_get_text(): the label without markup and mnemonics"""
    props = obj._record.properties
    label = props["label"]
    if props["use-markup"]:
        accel = "_" if props["use-underline"] else "\0"
        # Some PyGObject versions also return the boolean
        return Pango.parse_markup(label, -1, accel)[-2]
    if props["use-underline"]:
        return _strip_mnemonic(label)
    return label


def _label_set(obj, changes):
    """
    Change the properties ``changes`` (label, use-markup, use-underline) of
    a label. GTK warns about markup that Pango cannot parse and keeps the
    old text: the stand-in raises ValueError and changes nothing. GTK
    takes links (<a>), the stand-in does not model them.
    """
    props = obj._record.properties
    old = {name: props[name] for name in changes}
    props.update(changes)
    if not props["use-markup"]:
        return
    accel = "_" if props["use-underline"] else "\0"
    markup = props["label"]
    try:
        Pango.parse_markup(markup, -1, accel)
    except GLib.Error as e:
        props.update(old)
        if re.search(r"<a[\s>]", markup):
            raise NotImplementedError("No stand-in for links in the markup of a label") from e
        raise ValueError("Failed to set text from markup: %s" % e.message) from e


def _label_property(name, convert):
    def set_label_property(obj, value):
        _label_set(obj, {name: convert(value)})

    return _stored(name, setter=set_label_property)


def _label_set_text(obj, text):
    _label_set(obj, {"label": text, "use-markup": False, "use-underline": False})


def _label_set_markup(obj, text):
    _label_set(obj, {"label": text, "use-markup": True, "use-underline": False})


def _label_set_text_with_mnemonic(obj, text):
    _label_set(obj, {"label": text, "use-markup": False, "use-underline": True})


def _label_set_markup_with_mnemonic(obj, text):
    _label_set(obj, {"label": text, "use-markup": True, "use-underline": True})


def _new_label(cls, text):
    obj = FakeObject(cls)
    if text:
        _label_set_text(obj, text)
    return obj


def _new_label_with_mnemonic(cls, text):
    obj = FakeObject(cls)
    if text:
        _label_set_text_with_mnemonic(obj, text)
    return obj


# Gtk.ComboBoxText


def _combo_rows(combo):
    """
    The rows of the Gtk.ComboBoxText ``combo``, [(id, text)]. A destroyed
    one has no model: GTK takes no row then, with critical warnings for
    some methods, which the stand-in does not model.
    """
    rows = combo._record.rows
    if rows is None:
        raise NotImplementedError(
            "No stand-in for a Gtk.ComboBoxText without its model (destroyed)"
        )
    return rows


def _combo_insert(combo, position, row_id, text):
    """gtk_combo_box_text_insert(): no "changed", the active row keeps its row"""
    rows = _combo_rows(combo)
    props = combo._record.properties
    position = int(position)
    if not 0 <= position <= len(rows):
        position = len(rows)
    rows.insert(position, (row_id, text))
    if props["active"] >= position:
        props["active"] += 1


def _combo_append(combo, row_id, text):
    _combo_insert(combo, -1, row_id, text)


def _combo_append_text(combo, text):
    _combo_insert(combo, -1, None, text)


def _combo_prepend(combo, row_id, text):
    _combo_insert(combo, 0, row_id, text)


def _combo_prepend_text(combo, text):
    _combo_insert(combo, 0, None, text)


def _combo_insert_text(combo, position, text):
    _combo_insert(combo, position, None, text)


def _combo_remove(combo, position):
    """
    gtk_combo_box_text_remove(): nothing out of range; GtkComboBox emits
    "changed" for each deleted row while no row is active
    """
    rows = _combo_rows(combo)
    props = combo._record.properties
    position = int(position)
    if not 0 <= position < len(rows):
        return
    del rows[position]
    if props["active"] == position:
        props["active"] = -1
    elif props["active"] > position:
        props["active"] -= 1
    if props["active"] == -1:
        emit(combo, "changed")


def _combo_remove_all(combo):
    # gtk_list_store_clear() deletes the first row until none is left
    while _combo_rows(combo):
        _combo_remove(combo, 0)


def _combo_set_active(combo, index):
    """
    gtk_combo_box_set_active(): nothing for the active row, or for -1 when
    no row is active; else "changed", also for a row out of range, which
    leaves no row active
    """
    props = combo._record.properties
    index = int(index)
    if index < -1:
        # GTK logs a critical warning
        raise ValueError("gtk_combo_box_set_active: assertion 'index_ >= -1' failed")
    current = props["active"]
    if index == -1:
        if current == -1:
            return
        props["active"] = -1
    else:
        if index == current:
            return
        props["active"] = index if index < len(_combo_rows(combo)) else -1
    emit(combo, "changed")


def _combo_get_active_id(combo):
    active = combo._record.properties["active"]
    rows = _combo_rows(combo)
    return rows[active][0] if active >= 0 else None


def _combo_set_active_id(combo, active_id):
    """gtk_combo_box_set_active_id(): the first row with the id; None unsets"""
    if active_id is None:
        _combo_set_active(combo, -1)
        return True
    for index, (row_id, _text) in enumerate(_combo_rows(combo)):
        if row_id is not None and row_id == active_id:
            _combo_set_active(combo, index)
            return True
    return False


def _combo_set_active_id_property(combo, active_id):
    _combo_set_active_id(combo, active_id)


def _combo_get_active_text(combo):
    # None without an active row, also when a destroyed one has no model
    active = combo._record.properties["active"]
    return _combo_rows(combo)[active][1] if active >= 0 else None


def _combo_get_cells(combo):
    return list(combo._record.cells)


def _combo_has_entry(combo, has_entry):
    if has_entry:
        raise NotImplementedError("No stand-in for a Gtk.ComboBox with an entry")
    combo._record.properties["has-entry"] = False


# Adjustments and spin buttons

# The precision of gtk_spin_button_set_value()
_SPIN_EPSILON = 1e-10


def _adjustment_value_changed(adjustment):
    # Each spin button of the adjustment emits "value-changed"
    for spin in list(adjustment._record.spins):
        emit(spin, "value-changed")


def _clamped(props, value):
    """MIN(value, upper - page-size), then MAX(that, lower), like the C macros"""
    high = props["upper"] - props["page-size"]
    value = value if value < high else high
    return value if value > props["lower"] else props["lower"]


def _adjustment_set_value(adjustment, value):
    """gtk_adjustment_set_value(): clamped, "value-changed" when it changes"""
    props = adjustment._record.properties
    value = _clamped(props, float(value))
    if value != props["value"]:
        props["value"] = value
        _adjustment_value_changed(adjustment)


def _adjustment_configure(
    adjustment, value, lower, upper, step_increment, page_increment, page_size
):
    """gtk_adjustment_configure(): the bounds, then the clamped value"""
    props = adjustment._record.properties
    props["lower"] = float(lower)
    props["upper"] = float(upper)
    props["step-increment"] = float(step_increment)
    props["page-increment"] = float(page_increment)
    props["page-size"] = float(page_size)
    value = _clamped(props, float(value))
    if value != props["value"]:
        props["value"] = value
        _adjustment_value_changed(adjustment)


def _new_adjustment(cls, value, lower, upper, step_increment, page_increment, page_size):
    """gtk_adjustment_new() sets the value last"""
    obj = FakeObject(cls)
    props = obj._record.properties
    props.update(
        {
            "lower": float(lower),
            "upper": float(upper),
            "step-increment": float(step_increment),
            "page-increment": float(page_increment),
            "page-size": float(page_size),
        }
    )
    _adjustment_set_value(obj, value)
    return obj


def _spin_adjustment(spin):
    return spin._record.properties["adjustment"]


def _spin_get_value(spin):
    return _spin_adjustment(spin)._record.properties["value"]


def _spin_set_value(spin, value):
    """gtk_spin_button_set_value(): no change within 1e-10, NaN included"""
    value = float(value)
    if abs(value - _spin_get_value(spin)) > _SPIN_EPSILON:
        _adjustment_set_value(_spin_adjustment(spin), value)


def _spin_configure(spin, adjustment, _climb_rate, digits):
    """gtk_spin_button_configure(): always "value-changed" at the end"""
    props = spin._record.properties
    old = props["adjustment"]
    if adjustment is None:
        adjustment = old
    if adjustment is not old:
        old._record.spins.remove(spin)
        adjustment._record.spins.append(spin)
        props["adjustment"] = adjustment
    props["digits"] = int(digits)
    emit(spin, "value-changed")


def _spin_set_adjustment(spin, adjustment):
    """gtk_spin_button_set_adjustment(): a new 0 to 0 adjustment for None"""
    if adjustment is None:
        adjustment = FakeObject(Gtk.Adjustment)
    _spin_configure(spin, adjustment, 0, spin._record.properties["digits"])


def _spin_set_digits(spin, digits):
    props = spin._record.properties
    if props["digits"] != int(digits):
        props["digits"] = int(digits)
        emit(spin, "value-changed")


def _spin_set_range(spin, low, high):
    """gtk_spin_button_set_range(): CLAMP() the value, then configure the adjustment"""
    adjustment = _spin_adjustment(spin)
    props = adjustment._record.properties
    value = props["value"]
    value = high if value > high else (low if value < low else value)
    _adjustment_configure(
        adjustment,
        value,
        low,
        high,
        props["step-increment"],
        props["page-increment"],
        props["page-size"],
    )


def _spin_get_range(spin):
    props = _spin_adjustment(spin)._record.properties
    return props["lower"], props["upper"]


def _spin_set_increments(spin, step, page):
    props = _spin_adjustment(spin)._record.properties
    props["step-increment"] = float(step)
    props["page-increment"] = float(page)


def _spin_get_increments(spin):
    props = _spin_adjustment(spin)._record.properties
    return props["step-increment"], props["page-increment"]


def _spin_get_value_as_int(spin):
    """gtk_spin_button_get_value_as_int(): the nearer integer, halves away from floor()"""
    value = _spin_get_value(spin)
    low, high = math.floor(value), math.ceil(value)
    return low if value - low < high - value else high


def _spin_get_text(spin):
    """
    The text that a spin button shows for its value: "%.*f" with its
    digits. GTK drops the sign of a negative zero ("-0.0") in a way that
    the stand-in does not model, and a destroyed spin button shows "" until
    its value changes (GTK 3.24.52 under Xvfb), which it does not model
    either.
    """
    if spin._record.destroyed:
        raise NotImplementedError("No stand-in for the text of a destroyed Gtk.SpinButton")
    text = "%.*f" % (spin._record.properties["digits"], _spin_get_value(spin))
    if text.startswith("-") and not text.strip("-0."):
        raise NotImplementedError("No stand-in for the text of a negative zero")
    return text


def _new_spin(cls, adjustment, climb_rate, digits):
    obj = FakeObject(cls)
    _spin_configure(obj, adjustment, climb_rate, digits)
    return obj


def _new_spin_with_range(cls, low, high, step):
    """gtk_spin_button_new_with_range(): the digits of ``step``"""
    if not (low <= high and step != 0):
        # GTK logs a critical warning and returns NULL
        raise ValueError("gtk_spin_button_new_with_range: assertion failed")
    obj = FakeObject(cls)
    adjustment = _new_adjustment(Gtk.Adjustment, low, low, high, step, 10 * step, 0)
    if abs(step) >= 1.0:
        digits = 0
    else:
        digits = min(abs(int(math.floor(math.log10(abs(step))))), 20)
    _spin_configure(obj, adjustment, step, digits)
    return obj


# The focus


def _toplevel(widget):
    """gtk_widget_get_toplevel(): the container that is in no other one"""
    while widget._record.parent is not None:
        widget = widget._record.parent
    return widget


def _lose_focus(widget):
    """
    ``widget`` becomes insensitive, is hidden or leaves its container: its
    window has no focus any more when ``widget`` or a widget in it had it
    (GTK 3.24.52 under Xvfb). Nothing gives it back.
    """
    window = _toplevel(widget)._record
    focus = window.focus
    while focus is not None:
        if focus is widget:
            window.focus = None
            return
        focus = focus._record.parent


def _set_sensitive(widget, is_sensitive):
    """gtk_widget_set_sensitive()"""
    widget._record.properties["sensitive"] = bool(is_sensitive)
    if not is_sensitive:
        _lose_focus(widget)


def _is_sensitive(widget):
    """gtk_widget_is_sensitive(): the widget and every container of it"""
    while widget is not None:
        if not widget._record.properties["sensitive"]:
            return False
        widget = widget._record.parent
    return True


def _widget_grab_focus(widget):
    """
    gtk_widget_grab_focus(): nothing for an insensitive widget, else its
    window gives it the focus. A combo box passes it on to a button of its
    own, which the stand-ins do not have: the window has the combo box.
    """
    if not issubclass(widget._record.cls, (Gtk.Button, Gtk.ComboBox, Gtk.Entry, Gtk.Notebook)):
        raise NotImplementedError("No stand-in for the focus of a %s" % widget._record.cls.__name__)
    if _is_sensitive(widget):
        _toplevel(widget)._record.focus = widget


def _window_set_focus(window, focus):
    """
    gtk_window_set_focus(): GTK refuses a widget that cannot have the focus
    with a critical warning, such as a combo box, whose button has it (GTK
    3.24.52 under Xvfb)
    """
    if focus is None:
        window._record.focus = None
        return
    assert not issubclass(focus._record.cls, Gtk.ComboBox), "%r cannot have the focus" % focus
    if _is_sensitive(focus):
        window._record.focus = focus


# Notebooks


def _notebook_add(notebook, child):
    """A new page: the current page when the notebook has none"""
    notebook._adopt(child)
    if notebook._record.current is None:
        _notebook_switch(notebook, child)


def _notebook_remove(notebook, child):
    """
    gtk_notebook_remove() while the notebook is in destruction (GTK
    3.24.52 under Xvfb): the page leaves the notebook, no page becomes the
    current one, the tab label of the page is destroyed, then
    "page-removed" with the old page number. The stand-in refuses a tab
    label here: it leaves with its page.
    """
    record = notebook._record
    if child not in record.children:
        raise NotImplementedError("No stand-in for removing a tab label of a Gtk.Notebook")
    page_num = record.children.index(child)
    del record.children[page_num]
    child._record.parent = None
    if record.current is child:
        record.current = None
    tab_label = child._record.tab_label
    if tab_label is not None:
        child._record.tab_label = None
        tab_label._record.parent = None
        _destroy(tab_label)
    emit(notebook, "page-removed", child, page_num)


def _notebook_set_tab_label(notebook, child, tab_label):
    """
    The tab label of a .ui file (gtk_notebook_set_tab_label()): the
    notebook is its parent, but it is no page and no child of
    get_children()
    """
    # GTK only warns: the stand-in refuses it
    assert child._record.parent is notebook, "%r is no page of %r" % (child, notebook)
    assert child._record.tab_label is None, "%r has a tab label already" % child
    assert tab_label._record.parent is None, "%r is in %r already" % (
        tab_label,
        tab_label._record.parent,
    )
    child._record.tab_label = tab_label
    tab_label._record.parent = notebook


def _notebook_switch(notebook, child):
    """gtk_notebook_switch_page(): "switch-page" unless ``child`` is the current page"""
    record = notebook._record
    if record.current is child:
        return
    emit(notebook, "switch-page", child, record.children.index(child))


def _notebook_real_switch(notebook, child, _page_num):
    """The class handler of "switch-page": only to a visible page"""
    record = notebook._record
    if record.current is child or not child._record.properties["visible"]:
        return
    record.current = child


def _notebook_page_visible(notebook, child):
    """
    A page was shown or hidden: a hidden current page gives way to the
    next visible page, else to the one before it; a shown page becomes the
    current one when no current page is visible
    """
    record = notebook._record
    pages = record.children

    def shown(page):
        return page._record.properties["visible"]

    if record.current is child and not shown(child):
        index = pages.index(child)
        candidates = [page for page in pages[index + 1 :] if shown(page)]
        candidates += [page for page in reversed(pages[:index]) if shown(page)]
        if candidates:
            _notebook_switch(notebook, candidates[0])
    if not (record.current is not None and shown(record.current)) and shown(child):
        _notebook_switch(notebook, child)


def _notebook_get_current_page(notebook):
    record = notebook._record
    return record.children.index(record.current) if record.current is not None else -1


def _notebook_set_current_page(notebook, page_num):
    """gtk_notebook_set_current_page(): a negative number is the last page"""
    pages = notebook._record.children
    page_num = int(page_num)
    if page_num < 0:
        page_num = len(pages) - 1
    if 0 <= page_num < len(pages):
        _notebook_switch(notebook, pages[page_num])


def _notebook_get_n_pages(notebook):
    return len(notebook._record.children)


def _notebook_get_nth_page(notebook, page_num):
    pages = notebook._record.children
    if page_num < 0:
        return pages[-1] if pages else None
    return pages[page_num] if page_num < len(pages) else None


def _notebook_page_num(notebook, child):
    pages = notebook._record.children
    return pages.index(child) if child in pages else -1


# List boxes


def _listbox_insert(box, widget, position):
    """gtk_list_box_insert(): a widget that is no row goes into a new shown row"""
    if not issubclass(widget._record.cls, Gtk.ListBoxRow):
        row = FakeObject(Gtk.ListBoxRow)
        _set_visible(row, True)
        row._adopt(widget)
        widget = row
    box._adopt(widget, int(position))


def _listbox_remove(box, row):
    """
    gtk_list_box_remove() (GTK 3.24.52 under Xvfb): the row loses its
    header but stays is_selected(), so that it cannot be selected again
    until the list unselects it; a selected row that leaves the list emits
    "row-selected" with None and "selected-rows-changed", unless the list
    is in destruction
    """
    record = box._record
    was_selected = row._record.row_selected
    if record.selected is row:
        record.selected = None
    record.children.remove(row)
    row._record.parent = None
    row._record.header = None
    if was_selected and not record.in_destruction:
        emit(box, "row-selected", None)
        emit(box, "selected-rows-changed")


def _listbox_unselect(box):
    """gtk_list_box_unselect_all_internal(): whether a row was selected"""
    record = box._record
    if record.properties["selection-mode"] == Gtk.SelectionMode.NONE:
        return False
    dirty = False
    for row in record.children:
        if row._record.row_selected:
            row._record.row_selected = False
            dirty = True
    record.selected = None
    return dirty


def _listbox_select_row(box, row):
    """
    gtk_list_box_select_row(): nothing for a row that is selected or not
    selectable, or in the mode NONE; None unselects. GTK takes a row of
    another list: the stand-in refuses it.
    """
    record = box._record
    if row is None:
        if _listbox_unselect(box):
            emit(box, "row-selected", None)
            emit(box, "selected-rows-changed")
        return
    assert row._record.parent is box, "%r is no row of %r" % (row, box)
    if not row._record.properties["selectable"] or row._record.row_selected:
        return
    if record.properties["selection-mode"] == Gtk.SelectionMode.NONE:
        return
    _listbox_unselect(box)
    row._record.row_selected = True
    record.selected = row
    emit(box, "row-selected", row)
    emit(box, "selected-rows-changed")


def _listbox_unselect_all(box):
    """gtk_list_box_unselect_all(): nothing in the mode BROWSE"""
    if box._record.properties["selection-mode"] == Gtk.SelectionMode.BROWSE:
        return
    if _listbox_unselect(box):
        emit(box, "row-selected", None)
        emit(box, "selected-rows-changed")


def _listbox_get_selected_row(box):
    return box._record.selected


def _listbox_get_row_at_index(box, index):
    rows = box._record.children
    return rows[index] if 0 <= index < len(rows) else None


def _listbox_set_selection_mode(box, mode):
    """gtk_list_box_set_selection_mode(): NONE unselects, with the signals"""
    mode = enum_value(Gtk.SelectionMode, mode)
    if mode == Gtk.SelectionMode.MULTIPLE:
        raise NotImplementedError("No stand-in for Gtk.SelectionMode.MULTIPLE")
    props = box._record.properties
    if props["selection-mode"] == mode:
        return
    dirty = _listbox_unselect(box) if mode == Gtk.SelectionMode.NONE else False
    props["selection-mode"] = mode
    if dirty:
        emit(box, "row-selected", None)
        emit(box, "selected-rows-changed")


def _row_set_selectable(row, selectable):
    """
    gtk_list_box_row_set_selectable(): an unselectable row is no longer
    selected, but GTK keeps it as the selected row of the list, silently
    """
    props = row._record.properties
    selectable = bool(selectable)
    if props["selectable"] == selectable:
        return
    if not selectable:
        row._record.row_selected = False
    props["selectable"] = selectable


def _row_is_selected(row):
    return row._record.row_selected


def _row_get_index(row):
    parent = row._record.parent
    return parent._record.children.index(row) if parent is not None else -1


# Expanders, and the label widgets of frames and expanders


def _expander_activate(expander):
    """The class handler of "activate" of a Gtk.Expander: toggle"""
    props = expander._record.properties
    props["expanded"] = not props["expanded"]


def _get_label_widget(container):
    return container._record.label_widget


def _set_label_widget(container, label_widget):
    """
    gtk_frame_set_label_widget() and gtk_expander_set_label_widget() (GTK
    3.24.52 under Xvfb): the old label widget leaves the frame or the
    expander, which it does not destroy, and the new one has it as parent.
    GTK refuses a widget that has a parent, also the label widget itself,
    with a critical warning: the stand-in raises.
    """
    if label_widget is not None:
        assert label_widget._record.parent is None, "%r is in %r already" % (
            label_widget,
            label_widget._record.parent,
        )
    record = container._record
    if record.label_widget is not None:
        _lose_focus(record.label_widget)
        record.label_widget._record.parent = None
    record.label_widget = label_widget
    if label_widget is not None:
        label_widget._record.parent = container


def _label_text(container, getter):
    """What ``getter`` gives for the label widget of ``container``, a Gtk.Label, else None"""
    label_widget = container._record.label_widget
    if label_widget is not None and issubclass(label_widget._record.cls, Gtk.Label):
        return getter(label_widget)
    return None


def _frame_get_label(frame):
    """gtk_frame_get_label(): the text of a Gtk.Label label widget, without markup and mnemonics"""
    return _label_text(frame, _label_get_text)


def _expander_get_label(expander):
    """gtk_expander_get_label(): the label of a Gtk.Label label widget, with markup and mnemonics"""
    return _label_text(expander, lambda label: label._record.properties["label"])


def _new_label_widget(container, text, changes):
    """
    gtk_frame_set_label() and gtk_expander_set_label(): None takes the
    label widget away, a text makes a new shown Gtk.Label with the
    properties ``changes`` the label widget
    """
    if text is None:
        _set_label_widget(container, None)
        return
    label = FakeObject(Gtk.Label)
    _label_set(label, dict(changes, label=text))
    _set_visible(label, True)
    _set_label_widget(container, label)


def _frame_set_label(frame, text):
    _new_label_widget(frame, text, {"use-markup": False, "use-underline": False})


def _expander_set_label(expander, text):
    # The new label takes use-markup and use-underline of the expander
    props = expander._record.properties
    changes = {name: props[name] for name in ("use-markup", "use-underline")}
    _new_label_widget(expander, text, changes)


def _expander_label_flag(name):
    """
    The property ``name`` (use-markup or use-underline) of a Gtk.Expander:
    a change goes to a Gtk.Label label widget too, like in GTK. A label
    widget that the expander did not make keeps its own flags until then.
    """

    def set_flag(expander, value):
        props = expander._record.properties
        value = bool(value)
        if props[name] == value:
            return
        label_widget = expander._record.label_widget
        if label_widget is not None and issubclass(label_widget._record.cls, Gtk.Label):
            _label_set(label_widget, {name: value})
        props[name] = value

    return _stored(name, setter=set_flag)


def _new_frame(cls, label):
    """gtk_frame_new(): a frame with the label ``label`` (or none)"""
    return FakeObject(cls, label=label)


def _new_expander(cls, label):
    """gtk_expander_new(): an expander with the label ``label`` (or none)"""
    return FakeObject(cls, label=label)


def _new_expander_with_mnemonic(cls, label):
    """gtk_expander_new_with_mnemonic(): with use-underline"""
    return FakeObject(cls, label=label, use_underline=True)


# The properties that the stand-ins model, by (class, name), for each
# class and its subclasses. REFUSED: GTK changes modelled state there.
_PROPERTIES = {
    (Gtk.Widget, "visible"): _Property(_get_visible, _set_visible, stored=True),
    (Gtk.Widget, "sensitive"): _stored("sensitive", setter=_set_sensitive),
    (Gtk.Widget, "no-show-all"): _stored("no-show-all", bool),
    (Gtk.Spinner, "active"): _stored("active", bool),
    (Gtk.ToggleButton, "active"): _stored("active", setter=_toggle_set_active),
    (Gtk.RadioButton, "group"): _Property(setter=_radio_set_group_property),
    (Gtk.Entry, "text"): _stored("text", setter=_entry_set_text),
    (Gtk.Entry, "max-length"): _stored("max-length", setter=_entry_set_max_length),
    (Gtk.Entry, "buffer"): REFUSED,
    (Gtk.SpinButton, "text"): REFUSED,
    (Gtk.SpinButton, "max-length"): REFUSED,
    (Gtk.SpinButton, "value"): _Property(_spin_get_value, _spin_set_value),
    (Gtk.SpinButton, "adjustment"): _stored("adjustment", setter=_spin_set_adjustment),
    (Gtk.SpinButton, "digits"): _stored("digits", setter=_spin_set_digits),
    (Gtk.Adjustment, "value"): _stored("value", setter=_adjustment_set_value),
    (Gtk.Adjustment, "lower"): _stored("lower", float),
    (Gtk.Adjustment, "upper"): _stored("upper", float),
    (Gtk.Adjustment, "step-increment"): _stored("step-increment", float),
    (Gtk.Adjustment, "page-increment"): _stored("page-increment", float),
    (Gtk.Adjustment, "page-size"): _stored("page-size", float),
    # gtk_label_set_label() takes NULL as ""
    (Gtk.Label, "label"): _label_property("label", lambda text: text or ""),
    (Gtk.Label, "use-markup"): _label_property("use-markup", bool),
    (Gtk.Label, "use-underline"): _label_property("use-underline", bool),
    (Gtk.ComboBox, "active"): REFUSED,
    (Gtk.ComboBox, "active-id"): REFUSED,
    (Gtk.ComboBox, "model"): REFUSED,
    (Gtk.ComboBox, "id-column"): REFUSED,
    (Gtk.ComboBox, "entry-text-column"): REFUSED,
    (Gtk.ComboBox, "has-entry"): _stored("has-entry", setter=_combo_has_entry),
    (Gtk.ComboBoxText, "active"): _stored("active", setter=_combo_set_active),
    (Gtk.ComboBoxText, "active-id"): _Property(_combo_get_active_id, _combo_set_active_id_property),
    (Gtk.Notebook, "page"): _Property(_notebook_get_current_page, _notebook_set_current_page),
    (Gtk.ListBox, "selection-mode"): _stored("selection-mode", setter=_listbox_set_selection_mode),
    (Gtk.ListBoxRow, "selectable"): _stored("selectable", setter=_row_set_selectable),
    (Gtk.Expander, "expanded"): _stored("expanded", bool),
    (Gtk.Expander, "label"): _Property(_expander_get_label, _expander_set_label),
    (Gtk.Expander, "label-widget"): _Property(_get_label_widget, _set_label_widget),
    (Gtk.Expander, "use-markup"): _expander_label_flag("use-markup"),
    (Gtk.Expander, "use-underline"): _expander_label_flag("use-underline"),
    (Gtk.Frame, "label"): _Property(_frame_get_label, _frame_set_label),
    (Gtk.Frame, "label-widget"): _Property(_get_label_widget, _set_label_widget),
    (Gtk.MenuItem, "submenu"): _Property(_menu_item_get_submenu, _menu_item_set_submenu),
    # GTK puts the widget of these into the widget tree, or attaches the
    # menu (GTK 3.24.52 under Xvfb): the parent of the widget, get_children()
    # or destroy() of the object, or get_attach_widget() of the menu change
    (Gtk.Widget, "parent"): REFUSED,
    (Gtk.Container, "child"): REFUSED,
    (Gtk.Button, "image"): REFUSED,
    (Gtk.HeaderBar, "custom-title"): REFUSED,
    (Gtk.ImageMenuItem, "image"): REFUSED,
    (Gtk.Menu, "attach-widget"): REFUSED,
    (Gtk.MenuButton, "popover"): REFUSED,
    (Gtk.MenuButton, "popup"): REFUSED,
    (Gtk.MenuToolButton, "menu"): REFUSED,
    (Gtk.MessageDialog, "image"): REFUSED,
    (Gtk.Popover, "relative-to"): REFUSED,
    # A button for each page of the stack
    (Gtk.StackSwitcher, "stack"): REFUSED,
    (Gtk.ToolButton, "icon-widget"): REFUSED,
    (Gtk.ToolButton, "label-widget"): REFUSED,
    (Gtk.ToolItemGroup, "label-widget"): REFUSED,
    (Gtk.TreeViewColumn, "widget"): REFUSED,
}

# The methods that the stand-ins model, by (class, name), besides the
# _do_<name>() behaviors of FakeObject and the get_<property>() and
# set_<property>() of _PROPERTIES: a function that gets the stand-in and
# the arguments, or REFUSED
_METHODS = {
    (Gtk.Widget, "grab_focus"): _widget_grab_focus,
    (Gtk.Window, "set_focus"): _window_set_focus,
    (Gtk.Widget, "set_parent"): REFUSED,
    (Gtk.Widget, "set_child_visible"): REFUSED,
    # Like the widget properties of _PROPERTIES that are REFUSED, these
    # put a widget into the widget tree (GTK 3.24.52 under Xvfb). A notebook
    # puts a menu label into a menu item of its popup once it has one.
    (Gtk.Window, "set_titlebar"): REFUSED,
    (Gtk.ApplicationWindow, "set_help_overlay"): REFUSED,
    (Gtk.Box, "set_center_widget"): REFUSED,
    (Gtk.ActionBar, "set_center_widget"): REFUSED,
    (Gtk.ListBox, "set_placeholder"): REFUSED,
    (Gtk.Notebook, "set_menu_label"): REFUSED,
    (Gtk.Notebook, "set_menu_label_text"): REFUSED,
    (Gtk.Toolbar, "set_drop_highlight_item"): REFUSED,
    (Gtk.Tooltip, "set_custom"): REFUSED,
    (Gtk.Button, "clicked"): _button_clicked,
    (Gtk.ToggleButton, "toggled"): _toggle_toggled,
    (Gtk.RadioButton, "get_group"): _radio_get_group,
    (Gtk.RadioButton, "set_group"): _radio_set_group_method,
    (Gtk.RadioButton, "join_group"): _radio_join_group,
    (Gtk.Label, "get_text"): _label_get_text,
    (Gtk.Label, "set_text"): _label_set_text,
    (Gtk.Label, "set_markup"): _label_set_markup,
    (Gtk.Label, "set_text_with_mnemonic"): _label_set_text_with_mnemonic,
    (Gtk.Label, "set_markup_with_mnemonic"): _label_set_markup_with_mnemonic,
    (Gtk.ComboBox, "set_active_iter"): REFUSED,
    (Gtk.ComboBoxText, "append"): _combo_append,
    (Gtk.ComboBoxText, "append_text"): _combo_append_text,
    (Gtk.ComboBoxText, "prepend"): _combo_prepend,
    (Gtk.ComboBoxText, "prepend_text"): _combo_prepend_text,
    (Gtk.ComboBoxText, "insert"): _combo_insert,
    (Gtk.ComboBoxText, "insert_text"): _combo_insert_text,
    (Gtk.ComboBoxText, "remove"): _combo_remove,
    (Gtk.ComboBoxText, "remove_all"): _combo_remove_all,
    (Gtk.ComboBoxText, "set_active_id"): _combo_set_active_id,
    (Gtk.ComboBoxText, "get_active_text"): _combo_get_active_text,
    (Gtk.ComboBoxText, "get_cells"): _combo_get_cells,
    (Gtk.SpinButton, "get_text"): _spin_get_text,
    (Gtk.SpinButton, "set_text"): REFUSED,
    (Gtk.SpinButton, "configure"): _spin_configure,
    (Gtk.SpinButton, "set_range"): _spin_set_range,
    (Gtk.SpinButton, "get_range"): _spin_get_range,
    (Gtk.SpinButton, "set_increments"): _spin_set_increments,
    (Gtk.SpinButton, "get_increments"): _spin_get_increments,
    (Gtk.SpinButton, "get_value_as_int"): _spin_get_value_as_int,
    (Gtk.Adjustment, "configure"): _adjustment_configure,
    (Gtk.Notebook, "get_current_page"): _notebook_get_current_page,
    (Gtk.Notebook, "set_current_page"): _notebook_set_current_page,
    (Gtk.Notebook, "get_n_pages"): _notebook_get_n_pages,
    (Gtk.Notebook, "get_nth_page"): _notebook_get_nth_page,
    (Gtk.Notebook, "page_num"): _notebook_page_num,
    # They put a widget in the notebook that is no page (GTK 3.24.52 under
    # Xvfb: its parent is the notebook), and replace the old tab label
    (Gtk.Notebook, "set_tab_label"): REFUSED,
    (Gtk.Notebook, "set_tab_label_text"): REFUSED,
    (Gtk.Notebook, "set_action_widget"): REFUSED,
    (Gtk.ListBox, "select_row"): _listbox_select_row,
    (Gtk.ListBox, "unselect_all"): _listbox_unselect_all,
    (Gtk.ListBox, "get_selected_row"): _listbox_get_selected_row,
    (Gtk.ListBox, "get_row_at_index"): _listbox_get_row_at_index,
    (Gtk.ListBox, "set_filter_func"): REFUSED,
    (Gtk.ListBox, "set_sort_func"): REFUSED,
    (Gtk.ListBoxRow, "is_selected"): _row_is_selected,
    (Gtk.ListBoxRow, "get_index"): _row_get_index,
}

# The constructor functions with arguments that the stand-ins model, by
# (class, name) of the class itself: a function that gets the class and
# the bound arguments, or REFUSED. The others make a plain stand-in that
# records its arguments.
_CONSTRUCTORS = {
    (Gtk.Label, "new"): _new_label,
    (Gtk.Label, "new_with_mnemonic"): _new_label_with_mnemonic,
    (Gtk.Adjustment, "new"): _new_adjustment,
    (Gtk.SpinButton, "new"): _new_spin,
    (Gtk.SpinButton, "new_with_range"): _new_spin_with_range,
    (Gtk.RadioButton, "new"): _new_radio,
    (Gtk.RadioButton, "new_with_label"): _new_radio,
    (Gtk.RadioButton, "new_with_mnemonic"): _new_radio,
    (Gtk.RadioButton, "new_from_widget"): _new_radio_from_widget,
    (Gtk.RadioButton, "new_with_label_from_widget"): _new_radio_from_widget,
    (Gtk.RadioButton, "new_with_mnemonic_from_widget"): _new_radio_from_widget,
    (Gtk.Entry, "new_with_buffer"): REFUSED,
    (Gtk.ComboBox, "new_with_entry"): REFUSED,
    (Gtk.ComboBox, "new_with_model"): REFUSED,
    (Gtk.ComboBox, "new_with_model_and_entry"): REFUSED,
    (Gtk.ComboBox, "new_with_area"): REFUSED,
    (Gtk.ComboBox, "new_with_area_and_entry"): REFUSED,
    (Gtk.ComboBoxText, "new_with_entry"): REFUSED,
    (Gtk.Frame, "new"): _new_frame,
    (Gtk.Expander, "new"): _new_expander,
    (Gtk.Expander, "new_with_mnemonic"): _new_expander_with_mnemonic,
}

# The classes whose objects GTK makes with children of its own, which the
# stand-ins do not model (GTK 3.24.52 under Xvfb: get_children() of a new
# one is not empty): get_children() of them raises NotImplementedError
_MADE_WITH_CHILDREN = (
    Gtk.AppChooserWidget,
    Gtk.Assistant,
    Gtk.ColorButton,
    Gtk.ColorChooserWidget,
    Gtk.ColorSelection,
    Gtk.Dialog,
    Gtk.FileChooserButton,
    Gtk.FileChooserWidget,
    Gtk.FontButton,
    Gtk.FontChooserWidget,
    Gtk.FontSelection,
    Gtk.InfoBar,
    Gtk.LockButton,
    Gtk.MenuButton,
    Gtk.ModelButton,
    Gtk.PlacesSidebar,
    Gtk.RecentChooserMenu,
    Gtk.RecentChooserWidget,
    Gtk.ScaleButton,
    Gtk.SearchBar,
    Gtk.ShortcutsShortcut,
    Gtk.StackSidebar,
    Gtk.Statusbar,
    Gtk.ToolButton,
)

# The containers that GTK 3.24.52 (under Xvfb) does not give a widget of
# add() as a child of their own: they put it into a widget of their own (a
# box, a stack, a Gtk.FlowBoxChild), or only warn and put it nowhere. The
# stand-ins model none of them: adding a child to one raises
# NotImplementedError. A Gtk.ListBox puts it into a row (modelled), a
# Gtk.ScrolledWindow into a viewport unless it is a Gtk.Scrollable.
_ADDS_ELSEWHERE = (
    Gtk.ActionBar,
    Gtk.Assistant,
    Gtk.ColorButton,
    Gtk.ComboBox,
    Gtk.Dialog,
    Gtk.FlowBox,
    Gtk.FontButton,
    Gtk.IconView,
    Gtk.LockButton,
    Gtk.ModelButton,
    Gtk.PlacesSidebar,
    Gtk.PopoverMenu,
    Gtk.ScaleButton,
    Gtk.SearchBar,
    Gtk.SeparatorToolItem,
    Gtk.ShortcutsGroup,
    Gtk.ShortcutsSection,
    Gtk.ShortcutsShortcut,
    Gtk.ShortcutsWindow,
    Gtk.StackSidebar,
    Gtk.ToolButton,
    Gtk.TreeView,
)

# The containers that take children of one class only, with that class:
# GTK refuses any other child with a critical warning and adds nothing
# (GTK 3.24.52 under Xvfb), the stand-ins raise AssertionError
_CHILD_CLASSES = (
    (Gtk.MenuShell, Gtk.MenuItem),
    (Gtk.Toolbar, Gtk.ToolItem),
    (Gtk.ToolItemGroup, Gtk.ToolItem),
    (Gtk.ToolPalette, Gtk.ToolItemGroup),
)

# The class handlers of signals that the stand-ins model, by (class, name),
# and whether the signal runs them first (RUN_FIRST) or after the handlers
# of connect() (RUN_LAST, RUN_CLEANUP)
_CLASS_HANDLERS = {
    (Gtk.Widget, "destroy"): (_destroy_class_handler, False),
    (Gtk.ToggleButton, "clicked"): (_toggle_clicked, True),
    (Gtk.RadioButton, "clicked"): (_radio_clicked, True),
    (Gtk.Notebook, "switch-page"): (_notebook_real_switch, False),
    (Gtk.Expander, "activate"): (_expander_activate, False),
}

# The signals that the stand-ins emit, by (class, name), and how many
# arguments they have
_EMITTED_SIGNALS = {
    (Gtk.Widget, "destroy"): 0,
    (Gtk.Button, "clicked"): 0,
    (Gtk.ToggleButton, "toggled"): 0,
    (Gtk.RadioButton, "group-changed"): 0,
    (Gtk.Entry, "changed"): 0,
    (Gtk.ComboBox, "changed"): 0,
    (Gtk.SpinButton, "value-changed"): 0,
    (Gtk.Notebook, "switch-page"): 2,
    (Gtk.Notebook, "page-removed"): 2,
    (Gtk.ListBox, "row-selected"): 1,
    (Gtk.ListBox, "selected-rows-changed"): 0,
}

# Signals that GTK emits in calls that the stand-ins model, but that the
# stand-ins never emit: connecting them is refused
_UNMODELLED_SIGNALS = {
    (Gtk.Widget, "show"): True,
    (Gtk.Widget, "hide"): True,
    (Gtk.Widget, "map"): True,
    (Gtk.Widget, "unmap"): True,
    (Gtk.Widget, "map-event"): True,
    (Gtk.Widget, "unmap-event"): True,
    (Gtk.Widget, "realize"): True,
    (Gtk.Widget, "unrealize"): True,
    (Gtk.Widget, "state-changed"): True,
    (Gtk.Widget, "state-flags-changed"): True,
    (Gtk.Widget, "parent-set"): True,
    (Gtk.Widget, "hierarchy-changed"): True,
    (Gtk.Container, "add"): True,
    (Gtk.Container, "remove"): True,
    (Gtk.Container, "set-focus-child"): True,
    (Gtk.Container, "check-resize"): True,
    # Signals of the Gtk.Editable interface: for the class that has them
    (Gtk.Entry, "insert-text"): True,
    (Gtk.Entry, "delete-text"): True,
    (Gtk.SpinButton, "changed"): True,
    (Gtk.SpinButton, "output"): True,
    (Gtk.SpinButton, "input"): True,
    (Gtk.Notebook, "page-added"): True,
    (Gtk.Adjustment, "value-changed"): True,
    (Gtk.Adjustment, "changed"): True,
}


def modelled_properties(cls):
    """
    The properties of the real class ``cls`` whose values the stand-ins
    model (_PROPERTIES with a getter): the ones that get_property() and
    ``props`` can read
    """
    names = []
    for name in property_specs(cls):
        model = _lookup(_PROPERTIES, cls, name)
        if model is not None and model is not REFUSED and model.getter is not None:
            names.append(name)
    return names


def _positional(func, skip):
    """
    How many positional parameters ``func`` has after its first ``skip``
    ones, and whether it takes more (*args)
    """
    params = list(inspect.signature(func).parameters.values())[skip:]
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    fixed = len([param for param in params if param.kind in kinds])
    more = any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in params)
    return fixed, more


def _fits(real_count, func, skip):
    """Whether ``func`` (after ``skip`` parameters) takes ``real_count`` positional arguments"""
    fixed, more = _positional(func, skip)
    return fixed == real_count or (more and real_count >= fixed)


def check_model():
    """
    What the tables of the stand-ins say that the real classes contradict:
    a list of problems, empty when every modelled method, constructor,
    property and signal exists on its real class, each stand-in function
    takes the arguments of the real method or constructor (and of the
    get_*() and set_*() methods of a modelled property), a class handler
    runs when the signal runs its class handler and takes the arguments of
    the signal, and an emitted signal has the number of arguments that the
    stand-ins give it
    """
    problems = []
    for table, skip in ((_METHODS, 1), (_CONSTRUCTORS, 0)):
        for (cls, name), function in table.items():
            real = getattr(cls, name, None)
            if not callable(real):
                problems.append("no method %s.%s()" % (cls.__name__, name))
            elif function is not REFUSED and not _fits(_positional(real, skip)[0], function, 1):
                problems.append("%s.%s() takes other arguments" % (cls.__name__, name))
    for (cls, name), model in _PROPERTIES.items():
        if name not in property_specs(cls):
            problems.append("no property %s:%s" % (cls.__name__, name))
            continue
        if model is REFUSED:
            continue
        for prefix, function, arity in (("get_", model.getter, 0), ("set_", model.setter, 1)):
            real = getattr(cls, prefix + name.replace("-", "_"), None)
            if function is not None and callable(real):
                if _positional(real, 1)[0] != arity or not _fits(arity, function, 1):
                    problems.append(
                        "%s.%s%s() takes other arguments" % (cls.__name__, prefix, name)
                    )
    signals = list(_CLASS_HANDLERS) + list(_EMITTED_SIGNALS) + list(_UNMODELLED_SIGNALS)
    for cls, name in signals:
        property_specs(cls)
        if not GObject.signal_lookup(name, cls):
            problems.append("no signal %s::%s" % (cls.__name__, name))
            continue
        flags, params = signal_query(cls, name)
        if (cls, name) in _CLASS_HANDLERS:
            handler, run_first = _CLASS_HANDLERS[(cls, name)]
            if bool(flags & GObject.SignalFlags.RUN_FIRST) != run_first:
                problems.append("%s::%s runs its class handler elsewhere" % (cls.__name__, name))
            if not _fits(len(params), handler, 1):
                problems.append("%s::%s has other arguments" % (cls.__name__, name))
        if (cls, name) in _EMITTED_SIGNALS and len(params) != _EMITTED_SIGNALS[(cls, name)]:
            problems.append("%s::%s has %d arguments" % (cls.__name__, name, len(params)))
    return problems


class FakeIconTheme(FakeObject):
    """Stand-in for the default Gtk.IconTheme: it has the icons ``icons``"""

    __slots__ = ()

    def __init__(self, icons):
        FakeObject.__init__(self, Gtk.IconTheme)
        self._record.icons = frozenset(icons)

    def _do_has_icon(self, icon_name):
        return icon_name in self._record.icons


class FakeClass:
    """
    Stand-in for the real GObject class ``cls`` in a FakeGtk module: its
    constructor and its constructor functions, such as
    Gtk.Image.new_from_icon_name(), make a FakeObject of ``cls``, and they
    refuse the arguments that the methods of a FakeObject refuse. The
    constructor functions of _CONSTRUCTORS do what GTK does with their
    arguments, the others only record them. Like the PyGObject override,
    Gtk.Adjustment(value=...) sets the value again after the bounds.
    ``functions`` has stand-ins for other functions of the class.
    """

    def __init__(self, cls, functions):
        self._cls = cls
        self._functions = functions

    def __call__(self, **properties):
        # PyGObject deprecates positional arguments: here they are a TypeError
        obj = FakeObject(self._cls, **properties)
        if issubclass(self._cls, Gtk.Adjustment) and "value" in properties:
            _adjustment_set_value(obj, properties["value"])
        return obj

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        real = getattr(self._cls, name)
        function = self._functions.get(name)
        constructor = _CONSTRUCTORS.get((self._cls, name))
        info = getattr(real, "__func__", real)
        if (
            function is None
            and constructor is None
            and not getattr(info, "is_constructor", lambda: False)()
        ):
            raise NotImplementedError("No stand-in for %s.%s()" % (self._cls.__name__, name))

        def call(*args, **kwargs):
            bound = bind(real, *args, **kwargs)
            check_arguments(real, bound)
            if function is not None:
                return function(*args, **kwargs)
            if constructor is REFUSED:
                raise NotImplementedError(
                    "The stand-in does not model %s.%s()" % (self._cls.__name__, name)
                )
            if constructor is not None:
                obj = constructor(self._cls, *bound.args, **bound.kwargs)
            else:
                obj = FakeObject(self._cls)
            obj._record.args = args
            return obj

        return call


class FakeGtk:
    """
    Stand-in for the Gtk module of a blueVM UI module: a FakeClass for
    each GObject class, the real enums and flags (they need no display),
    and a default icon theme that has the icons ``icons``
    """

    def __init__(self, icons=()):
        theme = FakeIconTheme(icons)
        self._functions = {"IconTheme": {"get_default": lambda: theme}}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        real = getattr(Gtk, name)
        if isinstance(real, type) and issubclass(real, (GObject.GEnum, GObject.GFlags)):
            return real
        if isinstance(real, type) and issubclass(real, GObject.Object):
            return FakeClass(real, self._functions.get(name, {}))
        raise NotImplementedError("No stand-in for Gtk.%s" % name)


class FakeBuilder(FakeObject):
    """
    Stand-in for a Gtk.Builder that loaded the .ui file ``filename`` (in
    ui/, or an absolute path): a FakeObject of the real class of each
    object of the file. Like Gtk.Builder it refuses properties and signals
    that the class lacks and booleans that it cannot parse. The widgets are
    in their containers; a menu of a submenu child is the submenu of its
    menu item, a label child of a frame or an expander is its label widget,
    a tab child of a notebook is the tab label of the page before it, and
    the AtkObject of a widget is its accessible. Any other child type or
    internal child raises NotImplementedError (_add_ui_child()). The
    modelled properties (_PROPERTIES) are set like Gtk.Builder sets them:
    construct properties first, the others in the order of the file, the
    items of a Gtk.ComboBoxText before the properties, and an object
    property that names an object of a later element at the end of the
    file. Like the real ones, get_object() refuses an id that is no str
    and connect_signals() connects the handlers of the signals of the
    file. Its record (rec()) also has the file name, the objects by id and
    what connect_signals() got.
    """

    __slots__ = ()

    def __init__(self, filename):
        FakeObject.__init__(self, Gtk.Builder)
        record = self._record
        record.filename = filename
        record.objects = {}
        record.ui_signals = []
        record.handlers = None
        root = ET.parse(os.path.join(UIDIR, filename)).getroot()
        delayed = []
        for element in root.findall("object"):
            self._load(element, delayed)
        for obj, spec, name in delayed:
            target = record.objects.get(name)
            if target is None:
                raise ValueError("Invalid object ID '%s'" % name)
            _write_property(obj, spec, target)

    def _load(self, element, delayed):
        obj = FakeObject(ui_class(element.get("class")))
        record = obj._record
        record.ui_id = element.get("id")
        self._record.objects[record.ui_id] = obj
        for items in element.findall("items"):
            if not issubclass(record.cls, Gtk.ComboBoxText):
                raise ValueError("Unhandled tag: <items> in %s" % record.cls.__name__)
            for item in items.findall("item"):
                _combo_insert(obj, -1, item.get("id"), item.text or "")
        properties = []
        for prop in element.findall("property"):
            # AtkObject::accessible-name is the property accessible-name
            spec = check_property(record.cls, prop.get("name").split("::")[-1])
            record.ui_properties[spec.name] = prop.text
            properties.append((spec, prop.text))
        for spec, text in sorted(properties, key=lambda item: not item[0].flags & _CONSTRUCT_FLAGS):
            self._set_ui_property(obj, spec, text, delayed)

        for signal in element.findall("signal"):
            if signal.get("swapped", "no") != "no" or signal.get("after") or signal.get("object"):
                raise NotImplementedError("No stand-in for %s" % ET.tostring(signal))
            check_signal(record.cls, signal.get("name"))
            self._record.ui_signals.append((obj, signal.get("name"), signal.get("handler")))

        for child in element.findall("child"):
            for child_element in child.findall("object"):
                child_obj = self._load(child_element, delayed)
                self._add_ui_child(obj, child, child_obj)
        return obj

    @staticmethod
    def _add_ui_child(obj, child, child_obj):
        """
        Add ``child_obj``, the object of the <child> element ``child``, to
        ``obj`` like Gtk.Builder does for the class of ``obj``. GTK only
        warns about a child type that the class does not take, and adds the
        object nowhere (GTK 3.24.52 under Xvfb): the stand-in raises
        NotImplementedError for it, as for every internal child and child
        type that it does not model.
        """
        cls = obj._record.cls
        internal, kind = child.get("internal-child"), child.get("type")
        if internal == "accessible" and kind is None:
            obj._record.accessible = child_obj
        elif internal == "selection" and kind is None and issubclass(cls, Gtk.TreeView):
            # The Gtk.TreeSelection of the tree view (ui/manager.ui), which
            # is no widget: the stand-in models no method of either that
            # reads or changes the selection, so only get_object() gives it
            pass
        elif internal is not None:
            raise NotImplementedError(
                'No stand-in for <child internal-child="%s"> of %s' % (internal, cls.__name__)
            )
        elif kind is None:
            _container_add(obj, child_obj)
        elif kind == "submenu" and issubclass(cls, Gtk.MenuItem):
            _menu_item_set_submenu(obj, child_obj)
        elif kind == "tab" and issubclass(cls, Gtk.Notebook):
            # The tab label of the last page, which is no page
            assert obj._record.children, "A tab label before the first page"
            _notebook_set_tab_label(obj, obj._record.children[-1], child_obj)
        elif kind == "label" and issubclass(cls, (Gtk.Frame, Gtk.Expander)):
            _set_label_widget(obj, child_obj)
        else:
            raise NotImplementedError(
                'No stand-in for <child type="%s"> of %s' % (kind, cls.__name__)
            )

    def _set_ui_property(self, obj, spec, text, delayed):
        cls = obj._record.cls
        model = _lookup(_PROPERTIES, cls, spec.name)
        if model is REFUSED:
            raise NotImplementedError(
                "No stand-in for the property %s of %s" % (spec.name, cls.__name__)
            )
        if model is None or model.setter is None:
            # Not modelled: Gtk.Builder still refuses a boolean that it
            # cannot parse
            if spec.value_type == GObject.TYPE_BOOLEAN:
                ui_boolean(text)
            return
        if GObject.type_fundamental(spec.value_type) == GObject.TYPE_OBJECT:
            target = self._record.objects.get(text)
            if target is None:
                delayed.append((obj, spec, text))
                return
            _write_property(obj, spec, target)
        else:
            _write_property(obj, spec, ui_value(spec, text))

    def _do_get_object(self, name):
        return self._record.objects.get(name)

    def _do_connect_signals(self, obj_or_map):
        # Like the PyGObject override: each handler of the file must exist
        record = self._record
        record.handlers = obj_or_map
        for obj, signal, handler_name in record.ui_signals:
            if isinstance(obj_or_map, dict):
                handler = obj_or_map.get(handler_name)
            else:
                handler = getattr(obj_or_map, handler_name, None)
            if handler is None:
                raise AttributeError("Handler %s not found" % handler_name)
            obj.connect(signal, handler)


class FakeGObjectUI:
    """
    Stand-in for vmmGObjectUI. Its __init__() takes the arguments of the
    real one, bound with the real signature, sets up ``builder`` and
    ``topwin`` like the real one, from a FakeBuilder, and what the real
    cleanup() uses. widget(), is_visible(), bind_escape_key_close(),
    close(), cleanup() and _cleanup_on_conn_removed() are the real ones.
    ``err`` is a FakeErr, made when first used like the real dialog, and
    ``config`` the FakeConfig of install_config(). Threads and idle
    callbacks are kept in ``_threads`` and ``_idles`` instead of started:
    run_thread() and run_idle() run them.
    """

    # vmmGObject keeps a singleton and the windows of show_instance() here
    _instance = None
    _instances = None
    # The FakeConfig of install_config()
    _fake_config = None

    widget = baseclass.vmmGObjectUI.widget
    is_visible = baseclass.vmmGObjectUI.is_visible
    bind_escape_key_close = baseclass.vmmGObjectUI.bind_escape_key_close
    close = baseclass.vmmGObjectUI.close
    cleanup = baseclass.vmmGObjectUI.cleanup
    _cleanup_on_conn_removed = baseclass.vmmGObjectUI._cleanup_on_conn_removed

    def __init__(self, *args, **kwargs):
        arguments = bind(baseclass.vmmGObjectUI.__init__, self, *args, **kwargs).arguments
        # What the real __init__() sets up for cleanup()
        self._vmmGObject__cleaned_up = False
        self._vmmGObjectUI__cleaned_up = False
        self._gsettings_handles = []
        self._gobject_handles = []
        self._gobject_timeouts = []
        self._external_topwin = bool(arguments["topwin"])
        self._err = None
        if arguments["filename"]:
            self.builder = FakeBuilder(arguments["filename"])
            self.topwin = arguments["topwin"]
            if not self.topwin:
                self.topwin = self.widget(arguments["windowname"])
                self.topwin.hide()
        else:
            self.builder = arguments["builder"]
            self.topwin = arguments["topwin"]
        self._threads = []
        self._idles = []

    def _get_err(self):
        # Like the real one: the dialog of the window, made when first used
        if self._err is None:
            self._err = FakeErr(parent=self.topwin)
        return self._err

    err = property(_get_err)

    @property
    def config(self):
        assert FakeGObjectUI._fake_config is not None, "install_config() first"
        return FakeGObjectUI._fake_config

    def _start_thread(self, *args, **kwargs):
        bound = bind(baseclass.vmmGObject._start_thread, self, *args, **kwargs)
        self._threads.append(bound.arguments)

    def idle_add(self, *args, **kwargs):
        # The real idle_add() is a staticmethod
        self._idles.append(bind(baseclass.vmmGObject.idle_add, *args, **kwargs).arguments)


def on_fake_base(cls):
    """
    A class with the methods of the class body of the real ``cls`` on the
    FakeGObjectUI base class: every method of the page or window is the
    real one, show_instance() of the window too. Its real __init__() calls
    the vmmGObjectUI of its module, which the test replaces with
    FakeGObjectUI.
    """
    methods = {
        name: value
        for name, value in vars(cls).items()
        if inspect.isfunction(value) or isinstance(value, (classmethod, staticmethod))
    }
    return type("_Fake" + cls.__name__, (FakeGObjectUI,), methods)


def run_thread(ui):
    """
    Run the oldest thread that ``ui`` started, like the thread would: only
    after install_recorders(), a test must not reach libvirt or the host
    """
    check_workers()
    thread = ui._threads.pop(0)
    thread["target"](*(thread["args"] or []), **(thread["kwargs"] or {}))


def run_idle(ui):
    """
    One iteration of the GLib main loop for the idle callbacks that ``ui``
    added: each one runs, and one that returns a true value runs again in
    the next iteration, like with GLib.idle_add()
    """
    idles = list(ui._idles)
    del ui._idles[:]
    for idle in idles:
        if idle["func"](*idle["args"], **idle["kwargs"]):
            ui._idles.append(idle)


def rec(obj):
    """
    The private record of the stand-in ``obj``: a Record for a GTK
    stand-in, a StandInRecord for a virt-manager stand-in (for FakeVMWindow,
    the record of the class)
    """
    return obj._record


def state(widget, name):
    """The stored property ``name`` of the stand-in ``widget``, read without a call"""
    return rec(widget).properties[name]


def visible(widget):
    """
    Whether the stand-in ``widget`` itself is visible (get_visible()), read
    without a call; NotImplementedError for a tab label, like get_visible()
    """
    return _get_visible(widget)


def children(widget):
    """
    The children of the stand-in container ``widget``, read without a call,
    as get_children() lists them: the label widget of a frame or an
    expander comes after its child
    """
    record = rec(widget)
    found = list(record.children)
    if record.label_widget is not None:
        found.append(record.label_widget)
    return found


def last(obj, method):
    """The arguments of the last call of ``method`` of the stand-in ``obj``: KeyError if none"""
    return rec(obj).last[method]


def count(obj, method):
    """How often ``method`` of the stand-in ``obj`` was called"""
    return [called for called, _args in rec(obj).calls].count(method)


def hidden(widget):
    """
    What GTK does not draw of ``widget`` while its window is shown:
    [``widget``] if it is hidden, else the hidden widgets in it whose
    containers are visible, in the order of the containers, and the hidden
    items of the submenu of a menu item, which GTK draws when the submenu
    pops up (the Gtk.Menu itself shows then, whatever its own flag). Every
    visible page of a notebook counts as drawn: get_current_page() tells
    which one shows.
    """
    if not visible(widget):
        return [widget]
    found = [item for child in children(widget) for item in hidden(child)]
    submenu = rec(widget).submenu
    if submenu is not None:
        found += [item for child in rec(submenu).children for item in hidden(child)]
    return found


def emit(obj, detailed_signal, *args):
    """
    Emit the signal ``detailed_signal`` of the stand-in ``obj`` like GTK:
    the class handler that the stand-ins model (_CLASS_HANDLERS) runs
    before the handlers of connect() for a RUN_FIRST signal and after them
    for a RUN_LAST or RUN_CLEANUP one, and each handler of connect() gets
    ``obj``, ``args`` and its user data. Like GLib, the emission runs the
    handlers that were connected when it started and are still connected
    when their turn comes: one that a handler connects runs from the next
    emission on, and one that is disconnected meanwhile does not run, also
    when a handler destroys ``obj`` or its container (destroy() disconnects
    every handler of the widget; GTK 3.24.52 under Xvfb). TypeError for a
    signal that the real class lacks and for the wrong number of arguments.
    The result of the last handler of connect() that ran.
    """
    record = rec(obj)
    flags, params = signal_query(record.cls, detailed_signal)
    if len(args) != len(params):
        raise TypeError(
            "%s::%s takes %d arguments, not %d"
            % (record.cls.__name__, detailed_signal, len(params), len(args))
        )
    entry = _lookup(_CLASS_HANDLERS, record.cls, detailed_signal.split("::")[0])
    class_handler = entry[0] if entry else None
    run_first = bool(flags & GObject.SignalFlags.RUN_FIRST)
    if class_handler and run_first:
        class_handler(obj, *args)
    ret = None
    for entry in list(record.signals.get(detailed_signal, [])):
        # Each connect() made its own entry: one that is gone was disconnected
        if not any(entry is connected for connected in record.signals.get(detailed_signal, [])):
            continue
        handler, data = entry
        ret = handler(obj, *args, *data)
    if class_handler and not run_first:
        class_handler(obj, *args)
    return ret


######################################
# Stand-ins for virt-manager objects #
######################################


class _RealNames:
    """
    Base of a stand-in of the virt-manager class ``_real``: a name of the
    real class that the stand-in lacks raises NotImplementedError (the
    stand-in makes up no behavior), any other name AttributeError
    """

    _real = None

    def __getattr__(self, name):
        if hasattr(self._real, name):
            raise NotImplementedError("No stand-in for %s.%s" % (self._real.__name__, name))
        raise AttributeError("'%s' object has no attribute '%s'" % (type(self).__name__, name))


class StandInRecord:
    """
    The bookkeeping of a virt-manager stand-in, out of its namespace, so
    that the code under test cannot use an attribute that the real class
    lacks: tests read and change it with rec()
    """

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __repr__(self):
        return "StandInRecord(%s)" % ", ".join(
            "%s=%r" % item for item in sorted(vars(self).items())
        )


class _SignalRecord(StandInRecord):
    """
    The record of a _FakeSignals stand-in: ``handlers``, [(handle, signal
    name, callback, user data)], the names of the signals ever connected,
    and the next handle
    """

    def __init__(self, **fields):
        StandInRecord.__init__(self, handlers=[], signal_names=[], next_handle=1, **fields)

    @property
    def signals(self):
        """{signal name: [callback]}: the callbacks connected now, for each signal ever connected"""
        return {
            name: [callback for _handle, signal, callback, _data in self.handlers if signal == name]
            for name in self.signal_names
        }


class _FakeSignals(_RealNames):
    """
    connect(), disconnect(), disconnect_by_obj() and emit() of vmmGObject
    for a stand-in of the real class ``_real``: only signals of the real
    class, emitted with their number of arguments. Like vmmGObject,
    disconnect_by_obj() disconnects only the handlers that are methods of
    the instance (types.MethodType). The handlers are in the record
    (rec()), with the fields ``fields`` of the stand-in.
    """

    def __init__(self, **fields):
        self._record = _SignalRecord(**fields)

    def connect(self, name, callback, *args):
        check_signal(self._real, name)
        if not callable(callback):
            raise TypeError("second argument must be callable")
        record = self._record
        handle = record.next_handle
        record.next_handle += 1
        record.handlers.append((handle, name, callback, args))
        if name not in record.signal_names:
            record.signal_names.append(name)
        return handle

    def disconnect(self, handle):
        handlers = self._record.handlers
        found = [handler for handler in handlers if handler[0] == handle]
        # vmmGObject.disconnect() raises for a handle that it does not keep
        if not found:
            raise ValueError("No handler %s" % handle)
        handlers.remove(found[0])

    def disconnect_by_obj(self, instance):
        record = self._record
        record.handlers[:] = [
            handler
            for handler in record.handlers
            if not (isinstance(handler[2], types.MethodType) and handler[2].__self__ is instance)
        ]

    def emit(self, signal_name, *args):
        params = signal_query(self._real, signal_name)[1]
        if len(args) != len(params):
            raise TypeError("%s takes %d arguments, not %d" % (signal_name, len(params), len(args)))
        record = self._record
        for handler in list(record.handlers):
            # A handler that an earlier one disconnected does not run
            if handler[1] == signal_name and handler in record.handlers:
                handler[2](self, *args, *handler[3])


class FakeConn(_FakeSignals):
    """
    Stand-in for a vmmConnection: the methods that the blueVM UI calls. Its
    record (rec()) has ``state`` ("active", "connecting" or
    "disconnected"), the ``uri``, ``pretty_desc`` and ``backend`` that the
    methods return, the VMs of ``vms`` (add_vm(), remove_vm()), how often
    invalidate_caps() ran (``caps_invalidated``), the arguments of
    schedule_priority_tick() in ``priority_ticks``, and the handlers of
    connect() (_FakeSignals).
    """

    _real = vmmconnection.vmmConnection

    def __init__(self, conn_state, uri="test:///bluevm"):
        _FakeSignals.__init__(
            self,
            state=conn_state,
            uri=uri,
            pretty_desc="QEMU/KVM",
            backend=object(),
            caps_invalidated=0,
            vms=[],
            priority_ticks=[],
        )

    def is_active(self):
        return self._record.state == "active"

    def is_connecting(self):
        return self._record.state == "connecting"

    def get_pretty_desc(self):
        return self._record.pretty_desc

    def get_uri(self):
        return self._record.uri

    def get_backend(self):
        return self._record.backend

    def invalidate_caps(self):
        self._record.caps_invalidated += 1

    def list_vms(self):
        return list(self._record.vms)

    def get_vm_by_name(self, name):
        for vm in self._record.vms:
            if vm.get_name() == name:
                return vm
        return None

    def schedule_priority_tick(self, **kwargs):
        self._record.priority_ticks.append(kwargs)


class FakeDomain(_FakeSignals):
    """
    Stand-in for a vmmDomain of the FakeConn ``conn``, in the libvirt state
    ``domain_state`` (libvirt.VIR_DOMAIN_*): status(), is_active(),
    is_shutoff(), get_name(), get_uuid(), get_backend() and conn are the
    real ones; set_domain_state() changes the state
    """

    _real = vmmdomain.vmmDomain

    conn = vmmdomain.vmmDomain.conn
    get_name = vmmdomain.vmmDomain.get_name
    get_uuid = vmmdomain.vmmDomain.get_uuid
    get_backend = vmmdomain.vmmDomain.get_backend
    status = vmmdomain.vmmDomain.status
    _normalize_status = vmmdomain.vmmDomain._normalize_status
    is_active = vmmdomain.vmmDomain.is_active
    is_shutoff = vmmdomain.vmmDomain.is_shutoff

    def __init__(self, conn, name, uuid, domain_state=libvirt.VIR_DOMAIN_SHUTOFF, backend=None):
        _FakeSignals.__init__(self)
        self._conn = conn
        self._name = name
        self._uuid = uuid
        self._domain_state = domain_state
        self._backend = backend if backend is not None else object()

    def _get_status(self):
        return self._domain_state


def add_vm(conn, vm):
    """The FakeDomain ``vm`` appears on the FakeConn ``conn``: "vm-added\" """
    rec(conn).vms.append(vm)
    conn.emit("vm-added", vm)


def remove_vm(conn, vm):
    """The FakeDomain ``vm`` goes away from the FakeConn ``conn``: "vm-removed\" """
    rec(conn).vms.remove(vm)
    conn.emit("vm-removed", vm)


def set_domain_state(vm, domain_state):
    """The FakeDomain ``vm`` changes to the libvirt state ``domain_state``: "state-changed\" """
    vm._domain_state = domain_state
    vm.emit("state-changed")


class FakeConnManager(_RealNames):
    """
    Stand-in for the vmmConnectionManager. Its record (rec()) has the
    connections (``conns``, by URI; the property ``conns`` gives a copy,
    like the real one) and the handlers of connect_opt_out() (``handlers``,
    [(signal, callback, user data)]), which emit() calls like GObject.
    connect_opt_out() returns a handle like the real one.
    """

    _real = vmmconnmanager.vmmConnectionManager

    def __init__(self, conns):
        self._record = StandInRecord(conns=conns, handlers=[], next_handle=1)

    @property
    def conns(self):
        return dict(self._record.conns)

    def connect_opt_out(self, signal, func, *args):
        bind(baseclass.vmmGObject.connect_opt_out, self, signal, func, *args)
        check_signal(vmmconnmanager.vmmConnectionManager, signal)
        record = self._record
        record.handlers.append((signal, func, args))
        handle = record.next_handle
        record.next_handle += 1
        return handle

    def emit(self, signal_name, *args):
        # connect_opt_out(): a handler that returns a true value is
        # disconnected
        handlers = self._record.handlers
        for handler in list(handlers):
            signal, func, data = handler
            if signal == signal_name and func(self, *args, *data):
                handlers.remove(handler)


class FakeEngine(_RealNames):
    """
    Stand-in for the vmmEngine: its window counter (``windows`` of the
    record, rec()) and exit_app(), which counts in ``exited``
    """

    _real = vmmengine.vmmEngine

    def __init__(self, windows):
        self._record = StandInRecord(windows=windows, exited=0)

    def increment_window_counter(self):
        self._record.windows += 1

    def decrement_window_counter(self):
        self._record.windows -= 1

    def exit_app(self):
        self._record.exited += 1


class FakeErr(_RealNames):
    """
    Stand-in for a vmmErrorDialog: each call, bound to the signature of
    the real method, goes to ``calls`` of its record (rec()) as a tuple:

    - ("val_err", text1, text2, title)
    - ("show_err", summary, details, title), with the details that the
      dialog shows: like the real one, the summary and the traceback of the
      exception being handled when it gets none, and the summary before
      details that do not contain it in an error dialog; then text2, when
      there is one
    - ("show_info", text1, text2, title)
    - ("yes_no", text1, text2, title) and ("ok_cancel", text1, text2, title)
    - ("warn_chkbox", text1, text2, chktext, buttons) and ("err_chkbox",
      ...), with the buttons that the dialog shows

    val_err(), show_err() and show_info() return False like the real ones.
    A question takes the next scripted answer of ``answers`` of the
    record, [(method name, answer)]: a bool, or (response, checked) for a
    checkbox dialog with a checkbox text, which returns [response,
    checked] like the real one. A question without its scripted answer
    fails the test, whatever the caller catches. chkbox_helper(),
    set_modal_default() and get_parent() are the real ones. Arguments that
    change what the dialog shows in a way that ``calls`` does not record
    raise NotImplementedError.
    """

    _real = vmmerror.vmmErrorDialog

    chkbox_helper = vmmerror.vmmErrorDialog.chkbox_helper
    set_modal_default = vmmerror.vmmErrorDialog.set_modal_default
    get_parent = vmmerror.vmmErrorDialog.get_parent

    def __init__(self, answers=(), parent=None):
        self._record = StandInRecord(calls=[], answers=list(answers))
        self._parent = parent
        self._modal_default = False

    def _answer(self, method):
        answers = self._record.answers
        if not answers:
            pytest.fail("Unexpected question %s(): no scripted answer" % method)
        expected, answer = answers.pop(0)
        if expected != method:
            pytest.fail(
                "Unexpected question %s(): the next answer is for %s()" % (method, expected)
            )
        return answer

    def _bool_answer(self, method):
        answer = self._answer(method)
        if not isinstance(answer, bool):
            pytest.fail("The answer of %s() is a bool, not %r" % (method, answer))
        return answer

    def _chkbox_answer(self, method, chktext):
        if not chktext:
            return self._bool_answer(method)
        answer = self._answer(method)
        if not (
            isinstance(answer, (list, tuple))
            and len(answer) == 2
            and all(isinstance(item, bool) for item in answer)
        ):
            pytest.fail("The answer of %s() is (response, checked), not %r" % (method, answer))
        return list(answer)

    def val_err(self, *args, **kwargs):
        call = bind(self._real.val_err, self, *args, **kwargs).arguments
        self._record.calls.append(("val_err", call["text1"], call["text2"], call["title"]))
        return False

    def show_err(self, *args, **kwargs):
        call = bind(self._real.show_err, self, *args, **kwargs).arguments
        if call["buttons"] != Gtk.ButtonsType.CLOSE:
            raise NotImplementedError("No stand-in for show_err() with other buttons")
        summary = call["summary"]
        details = call["details"]
        if details is None:
            details = summary
            if sys.exc_info()[0] is not None:
                details += "\n\n" + "".join(traceback.format_exc()).strip()
        else:
            details = str(details)
        if call["dialog_type"] == Gtk.MessageType.ERROR and summary not in details:
            details = summary + "\n\n" + details
        shown = () if call["text2"] is None else (call["text2"],)
        self._record.calls.append(("show_err", summary, details, call["title"]) + shown)
        return False

    def show_info(self, *args, **kwargs):
        call = bind(self._real.show_info, self, *args, **kwargs).arguments
        if call["widget"] is not None or call["buttons"] != Gtk.ButtonsType.OK:
            raise NotImplementedError("No stand-in for show_info() with a widget or other buttons")
        self._record.calls.append(("show_info", call["text1"], call["text2"], call["title"]))
        return False

    def yes_no(self, *args, **kwargs):
        call = bind(self._real.yes_no, self, *args, **kwargs).arguments
        self._record.calls.append(("yes_no", call["text1"], call["text2"], call["title"]))
        return self._bool_answer("yes_no")

    def ok_cancel(self, *args, **kwargs):
        call = bind(self._real.ok_cancel, self, *args, **kwargs).arguments
        self._record.calls.append(("ok_cancel", call["text1"], call["text2"], call["title"]))
        return self._bool_answer("ok_cancel")

    def warn_chkbox(self, *args, **kwargs):
        call = bind(self._real.warn_chkbox, self, *args, **kwargs).arguments
        buttons = call["buttons"] or Gtk.ButtonsType.OK_CANCEL
        self._record.calls.append(
            ("warn_chkbox", call["text1"], call["text2"], call["chktext"], buttons)
        )
        return self._chkbox_answer("warn_chkbox", call["chktext"])

    def err_chkbox(self, *args, **kwargs):
        call = bind(self._real.err_chkbox, self, *args, **kwargs).arguments
        buttons = call["buttons"] or Gtk.ButtonsType.OK
        self._record.calls.append(
            ("err_chkbox", call["text1"], call["text2"], call["chktext"], buttons)
        )
        return self._chkbox_answer("err_chkbox", call["chktext"])


class FakeManager:
    """
    Stand-in for the vmmManager, which cannot be imported without a display
    (graphwidgets builds a Gtk.StyleContext on import): current_conn(), and
    ``err``, a FakeErr, read-only like the real property
    """

    def __init__(self, conn):
        self._conn = conn
        self._err = FakeErr()

    @property
    def err(self):
        return self._err

    def current_conn(self):
        return self._conn


class FakeSettings:
    """
    Stand-in for the settings of vmmConfig (vmmConfig.conf): values by
    key, read as copies, like GSettings gives them
    """

    def __init__(self, values):
        self._values = copy.deepcopy(values)

    def get(self, key):
        return copy.deepcopy(self._values[key])

    def set(self, key, value, *args, **kwargs):
        if args or kwargs:
            raise NotImplementedError("No stand-in for settings with more arguments")
        self._values[key] = copy.deepcopy(value)


class FakeConfig(_RealNames):
    """
    Stand-in for the vmmConfig, which needs GSettings: the real
    get_perms_fix_ignore() and add_perms_fix_ignore() on FakeSettings, with
    the defaults of the schema
    """

    _real = vmmconfig.vmmConfig

    get_perms_fix_ignore = vmmconfig.vmmConfig.get_perms_fix_ignore
    add_perms_fix_ignore = vmmconfig.vmmConfig.add_perms_fix_ignore

    def __init__(self, values=None):
        settings = {"/paths/perms-fix-ignore": []}
        settings.update(values or {})
        self.conf = FakeSettings(settings)


def install_config(monkeypatch, config=None):
    """The FakeConfig ``config`` (a new one by default) as ``config`` of every FakeGObjectUI"""
    config = config if config is not None else FakeConfig()
    monkeypatch.setattr(FakeGObjectUI, "_fake_config", config)
    return config


class FakeAsyncJob(_RealNames):
    """
    Stand-in for vmmAsyncJob, which shows a dialog and starts a thread:
    __init__() takes the arguments of the real one and builds the thread
    arguments like it ([callback, job] + args, so ``args`` must be a list);
    run() queues the job in the list of install_async_jobs(), and run_job()
    runs it through the real asyncjob.cb_wrapper(), then calls
    finish_cb(error, details, *finish_args). simple_async(),
    simple_async_noshow(), set_error(), has_error() and can_cancel() are
    the real ones, so simple_async_noshow() finishes through the real
    _simple_async_done_cb().
    """

    _real = vmmasyncjob.vmmAsyncJob

    simple_async = staticmethod(vmmasyncjob.vmmAsyncJob.simple_async)
    simple_async_noshow = staticmethod(vmmasyncjob.vmmAsyncJob.simple_async_noshow)
    set_error = vmmasyncjob.vmmAsyncJob.set_error
    has_error = vmmasyncjob.vmmAsyncJob.has_error
    can_cancel = vmmasyncjob.vmmAsyncJob.can_cancel
    # The jobs that run() queued: install_async_jobs() sets the list
    _queue = None

    def __init__(self, *args, **kwargs):
        # The real class: install_async_jobs() puts this one in its module
        call = bind(FakeAsyncJob._real.__init__, self, *args, **kwargs).arguments
        cancel_cb = call["cancel_cb"] or (None, [])
        self.cancel_cb = cancel_cb[0]
        self.cancel_args = [self] + list(cancel_cb[1:])
        self.job_canceled = False
        self.show_progress = bool(call["show_progress"])
        self._finish_cb = call["finish_cb"]
        self._finish_args = call["finish_args"] or ()
        self._error_info = None
        self._meter = None
        self._thread_args = [call["callback"], self] + call["args"]
        self._call = call

    def get_meter(self):
        if not self._meter:
            self._meter = virtinst.progress.Meter(quiet=True)
        return self._meter

    def run(self):
        assert FakeAsyncJob._queue is not None, "install_async_jobs() first"
        FakeAsyncJob._queue.append(self)


def install_async_jobs(monkeypatch, *modules):
    """
    FakeAsyncJob as vmmAsyncJob of virtManager.asyncjob and of the modules
    ``modules``: the list of the queued jobs
    """
    jobs = []
    monkeypatch.setattr(FakeAsyncJob, "_queue", jobs)
    monkeypatch.setattr(vmmasyncjob, "vmmAsyncJob", FakeAsyncJob)
    for module in modules:
        monkeypatch.setattr(module, "vmmAsyncJob", FakeAsyncJob)
    return jobs


def run_job(jobs):
    """
    Run the oldest job of ``jobs`` like its thread and the main loop would:
    the real cb_wrapper() turns an exception into set_error(), then the
    finish callback gets the error and its details. Only after
    install_recorders().
    """
    check_workers()
    job = jobs.pop(0)
    vmmasyncjob.cb_wrapper(*job._thread_args)
    error, details = job._error_info or (None, None)
    job._finish_cb(error, details, *job._finish_args)


class FakeStorageBrowser(_RealNames):
    """
    Stand-in for vmmStorageBrowser: its methods have the signatures of the
    real ones and record their calls in ``calls`` of its record (rec());
    _finish() is the real one (choose_path()). The browsers made go to the
    list of install_storage_browser().
    """

    _real = vmmstoragebrowse.vmmStorageBrowser

    REASON_IMAGE = vmmstoragebrowse.vmmStorageBrowser.REASON_IMAGE
    REASON_ISO_MEDIA = vmmstoragebrowse.vmmStorageBrowser.REASON_ISO_MEDIA
    REASON_FLOPPY_MEDIA = vmmstoragebrowse.vmmStorageBrowser.REASON_FLOPPY_MEDIA
    REASON_FS = vmmstoragebrowse.vmmStorageBrowser.REASON_FS
    _finish = vmmstoragebrowse.vmmStorageBrowser._finish
    _made = None

    def __init__(self, conn):
        self.conn = conn
        self._record = StandInRecord(calls=[])
        self._finish_cb = None
        assert FakeStorageBrowser._made is not None, "install_storage_browser() first"
        FakeStorageBrowser._made.append(self)

    def show(self, parent):
        self._record.calls.append(("show", parent))

    def close(self, ignore1=None, ignore2=None):
        self._record.calls.append(("close",))
        return 1

    def cleanup(self):
        self._record.calls.append(("cleanup",))

    def set_finish_cb(self, callback):
        self._finish_cb = callback
        self._record.calls.append(("set_finish_cb", callback))

    def set_vm_name(self, name):
        self._record.calls.append(("set_vm_name", name))

    def set_browse_reason(self, reason):
        self._record.calls.append(("set_browse_reason", reason))


def install_storage_browser(monkeypatch, *modules):
    """
    FakeStorageBrowser as vmmStorageBrowser of virtManager.storagebrowse
    and of the modules ``modules``: the list of the browsers made
    """
    made = []
    monkeypatch.setattr(FakeStorageBrowser, "_made", made)
    monkeypatch.setattr(vmmstoragebrowse, "vmmStorageBrowser", FakeStorageBrowser)
    for module in modules:
        monkeypatch.setattr(module, "vmmStorageBrowser", FakeStorageBrowser)
    return made


def choose_path(browser, path):
    """The user chooses ``path`` in the FakeStorageBrowser ``browser``: the real _finish()"""
    browser._finish(path)


class FakeVMWindow:
    """
    Stand-in for vmmVMWindow: virtManager.vmwindow aborts the process on
    import without a display, so install_vmwindow() puts a module with a
    subclass in sys.modules. get_instance() keeps one window per VM, like
    the real one, and it, activate_console_page() and show() record their
    calls in ``calls`` of the record of the class (rec(window_class)). Its
    signatures are checked against the source of the real class
    (ast_parameters()).
    """

    # install_vmwindow() gives each subclass a dict and a record of its own
    _instances = {}
    _record = StandInRecord(calls=[])

    @classmethod
    def get_instance(cls, parentobj, vm):
        cls._record.calls.append(("get_instance", parentobj, vm))
        key = "%s+%s" % (vm.conn.get_uri(), vm.get_uuid())
        if key not in cls._instances:
            cls._instances[key] = cls(vm)
        return cls._instances[key]

    def __init__(self, vm, parent=None):
        self.vm = vm
        self._parent = parent

    def activate_console_page(self):
        type(self)._record.calls.append(("activate_console_page", self.vm))

    def show(self):
        type(self)._record.calls.append(("show", self.vm))


def install_vmwindow(monkeypatch):
    """
    A module virtManager.vmwindow with a FakeVMWindow class of its own as
    vmmVMWindow, in sys.modules, so that "from ..vmwindow import
    vmmVMWindow" in a handler gets it: the class
    """
    window_class = type(
        "vmmVMWindow", (FakeVMWindow,), {"_instances": {}, "_record": StandInRecord(calls=[])}
    )
    module = types.ModuleType("virtManager.vmwindow")
    module.vmmVMWindow = window_class
    monkeypatch.setitem(sys.modules, "virtManager.vmwindow", module)
    monkeypatch.setattr(sys.modules["virtManager"], "vmwindow", module, raising=False)
    return window_class


def ast_parameters(path, class_name, method_name):
    """
    The parameters of the method ``method_name`` of the class
    ``class_name`` in the Python file ``path``, read with ast, for a module
    that cannot be imported: ([(name, kind, has a default)], decorator
    names), kind as inspect.Parameter names it
    """
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == class_name):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name == method_name:
                args = item.args
                positional = [(arg, "POSITIONAL_ONLY") for arg in args.posonlyargs]
                positional += [(arg, "POSITIONAL_OR_KEYWORD") for arg in args.args]
                first_default = len(positional) - len(args.defaults)
                params = [
                    (arg.arg, kind, index >= first_default)
                    for index, (arg, kind) in enumerate(positional)
                ]
                if args.vararg:
                    params.append((args.vararg.arg, "VAR_POSITIONAL", False))
                params += [
                    (arg.arg, "KEYWORD_ONLY", default is not None)
                    for arg, default in zip(args.kwonlyargs, args.kw_defaults)
                ]
                if args.kwarg:
                    params.append((args.kwarg.arg, "VAR_KEYWORD", False))
                return params, [ast.unparse(decorator) for decorator in item.decorator_list]
    raise LookupError("No %s.%s in %s" % (class_name, method_name, path))


def inspect_parameters(func):
    """The parameters of ``func`` like ast_parameters() gives them"""
    return [
        (param.name, param.kind.name, param.default is not inspect.Parameter.empty)
        for param in inspect.signature(func).parameters.values()
    ]


###################
# Worker guard    #
###################

# Every pure function that the GTK modules call and that reads libvirt or
# the host, by module. A module of a later slice that does not exist yet
# is left out until it exists.
WORKER_FUNCTIONS = {
    "virtinst.bluevm.hostcheck": ("run_host_checks",),
    "virtinst.bluevm.provisioning": (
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
    ),
    "virtinst.bluevm.wizard": (
        "refresh_pools",
        "gather_host_facts",
        "check_page",
        "build_preview",
        "create_vm",
        "find_access_problems",
        "fix_access",
        "suggest_vm_name",
        "suggest_volume_name",
    ),
}


def _real_workers():
    """The real registry functions by (module, name), and the names that a module lacks"""
    workers = {}
    missing = []
    for module_name, names in WORKER_FUNCTIONS.items():
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as e:
            if e.name != module_name:
                raise
            continue
        for name in names:
            func = getattr(module, name, None)
            if callable(func):
                workers[(module, name)] = func
            else:
                missing.append("%s.%s" % (module_name, name))
    return workers, missing


REAL_WORKERS, MISSING_WORKERS = _real_workers()

# The package of the GTK modules, whose loaded modules check_workers()
# searches for registry functions that they got by name
GTK_PACKAGE = "virtManager.bluevm"


def _worker_name(value):
    """
    The "module.name" of the real registry function that ``value`` is or
    wraps (a static or class method, a bound method, a functools.partial, a
    function of functools.wraps(), also inside each other), else None. A
    registry function that a decorator wrapped is found as it is, before
    it would be unwrapped.
    """
    for _depth in range(8):
        for (module, name), func in REAL_WORKERS.items():
            if value is func:
                return "%s.%s" % (module.__name__, name)
        if isinstance(value, (staticmethod, classmethod, types.MethodType)):
            value = value.__func__
        elif isinstance(value, functools.partial):
            value = value.func
        elif inspect.isfunction(value) and hasattr(value, "__wrapped__"):
            value = value.__wrapped__
        else:
            return None
    return None


def kept_workers():
    """
    The real registry functions that a loaded module of GTK_PACKAGE (the
    package module too) keeps where install_recorders() cannot reach them,
    because it got them by name instead of calling them as module
    attributes (FASE3-WIZARD 5.2 rule 2): in a global, in an attribute of a
    class of the module (nested classes too), as a key or a value of a
    dict, in a list, tuple, set or frozenset among those (one level), as
    the accessor of a property, or in a default argument of a function or
    method of the module, also behind the wrappers of _worker_name(). A
    list of "where keeps module.name". Not searched: closures, attributes
    of instances, containers in containers and modules outside
    GTK_PACKAGE; test_bluevm_gtkguard_worker_imports refuses the imports by
    name that these start from.
    """
    found = []

    def check(where, value, defaults=True):
        values = [value]
        if isinstance(value, dict):
            values += list(value.keys()) + list(value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            values += list(value)
        elif isinstance(value, property):
            values += [value.fget, value.fset, value.fdel]
        for item in values:
            worker = _worker_name(item)
            if worker is not None:
                found.append("%s keeps the real %s" % (where, worker))
        if isinstance(value, (staticmethod, classmethod)):
            value = value.__func__
        if defaults and inspect.isfunction(value):
            kwdefaults = tuple((value.__kwdefaults__ or {}).values())
            for default in (value.__defaults__ or ()) + kwdefaults:
                check("%s() (a default argument)" % where, default, defaults=False)

    def check_class(where, cls, module_name, seen):
        seen.add(cls)
        for attr, attr_value in sorted(vars(cls).items()):
            check("%s.%s" % (where, attr), attr_value)
            if (
                inspect.isclass(attr_value)
                and attr_value.__module__ == module_name
                and attr_value not in seen
            ):
                check_class("%s.%s" % (where, attr), attr_value, module_name, seen)

    modules = [
        (name, module)
        for name, module in list(sys.modules.items())
        if name == GTK_PACKAGE or name.startswith(GTK_PACKAGE + ".")
    ]
    for module_name, module in sorted(modules, key=lambda item: item[0]):
        seen = set()
        for name, value in sorted(getattr(module, "__dict__", {}).items()):
            where = "%s.%s" % (module_name, name)
            check(where, value)
            if inspect.isclass(value) and value.__module__ == module_name and value not in seen:
                check_class(where, value, module_name, seen)
    return found


def check_workers():
    """
    AssertionError while a registry function is the real one
    (install_recorders() first), or while a loaded module of GTK_PACKAGE
    keeps a real one that it got by name, which no recorder replaces
    (kept_workers())
    """
    real = sorted(
        "%s.%s" % (module.__name__, name)
        for (module, name), func in REAL_WORKERS.items()
        if getattr(module, name) is func
    )
    assert not real, "A worker would call the real %s: install_recorders() first" % ", ".join(real)
    kept = kept_workers()
    assert not kept, (
        "A worker would call a real registry function that no recorder replaces: %s. Call it "
        "as a module attribute (FASE3-WIZARD 5.2 rule 2)" % "; ".join(kept)
    )


class Recorder:
    """
    Stand-in for the registry function ``real``: each call is bound to the
    signature of ``real`` (TypeError like Python's) and its arguments, with
    the defaults, go to ``calls``. ``func`` gives the result; without it a
    call fails the test, whatever the caller catches: a test whose worker
    reaches the function must say what it returns.
    """

    def __init__(self, real, func=None, name=None):
        self.real = real
        self.func = func
        self.name = name or real.__name__
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(dict(bind(self.real, *args, **kwargs).arguments))
        if self.func is None:
            pytest.fail("%s() was called, but the test gave it no result" % self.name)
        return self.func(*args, **kwargs)


def install_recorders(monkeypatch, funcs=None):
    """
    Replace every registry function (WORKER_FUNCTIONS) with a Recorder.
    ``funcs`` maps "module.name", such as "hostcheck.run_host_checks", to
    the function that gives the results. The recorders by "module.name".
    """
    funcs = dict(funcs or {})
    recorders = {}
    for (module, name), real in REAL_WORKERS.items():
        key = "%s.%s" % (module.__name__.rsplit(".", 1)[-1], name)
        recorders[key] = Recorder(real, funcs.pop(key, None), key)
        monkeypatch.setattr(module, name, recorders[key])
    assert not funcs, "No registry functions %s" % sorted(funcs)
    return recorders
