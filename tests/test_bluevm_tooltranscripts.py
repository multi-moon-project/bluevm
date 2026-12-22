# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Replays recorded answers of the real Fedora 45 tools (section 12.3 of
docs/rancangan/FASE4-BLUEVM-HOST.md): the simulator in tests/bluevm_fakes.py
has to answer the same, and the parser has to read what the tool printed.
When they differ, the simulator or the parser is wrong. Never edit a
recording.

tests/data/bluevm/tools/grubby-*.json is a sample of a differential test
that ran every case through the real grubby and FakeGrubby. A case has the
host before the first call, and for each call its arguments and everything
that is different afterwards. An answer or a file that has not changed is
not repeated, and neither is an exit status of 0 or an empty output. A
change is the new text, only the new lines by their number, or null for a
file that is gone. "before" is the difference to "host", which some files
have for all their cases.
"""

import glob
import json
import os
import re

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostinspect

TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "bluevm", "tools")
GRUBBY = "/usr/bin/grubby"
ENTRIES = "/boot/loader/entries"
# The ids that a recording may contain, instead of those of a computer
PLACEHOLDERS = {fakes.MACHINE_ID, "0a1b2c3d-1111-4222-8333-444455556666"}


def _read(name):
    with open(os.path.join(TOOLS_DIR, name), encoding="utf-8") as f:
        return f.read()


def _ids(text):
    """The machine ids and UUIDs in ``text``"""
    ids = re.findall("(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", text)
    return {*ids, *re.findall("(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text)}


def _grubby_cases():
    """(the "host" of the file, a case) for each case, as parameters"""
    params = []
    for path in sorted(glob.glob(os.path.join(TOOLS_DIR, "grubby-*.json"))):
        name = os.path.basename(path)
        data = json.loads(_read(name))
        host = data.get("host", {"info": "", "index": "", "files": {}})
        group = name[len("grubby-") : -len(".json")]
        params += [
            pytest.param(host, case, id="%s: %s" % (group, case["name"])) for case in data["cases"]
        ]
    return params


def _changed(text, change):
    """``text`` after a recorded change"""
    if not isinstance(change, dict):
        return change
    lines = text.split("\n")
    for number, line in change.items():
        lines[int(number)] = line
    return "\n".join(lines)


def _states(host, case):
    """(the call or None, the state after it) for the start and each call of a case"""
    state = host
    for step in (case["before"], *case["calls"]):
        files = dict(state["files"])
        for path, change in step.get("files", {}).items():
            files[path] = _changed(files.get(path), change)
        state = {
            "info": _changed(state["info"], step.get("info", state["info"])),
            "index": step.get("index", state["index"]),
            "files": {path: text for path, text in files.items() if text is not None},
        }
        yield (step if "args" in step else None), state


def _files(env):
    """{host path: text} of every file that grubby can change"""
    found = {}
    for directory in (ENTRIES, "/etc/default", "/etc/kernel"):
        local = os.path.join(env.root, directory.lstrip("/"))
        for name in os.listdir(local):
            with open(os.path.join(local, name), encoding="utf-8") as f:
                found["%s/%s" % (directory, name)] = f.read()
    return found


@pytest.mark.parametrize(("host", "case"), _grubby_cases())
def test_bluevm_tooltranscripts_grubby(tmp_path, host, case):
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    grubby = fakes.FakeGrubby(env)
    for directory in (ENTRIES, "/etc/default", "/etc/kernel"):
        builder.mkdir(directory)
    grubby.script(kernelopts=case.get("kernelopts"))
    if "saved_entry" in case:
        builder.default_entry(case["saved_entry"])
    for number, (call, state) in enumerate(_states(host, case)):
        if call is None:
            for path, text in state["files"].items():
                builder.write(path, text)
        else:
            result = grubby([GRUBBY, *call["args"]], None)
            assert result.returncode == call.get("exit", 0), number
            assert result.stdout == call.get("stdout", ""), number
            # The simulator does not imitate what the shell says about a
            # damaged /etc/default/grub
            stderr = re.sub("(?m)^/etc/default/grub: line .*\n", "", call.get("stderr", ""))
            assert result.stderr == stderr, number
        assert _files(env) == state["files"], number
        for option, answer in (("--info=ALL", "info"), ("--default-index", "index")):
            result = grubby([GRUBBY, option], None)
            assert (result.returncode, result.stdout) == (0, state[answer]), (number, option)


def _entry_values(text):
    """{key: value} of a boot entry; the values of a key with several lines are joined"""
    values = {"title": "", "linux": "", "initrd": "", "options": ""}
    for line in text.split("\n"):
        key, _sep, value = line.partition(" ")
        values[key] = " ".join([*values.get(key, "").split(), *value.split()])
    return values


@pytest.mark.parametrize(("host", "case"), _grubby_cases())
def test_bluevm_tooltranscripts_grubby_info(host, case):
    # What the parser reads from the output of the real --info=ALL is what
    # the boot entries hold
    for number, (_call, state) in enumerate(_states(host, case)):
        entries = hostinspect.parse_grubby_info(state["info"])
        paths = ["%s/%s.conf" % (ENTRIES, entry.entry_id) for entry in entries]
        assert [entry.index for entry in entries] == list(range(len(entries)))
        assert sorted(paths) == sorted(path for path in state["files"] if path.startswith(ENTRIES))
        for entry, path in zip(entries, paths):
            values = _entry_values(state["files"][path])
            assert entry.kernel == "/boot" + values["linux"], (number, path)
            assert entry.initrd == "/boot" + values["initrd"], (number, path)
            assert entry.title == values["title"], (number, path)
            args = hostinspect.parse_cmdline(values["options"])
            if "$kernelopts" in args and "kernelopts" in case:
                # Printed with the value of the variable
                assert set(args) - {"$kernelopts"} < set(entry.args), (number, path)
            else:
                assert sorted(entry.args) == sorted(args), (number, path)


@pytest.mark.parametrize("name", sorted(os.listdir(TOOLS_DIR)))
def test_bluevm_tooltranscripts_no_personal_data(name):
    # A small file without the ids, network addresses or home directories of
    # a real computer, that names the package of the recorded tool
    text = _read(name)
    assert len(text) < 64 * 1024
    tool = json.loads(text)["tool"]
    assert re.fullmatch("[a-z0-9-]+-[0-9][^ ]*[.]fc45[.](?:x86_64|noarch)", tool)
    assert _ids(text) <= PLACEHOLDERS
    assert not re.search("(?i)(?<![0-9a-f])[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}", text)
    assert not re.search("/home/|@|(?:[0-9]{1,3}[.]){3}[0-9]", text)


def test_bluevm_tooltranscripts_grubby_sample():
    # No case is lost when a file is renamed, and the scan above finds ids
    assert len(_grubby_cases()) == 38
    assert _ids(_read("grubby-special.json")) == PLACEHOLDERS
