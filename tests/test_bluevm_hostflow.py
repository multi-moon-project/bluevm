# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The way through bluevm-host from the first check to the last rollback, with
every command run by hostcli.main() (sections 12.5 and 14 of
docs/rancangan/FASE4-BLUEVM-HOST.md).

First come the flow and the read-only matrix of section 12.5 on the reference
host. The other tests run on a fake host like the PC of the owner
(bluevm_fakes.B550): the checklist of section 14 in its order, with the exit
status and the texts that it names, the drills in which a step fails, is
killed or is cancelled, kernel updates, and what stays when the package is
removed first. What only the real tools can show, such as the desktop, the
firmware, the SELinux policy and QEMU, is not here.
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import contextlib
import fcntl
import functools
import io
import json
import os
import re
import shutil
import signal
import uuid
import xml.etree.ElementTree as ET
from copy import deepcopy

import libvirt
import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import (
    hostcli,
    hostrun,
    lgshm,
    profile,
    provisioning,
    txn,
    vfio,
    wizard,
)
from virtinst.bluevm.hostcheck import CheckResult
from virtinst.bluevm.hostfs import HostFS

RTX = fakes.SysfsBuilder.RTX
AUDIO = fakes.SysfsBuilder.RTX_AUDIO
HOOK = hostrun.HOOK_PATH
VFIO = vfio.VFIO_DRIVER
BINDING = "gpu-binding:" + RTX

NOT_CONFIRMED = hostcli.EXIT_NOT_CONFIRMED
WARNINGS = hostcli.EXIT_CHECK_WARNINGS
ERRORS = hostcli.EXIT_CHECK_ERRORS
RESTORED = hostcli.EXIT_FAILED_RESTORED
INCOMPLETE = hostcli.EXIT_RESTORE_INCOMPLETE
REFUSED = hostcli.EXIT_REFUSED
NEEDS_ROOT = hostcli.EXIT_NEEDS_ROOT
PLAN_CHANGED = hostcli.EXIT_PLAN_CHANGED

PAGE_KIB = 2048
COMPAREDIR = os.path.join(utils.DATADIR, "bluevm", "compare")


##############################
# A host and what runs on it #
##############################


class Check:
    """
    What "bluevm-host check" says: the ``text`` on the terminal and the
    ``results`` of --json, which say the same
    """

    def __init__(self, text, report):
        self.text = text
        self.results = report["results"]
        for result in self.results:
            for value in [result["title"], *(result["advice"] or "").splitlines()]:
                assert value in text, value

    def found(self, check_id):
        return [result for result in self.results if result["id"] == check_id]

    def status(self, check_id):
        return [result["status"] for result in self.found(check_id)]

    def problems(self):
        """The (id, status) of all that is neither OK nor only information"""
        return [
            (result["id"], result["status"])
            for result in self.results
            if result["status"] not in ("ok", "info")
        ]

    def actions(self):
        """What the "Fix" button of the GUI would offer: {check id: subcommand}"""
        return {result["id"]: result["action"] for result in self.results if result["action"]}

    def advice(self):
        """What the problems tell the owner to do, in the order of the text"""
        return [
            result["advice"]
            for result in self.results
            if result["status"] not in ("ok", "info") and result["advice"]
        ]


class Host:
    """
    A fake host and the commands that somebody runs on it one after the
    other. Each gets a HostEnv of its own, as each is a process of its own on
    a real host; time and random numbers go on from one to the next.
    """

    def __init__(self, path, builder=fakes.SysfsBuilder, make_env=fakes.make_env, connect=None):
        self.root = str(path / "root")
        self._path = path
        self._make_env = make_env
        monotonic = fakes.FakeMonotonic()
        self.seams = {
            "clock": fakes.FakeClock(),
            "boottime": fakes.FakeBoottime(),
            "monotonic": monotonic,
            "sleep": monotonic.sleep,
            "rand_hex": fakes.CounterHex(),
            "connect": connect or fakes.reference_connect(),
        }
        # The commands as somebody types them, the tools that they ran, and
        # those of the calls that change something
        self.typed = set()
        self.tools = set()
        self.changing = set()
        self.build = builder(self.root, self.env())
        self.vms = VMs(self)

    def env(self, user=False, answer=None, **seams):
        """
        The env of one command: that of root through sudo, or of the ``user``.
        ``answer`` is typed at its question; None means that it has no
        terminal.
        """
        return self._make_env(
            self._path,
            root=self.root,
            euid=1000 if user else 0,
            environ={} if user else {"SUDO_UID": "1000"},
            tty_answers=None if answer is None else [answer],
            **dict(self.seams, **seams),
        )

    def call(self, env, *argv, wanted=hostcli.EXIT_OK):
        """Run bluevm-host in ``env``: (standard output, standard error)"""
        words = ["<TXID>" if txn.is_txid(word) else word for word in argv]
        sudo = ["sudo"] if env.privileged else []
        program = "bluevm-host" if env.code_dir == fakes.CODE_DIR else "./bluevm-host"
        self.typed.add(" ".join([*sudo, program, *words]))
        env.faults.record = True
        code, out, err = fakes.run_cli(env, argv)
        self.tools |= {os.path.basename(call[0]) for call in env.runner.calls}
        calls = [item["path"] for item in env.faults.passed if item["point"] == "runner:before"]
        self.changing.update(calls)
        assert code == wanted, "%s: exit %s, not %s\n%s%s" % (argv, code, wanted, out, err)
        return out, err

    def run(self, *argv, wanted=hostcli.EXIT_OK, **kwargs):
        """Run bluevm-host and return what the terminal shows; ``kwargs`` are those of env()"""
        return "".join(self.call(self.env(**kwargs), *argv, wanted=wanted))

    def json(self, *argv, wanted=hostcli.EXIT_OK, **kwargs):
        return json.loads(self.call(self.env(**kwargs), *argv, "--json", wanted=wanted)[0])

    def killed(self, command, point, **where):
        """bluevm-host is killed at a ``point`` of ``command``; what it did until then stays"""
        plan = fakes.FaultPlan().at(point, crash=True, **where)
        fakes.run_cli(self.env(answer="y", faults=plan), command.split(), expect_crash=True)
        shutil.rmtree(self.root)
        os.rename(plan.frozen, self.root)

    def check(self, wanted=hostcli.EXIT_OK, **kwargs):
        """Run "check", whose exit status must be ``wanted``"""
        report = self.json("check", wanted=wanted, **kwargs)
        return Check(self.run("check", wanted=wanted, **kwargs), report)

    def transactions(self, operation, state="applied"):
        """The ids of the ``operation`` records with this state in "history", newest first"""
        rows = [line.split() for line in self.run("history").splitlines()[1:]]
        return [row[0] for row in rows if row[1:3] == [operation, state]]

    def newest(self, operation, state="applied"):
        found = self.transactions(operation, state)
        assert found, "no %s with the state %s" % (operation, state)
        return found[0]

    def reboot(self):
        self.vms.power_off()
        self.build.simulate_reboot(self.seams["clock"]())

    def later(self, minutes):
        """Time goes by without a command"""
        self.seams["clock"].advance(60 * minutes)
        self.seams["boottime"].set(self.seams["boottime"]() + 60 * minutes)

    def local(self, hostpath):
        return os.path.join(self.root, hostpath.lstrip("/"))

    def read(self, hostpath):
        with open(self.local(hostpath), encoding="utf-8") as f:
            return f.read()

    def tree(self):
        return fakes.host_tree(self.root)

    def drivers(self):
        """The drivers of the two functions of the RTX, None for a function without one"""
        links = [self.local("/sys/bus/pci/devices/%s/driver" % bdf) for bdf in (RTX, AUDIO)]
        return [
            os.path.basename(os.readlink(link)) if os.path.lexists(link) else None for link in links
        ]

    def nodes(self):
        return sorted(os.listdir(self.local("/dev/dri")))

    def pool(self):
        """HugePages_Total in /proc/meminfo"""
        return int(re.search(r"(?m)^HugePages_Total: +(\d+)$", self.read("/proc/meminfo")).group(1))

    def ledgers(self):
        """The files in /run/bluevm/hugepages, or [] without the directory"""
        path = self.local("/run/bluevm/hugepages")
        return sorted(os.listdir(path)) if os.path.isdir(path) else []


def _bdf(device):
    """The PCI address of a <hostdev> or of a <disk type="nvme">"""
    address = device.find("source/address")
    numbers = [int(address.get(key), 0) for key in ("domain", "bus", "slot", "function")]
    return "%04x:%02x:%02x.%x" % tuple(numbers)


def _drop(parent, *tags):
    """Remove the children of an XML element that have one of the ``tags``"""
    for child in [child for child in parent if child.tag in tags]:
        parent.remove(child)


def _pci_device(bdf):
    parts = re.split("[:.]", bdf)
    return (
        "<hostdev mode='subsystem' type='pci' managed='no'><source><address domain='0x%s' "
        "bus='0x%s' slot='0x%s' function='0x%s'/></source></hostdev>" % tuple(parts)
    )


def _nvme_disk(bdf):
    parts = re.split("[:.]", bdf)
    return (
        "<disk type='nvme' device='disk'><source type='pci' managed='no' namespace='1'><address "
        "domain='0x%s' bus='0x%s' slot='0x%s' function='0x%s'/></source>"
        "<target dev='vda' bus='virtio'/></disk>" % tuple(parts)
    )


def _block_disk(path):
    return (
        "<disk type='block' device='disk'><source dev='%s'/>"
        "<target dev='vda' bus='virtio'/></disk>" % path
    )


def _usb_device(numbers):
    return (
        "<hostdev mode='subsystem' type='usb' managed='yes'><source><vendor id='0x%04x'/>"
        "<product id='0x%04x'/></source></hostdev>" % numbers
    )


