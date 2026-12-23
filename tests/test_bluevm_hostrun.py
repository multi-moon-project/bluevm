# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/hostrun.py: tools, the Runner template,
RealRunner with a recording spawn, HostEnv and its tripwires, signals,
logging and the privileged prologue of the entry points (sections 2.1,
3.1 and 5.1 of docs/rancangan/FASE4-BLUEVM-HOST.md).
"""

import ast
import contextlib
import errno
import fcntl
import io
import json
import logging
import os
import resource
import signal
import stat
import subprocess
import sys
import threading
import types

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst import cli, log
from virtinst.bluevm import hostfs, hostrun
from virtinst.bluevm.hostfs import HostFS

_TEMPLATE = os.path.join(utils.TOPDIR, "data", "bluevm", "bluevm-host.in")
_SCRIPT = os.path.join(utils.TOPDIR, "bluevm-host")
# The environment of root's children (section 5.1), as a literal
_FIXED_ENV = {"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
_PROLOGUE_START = "# --- blueVM privileged prologue:"
_PROLOGUE_END = "# --- end of blueVM privileged prologue ---"


def _tool_env(tmp_path, *tools, **kwargs):
    """make_env() with trusted tools in /usr/bin (and /usr/sbin -> bin)"""
    env = fakes.make_env(tmp_path, **kwargs)
    builder = fakes.SysfsBuilder(env.root, env)
    for name in tools or ("systemctl",):
        builder.tool(name)
    return env, builder


def _local(env, hostpath):
    return os.path.join(env.root, hostpath.lstrip("/"))


def _recorder(results=None):
    """A FakeRunner handler that records argv and returns exit 0"""
    calls = [] if results is None else results

    def handler(argv, _input_bytes):
        calls.append(list(argv))
        return fakes.command_result(argv)

    return handler, calls


###############
# resolve_tool #
###############


def test_bluevm_hostrun_resolve_tool(tmp_path):
    env, builder = _tool_env(tmp_path, "systemctl", "dracut")
    assert hostrun.resolve_tool(env, "systemctl") == "/usr/bin/systemctl"
    # Fedora's /usr/sbin -> bin
    assert env.hostfs.resolve("/usr/sbin/dracut") == "/usr/bin/dracut"
    # Links on the way are fine when every directory they pass through is
    # trusted, and the tool keeps its own name
    builder.mkdir("/usr/libexec/real")
    builder.write("/usr/libexec/real/lsinitrd.sh", "", mode=0o755)
    builder.symlink("/usr/bin/lsinitrd", "/usr/libexec/real/lsinitrd.sh")
    assert hostrun.resolve_tool(env, "lsinitrd") == "/usr/bin/lsinitrd"
    os.chmod(_local(env, "/usr/libexec"), 0o777)
    with pytest.raises(hostrun.ToolMissing, match="lsinitrd"):
        hostrun.resolve_tool(env, "lsinitrd")


def test_bluevm_hostrun_resolve_tool_fedora_links(tmp_path):
    # On Fedora restorecon and modprobe are links to programs that look at
    # argv[0]: the answer is the link, never the program
    env, _builder = _tool_env(tmp_path, "restorecon", "modprobe")
    for name, program in (("restorecon", "setfiles"), ("modprobe", "kmod")):
        assert os.readlink(_local(env, "/usr/bin/" + name)) == program
        assert env.hostfs.resolve("/usr/sbin/" + name) == "/usr/bin/" + program
        assert hostrun.resolve_tool(env, name) == "/usr/bin/" + name
        with pytest.raises(hostrun.ToolMissing, match=program):
            hostrun.resolve_tool(env, program)
        # The program is what has to be a trusted executable file
        for mode in (0o775, 0o757, 0o644):
            os.chmod(_local(env, "/usr/bin/" + program), mode)
            with pytest.raises(hostrun.ToolMissing, match=name):
                hostrun.resolve_tool(env, name)
        os.unlink(_local(env, "/usr/bin/" + program))
        with pytest.raises(hostrun.ToolMissing, match=name):
            hostrun.resolve_tool(env, name)


def test_bluevm_hostrun_resolve_tool_sbin_only(tmp_path):
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root)
    builder.mkdir("/usr/bin")
    builder.write("/usr/sbin/setfiles", fakes.FAKE_TOOL_SCRIPT % "setfiles", mode=0o755)
    builder.symlink("/usr/sbin/restorecon", "/usr/sbin/setfiles")
    assert hostrun.resolve_tool(env, "restorecon") == "/usr/sbin/restorecon"
    # A name in /usr/bin that is not trusted does not hide the good one
    builder.symlink("/usr/bin/restorecon", "/usr/bin/missing")
    assert hostrun.resolve_tool(env, "restorecon") == "/usr/sbin/restorecon"
    builder.mkdir("/srv/open", mode=0o777)
    builder.symlink("/srv/open/setfiles", "/usr/sbin/setfiles")
    builder.symlink("/usr/bin/restorecon", "/srv/open/setfiles")
    assert hostrun.resolve_tool(env, "restorecon") == "/usr/sbin/restorecon"


# Links that lead to a trusted program through one directory that others can
# write to: that directory, the links and the answer while it is trusted
_OPEN_DIRECTORIES = {
    "first": ("/usr/sbin", {"/usr/sbin/restorecon": "/usr/bin/setfiles"}, "/usr/sbin"),
    "middle": (
        "/srv/open",
        {"/usr/sbin/restorecon": "/srv/open/link", "/srv/open/link": "/usr/bin/setfiles"},
        "/usr/sbin",
    ),
    "above-the-middle": (
        "/srv/open",
        {"/usr/sbin/restorecon": "/srv/open/sub/link", "/srv/open/sub/link": "/usr/bin/setfiles"},
        "/usr/sbin",
    ),
    "last": ("/srv/open", {"/usr/sbin/restorecon": "/srv/open/setfiles"}, "/usr/sbin"),
    # A link to a directory, on the way to the program or to the tool itself
    "directory-link": (
        "/srv/open",
        {"/usr/sbin/restorecon": "/srv/open/bin/setfiles", "/srv/open/bin": "/usr/bin"},
        "/usr/sbin",
    ),
    "tool-dir-link": (
        "/srv/open",
        {
            "/usr/sbin": "/srv/open/bin",
            "/srv/open/bin": "/usr/real",
            "/usr/real/restorecon": "/usr/bin/setfiles",
        },
        "/usr/real",
    ),
}


@pytest.mark.parametrize("case", list(_OPEN_DIRECTORIES))
def test_bluevm_hostrun_resolve_tool_open_directory(tmp_path, case):
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root)
    directory, links, answer = _OPEN_DIRECTORIES[case]
    for path in ("/usr/bin/setfiles", "/srv/open/setfiles"):
        builder.write(path, "", mode=0o755)
    for path, target in links.items():
        builder.symlink(path, target)
    path = hostrun.resolve_tool(env, "restorecon")
    assert path == answer + "/restorecon"
    runner = fakes.FakeRunner(env, handlers={"restorecon": _recorder()[0]})
    runner.run([path, "-n", "-v", "/etc"])
    for mode in (0o777, 0o775, 0o757, 0o1777):
        os.chmod(_local(env, directory), mode)
        with pytest.raises(hostrun.ToolMissing, match="restorecon"):
            hostrun.resolve_tool(env, "restorecon")
        with pytest.raises(hostrun.ToolMissing, match="restorecon"):
            runner.run([path, "-n", "-v", "/etc"])
    assert len(runner.calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        "not-in-tools",
        "missing",
        "wrong-owner",
        "group-writable",
        "world-writable",
        "not-executable",
        "directory",
        "escaping-relative-link",
        "escaping-absolute-link",
        "untrusted-parent",
        "untrusted-grandparent",
        "untrusted-root",
    ],
)
def test_bluevm_hostrun_resolve_tool_refused(tmp_path, case):
    env, builder = _tool_env(tmp_path)
    name = "systemctl"
    tool = "/usr/bin/systemctl"
    if case == "not-in-tools":
        builder.tool("sh")
        name = "sh"
    elif case == "missing":
        name = "grubby"
    elif case == "wrong-owner":
        env.trusted_uid = os.getuid() + 1
    elif case == "group-writable":
        os.chmod(_local(env, tool), 0o775)
    elif case == "world-writable":
        os.chmod(_local(env, tool), 0o757)
    elif case == "not-executable":
        os.chmod(_local(env, tool), 0o644)
    elif case == "directory":
        builder.remove(tool)
        builder.mkdir(tool)
    elif case == "escaping-relative-link":
        builder.remove(tool)
        os.symlink("../../" * 8 + "bin/true", _local(env, tool))
    elif case == "escaping-absolute-link":
        builder.remove(tool)
        os.symlink("/usr/bin/true", _local(env, tool))
    elif case == "untrusted-parent":
        os.chmod(_local(env, "/usr/bin"), 0o777)
    elif case == "untrusted-grandparent":
        os.chmod(_local(env, "/usr"), 0o775)
    elif case == "untrusted-root":
        os.chmod(env.root, 0o757)
    try:
        with pytest.raises(hostrun.ToolMissing, match=name):
            hostrun.resolve_tool(env, name)
    finally:
        os.chmod(env.root, 0o755)


def test_bluevm_hostrun_tools():
    assert hostrun.TOOLS == {
        "grubby",
        "dracut",
        "lsinitrd",
        "modprobe",
        "systemctl",
        "restorecon",
        "rpm",
        "virtqemud",
        "libvirtd",
        "systemd-tmpfiles",
    }
    forbidden = {
        "setenforce",
        "setsebool",
        "chcon",
        "semanage",
        "mokutil",
        "grub2-mkconfig",
        "driverctl",
        "systemd-run",
        "sh",
        "bash",
        "env",
        "sudo",
        "pkexec",
    }
    assert not forbidden & hostrun.TOOLS


##########################
# The Runner template    #
##########################


def test_bluevm_hostrun_template_refuses_programs(tmp_path):
    forbidden = ["setenforce", "setsebool", "chcon", "semanage", "mokutil", "driverctl"]
    env, _builder = _tool_env(tmp_path, "systemctl", "sh", *forbidden)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    refused = [
        [],
        ["sh"],
        ["/bin/sh", "-c", "true"],
        ["/usr/bin/sh", "-c", "true"],
        ["systemctl", "is-active", "x"],
        ["/usr/sbin/systemctl", "is-active", "x"],
        [systemctl, "is-active", "x\0y"],
        [systemctl.encode(), "is-active"],
        [systemctl, 1],
    ]
    refused += [["/usr/bin/" + name] for name in forbidden]
    for argv in refused:
        with pytest.raises(hostrun.ToolMissing):
            env.runner.run(argv)
    assert env.runner.calls == []
    # A tuple works like a list
    assert env.runner.run((systemctl, "is-active", "virtqemud.socket")).stdout == "active\n"


def test_bluevm_hostrun_template_linked_tools(tmp_path):
    # The layout of Fedora: restorecon and modprobe are links, grubby is a
    # file. Each runs under its own name, which is argv[0] of the process
    env, _builder = _tool_env(tmp_path, "restorecon", "modprobe", "grubby")
    calls = [
        ["/usr/bin/restorecon", "-n", "-v", "/etc/kernel/cmdline"],
        ["/usr/bin/modprobe", "-R", "pci:v000010DEd00002482sv*sd*bc03sc*i*"],
        ["/usr/bin/grubby", "--info=ALL"],
    ]
    handler, simulated = _recorder()
    runner = fakes.FakeRunner(
        env, handlers={name: handler for name in ("restorecon", "modprobe", "grubby")}
    )
    popen, record = _fake_popen()
    real_runner = hostrun.RealRunner(env, popen=popen)
    for path, *args in calls:
        assert hostrun.resolve_tool(env, os.path.basename(path)) == path
        for each in (runner, real_runner):
            assert each.run([path] + args).argv == [path] + args
    assert simulated == calls
    assert [argv for argv, _kwargs in record["spawns"]] == calls
    # Neither the program behind a link nor another path to the tool runs
    for path in (
        "/usr/bin/setfiles",
        "/usr/bin/kmod",
        "/usr/sbin/restorecon",
        "/usr/sbin/modprobe",
        "/usr/bin/../bin/modprobe",
        "//usr/bin/modprobe",
        "/bin/modprobe",
    ):
        for each in (runner, real_runner):
            with pytest.raises(hostrun.ToolMissing, match="not an allowed tool"):
                each.run([path, "-R", "x"])
    assert len(simulated) == len(record["spawns"]) == len(calls)


def test_bluevm_hostrun_template_hook(tmp_path):
    env, builder = _tool_env(tmp_path)
    hook = hostrun.HOOK_PATH
    builder.write(hook, "#!/usr/bin/python3\n", mode=0o755)
    handler, calls = _recorder()
    runner = fakes.FakeRunner(env, handlers={"bluevm": handler})
    runner.run([hook, "--self-test"])
    assert calls == [[hook, "--self-test"]]
    # Only exactly this argv, and never as a mutating call
    for argv in (
        [hook],
        [hook, "--self-test", "x"],
        [hook, "prepare"],
        [hook + "x", "--self-test"],
    ):
        with pytest.raises(hostrun.ToolMissing):
            runner.run(argv)
    env.active_step = "step"
    with pytest.raises(hostrun.ToolMissing):
        runner.run([hook, "--self-test"], mutating=True)
    env.active_step = None
    # Wrong mode, owner or parent, or a link: not trusted
    for mode in (0o700, 0o775, 0o4755, 0o644):
        os.chmod(_local(env, hook), mode)
        with pytest.raises(hostrun.ToolMissing):
            runner.run([hook, "--self-test"])
    os.chmod(_local(env, hook), 0o755)
    env.trusted_uid = os.getuid() + 1
    with pytest.raises(hostrun.ToolMissing):
        runner.run([hook, "--self-test"])
    env.trusted_uid = os.getuid()
    os.chmod(_local(env, os.path.dirname(hook)), 0o777)
    with pytest.raises(hostrun.ToolMissing):
        runner.run([hook, "--self-test"])
    os.chmod(_local(env, os.path.dirname(hook)), 0o755)
    os.rename(_local(env, hook), _local(env, hook + ".real"))
    builder.symlink(hook, hook + ".real")
    with pytest.raises(hostrun.ToolMissing):
        runner.run([hook, "--self-test"])
    assert len(calls) == 1
    assert hostrun.resolve_hook(env) is None


def test_bluevm_hostrun_template_step_rule(tmp_path):
    env, _builder = _tool_env(tmp_path, "systemctl", "restorecon")
    systemctl = hostrun.resolve_tool(env, "systemctl")
    restorecon = hostrun.resolve_tool(env, "restorecon")
    handler, calls = _recorder()
    runner = fakes.FakeRunner(env, handlers={"restorecon": handler, "systemctl": handler})
    with pytest.raises(hostrun.HostChangeOutsideStep):
        runner.run([systemctl, "try-reload-or-restart", "virtqemud.socket"], mutating=True)
    # Labeling a store directory is bookkeeping, allowed outside a step
    for directory in hostrun.STORE_LABEL_DIRS:
        runner.run([restorecon, directory], mutating=True)
    for argv in (
        [restorecon, "/etc"],
        [restorecon, "-R", "/var/lib/bluevm"],
        [restorecon, "/var/lib/bluevm/"],
        [restorecon, "/var/lib/bluevm", "/etc"],
        [restorecon, "/var/lib/bluevm/x"],
        [systemctl, "/var/lib/bluevm"],
    ):
        with pytest.raises(hostrun.HostChangeOutsideStep):
            runner.run(argv, mutating=True)
    # Read-only calls need no step
    runner.run([restorecon, "-n", "-v", "/etc"])
    # Inside a step every allowed tool may change the host
    env.active_step = "step"
    runner.run([restorecon, "/etc"], mutating=True)
    assert calls == [[restorecon, d] for d in hostrun.STORE_LABEL_DIRS] + [
        [restorecon, "-n", "-v", "/etc"],
        [restorecon, "/etc"],
    ]


def test_bluevm_hostrun_template_fault_points(tmp_path):
    env, _builder = _tool_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    env.faults = fakes.FaultPlan(record=True)
    env.active_step = "step"
    env.phase = "apply"
    env.runner.run([systemctl, "is-active", "x"], check=False)
    env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.service"], mutating=True)
    command = systemctl + " try-reload-or-restart virtqemud.service"
    assert [(item["point"], item["path"]) for item in env.faults.passed] == [
        ("runner:before", command),
        ("runner:after", command),
    ]
    assert env.faults.passed[0]["active_step"] == "step"
    assert env.faults.passed[0]["phase"] == "apply"
    # Without a FaultPlan, fault points do nothing
    env.faults = None
    env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.socket"], mutating=True)


def test_bluevm_hostrun_template_package_managers(tmp_path, caplog):
    env, _builder = _tool_env(tmp_path, "grubby", "dracut", "systemctl")
    handler, calls = _recorder()
    runner = fakes.FakeRunner(env, handlers={"grubby": handler, "dracut": handler})
    grubby = hostrun.resolve_tool(env, "grubby")
    dracut = hostrun.resolve_tool(env, "dracut")
    systemctl = hostrun.resolve_tool(env, "systemctl")
    scans = []

    def busy():
        scans.append(1)
        return ["kernel-install"]

    env.package_scan = busy
    env.active_step = "step"
    # Only grubby and dracut ask; the apply phase fails before the call
    env.phase = "apply"
    for tool in (grubby, dracut):
        with pytest.raises(hostrun.PackageManagerBusy, match="kernel-install"):
            runner.run([tool, "--version"], mutating=True)
    assert not calls
    env.runner.run([systemctl, "try-reload-or-restart", "virtqemud.service"], mutating=True)
    runner.run([grubby, "--info=ALL"])
    assert len(scans) == 2
    # Elsewhere it is logged, and the call goes on. The user reads this line,
    # so it must not call dracut, kernel-install or grubby a package manager.
    env.phase = "undo"
    with caplog.at_level(logging.WARNING, logger="virtinst"):
        runner.run([grubby, "--update-kernel=ALL", "--args=x"], mutating=True)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["Programs that work on boot files run during undo: ['kernel-install']"]
    assert calls == [[grubby, "--info=ALL"], [grubby, "--update-kernel=ALL", "--args=x"]]
    # The default scan finds nothing
    env.package_scan = getattr(hostrun, "_nothing_busy")
    env.phase = "apply"
    runner.run([dracut, "--force"], mutating=True)


def test_bluevm_hostrun_template_timeouts(tmp_path):
    env, _builder = _tool_env(tmp_path, *sorted(hostrun.TOOLS))
    fakes.SysfsBuilder(env.root).write(hostrun.HOOK_PATH, "#!/usr/bin/python3\n", mode=0o755)
    seen = {}

    class Recording(hostrun.Runner):
        def _execute(self, argv, input_bytes, timeout):
            seen[os.path.basename(argv[0])] = timeout
            return fakes.command_result(argv)

    runner = Recording(env)
    for name in sorted(hostrun.TOOLS - {"systemd-tmpfiles"}):
        runner.run([hostrun.resolve_tool(env, name), "--version"])
    runner.run([hostrun.HOOK_PATH, "--self-test"])
    # The only command line that this tool gets
    env.active_step = "test"
    argv = [hostrun.resolve_tool(env, "systemd-tmpfiles"), "--create", hostrun.TMPFILES_CONF]
    runner.run(argv, mutating=True)
    assert seen == {
        "dracut": 900,
        "lsinitrd": 120,
        "systemctl": 150,
        "grubby": 60,
        "bluevm": 30,
        "rpm": hostrun.DEFAULT_TIMEOUT,
        "modprobe": hostrun.DEFAULT_TIMEOUT,
        "restorecon": hostrun.DEFAULT_TIMEOUT,
        "virtqemud": hostrun.DEFAULT_TIMEOUT,
        "libvirtd": hostrun.DEFAULT_TIMEOUT,
        "systemd-tmpfiles": hostrun.DEFAULT_TIMEOUT,
    }
    runner.run([hostrun.resolve_tool(env, "dracut"), "--version"], timeout=5)
    assert seen["dracut"] == 5


def test_bluevm_hostrun_tmpfiles_arguments(tmp_path):
    # systemd-tmpfiles can make, relabel and delete any path: it runs with
    # one pair of arguments only, as a change inside a step
    env, _builder = _tool_env(tmp_path, "systemd-tmpfiles")
    calls = []

    class Recording(hostrun.Runner):
        def _execute(self, argv, input_bytes, timeout):
            calls.append(argv)
            return fakes.command_result(argv)

    runner = Recording(env)
    tool, conf = hostrun.resolve_tool(env, "systemd-tmpfiles"), hostrun.TMPFILES_CONF
    assert conf == "/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf"
    refused = [
        [],
        ["--version"],
        ["--create"],
        ["--create", "/etc/tmpfiles.d/other.conf"],
        ["--create", conf, conf],
        ["--create", conf, "/etc/tmpfiles.d/other.conf"],
        ["--create", "--prefix=/", conf],
        ["--create", conf, "--prefix=/"],
        ["--prefix=/", "--create"],
        ["--create", "--remove", conf],
        ["--remove", conf],
        ["--clean", conf],
        ["--purge", conf],
        ["--create", conf + "/"],
        ["--create", os.path.dirname(conf) + "/./" + os.path.basename(conf)],
        [conf],
    ]
    env.active_step = "test"
    for arguments in refused:
        for mutating in (True, False):
            with pytest.raises(hostrun.ToolMissing, match="its arguments are not allowed"):
                runner.run([tool, *arguments], mutating=mutating)
    # It always is a change
    with pytest.raises(hostrun.ToolMissing, match="its arguments are not allowed"):
        runner.run([tool, "--create", conf])
    env.active_step = None
    with pytest.raises(hostrun.HostChangeOutsideStep):
        runner.run([tool, "--create", conf], mutating=True)
    assert not calls
    env.active_step = "test"
    runner.run([tool, "--create", conf], mutating=True)
    assert calls == [[tool, "--create", conf]]


def test_bluevm_hostrun_template_tripwire(tmp_path):
    calls = []

    class Recording(hostrun.Runner):
        def _execute(self, argv, input_bytes, timeout):
            calls.append(argv)
            return fakes.command_result(argv)

    link = tmp_path / "hostroot"
    link.symlink_to("/")
    for root in ("/", "//", str(link)):
        runner = Recording(types.SimpleNamespace(root=root))
        assert runner.touches_real_host()
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden):
                runner.run(["/usr/bin/systemctl", "is-active", "x"])
    assert not calls
    assert not Recording(types.SimpleNamespace(root=str(tmp_path))).touches_real_host()


def test_bluevm_hostrun_command_errors():
    result = hostrun.CommandResult(["/usr/bin/x", "a\x1bb"], 3, "out", " bad\x07\n", 1.5)
    assert repr(result) == "<CommandResult /usr/bin/x a\\x1bb: 3>"
    error = hostrun.CommandError(result)
    assert error.result is result
    assert str(error) == "/usr/bin/x a\\x1bb exited with status 3: bad\\x07"
    # A timeout has only the status of the signal that ended the command
    timeout = hostrun.CommandTimeout(result)
    assert isinstance(timeout, hostrun.CommandError)
    assert timeout.result is result
    assert str(timeout) == "/usr/bin/x a\\x1bb did not finish in time: bad\\x07"
    cancelled = hostrun.Cancelled(signal.SIGHUP)
    assert cancelled.signum == signal.SIGHUP
    assert str(cancelled) == "SIGHUP"
    assert hostrun.signal_name(signal.SIGINT) == "SIGINT"
    assert hostrun.signal_name(4242) == "4242"
    # Several lines, like those of a systemctl that cannot reload a unit
    result = hostrun.CommandResult(["/usr/bin/x"], 1, "", "x failed.\n \n See\ta \nor b.\n", None)
    assert str(hostrun.CommandError(result)).endswith(" status 1: x failed; See\\x09a; or b.")
    assert str(hostrun.CommandTimeout(result)).endswith(" in time: x failed; See\\x09a; or b.")
    # Empty stderr
    result = hostrun.CommandResult(["/usr/bin/x"], 1, "", None, None)
    assert str(hostrun.CommandError(result)) == "/usr/bin/x exited with status 1: "
    assert str(hostrun.CommandTimeout(result)) == "/usr/bin/x did not finish in time"


##############
# RealRunner #
##############


def _fake_popen(stdout=b"", stderr=b"", returncode=0, timeouts=0, kill_timeouts=0):
    """
    A recording stand-in for subprocess.Popen: the first ``timeouts``
    communicate() calls raise TimeoutExpired, wait() raises it
    ``kill_timeouts`` times
    """
    record = {"spawns": [], "communicate": [], "wait": [], "killed": 0}

    class FakeProcess:
        pid = 4242

        def __init__(self, argv, **kwargs):
            record["spawns"].append((argv, kwargs))
            self.returncode = None

        def communicate(self, input_bytes=None, timeout=None):
            record["communicate"].append((input_bytes, timeout))
            if len(record["communicate"]) <= timeouts:
                raise subprocess.TimeoutExpired("x", timeout)
            self.returncode = returncode
            return stdout, stderr

        def wait(self, timeout=None):
            record["wait"].append(timeout)
            if len(record["wait"]) <= kill_timeouts:
                raise subprocess.TimeoutExpired("x", timeout)
            self.returncode = -9
            return self.returncode

        def kill(self):
            record["killed"] += 1

    return FakeProcess, record


def test_bluevm_hostrun_real_runner_spawn(tmp_path):
    env, _builder = _tool_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    popen, record = _fake_popen(stdout=b"active\n", stderr=b"warn \xff\n")
    env.inherit_fds = (7,)

    def clock_moves(*args, **kwargs):
        env.sleep(2.5)
        return popen(*args, **kwargs)

    runner = hostrun.RealRunner(env, popen=clock_moves)
    assert not runner.touches_real_host()
    result = runner.run([systemctl, "is-active", "virtqemud.socket"])
    argv, kwargs = record["spawns"][0]
    assert argv == [systemctl, "is-active", "virtqemud.socket"]
    assert kwargs == {
        "shell": False,
        "close_fds": True,
        "pass_fds": (7,),
        "cwd": "/",
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": hostrun.FIXED_ENV,
        "start_new_session": True,
    }
    assert kwargs["env"] is not hostrun.FIXED_ENV
    # The fixed values of section 5.1: no directory a user could write to
    assert kwargs["env"] == _FIXED_ENV
    assert hostrun.FIXED_ENV == _FIXED_ENV
    assert hostrun.TOOL_DIRS == ("/usr/bin", "/usr/sbin")
    assert record["communicate"] == [(None, hostrun.TIMEOUTS["systemctl"])]
    assert result.stdout == "active\n"
    assert result.stderr == "warn \ufffd\n"
    assert result.returncode == 0
    assert result.duration == 2.5
    assert result.argv == argv

    # Input goes through a pipe
    runner.run([systemctl, "is-active", "x"], input_bytes=b"data")
    assert record["spawns"][1][1]["stdin"] == subprocess.PIPE
    assert record["communicate"][1] == (b"data", hostrun.TIMEOUTS["systemctl"])


def test_bluevm_hostrun_real_runner_output_cap(tmp_path):
    env, _builder = _tool_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    big = b"x" * (hostrun.OUTPUT_CAP + 10)
    popen, _record = _fake_popen(stdout=big, stderr=big)
    result = hostrun.RealRunner(env, popen=popen).run([systemctl, "show"])
    assert len(result.stdout) == hostrun.OUTPUT_CAP
    assert len(result.stderr) == hostrun.OUTPUT_CAP
    assert hostrun.OUTPUT_CAP == 4 << 20


def test_bluevm_hostrun_real_runner_status(tmp_path):
    env, _builder = _tool_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    popen, _record = _fake_popen(stdout=b"inactive\n", stderr=b"oops\n", returncode=3)
    runner = hostrun.RealRunner(env, popen=popen)
    with pytest.raises(hostrun.CommandError) as error:
        runner.run([systemctl, "is-active", "x"])
    assert error.value.result.returncode == 3
    assert error.value.result.stdout == "inactive\n"
    result = runner.run([systemctl, "is-active", "x"], check=False)
    assert (result.returncode, result.stderr) == (3, "oops\n")


@pytest.mark.parametrize("kill_timeouts", [0, 1, 2])
def test_bluevm_hostrun_real_runner_timeout(tmp_path, monkeypatch, kill_timeouts):
    env, _builder = _tool_env(tmp_path, "dracut")
    dracut = hostrun.resolve_tool(env, "dracut")
    timeouts = 2 if kill_timeouts == 2 else 1
    popen, record = _fake_popen(
        stdout=b"partial", timeouts=timeouts, kill_timeouts=min(kill_timeouts, 1)
    )
    killpg = []

    def fake_killpg(pid, signum):
        killpg.append((pid, signum))
        if kill_timeouts == 1 and signum == signal.SIGKILL:
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", fake_killpg)
    with pytest.raises(hostrun.CommandTimeout) as error:
        hostrun.RealRunner(env, popen=popen).run([dracut, "--force"], timeout=7)
    assert record["communicate"][0] == (None, 7)
    if kill_timeouts == 0:
        # SIGKILL follows even when the leader ended: the group may live on
        assert killpg == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
        assert record["wait"] == [hostrun.KILL_GRACE_SECONDS]
        assert error.value.result.stdout == "partial"
    elif kill_timeouts == 1:
        assert killpg == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
        assert record["wait"] == [hostrun.KILL_GRACE_SECONDS]
        assert record["communicate"][1] == (None, hostrun.KILL_GRACE_SECONDS)
    else:
        # The output cannot be collected either: kill and reap, no output
        assert record["killed"] == 1
        assert error.value.result.stdout == ""
    assert isinstance(error.value, hostrun.CommandError)


def test_bluevm_hostrun_real_runner_tripwire(tmp_path, monkeypatch):
    env = fakes.make_env(tmp_path)
    spawned = []
    monkeypatch.setattr(subprocess.Popen, "_execute_child", lambda *args: spawned.append(args))
    for target in (env, types.SimpleNamespace(root="/")):
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden):
                hostrun.RealRunner(target)
    # An injected spawn on the real root is refused too
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostrun.HostAccessForbidden):
            hostrun.RealRunner(types.SimpleNamespace(root="/"), popen=subprocess.Popen)
    assert not spawned


def test_bluevm_hostrun_real_runner_child(tmp_path):
    # A real child through the injected spawn: the exit status, the working
    # directory, the environment and the new session reach it (S-NF-08)
    env, _builder = _tool_env(tmp_path)
    systemctl = hostrun.resolve_tool(env, "systemctl")
    state = (
        "import json, os; print(json.dumps({'cwd': os.getcwd(), "
        "'environ': dict(os.environ), 'sid': os.getsid(0), 'pid': os.getpid()}))"
    )

    def child(code):
        def popen(_argv, **kwargs):
            return subprocess.Popen([sys.executable, "-c", code], **kwargs)

        return popen

    runner = hostrun.RealRunner(env, popen=child("raise SystemExit(1)"))
    with pytest.raises(hostrun.CommandError) as error:
        runner.run([systemctl, "is-active", "x"])
    assert error.value.result.returncode == 1
    result = hostrun.RealRunner(env, popen=child(state)).run([systemctl, "show"])
    dump = json.loads(result.stdout)
    assert dump["cwd"] == "/"
    assert dump["environ"] == _FIXED_ENV
    assert dump["sid"] == dump["pid"]


###########
# HostEnv #
###########


def _fields(tmp_path):
    root = os.path.join(tmp_path, "root")
    os.makedirs(root, exist_ok=True)
    return fakes.fake_env_fields(root)


def test_bluevm_hostrun_hostenv_fields(tmp_path, capsys):
    fields = _fields(tmp_path)
    env = hostrun.HostEnv(**fields)
    for name, value in fields.items():
        assert getattr(env, name) is value
    assert set(hostrun.HOST_TOUCHING_FIELDS) < set(hostrun.FIELDS)
    assert len(set(hostrun.FIELDS)) == len(hostrun.FIELDS) == 35
    assert "root" in hostrun.HOST_TOUCHING_FIELDS
    # Internal state starts empty
    assert (env.active_step, env.phase, env.cancel, env.inherit_fds) == (None, None, None, ())
    assert env.cancel_note is None
    assert env.frozen is None
    assert not env.package_scan()
    assert env.faults is None
    # Without a command line nobody reads the progress
    env.progress("text", once=True)
    env.progress("text", first=True)
    assert capsys.readouterr() == ("", "")
    with pytest.raises(TypeError, match="Unknown HostEnv fields: color, size"):
        hostrun.HostEnv(color="blue", size=1, **fields)


@pytest.mark.parametrize("name", hostrun.HOST_TOUCHING_FIELDS)
def test_bluevm_hostrun_hostenv_missing_field(tmp_path, name):
    fields = _fields(tmp_path)
    del fields[name]
    with fakes.expect_violations("HostAccessForbidden"):
        with pytest.raises(hostrun.HostAccessForbidden, match=name):
            hostrun.HostEnv(**fields)


def test_bluevm_hostrun_hostenv_host_root(tmp_path, monkeypatch):
    link = tmp_path / "hostroot"
    link.symlink_to("/")
    (tmp_path / "dir").mkdir()
    monkeypatch.chdir(tmp_path)
    for root in ("/", "//", "/..", str(link), str(tmp_path / "dir") + "/../" * 64, "hostroot"):
        fields = _fields(tmp_path)
        fields["root"] = root
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden, match="is the real host"):
                hostrun.HostEnv(**fields)
    # An empty or relative root follows the cwd in every os.path.join(),
    # wherever the cwd is later
    for root in ("", "relative/root", "dir", "."):
        fields = _fields(tmp_path)
        fields["root"] = root
        with fakes.expect_violations("HostAccessForbidden"):
            with pytest.raises(hostrun.HostAccessForbidden, match="not absolute"):
                hostrun.HostEnv(**fields)


def test_bluevm_hostrun_hostenv_defaults_outside_tests(tmp_path, monkeypatch):
    # With the tripwire off, left-out fields get their production
    # defaults; only defaults that touch nothing are used here
    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    fields = _fields(tmp_path)
    for name in ("hostfs", "log_path", "code_dir", "packaged_hook_path", "environ"):
        del fields[name]
    env = hostrun.HostEnv(euid=0, **fields)
    assert isinstance(env.hostfs, HostFS)
    assert env.hostfs.root == env.root
    assert env.log_path == hostrun.LOG_PATH
    assert env.code_dir == utils.TOPDIR
    assert env.packaged_hook_path == utils.TOPDIR + "/virtinst/bluevm/qemuhook.py"
    assert env.environ is os.environ
    assert env.clock().tzinfo is not None
    assert len(env.rand_hex(16)) == 32
    assert env.rand_hex(16) != env.rand_hex(16)
    assert env.stdin is sys.stdin
    assert env.call_with_deadline is hostrun.call_with_deadline
    assert hostrun.HostEnv(euid=1000, **fields).log_path is None


def test_bluevm_hostrun_lazy_seams(tmp_path, monkeypatch):
    made = []

    def lazy_module(name):
        made.append(name)
        return types.SimpleNamespace(
            HostWriter=lambda env, faults: ("writer", env, faults),
            SELinuxLabeler=lambda env: ("labeler", env),
            PoolIO=lambda root: ("pool_io", root),
            Ledger=lambda root: ("ledger", root),
        )

    monkeypatch.setattr(hostrun, "_lazy_module", lazy_module)
    fields = _fields(tmp_path)
    fields["faults"] = fakes.FaultPlan()
    env = hostrun.HostEnv(**fields)
    assert not made
    assert env.writer == ("writer", env, fields["faults"])
    assert env.writer is env.writer
    assert env.labeler == ("labeler", env)
    assert env.pool_io == ("pool_io", env.root)
    assert env.ledger == ("ledger", env.root)
    assert made == ["hostwrite", "hostwrite", "qemuhook", "qemuhook"]
    env.writer = "replaced"
    assert env.writer == "replaced"
    # Given fields are used as they are
    fields["ledger"] = "given"
    assert hostrun.HostEnv(**fields).ledger == "given"


def test_bluevm_hostrun_no_late_modules_at_import():
    # hostrun imports neither hostwrite, qemuhook nor txn at module level
    # (T-NF-06): their slices come later
    with open(
        os.path.join(utils.TOPDIR, "virtinst", "bluevm", "hostrun.py"), encoding="utf-8"
    ) as f:
        tree = ast.parse(f.read())
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names.update(alias.name for alias in node.names)
    assert not names & {"hostwrite", "qemuhook", "txn", "gi", "gi.repository"}


def test_bluevm_hostrun_requested_by_uid(tmp_path):
    env = fakes.make_env(tmp_path, euid=1000)
    cases = [
        ({}, 1000),
        ({"PKEXEC_UID": "0"}, 0),
        ({"PKEXEC_UID": "1001"}, 1001),
        ({"SUDO_UID": "1002"}, 1002),
        ({"PKEXEC_UID": "1001", "SUDO_UID": "1002"}, 1001),
        ({"PKEXEC_UID": "junk", "SUDO_UID": "1002"}, 1002),
        ({"PKEXEC_UID": "12a"}, 1000),
        ({"PKEXEC_UID": ""}, 1000),
        ({"PKEXEC_UID": "-1"}, 1000),
        ({"PKEXEC_UID": " 12"}, 1000),
        ({"PKEXEC_UID": "\uff11\uff12"}, 1000),
        ({"SUDO_UID": "\u0661"}, 1000),
        ({"PKEXEC_UID": "1" * 10}, int("1" * 10)),
        ({"PKEXEC_UID": "1" * 11}, 1000),
    ]
    for environ, expected in cases:
        env.environ = environ
        assert env.requested_by_uid() == expected, environ


def test_bluevm_hostrun_cancel(tmp_path):
    env = fakes.make_env(tmp_path)
    env.check_cancel()
    env.cancel = signal.SIGQUIT
    with pytest.raises(hostrun.Cancelled, match="SIGQUIT") as error:
        env.check_cancel()
    assert error.value.signum == signal.SIGQUIT


def test_bluevm_hostrun_printable():
    assert hostrun.printable("plain text \u00e9 \u4e2d") == "plain text \u00e9 \u4e2d"
    assert hostrun.printable("\x1b[31mred") == "\\x1b[31mred"
    assert hostrun.printable("a\nb\tc\r\x00\x7f\x85") == "a\\x0ab\\x09c\\x0d\\x00\\x7f\\x85"
    assert hostrun.printable("\u202eevil\u200b") == "\\u202eevil\\u200b"
    assert hostrun.printable("\U000e0041") == "\\U000e0041"
    assert hostrun.printable(42) == "42"


def test_bluevm_hostrun_call_with_deadline():
    event = threading.Event()
    with pytest.raises(hostrun.LibvirtTimeout, match="0.05 s"):
        hostrun.call_with_deadline(event.wait, 0.05)
    workers = [thread for thread in threading.enumerate() if thread.name == "bluevm-host-libvirt"]
    assert workers
    assert all(thread.daemon for thread in workers)
    event.set()
    for thread in workers:
        thread.join(5)
    assert hostrun.call_with_deadline(lambda: 42, 5) == 42
    with pytest.raises(KeyError):
        hostrun.call_with_deadline(lambda: {}["missing"], 5)
    assert hostrun.LIBVIRT_DEADLINE_SECONDS == 60


###########################
# The tripwire matrix     #
###########################


@pytest.mark.parametrize("variable", ["VIRTINST_TEST_SUITE", "PYTEST_CURRENT_TEST"])
@pytest.mark.parametrize("name", [name for name, _prepare in fakes.HOST_DEFAULTS])
def test_bluevm_hostrun_tripwire_matrix(tmp_path, monkeypatch, name, variable):
    # Every production default that would reach the host raises before any
    # host access, with either variable alone arming the tripwire (T-03)
    call = dict(fakes.HOST_DEFAULTS)[name](tmp_path)
    other = "PYTEST_CURRENT_TEST" if variable == "VIRTINST_TEST_SUITE" else "VIRTINST_TEST_SUITE"
    monkeypatch.setenv(variable, os.environ.get(variable, "1"))
    monkeypatch.delenv(other, raising=False)
    assert hostfs.tripwire_armed()
    # The hook imports nothing of virtinst, so it has a class of its own
    hook = name in fakes.HOOK_DEFAULTS
    tripwire = fakes.qemuhook.HookTripwire if hook else hostrun.HostAccessForbidden
    error = None
    with fakes.expect_violations(tripwire.__name__):
        with pytest.MonkeyPatch.context() as patch:
            recorder = fakes.HostAccessRecorder(patch)
            try:
                call()
            except tripwire as e:
                error = e
    assert isinstance(error, RuntimeError)
    assert not recorder.calls


def test_bluevm_hostrun_tripwire_matrix_entries():
    names = [name for name, _prepare in fakes.HOST_DEFAULTS]
    assert len(names) == len(set(names))
    for field in hostrun.HOST_TOUCHING_FIELDS:
        assert "HostEnv without %s" % field in names
    for name in (
        "HostFS('/')",
        "RealRunner on a fake root",
        "RealRunner on root /",
        "HostEnv on root /",
        "SystemNSS",
        "SystemNSS.user_by_uid on the class",
        "SystemNSS.user_by_name on the class",
        "SystemNSS.group on the class",
        "SelinuxfsAccess access",
        "SelinuxfsAccess create",
        "SelinuxfsAccess access with the real transact",
        "SelinuxfsAccess create with the real transact",
        "SelinuxfsAccess with the real HostFS",
        "SelinuxfsAccess on root /",
        "rpm lock",
        "inhibitor",
        "connect",
        "disk_free",
        "SystemFilesystems",
        "SystemFilesystems.identify on the class",
        "SystemFilesystems.freeze on the class",
        "SystemFilesystems.thaw on the class",
        "SystemFilesystems.sync on the class",
    ):
        assert name in names


def test_bluevm_hostrun_recorder_covers(tmp_path, monkeypatch):
    # The shim of the matrix refuses every kind of call that could reach
    # the host, before the real function runs. Stubs first all the same, so
    # that nothing here could reach the real host if the shim regressed.
    import ctypes
    import grp
    import pwd
    import socket

    import libvirt

    stubbed = []

    def stub(*args, **_kwargs):
        stubbed.append(args)

    for module, prefix in ((pwd, "getpw"), (grp, "getgr")):
        for name in dir(module):
            if name.startswith(prefix):
                monkeypatch.setattr(module, name, stub)
    monkeypatch.setattr(socket, "socket", stub)
    for name in ("open", "openReadOnly", "openAuth"):
        monkeypatch.setattr(libvirt, name, stub)
    monkeypatch.setattr(cli, "getConnection", stub)
    monkeypatch.setattr(fcntl, "ioctl", stub)
    monkeypatch.setattr(ctypes, "CDLL", stub)
    path = tmp_path / "file"
    path.write_text("x")
    (tmp_path / "link").symlink_to("file")
    cwd = os.getcwd()
    calls = [
        ("builtins.open", lambda: open(path, encoding="utf-8")),
        ("io.open", lambda: io.open(path, encoding="utf-8")),
        ("os.open", lambda: os.open(path, os.O_RDONLY)),
        ("os.stat", lambda: os.stat(path)),
        ("os.lstat", lambda: os.lstat(path)),
        ("os.statvfs", lambda: os.statvfs(tmp_path)),
        ("os.listdir", lambda: os.listdir(tmp_path)),
        ("os.scandir", lambda: os.scandir(tmp_path)),
        ("os.readlink", lambda: os.readlink(tmp_path / "link")),
        ("os.getxattr", lambda: os.getxattr(path, "user.bluevm")),
        ("os.access", lambda: os.access(path, os.R_OK)),
        ("os.chdir", lambda: os.chdir(cwd)),
        ("fcntl.ioctl", lambda: fcntl.ioctl(0, 0)),
        ("ctypes.CDLL", lambda: ctypes.CDLL(None)),
        ("pwd.getpwuid", lambda: pwd.getpwuid(0)),
        ("pwd.getpwnam", lambda: pwd.getpwnam("root")),
        ("grp.getgrgid", lambda: grp.getgrgid(0)),
        ("grp.getgrnam", lambda: grp.getgrnam("root")),
        ("socket.socket", lambda: socket.socket()),  # pylint: disable=unnecessary-lambda
        ("libvirt.open", lambda: libvirt.open("test:///default")),
        ("libvirt.openReadOnly", lambda: libvirt.openReadOnly("test:///default")),
        ("libvirt.openAuth", lambda: libvirt.openAuth("test:///default", [], 0)),
        ("virtinst.cli.getConnection", lambda: cli.getConnection("test:///default")),
        (
            "Popen._execute_child",
            lambda: subprocess.run([sys.executable, "-c", "pass"], check=False),
        ),
        ("import", lambda: __import__("gi.repository")),
    ]
    refused = []
    with fakes.expect_violations("host-access"):
        with pytest.MonkeyPatch.context() as patch:
            recorder = fakes.HostAccessRecorder(patch)
            for _label, call in calls:
                try:
                    call()
                except AssertionError as e:
                    refused.append(str(e))
    assert [label for label, _args in recorder.calls] == [label for label, _call in calls]
    assert refused == [
        "HostAccessRecorder: %s would reach the host" % label for label, _call in calls
    ]
    assert ("import", "gi.repository") in recorder.calls
    assert ("virtinst.cli.getConnection", ("test:///default",)) in recorder.calls
    # Not even the stubs ran
    assert not stubbed
    # The calls of this test stopped being recorded with the shim
    count = len(recorder.calls)
    os.stat(path)
    assert len(recorder.calls) == count


def test_bluevm_hostrun_recorder_fails_closed(monkeypatch):
    # A tripwire that regressed: the shim refuses the host access itself,
    # so the matrix fails without connecting to the real libvirt
    reached = []
    monkeypatch.setattr(cli, "getConnection", lambda *args: reached.append(args))
    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    error = None
    with fakes.expect_violations("host-access"):
        with pytest.MonkeyPatch.context() as patch:
            recorder = fakes.HostAccessRecorder(patch)
            try:
                hostrun.connect_system()
            except AssertionError as e:
                error = str(e)
    assert error == "HostAccessRecorder: virtinst.cli.getConnection would reach the host"
    assert recorder.calls == [("virtinst.cli.getConnection", ("qemu:///system",))]
    assert not reached


def test_bluevm_hostrun_connect_system_uri(monkeypatch):
    # The production connect opens qemu:///system and nothing else: no
    # environment variable can name another URI (section 10)
    calls = []

    def get_connection(*args, **kwargs):
        calls.append((args, kwargs))
        return "conn"

    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    monkeypatch.setattr(cli, "getConnection", get_connection)
    for variable in ("LIBVIRT_DEFAULT_URI", "VIRSH_DEFAULT_CONNECT_URI"):
        monkeypatch.setenv(variable, "test:///default")
    assert hostrun.connect_system() == "conn"
    assert calls == [(("qemu:///system",), {})]
    assert hostrun.SYSTEM_URI == "qemu:///system"


#########################
# Signals and process   #
#########################


def test_bluevm_hostrun_signal_guard(monkeypatch):
    watched = hostrun.CANCEL_SIGNALS + hostrun.IGNORED_SIGNALS
    assert set(hostrun.CANCEL_SIGNALS) == {
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGHUP,
        signal.SIGQUIT,
    }
    assert set(hostrun.IGNORED_SIGNALS) == {signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU}
    handlers = {signum: "old-%d" % signum for signum in watched}
    calls = []

    def fake_signal(signum, handler):
        calls.append((signum, handler))
        old = handlers[signum]
        handlers[signum] = handler
        return old

    monkeypatch.setattr(signal, "getsignal", lambda signum: handlers[signum])
    monkeypatch.setattr(signal, "signal", fake_signal)
    said = []
    env = types.SimpleNamespace(cancel=None, cancel_note=None)
    env.progress = lambda text, once: said.append((text, once))
    with hostrun.SignalGuard(env) as guard:
        for signum in hostrun.IGNORED_SIGNALS:
            assert handlers[signum] == signal.SIG_IGN
        for signum in hostrun.CANCEL_SIGNALS:
            assert callable(handlers[signum])
        # A signal only sets the flag; Cancelled comes from check_cancel()
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert env.cancel == signal.SIGTERM
        handlers[signal.SIGINT](signal.SIGINT, None)
        assert env.cancel == signal.SIGINT
        assert guard.env is env
        # A command that runs to its end all the same has a line about that
        assert not said
        env.cancel_note = "wait"
        handlers[signal.SIGHUP](signal.SIGHUP, None)
        assert said == [("wait", True)]
    assert handlers == {signum: "old-%d" % signum for signum in watched}
    # Restored in reverse order
    restored = calls[len(watched) :]
    assert restored == [(signum, "old-%d" % signum) for signum in reversed(watched)]


def test_bluevm_hostrun_process_setup(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "chdir", calls.append)
    hostrun.process_setup(types.SimpleNamespace(privileged=False))
    assert not calls
    hostrun.process_setup(types.SimpleNamespace(privileged=True))
    assert calls == ["/"]


###########
# Logging #
###########


def test_bluevm_hostrun_open_log(tmp_path):
    path = str(tmp_path / "bluevm-host.log")
    uid = os.getuid()
    old = os.umask(0o002)
    try:
        with hostrun.open_log(path, uid) as f:
            f.write("first\n")
        os.chmod(path, 0o644)
        with hostrun.open_log(path, uid) as f:
            f.write("second\n")
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    with open(path, encoding="utf-8") as f:
        assert f.read() == "first\nsecond\n"
    # Another owner than the trusted one
    with pytest.raises(OSError) as error:
        hostrun.open_log(path, uid + 1)
    assert error.value.errno == errno.EPERM
    # A symlink at the path is refused and its target stays untouched
    target = tmp_path / "target"
    target.write_text("keep\n")
    link = tmp_path / "link.log"
    link.symlink_to(target)
    with pytest.raises(OSError) as error:
        hostrun.open_log(str(link), uid)
    assert error.value.errno == errno.ELOOP
    assert target.read_text() == "keep\n"
    # Rotation: more than 4 MiB moves the log to <path>.1
    with open(path, "w", encoding="utf-8") as f:
        f.write("x" * hostrun.LOG_ROTATE_BYTES)
    with hostrun.open_log(path, uid) as f:
        f.write("y\n")
    assert not os.path.exists(path + ".1")
    with hostrun.open_log(path, uid) as f:
        f.write("new\n")
    assert os.path.getsize(path + ".1") == hostrun.LOG_ROTATE_BYTES + 2
    with open(path, encoding="utf-8") as f:
        assert f.read() == "new\n"
    assert hostrun.LOG_ROTATE_BYTES == 4 << 20


@pytest.mark.parametrize(("debug", "quiet"), [(False, False), (True, False), (False, True)])
def test_bluevm_hostrun_privileged_logging(tmp_path, debug, quiet):
    path = str(tmp_path / "bluevm-host.log")
    env = fakes.make_env(tmp_path, log_path=path)
    before = (log.handlers[:], log.level, logging.getLogger().handlers[:], sys.excepthook)
    with hostrun.restored_logging():
        hostrun.setup_logging(env, debug=debug, quiet=quiet)
        log.debug("debug line")
        log.warning("warning line")
        log.error("error line")
        handlers = log.handlers[:]
    after = (log.handlers[:], log.level, logging.getLogger().handlers[:], sys.excepthook)
    assert after == before
    # The log file was closed with its handler
    files = [h for h in handlers if isinstance(h, getattr(hostrun, "_LogFileHandler"))]
    assert len(files) == 1
    assert files[0].stream.closed
    with open(path, encoding="utf-8") as f:
        text = f.read()
    for line in ("debug line", "warning line", "error line"):
        assert line in text
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    stderr = env.stderr.getvalue()
    assert ("debug line" in stderr) == debug
    assert ("warning line" in stderr) == (not quiet)
    assert "error line" in stderr


def test_bluevm_hostrun_unprivileged_logging(tmp_path, monkeypatch):
    # Without root, virt-install's per-user logging; the test suite keeps it
    # off disk, and restored_logging() also restores cli's global state
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    env = fakes.make_env(tmp_path, euid=1000)
    state = cli.get_global_state()
    before = (log.handlers[:], log.level, logging.getLogger().handlers[:], sys.excepthook)
    with hostrun.restored_logging():
        hostrun.setup_logging(env, debug=False, quiet=True)
        assert cli.get_global_state().quiet
        assert log.handlers != before[0]
    assert cli.get_global_state() is state
    assert (log.handlers[:], log.level, logging.getLogger().handlers[:], sys.excepthook) == before
    assert not os.path.exists(tmp_path / "cache")


##################################
# Production defaults (no host)  #
##################################


@contextlib.contextmanager
def _log_messages():
    """(level, message) of every record that virtinst's log gets inside the block"""
    messages = []

    class Handler(logging.Handler):
        def emit(self, record):
            messages.append((record.levelno, record.getMessage()))

    handler = Handler(logging.DEBUG)
    level = log.level
    log.setLevel(logging.DEBUG)
    log.addHandler(handler)
    try:
        yield messages
    finally:
        log.removeHandler(handler)
        log.setLevel(level)


