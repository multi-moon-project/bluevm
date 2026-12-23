# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Guards of the blueVM GTK tests that need no GTK, so they run in upstream CI
too (FASE3-WIZARD 6.7):

- the conftest rule that names the blueVM GTK test files: without the GTK 3
  typelibs tests/conftest.py collects no test from them, without a skip;
- the import ban (T-01): no virtManager/bluevm module imports at module
  level a virt-manager module that needs a display on import, such as
  virtManager.vmwindow, which aborts the process without one (SIGABRT). The
  modules are read with ast, never imported. The guard sees import
  statements and calls of importlib.import_module() and __import__() (also
  under another name that the module binds to them) with a constant module
  name, by position or by keyword, also in the functions, lambdas and
  constructors of the module that run on import because the module calls
  them by name, applies them as decorators or makes a class with them as
  metaclass. An import by any other route, such as a call through an
  attribute (self.load(), module.load()), a function passed as a value
  (map(), a callback), an inherited constructor or __init_subclass__(), or
  a computed module name, is left to the no-display test of
  tests/test_bluevm_ui.py (test_bluevm_ui_no_display_imports), which
  imports every module;
- module-attribute calls (FASE3-WIZARD 5.2 rule 2): no virtManager/bluevm
  module imports a function of the worker guard's registry by name, so
  that the recorders of a test replace every call. check_workers() of
  tests/bluevm_gtkstub.py checks the same at runtime.