class VMs:
    """
    What libvirt 12.6.0 and QEMU do when a VM starts and ends, as far as
    blueVM takes part in it: the calls of the installed hook, the test of the
    passed PCI devices, and the huge pages (F4.2 to F4.4 and F9.19 in
    FASE4-FAKTA-PLATFORM.md). The VMs are those of the test driver, so
    "check" sees them.
    """

    UNMANAGED = (
        "Requested operation is not valid: Unmanaged PCI device %s must be manually detached "
        "from the host"
    )
    NO_MEMORY = "unable to map backing store for guest RAM: Cannot allocate memory"

    def __init__(self, host):
        self.host = host
        self.conn = host.seams["connect"]()
        # {name of a running VM: its huge pages}, and the lines of the hook
        self.running = {}
        self.journal = []

    def kernel(self):
        return fakes.SimKernel(self.host.root, trusted_uid=os.getuid())

    def define(self, xml):
        """virsh define; returns the name"""
        return self.conn.defineXML(xml).name()

    def undefine(self, name):
        self.conn.lookupByName(name).undefine()

    def dumpxml(self, name):
        return self.conn.lookupByName(name).XMLDesc(0)

    def hook(self, xml, *args):
        """
        Run the installed hook: (its exit status, what it says). Where there
        is none, libvirt has nothing to call.
        """
        path = self.host.local(HOOK)
        if not os.path.exists(path):
            return 0, ""
        assert os.access(path, os.X_OK), "libvirt runs only executable files"
        hook = fakes.load_hook_copy(path)
        times = {name: self.host.seams[name] for name in ("monotonic", "sleep", "boottime")}
        ledger = hook["Ledger"](self.host.root, trusted_uid=os.getuid(), **times)
        log, out, err = fakes.ListLog(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            stdin = io.BytesIO(xml.encode("utf-8"))
            code = hook["run_hook"]([HOOK, *args], stdin, self.kernel(), ledger, log)
        assert out.getvalue() == ""
        self.journal += [text for _level, text in log.lines]
        return code, err.getvalue()

    def start(self, name):
        """virsh start: None, or the error that the start is refused with"""
        return self._start(self.dumpxml(name), self.conn.lookupByName(name).create)

    def create(self, xml):
        """virsh create: the same for a VM without a definition"""
        return self._start(xml, lambda: self.conn.createXML(xml, 0))

    def create_together(self, *xmls):
        """
        "virsh create" of several VMs at the same time. The hook prepares the
        host for all of them before any has its pages, and the last one gets
        them first.
        """
        errors = []
        for xml, prepared in reversed([(xml, self._prepare(xml)) for xml in xmls]):
            create = functools.partial(self.conn.createXML, xml, 0)
            errors.append(self._launch(xml, create, prepared))
        return errors[::-1]

    def _start(self, xml, create):
        return self._launch(xml, create, self._prepare(xml))

    def _prepare(self, xml):
        """The start up to the answer of the hook, which is its (exit status, message)"""
        return self.hook(xml, ET.fromstring(xml).findtext("name"), "prepare", "begin", "-")

    def _launch(self, xml, create, prepared):
        """The rest of the start, until QEMU runs"""
        domain = ET.fromstring(xml)
        name = domain.findtext("name")
        pages = int(domain.findtext("memory")) // PAGE_KIB
        if domain.find("memoryBacking/hugepages") is None:
            pages = 0
        code, error = prepared
        if code == 0:
            error = self._device_error(domain)
        if not error:
            assert self.hook(xml, name, "start", "begin", "-") == (0, "")
            if pages > self.kernel().read_pool(PAGE_KIB).available:
                error = self.NO_MEMORY
        if error:
            self._ended(xml, name, "failed")
            return error
        create()
        self.running[name] = pages
        self._use_pages()
        assert self.hook(xml, name, "started", "begin", "-") == (0, "")
        return None

    def _device_error(self, domain):
        for hostdev in domain.findall("devices/hostdev[@type='pci']"):
            bdf = _bdf(hostdev)
            link = self.host.local("/sys/bus/pci/devices/%s/driver" % bdf)
            if os.path.lexists(link) and os.path.basename(os.readlink(link)) == VFIO:
                continue
            # With managed='yes' libvirt takes the device from its driver
            # now. No test does that to the card while the desktop runs.
            assert hostdev.get("managed") != "yes", bdf
            return self.UNMANAGED % bdf
        return ""

    def _ended(self, xml, name, reason):
        for operation in ("stopped", "release"):
            assert self.hook(xml, name, operation, "end", reason) == (0, "")

    def _use_pages(self):
        self.kernel().set_in_use(PAGE_KIB, sum(self.running.values()))

    def restart_daemon(self):
        """systemctl restart virtqemud: the VMs go on, and the hook hears of each"""
        for name in self.running:
            assert self.hook(self.dumpxml(name), name, "reconnect", "begin", "-") == (0, "")

    def destroy(self, name, hook=True):
        """virsh destroy; without ``hook`` libvirt calls none, for whatever reason"""
        xml = self.dumpxml(name)
        self.conn.lookupByName(name).destroy()
        del self.running[name]
        self._use_pages()
        if hook:
            self._ended(xml, name, "destroyed")

    def power_off(self):
        """The computer restarts or loses power: every VM is gone, and no hook runs"""
        for name in self.running:
            self.conn.lookupByName(name).destroy()
        self.running.clear()


@pytest.fixture(name="path")
def _path(tmp_path, monkeypatch):
    """A directory for hosts, without the waits for a slow disk"""
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    return tmp_path


############################
# The flow of section 12.5 #
############################


def _reference(path, fresh=True):
    host = Host(path)
    host.build.reference_host(fresh=fresh)
    return host


def _profile_vm(host, name):
    """Define the VM of a golden file for the test driver; returns its name"""
    with open(os.path.join(COMPAREDIR, name), encoding="utf-8") as f:
        return host.vms.define(f.read().replace('<domain type="kvm">', '<domain type="test">'))


def test_bluevm_hostflow_reference(path):
    # T-11: the first check, the changes, a VM, a check without problems, and
    # the way back to the very same host
    host = _reference(path)
    start = host.tree()
    assert host.check(ERRORS).actions() == {BINDING: "setup-vfio", "hook": "install-hooks"}
    assert "Nothing to do." in host.run("setup-iommu", "--yes")
    host.run("setup-vfio", "--gpu", RTX, "--yes")
    host.reboot()
    assert (host.drivers(), host.nodes()) == ([VFIO, VFIO], ["card0", "renderD128"])
    host.run("install-hooks", "--yes")

    name = _profile_vm(host, "profile-default.xml")
    pages = [host.pool()]
    assert host.vms.start(name) is None
    pages.append(host.pool())
    host.vms.destroy(name)
    pages.append(host.pool())
    assert (pages, host.ledgers()) == ([0, 12288, 0], [])

    assert host.check().problems() == []
    for _ in range(2):
        host.run("rollback", "--last", "--yes")
    host.reboot()
    assert host.tree() == start


def test_bluevm_hostflow_configured(path):
    # The fake hosts of the other tests that are "configured" are what the
    # commands make of a fresh one, down to the last file
    host = _reference(path)
    host.run("setup-vfio", "--yes")
    host.reboot()
    host.run("install-hooks", "--yes")
    (path / "other").mkdir()
    assert host.tree() == _reference(path / "other", fresh=False).tree()


def _shared_memory(host):
    """
    (True when the shared memory file of Looking Glass is as blueVM's lines
    for systemd say, its size), as a normal user sees it
    """
    facts = lgshm.read_shm_facts(host.env(user=True).hostfs)
    return lgshm.is_prepared(facts, os.getuid(), os.getgid()), facts.size


def test_bluevm_hostflow_looking_glass(path):
    # The shared memory file is there at once and after every restart, also
    # when a VM has used it, and the way back leads to the very same host. No
    # check asks for it, because nobody needs Looking Glass.
    host = _reference(path, fresh=False)
    start = host.tree()
    assert host.check().problems() == []
    host.run("setup-looking-glass", "--yes")
    assert _shared_memory(host) == (True, 0)
    fakes.SharedMemory(host.env()).grow(1 << 20)
    for size in (1 << 20, 0):
        assert _shared_memory(host) == (True, size)
        changed = host.tree()
        for user in (False, True):
            code, out, _err = fakes.assert_read_only(
                host.env(user=user), ["setup-looking-glass", DRY]
            )
            assert (code, "Nothing to do." in out) == (0, True)
        assert "Nothing to do." in host.run("setup-looking-glass", "--yes")
        assert host.check().problems() == []
        assert host.tree() == changed
        host.reboot()
    host.run("rollback", "--last", "--yes")
    assert host.tree() == start
    host.reboot()
    assert host.tree() == start


########################
# The read-only matrix #
########################

DRY = "--dry-run"
# Subcommand -> the arguments of each run that changes nothing. TXID stands
# for a setup-vfio.
READ_ONLY = {
    "check": [(), ("--setup-only",)],
    "history": [(), ("TXID",)],
    "hugepages": [
        ("status",),
        ("alloc", "--profile", "default", DRY),
        ("alloc", "--profile", "balanced", DRY),
        ("alloc", "--gib", "2", "--page-size", "2M", DRY),
        ("free", DRY),
        ("free", "--stale", DRY),
    ],
    "install-hooks": [(DRY,), ("--from-source", DRY)],
    "remove-hooks": [(DRY,)],
    "remove-vfio": [(DRY,)],
    "rollback": [("TXID", DRY), ("--last", DRY), ("TXID", "--abandon", DRY)],
    "setup-iommu": [(DRY,), ("--iommu-pt", DRY)],
    "setup-looking-glass": [(DRY,)],
    "setup-vfio": [(DRY,), ("--gpu", RTX, DRY)],
}
# The exit statuses (of root, of a user) that are not 0. Only root can read
# the records, and see that pages are reserved already.
NEVER_CHANGED = {
    ("history", "TXID"): (REFUSED, REFUSED),
    ("rollback", "TXID", DRY): (REFUSED, NEEDS_ROOT),
    ("rollback", "--last", DRY): (0, NEEDS_ROOT),
    ("rollback", "TXID", "--abandon", DRY): (REFUSED, NEEDS_ROOT),
}
EXITS = {
    "fresh": {
        **NEVER_CHANGED,
        ("check",): (ERRORS, ERRORS),
        ("check", "--setup-only"): (ERRORS, ERRORS),
    },
    "configured": NEVER_CHANGED,
    "changed": {
        # The pages of the lost VM, which only root sees
        ("check",): (WARNINGS, 0),
        ("history", "TXID"): (0, NEEDS_ROOT),
        **{("rollback", *args): (0, NEEDS_ROOT) for args in READ_ONLY["rollback"]},
        **{
            ("hugepages", *args): (REFUSED, 0)
            for args in READ_ONLY["hugepages"]
            if args[0] == "alloc"
        },
    },
}


def _changed(host):
    """All that bluevm-host can leave: both changes, reserved pages, and those of a lost VM"""
    host.run("setup-vfio", "--yes")
    host.reboot()
    host.run("install-hooks", "--yes")
    host.run("hugepages", "alloc", "--gib", "2", "--yes")
    name = _profile_vm(host, "profile-default.xml")
    assert host.vms.start(name) is None
    host.vms.destroy(name, hook=False)
    host.later(minutes=60)
    assert len(host.ledgers()) == 2


@pytest.mark.parametrize("state", list(EXITS))
def test_bluevm_hostflow_read_only(path, state):
    # T-12, R1-SEC-NF-02: nothing that only looks changes anything, for root
    # and for a user, as text and as JSON
    assert set(READ_ONLY) == set(hostcli.SUBCOMMANDS)
    host = _reference(path, fresh=state != "configured")
    txid = "20261221T101500Z-setup-vfio-0001"
    if state == "changed":
        _changed(host)
        txid = host.newest("setup-vfio")
    planned = {operation: set() for operation in txn.OPERATION_CHANGE_IDS}
    for command, variants in READ_ONLY.items():
        for args in variants:
            argv = [command, *(txid if arg == "TXID" else arg for arg in args)]
            codes = EXITS[state].get((command, *args), (0, 0))
            for user, wanted in zip((False, True), codes):
                code, _out, err = fakes.assert_read_only(host.env(user=user), argv)
                assert (code, "Traceback" in err) == (wanted, False), (argv, user, err)
                code, out, err = fakes.assert_read_only(host.env(user=user), [*argv, "--json"])
                report = json.loads(out)
                found = (code, report["exit"], report["command"], report["privileged"])
                assert found == (wanted, wanted, command, not user), (argv, user, err)
                plan = report.get("plan")
                if command in planned:
                    planned[command] |= {change["id"] for change in plan["changes"]}
                elif command == "rollback" and plan and "--last" not in args:
                    ids = [change["id"] for change in plan["changes"]]
                    abandoned = ids == ["record:" + txid]
                    assert abandoned or txn.in_operation_class("setup-vfio", ids), ids
    for operation, ids in planned.items():
        assert ids, operation
        assert txn.in_operation_class(operation, ids), ids


#######################
# The PC of the owner #
#######################

KERNEL = fakes.B550.KERNELS[0]
# What Fedora brings later
UPDATES = ["7.2.12-300.fc45.x86_64", "7.2.14-300.fc45.x86_64", "7.3.4-300.fc45.x86_64"]
MODPROBE_CONF = vfio.MODPROBE_CONF
DRACUT_CONF = vfio.DRACUT_CONF
GIB_KIB = 1 << 20
# MemAvailable of the real PC when part A was run, with many programs open
BUSY_KIB = 18303260
VM = "win11"
# What the real libvirt adds to its <os> when the VM is defined
FIRMWARE = (
    "<loader readonly='yes' secure='yes' type='pflash' format='qcow2'>"
    "/usr/share/edk2/ovmf/OVMF_CODE_4M.secboot.qcow2</loader>"
    "<nvram template='/usr/share/edk2/ovmf/OVMF_VARS_4M.secboot.qcow2' templateFormat='qcow2' "
    "format='qcow2'>/var/lib/libvirt/qemu/nvram/%s_VARS.qcow2</nvram>"
) % VM
DRILL = "bluevm-drill-do-not-start"
HOST_DRIVERS = ["nouveau", "snd_hda_intel"]
DESIGN = os.path.join(utils.TOPDIR, "docs", "rancangan", "FASE4-BLUEVM-HOST.md")


def _image(kver=KERNEL):
    return "/boot/initramfs-%s.img" % kver


class PC(Host):
    """The fake PC of the owner, on which blueVM has not changed anything yet"""

    def __init__(self, path, **kwargs):
        super().__init__(path, fakes.B550, fakes.b550_env, fakes.b550_connect())
        self.build.pc(**kwargs)
        # Where section 14 has the exit statuses that exit_after() gave
        self.named = set()

    def exit_after(self, words):
        """The exit status that section 14 names right after ``words``"""
        pattern = re.escape(words) + r" \(?exits? ([0-9]+)"
        [found] = re.finditer(pattern, _checklist())
        self.named.add(found.start(1))
        return int(found.group(1))

    def boot(self, entry=None, typed=""):
        """
        Restart with a choice in the GRUB menu that only this start sees:
        another ``entry``, "rescue" or the version of a kernel, or arguments
        ``typed`` at the end of its line
        """
        grubby = fakes.FakeGrubby(self.build)
        entries = grubby.entries()
        default = entries[grubby.default_index(entries)]
        self.build.default_entry(entry or default["kver"])
        chosen = entries[grubby.default_index(entries)]
        text = self.read(chosen["path"])
        line = r"\g<0> " + typed if typed else r"\g<0>"
        self.build.write(chosen["path"], re.sub("(?m)^options .*$", line, text))
        self.reboot()
        self.build.write(chosen["path"], text)
        self.build.default_entry(default["kver"])

    def early(self, kver=KERNEL):
        """True when the image of ``kver`` binds the card before nouveau gets it"""
        image = fakes.FakeImage.read(self.build, _image(kver))
        config = image.files.get(MODPROBE_CONF)
        assert image.has_module(VFIO) == (config is not None)
        assert config in (None, fakes.vfio_golden("modprobe.conf").decode())
        return config is not None

    def configure(self):
        """What the first day leaves: early binding is active, and the hook is installed"""
        self.run("setup-vfio", "--yes")
        self.reboot()
        self.run("install-hooks", "--yes")

    def add_vm(self):
        """
        The VM that the wizard makes, with the balanced profile and the
        largest shared memory that Looking Glass can get there
        """
        with open(os.path.join(COMPAREDIR, "wizard-install.xml"), encoding="utf-8") as f:
            xml = f.read()
        shmem = max(profile.looking_glass_shmem_mib(*size) for size in wizard.LG_RESOLUTIONS)
        for old, new in (
            ('<domain type="kvm">', '<domain type="test">'),
            ("<name>win11-nvidia<", "<name>%s<" % VM),
            (">%d<" % (24 * GIB_KIB), ">%d<" % (16 * GIB_KIB)),
            ('profile="default"', 'profile="balanced"'),
            ('<size unit="M">32<', '<size unit="M">%d<' % shmem),
            ("</os>", FIRMWARE + "</os>"),
        ):
            assert old in xml
            xml = xml.replace(old, new)
        return self.vms.define(xml)

    def checkout(self):
        """The seams of ./bluevm-host in a checkout, whose files its user can change"""
        code = "/home/user/bluevm"
        hook = "/virtinst/bluevm/qemuhook.py"
        self.build.write(code + hook, self.read(fakes.CODE_DIR + hook))
        self.build.mkdir(code, 0o777)
        return {"code_dir": code, "packaged_hook_path": code + hook}

    def gate(self):
        """The gate of part D: the VM may start"""
        domain = ET.fromstring(self.vms.dumpxml(VM))
        cards = domain.findall("devices/hostdev[@type='pci']")
        assert [(_bdf(card), card.get("managed")) for card in cards] == [
            (RTX, "no"),
            (AUDIO, "no"),
        ]
        assert {disk.get("type") for disk in domain.findall("devices/disk")} == {"file"}
        assert self.drivers() == [VFIO, VFIO]
        assert self.check().status("hook") == ["ok"]

    def self_test(self):
        """The hook as root runs it with --self-test"""
        self.typed.add("sudo %s --self-test" % HOOK)
        result = fakes.FakeHook(self.env())([HOOK, "--self-test"], None)
        assert (result.returncode, result.stderr) == (0, "")
        return json.loads(result.stdout)

    def drill(self, name, gib, device="", plain=False):
        """
        A drill copy of the VM by the recipe of part E, with ``device`` in
        it. A ``plain`` one is no VM of blueVM.
        """
        domain = ET.fromstring(self.vms.dumpxml(VM))
        domain.find("name").text = name
        domain.find("uuid").text = str(uuid.uuid5(uuid.NAMESPACE_DNS, name))
        for tag in ("memory", "currentMemory"):
            domain.find(tag).text = str(gib * GIB_KIB)
        del domain.find("os").attrib["firmware"]
        firmware = _to_remove("remove the `firmware` attribute and the")
        devices = _to_remove("- remove every")
        _drop(domain.find("os"), *firmware)
        _drop(domain.find("devices"), *devices)
        if plain:
            _drop(domain, *_to_remove("and also remove"))
        xml = ET.tostring(domain, encoding="unicode")
        left = re.search("`grep -nE '([^']+)' <copy>` must print nothing", _checklist()).group(1)
        assert re.findall(left, xml) == []
        # It finds whatever the owner forgets to remove
        assert [tag for tag in firmware + devices if not re.search(left, "<%s>" % tag)] == []
        return xml.replace("</devices>", device + "</devices>")

    def fedora_ssd(self):
        """What step E.7 finds: the PCI address of Fedora's SSD, its paths, those of its ESP"""
        [esp] = re.findall(r"(?m) /boot/efi .* - vfat (\S+)", self.read("/proc/self/mountinfo"))
        names = [os.path.basename(esp)]
        names.append(os.path.basename(os.path.dirname(os.path.realpath(self._block(names[0])))))
        address = re.search(r"([^/]+)/nvme/", os.path.realpath(self._block(names[1]))).group(1)
        by_id = "/dev/disk/by-id"
        links = [(path, os.readlink(self.local(by_id + "/" + path))) for path in self._ids()]
        found = [
            ["%s/%s" % (by_id, path) for path, target in links if target.endswith("/" + name)]
            for name in names
        ]
        assert all(found), links
        return address, found[1], found[0]

    def _block(self, name):
        return self.local("/sys/class/block/" + name)

    def _ids(self):
        return sorted(os.listdir(self.local("/dev/disk/by-id")))


def test_bluevm_hostflow_pc(path):
    # The fake PC has the hardware that libvirt reports of the real one, and
    # a restart alone changes nothing on it
    pc = PC(path)
    inventory = pc.build.pci_inventory()
    groups = {}
    for bdf, (_vendor, _device, _class, group) in inventory.items():
        groups.setdefault(group, []).append(bdf)
    for dev in pc.vms.conn.listAllDevices():
        found = ET.fromstring(dev.XMLDesc(0))
        pci = found.find("capability[@type='pci']")
        if pci is None or pci.find("iommuGroup") is None:
            continue
        bdf = found.findtext("path").rsplit("/", 1)[-1]
        numbers = [pci.find(key).get("id") for key in ("vendor", "product")]
        numbers = [int(number, 16) for number in [*numbers, pci.findtext("class")]]
        assert inventory.pop(bdf) == (*numbers, int(pci.find("iommuGroup").get("number")))
    assert inventory == {}
    # Both SSDs share a group, and only the card has one without other devices
    build = pc.build
    assert {build.NVME, build.OTHER_NVME, build.NIC, build.CHIPSET_USB} <= set(groups[1])
    assert {build.IGPU, build.USB} <= set(groups[2])
    assert groups[0] == ["0000:00:01.0", "0000:00:01.1", RTX, AUDIO]
    assert (pc.drivers(), len(pc.nodes())) == (HOST_DRIVERS, 4)
    start = pc.tree()
    for entry in (None, "rescue", None):
        pc.boot(entry)
    assert pc.tree() == start


##########################################
# What blueVM says about a graphics card #
##########################################

GROUP = "gpu-iommu:" + RTX
GUARD = "domain-guard:" + VM
BOUND = "Passthrough GPU binding at " + RTX
ON_HOST = [
    "0000:01:00.0 (display, 10de:2482): driver nouveau; /dev/dri/card1 and /dev/dri/renderD129 "
    "exist.",
    "0000:01:00.1 (audio, 10de:228b): driver snd_hda_intel.",
]
NOT_BOUND = "blueVM VMs that use this GPU do not start until every function is on vfio-pci."
NO_DETACH = (
    "Do not detach the card by hand ('virsh nodedev-detach') while the host runs; that is the "
    "runtime detach blueVM avoids."
)
IN_USE = [
    "The graphics card is in use by the host: PCI device 0000:01:00.0 is driven by the host driver "
    "nouveau (card1, renderD129).",
    "libvirt refuses to start win11 until 0000:01:00.1 is on vfio-pci (driver: snd_hda_intel)",
]
RUN_SETUP = (
    'Run "sudo bluevm-host setup-vfio" and restart. The integrated GPU keeps driving the desktop.'
)
USB_CARD = (
    "This card has a USB controller of its own, which some cards use for a USB-C port. The host "
    "takes the controller at every boot, so a restart does not help, and blueVM cannot give such a "
    "card to a VM yet."
)
USB_GPU = (
    "This GPU has a USB controller of its own, which some cards use for a USB-C port. The host "
    "takes the controller at every boot, so blueVM cannot give this GPU to a VM yet."
)
OTHER_GPU = "The VM needs an NVIDIA GPU without a USB controller."


def _about_card(check):
    """[(check id, status, title, lines of the detail, advice, action)] of the card and the VM"""
    return [
        (
            result["id"],
            result["status"],
            result["title"],
            result["detail"].splitlines(),
            result["advice"],
            result["action"],
        )
        for result in check.results
        if result["id"] in (GROUP, BINDING, GUARD)
    ]


def _choice(pc):
    """Whether the wizard offers the card, and why not"""
    [gpu] = wizard.gather_host_facts(pc.vms.conn, hostfs=HostFS(pc.root)).gpus
    return gpu.ready, gpu.not_ready_reason


def _start_list(pc, check=None, managed="no"):
    """[(id, status, detail, advice)] of the PCI devices in the list before a start of the VM"""
    results = [CheckResult(*each[:3], "\n".join(each[3]), *each[4:]) for each in check or ()]
    xml = pc.vms.dumpxml(VM).replace("managed='no'", "managed='%s'" % managed)
    guest = profile.parse_guest(pc.vms.conn, xml)
    items = provisioning.readiness_items(pc.vms.conn, guest, results, hostfs=HostFS(pc.root))
    return [
        (item.check_id, item.status, item.detail, item.advice)
        for item in items
        if item.check_id.startswith(("start-gpu-driver:", "start-hostdev:"))
    ]


def test_bluevm_hostflow_card(path):
    # The card of the owner has a display and an audio function and nothing
    # else. What blueVM says about it, word for word: no rule for cards with
    # more functions may change that.
    pc = PC(path)
    pc.add_vm()
    group = (
        GROUP,
        "ok",
        "IOMMU group of GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0",
        [
            "The GPU can be passed to the VM (IOMMU group 0).",
            "The VM gets: GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0, GA104 High Definition Audio "
            "Controller at 0000:01:00.1.",
            "PCI bridges that stay with the host: 0000:00:01.0, 0000:00:01.1.",
        ],
        None,
        None,
    )
    guard = "Devices of the VM win11"
    binding = " Follow the advice of this check and restart."
    advice = "Follow the advice of 'Passthrough GPU binding' above and restart. " + NO_DETACH
    lines = [*ON_HOST, NOT_BOUND, NO_DETACH + binding]
    check = _about_card(pc.check(ERRORS, user=True))
    assert check == [
        group,
        (BINDING, "error", BOUND, lines, RUN_SETUP, "setup-vfio"),
        (GUARD, "error", guard, IN_USE, advice, None),
    ]
    assert _choice(pc) == (True, None)
    in_use = "The host driver %s uses the NVIDIA card. "
    setup = (
        "Before the VM can start, the card must be bound to vfio-pci when the computer boots, so "
        "that the host desktop never uses it. To set this up, run 'sudo bluevm-host setup-vfio' in "
        "a terminal on the host, then restart the host. The blueVM guide explains the step in "
        "'Prepare the GPU for the VM'. The VM can be created without it, but it cannot start."
    )
    not_taken = "The host driver %s uses %s, and libvirt does not take it for this VM."
    display, audio = "start-gpu-driver:" + RTX, "start-hostdev:" + AUDIO
    checked = "The Host Check shows how to change that: " + RUN_SETUP
    for known, step in ((None, setup), (check, checked)):
        assert _start_list(pc, known) == [
            (display, "error", not_taken % ("nouveau", RTX), in_use % "nouveau" + step),
            (audio, "error", not_taken % ("snd_hda_intel", AUDIO), in_use % "snd_hda_intel" + step),
        ]
    # A VM from before slice W0
    assert _start_list(pc, managed="yes") == [
        (
            display,
            "error",
            "The host driver nouveau uses the GPU function 0000:01:00.0. libvirt would unbind it "
            "when the VM starts, and doing that while the desktop runs can freeze the host.",
            in_use % "nouveau" + setup,
        ),
        (
            audio,
            "warning",
            "libvirt takes 0000:01:00.1 (snd_hda_intel) from the host when the VM starts and "
            "gives it back when the VM stops. It is the HDMI audio of the GPU; the host does not "
            "need it.",
            None,
        ),
    ]

    pc.configure()
    on_vfio = ["%s driver vfio-pci." % line.partition(" driver ")[0] for line in ON_HOST]
    fallback = [
        "When it is started, the display function of 0000:01:00.0 keeps its host driver. The other "
        "functions go to vfio-pci, because the files in /etc apply there as well."
    ]
    assert _about_card(pc.check()) == [
        group,
        (BINDING, "ok", BOUND, on_vfio, None, None),
        (BINDING, "info", "The rescue entry is the fallback", fallback, None, None),
        (GUARD, "ok", guard, ["Passes the hook's guard"], None, None),
    ]
    assert _choice(pc) == (True, None)
    for managed in ("no", "yes"):
        assert _start_list(pc, managed=managed) == [
            ("start-hostdev:" + bdf, "ok", "The device is bound to vfio-pci.", None)
            for bdf in (RTX, AUDIO)
        ]


def _usb_card(path, monkeypatch):
    """
    The PC with a card that has a USB controller and a serial bus controller
    too, as cards with a USB-C port do. Fedora's kernel has the driver of
    USB controllers built in.
    """
    tree = ET.parse(fakes.B550_XML)
    root = tree.getroot()
    [audio] = [dev for dev in root.findall("device") if dev.findtext("name") == "pci_0000_01_00_1"]
    for number, driver, pci_class, product in (
        ("2", "xhci_hcd", "0x0c0330", "0x1ad8"),
        ("3", "nvidia-gpu", "0x0c8000", "0x1ad9"),
    ):
        device = deepcopy(audio)
        device.find("name").text = "pci_0000_01_00_" + number
        device.find("path").text = device.findtext("path")[:-1] + number
        device.find("driver/name").text = driver
        device.find("capability/class").text = pci_class
        device.find("capability/function").text = number
        device.find("capability/product").set("id", product)
        root.append(device)
        for group in root.iterfind("device/capability/iommuGroup[@number='0']"):
            address = deepcopy(audio.find("capability/iommuGroup/address"))
            address.attrib.update(bus="0x01", slot="0x00", function="0x" + number)
            group.append(address)
    tree.write(path / "usb-card.xml")
    monkeypatch.setattr(fakes, "B550_XML", str(path / "usb-card.xml"))
    pc = PC(path)
    builtin = "/usr/lib/modules/%s/modules.builtin" % KERNEL
    pc.build.write(builtin, "kernel/drivers/usb/host/xhci-pci.ko\n")
    pc.add_vm()
    return pc


def test_bluevm_hostflow_usb_card(path, monkeypatch):
    # S7N-01, S7N-02: setup-vfio refuses a card with a USB controller, and
    # every other place says why, instead of sending the user there
    pc = _usb_card(path, monkeypatch)
    plan = pc.json("setup-vfio", "--dry-run", user=True, wanted=REFUSED)["plan"]
    assert [refusal["code"] for refusal in plan["refusals"]] == ["builtin-driver"]
    lines = [
        *ON_HOST,
        "0000:01:00.2 (USB, 10de:1ad8): driver xhci_hcd.",
        "0000:01:00.3 (serial bus, 10de:1ad9): driver nvidia-gpu.",
        NOT_BOUND,
        USB_CARD,
        NO_DETACH,
    ]
    left = (
        "win11 leaves the %s of its graphics card with the host (driver: %s), but a VM can use the "
        "IOMMU group of the card only when the host uses nothing in it"
    )
    in_use = [
        *IN_USE,
        left % ("USB controller 0000:01:00.2", "xhci_hcd"),
        left % ("serial bus controller 0000:01:00.3", "nvidia-gpu"),
    ]
    edit = USB_CARD + " Take this card out of the VM: 'sudo virsh edit win11'. "
    remove = (
        USB_CARD + " Take this card out of the VM: in the VM details, remove every PCI device "
        "whose address starts with 0000:01:00."
    )
    not_taken = "The host driver %s uses %s, and libvirt does not take it for this VM."
    for _restart in range(2):
        check = _about_card(pc.check(ERRORS, user=True))
        assert [each[:2] + each[3:] for each in check] == [
            (GROUP, "warning", [USB_GPU], OTHER_GPU, None),
            (BINDING, "error", lines, OTHER_GPU, None),
            (GUARD, "error", in_use, edit + NO_DETACH.replace("the card", "it"), None),
        ]
        assert _choice(pc) == (False, USB_GPU + " " + OTHER_GPU)
        # The same with the results of the Host Check and without
        for results in (None, check):
            assert _start_list(pc, results) == [
                ("start-gpu-driver:" + RTX, "error", not_taken % ("nouveau", RTX), remove),
                ("start-hostdev:" + AUDIO, "error", not_taken % ("snd_hda_intel", AUDIO), remove),
            ]
        assert "setup-vfio" not in str([check, _choice(pc), _start_list(pc, check)])
        pc.reboot()


###############################
# The checklist of section 14 #
###############################


@functools.lru_cache(maxsize=None)
def _checklist():
    """The text of section 14"""
    with open(DESIGN, encoding="utf-8") as f:
        return re.search(r"(?ms)^## 14\. .*?(?=^## )", f.read()).group(0)


def _to_remove(words):
    """The XML elements that section 14 lists right after ``words``"""
    [listed] = re.findall(re.escape(words) + "((?:(?:,| and)? `<[a-zA-Z]+>`)+)", _checklist())
    return re.findall("<([a-zA-Z]+)>", listed)


def _says(output, *texts):
    """
    A command says the ``texts``, and section 14 quotes them, with <version>
    in place of that of a kernel
    """
    output = re.sub("|".join(map(re.escape, [KERNEL, *UPDATES])), "<version>", output)
    for text in texts:
        assert text in _checklist(), text
        assert text in output, "%r is not in:\n%s" % (text, output)


def _part_a(pc):
    """Step 11, and what the installation after part A says"""
    checkout = pc.checkout()
    both = pc.exit_after("Both")
    assert pc.check(both, user=True, **checkout).actions() == {BINDING: "setup-vfio"}
    check = pc.check(both, **checkout)
    _says(check.text, "Running as root from", "which is not owned by root")
    assert check.actions() == {BINDING: "setup-vfio", "hook": "install-hooks"}
    assert check.found("host-devices")[0]["detail"].splitlines() == [
        pc.build.CHIPSET_USB + " USB: keyboard on USB device fffe:1001",
        pc.build.NVME + " NVMe: /, /home, /boot, /boot/efi, btrfs",
        pc.build.USB + " USB: keyboard on USB device fffe:1002",
    ]
    assert check.status("selinux-hooks") == ["info"]
    # What "fuser" shows in step 2, which only root can see
    for pid, name in pc.build.DESKTOP.items():
        assert "%s (pid %d) has /dev/dri/card1 open." % (name, pid) in check.text
    # The figures of step 7 decide about one more warning
    capacity = "hugepages-capacity"
    assert capacity in _checklist()
    assert check.status(capacity) == ["ok"]
    pc.build.meminfo(pc.build.MEMORY_KIB, BUSY_KIB)
    for user in (False, True):
        assert pc.check(ERRORS, user=user, **checkout).status(capacity) == ["warning"]
    pc.build.meminfo(pc.build.MEMORY_KIB, 27 * GIB_KIB)
    _says(pc.run("install-hooks", wanted=REFUSED, answer="y", **checkout), "--from-source")
    # Only an installed bluevm-host knows its version
    assert pc.run("--version", user=True).startswith("bluevm-host")


def _part_b(pc):
    _says(pc.run("setup-iommu", "--dry-run"), "Nothing to do")


def _part_c(pc):
    start = pc.tree()
    # Before step 2: the PC starts without early binding
    pc.boot("rescue")
    assert (pc.drivers(), len(pc.nodes())) == (HOST_DRIVERS, 4)
    pc.reboot()
    assert pc.tree() == start

    # 1
    outs = [pc.run("setup-vfio", "--dry-run", user=user) for user in (False, True)]
    plans = [re.findall(r"^Plan: .*$", out, re.MULTILINE) for out in outs]
    assert len(plans[0]) == 1
    assert plans[0] == plans[1]
    reading = "Reading the boot images; this can take a minute."
    _says(outs[0], reading)
    assert reading not in outs[1]

    # 2
    inhibit = fakes.FakeInhibit()
    out = pc.run("setup-vfio", answer="y", inhibit=inhibit)
    assert plans[0][0] in out
    _says(
        out,
        "Building the boot image for <version>. This can take several minutes. Do not switch the "
        "computer off.",
        "Restart required.",
        "If the desktop does not come up after the restart:",
    )
    assert [what for what, _why in inhibit.calls] == ["shutdown:sleep"]
    assert pc.early()
    image = fakes.FakeImage.read(pc.build, _image())
    assert image.files[image.FORCED] == "rd.driver.pre=vfio_pci\n"

    # 3 and 4
    pc.reboot()
    _assert_bound(pc)

    # 5, the H-9 gate. No choice at the GRUB menu lasts longer than one start.
    pc.boot(typed="module_blacklist=vfio_pci")
    cause = "This start had vfio_pci in the module_blacklist= argument of the kernel."
    _not_bound(pc, HOST_DRIVERS, cause)
    pc.boot("rescue")
    cause = "The rescue entry was started, whose image has no early binding."
    _not_bound(pc, ["nouveau", VFIO], cause)
    # The default entry is another one now, as if the menu had saved the choice
    pc.build.default_entry("rescue")
    _says(pc.check(ERRORS).text, "After a normal restart", "stays with its host driver")
    pc.build.default_entry(KERNEL)
    assert "After a normal restart" not in pc.check(ERRORS).text
    pc.reboot()

    # 6
    out = pc.run("rollback", "--last", answer="y")
    _says(out, "Restoring the boot image of <version>.")
    pc.reboot()
    assert pc.tree() == start
    assert pc.check(ERRORS, user=True).actions()[BINDING] == "setup-vfio"
    _setup_again(pc)

    # 7
    pc.build.dnf_kernel(UPDATES[0])
    assert pc.early(UPDATES[0])
    _says(pc.run("setup-vfio", answer="y"), "Nothing to do.")
    out = pc.run("rollback", pc.newest("setup-vfio"), answer="y")
    _says(out, "Rebuild <version> (installed after the change)")
    assert [pc.early(), pc.early(UPDATES[0])] == [False, False]
    _setup_again(pc)


def _assert_bound(pc):
    """Steps 3 and 4 of part C: the card is on vfio-pci, and the desktop has the iGPU"""
    assert pc.drivers() == [VFIO, VFIO]
    assert not os.path.exists(pc.local("/sys/bus/pci/devices/%s/drm" % RTX))
    assert pc.nodes() == ["card0", "renderD128"]
    # Before part D the missing hook is the only thing that is left to do
    problems = [] if os.path.exists(pc.local(HOOK)) else [("hook", "warning")]
    wanted = pc.exit_after("it still") if problems else 0
    for check in (pc.check(user=True), pc.check(wanted)):
        assert check.status(BINDING) == ["ok", "info"]
        _says(check.text, "The rescue entry is the fallback")
    assert check.problems() == problems


def _not_bound(pc, drivers, cause):
    """A start without early binding on purpose: the desktop has both cards"""
    assert (pc.drivers(), len(pc.nodes())) == (drivers, 4)
    check = pc.check(ERRORS)
    assert check.status(BINDING) == ["error", "info"]
    _says(check.text, "Early binding did not take effect", cause)
    # The default entry can be the one with the dark screen
    assert 'stays dark, run "sudo bluevm-host remove-vfio" here first.' in check.advice()[0]
    assert "run `sudo bluevm-host remove-vfio` in one of these boots" in _checklist()


def _setup_again(pc):
    """setup-vfio and a restart, after an earlier one was taken back"""
    pc.run("setup-vfio", answer="y")
    pc.reboot()
    _assert_bound(pc)


def _part_d(pc):
    # The VM of parts D to F, which waits for the hook
    pc.add_vm()

    # 1 and 2
    pc.run("install-hooks", answer="y")
    assert os.listdir(pc.local(os.path.dirname(HOOK))) == ["bluevm"]
    pc.gate()
    found = pc.self_test()["inventory"]
    assert pc.build.NVME in found["storage_pci"]
    assert pc.build.OTHER_NVME not in found["storage_pci"]
    assert {pc.build.CHIPSET_USB, pc.build.USB} <= set(found["input_pci"])
    assert (found["keyboards"], found["errors"]) == (2, [])

    # 3
    assert pc.vms.start(VM) is None
    [name] = pc.ledgers()
    ledger = "/run/bluevm/hugepages/" + name
    assert VM not in pc.read(ledger)
    assert os.stat(pc.local(ledger)).st_mode & 0o777 == 0o600
    pages = [pc.pool()]
    pc.vms.destroy(VM)
    pages.append(pc.pool())
    assert (pages, pc.ledgers()) == ([8192, 0], [])
    assert [line.split(":")[0] for line in pc.vms.journal] == [
        operation + " " + VM for operation in ("prepare", "started", "release")
    ]

    # 6
    plain = "bluevm-drill-plain"
    lines = len(pc.vms.journal)
    copy = pc.drill(plain, 2, plain=True)
    ignored = pc.exit_after("the hook ignores the domain and")
    assert pc.vms.hook(copy, plain, "prepare", "begin", "-") == (ignored, "")
    assert pc.vms.create(copy) is None
    assert (pc.pool(), pc.ledgers(), len(pc.vms.journal)) == (0, [], lines)
    pc.vms.destroy(plain)

    # 7
    _assert_ready(pc)
    _says(pc.check(user=True).text, "Needs root to check: /etc/libvirt/hooks.")


def _assert_ready(pc):
    """Step 7 of part D"""
    check = pc.check()
    assert check.status("hook") == check.status("domain-guard:" + VM) == ["ok"]
    assert check.status("selinux-hooks") == ["info"]
    # Section 14 gives the title of each check that it names by its id. In
    # "firmware" it means the attribute in the XML of a VM.
    titles = {}
    for result in check.results:
        titles.setdefault(result["id"].partition(":")[0], result["title"])
    given = dict(re.findall('`([a-z-]+)` as "([^"]+)"', _checklist()))
    named = set(re.findall("`([a-z-]+)`", _checklist())) & set(titles)
    assert set(given) == named - {"firmware"}
    for check_id, title in given.items():
        assert titles[check_id].startswith(title)


def _part_e(pc):
    # 1, and with the least memory that part D names for a start
    pc.build.meminfo(pc.build.MEMORY_KIB, BUSY_KIB)
    refused = pc.vms.start(VM)
    _says(refused, "needs 18.7 GiB of free memory to start", "hugepages alloc --gib 16")
    _says(pc.vms.journal[-2], "low-memory")
    assert (pc.pool(), pc.ledgers()) == (0, [])
    enough = re.search("when it shows less than ([0-9]+) kB", _checklist()).group(1)
    pc.build.meminfo(pc.build.MEMORY_KIB, int(enough))
    assert pc.vms.start(VM) is None
    pc.vms.destroy(VM)
    pc.build.meminfo(pc.build.MEMORY_KIB, 27 * GIB_KIB)

    # 2
    pc.run("hugepages", "alloc", "--profile", "default", answer="y")
    assert pc.pool() == 12288
    pc.run("hugepages", "free", answer="y")
    assert pc.pool() == 0

    # 3
    names = ["bluevm-drill-a", "bluevm-drill-b"]
    copies = [pc.drill(name, 4) for name in names]
    assert pc.vms.create_together(*copies) == [None, None]
    pages = [(pc.pool(), len(pc.ledgers()))]
    for name in names:
        pc.vms.destroy(name)
        pages.append((pc.pool(), len(pc.ledgers())))
    assert pages == [(4096, 2), (2048, 1), (0, 0)]

    # 4
    assert pc.vms.start(VM) is None
    pc.vms.restart_daemon()
    assert pc.pool() == 8192
    pc.vms.destroy(VM)
    assert (pc.pool(), pc.ledgers()) == (0, [])

    _signals(pc)

    # 6
    assert pc.vms.start(VM) is None
    pc.later(minutes=1)
    out = pc.run("remove-hooks", answer="y")
    assert "8192 huge pages are still reserved for the VM %s" % VM in out
    pc.vms.destroy(VM)
    assert pc.pool() == 8192
    _says(pc.check(WARNINGS).text, "Huge pages of a VM that does not run are still reserved")
    pc.run("hugepages", "free", "--stale", answer="y")
    assert (pc.pool(), pc.ledgers()) == (0, [])
    pc.run("install-hooks", answer="y")
    _assert_ready(pc)

    _guard(pc)


def _cancelled_by(signum):
    return "Cancelled by %s; the previous state was restored." % hostrun.signal_name(signum)


def _signals(pc):
    """Step 5: setup-vfio is cancelled twice while dracut runs, and then killed"""
    pc.run("remove-vfio", answer="y")
    before = pc.tree()
    restored = pc.exit_after("then the change is restored;")
    for signum in (signal.SIGINT, signal.SIGHUP):
        cancel = DuringDracut(lambda _env, signum=signum: signal.raise_signal(signum))
        env = pc.env(answer="y", faults=cancel)
        env.signal_guard = functools.partial(hostrun.SignalGuard, env)
        out = "".join(pc.call(env, "setup-vfio", wanted=restored))
        assert _cancelled_by(signum) in out
        assert pc.tree() == before
        _says(
            out.replace(hostrun.signal_name(signum), "SIGINT"),
            "Received SIGINT; stopping at the next safe point",
            "Waiting for dracut to finish, then the boot images are restored. Please wait.",
        )
    assert len(pc.transactions("setup-vfio", "failed-restored")) == 2

    orphan = Orphan(pc)
    refused = pc.exit_after("a second `setup-vfio` is refused with")
    pc.run("setup-vfio", wanted=refused, answer="y")
    pc.seams["monotonic"].slept.clear()
    busy = pc.exit_after("`sudo bluevm-host rollback --last`")
    pc.run("rollback", "--last", wanted=busy, answer="y")
    assert sum(pc.seams["monotonic"].slept) == pytest.approx(30)
    # test_bluevm_hostflow_killed has the rollback that ends like this
    assert pc.exit_after("If this rollback") == PLAN_CHANGED
    orphan.end()
    refused = pc.exit_after("Afterwards `setup-vfio` is still refused")
    pc.run("setup-vfio", wanted=refused, answer="y")
    pc.run("rollback", "--last", wanted=pc.exit_after("If it"), answer="y")
    assert pc.tree() == before
    assert not [name for name in os.listdir(pc.local("/boot")) if name.endswith(".tmp")]
    _setup_again(pc)
    pc.gate()


class DuringDracut(fakes.FaultPlan):
    """Something happens while the ``nth`` dracut of a command works: ``action(env)``"""

    def __init__(self, action, nth=1):
        super().__init__()
        self._action = action
        self._left = nth

    def hit(self, point, path, env):
        super().hit(point, path, env)
        if point == "runner:before" and path.startswith("/usr/bin/dracut "):
            self._left -= 1
            if self._left == 0:
                self._action(env)


class Orphan:
    """
    The dracut that goes on after "kill -9" of the setup-vfio that started
    it. It has a session of its own, and it holds the setup lock.
    """

    PID = 4242

    def __init__(self, pc):
        self.pc = pc
        pc.killed("setup-vfio", "runner:before", path="/usr/bin/dracut *")
        pc.build.write(_image() + ".tmp", b"half of an image", mode=0o600)
        pc.build.process(self.PID, "dracut", "/usr/bin/bash")
        self._lock = os.open(pc.local(txn.SETUP_LOCK), os.O_RDWR)
        fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def end(self):
        """It is done: the image is a new one, and the lock is free"""
        image, _errors = fakes.FakeDracut(self.pc.build).build(KERNEL)
        self.pc.build.write(_image() + ".tmp", image.to_bytes(), mode=0o600)
        os.replace(self.pc.local(_image() + ".tmp"), self.pc.local(_image()))
        self.pc.build.remove("/proc/%d" % self.PID)
        os.close(self._lock)


def _guard(pc):
    """Step 7: the installed hook and what a VM must never get"""
    address, disk, esp = pc.fedora_ssd()
    assert address == pc.build.NVME
    storage = ("holds host storage", "host-storage")
    keyboard = ("carries a keyboard of the host", "host-input")
    refused = [
        (_pci_device(address), "a PCI hostdev with `managed='no'` gives", *storage),
        (_nvme_disk(address), "holds that address gives", *storage),
        *((_block_disk(path), "a path from above, give", *storage) for path in disk + esp),
        (_usb_device(pc.build.KEYBOARD_ID), "The USB keyboard as a hostdev gives", *keyboard),
        # Section 14 says that the mouse does the same as this adapter
        (_usb_device(pc.build.MOUSE_ID), "adapter as a USB hostdev gives", *keyboard),
    ]
    for device, words, sentence, code in refused:
        status, error = _by_hand(pc, pc.drill(DRILL, 2, device), "prepare", "begin", "-")
        wanted = pc.exit_after("%s `%s`," % (words, code))
        assert (status, pc.pool(), pc.ledgers()) == (wanted, 0, [])
        _says(error, sentence)
        _says(pc.vms.journal[-1], code)

    # Only the first of them is ever defined
    pc.vms.define(pc.drill(DRILL, 2, refused[0][0]))
    assert pc.check(ERRORS).problems() == [("domain-guard:" + DRILL, "error")]
    _says(pc.vms.start(DRILL), "holds host storage")
    pc.vms.undefine(DRILL)

    joystick = pc.drill(DRILL, 2, _usb_device(pc.build.JOYSTICK_ID))
    allowed = pc.exit_after("link in `/dev/input/by-path/` is allowed,")
    assert pc.exit_after("If a device that must be refused gives") == allowed
    assert _by_hand(pc, joystick, "prepare", "begin", "-") == (allowed, "")
    assert pc.pool() == 1024
    assert _by_hand(pc, joystick, "release", "end", "-") == (0, "")
    assert (pc.pool(), pc.ledgers()) == (0, [])
    assert [domain.name() for domain in pc.vms.conn.listAllDomains()] == [VM]


def _by_hand(pc, xml, *args):
    """The hook as root runs it in a terminal, with ``xml`` in test.xml"""
    pc.typed.add("sudo %s %s %s < test.xml" % (HOOK, DRILL, " ".join(args)))
    return pc.vms.hook(xml, DRILL, *args)


def _part_e8(pc, start):
    """Step 8 of part E, long after the others: a kernel of that time is gone"""
    applied, *older = pc.transactions("setup-vfio")
    for kver in UPDATES[1:]:
        _assert_bound(pc)
        pc.build.dnf_kernel(kver)
        assert pc.early(kver)
        pc.reboot()
    assert not os.path.exists(pc.local(_image()))
    # The rescue entry was made from that kernel
    assert pc.drivers() == [VFIO, VFIO]
    check = pc.check(WARNINGS)
    assert check.problems() == [(BINDING, "warning")]
    _says(check.text, "No boot entry without early binding remains")
    # The records of part C that are not its business any more
    assert len(older) == 1
    refused = pc.exit_after("(from part C) is refused with")
    out = pc.run("rollback", older[0], wanted=refused, answer="y")
    assert applied in out
    refusals = pc.json("rollback", older[0], wanted=refused)["plan"]["refusals"]
    _says(refusals[0]["code"], "later-transaction")
    nothing = pc.exit_after('print "Nothing to do"')
    for txid in pc.transactions("setup-vfio", "rolled-back"):
        _says(pc.run("rollback", txid, wanted=nothing, answer="y"), "Nothing to do")
    # "rollback --last" would take the hook away
    last = pc.json("rollback", "--last", "--dry-run")["plan"]
    assert last["changes"][0]["target"] == HOOK

    out = pc.run("rollback", applied, wanted=pc.exit_after("with its TXID"), answer="y")
    _says(out, "Skip <version> (kernel removed since the change)")
    assert not any(pc.early(kver) for kver in UPDATES)
    # The owner makes a new one, so part H does not count its files
    pc.build.rescue(kver=UPDATES[-1])
    start.update((path, state) for path, state in pc.tree().items() if "0-rescue" in path)
    _setup_again(pc)
    pc.gate()


def _part_f(pc):
    # 1 and 2, with fewer cycles
    pc.gate()
    for _cycle in range(3):
        assert pc.vms.start(VM) is None
        pc.vms.destroy(VM)
        assert (pc.drivers(), pc.pool(), pc.ledgers()) == ([VFIO, VFIO], 0, [])

    # 3. The guard answers while a GPU driver has the card, else libvirt does
    guard = "is driven by the host driver"
    libvirts = "must be manually detached from the host"
    for blacklist, drivers, message in (
        ("vfio_pci", HOST_DRIVERS, guard),
        ("vfio_pci,nouveau", [None, HOST_DRIVERS[1]], libvirts),
    ):
        pc.boot(typed="module_blacklist=" + blacklist)
        assert pc.check(ERRORS).status("hook") == ["ok"]
        for _start in ("virt-manager", "virsh"):
            lines = len(pc.vms.journal)
            _says(pc.vms.start(VM), message)
            assert (pc.drivers(), pc.pool(), pc.ledgers()) == (drivers, 0, [])
            prepare = pc.vms.journal[lines]
            assert prepare.startswith("prepare %s: " % VM)
            assert prepare.endswith("(gpu-in-use-by-host)") == (message == guard)
    _says("(gpu-in-use-by-host)", "gpu-in-use-by-host")
    pc.reboot()

    # 4
    pc.gate()
    copy = pc.vms.dumpxml(VM).replace("managed='no'", "managed='yes'")
    assert copy.count("managed='yes'") == 2
    assert pc.vms.create(copy) is None
    pc.vms.destroy(VM)
    assert (pc.drivers(), pc.pool()) == ([VFIO, VFIO], 0)
    pc.gate()


def _differences(start, end):
    """What is another one in ``end``, without the files of kernels that came or went"""
    changed = {path for path in {**start, **end} if start.get(path) != end.get(path)}
    kernels = (KERNEL, *UPDATES)
    return sorted(path for path in changed if not any(kver in path for kver in kernels))


def _part_h(pc, start):
    """The protections: only the files of blueVM are new, and nothing else changed"""
    running = ("/dev/", "/proc/", "/sys/")
    changed = _differences(start, pc.tree())
    assert [path for path in changed if not path.startswith(running)] == [
        DRACUT_CONF,
        "/etc/libvirt/hooks",
        "/etc/libvirt/hooks/qemu.d",
        HOOK,
        MODPROBE_CONF,
    ]
    assert "amd_iommu" not in pc.read("/proc/cmdline")
    # blueVM started no other program that could change something
    assert {re.sub(" /.*", "", command) for command in pc.changing} == {
        "/usr/bin/dracut --force",
        "/usr/bin/restorecon",
        "/usr/bin/systemctl try-reload-or-restart virtqemud.service",
    }


def _part_i(pc):
    """The commands around the start of the VM, which is nothing for a fake host"""
    pc.run("rollback", pc.newest("setup-vfio"), answer="y")
    pc.reboot()
    assert pc.drivers() == HOST_DRIVERS
    pc.run("hugepages", "alloc", "--profile", "balanced", answer="y")
    pc.run("remove-hooks", answer="y")
    assert pc.pool() == 8192
    pc.run("hugepages", "free", answer="y")
    assert (pc.pool(), pc.ledgers()) == (0, [])
    _setup_again(pc)
    pc.run("install-hooks", answer="y")
    pc.gate()


def _part_k(pc):
    """The shared memory file of Looking Glass. Only the real QEMU opens it by itself."""
    # 1
    outs = [pc.run("setup-looking-glass", "--dry-run", user=user) for user in (False, True)]
    plans = [re.findall(r"^Plan: .*$", out, re.MULTILINE) for out in outs]
    assert len(plans[0]) == 1
    assert plans[0] == plans[1]
    out = pc.run("setup-looking-glass", answer="y")
    assert plans[0][0] in out
    _says(out, "No restart is needed.")
    assert _shared_memory(pc) == (True, 0)
    _says(pc.run("setup-looking-glass", answer="y"), "Nothing to do.")

    # 2
    pc.reboot()
    assert _shared_memory(pc) == (True, 0)

    # 3
    [size] = re.findall(r"\(([0-9]+) for 32 MiB\)", _checklist())
    assert pc.vms.start(VM) is None
    fakes.SharedMemory(pc.env()).grow(int(size))
    pc.build.process(4243, "qemu-system-x86", opened=[lgshm.SHM_PATH])
    assert _shared_memory(pc) == (True, 32 << 20)

    # 4
    out = pc.run("rollback", pc.newest("setup-looking-glass"), answer="y")
    _says(out, "It disappears at the next restart.")
    assert _shared_memory(pc) == (True, 32 << 20)
    pc.build.remove("/proc/4243")
    pc.reboot()
    assert not os.path.lexists(pc.local(lgshm.SHM_PATH))
    pc.gate()


def _commands():
    """The commands of blueVM that section 14 gives, as Host.typed has them"""
    spans = [span.replace("; echo $?", "") for span in re.findall("`([^`\n]+)`", _checklist())]
    return {span for span in spans if re.match(r"(sudo )?((\./)?bluevm-host|%s) " % HOOK, span)}


def test_bluevm_hostflow_checklist(path):
    # Every command that section 14 gives the owner, in the order of its
    # parts. "sudo bluevm-host" is an euid of 0, and the answer is always y.
    pc = PC(path)
    pc.checkout()
    start = pc.tree()
    for part in (_part_a, _part_b, _part_c, _part_d, _part_e, _part_f):
        part(pc)
    _part_h(pc, start)
    _part_e8(pc, start)
    _part_i(pc)
    _part_h(pc, start)
    _part_k(pc)
    commands = _commands()
    assert {"sudo bluevm-host setup-vfio", "sudo %s --self-test" % HOOK} <= commands
    assert commands - pc.typed == set()
    # Every exit status that section 14 names was the one of its command
    left = [
        _checklist()[found.start() - 60 : found.end()]
        for found in re.finditer(r"\bexits? ([0-9]+)", _checklist())
        if found.start(1) not in pc.named
    ]
    assert left == []
    # Only polkit asks for its password, so nobody can try this here
    assert re.findall("`(pkexec bluevm-host[^`]*)`", _checklist()) == ["pkexec bluevm-host check"]

    # What the part "Install blueVM" names for the way back
    pc.run("remove-hooks", answer="y")
    pc.run("remove-vfio", answer="y")
    pc.reboot()
    assert not any(pc.early(kver) for kver in UPDATES)
    assert _differences(start, pc.tree()) == ["/proc/cmdline", "/proc/sys/kernel/osrelease"]


#############################
# The first day, and errors #
#############################


def test_bluevm_hostflow_first_day(path):
    # What the owner does, one after the other. With enough free memory each
    # "check" names the next command and nothing else.
    pc = PC(path)
    start = pc.tree()
    check = pc.check(ERRORS)
    assert "sudo bluevm-host setup-vfio" in check.advice()[0]
    pc.boot("rescue")
    assert pc.check(ERRORS).advice() == check.advice()
    pc.reboot()
    assert "Nothing to do." in pc.run("setup-iommu", answer="y")

    # Without a yes and without root nothing changes
    no = {"": "Nothing was changed.", "n": "Nothing was changed.", None: "run it in a terminal"}
    for answer, message in no.items():
        assert message in pc.run("setup-vfio", wanted=NOT_CONFIRMED, answer=answer)
    assert "sudo bluevm-host setup-vfio" in pc.run("setup-vfio", wanted=NEEDS_ROOT, user=True)
    assert pc.tree() == start

    out = pc.run("setup-vfio", answer="y")
    txid = pc.newest("setup-vfio")
    assert "Undo: sudo bluevm-host rollback " + txid in out
    assert set(pc.check(WARNINGS).advice()[:-1]) == {"Restart the computer."}
    pc.reboot()
    assert pc.check(user=True).problems() == []
    assert pc.check(WARNINGS).advice() == ["Run 'sudo bluevm-host install-hooks'."]
    pc.run("install-hooks", answer="y")
    assert "\nNo problems found.\n" in pc.check().text

    pc.add_vm()
    pc.gate()
    assert pc.vms.start(VM) is None
    pc.vms.destroy(VM)
    # A second time, there is nothing to do
    tree = pc.tree()
    for command in ("setup-iommu", "setup-vfio", "install-hooks"):
        assert "Nothing to do." in pc.run(command, answer="y")
    assert pc.tree() == tree


def test_bluevm_hostflow_other_order(path):
    # The hook first, and a VM that is started before its time: every start is
    # refused, and what "check" says then leads to the same host in the end
    pc = PC(path)
    pc.add_vm()
    unmanaged = pc.vms.UNMANAGED % RTX
    assert pc.vms.start(VM) == unmanaged
    pc.run("install-hooks", answer="y")
    assert "is driven by the host driver nouveau" in pc.vms.start(VM)
    pc.run("setup-vfio", answer="y")
    assert "is driven by the host driver nouveau" in pc.vms.start(VM)
    assert (pc.pool(), pc.ledgers(), pc.drivers()) == (0, [], HOST_DRIVERS)
    pc.reboot()
    pc.gate()
    assert pc.vms.start(VM) is None
    pc.vms.destroy(VM)

    # Without the hook nobody makes the pages
    pc.run("remove-hooks", answer="y")
    assert pc.vms.start(VM) == pc.vms.NO_MEMORY
    assert pc.check(WARNINGS).advice() == ["Run 'sudo bluevm-host install-hooks'."]

    (path / "other").mkdir()
    other = PC(path / "other")
    other.configure()
    pc.run("install-hooks", answer="y")
    assert pc.tree() == other.tree()


def test_bluevm_hostflow_rescue(path):
    # Step 3 of part C: the desktop does not come up after the restart. A
    # start with the entry that setup-vfio names at its end leads back, and
    # so does one with the escape, with either command.
    pc = PC(path)
    start = pc.tree()
    entries = fakes.FakeGrubby(pc.build).entries()
    [rescue] = [entry["title"] for entry in entries if entry["kver"].startswith("0-rescue-")]
    for how, drivers in (
        ({"entry": "rescue"}, ["nouveau", VFIO]),
        ({"typed": "module_blacklist=vfio_pci"}, HOST_DRIVERS),
    ):
        for command in (("rollback", "--last"), ("remove-vfio",)):
            assert '\n2. Choose "%s";' % rescue in pc.run("setup-vfio", "--yes")
            pc.boot(**how)
            assert (pc.drivers(), len(pc.nodes())) == (drivers, 4)
            pc.run(*command, answer="y")
            pc.reboot()
            assert (pc.drivers(), pc.early()) == (HOST_DRIVERS, False)
            assert _differences(start, pc.tree()) == [], command


def test_bluevm_hostflow_no_rescue(path):
    # Part C stops at a PC without a rescue entry, and this is why: only the
    # escape of step 5 is left. "check" also names it as the reason when
    # somebody makes it permanent.
    pc = PC(path, rescue=False)
    out = pc.run("setup-vfio", answer="y")
    assert "Warning: No boot entry is left without early binding." in out
    pc.reboot()
    left = pc.check(WARNINGS)
    assert left.status(BINDING) == ["ok", "warning"]
    assert "No boot entry without early binding remains" in left.text
    escape = "module_blacklist=vfio_pci"
    pc.boot(typed=escape)
    assert (pc.drivers(), len(pc.nodes())) == (HOST_DRIVERS, 4)
    pc.reboot()
    assert pc.drivers() == [VFIO, VFIO]

    def grubby(option):
        fakes.FakeGrubby(pc.env())(["/usr/bin/grubby", "--update-kernel=ALL", option], None)

    grubby("--args=" + escape)
    check = pc.check(WARNINGS)
    assert check.status(BINDING) == ["ok", "warning", "warning"]
    assert "The default boot entry blacklists vfio_pci" in check.advice()[0]
    pc.reboot()
    assert pc.drivers() == HOST_DRIVERS
    assert pc.check(ERRORS).advice()[0] == check.advice()[0]
    grubby("--remove-args=" + escape)
    pc.reboot()
    assert pc.check(WARNINGS).problems() == left.problems()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_hostflow_cancelled(path, command, signum):
    # Step 5 of part E while each of two images is made: dracut is never
    # stopped in its work, and what it made is taken back
    pc = PC(path)
    if command == "remove-vfio":
        pc.configure()
    pc.build.dnf_kernel(UPDATES[0])
    before = pc.tree()
    for number in (1, 2):
        cancel = DuringDracut(lambda env: setattr(env, "cancel", signum), number)
        env = pc.env(answer="y", faults=cancel)
        assert _cancelled_by(signum) in "".join(pc.call(env, command, wanted=RESTORED))
        built = {call[-1] for call in env.runner.calls if call[0] == "/usr/bin/dracut"}
        assert len(built) == number
        assert pc.tree() == before
        assert pc.newest(command, "failed-restored")
    # Nothing is in the way of the next one
    pc.run(command, answer="y")
    pc.reboot()
    assert pc.drivers() == ([VFIO, VFIO] if command == "setup-vfio" else HOST_DRIVERS)


def test_bluevm_hostflow_cancelled_wait(path):
    # libvirt gives install-hooks no answer, and the owner does not want to
    # wait. "history" says at which step it ended, and the hook is gone again.
    pc = PC(path)
    before = pc.tree()
    env = pc.env(answer="y")

    def no_answer():
        env.cancel = signal.SIGINT
        raise ConnectionRefusedError("no answer")

    env.connect = no_answer
    out = "".join(pc.call(env, "install-hooks", wanted=RESTORED))
    assert _cancelled_by(signal.SIGINT) in out
    assert pc.tree() == before
    history = pc.run("history", pc.newest("install-hooks", "failed-restored"))
    assert re.findall(r"(?m)^\d\. .*: ([a-z]+)$", history) == ["undone"] * 3 + ["failed"]
    # Nothing is in the way of the next one
    pc.run("install-hooks", answer="y")
    assert pc.check(ERRORS).status("hook") == ["ok"]


def test_bluevm_hostflow_killed(path):
    # Step 5 of part E when dracut ends while the rollback waits for its
    # lock: the plan is another one then, and the next rollback does it
    pc = PC(path)
    before = pc.tree()
    orphan = Orphan(pc)
    check = pc.check(ERRORS)
    assert check.status("setup-transactions") == ["error"]
    txid = pc.newest("setup-vfio", "applying")
    assert "sudo bluevm-host rollback " + txid in check.advice()[0]
    plan = pc.json("setup-vfio", "--dry-run", wanted=REFUSED)["plan"]
    codes = [refusal["code"] for refusal in plan["refusals"]]
    assert codes == ["package-manager", "open-transaction"]

    waited = []

    def sleep(seconds):
        waited.append(seconds)
        if len(waited) == 5:
            orphan.end()
        pc.seams["monotonic"].sleep(seconds)

    out = pc.run("rollback", "--last", wanted=PLAN_CHANGED, answer="y", sleep=sleep)
    _says(out, "Something changed while this command waited", "The plan above is the new one")
    assert pc.early()
    pc.run("rollback", "--last", answer="y")
    assert pc.tree() == before
    assert pc.transactions("setup-vfio", "rolled-back") == [txid]


def _named(text):
    """The commands of bluevm-host that ``text`` tells the owner to run, in its order"""
    return [words.split() for words in re.findall("'sudo bluevm-host ([^']+)'", text)]


# The command that is killed: what ran before it, and where it is then
KILLED = {
    "setup-vfio": (["install-hooks"], "runner:before", "/usr/bin/dracut *"),
    "remove-vfio": (["setup-vfio"], "runner:before", "/usr/bin/dracut *"),
    "install-hooks": (["setup-vfio"], "fsync-dir", HOOK),
}


@pytest.mark.parametrize("command", list(KILLED))
@pytest.mark.parametrize("way", ["--last", "named"])
def test_bluevm_hostflow_unfinished(path, command, way):
    # What works beside an unfinished change is what "check" says, and the
    # commands that the answers name lead from there back to the start
    pc = PC(path)
    start = pc.tree()
    before, point, where = KILLED[command]
    for done in before:
        pc.run(done, "--yes")
    pc.killed(command, point, path=where)
    unfinished = pc.newest(command, "applying")

    # owner-10. The restart that setup-vfio still needs would come with one
    # half of remove-vfio.
    check = pc.check(ERRORS)
    [result] = check.found("setup-transactions")
    assert "Restart the computer." not in check.advice()
    sentence = "Only (.*)the hugepages commands work until this change is undone\\."
    works = re.match(sentence, result["detail"]).group(1)
    named = _named(result["advice"])[:1]
    # The other results begin with the same command
    for result in check.results:
        named += _named(result["advice"] or "")[:1]
    for operation in txn.OPERATION_CHANGE_IDS:
        refused = operation not in works
        out = pc.run(operation, wanted=REFUSED if refused else 0, answer="y")
        assert ("(open-transaction)" in out) is refused, operation
        named += _named(out)[:1] if refused else []
    assert ("remove-hooks" in works) is (command != "install-hooks")
    for args in (["alloc", "--gib", "2"], ["status"], ["free"], ["free", "--stale"]):
        pc.run("hugepages", *args, answer="y")

    # guide-5. A remove-hooks that came later cannot be undone before this
    # change, so --last does not mean that one.
    for later in pc.transactions("remove-hooks"):
        out = pc.run("rollback", later, wanted=REFUSED, answer="y")
        named += _named(out)[:1]
    assert named == [["rollback", unfinished]] * len(named)
    words = ["rollback", "--last"] if way == "--last" else named[0]
    assert "Roll back %s (%s, " % (unfinished, command) in pc.run(*words, answer="y")
    assert pc.transactions(command, "rolled-back") == [unfinished]
    outs = [pc.run("rollback", "--last", answer="y") for _record in range(3)]
    assert "Nothing to do" in outs[-1]
    pc.reboot()
    assert _differences(start, pc.tree()) == []


@pytest.mark.parametrize("state", ["rolling-back", "rollback-failed"])
def test_bluevm_hostflow_hook_wanted(path, state):
    # The owner undoes remove-hooks to have the hook again, and that rollback
    # does not finish. The commands that the answers name lead to it.
    pc = PC(path)
    pc.run("install-hooks", "--yes")
    pc.run("remove-hooks", "--yes")
    txid = pc.newest("remove-hooks")
    if state == "rolling-back":
        pc.killed("rollback --last", "undo:1:undo")
        out = pc.check(ERRORS).text
    else:
        pc.build.write(txn.TxStore.txdir(txid) + "/backup/0-0.bin", "damaged", mode=0o600)
        out = pc.run("rollback", "--last", wanted=INCOMPLETE, answer="y")
    assert pc.transactions("remove-hooks", state) == [txid]
    abandon = ["rollback", txid, "--abandon"]
    assert "sudo bluevm-host " + " ".join(abandon) in out
    [install] = _named(pc.run(*abandon, answer="y"))
    pc.run(*install, answer="y")
    assert pc.check(ERRORS).status("hook") == ["ok"]


def test_bluevm_hostflow_hook_not_written(path):
    # install-hooks is killed before there is a hook. Unlike a remove-hooks
    # it has not done its job then: what it made is named.
    pc = PC(path)
    start = pc.tree()
    hooks = os.path.dirname(os.path.dirname(HOOK))
    pc.killed("install-hooks", "label", path=hooks)
    txid = pc.newest("install-hooks", "applying")
    out = pc.run("rollback", txid, "--abandon", answer="y")
    commands = [line.strip() for line in out.splitlines() if line.strip().startswith("sudo ")]
    assert commands == ["sudo rmdir " + hooks]
    os.rmdir(pc.local(hooks))
    assert pc.tree() == start


@pytest.mark.parametrize("mode", [mode for mode in fakes.FakeDracut.MODES if mode != "noise"])
def test_bluevm_hostflow_dracut_fails(path, mode):
    # dracut fails, is killed, or makes an image without early binding. The
    # PC starts as it did before, and the next try finds nothing in its way.
    pc = PC(path)
    before = pc.tree()
    fakes.FakeDracut(pc.build).script(mode)
    out = pc.run("setup-vfio", wanted=RESTORED, answer="y")
    assert "The change failed: " in out
    assert "The previous state was restored." in out
    # What a killed dracut has in /var/tmp is not blueVM's
    pc.build.remove(fakes.FakeDracut.WORKDIR)
    assert pc.tree() == before
    assert pc.check(ERRORS).actions()[BINDING] == "setup-vfio"
    pc.run("setup-vfio", answer="y")
    pc.reboot()
    assert pc.drivers() == [VFIO, VFIO]


def test_bluevm_hostflow_not_restored(path):
    # Neither the change nor the way back works: the commands that are left
    # for the owner are named, and "rollback --last" is one that does it all
    pc = PC(path)
    before = pc.tree()
    fakes.FakeDracut(pc.build).script("module")
    plan = fakes.FaultPlan().at("rename", path=_image())
    out = pc.run("setup-vfio", wanted=INCOMPLETE, answer="y", faults=plan)
    txid = pc.newest("setup-vfio", "restore-failed")
    commands = [line.strip() for line in out.splitlines() if line.strip().startswith("sudo ")]
    assert commands[-1] == "sudo bluevm-host rollback " + txid
    [backup] = re.findall(r"^sudo cp \S*\s*(/var/lib/bluevm/\S+) %s" % _image(), commands[0])
    with open(pc.local(backup), "rb") as f:
        assert f.read() == b"fake initramfs"
    assert commands[-1] in pc.check(ERRORS).advice()[0]
    assert "(open-transaction)" in pc.run("setup-vfio", wanted=REFUSED, answer="y")
    pc.run("rollback", "--last", answer="y")
    assert pc.tree() == before


def test_bluevm_hostflow_power_cut(path):
    # The power goes at any moment of setup-vfio, except while blueVM only
    # writes its own records. With everything on the disk that was written,
    # the PC starts with a whole image, its desktop has the iGPU, and
    # "rollback --last" leads back.
    pc = PC(path)
    start = pc.tree()
    count = 0

    def make():
        # Every run at the same time, so that all of them are the same
        nonlocal count
        count += 1
        shutil.copytree(pc.root, path / str(count) / "root", symlinks=True)
        return fakes.b550_env(path / str(count), connect=pc.seams["connect"])

    argv = ["setup-vfio", "--yes"]
    points = [
        point
        for point in fakes.run_points(make, argv)
        if not (point.path or "").startswith(("/var/lib/bluevm", "/run/bluevm"))
    ]
    copies = fakes.crash_copies(make, argv, points)
    pc.later(minutes=60)
    bound = set()
    for point, root in copies:
        pc.root = pc.build.root = root
        if point.path.startswith("/usr/bin/dracut "):
            pc.build.write(_image() + ".tmp", fakes.FakeImage.CUT, mode=0o600)
        pc.reboot()
        assert fakes.FakeImage.read(pc.build, _image()).whole, point
        assert "card0" in pc.nodes(), point
        bound.add(tuple(pc.drivers()))
        pc.run("rollback", "--last", "--yes")
        pc.reboot()
        assert _differences(start, pc.tree()) == [], point
        shutil.rmtree(os.path.dirname(root))
    assert bound == {tuple(HOST_DRIVERS), ("nouveau", VFIO), (VFIO, VFIO)}


@pytest.mark.parametrize("command", ["rollback", "remove-vfio"])
@pytest.mark.parametrize("arrives", ["before the restart", "later"])
def test_bluevm_hostflow_kernel_update(path, command, arrives):
    # dnf brings a kernel after setup-vfio. Its image binds the card as well,
    # and either way back makes one that does not.
    pc = PC(path)
    start = pc.tree()
    if arrives == "later":
        pc.configure()
        pc.build.dnf_kernel(UPDATES[0])
        pc.reboot()
    else:
        pc.run("setup-vfio", "--yes")
        pc.build.dnf_kernel(UPDATES[0])
        pc.reboot()
        pc.run("install-hooks", "--yes")
    assert UPDATES[0] in pc.read("/proc/cmdline")
    assert pc.early(UPDATES[0])
    _assert_bound(pc)

    # The old kernel, chosen in the GRUB menu, starts the same way
    pc.boot(KERNEL)
    assert KERNEL in pc.read("/proc/cmdline")
    _assert_bound(pc)
    pc.reboot()

    args = [pc.newest("setup-vfio")] if command == "rollback" else []
    pc.run(command, *args, answer="y")
    assert pc.check(WARNINGS).advice()[0] == "Restart the computer."
    pc.reboot()
    assert [pc.early(), pc.early(UPDATES[0])] == [False, False]
    assert pc.check(ERRORS).actions() == {BINDING: "setup-vfio"}
    pc.run("remove-hooks", answer="y")
    kernel = ["/proc/cmdline", "/proc/sys/kernel/osrelease"]
    assert _differences(start, pc.tree()) == kernel


def test_bluevm_hostflow_rescue_kernel_removed(path):
    # The third update removes the kernel that the rescue entry was made
    # from. "check" says that it no longer starts, and its steps lead to a
    # new one, with the commands that the checklist has too.
    commands = vfio.rescue_commands()
    lines = [line.strip() for line in _checklist().splitlines()]
    assert lines[lines.index(commands[0]) :][: len(commands)] == commands
    pc = PC(path)
    pc.configure()
    for kver in UPDATES:
        _assert_bound(pc)
        pc.build.dnf_kernel(kver)
        pc.reboot()
    with pytest.raises(fakes.DoesNotStart):
        pc.boot("rescue")
    pc.build.default_entry(UPDATES[-1])
    pc.reboot()
    check = pc.check(WARNINGS)
    assert check.problems() == [(BINDING, "warning")]
    assert "the kernel %s it was made from has been removed." % KERNEL in check.text
    # First remove-vfio, so that kernel-install runs without early binding
    steps = "'sudo bluevm-host remove-vfio', then these commands, which take a few minutes, "
    steps += "\n".join(["and then 'sudo bluevm-host setup-vfio':", *commands, ""])
    assert steps in check.advice()[0]
    pc.run("remove-vfio", answer="y")
    pc.build.rescue(kver=UPDATES[-1])
    pc.run("setup-vfio", answer="y")
    pc.reboot()
    _assert_bound(pc)
    pc.boot("rescue")
    assert pc.drivers() == ["nouveau", VFIO]


def test_bluevm_hostflow_updates_at_work(path):
    # Another update is at work: nothing starts, and nothing is changed
    pc = PC(path)
    before = pc.tree()
    out = pc.run("setup-vfio", wanted=REFUSED, answer="y", rpm_lock=fakes.FakeRpmLock(busy=True))
    assert "(package-manager)" in out
    # One dracut is several processes, which are one reason
    for pid in (4711, 4712):
        pc.build.process(pid, "dracut", "/usr/bin/bash")
    out = pc.run("setup-vfio", wanted=REFUSED, answer="y")
    assert [line.strip() for line in out.splitlines() if "package-manager" in line] == [
        "Refused (package-manager): dracut is changing packages or boot files; wait until it "
        "finishes, then run the command again."
    ]
    for pid in (4711, 4712):
        pc.build.remove("/proc/%d" % pid)
    assert pc.tree() == before


def _uninstall(pc):
    """Without blueVM's package, or with that of Fedora: its code is gone, what it made is not"""
    shutil.rmtree(pc.local(fakes.CODE_DIR))


def _by_hand_vfio(pc):
    """Section 11.6: rm of both files, then dracut --regenerate-all --force"""
    for hostpath in (MODPROBE_CONF, DRACUT_CONF):
        os.unlink(pc.local(hostpath))
    for kver in os.listdir(pc.local("/usr/lib/modules")):
        image, _errors = fakes.FakeDracut(pc.build).build(kver)
        pc.build.write(_image(kver), image.to_bytes(), mode=0o600)


@pytest.mark.parametrize("state", ["remove", "rollback", "removed"])
def test_bluevm_hostflow_uninstalled(path, state):
    # The package goes before the changes are undone (section 11.6). The
    # records may go too; if not, both ways to undo them still work later.
    pc = PC(path)
    start = pc.tree()
    pc.add_vm()
    pc.configure()
    _uninstall(pc)

    # VMs and kernel updates go on as before, without the tmpfiles entry too
    for kver in (None, UPDATES[0]):
        if kver:
            pc.build.dnf_kernel(kver)
        pc.reboot()
        pc.build.remove("/run/bluevm")
        assert pc.vms.start(VM) is None
        assert (pc.drivers(), pc.pool(), len(pc.ledgers())) == ([VFIO, VFIO], 8192, 1)
        pc.vms.destroy(VM)
        assert (pc.pool(), pc.ledgers()) == (0, [])
    pc.boot("rescue")
    assert (pc.drivers(), len(pc.nodes())) == (["nouveau", VFIO], 4)
    pc.reboot()

    # The way back by hand
    os.unlink(pc.local(HOOK))
    _by_hand_vfio(pc)
    if state == "removed":
        pc.build.remove("/var/lib/bluevm")
        pc.build.remove("/run/bluevm")
    pc.reboot()
    assert (pc.drivers(), len(pc.nodes())) == (HOST_DRIVERS, 4)
    left = [os.path.dirname(os.path.dirname(HOOK)), os.path.dirname(HOOK)]
    code = [path for path in start if path.startswith(fakes.CODE_DIR)]
    changed = [path for path in _differences(start, pc.tree()) if not path.startswith("/proc/")]
    assert sorted(set(changed) - set(code) - {"/usr/share"}) == left

    # blueVM comes back, sees a host without its changes, and works again
    check = pc.check(ERRORS)
    assert check.actions() == {BINDING: "setup-vfio", "hook": "install-hooks"}
    if state == "remove":
        assert "Nothing to do." in pc.run("remove-vfio", answer="y")
        pc.run("remove-hooks", answer="y")
    elif state == "rollback":
        for _record in range(2):
            assert "Already undone: " in pc.run("rollback", "--last", answer="y")
        assert "Nothing to do" in pc.run("rollback", "--last", answer="y")
    else:
        assert "No change is recorded." in check.text
        left = []
    assert not any(os.path.exists(pc.local(path)) for path in left)
    pc.configure()
    pc.gate()


def test_bluevm_hostflow_new_package(path):
    # A later build of the package has another hook. The installed one goes on
    # until install-hooks runs again, which a running VM does not notice.
    pc = PC(path)
    pc.add_vm()
    pc.configure()
    old = pc.read(HOOK)
    package = fakes.CODE_DIR + "/virtinst/bluevm/qemuhook.py"
    pc.build.write(package, pc.read(package) + "# A later build\n")
    assert pc.check(WARNINGS).actions() == {"hook": "install-hooks"}
    assert pc.vms.start(VM) is None
    pc.run("install-hooks", answer="y")
    assert pc.read(HOOK) == pc.read(package) != old
    pc.vms.destroy(VM)
    assert (pc.pool(), pc.ledgers()) == (0, [])
    pc.gate()
    # The hook of the package that is gone comes back with its record
    pc.run("rollback", "--last", answer="y")
    assert pc.read(HOOK) == old


def test_bluevm_hostflow_pages(path):
    # Pages that somebody reserved after the start of the PC serve every VM
    # and stay when it stops; those that the hook made go with their VM
    pc = PC(path)
    pc.add_vm()
    pc.configure()
    for command in (("alloc", "--profile", "balanced"), ("status",)):
        assert "8192" in pc.run("hugepages", *command, answer="y")
    assert "(manual-exists)" in pc.run("hugepages", "alloc", "--gib", "2", wanted=REFUSED)
    # The hook adds none to them
    pages = []
    for _start in range(2):
        assert pc.vms.start(VM) is None
        pages.append(pc.pool())
        pc.vms.destroy(VM)
        pages.append(pc.pool())
    assert pages == [8192] * 4
    pc.run("hugepages", "free", answer="y")
    assert "Nothing to do." in pc.run("hugepages", "free", answer="y")
    assert (pc.pool(), pc.ledgers()) == (0, [])

    # Pages that another program reserved serve the VM too, and stay as well
    pc.vms.kernel().set_persistent(PAGE_KIB, 1024)
    assert pc.vms.start(VM) is None
    pages = [pc.pool()]
    pc.vms.destroy(VM)
    pages.append(pc.pool())
    assert "Nothing to do." in pc.run("hugepages", "free", answer="y")
    assert (pages, pc.pool(), pc.ledgers()) == ([8192, 1024], 1024, [])
    pc.vms.kernel().set_persistent(PAGE_KIB, 0)

    # Too little memory: nothing is reserved, by the command or by the hook
    pc.build.meminfo(pc.build.MEMORY_KIB, 17 * GIB_KIB)
    out = pc.run("hugepages", "alloc", "--profile", "balanced", wanted=REFUSED, answer="y")
    assert "(low-memory)" in out
    assert "needs 18.7 GiB of free memory" in pc.vms.start(VM)
    assert pc.vms.journal[-2].endswith("(low-memory)")
    assert (pc.pool(), pc.ledgers()) == (0, [])


def test_bluevm_hostflow_lost_vm(path):
    # The computer is reset while a VM runs, or QEMU goes without a word to
    # the hook: the pages are not lost for ever, and the VM starts again
    pc = PC(path)
    pc.add_vm()
    pc.configure()
    assert pc.vms.start(VM) is None
    pc.reboot()
    assert (pc.drivers(), pc.pool(), pc.ledgers()) == ([VFIO, VFIO], 0, [])
    pc.gate()
    assert pc.vms.start(VM) is None
    pc.later(minutes=1)
    # It runs, so its pages are not stale
    assert "Nothing to do." in pc.run("hugepages", "free", "--stale", answer="y")
    pc.vms.destroy(VM, hook=False)
    assert pc.pool() == 8192
    assert pc.vms.start(VM) is None
    assert pc.pool() == 8192
    assert pc.check().status("hugepages-capacity") == ["ok"]
    pc.vms.destroy(VM, hook=False)
    pc.later(minutes=1)
    # owner-07: nothing else returns these 16 GiB, and check says what does
    check = pc.check(WARNINGS)
    assert check.problems() == [("hugepages-capacity", "warning")]
    [advice] = check.advice()
    [command] = _named(advice)
    pc.run(*command, answer="y")
    assert (pc.pool(), pc.ledgers()) == (0, [])
    assert pc.check().status("hugepages-capacity") == ["ok"]


def test_bluevm_hostflow_not_remapped(path):
    # owner-04: Linux switches interrupt remapping off, as after a kernel
    # update. All that blueVM made is in place, and no VM can have the card.
    pc = PC(path)
    pc.add_vm()
    pc.configure()
    assert pc.check().problems() == []
    pc.build.interrupts(remapped=False)
    for user in (False, True):
        check = pc.check(ERRORS, user=user)
        assert check.problems() == [("iommu", "error")]
        _says(check.text, "Interrupt remapping is off")


def test_bluevm_hostflow_disk_names(path):
    # The two SSDs swap their names between two starts of the PC. The guard
    # keeps Fedora's under each name, and not the other one, which section 14
    # warns about.
    pc = PC(path, disks=("nvme1n1", "nvme0n1"))
    pc.add_vm()
    pc.configure()
    assert pc.fedora_ssd()[0] == pc.build.NVME
    _guard(pc)
    for device in ("/dev/nvme0n1", "/dev/disk/by-id/nvme-OTHER_2"):
        xml = pc.drill(DRILL, 2, _block_disk(device))
        assert _by_hand(pc, xml, "prepare", "begin", "-") == (0, "")
        assert _by_hand(pc, xml, "release", "end", "-") == (0, "")
    assert "does **not** protect it" in _checklist()


@pytest.mark.parametrize("gone", ["/var/lib/bluevm", "/var/lib/bluevm/transactions"])
def test_bluevm_hostflow_no_records(path, gone):
    # Somebody removed the records by hand. A TXID from an old terminal is
    # one that does not exist, not one with a damaged record.
    pc = PC(path)
    pc.run("setup-vfio", "--yes")
    txid = pc.newest("setup-vfio")
    pc.build.remove(gone)
    for args in ((), ("--dry-run",), ("--abandon", "--dry-run")):
        out = pc.run("rollback", txid, *args, wanted=REFUSED, answer="y")
        assert "(record-missing)" in out
        assert "Removing blueVM by hand" in out
        assert "--abandon" not in out


def test_bluevm_hostflow_record_vanishes(path):
    # A record that goes while it is read is a damaged one, not one that never
    # was: its directory is still there
    pc = PC(path)
    pc.run("setup-vfio", "--yes")
    env = pc.env()
    read = env.writer.read

    def gone(hostpath):
        os.unlink(pc.local(hostpath))
        return read(hostpath)

    env.writer.read = gone
    assert txn.TxStore(env).load(pc.newest("setup-vfio"))["state"] == "invalid"


# What libvirt says when polkit does not let a user in, by its error code. The
# last one comes when 30 s go by without an answer.
NOT_LET_IN = {
    "VIR_ERR_AUTH_CANCELLED": "authentication cancelled: user cancelled authentication process",
    "VIR_ERR_AUTH_FAILED": "authentication failed: access denied by policy",
    "VIR_ERR_AUTH_UNAVAILABLE": "authentication unavailable: no polkit agent available to "
    "authenticate action 'org.libvirt.unix.manage'",
    "VIR_ERR_DBUS_SERVICE": "error from service: Timeout was reached",
}


@pytest.mark.parametrize("code", list(NOT_LET_IN))
def test_bluevm_hostflow_password(path, code):
    # Without sudo the desktop asks for a password, because the owner is not
    # in the libvirt group. Nobody has to install libvirt when it gets none,
    # or gets it too late.
    message = NOT_LET_IN[code]
    error = libvirt.libvirtError(message)
    error.err = (getattr(libvirt, code), 0, message, 0, "", *[None] * 4)
    pc = PC(path)

    def refuse():
        raise error

    check = pc.check(ERRORS, user=True, connect=refuse)
    assert check.status("libvirt") == ["error"]
    if code == "VIR_ERR_DBUS_SERVICE":
        _says(check.text, message)
    password, next_step = check.advice()
    assert "Enter it within 30 seconds, or run 'sudo bluevm-host check'." in password
    assert "dnf install" not in check.text
    # The other checks do not need libvirt
    assert "sudo bluevm-host setup-vfio" in next_step


def test_bluevm_hostflow_no_answer(path):
    # libvirt answers nothing at all. Only a user is told about the password,
    # and only at the connection: whoever has one needs no password any more.
    pc = PC(path)

    def second_call(fn, seconds):
        # The connection is made, and the host checks take too long
        if fn == pc.seams["connect"]:
            return fn()
        raise hostrun.LibvirtTimeout("no answer within %s s" % seconds)

    advice = {}
    for user in (True, False):
        for name, deadline in (
            ("connect", fakes.InlineDeadline(timeouts=2)),
            ("lists", second_call),
        ):
            check = pc.check(ERRORS, user=user, call_with_deadline=deadline)
            assert check.status("libvirt") == ["error"]
            advice[user, name] = check.advice()[0]
    busy = "libvirt is busy; a VM may be starting. Try again later."
    password = advice.pop((True, "connect"))
    assert set(advice.values()) == {busy}
    assert "enter it within 30 seconds, or run 'sudo bluevm-host check'." in password
    assert password.endswith("If it did not ask, " + busy)