def _rpm_answer(stdout, returncode=0):
    """A FakeRunner handler: rpm --eval prints ``stdout``"""

    def handler(argv, _input_bytes):
        return fakes.command_result(argv, returncode, stdout)

    return handler


def test_bluevm_hostrun_rpm_lock(tmp_path, monkeypatch):
    # RpmLock over a fake root, with the tripwire switched off for it
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.tool("rpm")
    builder.rpm_lock_file()
    lock_path = fakes.FakeRpm.LOCK_PATH
    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    locks = []
    real_lockf = fcntl.lockf

    def recording_lockf(fd, operation):
        locks.append((os.fstat(fd).st_ino, operation))
        return real_lockf(fd, operation)

    monkeypatch.setattr(fcntl, "lockf", recording_lockf)
    with hostrun.RpmLock(env) as lock:
        assert getattr(lock, "_fd") is not None
    assert getattr(lock, "_fd") is None
    inode = os.lstat(builder.local(lock_path)).st_ino
    assert locks == [(inode, fcntl.LOCK_EX | fcntl.LOCK_NB)]
    assert env.runner.calls == [["/usr/bin/rpm", "--eval", "%{_rpmlock_path}"]]

    def busy(_fd, _operation):
        raise OSError(errno.EAGAIN, "busy")

    def broken(_fd, _operation):
        raise OSError(errno.EBADF, "broken")

    monkeypatch.setattr(fcntl, "lockf", busy)
    with pytest.raises(hostrun.PackageManagerBusy, match=lock_path):
        with hostrun.RpmLock(env):
            pass
    monkeypatch.setattr(fcntl, "lockf", broken)
    with pytest.raises(OSError, match="broken"):
        with hostrun.RpmLock(env):
            pass

    # No usable lock: logged, and the run goes on without it. lockf()
    # stays "busy", so reaching it would raise.
    monkeypatch.setattr(fcntl, "lockf", busy)
    real_fstat = os.fstat

    def other_owner(fd):
        values = list(real_fstat(fd)[:10])
        values[4] += 1
        return os.stat_result(values)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", other_owner)
        with hostrun.RpmLock(env):
            pass
    # Each refused answer names a root-owned file (or a directory) of the
    # fake root, so only the path check keeps the busy lock from raising
    builder.write("/tmp/rpm.lock", "")
    builder.write("/etc/x", "")
    builder.mkdir("/var/lib/rpm")
    for answer in ("/tmp/rpm.lock", "/var/lib/rpm/../../../etc/x", "", "/var/lib/rpm"):
        env.runner = fakes.FakeRunner(env, handlers={"rpm": _rpm_answer(answer + "\n")})
        with _log_messages() as messages:
            with hostrun.RpmLock(env):
                pass
        warnings = [text for level, text in messages if level >= logging.WARNING]
        assert warnings == ["No usable rpm lock path; continuing without the rpm lock"], answer
    env.runner = fakes.FakeRunner(env, handlers={"rpm": _rpm_answer(lock_path + "\n", 1)})
    with hostrun.RpmLock(env):
        pass
    # Under /var/lib/rpm too, the path rpm prints
    builder.write("/var/lib/rpm/.rpm.lock", "")
    env.runner = fakes.FakeRunner(env, handlers={"rpm": _rpm_answer("/var/lib/rpm/.rpm.lock\n")})
    with pytest.raises(hostrun.PackageManagerBusy, match="/var/lib/rpm/.rpm.lock"):
        with hostrun.RpmLock(env):
            pass
    env.runner = fakes.FakeRunner(env)
    # A FIFO, a symlink and a missing file
    builder.remove(lock_path)
    os.mkfifo(builder.local(lock_path))
    with hostrun.RpmLock(env):
        pass
    builder.remove(lock_path)
    builder.write("/usr/lib/sysimage/rpm/real.lock", "")
    builder.symlink(lock_path, "/usr/lib/sysimage/rpm/real.lock")
    with hostrun.RpmLock(env):
        pass
    builder.remove(lock_path)
    with hostrun.RpmLock(env):
        pass