"""

# The tests run the private helpers of the blueVM block of tests/conftest.py
# pylint: disable=protected-access
# An empty list is compared with [] on purpose: "not x" also passes for None.
# pylint: disable=use-implicit-booleaness-not-comparison

import ast
import glob
import importlib.util
import inspect
import os
import pathlib
import sys
import types

import pytest

from tests import conftest
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

# The modules that no virtManager/bluevm module imports at module level
# (FASE3-WIZARD 5.2 rule 1), with their submodules
_BANNED_MODULES = (
    "virtManager.addhardware",
    "virtManager.createvm",
    "virtManager.details",
    "virtManager.host",
    "virtManager.lib.graphwidgets",
    "virtManager.manager",
    "virtManager.systray",
    "virtManager.vmmenu",
    "virtManager.vmwindow",
)
_PACKAGE = "virtManager.bluevm"
_PACKAGE_DIR = os.path.join(utils.TOPDIR, "virtManager", "bluevm")
# The worker guard's registry of pure functions (WORKER_FUNCTIONS) is in
# this file, which imports GTK: it is read with ast
_GTKSTUB = os.path.join(utils.TOPDIR, "tests", "bluevm_gtkstub.py")
# The arguments of the collection hook of tests/conftest.py: module_path=,
# passed on as path=, from pytest 7 on; path=, passed on as fspath=, before
_PYTEST_7 = getattr(pytest, "version_tuple", (0,)) >= (7,)


def _resolve(node, package):
    """
    The modules that the ImportFrom ``node`` of a module of the package
    ``package`` imports: the module it names, and for each name the
    submodule of that name, which "from X import Y" imports when Y is one
    """
    if node.level:
        parts = package.split(".")
        if node.level > len(parts):
            raise ValueError("Relative import beyond the top package: %s" % ast.unparse(node))
        base = ".".join(parts[: len(parts) - node.level + 1])
        module = base + "." + node.module if node.module else base
    else:
        module = node.module
    return [module] + [module + "." + alias.name for alias in node.names if alias.name != "*"]


def _argument(node, index, keyword):
    """
    The argument of the call ``node`` at the position ``index`` or with the
    name ``keyword``, as an AST node, or None
    """
    if len(node.args) > index:
        return node.args[index]
    for item in node.keywords:
        if item.arg == keyword:
            return item.value
    return None


def _constant(node, kind):
    """The value of the AST node ``node`` if it is a constant of the type ``kind``, else None"""
    if isinstance(node, ast.Constant) and isinstance(node.value, kind):
        return node.value
    return None


# The import functions, by the name that calls them
_IMPORTERS = {"import_module": "import_module", "__import__": "__import__"}


def _importers(tree):
    """
    The names that call an import function in the module ``tree`` (an AST),
    mapped to the function: its own names, and the names that the module
    binds to one anywhere, "from importlib import import_module as load" or
    "load = importlib.import_module"
    """
    importers = dict(_IMPORTERS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib" and not node.level:
            for alias in node.names:
                if alias.name in _IMPORTERS:
                    importers[alias.asname or alias.name] = alias.name
        values, targets = None, []
        if isinstance(node, ast.Assign):
            values, targets = node.value, node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            values, targets = node.value, [node.target]
        if isinstance(values, ast.Name):
            function = importers.get(values.id)
        elif isinstance(values, ast.Attribute):
            function = _IMPORTERS.get(values.attr)
        else:
            function = None
        if function is not None:
            for target in targets:
                if isinstance(target, ast.Name):
                    importers[target.id] = function
    return importers


def _call_import(node, package, importers=None):
    """
    The modules that the call ``node`` of a module of the package
    ``package`` may import when it is importlib.import_module() or
    __import__() (by a name of ``importers``, from _importers()) with a
    constant module name, by position or as name=, else None. A relative
    name of import_module() is resolved against its package argument, a
    constant or __package__; __import__() with a level is resolved against
    ``package``, and it also imports the submodules of its fromlist, like
    "from X import Y".
    """
    func = node.func
    if isinstance(func, ast.Name):
        name = (importers or _IMPORTERS).get(func.id)
    elif isinstance(func, ast.Attribute):
        name = _IMPORTERS.get(func.attr)
    else:
        return None
    if name is None:
        return None
    module = _constant(_argument(node, 0, "name"), str)
    if module is None:
        return None
    submodules = []
    if name == "import_module":
        anchor = _argument(node, 1, "package")
        if isinstance(anchor, ast.Name) and anchor.id == "__package__":
            anchor = package
        else:
            anchor = _constant(anchor, str)
    else:
        module = "." * (_constant(_argument(node, 4, "level"), int) or 0) + module
        anchor = package
        fromlist = _argument(node, 3, "fromlist")
        if isinstance(fromlist, (ast.List, ast.Tuple)):
            submodules = [_constant(item, str) for item in fromlist.elts]
    if module.startswith("."):
        if not anchor:
            return None
        try:
            module = importlib.util.resolve_name(module, anchor)
        except ImportError as e:
            raise ValueError(
                "Relative import beyond the top package: %s" % ast.unparse(node)
            ) from e
    return [module] + [module + "." + sub for sub in submodules if sub and sub != "*"]


def _imports_of(node, package, importers=None):
    """
    The import that the AST node ``node`` of a module of the package
    ``package`` makes, as a list of the modules that it may import, or []
    (``importers``: the names of the import functions, from _importers())
    """
    if isinstance(node, ast.Import):
        return [[alias.name] for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return [_resolve(node, package)]
    if isinstance(node, ast.Call):
        modules = _call_import(node, package, importers)
        if modules is not None:
            return [modules]
    return []


def _module_level_imports(source, package):
    """
    The imports that the Python source ``source`` of a module of the
    package ``package`` makes while it is imported, with relative imports
    resolved, as [(line, [the modules that it may import])]: the import
    statements and import calls outside function and lambda bodies, also
    in the decorators and the defaults of functions and lambdas, and those
    in the code that the module runs on import, transitively: a function,
    named lambda or class of the module that it calls by name, applies as
    a decorator or makes a class with as metaclass (for a class, its
    __init__ and __new__), and a lambda that it calls or applies as a
    decorator. A name defined more than once runs each definition. An
    import in such code is reported on the line of the module-level code
    that runs it.
    """
    tree = ast.parse(source)
    importers = _importers(tree)
    found = []
    # The functions, classes and lambdas that the module defines by name,
    # outside function and class bodies
    defined = {}
    ran = set()

    def define(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.setdefault(child.name, []).append(child)
                continue
            if isinstance(child, ast.Assign):
                targets = child.targets
            elif isinstance(child, (ast.AnnAssign, ast.NamedExpr)):
                targets = [child.target]
            else:
                targets = []
            if isinstance(getattr(child, "value", None), ast.Lambda):
                for target in targets:
                    if isinstance(target, ast.Name):
                        defined.setdefault(target.id, []).append(child.value)
            define(child)

    def run(code, line):
        # The body of the function, lambda or class ``code`` runs on import
        if id(code) in ran:
            return
        ran.add(id(code))
        if isinstance(code, ast.Lambda):
            visit(code.body, line)
        elif isinstance(code, ast.FunctionDef):
            for statement in code.body:
                visit(statement, line)
        elif isinstance(code, ast.ClassDef):
            for statement in code.body:
                if isinstance(statement, ast.FunctionDef) and statement.name in (
                    "__init__",
                    "__new__",
                ):
                    run(statement, line)

    def call(func, line):
        # What a call of the expression ``func`` runs, as far as the module tells
        if isinstance(func, ast.Lambda):
            run(func, line)
        elif isinstance(func, ast.NamedExpr):
            call(func.value, line)
        elif isinstance(func, ast.Name):
            for code in defined.get(func.id, []):
                run(code, line)

    def visit(node, line=None):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # The decorators and the defaults run on import, the body does not
            if not isinstance(node, ast.Lambda):
                for decorator in node.decorator_list:
                    visit(decorator, line)
                    call(decorator, line or decorator.lineno)
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                visit(default, line)
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                call(decorator, line or decorator.lineno)
            for keyword in node.keywords:
                if keyword.arg == "metaclass":
                    call(keyword.value, line or node.lineno)
        elif isinstance(node, ast.Call):
            call(node.func, line or node.lineno)
        found.extend(
            (line or node.lineno, modules) for modules in _imports_of(node, package, importers)
        )
        for child in ast.iter_child_nodes(node):
            visit(child, line)

    define(tree)
    visit(tree)
    return found


def _all_imports(source, package):
    """Every import of ``source``, also inside functions, like _module_level_imports()"""
    tree = ast.parse(source)
    importers = _importers(tree)
    return [
        (node.lineno, modules)
        for node in ast.walk(tree)
        for modules in _imports_of(node, package, importers)
    ]


def _is_banned(module):
    return any(module == banned or module.startswith(banned + ".") for banned in _BANNED_MODULES)


def _banned(imports):
    """The imports of ``imports`` that may import a banned module: [(line, banned module)]"""
    found = []
    for line, modules in imports:
        banned = [module for module in modules if _is_banned(module)]
        if banned:
            found.append((line, banned[0]))
    return found


def _banned_imports(source, package=_PACKAGE):
    """The banned modules that ``source`` imports at module level: [(line, module)]"""
    return _banned(_module_level_imports(source, package))


def _banned_outside_functions(source, package=_PACKAGE):
    """
    The imports of banned modules in ``source`` that are not in the body of
    a function or lambda, found without _module_level_imports(): a sorted
    list of (line, module)
    """
    tree = ast.parse(source)
    importers = _importers(tree)
    inside = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for statement in node.body if isinstance(node.body, list) else [node.body]:
                inside.update(id(child) for child in ast.walk(statement))
    return sorted(
        _banned(
            (node.lineno, modules)
            for node in ast.walk(tree)
            if id(node) not in inside
            for modules in _imports_of(node, package, importers)
        )
    )


def _worker_functions():
    """
    The worker guard's registry, WORKER_FUNCTIONS of tests/bluevm_gtkstub.py
    ({module: names}), read with ast because that module imports GTK
    """
    with open(_GTKSTUB, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        targets = [ast.unparse(target) for target in getattr(node, "targets", [])]
        if isinstance(node, ast.Assign) and targets == ["WORKER_FUNCTIONS"]:
            return ast.literal_eval(node.value)
    raise AssertionError("No WORKER_FUNCTIONS in %s" % _GTKSTUB)


def _by_name_imports(source, workers):
    """
    The imports in the Python source ``source``, anywhere in it, that bind
    a function of the registry ``workers`` ({module: names}, like
    WORKER_FUNCTIONS) by name instead of reaching it as an attribute of its
    module: "from module import name", also with "as" or "*", and "from
    package import name" for the package of the module. A sorted list of
    (line, "module.name").
    """
    found = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            for module, names in workers.items():
                package = module.rsplit(".", 1)[0]
                if node.module == module and (alias.name == "*" or alias.name in names):
                    found.add((node.lineno, "%s.%s" % (module, alias.name)))
                elif node.module == package and alias.name in names:
                    found.add((node.lineno, "%s.%s" % (package, alias.name)))
    return sorted(found)


#######################
# The conftest rule   #
#######################


def test_bluevm_gtkguard_conftest_rule():
    """
    _is_bluevm_gtk_test() names the blueVM GTK test files: test_bluevm_ui.py
    and test_bluevm_*_ui.py, and no other test file
    """
    for name in ("test_bluevm_ui.py", "test_bluevm_wizard_ui.py", "test_bluevm_setup_ui.py"):
        assert conftest._is_bluevm_gtk_test(name), name
    for name in (
        "test_bluevm_wizard.py",
        "test_bluevm_provisioning.py",
        "test_bluevm_gtkguard.py",
        "test_bluevm_ui_extra.py",
        "test_bluevm_gui.py",
        "test_ui.py",
        "test_bluevm_ui.pyc",
        "bluevm_gtkstub.py",
        "conftest.py",
    ):
        assert not conftest._is_bluevm_gtk_test(name), name


def _imports_gtk(path):
    """Whether the test file ``path`` imports GTK, virtManager or the GTK stand-ins"""
    with open(path, encoding="utf-8") as f:
        source = f.read()
    for _line, modules in _module_level_imports(source, "tests"):
        for module in modules:
            if module.split(".")[0] in ("gi", "virtManager") or module == "tests.bluevm_gtkstub":
                return True
    return False


def test_bluevm_gtkguard_gtk_test_files():
    """
    Each blueVM test file that imports GTK, virtManager or the GTK
    stand-ins has a name of the conftest rule, so that tests/conftest.py
    leaves it uncollected without GTK; the other blueVM test files run
    everywhere
    """
    paths = sorted(glob.glob(os.path.join(utils.TOPDIR, "tests", "test_bluevm_*.py")))
    names = [os.path.basename(path) for path in paths]
    assert "test_bluevm_ui.py" in names
    assert "test_bluevm_gtkguard.py" in names
    for path in paths:
        name = os.path.basename(path)
        if _imports_gtk(path):
            assert conftest._is_bluevm_gtk_test(name), name
    assert _imports_gtk(os.path.join(utils.TOPDIR, "tests", "test_bluevm_ui.py"))
    assert not _imports_gtk(__file__)


class _FakeGi(types.ModuleType):
    """Stand-in for the gi module: require_version() fails for ``missing``"""

    def __init__(self, missing):
        types.ModuleType.__init__(self, "gi")
        self.missing = missing
        self.required = []

    def require_version(self, namespace, version):
        self.required.append((namespace, version))
        if namespace in self.missing:
            raise ValueError("Namespace %s not available" % namespace)


class _Reporter:
    def __init__(self):
        self.lines = []

    def write_line(self, line):
        self.lines.append(line)


def _from_parent(made):
    """
    Stand-in for _BlueVMWithoutGtk.from_parent(), which the collection hook
    gives the path as path= from pytest 7 on and as fspath= before: the
    nodes that it makes go to ``made``
    """

    def from_parent(parent, **kwargs):
        path = kwargs.get("path") or kwargs.get("fspath")
        node = types.SimpleNamespace(
            nodeid="tests/%s" % os.path.basename(os.fspath(path)), parent=parent, kwargs=kwargs
        )
        made.append(node)
        return node

    return from_parent


def _makemodule(hook, path, parent):
    """Call the collection hook ``hook`` like its pytest does, by the names of its parameters"""
    if "module_path" in inspect.signature(hook).parameters:
        return hook(module_path=path, parent=parent)
    return hook(path=path, parent=parent)


class _LegacyPath:
    """Stand-in for the py.path.local that pytest < 7 gives the hooks: no pathlib API"""

    def __init__(self, path):
        self.strpath = path

    def __fspath__(self):
        return self.strpath


def _version_split(version_tuple):
    """
    The collection hook that the version split of the blueVM block of
    tests/conftest.py defines under a pytest with the version_tuple
    ``version_tuple``, or without one (None, as before pytest 7), run on a
    copy of the globals of tests/conftest.py
    """
    with open(conftest.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    splits = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and any(
            isinstance(child, ast.FunctionDef) and child.name == "pytest_pycollect_makemodule"
            for child in node.body + node.orelse
        )
    ]
    assert len(splits) == 1
    fake_pytest = types.ModuleType("pytest")
    if version_tuple is not None:
        fake_pytest.version_tuple = version_tuple
    namespace = dict(vars(conftest), pytest=fake_pytest)
    code = compile(ast.Module(body=splits, type_ignores=[]), conftest.__file__, "exec")
    exec(code, namespace)  # pylint: disable=exec-used
    return namespace["pytest_pycollect_makemodule"]


def test_bluevm_gtkguard_collection(monkeypatch):
    """
    Without the GTK 3 typelibs, each blueVM GTK test file is collected as a
    file without tests, and the terminal summary says why, one line per
    file. With them, and for every other file, pytest collects as usual.
    """
    made = []
    monkeypatch.setattr(conftest._BlueVMWithoutGtk, "from_parent", _from_parent(made))
    monkeypatch.setattr(conftest, "_bluevm_not_collected", {})
    parent = object()
    # The hook of the pytest that runs the tests: called with module_path=
    # from pytest 7 on and with path= before, it passes the path on as
    # path= or as fspath=
    hook = conftest.pytest_pycollect_makemodule
    assert list(inspect.signature(hook).parameters) == (
        ["module_path", "parent"] if _PYTEST_7 else ["path", "parent"]
    )
    keyword = "path" if _PYTEST_7 else "fspath"

    # Without Gtk
    fake_gi = _FakeGi(missing={"Gtk"})
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    for name in ("test_bluevm_wizard.py", "test_bluevm_gtkguard.py", "test_cli.py"):
        path = pathlib.Path(utils.TOPDIR, "tests", name)
        assert _makemodule(hook, path, parent) is None
    assert fake_gi.required == []
    for name in ("test_bluevm_ui.py", "test_bluevm_wizard_ui.py"):
        path = pathlib.Path(utils.TOPDIR, "tests", name)
        node = _makemodule(hook, path, parent)
        assert node is made[-1]
        assert (node.parent, node.kwargs) == (parent, {keyword: path})
    assert conftest._bluevm_not_collected == {
        "tests/test_bluevm_ui.py": "Namespace Gtk not available",
        "tests/test_bluevm_wizard_ui.py": "Namespace Gtk not available",
    }
    assert conftest._BlueVMWithoutGtk.collect(None) == []
    reporter = _Reporter()
    conftest.pytest_terminal_summary(reporter)
    assert reporter.lines == [
        "blueVM: the tests of tests/test_bluevm_ui.py were not collected because GTK 3 "
        "is missing: Namespace Gtk not available",
        "blueVM: the tests of tests/test_bluevm_wizard_ui.py were not collected because "
        "GTK 3 is missing: Namespace Gtk not available",
    ]
    # Without Gdk
    monkeypatch.setitem(sys.modules, "gi", _FakeGi(missing={"Gdk"}))
    path = pathlib.Path(utils.TOPDIR, "tests", "test_bluevm_setup_ui.py")
    assert _makemodule(hook, path, parent) is made[-1]
    assert len(conftest._bluevm_not_collected) == 3

    # With GTK 3, without opening a display: no import of Gtk
    fake_gi = _FakeGi(missing=set())
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    count = len(made)
    path = pathlib.Path(utils.TOPDIR, "tests", "test_bluevm_setup_ui.py")
    assert _makemodule(hook, path, parent) is None
    assert ("Gtk", "3.0") in fake_gi.required
    assert ("Gdk", "3.0") in fake_gi.required
    assert len(made) == count
    reporter = _Reporter()
    monkeypatch.setattr(conftest, "_bluevm_not_collected", {})
    conftest.pytest_terminal_summary(reporter)
    assert reporter.lines == []


def test_bluevm_gtkguard_collection_before_pytest7(monkeypatch):
    """
    Both branches of the version split of the collection hook, whatever
    pytest runs the tests: from pytest 7 on pytest calls the hook with
    module_path=, which it passes on as path=; before, with path=, a
    py.path.local, which it passes on as fspath=
    """
    for version, parameters in (
        (None, ["path", "parent"]),
        ((6, 2, 5), ["path", "parent"]),
        ((7, 0, 0), ["module_path", "parent"]),
        ((8, 3, 4), ["module_path", "parent"]),
    ):
        assert list(inspect.signature(_version_split(version)).parameters) == parameters, version

    # The branch before pytest 7, called like pytest 6 calls it
    made = []
    monkeypatch.setattr(conftest._BlueVMWithoutGtk, "from_parent", _from_parent(made))
    monkeypatch.setattr(conftest, "_bluevm_not_collected", {})
    parent = object()
    hook = _version_split(None)
    monkeypatch.setitem(sys.modules, "gi", _FakeGi(missing={"Gtk"}))
    for name in ("test_bluevm_wizard.py", "test_cli.py"):
        path = _LegacyPath(os.path.join(utils.TOPDIR, "tests", name))
        assert hook(path=path, parent=parent) is None
    path = _LegacyPath(os.path.join(utils.TOPDIR, "tests", "test_bluevm_wizard_ui.py"))
    node = hook(path=path, parent=parent)
    assert node is made[-1]
    assert (node.parent, node.kwargs) == (parent, {"fspath": path})
    assert conftest._bluevm_not_collected == {
        "tests/test_bluevm_wizard_ui.py": "Namespace Gtk not available"
    }
    # With GTK 3
    monkeypatch.setitem(sys.modules, "gi", _FakeGi(missing=set()))
    assert hook(path=path, parent=parent) is None
    assert len(made) == 1


######################
# The import ban     #
######################


def test_bluevm_gtkguard_import_parser():
    """
    The import guard finds module-level imports of every form, with
    relative imports resolved, also in decorators, defaults and the code
    that runs on import, and leaves the imports alone that run only when a
    function runs
    """
    for source, expected in (
        ("import virtManager.vmwindow\n", "virtManager.vmwindow"),
        ("import virtManager.vmwindow as w\n", "virtManager.vmwindow"),
        ("from virtManager.vmwindow import vmmVMWindow\n", "virtManager.vmwindow"),
        ("from virtManager import vmwindow\n", "virtManager.vmwindow"),
        ("from ..vmwindow import vmmVMWindow\n", "virtManager.vmwindow"),
        ("from .. import createvm\n", "virtManager.createvm"),
        ("from ..createvm import vmmCreateVM\n", "virtManager.createvm"),
        ("from ..manager import vmmManager\n", "virtManager.manager"),
        ("from ..host import vmmHost\n", "virtManager.host"),
        ("from ..systray import vmmSystray\n", "virtManager.systray"),
        ("from ..vmmenu import VMActionMenu\n", "virtManager.vmmenu"),
        ("from ..addhardware import vmmAddHardware\n", "virtManager.addhardware"),
        ("from ..details import details\n", "virtManager.details"),
        ("from ..details.details import vmmDetails\n", "virtManager.details.details"),
        ("import virtManager.details.snapshots\n", "virtManager.details.snapshots"),
        ("from ..lib import graphwidgets\n", "virtManager.lib.graphwidgets"),
        ("from ..lib.graphwidgets import CellRendererSparkline\n", "virtManager.lib.graphwidgets"),
        ("import os, virtManager.manager\n", "virtManager.manager"),
        ("if True:\n    from ..vmwindow import vmmVMWindow\n", "virtManager.vmwindow"),
        (
            "try:\n    from ..vmwindow import vmmVMWindow\nexcept ImportError:\n    pass\n",
            "virtManager.vmwindow",
        ),
        ("class A:\n    from ..vmwindow import vmmVMWindow\n", "virtManager.vmwindow"),
        (
            "import importlib\nW = importlib.import_module('virtManager.vmwindow')\n",
            "virtManager.vmwindow",
        ),
        ("W = __import__('virtManager.createvm')\n", "virtManager.createvm"),
        ("def f(w=__import__('virtManager.manager')):\n    return w\n", "virtManager.manager"),
        # The decorators and the defaults run on import
        ("@__import__('virtManager.vmwindow').x\ndef f():\n    pass\n", "virtManager.vmwindow"),
        (
            "@__import__('virtManager.vmwindow').x\nasync def f():\n    pass\n",
            "virtManager.vmwindow",
        ),
        ("@__import__('virtManager.vmwindow').x\nclass A:\n    pass\n", "virtManager.vmwindow"),
        ("def f(*, w=__import__('virtManager.manager')):\n    return w\n", "virtManager.manager"),
        (
            "async def f(*, w=__import__('virtManager.manager')):\n    return w\n",
            "virtManager.manager",
        ),
        ("def f(w=__import__('virtManager.manager'), /):\n    return w\n", "virtManager.manager"),
        ("F = lambda w=__import__('virtManager.createvm'): w\n", "virtManager.createvm"),
        ("F = lambda *, w=__import__('virtManager.createvm'): w\n", "virtManager.createvm"),
        # So does the code of the module that it calls or applies as a
        # decorator on import, transitively
        (
            "def load():\n"
            "    from ..vmwindow import vmmVMWindow\n"
            "    return vmmVMWindow\n"
            "\n\n"
            "W = load()\n",
            "virtManager.vmwindow",
        ),
        (
            "def load():\n"
            "    return _load()\n"
            "\n\n"
            "def _load():\n"
            "    import virtManager.manager\n"
            "\n\n"
            "load()\n",
            "virtManager.manager",
        ),
        (
            "def load():\n    load()\n    import virtManager.manager\n\n\nload()\nload()\n",
            "virtManager.manager",
        ),
        (
            "class A:\n    def __init__(self):\n        import virtManager.createvm\n\n\nA()\n",
            "virtManager.createvm",
        ),
        (
            "class A:\n    def __new__(cls):\n        import virtManager.createvm\n\n\nA()\n",
            "virtManager.createvm",
        ),
        ("W = (lambda: __import__('virtManager.vmwindow'))()\n", "virtManager.vmwindow"),
        ("load = lambda: __import__('virtManager.vmwindow')\nW = load()\n", "virtManager.vmwindow"),
        (
            "def deco(f):\n"
            "    import virtManager.vmwindow\n"
            "    return f\n"
            "\n\n"
            "@deco\n"
            "def f():\n"
            "    pass\n",
            "virtManager.vmwindow",
        ),
        (
            "def deco(c):\n"
            "    import virtManager.vmwindow\n"
            "    return c\n"
            "\n\n"
            "@deco\n"
            "class A:\n"
            "    pass\n",
            "virtManager.vmwindow",
        ),
        (
            "@(lambda f: (__import__('virtManager.createvm'), f)[1])\ndef f():\n    pass\n",
            "virtManager.createvm",
        ),
        (
            "def deco(name):\n"
            "    import virtManager.host\n"
            "    return print\n"
            "\n\n"
            "@deco('x')\n"
            "def f():\n"
            "    pass\n",
            "virtManager.host",
        ),
        (
            "def load():\n    import virtManager.manager\n\n\ndef f(w=load()):\n    return w\n",
            "virtManager.manager",
        ),
        (
            "def load():\n    import virtManager.manager\n\n\nclass A:\n    W = load()\n",
            "virtManager.manager",
        ),
        # ... also when the module defines it in a compound statement
        (
            "if True:\n    def load():\n        import virtManager.systray\nload()\n",
            "virtManager.systray",
        ),
        (
            "if False:\n"
            "    pass\n"
            "else:\n"
            "    def load():\n"
            "        import virtManager.systray\n"
            "load()\n",
            "virtManager.systray",
        ),
        (
            "try:\n"
            "    pass\n"
            "except ImportError:\n"
            "    load = lambda: __import__('virtManager.systray')\n"
            "load()\n",
            "virtManager.systray",
        ),
        (
            "try:\n"
            "    pass\n"
            "finally:\n"
            "    def load():\n"
            "        import virtManager.systray\n"
            "load()\n",
            "virtManager.systray",
        ),
        # import_module() with a relative name and its package, and
        # __import__() with a level or a fromlist
        (
            "import importlib\nW = importlib.import_module('..vmwindow', 'virtManager.bluevm')\n",
            "virtManager.vmwindow",
        ),
        (
            "import importlib\nW = importlib.import_module('..createvm', package=__package__)\n",
            "virtManager.createvm",
        ),
        (
            "from importlib import import_module\nW = import_module('..manager', __package__)\n",
            "virtManager.manager",
        ),
        ("W = __import__('virtManager', fromlist=['vmwindow'])\n", "virtManager.vmwindow"),
        ("W = __import__('vmwindow', globals(), None, [], 2)\n", "virtManager.vmwindow"),
        (
            "W = __import__('', globals(), level=2, fromlist=('createvm',))\n",
            "virtManager.createvm",
        ),
        # The module name as name=, and the import functions under a name
        # that the module binds to them
        (
            "import importlib\nW = importlib.import_module(name='virtManager.vmwindow')\n",
            "virtManager.vmwindow",
        ),
        ("W = __import__(name='virtManager.createvm')\n", "virtManager.createvm"),
        (
            "from importlib import import_module as load\nW = load('virtManager.manager')\n",
            "virtManager.manager",
        ),
        (
            "import importlib\nload = importlib.import_module\nW = load('..host', __package__)\n",
            "virtManager.host",
        ),
        ("load = __import__\nW = load('virtManager.systray')\n", "virtManager.systray"),
        ("load: object = __import__\nW = load('virtManager.systray')\n", "virtManager.systray"),
        # Named lambdas of annotated assignments and assignment expressions
        (
            "load: object = lambda: __import__('virtManager.vmwindow')\nW = load()\n",
            "virtManager.vmwindow",
        ),
        ("W = (load := lambda: __import__('virtManager.vmwindow'))()\n", "virtManager.vmwindow"),
        (
            "if (load := lambda: __import__('virtManager.vmwindow')):\n    W = load()\n",
            "virtManager.vmwindow",
        ),
        # A metaclass of the module runs when the class is made
        (
            "class Meta(type):\n"
            "    def __new__(mcs, name, bases, ns):\n"
            "        import virtManager.createvm\n"
            "        return super().__new__(mcs, name, bases, ns)\n"
            "\n\n"
            "class A(metaclass=Meta):\n"
            "    pass\n",
            "virtManager.createvm",
        ),
        (
            "def meta(name, bases, ns):\n"
            "    import virtManager.manager\n"
            "    return type(name, bases, ns)\n"
            "\n\n"
            "class A(metaclass=meta):\n"
            "    pass\n",
            "virtManager.manager",
        ),
        # Each definition of a name runs, also one that a later one replaces
        (
            "try:\n"
            "    def load():\n"
            "        import virtManager.vmwindow\n"
            "except ImportError:\n"
            "    def load():\n"
            "        return None\n"
            "W = load()\n",
            "virtManager.vmwindow",
        ),
    ):
        banned = _banned_imports(source)
        assert [module for _line, module in banned] == [expected], source
    # The line of the import, or of the module-level code that runs it
    assert _banned_imports("import os\n\nfrom ..vmwindow import vmmVMWindow\n") == [
        (3, "virtManager.vmwindow")
    ]
    assert _banned_imports("def load():\n    import virtManager.manager\n\n\nW = load()\n") == [
        (5, "virtManager.manager")
    ]
    source = (
        "def load():\n"
        "    return _load()\n"
        "\n\n"
        "def _load():\n"
        "    import virtManager.host\n"
        "\n\n"
        "load()\n"
    )
    assert _banned_imports(source) == [(9, "virtManager.host")]
    source = (
        "def deco(f):\n"
        "    import virtManager.host\n"
        "    return f\n"
        "\n\n"
        "@deco\n"
        "def f():\n"
        "    pass\n"
    )
    assert _banned_imports(source) == [(6, "virtManager.host")]
    # Imports that run only when a function runs, and modules that are no
    # banned module
    for source in (
        "def f():\n    from ..vmwindow import vmmVMWindow\n    return vmmVMWindow\n",
        "class A:\n    def show(self):\n        from ..createvm import vmmCreateVM\n",
        "async def f():\n    import virtManager.manager\n",
        "F = lambda: __import__('virtManager.vmwindow')\n",
        "from ..baseclass import vmmGObjectUI\n",
        "from .. import vmmenu_extra\n",
        "from ..hostdevs import x\n",
        "from ..lib import inspection\n",
        "from . import hostcheck\n",
        "from .window import vmmBlueVM\n",
        "import virtManager.vmwindowx\n",
        "from virtManager.engine import vmmEngine\n",
        # Code that nothing runs on import
        "def load():\n    import virtManager.vmwindow\n\n\ndef show():\n    load()\n",
        "async def load():\n    import virtManager.manager\n\n\nC = load()\n",
        "class A:\n    def show(self):\n        import virtManager.createvm\n\n\nA()\n",
        "class A:\n    def __init__(self):\n        import virtManager.createvm\n",
        "class A:\n    def load(self):\n        import virtManager.manager\n\n\nload()\n",
        "def outer():\n    def load():\n        import virtManager.manager\n\n\nload()\n",
        "def f(load=lambda: __import__('virtManager.vmwindow')):\n    return load\n",
        "W = [lambda: __import__('virtManager.vmwindow')]\n",
        # Relative names of other packages
        "import importlib\nW = importlib.import_module('.window', __package__)\n",
        "import importlib\nW = importlib.import_module('..vmwindow', 'virtManager.bluevm.pages')\n",
        "W = __import__('vmwindow')\n",
        "W = __import__('vmwindow', globals(), None, [], 1)\n",
        "W = __import__('virtManager', fromlist=['baseclass'])\n",
        # A name that the module binds to no import function, and a method
        # of a metaclass that making the class does not run
        "def load(name):\n    return name\n\n\nW = load('virtManager.vmwindow')\n",
        "load = print\nW = load('virtManager.vmwindow')\n",
        "class Meta(type):\n"
        "    def show(cls):\n"
        "        import virtManager.createvm\n"
        "\n\n"
        "class A(metaclass=Meta):\n"
        "    pass\n",
    ):
        assert _banned_imports(source) == [], source
    # Relative imports from virtManager/bluevm, and what "from X import Y"
    # may import
    for source, expected in (
        ("from . import hostcheck\n", ["virtManager.bluevm", "virtManager.bluevm.hostcheck"]),
        (
            "from .window import vmmBlueVM\n",
            ["virtManager.bluevm.window", "virtManager.bluevm.window.vmmBlueVM"],
        ),
        (
            "from ..baseclass import vmmGObjectUI\n",
            ["virtManager.baseclass", "virtManager.baseclass.vmmGObjectUI"],
        ),
        (
            "from .. import vmwindow, createvm\n",
            ["virtManager", "virtManager.vmwindow", "virtManager.createvm"],
        ),
        ("from virtManager.lib import *\n", ["virtManager.lib"]),
        ("import os.path as p, sys\n", None),
        # import_module() resolves a relative name against its package,
        # __import__() against the package of the module, with the
        # submodules of its fromlist
        ("W = import_module('..vmwindow', 'virtManager.bluevm')\n", ["virtManager.vmwindow"]),
        ("W = import_module('.window', package=__package__)\n", ["virtManager.bluevm.window"]),
        ("W = import_module('..', __package__)\n", ["virtManager"]),
        ("W = import_module('.lib', 'virtManager')\n", ["virtManager.lib"]),
        ("W = import_module('virtManager.lib', 'tests')\n", ["virtManager.lib"]),
        (
            "W = __import__('lib', globals(), None, ['graphwidgets'], 2)\n",
            ["virtManager.lib", "virtManager.lib.graphwidgets"],
        ),
        (
            "W = __import__('virtManager', fromlist=('vmwindow', '*'))\n",
            ["virtManager", "virtManager.vmwindow"],
        ),
        ("W = __import__('os', level=0)\n", ["os"]),
    ):
        imports = _module_level_imports(source, _PACKAGE)
        if expected is None:
            assert imports == [(1, ["os.path"]), (1, ["sys"])]
        else:
            assert imports == [(1, expected)], source
    # A relative name without a package that the source names imports
    # nothing that the guard can name
    for source in (
        "W = import_module('..vmwindow')\n",
        "W = import_module('..vmwindow', PACKAGE)\n",
        "W = import_module('..vmwindow', *ARGS)\n",
        "W = import_module(*ARGS)\n",
    ):
        assert _module_level_imports(source, _PACKAGE) == [], source
    # Beyond the top package Python raises ImportError
    with pytest.raises(ValueError):
        _module_level_imports("from ...virtinst import log\n", _PACKAGE)
    with pytest.raises(ValueError):
        _module_level_imports("W = import_module('...virtinst', __package__)\n", _PACKAGE)
    with pytest.raises(ValueError):
        _module_level_imports("W = __import__('virtinst', globals(), None, [], 3)\n", _PACKAGE)
    # Every import, also inside functions
    source = "import os\n\ndef f():\n    from ..vmwindow import vmmVMWindow\n"
    assert _banned_imports(source) == []
    assert _banned(_all_imports(source, _PACKAGE)) == [(4, "virtManager.vmwindow")]
    # Apart from _module_level_imports(): the imports of banned modules
    # outside function and lambda bodies
    for source, expected in (
        ("from ..vmwindow import vmmVMWindow\n", [(1, "virtManager.vmwindow")]),
        ("class A:\n    from ..vmwindow import vmmVMWindow\n", [(2, "virtManager.vmwindow")]),
        (
            "def f(w=__import__('virtManager.manager')):\n    return w\n",
            [(1, "virtManager.manager")],
        ),
        (
            "@__import__('virtManager.vmwindow').x\ndef f():\n    pass\n",
            [(1, "virtManager.vmwindow")],
        ),
        ("import os\n\ndef f():\n    from ..vmwindow import vmmVMWindow\n", []),
        ("async def f():\n    import virtManager.manager\n", []),
        ("F = lambda: __import__('virtManager.vmwindow')\n", []),
        ("class A:\n    def show(self):\n        from ..createvm import vmmCreateVM\n", []),
        # Also in a compound statement of the body
        ("def f():\n    if x:\n        from ..vmwindow import vmmVMWindow\n", []),
        (
            "def f():\n    try:\n        import virtManager.manager\n    except ImportError:\n"
            "        pass\n",
            [],
        ),
        ("W = __import__(name='virtManager.createvm')\n", [(1, "virtManager.createvm")]),
        ("load = __import__\nW = load('virtManager.systray')\n", [(2, "virtManager.systray")]),
    ):
        assert _banned_outside_functions(source) == expected, source


def test_bluevm_gtkguard_imports():
    """
    No module of virtManager/bluevm imports a banned module at module level
    (T-01): each one imports them in the body of the handler that needs
    them, which nothing runs on import. A new module joins the check when
    it exists.
    """
    paths = sorted(glob.glob(os.path.join(_PACKAGE_DIR, "*.py")))
    names = [os.path.basename(path) for path in paths]
    assert "__init__.py" in names
    assert "window.py" in names
    for path in paths:
        with open(path, encoding="utf-8") as f:
            source = f.read()
        assert _banned_imports(source) == [], path
        # T-01 itself: each import of a banned module is in the body of a
        # function or lambda
        assert _banned_outside_functions(source) == [], path


###############################
# Module-attribute calls      #
###############################

# A registry like WORKER_FUNCTIONS, for the fixed sources of
# test_bluevm_gtkguard_worker_imports()
_SAMPLE_WORKERS = {
    "virtinst.bluevm.hostcheck": ("run_host_checks",),
    "virtinst.bluevm.wizard": ("create_vm", "check_page"),
}
# The registry of FASE3-WIZARD 6.6 (worker guard), which WORKER_FUNCTIONS
# of tests/bluevm_gtkstub.py lists
_DESIGN_WORKERS = {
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


def test_bluevm_gtkguard_worker_imports():
    """
    No module of virtManager/bluevm imports a function of the worker
    guard's registry by name (FASE3-WIZARD 5.2 rule 2): it imports the
    module and calls the function as its attribute, so that the recorders
    of install_recorders() replace every call. A new module joins the check
    when it exists.
    """
    for source, expected in (
        ("from virtinst.bluevm.wizard import create_vm\n", ["virtinst.bluevm.wizard.create_vm"]),
        (
            "from virtinst.bluevm.wizard import create_vm as make_vm\n",
            ["virtinst.bluevm.wizard.create_vm"],
        ),
        (
            "from virtinst.bluevm.wizard import (\n"
            "    WizardPage,\n"
            "    check_page,\n"
            "    create_vm,\n"
            ")\n",
            ["virtinst.bluevm.wizard.check_page", "virtinst.bluevm.wizard.create_vm"],
        ),
        ("from virtinst.bluevm.hostcheck import *\n", ["virtinst.bluevm.hostcheck.*"]),
        ("from virtinst.bluevm import run_host_checks\n", ["virtinst.bluevm.run_host_checks"]),
        # Anywhere in the module
        (
            "def show():\n    from virtinst.bluevm.wizard import check_page\n",
            ["virtinst.bluevm.wizard.check_page"],
        ),
        (
            "class Page:\n    from virtinst.bluevm.hostcheck import run_host_checks\n",
            ["virtinst.bluevm.hostcheck.run_host_checks"],
        ),
        (
            "try:\n"
            "    from virtinst.bluevm.wizard import create_vm\n"
            "except ImportError:\n"
            "    pass\n",
            ["virtinst.bluevm.wizard.create_vm"],
        ),
    ):
        found = _by_name_imports(source, _SAMPLE_WORKERS)
        assert [name for _line, name in found] == expected, source
    source = "import os\n\n\ndef show():\n    from virtinst.bluevm.wizard import create_vm\n"
    assert _by_name_imports(source, _SAMPLE_WORKERS) == [(5, "virtinst.bluevm.wizard.create_vm")]
    # Module imports and attribute calls, other names and other modules
    for source in (
        "from virtinst.bluevm import hostcheck, wizard\n",
        "import virtinst.bluevm.wizard\n",
        "import virtinst.bluevm.wizard as wizard\n",
        "from virtinst import bluevm\n",
        "from virtinst.bluevm.hostcheck import status_text, summarize\n",
        "from virtinst.bluevm.wizard import WizardPage\n",
        "from virtinst.bluevm.provisioning import create_vm\n",
        "from virtinst.bluevm.wizard.pages import create_vm\n",
        "from virtManager.bluevm.wizard import create_vm\n",
        "from .wizard import create_vm\n",
        "from . import wizard\n",
        "wizard.create_vm(conn)\nhostcheck.run_host_checks(backend)\n",
    ):
        assert _by_name_imports(source, _SAMPLE_WORKERS) == [], source

    # The registry of tests/bluevm_gtkstub.py, and the modules of the
    # package
    workers = _worker_functions()
    assert "run_host_checks" in workers["virtinst.bluevm.hostcheck"]
    # All of it: the 21 functions of the design, each once
    assert {module: set(names) for module, names in workers.items()} == _DESIGN_WORKERS
    assert sum(len(names) for names in workers.values()) == 21
    for module, names in workers.items():
        assert module.startswith("virtinst.bluevm."), module
        assert names, module
        assert all(name.isidentifier() for name in names), module
    paths = sorted(glob.glob(os.path.join(_PACKAGE_DIR, "*.py")))
    assert "hostcheck.py" in [os.path.basename(path) for path in paths]
    for path in paths:
        with open(path, encoding="utf-8") as f:
            source = f.read()
        assert _by_name_imports(source, workers) == [], path
