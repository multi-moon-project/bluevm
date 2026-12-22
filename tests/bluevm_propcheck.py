# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
pytest plugin of the blueVM gate: at the end of the session, fail the run
when an XMLProperty that a virtinst.bluevm module declares was never read
or set. Upstream's tests/test_checkprops.py enforces the same for every
property, but only in a clean run of the whole suite.

    python3 -m pytest -p no:cacheprovider -p tests.bluevm_propcheck tests/test_bluevm_*.py

The summary line "bluevm propcheck: N declared, 0 untracked, 0 unseen" is
what the gate looks for.
"""

import importlib
import inspect
import pkgutil

# virtinst/bluevm/artifacts.py was added outside the Phase 4 track and waits
# for an owner decision (docs/PROGRESS.md, "Butuh keputusan pemilik"). Until
# that decision, no scan imports, runs or lints these files: propcheck and
# the import, feature_version and skip scans of
# tests/test_bluevm_registration.py skip them.
KNOWN_UNMAINTAINED = frozenset({"virtinst/bluevm/artifacts.py"})

_PACKAGE = "virtinst.bluevm"


def skipped_modules():
    """The virtinst.bluevm module names of KNOWN_UNMAINTAINED"""
    prefix = _PACKAGE.replace(".", "/") + "/"
    return {
        path[len(prefix) : -len(".py")]
        for path in KNOWN_UNMAINTAINED
        if path.startswith(prefix) and path.endswith(".py")
    }


def declared_properties():
    """(name, XMLProperty) for each class defined in a virtinst.bluevm module"""
    # Imported here: tests/__init__.py must set VIRTINST_TEST_SUITE first
    import virtinst.bluevm
    from virtinst import xmlbuilder

    skipped = skipped_modules()
    declared = []
    for modinfo in sorted(pkgutil.iter_modules(virtinst.bluevm.__path__), key=lambda m: m.name):
        if modinfo.name in skipped:
            continue
        mod = importlib.import_module("%s.%s" % (_PACKAGE, modinfo.name))
        for _name, cls in inspect.getmembers(mod, inspect.isclass):
            if cls.__module__ != mod.__name__:
                continue
            for attr, value in vars(cls).items():
                if isinstance(value, xmlbuilder.XMLProperty):
                    declared.append(("%s.%s.%s" % (mod.__name__, cls.__qualname__, attr), value))
    return declared


def report(declared, tracked, seen):
    """
    The report lines for ``declared`` (name, property) pairs, given the
    tracked and the seen properties, and whether the gate fails
    """
    tracked_ids = {id(prop) for prop in tracked}
    seen_ids = {id(prop) for prop in seen}
    untracked = [name for name, prop in declared if id(prop) not in tracked_ids]
    unseen = [name for name, prop in declared if id(prop) not in seen_ids]
    lines = [
        "bluevm propcheck: %d declared, %d untracked, %d unseen"
        % (len(declared), len(untracked), len(unseen))
    ]
    for name, _prop in declared:
        lines.append("  %s %s" % ("UNSEEN" if name in unseen else "seen  ", name))
    return lines, bool(unseen or untracked)


def finish_session(session, declared, tracked, seen):
    """Write the report and turn a passing session into a failing one if needed"""
    lines, failed = report(declared, tracked, seen)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for line in lines:
        if reporter is not None:
            reporter.write_line(line)
        else:
            print(line)
    if failed and session.exitstatus == 0:
        session.exitstatus = 1
    return failed


def pytest_sessionfinish(session):
    from virtinst import xmlbuilder

    # pylint: disable=protected-access
    finish_session(session, declared_properties(), xmlbuilder._allprops, xmlbuilder._seenprops)