def test_bluevm_hostrun_selinuxfs_access(tmp_path):
    root = tmp_path / "root"
    builder = fakes.SysfsBuilder(root)
    builder.write("/sys/fs/selinux/class/file/index", "6\n")
    builder.write("/sys/fs/selinux/class/file/perms/read", "1\n")
    builder.write("/sys/fs/selinux/class/file/perms/open", "2\n")
    builder.write("/sys/fs/selinux/class/file/perms/execute", "3\n")
    requests = []
    answers = {}

    def transact(path, request):
        requests.append((path, request))
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    query = hostrun.SelinuxfsAccess(HostFS(str(root)), transact)
    answers["/sys/fs/selinux/access"] = b"3 ffffffff 0 ffffffff 17 0"
    decision = query.access("u:r:a_t:s0", "u:r:b_t:s0", "file", ["read", "open", "execute"])
    assert decision.allowed is False
    assert decision.denied == ("execute",)
    assert decision.permissive is False
    assert requests[-1] == ("/sys/fs/selinux/access", b"u:r:a_t:s0 u:r:b_t:s0 6")
    answers["/sys/fs/selinux/access"] = b"7 ffffffff 0 ffffffff 17 1"
    decision = query.access("a", "b", "file", ["read", "open", "execute"])
    assert decision.allowed
    assert decision.permissive
    assert "permissive=True" in repr(decision)
    # Errors give None: an unknown class or permission, a short answer
    assert query.access("a", "b", "dir", ["read"]) is None
    assert query.access("a", "b", "file", ["write"]) is None
    answers["/sys/fs/selinux/access"] = b"7"
    assert query.access("a", "b", "file", ["read"]) is None
    answers["/sys/fs/selinux/access"] = OSError(errno.EINVAL, "invalid")
    assert query.access("a", "b", "file", ["read"]) is None

    answers["/sys/fs/selinux/create"] = b"u:r:c_t:s0\0"
    assert query.create("a", "b", "file") == "u:r:c_t:s0"
    assert requests[-1] == ("/sys/fs/selinux/create", b"a b 6")
    answers["/sys/fs/selinux/create"] = b"\0"
    assert query.create("a", "b", "file") is None
    answers["/sys/fs/selinux/create"] = OSError(errno.EACCES, "denied")
    assert query.create("a", "b", "file") is None
    assert query.create("a", "b", "dir") is None


