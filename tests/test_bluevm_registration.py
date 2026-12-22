# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Registration of the blueVM files, checked from the files themselves (T-17):
the meson source lists, po/POTFILES, ui/meson.build, the bluevm-host entry
points, data/bluevm and its upstream hook lines, the SUBCOMMANDS and
CHECK_PROVIDERS registries, and AST scans for skips, import rules and the
Python 3.9 grammar. Data-driven, so it stays green after every slice
(section 12.3 of docs/rancangan/FASE4-BLUEVM-HOST.md, section 6.7 of
docs/rancangan/FASE3-WIZARD.md).

The checks read files only. The registries are read from the AST of
hostcli.py; the only modules under test that this file imports are the
ones those registry entries name, to check that each one exists. The
pytest plugin tests/bluevm_propcheck.py is tested at the end.
"""

import ast
import glob
import importlib
import os
import pkgutil
import re
import types
import xml.etree.ElementTree as ET

import pytest

from tests import bluevm_propcheck, utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_propcheck import KNOWN_UNMAINTAINED

TOPDIR = utils.TOPDIR
POTFILES_HEADER = "# blueVM: translatable blueVM sources"
PROLOGUE_END = "# --- end of blueVM privileged prologue ---"
TEMPLATE_START = "# --- blueVM privileged prologue: keep identical in ./bluevm-host ---"
SCRIPT_START = "# --- blueVM privileged prologue: keep identical in data/bluevm/bluevm-host.in ---"
SPEC_LINES = [
    "%{_bindir}/bluevm-host",
    "%{_datadir}/polkit-1/actions/org.bluevm.host.policy",
    "%{_prefix}/lib/tmpfiles.d/bluevm.conf",
]
# Names that skip a test or expect it to fail (T-NF-04); pytest also skips
# a test that raises unittest's SkipTest
SKIP_NAMES = {
    "skip",
    "skipif",
    "xfail",
    "importorskip",
    "skipIf",
    "skipUnless",
    "skipTest",
    "SkipTest",
    "expectedFailure",
}
# The packages whose skip names count in "from ... import"
SKIP_PACKAGES = ("pytest", "_pytest", "unittest")
# The oldest Python whose grammar every blueVM file must parse with
PYTHON_FLOOR = (3, 9)
POLICY_HEADER = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    "<!DOCTYPE policyconfig PUBLIC",
    ' "-//freedesktop//DTD polkit Policy Configuration 1.0//EN"',
    ' "http://www.freedesktop.org/software/polkit/policyconfig-1.dtd">',
]
EXEC_PATH = "org.freedesktop.policykit.exec.path"
EXEC_ARGV1 = "org.freedesktop.policykit.exec.argv1"


###########
# Helpers #
###########


def _read(relpath):
    with open(os.path.join(TOPDIR, relpath), encoding="utf-8") as f:
        return f.read()


def _relpaths(pattern):
    """Sorted repository paths matching the glob ``pattern``"""
    return sorted(
        os.path.relpath(path, TOPDIR).replace(os.sep, "/")
        for path in glob.glob(os.path.join(TOPDIR, pattern))
    )


def _maintained(relpaths):
    """``relpaths`` without KNOWN_UNMAINTAINED"""
    return [relpath for relpath in relpaths if relpath not in KNOWN_UNMAINTAINED]


def _bluevm_modules():
    return _relpaths("virtinst/bluevm/*.py") + _relpaths("virtManager/bluevm/*.py")


def _test_files():
    return _relpaths("tests/test_bluevm_*.py") + _relpaths("tests/bluevm_*.py")


def _tree(relpath):
    return ast.parse(_read(relpath), filename=relpath)


def _parse_floor(text, filename="<source>"):
    """Parse ``text`` with the grammar of PYTHON_FLOOR; SyntaxError for anything newer"""
    return ast.parse(text, filename=filename, feature_version=PYTHON_FLOOR)


def _meson_files(relpath, variable):
    """The entries of ``variable = files(...)`` in a meson.build"""
    text = _read(relpath)
    match = re.search(r"^%s = files\(\n(.*?)^\)" % re.escape(variable), text, re.M | re.S)
    assert match, "%s: no %s = files(...)" % (relpath, variable)
    body = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    entries = []
    for line in body:
        entry = re.fullmatch(r"'([^']+)',", line)
        assert entry, "%s: unexpected line %r in %s" % (relpath, line, variable)
        entries.append(entry.group(1))
    return entries


def _potfiles():
    """(the blueVM block of po/POTFILES, the blueVM lines outside it)"""
    lines = _read("po/POTFILES").splitlines()
    assert lines.count(POTFILES_HEADER) == 1
    start = lines.index(POTFILES_HEADER) + 1
    end = start
    while end < len(lines) and lines[end].strip() and not lines[end].startswith("#"):
        end += 1
    outside = [line for line in lines[:start] + lines[end:] if "bluevm" in line.lower()]
    return lines[start:end], [line for line in outside if line != POTFILES_HEADER]


def _translatable_tree(tree):
    """True when ``tree`` calls _() or ngettext() (an AST test: __init__( is no call of _)"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("_", "ngettext"):
                return True
    return False


def _translatable_py(relpath):
    return _translatable_tree(_tree(relpath))


def _translatable_ui(source):
    """True when an element of the .ui text ``source`` is marked translatable"""
    return any(node.get("translatable") == "yes" for node in ET.fromstring(source).iter())


def _registry(name):
    """The literal value of the registry ``name`` in hostcli.py"""
    for node in _tree("virtinst/bluevm/hostcli.py").body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == [
            name
        ]:
            return ast.literal_eval(node.value)
    raise AssertionError("hostcli.py has no literal %s" % name)


def _imported_modules(relpath):
    """(module, names) of every import in the module, relative imports resolved"""
    package = os.path.dirname(relpath).replace("/", ".")
    found = []
    for node in ast.walk(_tree(relpath)):
        if isinstance(node, ast.Import):
            found += [(alias.name, ()) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = parts[: len(parts) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module
            found.append((module, tuple(alias.name for alias in node.names)))
    return found


def _skip_uses_in(tree):
    """The skip and xfail names that ``tree`` uses, with their line numbers"""
    uses = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in SKIP_NAMES:
            uses.append((node.lineno, node.attr))
        elif isinstance(node, ast.Name) and node.id == "SkipTest":
            # A bare SkipTest, also after "from unittest import *"
            uses.append((node.lineno, node.id))
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in SKIP_PACKAGES:
                uses += [(node.lineno, a.name) for a in node.names if a.name in SKIP_NAMES]
    return uses


def _skip_uses(relpath):
    return _skip_uses_in(_tree(relpath))


#####################
# Meson source lists #
#####################


def test_bluevm_registration_virtinst_meson():
    entries = _meson_files("virtinst/bluevm/meson.build", "virtinst_bluevm_sources")
    assert entries == sorted(entries)
    assert ["virtinst/bluevm/" + entry for entry in entries] == _relpaths("virtinst/bluevm/*.py")
    assert "subdir('bluevm')" in _read("virtinst/meson.build").splitlines()


def test_bluevm_registration_virtmanager_meson():
    entries = _meson_files("virtManager/bluevm/meson.build", "virtmanager_bluevm_sources")
    assert entries == sorted(entries)
    expected = _relpaths("virtManager/bluevm/*.py")
    assert ["virtManager/bluevm/" + entry for entry in entries] == expected
    assert "subdir('bluevm')" in _read("virtManager/meson.build").splitlines()


def test_bluevm_registration_ui_meson():
    entries = _meson_files("ui/meson.build", "bluevm_ui_files")
    assert entries == sorted(entries)
    assert ["ui/" + entry for entry in entries] == _relpaths("ui/bluevm-*.ui")
    # Not in upstream's list
    upstream = _meson_files("ui/meson.build", "ui_files")
    assert not set(upstream) & set(entries)


###########
# POTFILES #
###########


def test_bluevm_registration_potfiles():
    block, outside = _potfiles()
    # One sorted block holds every blueVM entry
    assert not outside
    assert block == sorted(block, key=str.lower)
    assert len(set(block)) == len(block)
    # Both directions: every blueVM module that calls _() or ngettext() and
    # every ui/bluevm-*.ui with translatable text is listed, and nothing else
    expected = [relpath for relpath in _bluevm_modules() if _translatable_py(relpath)]
    expected += [
        relpath for relpath in _relpaths("ui/bluevm-*.ui") if _translatable_ui(_read(relpath))
    ]
    assert sorted(block) == sorted(expected)
    for relpath in block:
        assert os.path.isfile(os.path.join(TOPDIR, relpath)), relpath
    assert "ui/bluevm-window.ui" in block
    # The S1 modules among them
    for relpath in ("virtinst/bluevm/hostcli.py", "virtinst/bluevm/hostrun.py"):
        assert relpath in block


def test_bluevm_registration_potfiles_hook():
    # The libvirt hook is never translated: libvirt runs it with LC_ALL=C
    block, _outside = _potfiles()
    assert "virtinst/bluevm/qemuhook.py" not in block
    path = os.path.join(TOPDIR, "virtinst", "bluevm", "qemuhook.py")
    if os.path.exists(path):
        # A call of _, not a name that ends with it, such as __init__(
        assert not re.search(r"(?<!\w)_\(", _read("virtinst/bluevm/qemuhook.py"))
        assert not _translatable_py("virtinst/bluevm/qemuhook.py")


def test_bluevm_registration_translatable_scan():
    # The scan of the POTFILES rule itself: a call of _ or ngettext counts,
    # __init__( and a method called _ do not
    cases = {
        "x = _('text')\n": True,
        "x = ngettext('a', 'b', n)\n": True,
        "def f():\n    return [ngettext('a', 'b', n)]\n": True,
        "class A:\n    def __init__(self):\n        pass\n": False,
        "x = obj._('text')\n": False,
        "x = obj.ngettext('a', 'b', n)\n": False,
        "_ = 1\n": False,
        "x = '_(text)'\n": False,
    }
    for source, expected in cases.items():
        assert _translatable_tree(ast.parse(source)) is expected, source
    # A .ui file counts by its attributes, not by its comments
    for source, expected in {
        '<interface><property name="label" translatable="yes">x</property></interface>': True,
        "<interface><property name='label' translatable='yes'>x</property></interface>": True,
        '<interface><property name="label" translatable="no">x</property></interface>': False,
        '<interface><!-- translatable="yes" --><object class="GtkBox"/></interface>': False,
    }.items():
        assert _translatable_ui(source) is expected, source


##############################
# Packaging and hook lines   #
##############################


def test_bluevm_registration_data_meson():
    lines = [line.strip() for line in _read("data/meson.build").splitlines()]
    index = lines.index("subdir('bluevm')")
    assert lines[index - 1].startswith("# blueVM:")
    assert lines.index("subdir('icons')") < index
    assert lines.count("subdir('bluevm')") == 1
    # Each install, block by block; fixed modes, whatever the modes of the
    # source files are
    assert _meson_installs("data/bluevm/meson.build") == {
        "bluevm-host": [
            "configure_file(",
            "input: 'bluevm-host.in',",
            "output: 'bluevm-host',",
            "configuration: {'PYTHON': bluevm_python, 'PKGDIR': pkgdir},",
            "install: true,",
            "install_dir: bindir,",
            "install_mode: 'rwxr-xr-x',",
        ],
        "org.bluevm.host.policy": [
            "configure_file(",
            "input: 'org.bluevm.host.policy.in',",
            "output: 'org.bluevm.host.policy',",
            "configuration: {'BINDIR': bindir},",
            "install: true,",
            "install_dir: datadir / 'polkit-1' / 'actions',",
            "install_mode: 'rw-r--r--',",
        ],
        "bluevm.conf": [
            "install_data(",
            "'bluevm.tmpfiles.conf',",
            "rename: 'bluevm.conf',",
            "install_dir: prefix / 'lib' / 'tmpfiles.d',",
            "install_mode: 'rw-r--r--',",
        ],
    }
    for name in ("bluevm-host.in", "org.bluevm.host.policy.in", "bluevm.tmpfiles.conf"):
        assert os.path.isfile(os.path.join(TOPDIR, "data", "bluevm", name)), name
    # The interpreter: never a /usr/sbin/python3 that only root's PATH finds,
    # which no RPM provides and which made the package uninstallable
    lines = [line.strip() for line in _read("data/bluevm/meson.build").splitlines()]
    start = lines.index("bluevm_python = python3.full_path()")
    assert lines[start : start + 4] == [
        "bluevm_python = python3.full_path()",
        "if import('fs').is_samepath(bluevm_python, '/usr/bin/python3')",
        "bluevm_python = '/usr/bin/python3'",
        "endif",
    ]
    assert start < lines.index("configuration: {'PYTHON': bluevm_python, 'PKGDIR': pkgdir},")


def _meson_installs(relpath):
    """{installed name: stripped lines} of each configure_file() and install_data() call"""
    installs = {}
    for match in re.finditer(
        r"^(configure_file|install_data)\(\n(.*?)^\)", _read(relpath), re.M | re.S
    ):
        lines = [match.group(1) + "("]
        lines += [line.strip() for line in match.group(2).splitlines() if line.strip()]
        names = [re.fullmatch(r"(?:output|rename): '([^']+)',", line) for line in lines[1:]]
        names = [name.group(1) for name in names if name]
        assert len(names) == 1, lines
        assert names[0] not in installs, names[0]
        installs[names[0]] = lines
    return installs


def test_bluevm_registration_tmpfiles():
    lines = _read("data/bluevm/bluevm.tmpfiles.conf").splitlines()
    assert lines[0].startswith("# blueVM:")
    assert lines[1:] == [
        "d /run/bluevm 0755 root root -",
        "d /run/bluevm/hugepages 0700 root root -",
    ]


def test_bluevm_registration_policy():
    # The static rules of section 9.1 for the installed policy. S9's policy
    # test adds that the exec.argv1 values equal SUBCOMMANDS, once every
    # subcommand is registered; until then they hold every registered one.
    text = _read("data/bluevm/org.bluevm.host.policy.in")
    assert text.splitlines()[:4] == POLICY_HEADER
    assert "allow_gui" not in text
    root = ET.fromstring(text.encode("utf-8"))
    assert root.tag == "policyconfig"
    assert [child.tag for child in root][0] == "vendor"
    actions = root.findall("action")
    assert [child.tag for child in root][1:] == ["action"] * len(actions)
    argv1 = []
    for action in actions:
        action_id = action.get("id")
        assert re.fullmatch(r"org\.bluevm\.host\.[a-z0-9.-]+", action_id), action_id
        tags = [child.tag for child in action]
        assert tags == ["description", "message", "defaults", "annotate", "annotate"], action_id
        assert action.findtext("description").strip(), action_id
        assert action.findtext("message").strip(), action_id
        # Authentication as an administrator, in an active session only
        assert [(item.tag, item.text) for item in action.find("defaults")] == [
            ("allow_any", "no"),
            ("allow_inactive", "no"),
            ("allow_active", "auth_admin"),
        ], action_id
        annotations = [(item.get("key"), item.text) for item in action.findall("annotate")]
        assert annotations[0] == (EXEC_PATH, "@BINDIR@/bluevm-host"), action_id
        assert annotations[1][0] == EXEC_ARGV1, action_id
        assert action_id == "org.bluevm.host." + annotations[1][1]
        argv1.append(annotations[1][1])
    assert len(argv1) == len(set(argv1))
    assert set(_registry("SUBCOMMANDS")) <= set(argv1)
    # Rules files could grant without authentication: none is shipped
    assert not _relpaths("data/bluevm/*.rules")
    assert not [line for line in _read("data/bluevm/meson.build").splitlines() if ".rules" in line]


def test_bluevm_registration_spec():
    lines = _read("virt-manager.spec.in").splitlines()
    # "%files common -f %{name}.lang"
    start = [line.split()[:2] for line in lines].index(["%files", "common"])
    end = start + 1
    while end < len(lines) and not lines[end].startswith(("%files", "%changelog")):
        end += 1
    section = lines[start:end]
    comments = [index for index, line in enumerate(section) if line.startswith("# blueVM:")]
    assert len(comments) == 1
    comment = comments[0]
    # rpm expands macros in comments too
    assert "%" not in section[comment]
    assert section[comment + 1 : comment + 4] == SPEC_LINES
    # Nowhere else
    for line in SPEC_LINES:
        assert lines.count(line) == 1


def test_bluevm_registration_spec_epoch():
    # Fedora ships a package of the same name with a higher release. Without the
    # epoch the next "dnf upgrade" replaces blueVM's with it.
    lines = _read("virt-manager.spec.in").splitlines()
    epoch = lines.index("Epoch: 1")
    assert [line for line in lines if line.startswith("Epoch:")] == ["Epoch: 1"]
    assert lines[epoch - 1].startswith("# blueVM:")
    assert "%" not in lines[epoch - 1]
    # rpm knows %{epoch} only after the tag
    assert epoch < lines.index("%global verrel %{epoch}:%{version}-%{release}")
    # A requirement without the epoch means epoch 0, which no blueVM package has
    own = [line for line in lines if line.startswith("Requires: virt-manager-common")]
    assert len(own) == 2
    assert set(own) == {"Requires: virt-manager-common = %{verrel}"}


######################
# Entry points       #
######################


def _prologue(relpath, marker):
    lines = _read(relpath).splitlines()
    assert lines.count(marker) == 1, relpath
    assert lines.count(PROLOGUE_END) == 1, relpath
    start = lines.index(marker)
    end = lines.index(PROLOGUE_END)
    assert start < end
    return lines, start, end


def test_bluevm_registration_entry_points():
    template, tstart, tend = _prologue("data/bluevm/bluevm-host.in", TEMPLATE_START)
    script, sstart, send = _prologue("bluevm-host", SCRIPT_START)
    assert template[0] == "#!@PYTHON@ -IB"
    assert script[0] == "#!/usr/bin/env python3"
    assert template[tstart + 1 : tend] == script[sstart + 1 : send]
    # After the prologue: the package path, the import, the call
    assert template[tend + 1 :] == [
        "",
        'sys.path.insert(0, "@PKGDIR@")',
        "",
        "from virtinst.bluevm import hostcli  # noqa: E402",
        "",
        "hostcli.runcli()",
    ]
    assert script[send + 1 :] == [
        "",
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))",
        "",
        "from virtinst.bluevm import hostcli  # noqa: E402",
        "",
        "hostcli.runcli()",
    ]
    # Before the prologue: only imports and, in the checkout script, the
    # re-exec as root with -IB
    reexec = [
        "if os.geteuid() == 0 and not (sys.flags.isolated and sys.flags.dont_write_bytecode):",
        '    os.execv(sys.executable, [sys.executable, "-IB", os.path.abspath(__file__), '
        "*sys.argv[1:]])",
    ]
    head = [line for line in script[1:sstart] if line and not line.lstrip().startswith("#")]
    assert head == ["import os", "import sys"] + reexec
    head = [line for line in template[1:tstart] if line and not line.lstrip().startswith("#")]
    assert head == ["import os", "import sys"]
    for relpath in ("bluevm-host", "data/bluevm/bluevm-host.in"):
        with open(os.path.join(TOPDIR, relpath), "rb") as f:
            data = f.read()
        assert b"\r" not in data, relpath
        assert data.endswith(b"\n"), relpath


def test_bluevm_registration_prologue_order():
    # The prologue runs before the package path is set and anything of
    # virtinst is imported
    for relpath in ("bluevm-host", "data/bluevm/bluevm-host.in"):
        body = _tree(relpath).body
        calls = [
            index
            for index, node in enumerate(body)
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "_bluevm_prologue"
        ]
        imports = [
            index
            for index, node in enumerate(body)
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("virtinst")
        ]
        assert len(calls) == 1, relpath
        assert len(imports) == 1, relpath
        assert calls[0] < imports[0], relpath


################
# Registries   #
################


def test_bluevm_registration_registries():
    subcommands = _registry("SUBCOMMANDS")
    providers = _registry("CHECK_PROVIDERS")
    assert isinstance(subcommands, dict)
    assert isinstance(providers, list)
    assert "check" in subcommands
    entries = list(subcommands.values()) + providers
    for module, function in entries:
        assert module.startswith("virtinst.bluevm."), module
        assert callable(getattr(importlib.import_module(module), function)), (module, function)
    # Each name is a plain lowercase command word
    for name in subcommands:
        assert re.fullmatch(r"[a-z][a-z-]*", name), name


##############
# AST scans  #
##############


def test_bluevm_registration_no_skips():
    files = _maintained(_test_files())
    assert "tests/test_bluevm_registration.py" in files
    assert "tests/bluevm_fakes.py" in files
    assert "tests/bluevm_propcheck.py" in files
    found = {relpath: _skip_uses(relpath) for relpath in files}
    assert not {relpath: uses for relpath, uses in found.items() if uses}


def _imports_isolation(relpath):
    """True when the module imports the autouse fixture at module level"""
    for node in _tree(relpath).body:
        if isinstance(node, ast.ImportFrom) and node.module == "tests.bluevm_fakes":
            if "bluevm_isolation" in [alias.name for alias in node.names]:
                return True
    return False


def test_bluevm_registration_isolation_fixture():
    # Every blueVM test module imports the autouse fixture, so
    # tests/conftest.py stays unchanged (section 12.1)
    modules = _maintained(_relpaths("tests/test_bluevm_*.py"))
    for name in ("detect", "gtkguard", "hostcli", "provisioning", "registration", "ui"):
        assert "tests/test_bluevm_%s.py" % name in modules
    assert not [relpath for relpath in modules if not _imports_isolation(relpath)]
    # The rule itself
    assert not _imports_isolation("tests/bluevm_propcheck.py")


def test_bluevm_registration_skip_scan():
    # The scan of test_bluevm_registration_no_skips itself finds each form
    sources = [
        "import pytest\npytest.skip('x')\n",
        "import pytest\n@pytest.mark.skip\ndef test_x():\n    pass\n",
        "import pytest\n@pytest.mark.skipif(True, reason='x')\ndef test_x():\n    pass\n",
        "import pytest\n@pytest.mark.xfail\ndef test_x():\n    pass\n",
        "import pytest\npytest.xfail('x')\n",
        "import pytest\nmod = pytest.importorskip('gi')\n",
        "import unittest\n@unittest.skip('x')\ndef test_x():\n    pass\n",
        "import unittest\ndef test_x():\n    raise unittest.SkipTest('x')\n",
        "def test_x(self):\n    self.skipTest('x')\n",
        "from pytest import skip\n",
        "from unittest import skipIf\n",
        "from unittest import SkipTest\n",
        "from unittest.case import SkipTest as Skipped\n",
        "from _pytest.outcomes import skip\n",
        "from unittest import *\ndef test_x():\n    raise SkipTest('x')\n",
    ]
    for source in sources:
        assert _skip_uses_in(ast.parse(source)), source
    # Names that only look alike are no skips
    for source in (
        "skip = 1\nskipped = skip\n",
        "def skip():\n    pass\n",
        "from os import path\n",
        "from mymodule import skip\n",
        "obj.skipped = True\n",
    ):
        assert not _skip_uses_in(ast.parse(source)), source


def test_bluevm_registration_import_rules():
    modules = _maintained(_relpaths("virtinst/bluevm/*.py"))
    gi_users = []
    for relpath in modules:
        for module, names in _imported_modules(relpath):
            assert not module.startswith("virtManager"), (relpath, module)
            assert module not in ("gi.repository.Gtk", "gi.repository.Gdk"), (relpath, module)
            if module == "gi.repository":
                assert not {"Gtk", "Gdk"} & set(names), (relpath, names)
            if module == "gi" or module.startswith("gi."):
                gi_users.append(relpath)
            if module == "virtinst":
                assert "virtManager" not in names
    # Only hostrun imports gi, for the logind inhibitor
    assert sorted(set(gi_users)) == ["virtinst/bluevm/hostrun.py"]


def test_bluevm_registration_import_resolution():
    # Relative imports are resolved against the package of the file
    found = _imported_modules("virtinst/bluevm/hostrun.py")
    assert ("virtinst.logger", ("log",)) in found
    assert ("virtinst.bluevm", ("hostfs",)) in found
    assert ("virtinst.bluevm.hostfs", ("HostFS",)) in found
    # Function-level imports count too
    assert ("virtinst", ("cli",)) in found
    assert ("gi.repository", ("Gio", "GLib")) in found
    assert ("os", ()) in found


def test_bluevm_registration_python39():
    files = _maintained(_bluevm_modules() + _test_files())
    files += ["bluevm-host", "data/bluevm/bluevm-host.in"]
    for relpath in files:
        _parse_floor(_read(relpath), relpath)


def test_bluevm_registration_python39_scan():
    # The parse of test_bluevm_registration_python39 itself refuses newer
    # grammar: match (3.10), except* (3.11), type aliases (3.12)
    assert PYTHON_FLOOR == (3, 9)
    for source in (
        "match x:\n    case 1:\n        pass\n",
        "try:\n    pass\nexcept* ValueError:\n    pass\n",
        "type Alias = int\n",
    ):
        with pytest.raises(SyntaxError):
            _parse_floor(source)
    # 3.8 grammar is fine
    _parse_floor("if (n := 1):\n    pass\n")


def test_bluevm_registration_known_unmaintained():
    # Pending an owner decision (docs/PROGRESS.md, "Butuh keputusan
    # pemilik"): listed in meson like every module, skipped by the other scans
    assert KNOWN_UNMAINTAINED == {"virtinst/bluevm/artifacts.py"}
    for relpath in KNOWN_UNMAINTAINED:
        assert os.path.isfile(os.path.join(TOPDIR, relpath)), relpath
        assert relpath in _bluevm_modules()
        assert relpath not in _maintained(_bluevm_modules())
    assert bluevm_propcheck.skipped_modules() == {"artifacts"}


#############
# propcheck #
#############


class _Reporter:
    def __init__(self):
        self.lines = []

    def write_line(self, line):
        self.lines.append(line)


def _session(reporter, exitstatus=0):
    plugins = {"terminalreporter": reporter} if reporter is not None else {}
    manager = types.SimpleNamespace(get_plugin=plugins.get)
    return types.SimpleNamespace(
        config=types.SimpleNamespace(pluginmanager=manager), exitstatus=exitstatus
    )


def test_bluevm_registration_propcheck_report():
    first, second = object(), object()
    declared = [("mod.A.first", first), ("mod.B.second", second)]
    lines, failed = bluevm_propcheck.report(declared, [first, second], [first, second])
    assert lines == [
        "bluevm propcheck: 2 declared, 0 untracked, 0 unseen",
        "  seen   mod.A.first",
        "  seen   mod.B.second",
    ]
    assert not failed
    lines, failed = bluevm_propcheck.report(declared, [first, second], [first])
    assert lines == [
        "bluevm propcheck: 2 declared, 0 untracked, 1 unseen",
        "  seen   mod.A.first",
        "  UNSEEN mod.B.second",
    ]
    assert failed
    lines, failed = bluevm_propcheck.report(declared, [first], [first, second])
    assert lines[0] == "bluevm propcheck: 2 declared, 1 untracked, 0 unseen"
    assert failed
    lines, failed = bluevm_propcheck.report([], [], [])
    assert lines == ["bluevm propcheck: 0 declared, 0 untracked, 0 unseen"]
    assert not failed


def test_bluevm_registration_propcheck_session(capsys):
    prop = object()
    declared = [("mod.A.prop", prop)]
    # A missing property turns a passing session into a failing one
    reporter = _Reporter()
    session = _session(reporter)
    assert bluevm_propcheck.finish_session(session, declared, [prop], [])
    assert session.exitstatus == 1
    assert reporter.lines == [
        "bluevm propcheck: 1 declared, 0 untracked, 1 unseen",
        "  UNSEEN mod.A.prop",
    ]
    # A failing session keeps its status
    session = _session(_Reporter(), exitstatus=2)
    assert bluevm_propcheck.finish_session(session, declared, [prop], [])
    assert session.exitstatus == 2
    # Complete: nothing changes
    session = _session(_Reporter())
    assert not bluevm_propcheck.finish_session(session, declared, [prop], [prop])
    assert session.exitstatus == 0
    # Without a terminal reporter the lines are printed
    session = _session(None)
    assert not bluevm_propcheck.finish_session(session, declared, [prop], [prop])
    assert (
        capsys.readouterr().out
        == "bluevm propcheck: 1 declared, 0 untracked, 0 unseen\n  seen   mod.A.prop\n"
    )


def test_bluevm_registration_propcheck_hook(monkeypatch):
    # The pytest hook reports the blueVM properties against the properties
    # that xmlbuilder tracked and saw during the session
    from virtinst import xmlbuilder

    calls = []
    declared = [("mod.A.prop", object())]
    monkeypatch.setattr(bluevm_propcheck, "declared_properties", lambda: declared)
    monkeypatch.setattr(bluevm_propcheck, "finish_session", lambda *args: calls.append(args))
    session = _session(_Reporter())
    bluevm_propcheck.pytest_sessionfinish(session)
    # pylint: disable=protected-access
    assert calls == [(session, declared, xmlbuilder._allprops, xmlbuilder._seenprops)]
    assert calls[0][2] is xmlbuilder._allprops
    assert calls[0][3] is xmlbuilder._seenprops


def test_bluevm_registration_propcheck_declared(monkeypatch):
    # The properties of classes defined in virtinst.bluevm modules, without
    # the KNOWN_UNMAINTAINED ones and without importing any real module
    from virtinst import xmlbuilder

    class Prop:
        pass

    monkeypatch.setattr(xmlbuilder, "XMLProperty", Prop)
    modname = "virtinst.bluevm.fakemod"
    module = types.ModuleType(modname)

    class Defined:
        first = Prop()
        second = Prop()
        other = 1

    class Imported:
        prop = Prop()

    Defined.__module__ = modname
    Defined.__qualname__ = "Defined"
    module.Defined = Defined
    module.Imported = Imported
    imported = []

    def import_module(name):
        imported.append(name)
        return module

    modules = [types.SimpleNamespace(name=name) for name in ("fakemod", "artifacts")]
    monkeypatch.setattr(pkgutil, "iter_modules", lambda _path: modules)
    monkeypatch.setattr(importlib, "import_module", import_module)
    declared = bluevm_propcheck.declared_properties()
    assert imported == ["virtinst.bluevm.fakemod"]
    assert [name for name, _prop in declared] == [
        "virtinst.bluevm.fakemod.Defined.first",
        "virtinst.bluevm.fakemod.Defined.second",
    ]
    assert declared[0][1] is Defined.first
