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

Most files in tests/data/bluevm/tools/ hold single calls. A case has
  name    what it shows
  call    the command line without sudo, quoted as for a shell
  host    how its host differed from the reference PC, see _host()
  exit, stdout, stderr    the answer, without a status of 0 or an empty text
  leaves  for a call that changes something: what was there afterwards
  reads   what blueVM makes of the answer, see READERS
  why     instead of "reads": why blueVM never makes this call
A text of several lines can be a list of them. A number in it stands for
that many lines that the sample leaves out.

A new recording, such as one of the owner's PC, needs a new file with such
cases and no other change. Replace every id in it by a placeholder, and
write down in "reads" what a person reads in the answer.

The other grubby-*.json files are a sample of a differential test that ran
every case through the real grubby and FakeGrubby. A case has the host
before the first call, and for each call its arguments and everything that
is different afterwards. An answer or a file that has not changed is not
repeated, and neither is an exit status of 0 or an empty output. A change is
the new text, only the new lines by their number, or null for a file that is
gone. "before" is the difference to "host", which some files have for all
their cases.
"""

import json
import os
import re
import shlex
import types

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hooks, hostclient, hostinspect, hostrun, vfio

TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "bluevm", "tools")
FILES = sorted(os.listdir(TOOLS_DIR))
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


################
# Single calls #
################

RULE = fakes.FakeLsinitrd.RULE
# A line about a file, link or directory in the listing of lsinitrd
LISTED = re.compile(r"([-ld])\S{9} +[0-9]+ \S+ +\S+ +([0-9]+) .{12} (.+)")
# What dracut also writes on a computer without a journal, when all is well
HARMLESS = "dracut[E]: No '/dev/log' or 'logger' included for syslog logging\n"


def _text(recorded):
    """A recorded text, without the lines that the sample leaves out"""
    if isinstance(recorded, str):
        return recorded
    return "".join(line + "\n" for line in recorded if not isinstance(line, int))


def _answer(case):
    return case.get("exit", 0), _text(case.get("stdout", "")), _text(case.get("stderr", ""))


def _calls():
    """(name, case) for each recorded call, as parameters"""
    params = []
    for name in FILES:
        for case in json.loads(_read(name))["cases"]:
            if "call" in case:
                full = "%s: %s" % (name[: -len(".json")], case["name"])
                params.append(pytest.param(full, case, id=full))
    return params


def _is_pkexec(param):
    return param.values[1]["call"].startswith(hostclient.PKEXEC + " ")


# What blueVM reads


def _private(owner, name):
    return getattr(owner, "_" + name)


def _entries(env):
    names = ("kernel", "initrd", "title", "entry_id")
    return [
        {"args": " ".join(entry.args), **{name: getattr(entry, name) for name in names}}
        for entry in hostinspect.boot_snapshot(env).entries
    ]


def _default_index(env):
    return hostinspect.boot_snapshot(env).default_index


def _restored(env, path):
    env.active_step = "test"
    env.labeler.restore(path)


def _enabled(env, unit):
    return hostinspect.service_state(env, unit)[0]


def _active(env, unit):
    return hostinspect.service_state(env, unit)[1]


class _Reload(hooks.ServiceReloadStep):
    """The step that reloads libvirt, for a unit that is ready"""

    def _settled(self, env, unit):
        return self

    def read(self, env):
        env.active_step = "test"
        self._reload(env, self.units[0])
        return "reloaded" if self.reloaded else "not reloaded"


def _installed(env, name):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hostinspect, "LIBVIRT_PACKAGES", (name,))
        return hostinspect.libvirt_packages(env)[name]


def _owners(env, path):
    return sorted(_private(hostinspect, "owners")(env, path))


def _lock_path(env):
    # An RpmLock refuses to exist in a test
    return _private(hostrun.RpmLock, "lock_path")(types.SimpleNamespace(env=env))


def _modules(env, modalias):
    ids = {"vendor_id": 1, "device_id": 1, "pci_class": 1, "driver": None}
    found = vfio.native_drivers(env, types.SimpleNamespace(modalias=modalias, **ids), set())
    return found.problem or found.modules


def _version(env):
    return list(hostinspect.libvirt_version(env))


def _image_file(env, path, image):
    text = vfio.image_file(env, image, path)
    return None if text is None else text.splitlines()


def _modprobe_files(env, image):
    text = _private(vfio, "image_text")(env, image, _private(vfio, "ALL_MODPROBE_CONF"))
    return None if text is None else text.splitlines()


def _image_listing(env, image):
    lines = vfio.image_listing(env, image)
    if lines is None:
        return None
    files, links = _private(vfio, "listed_files")(lines)
    return {
        "files": len(files),
        "links": len(links),
        "without_text": sorted(path for path, size in files.items() if size is None),
        "modprobe.d": {path: size for path, size in files.items() if "/modprobe.d/" in path},
        "modules": sorted(_private(vfio, "listed_modules")(lines)),
    }


def _build(env, _image, _kver):
    """How setup-vfio ends, and what it says about dracut"""
    _status, out, _err = fakes.run_cli(env, ["setup-vfio", "--yes", "--json"])
    result = json.loads(out)["result"]
    return {
        "state": result["state"],
        "says": [text for text in result["messages"] if "dracut" in text],
    }


LOCK_PATH = r"rpm --eval %\{_rpmlock_path\}"
# Every command line of bluevm-host, and what reads the answer in production:
# (pattern of the command line without the directory of the tool, reader).
# The first that fits counts. Section 5.1 of the design lists them.
READERS = (
    (r"grubby --info=ALL", _entries),
    (r"grubby --default-index", _default_index),
    # The replay of the other grubby files calls the simulator directly
    (r"grubby --update-kernel=\S+( --(remove-)?args=.+)+", None),
    (r"dracut --force (\S+) (\S+)", _build),
    (r"lsinitrd -f \*/modprobe\.d/\*\.conf (\S+)", _modprobe_files),
    (r"lsinitrd -f (/\S+) (\S+)", _image_file),
    (r"lsinitrd (/\S+)", _image_listing),
    (r"modprobe -R (\S+)", _modules),
    (r"restorecon -n -v (\S+)", lambda env, path: env.labeler.check(path)),
    (r"restorecon (/\S+)", _restored),
    (LOCK_PATH, _lock_path),
    (r"rpm -qf --qf %\{NAME\}\\n (\S+)", _owners),
    (r"rpm -q ([^-]\S*)", _installed),
    (r"systemctl is-enabled (\S+)", _enabled),
    (r"systemctl is-active (\S+)", _active),
    (r"systemctl show -p ActiveState (\S+)", _private(hooks, "active_state")),
    (r"systemctl try-reload-or-restart (\S+)", lambda env, unit: _Reload([unit]).read(env)),
    (r"(?:virtqemud|libvirtd) --version", _version),
    (r"bluevm --self-test", None),
)
# The command lines that nobody has recorded yet
UNRECORDED = {
    r"lsinitrd -f \*/modprobe\.d/\*\.conf (\S+)": "The trial read one file at a time",
    r"rpm -qf --qf %\{NAME\}\\n (\S+)": "The trial asked without the end of the line",
    r"bluevm --self-test": "No tool of Fedora: the simulator runs the hook of blueVM itself",
}
# Where a simulator says something else on purpose (section 16), and what
ACCEPTED = {
    # It takes every unit for one that systemd can reload
    "systemctl-units: a reload of a unit that is starting": (0, "", ""),
    # It does not run the shell that reads the files of the user
    "dracut-builds: a mistake in a file of the user": (0, "", ""),
    # It knows one of the places where dracut notices a full /var/tmp
    "dracut-builds: /var/tmp is full while files are collected": (
        1,
        "",
        "zstd: error 70 : Write error : cannot write block : No space left on device \n"
        "dracut[F]: Creation of /boot/initramfs-7.2.11-300.fc45.x86_64.img.tmp failed\n",
    ),
    # A wrapper in the place of mv wrote less in the trial
    "dracut-builds: the new image does not get its name": (
        1,
        "",
        "mv: cannot move '/boot/initramfs-7.2.11-300.fc45.x86_64.img.tmp' to "
        "'/boot/initramfs-7.2.11-300.fc45.x86_64.img': Input/output error\n"
        "dracut[F]: Move of /boot/initramfs-7.2.11-300.fc45.x86_64.img failed\n",
    ),
}


# The host of a call


def _write_entries(builder, text):
    """The boot entries that grubby --info=ALL printed, in the place of those of the PC"""
    for name in os.listdir(builder.local(ENTRIES)):
        builder.remove("%s/%s" % (ENTRIES, name))
    for entry in hostinspect.parse_grubby_info(text):
        lines = [
            "title " + entry.title,
            "linux " + entry.kernel.removeprefix("/boot"),
            "initrd " + entry.initrd.removeprefix("/boot"),
            "options " + " ".join(entry.args),
        ]
        builder.write("%s/%s.conf" % (ENTRIES, entry.entry_id), "\n".join(lines) + "\n")


def _write_image(builder, path, image, listing):
    """
    The initramfs image ``image`` of a case. When its listing was recorded,
    it holds what the parser finds there: so the simulator prints the same
    lines again only if the parser missed none and the simulator has their
    form.
    """
    if isinstance(image, str):
        data = {"empty": b"", "only microcode": b"early_cpio", "missing": None}[image]
        if data is not None:
            builder.write(path, data, mode=0o600)
        return
    files = {name: _text(text) for name, text in image.get("files", {}).items()}
    links = {}
    parts = listing.split(RULE)
    if len(parts) > 2:
        sizes, links = _private(vfio, "listed_files")(parts[-2].splitlines())
        files = {name: files.get(name, size or 0) for name, size in sizes.items()}
    whole = not image.get("cut", False)
    found = fakes.FakeImage(files=files, modules=(), whole=whole, links=links)
    builder.write(path, found.to_bytes(), mode=0o600)


def _host(path, case):
    """
    The reference PC with what "host" says of the computer of a case:
      user        the uid of the caller, 0 for root
      files       {path: text, or null for one that is not there}
      labels      {path: SELinux context}
      units, failing_reloads      as in FakeSystemctl
      packages    {name: name-version-release.arch, or null}
      owners      {path: [name of a package]}
      versions    {libvirt daemon: version, or "missing"}
      dracut      how the build goes: a mode of FakeDracut
      image       "missing", "empty", "only microcode" for one that ends
                  there, or {"files": {path: text}, "cut": true}, where the
                  end of one that is "cut" is missing
    What a case has recorded of an image or the boot entries is there too.
    """
    host = dict(case.get("host", {}))
    argv = shlex.split(case["call"])
    env = fakes.b550_env(path, euid=host.pop("user", 0))
    builder = fakes.B550(env.root, env=env)
    builder.pc()
    for name, text in host.pop("files", {}).items():
        if text is None:
            builder.remove(name)
        else:
            builder.write(name, _text(text))
    for name, label in host.pop("labels", {}).items():
        if not os.path.exists(builder.local(name)):
            builder.write(name, "")
        fakes.FakeRestorecon.mislabel(env, name, label=label)
    if "units" in host:
        failing = host.pop("failing_reloads", 0)
        fakes.FakeSystemctl(env).script(units=host.pop("units"), failing_reloads=failing)
    rpm = fakes.FakeRpmQueryFormat(env)
    data = rpm.state.load()
    packages = {**data["packages"], **host.pop("packages", {})}
    data["packages"] = {name: nevra for name, nevra in packages.items() if nevra}
    data["files"].update(host.pop("owners", {}))
    rpm.state.save(data)
    for daemon, version in host.pop("versions", {}).items():
        builder.tool(daemon)
        fakes.FakeVirtqemud(env).set_version(version, daemon)
    if "dracut" in host:
        fakes.FakeDracut(env).script(host.pop("dracut"))
    if "image" in host:
        _write_image(builder, argv[-1], host.pop("image"), _answer(case)[1])
    if argv[1:] == ["--info=ALL"]:
        _write_entries(builder, _answer(case)[1])
    assert not host, "unknown: %s" % sorted(host)
    return env


# What a call leaves


def _bytes(env, hostpath):
    """The content of a file, or None without one"""
    try:
        with open(os.path.join(env.root, hostpath.lstrip("/")), "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _built_files(env, argv, before):
    """The image, its temp image and the work directory after a call of dracut"""
    image, temp = _bytes(env, argv[2]), _bytes(env, argv[2] + ".tmp")
    found = []
    if image is not None:
        found.append("old image" if image == before else "new image")
    if temp is not None:
        found.append("whole .tmp" if fakes.FakeImage.parse(temp).whole else "cut-off .tmp")
    if os.path.exists(env.root + fakes.FakeDracut.WORKDIR):
        found.append("work directory")
    return found


class Replay:
    """
    The handler of a tool that gives the recorded answer to the recorded
    call, after the simulator had the call too: ``answers`` holds what that
    said, and ``leaves`` what it left. It gets every other call alone.
    """

    def __init__(self, env, case):
        self.env = env
        self.argv = shlex.split(case["call"])
        self.recorded = _answer(case)
        self.tool = os.path.basename(self.argv[0])
        self.simulator = fakes.SIMULATORS[self.tool](env)
        self.answers = []
        self.leaves = None

    def __call__(self, argv, input_bytes):
        if argv[1:] != self.argv[1:]:
            return self.simulator(argv, input_bytes)
        before = _bytes(self.env, argv[-2]) if self.tool == "dracut" else None
        error = None
        try:
            answer = self.simulator(self.argv, input_bytes)
        except hostrun.CommandTimeout as e:
            answer, error = e.result, hostrun.CommandTimeout
        self.answers.append((answer.returncode, answer.stdout, answer.stderr))
        if self.tool == "dracut":
            self.leaves = _built_files(self.env, argv, before)
        elif self.tool == "restorecon" and len(argv) == 2 and not answer.returncode:
            self.leaves = self.env.labeler.context(argv[-1])
        recorded = fakes.command_result(argv, *self.recorded)
        if error is not None:
            raise error(recorded)
        return recorded


# What is compared


def _above(path):
    """The directories that hold ``path``, as a listing names them"""
    while path != ".":
        path = os.path.dirname(path) or "."
        yield path


def _plain_listing(text):
    """
    A listing in parts, without what the simulator does not know: the sizes
    of the image and of its microcode, the names of dracut's modules, the
    mode, link count and date of a file, and the empty directories
    """
    text = re.sub(r"\A(Image: .*: )\S+", r"\1", text)
    text = re.sub(r"(?m)^(dracut modules:\n)(?:[^=\n]+\n)+", r"\1", text)
    parts = text.split(RULE)
    if parts[1] == "Early CPIO image\n":
        parts[2] = LISTED.sub(r"\1 \3", parts[2])
    listed = [LISTED.fullmatch(line).groups() for line in parts[-2].splitlines()]
    names = [name.partition(" -> ")[0] for kind, _size, name in listed if kind != "d"]
    used = {above for name in names for above in _above(name)}
    parts[-2] = [line for line in listed if line[0] != "d" or line[2] in used]
    return parts


def _assert_same(tool, said, recorded):
    """The simulator answers like the real tool, except for what depends on the computer"""
    status, out, err = recorded
    if tool == "dracut":
        if HARMLESS not in said[2]:
            err = err.replace(HARMLESS, "")
        err = re.sub(r"/var/tmp/dracut\.d\w{6}", fakes.FakeDracut.WORKDIR, err)
    if RULE in out:
        out, said = _plain_listing(out), (said[0], _plain_listing(said[1]), said[2])
    assert said == (status, out, err)


def _reader(argv):
    """The (pattern, reader, operands) of a command line; a strange one has no pattern"""
    line = " ".join([os.path.basename(argv[0]), *argv[1:]])
    for pattern, reader in READERS:
        match = re.fullmatch(pattern, line)
        if match:
            return pattern, reader, match.groups()
    return None, None, ()


@pytest.mark.parametrize(("name", "case"), [each for each in _calls() if not _is_pkexec(each)])
def test_bluevm_tooltranscripts_call(tmp_path, name, case):
    env = _host(tmp_path, case)
    replay = Replay(env, case)
    if "why" in case:
        replay(replay.argv, None)
    else:
        _pattern, reader, operands = _reader(replay.argv)
        env.runner.handlers[replay.tool] = replay
        try:
            reads = reader(env, *operands)
        except hostrun.CommandError as e:
            reads = {"error": str(e)}
        assert reads == case["reads"]
        assert replay.answers, "blueVM reads this without the recorded call"
    for said in replay.answers:
        _assert_same(replay.tool, said, ACCEPTED.get(name, replay.recorded))
    if name in ACCEPTED:
        with pytest.raises(AssertionError):
            _assert_same(replay.tool, replay.answers[0], replay.recorded)
    assert replay.leaves == case.get("leaves")


@pytest.mark.parametrize(("name", "case"), [each for each in _calls() if _is_pkexec(each)])
def test_bluevm_tooltranscripts_pkexec(name, case):
    # The GUI runs pkexec, not the runner of bluevm-host. "host" names the
    # answer of the simulator, which has another program to run.
    argv = shlex.split(case["call"])
    status, out, err = _answer(case)
    result = _private(hostclient, "run")(argv, True, fakes.FakeSpawn(answers=[(status, out, err)]))
    assert result.message == case["reads"], name
    said = fakes.PKEXEC_ANSWERS[case["host"]["pkexec"]]
    assert (*said, out) == (status, err.replace(argv[2], "/usr/bin/bluevm-host"), "")


def test_bluevm_tooltranscripts_complete(tmp_path):
    # Every command line of bluevm-host has a reader and a recorded answer,
    # or a reason why nobody has recorded it
    seams = {"rand_hex": fakes.CounterHex(), "clock": fakes.FakeClock()}
    seams["connect"] = fakes.b550_connect()
    fakes.B550(tmp_path / "root").pc()
    seen = set()
    for argv in (
        ["check"],
        ["setup-iommu", "--iommu-pt", "--yes"],
        ["rollback", "--last", "--yes"],
        ["setup-vfio", "--yes"],
        ["install-hooks", "--yes"],
        ["check"],
    ):
        env = fakes.b550_env(tmp_path, **seams)
        fakes.run_cli(env, argv)
        for call in env.runner.calls:
            pattern, _function, _operands = _reader(call)
            assert pattern, call
            seen.add(pattern)
    patterns = {pattern for pattern, _function in READERS}
    # The fake lock of rpm does not ask where it is
    assert patterns - seen == {LOCK_PATH}
    cases = [each.values for each in _calls()]
    calls = [shlex.split(case["call"]) for _name, case in cases if "reads" in case]
    for each in _grubby_cases():
        calls += [[GRUBBY, *call["args"]] for call in each.values[1]["calls"]]
    recorded = {_reader(call)[0] for call in calls}
    assert patterns - recorded <= set(UNRECORDED) <= patterns
    assert set(ACCEPTED) <= {name for name, _case in cases}
    # The same for the simulator of pkexec
    names = {case["host"].get("pkexec") for _name, case in cases if "host" in case}
    assert set(fakes.PKEXEC_ANSWERS) <= names


def test_bluevm_tooltranscripts_load_state(tmp_path):
    # The trial asked for this together with properties that FakeSystemctl
    # does not know
    systemctl = fakes.FakeSystemctl(fakes.make_env(tmp_path))
    systemctl.script(units={"t-badsyntax.service": {"enabled": "", "active": "inactive"}})
    argv = ["systemctl", "show", "-p", "LoadState", "t-badsyntax.service"]
    assert systemctl(argv, None).stdout == "LoadState=error\n"


###################################
# The differential test of grubby #
###################################


def _grubby_cases():
    """(the "host" of the file, a case) for each case, as parameters"""
    params = []
    for name in FILES:
        data = json.loads(_read(name))
        host = data.get("host", {"info": "", "index": "", "files": {}})
        group = name[len("grubby-") : -len(".json")]
        params += [
            pytest.param(host, case, id="%s: %s" % (group, case["name"]))
            for case in data["cases"]
            if "calls" in case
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


@pytest.mark.parametrize("name", FILES)
def test_bluevm_tooltranscripts_no_personal_data(name):
    # A small file without the ids, network addresses, users or home
    # directories of a real computer, that names the package of the recorded
    # tool
    text = _read(name)
    assert len(text) < 64 * 1024
    tool = json.loads(text)["tool"]
    assert re.fullmatch("[a-z0-9-]+-[0-9][^ ]*[.]fc45[.](?:x86_64|noarch)", tool)
    assert _ids(text) <= PLACEHOLDERS
    assert not re.search("(?i)(?<![0-9a-f])[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}", text)
    assert not re.search("/home/|(?:[0-9]{1,3}[.]){3}[0-9]", text)
    for address in re.findall(r"[\w.-]+@[\w.-]+", text):
        assert re.search(r"[.](?:service|socket|target)\Z", address), "no unit of systemd"


@pytest.mark.parametrize("name", FILES)
def test_bluevm_tooltranscripts_format(name):
    # A misspelt key would hide a case or a part of it from the tests
    cases = json.loads(_read(name))["cases"]
    names = [case["name"] for case in cases]
    assert names
    assert len(set(names)) == len(names)
    for case in cases:
        if "calls" not in case:
            keys = {"name", "call", "host", "exit", "stdout", "stderr", "leaves", "reads", "why"}
            assert {"name", "call"} <= set(case) <= keys, case["name"]
            assert ("reads" in case) != ("why" in case), case["name"]


def test_bluevm_tooltranscripts_grubby_sample():
    # No case is lost when a file is renamed, and the scan above finds ids
    assert len(_grubby_cases()) == 38
    assert _ids(_read("grubby-special.json")) == PLACEHOLDERS