def test_bluevm_hostrun_statvfs_free(tmp_path, monkeypatch):
    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    space = hostrun.statvfs_free(str(tmp_path), "/")
    assert 0 <= space.free <= space.total
    assert space.total > 0
    assert space.reserved >= 0

    def statvfs(path):
        asked.append(path)
        return types.SimpleNamespace(
            f_bavail=25, f_bfree=free, f_blocks=9000, f_files=files, f_bsize=1, f_frsize=4096
        )

    asked = []
    monkeypatch.setattr(os, "statvfs", statvfs)
    # Root alone can use more, but not what ext4 keeps for itself, which is
    # at most 4096 blocks. btrfs, which counts no files, keeps all of it.
    for more, files, reserved in (
        (4096 + 5, 100, 5),
        (4096, 100, 0),
        (4095, 100, 0),
        (0, 100, 0),
        (-1, 100, 0),
        (4096 + 5, 0, 0),
    ):
        free = 25 + more
        space = hostrun.statvfs_free("/fake", "/boot")
        assert space == (25 * 4096, 9000 * 4096, reserved * 4096), (more, files)
    assert asked == ["/fake/boot"] * 6
    # A table of a test can leave the last one out
    assert hostrun.DiskFree(1, 2) == (1, 2, 0)


def test_bluevm_hostrun_filesystems(tmp_path, monkeypatch):
    # No test may freeze a file system, so ioctl() only says what it gets,
    # and syncfs() gets a descriptor that does not exist
    monkeypatch.setattr(hostrun, "tripwire_armed", lambda: False)
    calls = []
    monkeypatch.setattr(fcntl, "ioctl", lambda *args: calls.append(args))
    system = hostrun.SystemFilesystems()
    system.freeze(1 << 20)
    system.thaw(1 << 20)
    # _IOWR('X', 119, int) and _IOWR('X', 120, int)
    numbers = [3 << 30 | 4 << 16 | ord("X") << 8 | number for number in (119, 120)]
    assert calls == [(1 << 20, number, 0) for number in numbers]
    for call in (system.sync, system.identify):
        with pytest.raises(OSError, match="Bad file descriptor") as caught:
            call(1 << 20)
        assert caught.value.errno == errno.EBADF
    directories = [os.open(path, os.O_RDONLY) for path in (tmp_path, "/proc/self")]
    try:
        found = [system.identify(directory) for directory in directories]
    finally:
        for directory in directories:
            os.close(directory)
    assert [device for device, _magic in found] == [
        os.stat(path).st_dev for path in (tmp_path, "/proc/self")
    ]
    # PROC_SUPER_MAGIC of linux/magic.h
    assert found[1][1] == 0x9FA0
    assert found[0][1] not in (0, 0x9FA0)


def test_bluevm_hostrun_frozen(tmp_path):
    # While a file system stays frozen no change starts: a program that
    # writes there would never end
    env, _builder = _tool_env(tmp_path, "grubby", "restorecon")
    handler, calls = _recorder()
    env.runner = fakes.FakeRunner(env, {"grubby": handler, "restorecon": handler})
    env.active_step = "a step"
    env.frozen = OSError("/boot stays frozen")
    for argv in (["/usr/bin/grubby", "--update-kernel=ALL"], ["/usr/bin/restorecon", "/boot/x"]):
        with pytest.raises(OSError, match="/boot stays frozen"):
            env.runner.run(argv, mutating=True)
        env.runner.run(argv)
    assert len(calls) == 2


##############################
# The privileged prologue    #
##############################


def _prologue(path):
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith(_PROLOGUE_START)]
    ends = [index for index, line in enumerate(lines) if line == _PROLOGUE_END]
    assert len(starts) == 1
    assert len(ends) == 1
    return lines[starts[0]], lines[starts[0] + 1 : ends[0]]


def test_bluevm_hostrun_prologue_identical():
    template_marker, template = _prologue(_TEMPLATE)
    script_marker, script = _prologue(_SCRIPT)
    assert template == script
    assert len(template) > 40
    assert template_marker.endswith("keep identical in ./bluevm-host ---")
    assert script_marker.endswith("keep identical in data/bluevm/bluevm-host.in ---")
    # The umask comes first, before any other import or call
    assert template[0] == "os.umask(0o022)"


_PROLOGUE_STUB = """\
import json
import os
import resource
import signal
import stat
import subprocess
import sys

LIMITS = ("RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_NPROC", "RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_DATA")


def runcli():
    umask = os.umask(0o022)
    os.umask(umask)
    st = os.fstat(0)
    child = subprocess.run([sys.executable, "-c", "raise SystemExit(1)"], check=False)
    state = {
        "umask": umask,
        "dont_write_bytecode": sys.dont_write_bytecode,
        "flag_dont_write_bytecode": sys.flags.dont_write_bytecode,
        "isolated": sys.flags.isolated,
        "fd0_null": stat.S_ISCHR(st.st_mode) and st.st_rdev == os.makedev(1, 3),
        "sigchld_default": signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL,
        "blocked": sorted(int(sig) for sig in signal.pthread_sigmask(signal.SIG_BLOCK, [])),
        "sigint": signal.getsignal(signal.SIGINT) is signal.default_int_handler,
        "sigpipe_ignored": signal.getsignal(signal.SIGPIPE) == signal.SIG_IGN,
        "sigxfsz_ignored": signal.getsignal(signal.SIGXFSZ) == signal.SIG_IGN,
        "not_default": sorted(
            int(sig) for sig in signal.valid_signals() if signal.getsignal(sig) != signal.SIG_DFL
        ),
        "child_returncode": child.returncode,
        "limits": {name: list(resource.getrlimit(getattr(resource, name))) for name in LIMITS},
        "environ": dict(os.environ),
        "euid": os.geteuid(),
    }
    sys.stdout.write(json.dumps(state))
"""

# Started with sys.executable: the state pkexec or sudo could pass on, then
# execv() of the rendered wrapper
_PROLOGUE_SHIM = """\
import os
import resource
import signal
import sys

wrapper, lower_hard = sys.argv[1], sys.argv[2] == "1"
EXAMPLES = {
    "RLIMIT_FSIZE": 64 << 20,
    "RLIMIT_CPU": 600,
    "RLIMIT_AS": 8 << 30,
    "RLIMIT_DATA": 8 << 30,
    "RLIMIT_NPROC": 1 << 20,
    "RLIMIT_NOFILE": 512,
}
for name, value in EXAMPLES.items():
    res = getattr(resource, name)
    soft, hard = resource.getrlimit(res)
    if soft != resource.RLIM_INFINITY and soft <= value:
        value = soft - 1
    resource.setrlimit(res, (value, value if lower_hard else hard))
os.close(0)
# Ignored signals survive execve: the prologue must reset every one
for sig in (signal.SIGCHLD, signal.SIGTERM, signal.SIGHUP, signal.SIGUSR1, signal.SIGRTMIN):
    signal.signal(sig, signal.SIG_IGN)
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
os.umask(0)
os.execv(wrapper, [wrapper])
"""

# Exit 0 only with CAP_SYS_RESOURCE: a lowered hard limit is raised back
_CAPABILITY_PROBE = """\
import resource
import sys

res = resource.RLIMIT_FSIZE
soft, hard = resource.getrlimit(res)
low = 1 << 20
if hard != resource.RLIM_INFINITY and hard <= low:
    sys.exit(3)
resource.setrlimit(res, (min(soft, low) if soft != resource.RLIM_INFINITY else low, low))
try:
    resource.setrlimit(res, (soft, hard))
except (ValueError, OSError):
    sys.exit(3)
"""

_LIMITS = (
    "RLIMIT_FSIZE",
    "RLIMIT_NOFILE",
    "RLIMIT_NPROC",
    "RLIMIT_CPU",
    "RLIMIT_AS",
    "RLIMIT_DATA",
)


def test_bluevm_hostrun_prologue_runtime(tmp_path):
    # The wrapper template rendered like configure_file() does, with a stub
    # hostcli that reports the process state (SEC-14, S-NF-08)
    pkgdir = tmp_path / "pkg"
    (pkgdir / "virtinst" / "bluevm").mkdir(parents=True)
    (pkgdir / "virtinst" / "__init__.py").write_text("")
    (pkgdir / "virtinst" / "bluevm" / "__init__.py").write_text("")
    (pkgdir / "virtinst" / "bluevm" / "hostcli.py").write_text(_PROLOGUE_STUB)
    # PYTHONPATH must not reach the isolated wrapper
    (tmp_path / "evil").mkdir()
    (tmp_path / "evil" / "json.py").write_text("raise SystemExit('PYTHONPATH was used')\n")
    with open(_TEMPLATE, encoding="utf-8") as f:
        text = f.read()
    wrapper = tmp_path / "bluevm-host"
    wrapper.write_text(text.replace("@PYTHON@", sys.executable).replace("@PKGDIR@", str(pkgdir)))
    wrapper.chmod(0o755)

    probe = subprocess.run([sys.executable, "-c", _CAPABILITY_PROBE], check=False)
    assert probe.returncode in (0, 3)
    capable = os.geteuid() == 0 and probe.returncode == 0
    inherited = {name: resource.getrlimit(getattr(resource, name)) for name in _LIMITS}
    (tmp_path / "no-libs").mkdir()
    environ = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LANGUAGE": "en",
        "LC_ALL": "C.UTF-8",
        "LC_MESSAGES": "C.UTF-8",
        "TERM": "dumb",
        "PKEXEC_UID": "1000",
        "SUDO_UID": "1000",
        "HOME": str(tmp_path),
        "PYTHONPATH": str(tmp_path / "evil"),
        "BLUEVM_PROBE": "kept for a normal user",
        # Dropped for root: the loader, libvirt and D-Bus read them
        "LD_LIBRARY_PATH": str(tmp_path / "no-libs"),
        "LIBVIRT_LOG_OUTPUTS": "1:stderr",
        "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=" + str(tmp_path / "no-bus"),
    }
    result = subprocess.run(
        [sys.executable, "-c", _PROLOGUE_SHIM, str(wrapper), "1" if capable else "0"],
        capture_output=True,
        env=environ,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    state = json.loads(result.stdout)
    assert state["umask"] == 0o022
    assert state["dont_write_bytecode"]
    assert state["flag_dont_write_bytecode"]
    assert state["isolated"]
    assert state["fd0_null"]
    assert state["sigchld_default"]
    assert state["blocked"] == []
    assert state["sigint"]
    assert state["sigpipe_ignored"]
    assert state["sigxfsz_ignored"]
    # Every other catchable signal is back at its default (section 3.1)
    assert state["not_default"] == sorted([signal.SIGINT, signal.SIGPIPE, signal.SIGXFSZ])
    assert state["child_returncode"] == 1
    for name, (soft, hard) in state["limits"].items():
        assert soft == hard, name
        if capable:
            if name == "RLIMIT_NOFILE":
                assert hard >= 1024
            else:
                assert hard == resource.RLIM_INFINITY, name
        else:
            assert hard == inherited[name][1], name
    if state["euid"] == 0:
        # Exactly the allowlist of section 3.1, plus the fixed PATH and HOME
        assert state["environ"] == {
            "LANG": "C.UTF-8",
            "LANGUAGE": "en",
            "LC_ALL": "C.UTF-8",
            "LC_MESSAGES": "C.UTF-8",
            "TERM": "dumb",
            "PKEXEC_UID": "1000",
            "SUDO_UID": "1000",
            "PATH": "/usr/sbin:/usr/bin",
            "HOME": "/root",
        }
    else:
        assert state["environ"] == environ
    pycache = [dirpath for dirpath, _dirs, _files in os.walk(pkgdir) if "__pycache__" in dirpath]
    assert pycache == []


def _bytecode_dirs():
    found = set()
    for dirpath, dirnames, _files in os.walk(os.path.join(utils.TOPDIR, "virtinst")):
        found.update(os.path.join(dirpath, name) for name in dirnames if name == "__pycache__")
    return found


def test_bluevm_hostrun_script_version(tmp_path):
    before = _bytecode_dirs()
    environ = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"))
    environ.pop("PYTHONDONTWRITEBYTECODE", None)
    result = subprocess.run(
        [sys.executable, _SCRIPT, "--version"],
        capture_output=True,
        env=environ,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().startswith("bluevm-host")
    assert os.listdir(tmp_path) == []
    assert _bytecode_dirs() == before
    # As root the script runs again isolated (-IB), so PYTHONPATH cannot
    # replace a module; a normal user's run is not isolated
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / "json.py").write_text("raise SystemExit('PYTHONPATH was used')\n")
    environ["PYTHONPATH"] = str(evil)
    result = subprocess.run(
        [sys.executable, _SCRIPT, "--version"],
        capture_output=True,
        env=environ,
        check=False,
        timeout=120,
    )
    if os.geteuid() == 0:
        assert result.returncode == 0, result.stderr
        assert result.stdout.decode().startswith("bluevm-host")
    else:
        assert result.returncode != 0
        assert b"PYTHONPATH was used" in result.stderr
    assert _bytecode_dirs() == before


@pytest.mark.parametrize("option", ["--version", "--help"])
def test_bluevm_hostrun_script_reader_gone(tmp_path, option):
    # The reader of stdout went away before the script wrote (SEC-03):
    # runcli() flushes what argparse left in the buffer the best-effort
    # way, so the exit status stays 0 and is not 120 from the flush at
    # exit. Only --version and --help: they end before any HostEnv.
    read_end, write_end = os.pipe()
    os.close(read_end)
    environ = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"))
    try:
        result = subprocess.run(
            [sys.executable, _SCRIPT, option],
            stdout=write_end,
            stderr=subprocess.PIPE,
            env=environ,
            check=False,
            timeout=120,
        )
    finally:
        os.close(write_end)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert os.listdir(tmp_path) == []


def test_bluevm_hostrun_code_dir():
    assert getattr(hostrun, "_code_dir")() == utils.TOPDIR
