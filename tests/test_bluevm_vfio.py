# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/vfio.py: setup-vfio, remove-vfio and the setup
check "gpu-binding" (sections 4.2, 5 and 6.2 of
docs/rancangan/FASE4-BLUEVM-HOST.md).

Most tests run on small hosts: two kernels, a rescue entry, the RTX slot and
the integrated GPU that drives the monitor.
"""

# "== []" also fails for None, and pytest shows what was there instead
# pylint: disable=use-implicit-booleaness-not-comparison

import contextlib
import copy
import datetime
import errno
import fnmatch
import functools
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import signal
import stat
import tempfile
import types

import pytest

from tests import bluevm_fakes as fakes
from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import bootargs, hostcli, hostinspect, hostrun, setupcheck, txn, vfio
from virtinst.bluevm.hostfs import HostFS

OLDEST, OLD, NEW = fakes.SysfsBuilder.KERNELS
NEWER = "6.19.3-300.fc45.x86_64"
NEWEST = "6.20.1-300.fc45.x86_64"
RTX = fakes.SysfsBuilder.RTX
AUDIO = fakes.SysfsBuilder.RTX_AUDIO
IGPU = fakes.SysfsBuilder.IGPU
THIRD = "0000:01:00.2"
VFIO = vfio.VFIO_DRIVER

REFUSED = hostcli.EXIT_REFUSED
RESTORED = hostcli.EXIT_FAILED_RESTORED
INCOMPLETE = hostcli.EXIT_RESTORE_INCOMPLETE

SETUP = ("setup-vfio", "--yes")
REMOVE = ("remove-vfio", "--yes")
UNDO = ("rollback", "--last", "--yes")
OTHER = ("test-other", "--yes")
OTHER_IMAGE = "/boot/initramfs-other.img"
# The calls of dracut among the fault points
DRACUT = "/usr/bin/dracut --force *"

MODPROBE_CONF = vfio.MODPROBE_CONF
DRACUT_CONF = vfio.DRACUT_CONF
RESCUE_IMAGE = "/boot/initramfs-0-rescue-%s.img" % fakes.MACHINE_ID
GIB = 1 << 30
MIB = 1 << 20
CONFIG = fakes.vfio_golden("modprobe.conf")
# What an image with early binding holds in vfio.FORCE_DRIVERS_CONF
FORCED = "rd.driver.pre=vfio_pci\n"

NOTHING = "Nothing to do."
RESTART = (
    "Restart to bind 0000:01:00.0 and 0000:01:00.1 to vfio-pci. Until then the GPU stays with "
    "nouveau and blueVM VMs that use it will not start."
)
UNCHANGED = (
    "The integrated GPU, the boot disk, the rescue boot entry and the kernel command line are not "
    "changed."
)
MONITOR = (
    "Keep the monitor on the motherboard output. If the firmware ever makes the NVIDIA card the "
    "primary display (for example after a CMOS reset), this host may show no picture; keep "
    "another way to log in, such as SSH, and run 'sudo bluevm-host remove-vfio' there."
)
DARK = (
    "If the screen stays dark after a start: Select the normal entry in the boot menu, press e, "
    'add "module_blacklist=vfio_pci" to the end of the line that starts with "linux", and press '
    "Ctrl+X: this one start has no early binding. Then run 'sudo bluevm-host remove-vfio'."
)
NONE_LEFT = "No boot entry is left without early binding."
# What the plan says; the result repeats only the first sentence
WARN_NONE_LEFT = NONE_LEFT + " " + DARK
BACK_TO_HOST = (
    "After the restart the GPU goes back to its host driver, and blueVM VMs that use it will not "
    "start until setup-vfio runs again and the host restarts."
)
MANAGED = (
    "A VM made by hand with managed='yes' can still take the card from its host driver; "
    "'bluevm-host check' lists such VMs."
)
BOUND_AGAIN = (
    "After the restart the GPU goes to vfio-pci again. To give it back to the host, run 'sudo "
    "bluevm-host remove-vfio' before you restart."
)
OPEN_DRIVER = "After the restart, 'bluevm-host check' shows which driver the GPU has."
NEUTRAL = "The configuration files stay. " + OPEN_DRIVER
# What a successful setup-vfio says after "Restart required."
PLUG_IN = (
    "Before you restart, check that the monitor is plugged into the motherboard. The graphics card "
    "will not show a picture any more."
)
ESCAPE = (
    '2. Select the normal entry in the boot menu, press e, add "module_blacklist=vfio_pci" to the '
    'end of the line that starts with "linux", and press Ctrl+X: this one start has no early '
    "binding."
)


def _choose(name):
    title = "Fedora Linux (%s) 45 (Workstation Edition)" % name
    return '2. Choose "%s"; with it Fedora drives the GPU itself, as before the change.' % title


def _recovery(second):
    """The way back that is shown, with this second step"""
    return [
        "If the desktop does not come up after the restart:",
        bootargs.boot_menu_step(),
        second,
        '3. After logging in, run "sudo bluevm-host remove-vfio" and restart.',
    ]


RESCUE_FIRST = _recovery(_choose("0-rescue-" + fakes.MACHINE_ID))


def _after(result):
    """What the "result" of an answer says after "Restart required." """
    messages = result["messages"]
    return messages[messages.index("Restart required.") + 1 :]


#########
# Hosts #
#########


def _image(kver):
    return "/boot/initramfs-%s.img" % kver


def _plain(kver, modules=fakes.FakeImage.HOST_MODULES):
    """
    An image without the configuration as an earlier dracut built it: unlike
    the one of any other kernel, and unlike the one that dracut would build
    now, so a test sees whether an image was restored or built again
    """
    return fakes.FakeImage(kver, modules=[*modules, "ata/libata.ko.xz"]).to_bytes()


def _build(root, kernels, rescue, selinux):
    build = fakes.SysfsBuilder(root)
    # An empty code directory: make_env() need not copy the code
    build.mkdir(fakes.CODE_DIR)
    build.write("/etc/machine-id", fakes.MACHINE_ID + "\n", mode=0o444)
    build.symlink("/lib", "/usr/lib")
    build.grub_defaults()
    build.write("/etc/kernel/cmdline", build.BOOT_ARGS + " \n")
    build.mkdir("/etc/libvirt", 0o700)
    build.mkdir("/etc/modprobe.d")
    build.mkdir("/etc/dracut.conf.d")
    build.mkdir("/var/lib")
    build.mkdir("/var/tmp", 0o1777)
    for name in ("grubby", "dracut", "lsinitrd", "modprobe", "restorecon", "rpm"):
        build.tool(name)
    _gpu(build)
    build.pci(AUDIO, 0x10DE, 0x228B, 0x040300, "snd_hda_intel", "snd_hda_intel", group=1)
    drm = ("card0", "renderD128")
    build.pci(IGPU, 0x1002, 0x1638, 0x030000, "amdgpu", "amdgpu", True, 9, drm)
    build.drm_connector("card0", "HDMI-A-1", "connected", IGPU)
    build.drm_connector("card1", "DP-1", "disconnected", RTX)
    for kver in kernels:
        build.kernel(kver)
        _put_image(build, kver, _plain(kver))
    if rescue:
        build.rescue(kver=kernels[0])
        build.write(RESCUE_IMAGE, _plain("rescue"), mode=0o600)
    if selinux != "disabled":
        build.selinux(selinux)
    start = fakes.FIXED_NOW - datetime.timedelta(hours=1)
    build.btime(int(start.timestamp()))
    build.simulate_reboot(start)
    return build


def _gpu(build, boot_vga=False):
    drm = ("card1", "renderD129")
    build.pci(RTX, 0x10DE, 0x2482, 0x030000, "nouveau", "nouveau", boot_vga, 1, drm)


def _put_image(build, kver, data):
    """Write the image of a kernel with the time of the kernel, as its installation does"""
    mtime = os.lstat(build.local("/boot/vmlinuz-" + kver)).st_mtime
    build.write(_image(kver), data, mode=0o600)
    os.utime(build.local(_image(kver)), (mtime, mtime))


class Host:
    """A fake host: its env, its SysfsBuilder, and what tests do with them"""

    def __init__(self, env):
        self.env = env
        self.build = fakes.SysfsBuilder(env.root, env)
        if os.path.isdir(self.path("/sys")):
            self.build.find_devices()

    def run(self, *argv, wanted=hostcli.EXIT_OK):
        """Run bluevm-host and return its standard output"""
        code, out, err = fakes.run_cli(self.env, argv)
        assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
        return out

    def json(self, *argv, wanted=hostcli.EXIT_OK):
        return json.loads(self.run(*argv, "--json", wanted=wanted))

    def plan(self, *argv, wanted=hostcli.EXIT_OK):
        """The plan of a --dry-run, which must not change anything"""
        code, out, err = fakes.assert_read_only(self.env, [*argv, "--dry-run", "--json"])
        assert code == wanted, "%s: exit %s\n%s%s" % (argv, code, out, err)
        return json.loads(out)["plan"]

    def apply(self, *argv):
        """Run a changing command and return its transaction id"""
        return self.json(*argv)["result"]["txid"]

    def user(self, unreadable=()):
        """
        The same host for an ordinary user, at the same time. The files
        ``unreadable`` have the mode 0600.
        """
        env = self.env
        deny = [*hostrun.ROOT_ONLY_PATHS, *((path, "file") for path in unreadable)]
        return Host(
            fakes.make_env(
                env.root,
                root=env.root,
                hostfs=HostFS(env.root, deny=deny),
                euid=1000,
                clock=env.clock,
                boottime=env.boottime,
                disk_free=env.disk_free,
            )
        )

    def both(self):
        return (self, self.user())

    def reboot(self, default=None):
        """Restart, with the boot entry ``default`` (a version or "rescue") when it is given"""
        if default is not None:
            self.build.default_entry(default)
        self.build.simulate_reboot(self.env.clock())

    def path(self, hostpath):
        return os.path.join(self.env.root, hostpath.lstrip("/"))

    def read(self, hostpath):
        try:
            with open(self.path(hostpath), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def tree(self):
        return fakes.host_tree(self.env.root)

    def configured(self, *kernels):
        """True when the images of ``kernels`` all bind the GPU, False when none does"""
        found = set()
        for kver in kernels:
            image = fakes.FakeImage.read(self.env, _image(kver))
            assert image is not None, kver
            assert image.whole, kver
            files = (image.files.get(MODPROBE_CONF), image.files.get(vfio.FORCE_DRIVERS_CONF))
            assert files in ((None, None), (CONFIG.decode(), FORCED)), files
            found.add(files[0] is not None)
        assert len(found) == 1, found
        return found.pop()

    def dracut(self, *modes):
        """Script what the coming calls of dracut do"""
        fakes.FakeDracut(self.env).script(*modes)

    def built(self):
        """The versions for which dracut ran, in order"""
        return [argv[3] for argv in self.env.runner.calls if argv[0].endswith("/dracut")]

    def record(self, txid):
        return json.loads(self.read(txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME))

    def images(self, txid):
        """{version: status} of the kernels in the record of ``txid``"""
        [step] = [step for step in self.record(txid)["steps"] if step["kind"] == "initramfs"]
        return {kernel["kver"]: kernel["status"] for kernel in step["kernels"]}

    def checks(self, prefix="gpu-binding"):
        """The results of the setup check whose id starts with ``prefix``"""
        _code, out, _err = fakes.assert_read_only(self.env, ["check", "--setup-only", "--json"])
        return [item for item in json.loads(out)["results"] if item["id"].startswith(prefix)]

    def binding(self):
        """The main result of the check gpu-binding"""
        return self.checks()[0]


class Hosts:
    """Makes hosts, each in a directory of its own"""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0

    def __call__(self, kernels=(OLD, NEW), rescue=True, prepare=None, **kwargs):
        """``prepare`` changes the host with its SysfsBuilder; ``kwargs`` go to make_env()"""
        self.count += 1
        path = self.tmp_path / ("host%d" % self.count)
        path.mkdir()
        _build(path / "root", kernels, rescue, kwargs.pop("selinux", "disabled"))
        host = Host(fakes.make_env(path, **kwargs))
        if prepare is not None:
            prepare(host.build)
        return host


def _other_operation(name="test-other"):
    """A change that has nothing to do with this slice"""

    def plan(env, _args):
        step = txn.FileStep(OTHER_IMAGE, "image\n", 0o600)
        old = env.hostfs.read_bytes(OTHER_IMAGE) if env.hostfs.exists(OTHER_IMAGE) else None
        change = step.change(old)
        if name == "setup-iommu":
            change = txn.Change("kernel-args", "kernel-args", "update", "grubby", {}, "Test")
        return txn.Plan(name, [change], [step])

    return hostcli.Operation(name, "Test", inspect=lambda env, _args: env, plan=plan)


def _iommu_operation():
    """In the place of the real setup-iommu: only the name and the change id matter here"""
    return _other_operation("setup-iommu")


@pytest.fixture(name="hosts")
def _hosts(tmp_path, monkeypatch):
    # A simulated crash copies the files as they are, synced or not, and
    # the matrices would wait for a slow disk most of the time
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "test-other", (__name__, "_other_operation"))
    monkeypatch.setitem(hostcli.SUBCOMMANDS, "setup-iommu", (__name__, "_iommu_operation"))
    monkeypatch.setitem(txn.OPERATION_CHANGE_IDS, "test-other", ("file:*",))
    providers = [
        ("virtinst.bluevm.txncmd", "check_transactions"),
        ("virtinst.bluevm.vfio", "check_gpu_binding"),
    ]
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", providers)
    return Hosts(tmp_path)


def _codes(plan):
    return [refusal["code"] for refusal in plan["refusals"]]


def _texts(plan):
    """The messages and advice of the refusals of a plan"""
    return "\n".join(
        "%s\n%s" % (refusal["message"], refusal["advice"]) for refusal in plan["refusals"]
    )


def _changes(plan):
    return [(change["id"], change["action"]) for change in plan["changes"]]


def _moved(root):
    """A Host over the frozen copy ``root``, moved to a directory of its own"""
    path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(root)), "root")
    os.rename(root, path)
    return Host(fakes.recover(path))


def _crash(host, argv, point, nth=1, path=None):
    """Run ``argv`` until it crashes at a fault point; the Host of what is left"""
    host.env.faults = fakes.FaultPlan().at(point, nth, path, crash=True)
    fakes.run_cli(host.env, argv, expect_crash=True)
    return _moved(host.env.faults.frozen)


class _Hook(fakes.FaultPlan):
    """Calls ``action`` where FaultPlan.at(point, nth, path) would put a fault"""

    def __init__(self, point, action, nth=1, path=None):
        super().__init__(record=True)
        self.wanted = (point, nth, path)
        self.action = action
        self.seen = 0

    def hit(self, point, path, env):
        wanted, nth, pattern = self.wanted
        if point == wanted and fnmatch.fnmatchcase(path or "", pattern or "*"):
            self.seen += 1
            if self.seen == nth:
                self.action()
        super().hit(point, path, env)


###########################
# The configuration files #
###########################


def test_bluevm_vfio_golden_files(tmp_path):
    # T-26: byte for byte, and only the ids of the RTX slot
    env = fakes.make_env(tmp_path)
    host = Host(env)
    host.build.reference_host()
    host.run(*SETUP)
    for path, name in ((MODPROBE_CONF, "modprobe.conf"), (DRACUT_CONF, "dracut.conf")):
        data = host.read(path)
        utils.diff_compare(data.decode(), os.path.join(fakes.VFIO_DATADIR, name))
        assert data == fakes.vfio_golden(name)
        assert stat.S_IMODE(os.lstat(host.path(path)).st_mode) == 0o644
    text = CONFIG.decode()
    assert len(CONFIG) == 258
    assert re.findall(r"[0-9a-f]{4}:[0-9a-f]{4}\b(?!:)", text) == [
        "10de:2482",
        "10de:228b",
        "10de:228b",
        "10de:2482",
    ]
    assert "1002" not in text
    assert "amdgpu" not in text
    # The same files for the same host, whatever the order of the facts
    pairs = [(RTX, "10de:2482"), (AUDIO, "10de:228b")]
    assert vfio.modprobe_text(RTX, pairs, {"snd_hda_intel", "nouveau"}) == text


def test_bluevm_vfio_softdeps(hosts):
    # What modprobe names for the modalias, and the module of the bound
    # driver, which modprobe need not know
    def nvidia(build):
        build.rebind(RTX, "nvidia", "nvidia")
        aliases = [["pci:v000010DE*bc03sc*", name] for name in ("nova-core", "nouveau")]
        aliases.append(["pci:v*bc04sc03i00", "snd_hda_intel"])
        build.write("/.fake/modprobe.json", json.dumps({"aliases": aliases}))

    host = hosts(prepare=nvidia)
    host.run(*SETUP)
    lines = host.read(MODPROBE_CONF).decode().splitlines()
    assert lines[4:] == [
        "softdep nouveau pre: vfio-pci",
        "softdep nova_core pre: vfio-pci",
        "softdep nvidia pre: vfio-pci",
        "softdep snd_hda_intel pre: vfio-pci",
    ]
    # Bound to vfio-pci or to pci-stub, the files stay the same
    for driver, module in (("vfio-pci", "vfio_pci"), ("pci-stub", "pci_stub")):
        host = hosts()
        host.run(*SETUP)
        host.build.rebind(RTX, driver, module)
        assert host.read(MODPROBE_CONF) == CONFIG
        assert not [change for change in _changes(host.plan("setup-vfio")) if "file:" in change[0]]
    # An alias line of an old guide makes modprobe name vfio-pci too, which
    # cannot come before itself
    host = hosts(prepare=_modprobe_says("nouveau", "vfio-pci"))
    host.run(*SETUP)
    assert host.read(MODPROBE_CONF) == CONFIG


def test_bluevm_vfio_no_native_driver(hosts):
    # modprobe exits 1 without a word when no module fits: no softdep line
    # for this function, and no refusal
    def no_alias(build):
        build.rebind(AUDIO, None)
        aliases = [["pci:v000010DE*bc03sc*", "nouveau"]]
        build.write("/.fake/modprobe.json", json.dumps({"aliases": aliases}))

    host = hosts(prepare=no_alias)
    host.run(*SETUP)
    text = host.read(MODPROBE_CONF).decode()
    assert "options vfio-pci ids=10de:228b,10de:2482\n" in text
    assert re.findall("softdep .*", text) == ["softdep nouveau pre: vfio-pci"]
    # The display function need not have a driver now
    [restart] = [
        note
        for note in hosts(prepare=lambda build: build.rebind(RTX, None)).plan("setup-vfio")["notes"]
        if note.startswith("Restart to bind ")
    ]
    assert " Until then the GPU stays with its host driver and " in restart


def test_bluevm_vfio_plan(hosts):
    # Everybody gets the same changes; the images come newest first
    host = hosts()
    plan = host.plan("setup-vfio")
    assert _changes(plan) == [
        ("file:" + MODPROBE_CONF, "create"),
        ("file:" + DRACUT_CONF, "create"),
        ("initramfs:" + NEW, "ensure"),
        ("initramfs:" + OLD, "ensure"),
    ]
    for change, kver in zip(plan["changes"][2:], (NEW, OLD)):
        assert change["params"] == {"vfio": True}
        assert change["target"] == _image(kver)
        assert change["summary"] == "Rebuild %s for %s with early binding" % (_image(kver), kver)
    size = sum(len(_plain(kver)) for kver in (OLD, NEW))
    assert plan["backup_bytes"] == size
    assert plan["reboot_required"] is True
    assert plan["complete_view"] is True
    assert plan["refusals"] == plan["warnings"] == []
    assert plan["notes"] == [
        "Back up 2 initramfs images (0.0 MiB) to /var/lib/bluevm/transactions/<txid>/",
        RESTART,
        UNCHANGED,
        "The rescue boot entry stays as a fallback: with it the display function of the GPU keeps "
        "its host driver, and the other functions go to vfio-pci.",
        MONITOR,
    ]
    user = host.user().plan("setup-vfio")
    assert user["digest"] == plan["digest"]
    assert _changes(user) == _changes(plan)
    assert user["complete_view"] is False
    assert user["notes"] == plan["notes"] + [
        "Needs root to check: the default boot entry, and what the initramfs images hold now."
    ]
    # The GPU by the address of any of its functions
    for address in (RTX, AUDIO):
        assert host.plan("setup-vfio", "--gpu", address)["digest"] == plan["digest"]


def test_bluevm_vfio_size_text(hosts):
    size = getattr(vfio, "_size_text")
    assert size(173700000) == "165.7 MiB"
    assert size(GIB - 1) == "1024.0 MiB"
    assert size(GIB) == "1.0 GiB"
    assert size(5 * GIB // 2) == "2.5 GiB"
    host = hosts(kernels=(NEW,))
    [line] = [note for note in host.plan("setup-vfio")["notes"] if note.startswith("Back up")]
    assert line == "Back up 1 initramfs image (0.0 MiB) to /var/lib/bluevm/transactions/<txid>/"


############
# Refusals #
############


def _no_iommu(build):
    build.remove("/sys/kernel/iommu_groups")
    build.remove("/sys/class/iommu")


def _shared_group(build):
    build.pci(build.NIC, 0xFFFE, 0x0003, 0x020000, "r8169", "r8169", group=1)


def _usb_function(build, driver="xhci_hcd", module="xhci_pci"):
    build.pci(THIRD, 0x10DE, 0x1AD8, 0x0C0330, driver, module, group=1)


def _keyboard(build):
    _usb_function(build)
    keys = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"
    build.usb_device(THIRD, "2", 0xFFFE, 0x1001, [(3, 1, 1, keys)])


def _root_disk(build):
    """The root file system on a USB disk below the USB port of the card"""
    _usb_function(build)
    build.block("sda", THIRD, ("sda1",), devnum="8:0")
    build.mountinfo([(60, 1, "8:1", "/", "/", "ext4", "/dev/sda1", "rw")])
    build.mounts([("/dev/sda1", "/", "ext4", "rw")])


def _monitor(status, address=IGPU, card="card0"):
    def prepare(build):
        build.remove("/sys/class/drm/card0-HDMI-A-1")
        if address == RTX:
            build.remove("/sys/class/drm/card1-DP-1")
        build.drm_connector(card, "HDMI-A-1", status, address)

    return prepare


def _other_display(devpath):
    """The monitor is on a card at ``devpath``, which is no PCI device of the inventory"""

    def prepare(build):
        build.remove("/sys/class/drm/card0-HDMI-A-1")
        build.devpaths["other"] = devpath
        build.drm_connector("card2", "Virtual-1", "connected", "other")
        build.symlink("/sys/class/drm/card2", devpath + "/drm/card2")

    return prepare


def _igpu_driver(*driver):
    """The monitor is on the integrated GPU, but no graphics driver runs it"""

    def prepare(build):
        connector = build.devpaths[IGPU] + "/drm"
        os.rename(build.local(connector), build.local("/kept"))
        build.rebind(IGPU, *driver)
        os.rename(build.local("/kept"), build.local(connector))
        build.symlink("/sys/class/drm/card0-HDMI-A-1", connector + "/card0/card0-HDMI-A-1")

    return prepare


def _no_kernel(build):
    for name in os.listdir(build.local("/boot")):
        if name.startswith("vmlinuz-"):
            build.remove("/boot/" + name)


def _write(path, text="something else\n", mode=0o644):
    return lambda build: build.write(path, text, mode=mode)


def _modprobe_says(*names):
    def prepare(build):
        aliases = [["pci:v000010DE*bc03sc*", name] for name in names]
        build.write("/.fake/modprobe.json", json.dumps({"aliases": aliases}))

    return prepare


def _builtin(name):
    def prepare(build):
        _usb_function(build)
        build.write("/usr/lib/modules/%s/modules.builtin" % OLD, "kernel/drivers/%s.ko\n" % name)

    return prepare


def _modalias(text):
    return lambda build: build.write(build.devpaths[RTX] + "/modalias", text)


REFUSALS = {
    "iommu-off": (_no_iommu, "iommu-off", r"no IOMMU groups.*\n.*setup-iommu"),
    "iommu-group": (_shared_group, "iommu-group", r"0000:04:00.0 \(r8169\)"),
    "iommu-none": (
        lambda build: build.remove(build.devpaths[RTX] + "/iommu_group"),
        "iommu-group",
        r"^The GPU is in no IOMMU group, although other devices are in one\.\n",
    ),
    "boot-vga": (
        lambda build: _gpu(build, boot_vga=True),
        "boot-vga",
        r"uses 0000:01:00\.0 as the primary display\.\nMake the integrated graphics the primary",
    ),
    "ids-shared": (
        lambda build: build.pci("0000:05:00.1", 0x10DE, 0x228B, 0x040300, group=12),
        "ids-shared",
        r"^0000:05:00\.1 has the same id as a function of the GPU",
    ),
    # On the bus of the GPU, but in another slot
    "ids-shared-bus": (
        lambda build: build.pci("0000:01:01.0", 0x10DE, 0x228B, 0x040300, group=12),
        "ids-shared",
        r"^0000:01:01\.0 has the same id as a function of the GPU",
    ),
    "function-class": (
        lambda build: build.pci(THIRD, 0x10DE, 0x1111, 0x020000, group=1),
        "function-class",
        r"^0000:01:00\.2 has the PCI class 020000",
    ),
    "usb-input": (
        _keyboard,
        "usb-input",
        r"keyboard of this computer is connected to 0000:01:00.2",
    ),
    "host-storage": (_root_disk, "host-storage", r"0000:01:00\.2 holds file systems of this"),
    "no-host-display": (
        _monitor("disconnected"),
        "no-host-display",
        r"No monitor.*\nConnect the monitor to the motherboard output",
    ),
    "display-on-card": (_monitor("connected", RTX, "card1"), "no-host-display", "No monitor"),
    "display-unbound": (_igpu_driver(None), "no-host-display", "No monitor"),
    "display-no-pci": (
        _other_display("/sys/devices/platform/simple-framebuffer.0"),
        "no-host-display",
        "No monitor",
    ),
    "display-gone": (
        _other_display("/sys/devices/pci0000:00/0000:00:1f.0"),
        "no-host-display",
        "No monitor",
    ),
    "display-on-vfio": (_igpu_driver("vfio-pci", "vfio_pci"), "no-host-display", "No monitor"),
    "backend": (
        _write("/run/ostree-booted", ""),
        "backend",
        r"ostree\n'bluevm-host check' explains it under 'Boot configuration'\.$",
    ),
    "no-kernel": (_no_kernel, "backend", "no installed kernel was found"),
    "foreign-modprobe": (
        _write(MODPROBE_CONF),
        "foreign-file",
        r"^/etc/modprobe\.d/bluevm-vfio\.conf was not written by bluevm-host\.\nLook at the file",
    ),
    "foreign-dracut": (_write(DRACUT_CONF), "foreign-file", r"dracut\.conf\.d/bluevm-vfio\.conf"),
    "foreign-directory": (
        lambda build: build.mkdir(DRACUT_CONF),
        "foreign-file",
        "is not a regular file",
    ),
    "foreign-link": (
        lambda build: build.symlink(MODPROBE_CONF, "/etc/machine-id"),
        "foreign-file",
        "is not a regular file",
    ),
    "no-dracut": (
        lambda build: build.remove("/usr/bin/dracut"),
        "no-dracut",
        r"dracut.*\nInstall it with 'sudo dnf install dracut'\.",
    ),
    "no-lsinitrd": (lambda build: build.remove("/usr/bin/lsinitrd"), "no-dracut", "lsinitrd"),
    "no-dracut-directory": (
        lambda build: build.remove("/etc/dracut.conf.d"),
        "no-dracut",
        r"^The directory /etc/dracut\.conf\.d does not exist\.\nCreate it with "
        r"'sudo mkdir /etc/dracut\.conf\.d && sudo restorecon /etc/dracut\.conf\.d'\.$",
    ),
    "no-modprobe-directory": (
        lambda build: build.remove("/etc/modprobe.d"),
        "no-dracut",
        r"^The directory /etc/modprobe\.d does not exist\.\nCreate it with "
        r"'sudo mkdir /etc/modprobe\.d && sudo restorecon /etc/modprobe\.d'\.$",
    ),
    "bad-module": (
        _modprobe_says("nouveau", "no such\x1b"),
        "bad-tool-output",
        r'^0000:01:00\.0: modprobe printed "no such\\x1b", which is not the name of a module',
    ),
    "bad-modalias": (_modalias("pci:v1 d2\n"), "bad-tool-output", "no valid modalias"),
    "bad-id": (
        lambda build: build.write(build.devpaths[AUDIO] + "/device", "x\n"),
        "bad-tool-output",
        "^0000:01:00.1: sysfs shows no valid ids for it",
    ),
    "no-modprobe": (
        lambda build: build.remove("/usr/bin/modprobe"),
        "bad-tool-output",
        "0000:01:00.0: .*modprobe",
    ),
    "builtin-driver": (
        _builtin("usb/host/xhci-pci"),
        "builtin-driver",
        r"The driver xhci_pci of 0000:01:00\.2 is built into the kernel",
    ),
    "gpu-missing": (
        lambda build: build.remove("/sys/bus/pci/devices/" + RTX),
        "gpu-missing",
        "^This computer has no NVIDIA GPU",
    ),
    "gpu-ambiguous": (
        lambda build: build.pci("0000:05:00.0", 0x10DE, 0x2204, 0x030000, group=12),
        "gpu-ambiguous",
        r"0000:01:00\.0, 0000:05:00\.0\nChoose .* with --gpu\.",
    ),
    "container": (_write("/run/.containerenv", ""), "container", ""),
    "package-manager": (
        _write("/proc/4242/comm", "kernel-install\n"),
        "package-manager",
        "^kernel-install is changing packages or boot files; wait until it finishes, then run the "
        r"command again\.\nNone$",
    ),
}


@pytest.mark.parametrize("name", REFUSALS)
def test_bluevm_vfio_refusals(hosts, name):
    # Each one for root and for a normal user, with the same digest; nothing
    # changes
    prepare, code, text = REFUSALS[name]
    host = hosts(prepare=prepare)
    before = host.tree()
    plans = [each.plan("setup-vfio", wanted=REFUSED) for each in host.both()]
    for plan in plans:
        assert set(_codes(plan)) == {code}
        assert re.search(text, _texts(plan)), _texts(plan)
    assert plans[0]["digest"] == plans[1]["digest"]
    result = host.json(*SETUP, wanted=REFUSED)
    assert set(_codes(result["plan"])) == {code}
    assert result["result"] is None
    assert host.tree() == before
    assert host.built() == []
    assert fakes.txid_dirs(host.env.root) == []


def test_bluevm_vfio_refusal_check_title(hosts):
    # The advice names the check by the title that "check" shows
    host = hosts(prepare=_write("/run/ostree-booted", ""))
    [check] = setupcheck.check_boot_backend(host.env, None)
    assert "explains it under '%s'.\n" % check.title in host.run(
        "setup-vfio", "--dry-run", wanted=REFUSED
    )


def test_bluevm_vfio_refusal_busy_programs(hosts, tmp_path):
    # One dnf run has several processes of dracut and of kernel-install,
    # which runs its plugins under another name. The user reads each
    # program once, and the log has the processes.
    host = hosts(log_path=str(tmp_path / "bluevm-host.log"))
    for pid, comm, exe in (
        (4711, "kernel-install", "/usr/bin/kernel-install"),
        (4720, "(plugins)", "/usr/bin/kernel-install"),
        (4731, "dracut", "/usr/bin/bash"),
        (4732, "dracut", "/usr/bin/bash"),
    ):
        host.build.write("/proc/%d/comm" % pid, comm + "\n")
        os.symlink(exe, host.path("/proc/%d/exe" % pid))
    for command in ("setup-vfio", "remove-vfio"):
        for each in host.both():
            [refusal] = each.plan(command, wanted=REFUSED)["refusals"]
            assert refusal["message"] == (
                "dracut and kernel-install are changing packages or boot files; wait until they "
                "finish, then run the command again."
            )
    with open(host.env.log_path, encoding="utf-8") as f:
        [_setup, line] = [line for line in f if "At work on boot files: " in line]
    assert re.findall(r"\((\d+), ", line) == ["4711", "4720", "4731", "4732"]


def test_bluevm_vfio_config_unreadable(hosts):
    # blueVM's own file, but a normal user may not read it: root corrects
    # its mode, and only root can say that it is blueVM's
    def prepare(build):
        build.write(MODPROBE_CONF, CONFIG, mode=0o600)
        build.write(DRACUT_CONF, vfio.DRACUT_TEXT)

    host = hosts(prepare=prepare)
    plan = host.user([MODPROBE_CONF]).plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["foreign-file"]
    assert MODPROBE_CONF + " cannot be read: " in _texts(plan)
    for each in (plan, host.plan("setup-vfio")):
        assert _changes(each)[0] == ("file:" + MODPROBE_CONF, "update")
    host.run(*SETUP)
    assert stat.S_IMODE(os.lstat(host.path(MODPROBE_CONF)).st_mode) == 0o644
    assert _codes(host.user().plan("setup-vfio")) == []


def test_bluevm_vfio_journal_unreadable(hosts):
    # The recorded fallback comes from the journal. Without it the oldest
    # kernel is the fallback, for root and a normal user alike.
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    host.build.running_kernel(OLDEST)
    assert host.record(host.apply(*SETUP))["fallback"] == OLD
    host.build.running_kernel(NEW)
    wanted = [("initramfs:" + NEW, "ensure"), ("initramfs:" + OLDEST, "ensure")]
    assert _changes(host.user().plan("setup-vfio")) == wanted
    host.build.write(txn.JOURNAL, "{")
    wanted = [("initramfs:" + NEW, "ensure"), ("initramfs:" + OLD, "ensure")]
    for each in host.both():
        assert _changes(each.plan("setup-vfio")) == wanted
    # The check of a normal user has nothing to go by
    host.reboot()
    assert host.user().binding()["status"] == "ok"
    assert host.checks()[-1]["title"].startswith(OLD + " is the fallback kernel")


def test_bluevm_vfio_allowed_functions(hosts):
    # A card with a USB and a serial bus controller, whose drivers are modules
    def prepare(build):
        _usb_function(build, "xhci_hcd", "xhci_pci")
        build.pci("0000:01:00.3", 0x10DE, 0x1AD9, 0x0C8000, "nvidia-gpu", "i2c_nvidia_gpu", group=1)
        # Not a keyboard: the mouse alone may stay there
        build.usb_device(THIRD, "3", 0xFFFE, 0x1002, [(3, 1, 2, "")])

    host = hosts(prepare=prepare)
    assert _codes(host.plan("setup-vfio")) == []
    host.run(*SETUP)
    lines = host.read(MODPROBE_CONF).decode().splitlines()
    assert lines[3] == "options vfio-pci ids=10de:1ad8,10de:1ad9,10de:228b,10de:2482"
    assert [line.split()[1] for line in lines[4:]] == [
        "i2c_nvidia_gpu",
        "nouveau",
        "snd_hda_intel",
        "xhci_pci",
    ]


def test_bluevm_vfio_builtin_unnamed(hosts):
    # A driver without a module directory in sysfs, for a device that
    # modprobe knows no module for, is built in as well
    def prepare(build):
        build.pci(THIRD, 0x10DE, 0x1111, 0x0C8000, "serial", None, group=1)
        _modprobe_says("nouveau")(build)

    plan = hosts(prepare=prepare).plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["builtin-driver"]
    assert "The driver serial of 0000:01:00.2 is built into the kernel" in _texts(plan)

    # That is no reason against vfio-pci itself
    def bound(build):
        build.rebind(RTX, "vfio-pci", None)
        _modprobe_says()(build)

    assert _codes(hosts(prepare=bound).plan("setup-vfio")) == []


def test_bluevm_vfio_function_vanishes(hosts, monkeypatch):
    # A function that is gone when blueVM looks at it has no ids
    done = _set_up(hosts)
    look = hostinspect.function_state
    monkeypatch.setattr(
        hostinspect,
        "function_state",
        lambda hostfs, address: None if str(address) == AUDIO else look(hostfs, address),
    )
    host = hosts()
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["bad-tool-output"]
    assert "0000:01:00.1: sysfs shows no valid ids for it." in _texts(plan)
    # The check says nothing about it
    assert RTX in host.binding()["detail"]
    assert AUDIO not in host.binding()["detail"]
    # But a card that is gone completely is not on vfio-pci
    monkeypatch.setattr(hostinspect, "function_state", lambda _hostfs, _address: None)
    assert _titles(done) == [("error", BOUND)]


def test_bluevm_vfio_modprobe_fails(hosts, monkeypatch):
    # Only status 1 without a name means that no module fits
    for status, text in ((1, "nouveau\n"), (2, ""), (-9, "")):
        host = hosts()
        monkeypatch.setitem(
            fakes.SIMULATORS,
            "modprobe",
            lambda env, status=status, text=text: lambda argv, _input: fakes.command_result(
                argv, status, text, "modprobe: ERROR: broken\n"
            ),
        )
        plan = host.plan("setup-vfio", wanted=REFUSED)
        assert set(_codes(plan)) == {"bad-tool-output"}, status
        assert "/usr/bin/modprobe" in _texts(plan)


def test_bluevm_vfio_module_of_modprobe(hosts):
    # sysfs names no module for the driver, but modprobe does
    def prepare(build):
        build.pci(THIRD, 0x10DE, 0x1AD9, 0x0C8000, "nvidia-gpu", None, group=1)

    host = hosts(prepare=prepare)
    host.run(*SETUP)
    lines = host.read(MODPROBE_CONF).decode().splitlines()
    assert "softdep i2c_nvidia_gpu pre: vfio-pci" in lines


def test_bluevm_vfio_gpu_argument(hosts):
    second = "0000:05:00.0"

    def two(build):
        build.pci(second, 0x10DE, 0x2204, 0x030000, "nouveau", "nouveau", False, 12)

    host = hosts(prepare=two)
    for address, ids in ((AUDIO, "10de:228b,10de:2482"), (second, "10de:2204")):
        diff = host.plan("setup-vfio", "--gpu", address)["changes"][0]["diff"]
        assert "+options vfio-pci ids=%s\n" % ids in diff
    plan = host.plan("setup-vfio", "--gpu", IGPU, wanted=REFUSED)
    assert _codes(plan) == ["gpu-missing"]
    assert _texts(plan) == (
        "0000:0a:00.0 is not an NVIDIA GPU of this computer.\n"
        "The NVIDIA GPUs are: 0000:01:00.0, 0000:05:00.0"
    )
    assert plan["changes"] == []
    host.build.remove("/sys/bus/pci/devices/" + second)
    host.build.remove("/sys/bus/pci/devices/" + RTX)
    plan = host.plan("setup-vfio", "--gpu", RTX, wanted=REFUSED)
    assert _texts(plan) == "0000:01:00.0 is not an NVIDIA GPU of this computer.\nNone"
    code, _out, err = fakes.run_cli(host.env, ["setup-vfio", "--gpu", "01:00", "--dry-run"])
    assert code == hostcli.EXIT_USAGE
    assert "01:00" in err


def test_bluevm_vfio_group_peers(hosts):
    # Every device that blocks the IOMMU group is named, also one of which
    # sysfs shows nothing else. One without a driver does not block it.
    def prepare(build):
        _shared_group(build)
        build.pci("0000:04:00.1", 0xFFFE, 0x0004, 0x020000, group=1)
        build.mkdir("/sys/kernel/iommu_groups/1/devices/0000:04:00.2")

    plan = hosts(prepare=prepare).plan("setup-vfio", wanted=REFUSED)
    names = "0000:04:00.0 (r8169), 0000:04:00.2 (unknown)"
    assert "The IOMMU group of the GPU is not usable, because of: %s\n" % names in _texts(plan)


def test_bluevm_vfio_several_refusals(hosts):
    # All of them at once, and nothing hides another one
    def prepare(build):
        _shared_group(build)
        _monitor("disconnected")(build)
        build.write(DRACUT_CONF, "force_drivers+=' x '\n")
        build.write("/proc/77/comm", "dracut\n")

    plan = hosts(prepare=prepare).plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["iommu-group", "no-host-display", "foreign-file", "package-manager"]
    assert len(plan["changes"]) == 4


########
# Disk #
########

LARGE, SMALL = 1000, 500
# What section 6.2 says for these images: /boot, /var/tmp and the backups
BOOT_NEED = 1200 + 16 * MIB
TMP_NEED = 2300
BACKUPS = LARGE + SMALL


def _sized(build):
    _put_image(build, NEW, b"x" * LARGE)
    _put_image(build, OLD, b"y" * SMALL)


def _space(boot=(GIB, 2 * GIB), root=(200 * GIB, 400 * GIB), **others):
    """A FakeDiskFree with (free, total) of /boot, / and more file systems"""
    table = {"/": root, "/boot": boot}
    table.update(("/" + name.replace("_", "/"), space) for name, space in others.items())
    return fakes.FakeDiskFree({path: space for path, space in table.items() if space})


def _leftover_space(build):
    """1000 bytes that the sweep frees, and more that a running build may still write"""
    build.leftover(OLD, 3600, fakes.FIXED_NOW, b"z" * 1000)
    build.leftover(NEW, 10, fakes.FIXED_NOW, b"z" * 5000)


def _no_image(build):
    build.remove(_image(OLD))


def _no_images(build):
    for kver in (OLD, NEW):
        build.remove(_image(kver))


DISK_LIMITS = {
    "boot": (lambda free: _space(boot=(free, 2 * GIB)), BOOT_NEED, None),
    # setup-vfio keeps its margin: what only root can use does not count
    "boot-reserved": (lambda free: _space(boot=(free, 2 * GIB, GIB)), BOOT_NEED, None),
    "boot-leftover": (
        lambda free: _space(boot=(free, 2 * GIB)),
        BOOT_NEED - 1000,
        _leftover_space,
    ),
    # A kernel without an image needs room for a whole new one
    "boot-missing": (lambda free: _space(boot=(free, 2 * GIB)), BOOT_NEED + LARGE, _no_image),
    # Nothing tells how large the images get, so they count as large ones
    "boot-unknown": (lambda free: _space(boot=(free, 2 * GIB)), 656 * MIB, _no_images),
    # The reserve is 1 GiB of a small disk and 5 % of a large one
    "store": (
        lambda free: _space(root=(free, 10 * GIB)),
        GIB + BACKUPS + TMP_NEED,
        None,
    ),
    "store-large": (
        lambda free: _space(root=(free, 400 * GIB)),
        20 * GIB + BACKUPS + TMP_NEED,
        None,
    ),
    "store-boot": (
        lambda free: _space(boot=None, root=(free, 10 * GIB)),
        GIB + BACKUPS + TMP_NEED + BOOT_NEED,
        None,
    ),
    "store-own": (
        lambda free: _space(root=(free, 10 * GIB), var_tmp=(GIB, 3 * GIB)),
        GIB + BACKUPS,
        None,
    ),
    "tmp": (lambda free: _space(var_tmp=(free, 3 * GIB)), TMP_NEED, None),
}


@pytest.mark.parametrize("name", DISK_LIMITS)
def test_bluevm_vfio_disk_space(hosts, name):
    # SEC-16: exactly at the limit it goes, one byte below it does not
    table, limit, prepare = DISK_LIMITS[name]

    def both(build):
        _sized(build)
        if prepare is not None:
            prepare(build)

    host = hosts(prepare=both, disk_free=table(limit))
    assert _codes(host.plan("setup-vfio")) == []
    host.env.disk_free = table(limit - 1)
    for each in host.both():
        plan = each.plan("setup-vfio", wanted=REFUSED)
        assert _codes(plan) == ["disk-space"]
        path = {"boot": "/boot", "tmp": "/var/tmp"}.get(name.split("-", maxsplit=1)[0], "/var/lib")
        assert path + " has " in _texts(plan)
        # The rescue entry needs OLD, so no kernel can go
        place = "in /boot" if path == "/boot" else "on the disk that holds " + path
        advice = "Free some space %s: 1 MiB more is needed. Then run the command again."
        assert _texts(plan).endswith(advice % place)


@pytest.mark.parametrize(
    ("lacking", "wanted"),
    [
        (1, "1 MiB"),
        (100 * MIB, "100 MiB"),
        (100 * MIB + 1, "101 MiB"),
        (GIB - MIB, "1023 MiB"),
        (GIB, "1.0 GiB"),
        (GIB + 1, "1.1 GiB"),
    ],
)
def test_bluevm_vfio_disk_space_size(hosts, lacking, wanted):
    # Rounded up: freeing what the text says is enough
    host = hosts(
        prepare=_sized, disk_free=_space(root=(GIB + BACKUPS + TMP_NEED - lacking, 10 * GIB))
    )
    texts = _texts(host.plan("setup-vfio", wanted=REFUSED))
    assert "Free some space on the disk that holds /var/lib: %s more is needed." % wanted in texts


REMOVES = "Remove an old kernel with 'sudo dnf remove kernel-core-%s'. Then run the command again."


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_disk_space_kernel(hosts, command):
    # The oldest kernel that nobody needs: not the newest, not the running
    # one, not the fallback, and not the one that the rescue entry needs
    host = hosts(kernels=(OLDEST, OLD, NEW), disk_free=_space(boot=(0, 2 * GIB)))
    host.build.write(MODPROBE_CONF, CONFIG)

    def spare():
        """The version in the advice, the same for every user, or None"""
        texts = {_texts(each.plan(command, wanted=REFUSED)) for each in host.both()}
        [text] = texts
        found = [kver for kver in (OLDEST, OLD, NEW) if text.endswith(REMOVES % kver)]
        assert found or "Free some space in /boot: " in text, text
        return found[0] if found else None

    for rescue, running, wanted in (
        (NEW, NEW, OLDEST),
        (NEW, OLDEST, OLD),
        (OLDEST, NEW, OLD),
        (OLDEST, OLD, None),
        (OLD, OLDEST, None),
    ):
        host.build.rescue(kver=rescue)
        host.build.running_kernel(running)
        assert spare() == wanted, (rescue, running)
    # A rescue entry that does not start needs no kernel, but without one
    # setup-vfio keeps the image of OLDEST as the fallback
    host.build.running_kernel(NEW)
    host.build.rescue(kver="6.0.1-1.fc39.x86_64")
    assert spare() == (OLD if command == "setup-vfio" else OLDEST)
    # When it is not known which kernel runs, none is named
    host.build.remove("/proc/sys/kernel/osrelease")
    assert spare() is None


@pytest.mark.parametrize(
    "kver",
    [
        "6.16.4-300.fc45.x86_64+debug",
        "6.16.4-cachyos1.fc45.x86_64",
        "6.16.4-1.surface.fc45.x86_64",
        "6.16.4",
    ],
)
def test_bluevm_vfio_disk_space_other_kernel(hosts, kver):
    # The package with this kernel is not kernel-core-<version>
    host = hosts(kernels=(kver, OLD, NEW), disk_free=_space(boot=(0, 2 * GIB)))
    host.build.rescue(kver=NEW)
    assert _texts(host.plan("setup-vfio", wanted=REFUSED)).endswith(REMOVES % OLD)
    host.build.running_kernel(OLD)
    text = _texts(host.plan("setup-vfio", wanted=REFUSED))
    assert "Free some space in /boot: " in text
    assert "dnf remove" not in text


def test_bluevm_vfio_disk_space_fallback(hosts):
    # The fallback of the last setup-vfio is the way back, whoever asks
    host = _set_up(hosts, kernels=(OLDEST, OLD, NEW), rescue=False)
    assert host.record(fakes.txid_dirs(host.env.root)[0])["fallback"] == OLDEST
    host.env.disk_free = _space(boot=(0, 2 * GIB))
    assert _texts(host.plan("remove-vfio", wanted=REFUSED)).endswith(REMOVES % OLD)
    # A rescue entry came later, so setup-vfio would build OLDEST again too
    host.build.rescue(kver=NEW)
    host.build.remove(MODPROBE_CONF)
    assert _texts(host.plan("setup-vfio", wanted=REFUSED)).endswith(REMOVES % OLD)


READ_ONLY = "/boot is mounted read-only, so the boot images cannot be changed."
MAKE_WRITABLE = (
    "Restart the computer, then run the command again. If /boot is still read-only then, look at "
    "its line in /etc/fstab."
)
ROOT_DISK = ("/dev/sda3", "/", "btrfs", "rw,relatime,subvol=/root")


def _mounted(host, options, *others):
    """/boot with these mount options; ``others`` are more mounts"""
    host.build.mounts([ROOT_DISK, ("/dev/sda2", "/boot", "ext4", options), *others])


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_read_only(hosts, command):
    # Before the first of several minutes, and before any file is gone
    host = hosts()
    if command == "remove-vfio":
        host.run(*SETUP)
    _mounted(host, "ro,relatime,seclabel")
    before = host.tree()
    for each in host.both():
        plan = each.plan(command, wanted=REFUSED)
        assert _codes(plan) == ["boot-read-only"]
        assert _texts(plan) == "%s\n%s" % (READ_ONLY, MAKE_WRITABLE)
    # The free space of such a file system does not matter
    host.env.disk_free = _space(boot=(0, 2 * GIB))
    assert _codes(host.plan(command, wanted=REFUSED)) == ["boot-read-only"]
    host.run(command, "--yes", wanted=REFUSED)
    assert host.tree() == before
    host.env.disk_free = _space()
    _mounted(host, "rw,relatime,seclabel")
    host.run(command, "--yes")


@pytest.mark.parametrize(
    ("mounts", "read_only"),
    [
        ([("/dev/sda2", "/boot", "ext4", "ro")], True),
        ([("/dev/sda2", "/boot", "ext4", "rw,relatime,emergency_ro")], True),
        ([("/dev/sda2", "/boot", "ext4", "rw,errors=remount-ro")], False),
        # The last mount at one place counts
        ([("systemd-1", "/boot", "autofs", "ro"), ("/dev/sda2", "/boot", "ext4", "rw")], False),
        ([("/dev/sda2", "/boot", "ext4", "rw"), ("/dev/sda2", "/boot", "ext4", "ro")], True),
        # Those of other places do not
        ([("/dev/sda2", "/boot", "ext4", "rw"), ("/dev/sda1", "/boot/efi", "vfat", "ro")], False),
        # /boot can be a directory of the root file system
        ([], False),
        ([("/dev/sda3", "/", "ext4", "ro")], True),
        ([("/dev/sda3", "/", "ext4", "ro"), ("/dev/sda2", "/boot", "ext4", "rw")], False),
    ],
)
def test_bluevm_vfio_read_only_mounts(hosts, mounts, read_only):
    host = hosts()
    host.build.mounts([ROOT_DISK, *mounts])
    plan = host.plan("setup-vfio", wanted=REFUSED if read_only else hostcli.EXIT_OK)
    assert _codes(plan) == (["boot-read-only"] if read_only else [])


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_read_only_unsure(hosts, command):
    # No image has to be built, which only root sees
    host = hosts(prepare=_by_hand if command == "setup-vfio" else None)
    _mounted(host, "ro")
    assert host.run(command, "--yes").startswith(NOTHING)
    note = "Needs root to check: whether an image has to be built again. If so: " + READ_ONLY
    assert note in host.user().plan(command)["notes"]


def test_bluevm_vfio_read_only_no_kernel(hosts):
    # Without any kernel no image is built, and the files can go
    host = _set_up(hosts)
    host.build.remove("/boot")
    host.build.mkdir("/boot")
    host.build.mounts([ROOT_DISK, ("/dev/sda2", "/boot", "ext4", "ro")])
    host.run(*REMOVE)
    assert host.read(MODPROBE_CONF) is None


REMOVE_LIMITS = {
    # An emergency exit has to fit, and keeps no reserve
    "boot": (lambda free: _space(boot=(free, 2 * GIB)), LARGE, None),
    # It is root, for whom ext4 keeps some space
    "boot-reserved": (lambda free: _space(boot=(free, 2 * GIB, 300)), LARGE - 300, None),
    "boot-missing": (lambda free: _space(boot=(free, 2 * GIB)), LARGE + LARGE, _no_image),
    "store": (lambda free: _space(root=(free, 10 * GIB)), BACKUPS + TMP_NEED, None),
    "tmp": (lambda free: _space(var_tmp=(free, 3 * GIB)), TMP_NEED, None),
}


@pytest.mark.parametrize("name", REMOVE_LIMITS)
def test_bluevm_vfio_remove_disk_space(hosts, name):
    table, limit, prepare = REMOVE_LIMITS[name]

    def both(build):
        _sized(build)
        build.write(MODPROBE_CONF, CONFIG)
        if prepare is not None:
            prepare(build)

    host = hosts(prepare=both, disk_free=table(limit))
    assert _codes(host.plan("remove-vfio")) == []
    host.env.disk_free = table(limit - 1)
    plan = host.plan("remove-vfio", wanted=REFUSED)
    assert _codes(plan) == ["disk-space"]
    # The exit is not refused because of a guess
    _no_images(host.build)
    assert _codes(host.plan("remove-vfio")) == []


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_disk_space_unsure(hosts, command):
    # Only root sees that no image has to be built. A normal user, who
    # would change no file, is told about the space and not refused.
    prepare = _by_hand if command == "setup-vfio" else None
    host = hosts(prepare=prepare, disk_free=_space(boot=(0, 2 * GIB)))
    assert host.run(command, "--yes").startswith(NOTHING)
    plan = host.user().plan(command)
    assert plan["digest"] == host.plan(command)["digest"]
    [note] = [note for note in plan["notes"] if "/boot has" in note]
    assert note.startswith(
        "Needs root to check: whether an image has to be built again. If so: /boot has 0.0 MiB "
        "free, but building the images there needs "
    )
    # Root is refused as soon as one has to be
    configured = fakes.FakeImage(OLD, {MODPROBE_CONF: CONFIG.decode()}).to_bytes()
    _put_image(host.build, OLD, _plain(OLD) if command == "setup-vfio" else configured)
    assert _codes(host.plan(command, wanted=REFUSED)) == ["disk-space"]
    assert host.user().plan(command)["notes"] == plan["notes"]
    # With a file to change it is sure for everybody
    if command == "setup-vfio":
        host.build.remove(DRACUT_CONF)
    else:
        host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    for each in host.both():
        plan = each.plan(command, wanted=REFUSED)
        assert _codes(plan) == ["disk-space"]
        assert not [note for note in plan["notes"] if "/boot has" in note]


def test_bluevm_vfio_disk_space_unknown(hosts):
    def disk_free(path):
        if path == "/boot":
            raise OSError(5, "Input/output error")
        return 200 * GIB, 400 * GIB

    host = hosts(disk_free=disk_free)
    for command in ("setup-vfio", "remove-vfio"):
        host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
        plan = host.plan(command, wanted=REFUSED)
        assert _codes(plan) == ["disk-space"]
        assert "The free space of /boot is not known: [Errno 5] Input/output error" in _texts(plan)


##########################
# Other ids for vfio-pci #
##########################

FOREIGN = "ids=8086:1533"


@pytest.mark.parametrize("directory", vfio.MODPROBE_DIRS)
@pytest.mark.parametrize("name", ["a.conf", "vfio.conf"])
def test_bluevm_vfio_foreign_file(hosts, directory, name):
    # Before or after bluevm-vfio.conf in modprobe's order: two owners of
    # one setting are one too many. Everybody can read these files.
    path = directory + "/" + name
    text = "# an old guide\noptions vfio-pci " + FOREIGN + "\n"
    host = hosts(prepare=_write(path, text))
    before = host.tree()
    for each in host.both():
        plan = each.plan("setup-vfio", wanted=REFUSED)
        assert _codes(plan) == ["foreign-vfio-ids"]
        assert '%s, line 2: "options vfio-pci %s"' % (path, FOREIGN) in _texts(plan)
        assert "vfio-pci takes such devices from this computer at the next start" in _texts(plan)
        assert "Remove these lines, or these arguments" in _texts(plan)
        # No device of this host has these ids
        assert "Here that would be" not in _texts(plan)
        assert len(plan["changes"]) == 4
    host.run(*SETUP, wanted=REFUSED)
    assert host.tree() == before


# (text of a modprobe configuration file, line number and ids that are found)
CONFIG_LINES = [
    ("options vfio-pci ids=10de:2482,10de:228b\n", [(1, ["10de:2482", "10de:228b"])]),
    ("options vfio_pci ids=10DE:2482\n", [(1, ["10de:2482"])]),
    ("\n\noptions\tvfio-pci \t disable_vga=1\tids=1022:43EE\n", [(3, ["1022:43ee"])]),
    ('options vfio-pci ids="8086:1533,8086:1534"\n', [(1, ["8086:1533", "8086:1534"])]),
    ('options vfio-pci "ids=8086:1533"\n', [(1, ["8086:1533"])]),
    ("  options vfio-pci ids=8086:1533", [(1, ["8086:1533"])]),
    # An entry can also name a subsystem and a class
    ("options vfio-pci ids=8086:1533:ffffffff:ffffffff:020000:0\n", [(1, ["8086:1533"])]),
    # An empty value replaces blueVM's ids as well
    ("options vfio-pci ids=\n", [(1, [])]),
    ("options vfio-pci ids=nonsense,:,1:2:3\n", [(1, ["0001:0002"])]),
    # A backslash joins two lines, and is dropped before any other character
    ("options \\\n  vfio-pci \\\n ids=8086:1533\noptions snd x=1\n", [(1, ["8086:1533"])]),
    ("options snd x=1\noptions vfio\\-pci ids=8086:1533\n", [(2, ["8086:1533"])]),
    ("options snd \\\n x=1\noptions vfio-pci ids=8086:1533\n", [(3, ["8086:1533"])]),
    ("install vfio-pci /bin/true\n", [(1, None)]),
    ("install vfio_pci /sbin/modprobe --ignore-install vfio-pci ids=1:2\n", [(1, None)]),
    ("options vfio-pci ids=1:1 ids=2:2\n", [(1, ["0001:0001"]), (1, ["0002:0002"])]),
    # None of these sets the ids
    ("# options vfio-pci ids=8086:1533\n#options vfio-pci ids=8086:1533\n", []),
    ("options vfio-pci disable_vga=1 disable_idle_d3=1\n", []),
    ("options vfio-pci-core ids=8086:1533\noptions vfio ids=8086:1533\n", []),
    ("softdep nouveau pre: vfio-pci\nblacklist nouveau\ninstall nouveau /bin/true\n", []),
    ("alias pci:v00008086d00001533* vfio-pci\n", []),
    ("softdep vfio-pci pre: vfio\nblacklist vfio-pci x\nremove vfio-pci /bin/true ids=1:2\n", []),
    ("options vfio-pci\n\ninstall vfio-pci\n", []),
    ("options vfio-pci xids=8086:1533\n", []),
    ("", []),
]


@pytest.mark.parametrize(("text", "expected"), CONFIG_LINES)
def test_bluevm_vfio_config_lines(text, expected):
    found = vfio.vfio_lines(text)
    assert [(number, ids) for number, _line, ids in found] == expected


@pytest.mark.parametrize("text", [text for text, found in CONFIG_LINES if not found])
def test_bluevm_vfio_harmless_file(hosts, text):
    host = hosts(prepare=_write("/etc/modprobe.d/vfio.conf", text))
    assert _codes(host.plan("setup-vfio")) == []


def test_bluevm_vfio_foreign_file_masked(hosts):
    # Of two files with one name only the first directory counts, whatever
    # is in it: another text, or a link to /dev/null
    foreign = "options vfio-pci " + FOREIGN + "\n"
    for text in ("# switched off\n", None):
        host = hosts(prepare=_write("/usr/lib/modprobe.d/vfio.conf", foreign))
        plan = host.plan("setup-vfio", wanted=REFUSED)
        assert "/usr/lib/modprobe.d/vfio.conf, line 1" in _texts(plan)
        if text is None:
            # The fake host has no /dev/null, so this leads nowhere
            host.build.symlink("/etc/modprobe.d/vfio.conf", "/dev/null")
        else:
            host.build.write("/etc/modprobe.d/vfio.conf", text)
        assert _codes(host.plan("setup-vfio")) == []
    host = hosts(prepare=_write("/etc/modprobe.d/vfio.conf", foreign))
    host.build.write("/usr/lib/modprobe.d/vfio.conf", "# the packaged one\n")
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert "/etc/modprobe.d/vfio.conf, line 1" in _texts(plan)
    # Only names that end in .conf count, but no hidden ones, and blueVM's
    # own file is not foreign
    host = hosts(prepare=_write("/etc/modprobe.d/vfio.conf.rpmsave", foreign))
    host.build.write("/etc/modprobe.d/.vfio.conf", foreign)
    host.build.write("/usr/lib/modprobe.d/bluevm-vfio.conf", foreign)
    assert _codes(host.plan("setup-vfio")) == []


@pytest.mark.parametrize("ftype", [stat.S_IFCHR, stat.S_IFIFO])
def test_bluevm_vfio_foreign_file_device(hosts, monkeypatch, ftype):
    # A link to the real /dev/null: modprobe reads nothing there. A FIFO is
    # not opened, because blueVM could wait for ever.
    path = "/etc/modprobe.d/vfio.conf"
    host = hosts(prepare=_write(path, "options vfio-pci " + FOREIGN + "\n"))
    hostfs = host.env.hostfs
    found = hostfs.lstat(path)
    monkeypatch.setattr(
        hostfs,
        "lstat",
        lambda each: os.stat_result((ftype | 0o666, *found[1:])),
    )
    assert vfio.other_settings(host.env) == ([], [] if ftype == stat.S_IFCHR else [path])


def _grub_line(args):
    return lambda build: build.grub_defaults(GRUB_CMDLINE_LINUX='"rhgb quiet %s"' % args)


def _boot_entry(args):
    return lambda build: build.kernel(OLD, options="%s %s" % (build.BOOT_ARGS, args))


FOREIGN_ARGUMENTS = {
    "running": (lambda args: _write("/proc/cmdline", "ro quiet %s\n" % args), "/proc/cmdline"),
    "etc": (lambda args: _write("/etc/kernel/cmdline", "ro %s\n" % args), "/etc/kernel/cmdline"),
    "grub": (_grub_line, "/etc/default/grub"),
    "entry": (_boot_entry, 'the boot entry "Fedora Linux (%s) 45 (Workstation Edition)"' % OLD),
}


@pytest.mark.parametrize("name", FOREIGN_ARGUMENTS)
@pytest.mark.parametrize("arg", ["vfio-pci.ids=8086:1533", "vfio_pci.ids=", "vfio_pci.ids=1:2"])
def test_bluevm_vfio_foreign_argument(hosts, name, arg):
    # The kernel command line comes after every file
    prepare, place = FOREIGN_ARGUMENTS[name]
    host = hosts(prepare=prepare(arg))
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["foreign-vfio-ids"]
    assert '%s: "%s"' % (place, arg) in _texts(plan)
    # Only root can read the boot entries
    wanted = hostcli.EXIT_OK if name == "entry" else REFUSED
    user = host.user().plan("setup-vfio", wanted=wanted)
    assert user["digest"] == plan["digest"]
    assert ("foreign-vfio-ids" in _codes(user)) == (name != "entry")


def test_bluevm_vfio_foreign_entry_names(hosts):
    # grubby need not print a title, or a kernel
    vmlinuz, args = "/boot/vmlinuz-" + NEW, ["vfio-pci." + FOREIGN]
    entries = [
        hostinspect.BootEntry(0, vmlinuz, args, None, "Fedora", None),
        hostinspect.BootEntry(1, vmlinuz, args, None, None, None),
        hostinspect.BootEntry(2, None, args, None, None, None),
        hostinspect.BootEntry(3, vmlinuz, None, None, "No arguments", None),
    ]
    settings, _unreadable = vfio.other_settings(hosts().env, entries)
    names = ["Fedora", vmlinuz, "2"]
    assert [each.place for each in settings] == ['the boot entry "%s"' % name for name in names]


def test_bluevm_vfio_foreign_own_ids(hosts):
    # Also the ids that blueVM would set, and all places are named at once
    def prepare(build):
        build.write("/etc/modprobe.d/vfio.conf", "options vfio-pci ids=10de:2482,10de:228b\n")
        build.write("/run/modprobe.d/x.conf", "install vfio-pci /bin/true\n")
        build.write("/etc/kernel/cmdline", "ro vfio-pci.ids=10de:2482\n")
        # A device whose ids nobody can read is none of them
        build.write(build.devpaths[IGPU] + "/device", "x\n")

    plan = hosts(prepare=prepare).plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["foreign-vfio-ids"]
    for text in (
        "/etc/modprobe.d/vfio.conf, line 1",
        '/run/modprobe.d/x.conf, line 1: "install vfio-pci /bin/true"',
        "/etc/kernel/cmdline: ",
        "Here that would be 0000:01:00.0, 0000:01:00.1.",
    ):
        assert text in _texts(plan)


def test_bluevm_vfio_foreign_root_disk(tmp_path):
    # An old file that has done nothing for years, because nothing loaded
    # vfio-pci: with early binding this computer would lose its root disk
    host = Host(fakes.make_env(tmp_path))
    host.build.reference_host()
    host.build.write("/etc/modprobe.d/vfio.conf", "options vfio-pci ids=fffe:0001\n")
    for each in host.both():
        plan = each.plan("setup-vfio", wanted=REFUSED)
        assert _codes(plan) == ["foreign-vfio-ids"]
        assert (
            "0000:02:00.0 holds file systems of this computer, so it might not start any more."
        ) in _texts(plan)
    # The simulated restart shows what the refusal prevents: with blueVM's
    # files but this one first, the disk controller would go to vfio-pci
    host.build.write(MODPROBE_CONF, CONFIG)
    host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    image, _errors = fakes.FakeDracut(host.env).build(NEW)
    host.build.write(_image(NEW), image.to_bytes(), mode=0o600)
    host.reboot()
    drivers = {
        bdf: hostinspect.function_state(host.env.hostfs, bdf).driver
        for bdf in (RTX, AUDIO, "0000:02:00.0")
    }
    assert drivers == {RTX: "nouveau", AUDIO: "snd_hda_intel", "0000:02:00.0": "vfio-pci"}


def test_bluevm_vfio_foreign_unreadable(hosts):
    # Without root another file that cannot be read is only a line; root is refused
    host = hosts(prepare=lambda build: build.mkdir("/etc/modprobe.d/x.conf"))
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["foreign-vfio-ids"]
    assert "could not be read, and they can hold ids for vfio-pci: /etc/modprobe.d/x.conf" in (
        _texts(plan)
    )
    user = host.user().plan("setup-vfio")
    assert user["digest"] == plan["digest"]
    assert user["notes"][-1] == "Needs root to check: ids for vfio-pci in /etc/modprobe.d/x.conf"
    # The same for a file that is 0600, and for the sources of the kernel
    # command line
    path = "/etc/modprobe.d/x.conf"
    host = hosts(prepare=_write(path, "options snd x=1\n", 0o600))
    assert _codes(host.plan("setup-vfio")) == []
    assert host.user([path]).plan("setup-vfio")["notes"][-1].endswith(" in " + path)
    host = hosts()
    # A quote that never ends
    host.build.grub_defaults(GRUB_CMDLINE_LINUX='"rhgb quiet')
    assert vfio.other_settings(host.env) == ([], ["/etc/default/grub"])
    # These two need not be there
    host.build.remove("/etc/kernel/cmdline")
    host.build.remove("/etc/default/grub")
    assert vfio.other_settings(host.env) == ([], [])
    host.build.grub_defaults(GRUB_CMDLINE_LINUX='"rhgb quiet')
    host.build.mkdir("/etc/kernel/cmdline")
    host.build.remove("/proc/cmdline")
    paths = ["/proc/cmdline", "/etc/kernel/cmdline", "/etc/default/grub"]
    assert vfio.other_settings(host.env) == ([], paths)


def test_bluevm_vfio_foreign_appears(hosts):
    # The scan runs again under the lock, before anything is changed, and
    # once more when the images are there
    path = "/etc/modprobe.d/vfio.conf"
    foreign = "options vfio-pci " + FOREIGN
    named = '/etc/modprobe.d/vfio.conf, line 1: "%s"' % foreign
    host = hosts()
    host.env.faults = _Hook("open-parent", lambda: host.build.write(path, foreign))
    result = host.json(*SETUP, wanted=REFUSED)
    assert named in json.dumps(result).replace("\\", "")
    assert host.built() == []
    assert host.read(MODPROBE_CONF) is None

    host = hosts()
    before = host.tree()
    host.env.faults = _Hook("runner:after", lambda: host.build.write(path, foreign), 2, DRACUT)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert result["state"] == "failed-restored"
    assert named in " ".join(result["messages"])
    assert host.built() == [OLD, NEW]
    host.build.remove(path)
    assert host.tree() == before

    # dracut copied it into the first image already: no other one is built
    host.env.runner.calls.clear()
    host.env.faults = _Hook("runner:before", lambda: host.build.write(path, foreign), path=DRACUT)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    text = "%s holds another setting of vfio-pci that replaces blueVM's: %s."
    assert text % (_image(OLD), named) in " ".join(result["messages"])
    assert host.built() == [OLD]
    host.build.remove(path)
    assert host.tree() == before

    # One that cannot be read is no better then
    host.env.faults = _Hook("runner:after", lambda: host.build.mkdir(path), 2, DRACUT)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    text = "These files could not be read, and they can hold ids for vfio-pci: " + path
    assert text in " ".join(result["messages"])
    host.build.remove(path)
    assert host.tree() == before


REMOVE_THESE = "Remove these lines, or these arguments from the kernel command line."
LOOK_AT_FILES = "Look at these files: repair or move away what blueVM cannot read."


@pytest.mark.parametrize("configured", [False, True])
def test_bluevm_vfio_foreign_advice(hosts, configured):
    # What comes before the next setup-vfio. Only a restart takes an
    # argument of this start away. With early binding in place dracut may
    # have copied the lines of a file into the images, so this restart needs
    # images without both.
    path = "/etc/modprobe.d/vfio.conf"
    restart = " Restart the computer."
    remove = " Run 'sudo bluevm-host remove-vfio' and restart the computer."
    again = " Then run the command again."
    host = hosts(prepare=_by_hand if configured else None)

    def advice():
        [refusal] = host.plan("setup-vfio", wanted=REFUSED)["refusals"]
        assert refusal["code"] == "foreign-vfio-ids"
        return refusal["advice"]

    host.build.write(path, "options vfio-pci " + FOREIGN + "\n")
    assert advice() == REMOVE_THESE + again
    # An argument of a later start is gone with its line
    host.build.write("/etc/kernel/cmdline", "ro vfio-pci.%s\n" % FOREIGN)
    assert advice() == REMOVE_THESE + again
    _add_argument(host, "vfio-pci." + FOREIGN)
    assert advice() == REMOVE_THESE + (remove if configured else restart) + again
    host.build.remove(path)
    assert advice() == REMOVE_THESE + restart + again
    host = hosts(prepare=lambda build: build.mkdir(path))
    assert advice() == LOOK_AT_FILES + again


####################
# Initramfs images #
####################


# What vfio-pci needs besides itself, on the kernel 7.2.11 of Fedora 45
NEEDED = ("iommufd", "irqbypass", "vfio", "vfio_pci_core")


def test_bluevm_vfio_image_file(hosts):
    # Three answers: the text, "" for an image without the file, and None
    # for an image that cannot be read. The last one is never the second.
    host = hosts()
    env = host.env
    image = _image(NEW)
    facts = vfio.image_facts(env, image)
    assert (facts.config, facts.force_drivers, facts.readable) == ("", "", True)
    assert facts.modules == {"amdgpu", "nouveau", "libata"}
    host.build.write(MODPROBE_CONF, CONFIG)
    host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    found, _errors = fakes.FakeDracut(env).build(NEW)
    host.build.write(image, found.to_bytes(), mode=0o600)
    facts = vfio.image_facts(env, image)
    assert facts.config == CONFIG.decode()
    assert facts.forces_vfio
    assert facts.modules == {"amdgpu", "nouveau", "vfio_pci", *NEEDED}
    assert facts.missing == []
    assert repr(facts) == "<ImageFacts config=%r force_drivers=%r>" % (
        CONFIG.decode(),
        "rd.driver.pre=vfio_pci\n",
    )

    def unreadable(env=env):
        facts = vfio.image_facts(env, image)
        assert (facts.config, facts.force_drivers, facts.modules) == (None, None, None)
        assert not facts.readable
        assert not facts.forces_vfio
        assert vfio.image_file(env, image, MODPROBE_CONF) is None
        assert vfio.image_listing(env, image) is None

    # Without root; and cut off, although lsinitrd still prints the bytes
    unreadable(host.user().env)
    found.whole = False
    host.build.write(image, found.to_bytes(), mode=0o600)
    result = env.runner.run(["/usr/bin/lsinitrd", "-f", MODPROBE_CONF, image], check=False)
    assert (result.returncode, result.stdout) == (2, CONFIG.decode())
    unreadable()
    host.build.write(image, b"\x00garbage", mode=0o600)
    unreadable()
    host.build.remove(image)
    unreadable()
    host.build.write(image, _plain(NEW), mode=0o600)
    assert vfio.image_facts(env, image).readable
    host.build.remove("/usr/bin/lsinitrd")
    unreadable()


def test_bluevm_vfio_image_timeout(hosts, monkeypatch):
    def slow(env):
        def lsinitrd(argv, _input_bytes):
            raise hostrun.CommandTimeout(fakes.command_result(argv, -signal.SIGTERM))

        assert env.euid == 0
        return lsinitrd

    host = hosts()
    monkeypatch.setitem(fakes.SIMULATORS, "lsinitrd", slow)
    env = fakes.make_env(host.env.root, root=host.env.root)
    assert vfio.image_file(env, _image(NEW), MODPROBE_CONF) is None
    assert vfio.image_listing(env, _image(NEW)) is None


# What dracut 111 of Fedora 45 puts into an image, as its lsinitrd prints it
LISTING = """\
Early CPIO image
========================================================================
-rw-r--r--   1 root     root            2 Sep  9 00:00 early_cpio
========================================================================
bash
drwxr-xr-x   2 root     root            0 Sep  9 00:00 etc/modprobe.d
-rw-r--r--   1 root     root          258 Sep  9 00:00 etc/modprobe.d/bluevm-vfio.conf
lrwxrwxrwx   1 root     root           14 Sep  9 00:00 etc/os-release -> initrd-release
lrwxrwxrwx   1 root     root            7 Sep  9 00:00 lib -> usr/lib
-rw-r--r--   1 root     root          884 Sep  9 00:00 usr/lib/modprobe.d/dist-blacklist.conf
-rw-r--r--   1 root     root          821 Jan 12  2025 usr/lib/modprobe.d/a name.conf
-rw-r--r--   1 root     root            0 Jan 12  2025 usr/lib/modprobe.d/empty.conf
-rw-r--r--   2 root     root            0 Jan 12  2025 usr/lib/modprobe.d/one.conf
-rw-r--r--   2 root     root           31 Jan 12  2025 usr/lib/modprobe.d/two.conf
"""


def test_bluevm_vfio_listed_files():
    files, links = getattr(vfio, "_listed_files")(LISTING.splitlines())
    assert files == {
        "/early_cpio": 2,
        "/etc/modprobe.d/bluevm-vfio.conf": 258,
        "/usr/lib/modprobe.d/dist-blacklist.conf": 884,
        "/usr/lib/modprobe.d/a name.conf": 821,
        "/usr/lib/modprobe.d/empty.conf": 0,
        # A hard link to the next one
        "/usr/lib/modprobe.d/one.conf": None,
        "/usr/lib/modprobe.d/two.conf": 31,
    }
    assert links == {"/etc/os-release": "initrd-release", "/lib": "usr/lib"}


def test_bluevm_vfio_listed_modules():
    # Not a file whose name only starts like that of a module
    start = "-rw-r--r--   1 root     root        40960 Sep  9 00:00 usr/lib/modules/x/"
    names = ("vfio-pci.ko.xz", "loop.ko", "vfio.ko.xz.old", "nouveau.ko-old.xz", "irqbypass.kobj")
    lines = [start + name for name in names]
    assert getattr(vfio, "_listed_modules")(lines) == {"vfio_pci", "loop"}


VFIO_LINE = "options vfio-pci " + FOREIGN + "\n"
OTHER_LINE = "options vfio-pci ids=8086:1534\n"
ETC, USR = "/etc/modprobe.d/", "/usr/lib/modprobe.d/"
# name: (modprobe files in an image besides blueVM's, links there, what is
# found: the path, the ids, and whether modprobe uses them instead of blueVM's)
IMAGE_SETTINGS = {
    "harmless": ({ETC + "vfio.conf": "options snd x=1\n", USR + "a.conf": "# \u00e9\n"}, {}, []),
    # These name vfio, but set no ids
    "softdep": ({ETC + "vfio.conf": "softdep nouveau pre: vfio-pci\n"}, {}, []),
    "later": ({ETC + "vfio.conf": VFIO_LINE}, {}, [(ETC + "vfio.conf", ["8086:1533"], True)]),
    "earlier": ({ETC + "a.conf": VFIO_LINE}, {}, [(ETC + "a.conf", ["8086:1533"], False)]),
    "packaged": ({USR + "vfio.conf": VFIO_LINE}, {}, [(USR + "vfio.conf", ["8086:1533"], True)]),
    "empty-value": (
        {ETC + "vfio.conf": "options vfio-pci ids=\n"},
        {},
        [(ETC + "vfio.conf", [], True)],
    ),
    "command": (
        {ETC + "a.conf": "install vfio-pci /usr/local/bin/override\n"},
        {},
        [(ETC + "a.conf", None, True)],
    ),
    # kmod drops the backslashes
    "backslash": (
        {ETC + "vfio.conf": "options vf\\io\\-pci \\\n " + FOREIGN},
        {},
        [(ETC + "vfio.conf", ["8086:1533"], True)],
    ),
    # Of two files with one name the first directory counts
    "masked": ({ETC + "vfio.conf": "# off\n", USR + "vfio.conf": VFIO_LINE}, {}, []),
    "masked-empty": ({ETC + "vfio.conf": "", USR + "vfio.conf": VFIO_LINE}, {}, []),
    "masking": (
        {ETC + "vfio.conf": VFIO_LINE, USR + "vfio.conf": OTHER_LINE},
        {},
        [(ETC + "vfio.conf", ["8086:1533"], True)],
    ),
    "order": (
        {ETC + "z.conf": VFIO_LINE, USR + "y.conf": OTHER_LINE},
        {},
        [(USR + "y.conf", ["8086:1534"], True), (ETC + "z.conf", ["8086:1533"], True)],
    ),
    "not-read": (
        {ETC + "vfio.conf.rpmsave": VFIO_LINE, "/usr/share/modprobe.d/x.conf": VFIO_LINE},
        {},
        [],
    ),
    # The name is no pattern for cpio
    "quoted": (
        {ETC + "vfio[1].conf": VFIO_LINE, ETC + "vfio1.conf": "options snd x=1\n"},
        {},
        [(ETC + "vfio[1].conf", ["8086:1533"], True)],
    ),
    # cpio prints nothing for a link
    "link": (
        {"/usr/share/guide/vfio": VFIO_LINE},
        {ETC + "vfio.conf": "../../lib/guide/vfio", "/lib": "/usr/share"},
        [(ETC + "vfio.conf", ["8086:1533"], True)],
    ),
    "link-near": (
        {ETC + "vfio": VFIO_LINE},
        {ETC + "vfio.conf": "./vfio"},
        [(ETC + "vfio.conf", ["8086:1533"], True)],
    ),
    "link-absolute": (
        {"/usr/share/vfio": VFIO_LINE},
        {ETC + "vfio.conf": "/usr/share/vfio"},
        [(ETC + "vfio.conf", ["8086:1533"], True)],
    ),
    "link-away": ({USR + "vfio.conf": VFIO_LINE}, {ETC + "vfio.conf": "/dev/null"}, []),
    "link-loop": (
        {USR + "vfio.conf": VFIO_LINE},
        {ETC + "vfio.conf": "z.conf", ETC + "z.conf": "./vfio.conf"},
        [],
    ),
}


@pytest.mark.parametrize("name", IMAGE_SETTINGS)
def test_bluevm_vfio_image_settings(hosts, name):
    # dracut copies the modprobe files of the host into every image, where
    # they stay when they are removed from the host
    files, links, found = IMAGE_SETTINGS[name]
    host = hosts(kernels=(NEW,))
    files = {MODPROBE_CONF: CONFIG.decode(), vfio.FORCE_DRIVERS_CONF: FORCED, **files}
    modules = [*fakes.FakeImage.HOST_MODULES, *fakes.FakeImage.VFIO_MODULES]
    image = fakes.FakeImage(NEW, files, modules, links=links)
    host.build.write(_image(NEW), image.to_bytes(), mode=0o600)
    facts = vfio.image_facts(host.env, _image(NEW))
    assert [(each.place, each.ids, each.replaces) for each in facts.settings] == [
        (path + ", line 1", ids, replaces) for path, ids, replaces in found
    ]
    lasting = [each for each in facts.settings if each.replaces]
    assert facts.replacing == lasting
    problems = vfio.image_problems(facts, "IMAGE", hashlib.sha256(CONFIG).hexdigest())
    if lasting:
        [problem] = problems
        assert problem.startswith(
            "IMAGE holds another setting of vfio-pci that replaces blueVM's: %s: "
            % lasting[0].place
        )
    else:
        assert problems == []
    # Without blueVM's file there is nothing to replace, and without early
    # binding they are the user's own business
    facts.config = ""
    problems = vfio.image_problems(facts, "IMAGE", hashlib.sha256(CONFIG).hexdigest())
    assert problems == ["IMAGE does not hold %s." % MODPROBE_CONF]
    assert vfio.image_problems(facts, "IMAGE", None) == []


def test_bluevm_vfio_image_own_ids(hosts):
    # The same ids once more replace nothing
    host = hosts(kernels=(NEW,), prepare=lambda build: _by_hand(build, (NEW,)))
    text = "options vfio-pci ids=10DE:2482,10de:228b\n"
    host.build.write("/etc/modprobe.d/vfio.conf", text)
    _put_image(host.build, NEW, fakes.FakeDracut(host.env).build(NEW)[0].to_bytes())
    facts = vfio.image_facts(host.env, _image(NEW))
    assert [setting.text for setting in facts.settings] == [text.strip()]
    assert facts.replacing == []
    # Also beside a command, without ids, that somebody put into blueVM's file
    host.build.write(MODPROBE_CONF, CONFIG + b"install vfio-pci /usr/local/bin/override\n")
    _put_image(host.build, NEW, fakes.FakeDracut(host.env).build(NEW)[0].to_bytes())
    facts = vfio.image_facts(host.env, _image(NEW))
    assert facts.replacing == []
    assert vfio.image_problems(facts, "IMAGE", hashlib.sha256(CONFIG).hexdigest()) == [
        "IMAGE holds another version of %s." % MODPROBE_CONF
    ]


def _lsinitrd_calls(host):
    """The arguments of every lsinitrd call since env.runner.calls was cleared"""
    return [argv[1:] for argv in host.env.runner.calls if argv[0].endswith("/lsinitrd")]


def test_bluevm_vfio_image_calls(hosts):
    # Fedora has a dozen modprobe files, and each call of lsinitrd unpacks
    # the whole image: as long as none of them names vfio, one call is enough
    host = hosts(kernels=(NEW,), prepare=lambda build: _by_hand(build, (NEW,)))
    for index in range(12):
        text = "# \u00e9 %d\nblacklist driver%d\n" % (index, index)
        host.build.write("/etc/modprobe.d/%d.conf" % index, text)
    _put_image(host.build, NEW, fakes.FakeDracut(host.env).build(NEW)[0].to_bytes())

    def calls():
        host.env.runner.calls.clear()
        facts = vfio.image_facts(host.env, _image(NEW))
        assert facts.settings == []
        return [args[:-1] for args in _lsinitrd_calls(host)]

    paths = [MODPROBE_CONF, vfio.FORCE_DRIVERS_CONF]
    assert calls() == [["-f", path] for path in paths] + [[], ["-f", "*/modprobe.d/*.conf"]]
    # One that does is not enough to know whose text it is
    host.build.write("/etc/modprobe.d/vfio.conf", "# vfio\n")
    _put_image(host.build, NEW, fakes.FakeDracut(host.env).build(NEW)[0].to_bytes())
    assert len(calls()) == 4 + 13
    # The check looks into each of the three images once
    host = _set_up(hosts)
    host.env.runner.calls.clear()
    host.checks()
    asked = [tuple(args) for args in _lsinitrd_calls(host)]
    assert len(asked) == len(set(asked)) == 3 * 4


def test_bluevm_vfio_image_doubts(hosts, monkeypatch):
    # What the listing and the texts do not tell together is not known, and
    # then nothing is concluded from the image
    class Answering(fakes.FakeLsinitrd):
        def __call__(self, argv, input_bytes):
            answer = answers.get(tuple(argv[1:-1]))
            if answer is not None:
                return fakes.command_result(argv, *answer)
            return super().__call__(argv, input_bytes)

    host = hosts(kernels=(NEW,), prepare=lambda build: _by_hand(build, (NEW,)))
    host.build.write("/etc/modprobe.d/vfio.conf", VFIO_LINE)
    _put_image(host.build, NEW, fakes.FakeDracut(host.env).build(NEW)[0].to_bytes())
    assert vfio.image_facts(host.env, _image(NEW)).replacing
    everything, one = ("-f", "*/modprobe.d/*.conf"), ("-f", "/etc/modprobe.d/vfio.conf")
    nothing = (0, "", "")
    listing = fakes.FakeImage.read(host.env, _image(NEW)).listing()
    other_format = (0, listing.replace("root     root", "root:root"), "")
    listed = "%d root     root     %8d Sep  9 00:00 etc/modprobe.d/vfio.conf\n"
    assert listed % (1, len(VFIO_LINE)) in listing
    hard_link = (0, listing.replace(listed % (1, len(VFIO_LINE)), listed % (2, 0)), "")
    for answers in (
        {everything: (2, "", "cpio: premature end of file\n")},
        # A file that is listed, and of which nothing is printed
        {one: nothing},
        {one: (2, VFIO_LINE, "")},
        # Lines that nobody understands, as those of a squashed image, in
        # which the pattern can find nothing either
        {(): other_format},
        {(): other_format, everything: nothing},
        # cpio has the text of several hard links only with the last name
        {(): hard_link, one: nothing},
    ):
        with monkeypatch.context() as patch:
            patch.setitem(host.env.runner.handlers, "lsinitrd", Answering(host.env))
            assert not vfio.image_facts(host.env, _image(NEW)).readable
    # Less than the listed files, so each of them is read
    answers = {everything: (0, CONFIG.decode(), "")}
    monkeypatch.setitem(host.env.runner.handlers, "lsinitrd", Answering(host.env))
    assert vfio.image_facts(host.env, _image(NEW)).replacing
    # Without blueVM's file it is no other matter
    _put_image(host.build, NEW, _with_conf(NEW, "options vfio-pci " + FOREIGN))
    answers = {}
    assert vfio.image_facts(host.env, _image(NEW)).settings
    listing = fakes.FakeImage.read(host.env, _image(NEW)).listing()
    answers = {(): (0, listing.replace("root     root", "root:root"), "")}
    assert not vfio.image_facts(host.env, _image(NEW)).readable


MODULES = {"nouveau", "vfio_pci"}


@pytest.mark.parametrize(
    ("facts", "wanted", "problems"),
    [
        ((CONFIG.decode(), FORCED, MODULES), True, []),
        ((CONFIG.decode(), "rd.driver.pre=snd\n" + FORCED, MODULES), True, []),
        (("", FORCED, MODULES), True, ["IMAGE does not hold %s." % MODPROBE_CONF]),
        (
            (CONFIG.decode() + "#\n", FORCED, MODULES),
            True,
            ["IMAGE holds another version of %s." % MODPROBE_CONF],
        ),
        # The whole line, and with the underscore
        (
            (CONFIG.decode(), "rd.driver.pre=vfio_pci_core\n", MODULES),
            True,
            ["IMAGE does not load vfio-pci before the other drivers."],
        ),
        (
            (CONFIG.decode(), "#rd.driver.pre=vfio_pci\n", MODULES),
            True,
            ["IMAGE does not load vfio-pci before the other drivers."],
        ),
        (
            (CONFIG.decode(), FORCED, {"nouveau", "vfio_pci_core"}),
            True,
            ["IMAGE does not hold the module vfio-pci."],
        ),
        (
            ("", "", {"nouveau"}),
            True,
            [
                "IMAGE does not hold %s." % MODPROBE_CONF,
                "IMAGE does not load vfio-pci before the other drivers.",
                "IMAGE does not hold the module vfio-pci.",
            ],
        ),
        # What vfio-pci needs; for an image without vfio-pci that says all
        (
            (CONFIG.decode(), FORCED, MODULES, (), {"vfio", "iommufd"}),
            True,
            ["IMAGE lacks modules that vfio-pci needs: iommufd, vfio."],
        ),
        (
            (CONFIG.decode(), FORCED, {"nouveau"}, (), {"vfio", "vfio_pci"}, {"FILE": ["vfio.*"]}),
            True,
            [
                "IMAGE does not hold the module vfio-pci.",
                "FILE tells dracut to leave out vfio.*.",
            ],
        ),
        (("", "", {"nouveau"}, (), {"vfio", "vfio_pci"}, {"FILE": ["vfio"]}), False, []),
        ((None, None, None), True, ["lsinitrd cannot read IMAGE."]),
        ((None, None, None), False, ["lsinitrd cannot read IMAGE."]),
        (("", "", {"nouveau"}), False, []),
        ((CONFIG.decode(), "", {"nouveau"}), False, ["IMAGE still holds %s." % MODPROBE_CONF]),
    ],
)
def test_bluevm_vfio_image_problems(facts, wanted, problems):
    sha256 = getattr(vfio, "_sha256")(CONFIG.decode()) if wanted else None
    assert vfio.image_problems(vfio.ImageFacts(*facts), "IMAGE", sha256) == problems


def _modules_dir(name):
    return "/usr/lib/modules/%s/%s" % (NEW, name)


VFIO_PCI_LINE = "kernel/drivers/vfio/pci/vfio-pci.ko.xz:"
NO_LINE = "kernel/drivers/vfio/pci/mlx5/mlx5-vfio-pci.ko.xz: a/psample.ko.xz\n"
# The text of modules.dep and of modules.builtin, None without the file, and
# what vfio-pci needs then
MODULE_FILES = {
    "real": (fakes.MODULES_DEP, None, NEEDED),
    # Another kernel: not compressed, and one name with an underscore
    "plain": ("extra/vfio-pci.ko: a/vfio_pci_core.ko b/vfio.ko\n", None, NEEDED[2:]),
    "nothing": (VFIO_PCI_LINE + "\n", None, ()),
    "no-line": (NO_LINE, None, NEEDED[2:]),
    "no-line-builtin": (NO_LINE, "kernel/drivers/vfio/vfio.ko\n", NEEDED[3:]),
    "no-line-builtins": (NO_LINE, "a/vfio.ko\nb/vfio-pci-core.ko\n", ()),
    "no-file": (None, None, NEEDED[2:]),
}


@pytest.mark.parametrize("name", MODULE_FILES)
def test_bluevm_vfio_image_modules(hosts, name):
    # drills-14: an image without one module that vfio-pci needs is refused
    dep, builtin, needed = MODULE_FILES[name]
    host = hosts()
    for path, content in (("modules.dep", dep), ("modules.builtin", builtin)):
        host.build.remove(_modules_dir(path))
        if content is not None:
            host.build.write(_modules_dir(path), content)
    files = {MODPROBE_CONF: CONFIG.decode(), vfio.FORCE_DRIVERS_CONF: FORCED}
    sha256 = getattr(vfio, "_sha256")(CONFIG.decode())

    def problems(*modules):
        paths = ["vfio/pci/vfio-pci.ko.xz", *("x/%s.ko.xz" % each for each in modules)]
        image = fakes.FakeImage(NEW, files, paths)
        host.build.write(_image(NEW), image.to_bytes(), mode=0o600)
        facts = vfio.image_facts(host.env, _image(NEW))
        return vfio.image_problems(facts, "IMAGE", sha256)

    assert problems(*needed) == []
    assert problems(*(each.replace("_", "-") for each in needed)) == []
    lacks = "IMAGE lacks modules that vfio-pci needs: %s."
    for each in needed:
        assert problems(*(set(needed) - {each})) == [lacks % each]
    assert problems() == ([lacks % ", ".join(needed)] if needed else [])


@pytest.mark.parametrize(("age", "stale"), [(59, False), (60, False), (61, True)])
def test_bluevm_vfio_leftover_stale(age, stale):
    now = fakes.FIXED_NOW
    assert vfio.leftover_stale(now.timestamp() - age, now) is stale


############
# Fallback #
############


def _planned(plan):
    """The versions of the kernels that a plan builds images for"""
    return [
        change["id"].split(":", 1)[1] for change in plan["changes"] if change["kind"] == "initramfs"
    ]


def _fallbacks(host, txid):
    """The fallback in the record and in the journal"""
    journal = json.loads(host.read(txn.JOURNAL))["transactions"]
    [entry] = [entry for entry in journal if entry["txid"] == txid]
    return host.record(txid)["fallback"], entry["fallback"]


def _keeps(kver):
    return (
        "%s keeps its current image as a fallback; when it boots, the display function of the GPU "
        "stays with the host driver, and the other functions go to vfio-pci." % kver
    )


def _lasts(kver):
    return (
        "%s keeps the host driver as a fallback until a kernel update removes it; "
        "'bluevm-host check' warns when no such boot entry remains." % kver
    )


def test_bluevm_vfio_fallback_rescue(hosts):
    # With a rescue entry every kernel is built again, the running one last:
    # GRUB starts it by itself. The rescue image is never touched.
    host = hosts(kernels=(OLDEST, OLD, NEW))
    rescue = host.read(RESCUE_IMAGE)
    host.env.runner.calls.clear()
    txid = host.apply(*SETUP)
    assert host.built() == [OLD, OLDEST, NEW]
    assert _fallbacks(host, txid) == ("rescue", "rescue")
    assert host.configured(OLDEST, OLD, NEW)
    assert host.read(RESCUE_IMAGE) == rescue
    # The rescue kernel without its image is no way back
    host = hosts(prepare=lambda build: build.remove(RESCUE_IMAGE))
    assert _planned(host.plan("setup-vfio")) == [NEW]


def test_bluevm_vfio_fallback_kernel(hosts):
    # Two kernels without a rescue entry: the one that does not run keeps
    # its image, and the plan says so. It is the way back.
    host = hosts(rescue=False)
    old = host.read(_image(OLD))
    plan = host.plan("setup-vfio")
    assert _planned(plan) == [NEW]
    assert _keeps(OLD) in plan["notes"]
    assert _lasts(OLD) in plan["notes"]
    result = host.json(*SETUP)["result"]
    assert _after(result) == [PLUG_IN, *_recovery(_choose(OLD))]
    assert _fallbacks(host, result["txid"]) == (OLD, OLD)
    assert host.read(_image(OLD)) == old
    assert host.images(result["txid"]) == {NEW: "applied"}
    assert host.configured(NEW)


def test_bluevm_vfio_fallback_none(hosts):
    # One kernel and no rescue entry: allowed, with a warning
    host = hosts(kernels=(NEW,), rescue=False)
    for each in host.both():
        plan = each.plan("setup-vfio")
        assert plan["warnings"] == [WARN_NONE_LEFT]
        assert _planned(plan) == [NEW]
    result = host.json(*SETUP)
    assert result["plan"]["warnings"] == [WARN_NONE_LEFT]
    assert _after(result["result"]) == [PLUG_IN, *_recovery(ESCAPE)]
    assert _fallbacks(host, result["result"]["txid"]) == (None, None)
    assert NONE_LEFT in host.run("setup-vfio", "--yes")
    # The only kernel is built, also when a removed one still runs
    host = hosts(kernels=(NEW,), rescue=False)
    host.build.running_kernel(OLD)
    assert _planned(host.plan("setup-vfio")) == [NEW]
    # Nor can a second one be the way back without an image
    host = hosts(rescue=False, prepare=_no_image)
    plan = host.plan("setup-vfio")
    assert plan["warnings"] == [WARN_NONE_LEFT]
    assert _planned(plan) == [NEW, OLD]


def test_bluevm_vfio_fallback_running(hosts):
    # R5-S-04: three kernels without a rescue entry
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    for running, kept in ((NEW, OLDEST), (OLDEST, OLD), (OLD, OLDEST)):
        host.build.running_kernel(running)
        for each in host.both():
            plan = each.plan("setup-vfio")
            assert sorted(_planned(plan)) == sorted({OLDEST, OLD, NEW} - {kept})
            assert _keeps(kept) in plan["notes"]
    # An unknown running kernel excludes nothing
    host.build.write("/proc/sys/kernel/osrelease", "-not a version\n")
    assert vfio.running_kernel(host.env.hostfs) is None
    assert _planned(host.plan("setup-vfio")) == [NEW, OLD]
    host.build.remove("/proc/sys/kernel/osrelease")
    assert _planned(host.plan("setup-vfio")) == [NEW, OLD]
    # A kernel without an image cannot be the way back
    host.build.running_kernel(NEW)
    host.build.remove(_image(OLDEST))
    assert _planned(host.plan("setup-vfio")) == [NEW, OLDEST]


def test_bluevm_vfio_fallback_recorded(hosts):
    # A run from another boot keeps the recorded fallback, so root has
    # nothing to do; a run from a boot of the fallback builds its image
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    host.build.running_kernel(OLDEST)
    txid = host.apply(*SETUP)
    assert _fallbacks(host, txid) == (OLD, OLD)
    assert host.built() == [OLDEST, NEW]
    host.build.running_kernel(NEW)
    images = [host.read(_image(kver)) for kver in (OLDEST, OLD, NEW)]
    assert NOTHING in host.run(*SETUP)
    assert _planned(host.user().plan("setup-vfio")) == [NEW, OLDEST]
    assert [host.read(_image(kver)) for kver in (OLDEST, OLD, NEW)] == images

    host.reboot(default=OLD)
    host.build.default_entry(NEW)
    user = host.user().plan("setup-vfio")
    result = host.json(*SETUP)
    assert result["plan"]["digest"] == user["digest"]
    assert _planned(result["plan"]) == [NEW, OLD]
    # The oldest other kernel would be next, but its image is not free of
    # the configuration, which only root sees
    assert _keeps(OLDEST) in user["notes"]
    assert result["plan"]["warnings"] == [
        "%s has early binding already." % _image(OLDEST),
        WARN_NONE_LEFT,
    ]
    second = result["result"]["txid"]
    assert _fallbacks(host, second) == (None, None)
    assert host.images(second) == {NEW: "skipped", OLD: "applied"}
    assert host.configured(OLDEST, OLD, NEW)


RESCUE_KEEPS = (
    "The rescue boot entry stays as a fallback: with it the display function of the GPU keeps its "
    "host driver, and the other functions go to vfio-pci."
)
RESCUE_STAYS = "The rescue boot entry stays as a fallback."


def _stays(kver):
    return "%s keeps its current image as a fallback until a kernel update removes it." % kver


# From an old guide; nobody knows what such a command does
OLD_GUIDES = (
    "options vfio-pci ids=8086:1533,10DE:2482\n",
    "install vfio-pci /usr/local/bin/override\n",
)


def _with_guide(text):
    """A rescue image with ``text`` in a modprobe file that is not blueVM's"""
    return fakes.FakeImage("rescue", {"/etc/modprobe.d/vfio.conf": text}).to_bytes()


def test_bluevm_vfio_fallback_image(hosts):
    # As root the image that stays is looked into: it may give the card to
    # vfio-pci, lack the host's graphics driver, be damaged, or not boot
    def image(files=None, modules=fakes.FakeImage.HOST_MODULES):
        return fakes.FakeImage("rescue", files, modules).to_bytes()

    given = ["%s has early binding already." % RESCUE_IMAGE, WARN_NONE_LEFT]
    cases = [(_with_guide(text), given) for text in OLD_GUIDES] + [
        (image({MODPROBE_CONF: "x"}), given),
        (b"damaged", ["lsinitrd cannot read %s." % RESCUE_IMAGE, WARN_NONE_LEFT]),
    ]
    for data, warnings in cases:
        host = hosts()
        host.build.write(RESCUE_IMAGE, data, mode=0o600)
        user = host.user().plan("setup-vfio")
        result = host.json(*SETUP)
        assert result["plan"]["digest"] == user["digest"]
        assert user["warnings"] == []
        assert result["plan"]["warnings"] == warnings
        assert _fallbacks(host, result["result"]["txid"]) == (None, None)
        assert host.read(RESCUE_IMAGE) == data

    # Without the driver no text may say that the card keeps it
    host = hosts()
    assert RESCUE_KEEPS in host.plan("setup-vfio")["notes"]
    host.build.write(RESCUE_IMAGE, image(modules=["gpu/drm/amd/amdgpu.ko.xz"]), mode=0o600)
    result = host.json(*SETUP)
    assert result["plan"]["warnings"] == [
        "%s does not hold the host's graphics driver, so with it vfio-pci takes the whole GPU too."
        % RESCUE_IMAGE
    ]
    assert RESCUE_STAYS in result["plan"]["notes"]
    assert RESCUE_KEEPS not in result["plan"]["notes"]
    assert _fallbacks(host, result["result"]["txid"]) == ("rescue", "rescue")
    host = hosts(rescue=False)
    host.build.write(_image(OLD), _plain(OLD, fakes.FakeImage.HOST_MODULES[:1]), mode=0o600)
    result = host.json(*SETUP)
    lines = result["plan"]["notes"]
    assert [line for line in lines if line.startswith(OLD)] == [_stays(OLD)]

    host = hosts()
    host.build.remove("/boot/loader/entries/%s-0-rescue.conf" % fakes.MACHINE_ID)
    result = host.json(*SETUP)
    no_entry = "No boot entry starts the rescue kernel."
    assert result["plan"]["warnings"] == [no_entry, WARN_NONE_LEFT]
    assert _fallbacks(host, result["result"]["txid"]) == (None, None)


@pytest.mark.parametrize("kernels", [(OLD, NEW), (NEW,)])
@pytest.mark.parametrize("head", [fakes.kernel_head(OLDEST), b"kernel"], ids=["old", "unknown"])
def test_bluevm_vfio_fallback_rescue_gone(hosts, kernels, head):
    # drills-07: a rescue entry whose kernel was removed does not start, and
    # of one without a version nobody knows. setup-vfio does what it does
    # without any rescue entry.
    def prepare(build):
        build.write("/boot/vmlinuz-0-rescue-" + fakes.MACHINE_ID, head)

    host = hosts(kernels=kernels, prepare=prepare)
    without = hosts(kernels=kernels, rescue=False)
    for each, other in zip(host.both(), without.both()):
        assert each.plan("setup-vfio") == other.plan("setup-vfio")
    result = host.json(*SETUP)["result"]
    assert result["messages"] == without.json(*SETUP)["result"]["messages"]
    kept = OLD if len(kernels) > 1 else None
    assert _fallbacks(host, result["txid"]) == (kept, kept)


def test_bluevm_vfio_fallback_rescue_removed(hosts):
    # The kernel of the rescue entry goes after setup-vfio: the next run
    # does not count on it, and it keeps the only image that is left
    host = _set_up(hosts, kernels=(OLDEST, OLD, NEW))
    _put_image(host.build, OLD, _plain(OLD))
    _dnf_removes(host.build, OLDEST)
    root, user = [each.plan("setup-vfio") for each in host.both()]
    assert root["digest"] == user["digest"]
    assert (_planned(root), root["warnings"]) == ([NEW], [])
    assert _lasts(OLD) in user["notes"]
    assert NOTHING in host.run(*SETUP)
    assert host.configured(NEW)
    assert not host.configured(OLD)


@pytest.mark.parametrize("rescue", [True, False])
def test_bluevm_vfio_fallback_forced(hosts, rescue):
    # An image that only loads vfio-pci early, without ids, gives it no
    # device: it is a way back, and with it not even the audio function
    # goes to vfio-pci
    def prepare(build):
        build.write("/etc/dracut.conf.d/mine.conf", 'force_drivers+=" vfio-pci "\n')
        dracut = fakes.FakeDracut(fakes.make_env(build.root, root=build.root))
        for kver in (OLD, NEW):
            _put_image(build, kver, dracut.build(kver)[0].to_bytes())
        if rescue:
            build.write(RESCUE_IMAGE, dracut.build("rescue")[0].to_bytes(), mode=0o600)

    host = hosts(rescue=rescue, prepare=prepare)
    result = host.json(*SETUP)
    assert result["plan"]["warnings"] == []
    note = RESCUE_STAYS if rescue else _stays(OLD)
    assert [line for line in result["plan"]["notes"] if "fallback" in line] == [note]
    kept = "rescue" if rescue else OLD
    assert _fallbacks(host, result["result"]["txid"]) == (kept, kept)
    host.reboot()
    item = host.checks()[-1]
    assert (item["status"], item["detail"]) == ("info", KEEPS_DISPLAY)
    host.reboot(kept)
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]


def test_bluevm_vfio_fallback_two_rescue(hosts):
    # The rescue kernel of this installation has an entry but no image, that
    # of an older one an image but no entry. Only root sees the entries, and
    # everybody must get the same plan.
    other = "0-rescue-" + "0" * 32

    def prepare(build):
        build.remove(RESCUE_IMAGE)
        # First by name, too
        build.write("/boot/vmlinuz-" + other, fakes.kernel_head(OLD))
        build.write(_image(other), _plain("rescue"), mode=0o600)

    host = hosts(prepare=prepare)
    root, user = [each.plan("setup-vfio") for each in host.both()]
    assert _planned(root) == _planned(user) == [NEW, OLD]
    assert root["digest"] == user["digest"]
    assert user["warnings"] == []
    assert root["warnings"] == ["No boot entry starts the rescue kernel.", WARN_NONE_LEFT]
    host.run(*SETUP)
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("warning", NONE_REMAINS)]
    # With two images the one that has an entry counts, and first of all the
    # one that starts
    host.build.write(RESCUE_IMAGE, _plain("rescue"), mode=0o600)
    assert host.plan("setup-vfio")["warnings"] == []
    host.build.rescue(kver=OLDEST)
    assert host.plan("setup-vfio")["warnings"] == root["warnings"]


def _set_default(kver=NEW):
    return (
        "The default entry changes with 'sudo grubby --set-default=/boot/vmlinuz-%s'; check it "
        "with 'sudo grubby --default-index'." % kver
    )


@pytest.mark.parametrize("rescue", [True, False])
def test_bluevm_vfio_fallback_default(hosts, rescue):
    # A normal start would not get early binding (R5-S-04). Only root knows
    # the default entry, so the digest is the same.
    host = hosts(rescue=rescue)
    host.build.default_entry("rescue" if rescue else OLD)
    before = host.tree()
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["fallback-default"]
    if rescue:
        text = (
            "The default boot entry is the rescue entry, which keeps the host driver, so a normal "
            "start would not get early binding.\nMake a normal kernel entry the default boot "
            "entry, then run setup-vfio again. "
        )
    else:
        text = (
            "The default boot entry starts /boot/vmlinuz-%s, whose image stays as the fallback, so "
            "a normal start would not get early binding.\nRestart into the default boot entry, "
            "then run setup-vfio again. " % OLD
        )
    assert _texts(plan) == text + _set_default()
    host.run(*SETUP, wanted=REFUSED)
    assert host.tree() == before
    user = host.user().plan("setup-vfio")
    assert _codes(user) == []
    assert user["digest"] == plan["digest"]
    # A rescue image with early binding gives it to a normal start as well
    if rescue:
        host.build.write(MODPROBE_CONF, CONFIG)
        host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
        image, _errors = fakes.FakeDracut(host.env).build("rescue")
        host.build.write(RESCUE_IMAGE, image.to_bytes(), mode=0o600)
        assert _codes(host.plan("setup-vfio")) == []
        host.build.remove(RESCUE_IMAGE)
        assert _codes(host.plan("setup-vfio", wanted=REFUSED)) == ["fallback-default"]


def test_bluevm_vfio_fallback_default_newest(hosts):
    # After a kernel update without a restart the default entry starts the
    # newest kernel already: only the restart is missing
    host = hosts(rescue=False)
    host.build.running_kernel(OLD)
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["fallback-default"]
    assert plan["refusals"][0]["advice"] == (
        "Restart into the default boot entry, then run setup-vfio again."
    )
    host.reboot()
    host.run(*SETUP)
    assert host.configured(NEW)


@pytest.mark.parametrize("rescue", [True, False])
def test_bluevm_vfio_default_unknown(hosts, rescue):
    # R6-H-02, R7-T-02: grubby fails, or names no entry
    def failing(call):
        return lambda host: fakes.FakeGrubby(host.env).script(fail=[call])

    cases = [
        (failing("info"), r"could not be read: .*grubby.*--info=ALL"),
        (failing("default-index"), r"could not be read: .*grubby.*--default-index"),
        (lambda host: host.build.default_entry("5.0-1.fc45.x86_64"), "could not be read: .*"),
    ]
    for prepare, text in cases:
        host = hosts(rescue=rescue)
        prepare(host)
        before = host.tree()
        plan = host.plan("setup-vfio", wanted=REFUSED)
        assert _codes(plan) == ["default-entry-unknown"]
        assert re.search(text, _texts(plan)), _texts(plan)
        assert _texts(plan).endswith(
            "Check 'sudo grubby --default-index' and 'sudo grubby --info=ALL', then run setup-vfio "
            "again. " + _set_default()
        )
        # Not that the rescue kernel has no boot entry: nobody knows that now
        assert plan["warnings"] == []
        host.run(*SETUP, wanted=REFUSED)
        assert host.tree() == before
        user = host.user().plan("setup-vfio")
        assert _codes(user) == []
        assert user["digest"] == plan["digest"]


def test_bluevm_vfio_default_advice(hosts, monkeypatch):
    # When /etc/default/grub makes GRUB ignore the saved entry, the commands
    # that set it cannot help: the snapshot has the advice then
    host = hosts()
    host.build.grub_defaults(GRUB_DEFAULT="0")
    env = host.env
    boot = hostinspect.boot_snapshot(env)
    assert boot.default_index is None
    fields = {name: getattr(boot, name) for name in boot.__slots__}
    boot = types.SimpleNamespace(**dict(fields, default_advice="Set GRUB_DEFAULT to saved."))
    monkeypatch.setattr(hostinspect, "boot_snapshot", lambda _env: boot)
    refusals = vfio.plan_setup_vfio(vfio.inspect_setup(env)).refusals
    assert [(refusal.code, refusal.advice) for refusal in refusals] == [
        ("default-entry-unknown", "Set GRUB_DEFAULT to saved.")
    ]
    host.build.write(MODPROBE_CONF, CONFIG)
    host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    [line] = [line for line in host.binding()["detail"].splitlines() if "boot entry" in line]
    assert re.fullmatch(
        r"The default boot entry could not be read \(.*\)\. Set GRUB_DEFAULT to saved\.", line
    )


def test_bluevm_vfio_default_not_installed(hosts):
    # An entry of a kernel whose files are gone
    host = hosts()
    host.build.remove("/boot/vmlinuz-" + NEW)
    plan = host.plan("setup-vfio", wanted=REFUSED)
    assert _codes(plan) == ["default-entry-unknown"]
    assert "starts /boot/vmlinuz-%s, which is no installed kernel." % NEW in _texts(plan)
    assert _set_default(OLD) in _texts(plan)
    # An entry that starts something else than a kernel
    for kernel in (None, ""):
        snapshot = vfio.inspect_setup(host.env)
        snapshot.boot.entries[snapshot.boot.default_index].kernel = kernel
        refusals = vfio.plan_setup_vfio(snapshot).refusals
        assert [refusal.code for refusal in refusals] == ["default-entry-unknown"]
        assert "The default boot entry starts no kernel, " in refusals[0].message


#########
# Apply #
#########


def test_bluevm_vfio_apply(hosts):
    host = hosts()
    before = {kver: host.read(_image(kver)) for kver in (OLD, NEW)}
    result = host.json(*SETUP)["result"]
    assert result["state"] == "applied"
    # What the plan has said already is not said again
    assert _after(result) == [PLUG_IN, *RESCUE_FIRST]
    assert not {RESTART, UNCHANGED, MONITOR} & set(result["messages"])
    txid = result["txid"]
    assert host.read(MODPROBE_CONF) == CONFIG
    assert host.read(DRACUT_CONF) == vfio.DRACUT_TEXT.encode()
    assert host.configured(OLD, NEW)
    record = host.record(txid)
    assert [step["kind"] for step in record["steps"]] == ["file", "file", "initramfs"]
    assert record["reboot_required"] is True
    step = record["steps"][2]
    sha256 = getattr(vfio, "_sha256")(CONFIG.decode())
    assert (step["purpose"], step["config_created"]) == ("configure", True)
    assert (step["before_sha256"], step["after_sha256"]) == (None, sha256)
    assert (step["others"], step["leftovers"]) == ([], [])
    for kernel, kver in zip(step["kernels"], (OLD, NEW)):
        directory = txn.TxStore.txdir(txid)
        assert kernel["kver"] == kver
        assert kernel["status"] == "applied"
        assert kernel["backup"] == "initramfs/%s.img" % kver
        assert host.read("%s/%s" % (directory, kernel["backup"])) == before[kver]
        assert (kernel["building"], kernel["output"]) == (False, None)
        assert host.read(_image(kver)) != before[kver]
        assert stat.S_IMODE(os.lstat(host.path(_image(kver))).st_mode) == 0o600
    calls = [argv for argv in host.env.runner.calls if "dracut" in argv[0]]
    assert calls == [["/usr/bin/dracut", "--force", _image(kver), kver] for kver in (OLD, NEW)]
    lines = host.run("history", txid)
    assert "%s: applied" % NEW in lines
    # The second run changes nothing
    tree = fakes.tree_snapshot(host.env.root)
    text = host.run(*SETUP)
    assert text.startswith(NOTHING + "\n" + RESTART + "\n")
    after = fakes.tree_snapshot(host.env.root)
    changed = {name for name, item in tree.items() if after[name] != item}
    assert changed <= {"/run/bluevm/setup.lock"}
    host.reboot()
    assert host.run(*SETUP) == NOTHING + "\n"
    # Everything comes back byte for byte
    host.run(*UNDO)
    assert {kver: host.read(_image(kver)) for kver in (OLD, NEW)} == before
    assert host.read(MODPROBE_CONF) is None
    assert host.read(DRACUT_CONF) is None


def _lstat_as_other(lstat, path):
    """What ``lstat`` says about ``path``, but with another owner"""
    found = lstat(path)
    return os.stat_result((*found[:4], found.st_uid + 1, *found[5:]))


def test_bluevm_vfio_apply_skips(hosts, monkeypatch):
    # Images that hold the configuration already are left alone, also when a
    # file is missing or has another mode or owner
    host = hosts()
    host.run(*SETUP)
    for path in (MODPROBE_CONF, DRACUT_CONF):
        images = {kver: host.read(_image(kver)) for kver in (OLD, NEW)}
        host.build.remove(path)
        host.env.runner.calls.clear()
        plan = host.plan("setup-vfio")
        assert _changes(plan)[0] == ("file:" + path, "create")
        assert _planned(plan) == [NEW, OLD]
        txid = host.apply(*SETUP)
        assert host.images(txid) == {OLD: "skipped", NEW: "skipped"}
        assert host.built() == []
        assert {kver: host.read(_image(kver)) for kver in (OLD, NEW)} == images
    os.chmod(host.path(MODPROBE_CONF), 0o600)
    assert _changes(host.plan("setup-vfio"))[0] == ("file:" + MODPROBE_CONF, "update")
    host.run(*SETUP)
    assert stat.S_IMODE(os.lstat(host.path(MODPROBE_CONF)).st_mode) == 0o644
    assert not [each for each in _changes(host.plan("setup-vfio")) if each[0].startswith("file:")]
    lstat = host.env.hostfs.lstat
    monkeypatch.setattr(
        host.env.hostfs,
        "lstat",
        lambda path: _lstat_as_other(lstat, path) if path == DRACUT_CONF else lstat(path),
    )
    assert _changes(host.plan("setup-vfio"))[0] == ("file:" + DRACUT_CONF, "update")


def test_bluevm_vfio_apply_one_image(hosts):
    # Both files are current: only the image without the configuration is
    # built. An image that cannot be read is not taken for a good one.
    for data in (_plain(OLD), b"damaged", None):
        host = hosts()
        host.run(*SETUP)
        if data is None:
            host.build.remove(_image(OLD))
        else:
            host.build.write(_image(OLD), data, mode=0o600)
        host.env.runner.calls.clear()
        plan = host.plan("setup-vfio")
        assert _changes(plan) == [("initramfs:" + kver, "ensure") for kver in (NEW, OLD)]
        assert plan["backup_bytes"] == len(data or b"")
        txid = host.apply(*SETUP)
        assert host.built() == [OLD]
        assert host.images(txid) == {OLD: "applied", NEW: "skipped"}
        assert host.configured(OLD, NEW)
        host.run("rollback", txid, "--yes")
        assert host.read(_image(OLD)) == data
        assert host.read(MODPROBE_CONF) == CONFIG


def test_bluevm_vfio_apply_bound(hosts):
    # vfio-pci has the whole card already, so nothing has to be bound
    host = hosts()
    host.run(*SETUP)
    host.reboot()
    host.build.write(_image(OLD), _plain(OLD), mode=0o600)
    assert not [note for note in host.plan("setup-vfio")["notes"] if "Restart to bind" in note]
    assert _after(host.json(*SETUP)["result"]) == [PLUG_IN, *RESCUE_FIRST]
    assert host.configured(OLD, NEW)


def test_bluevm_vfio_apply_foreign_config(hosts):
    # Files of an earlier blueVM version or another card are replaced, and
    # come back
    old = "# Managed by bluevm-host\noptions vfio-pci ids=10de:1111\n"
    host = hosts(prepare=_write(MODPROBE_CONF, old))
    before = host.tree()
    plan = host.plan("setup-vfio")
    assert _changes(plan)[:2] == [
        ("file:" + MODPROBE_CONF, "update"),
        ("file:" + DRACUT_CONF, "create"),
    ]
    assert "-options vfio-pci ids=10de:1111\n" in plan["changes"][0]["diff"]
    txid = host.apply(*SETUP)
    step = host.record(txid)["steps"][2]
    assert step["before_sha256"] == getattr(vfio, "_sha256")(old)
    assert step["config_created"] is True
    host.run(*UNDO)
    assert host.tree() == before


def _cancels(host):
    return lambda: setattr(host.env, "cancel", signal.SIGINT)


def test_bluevm_vfio_cancel(hosts):
    # Ctrl-C while dracut runs takes effect when it has finished: between
    # two kernels, or after the last one
    for nth, built in ((1, [OLD]), (2, [OLD, NEW])):
        host = hosts()
        before = host.tree()
        host.env.faults = _Hook("runner:before", _cancels(host), nth, DRACUT)
        result = host.json(*SETUP, wanted=RESTORED)["result"]
        assert result["state"] == "failed-restored"
        assert host.built() == built
        assert host.tree() == before
    # Or between two backups, each of which can take seconds
    host = hosts()
    host.env.faults = _Hook("write", _cancels(host), path="*/initramfs/%s.img" % OLD)
    host.run(*SETUP, wanted=RESTORED)
    written = [each["path"] for each in host.env.faults.passed if each["point"] == "write"]
    assert not [path for path in written if path.endswith("/initramfs/%s.img" % NEW)]
    assert host.tree() == before


# What the failure of dracut for the second kernel says
FAILURES = {
    "before": r"dracut could not build IMAGE: .*dracut\[F\]: Creation of IMAGE\.tmp failed",
    "full": r"No space left on device",
    "rename": r"Move of IMAGE failed",
    "sync": r"dracut could not build IMAGE: it ended with status 1 and gave no reason\. It does",
    "module": r"IMAGE does not hold the module vfio-pci\. dracut wrote: .*installing 'vfio_pci'",
    "timeout": r"dracut could not build IMAGE: .*did not finish in time: Terminated",
    "timeout-copy": r"dracut could not build IMAGE: .*did not finish in time: Terminated +cp ",
    "killed": r"(?m)dracut could not build IMAGE: it was ended by the signal SIGKILL\.$",
}


@pytest.mark.parametrize("mode", FAILURES)
def test_bluevm_vfio_dracut_fails(hosts, mode):
    # The first kernel is done already. Everything comes back, byte for
    # byte, no temp image stays, and the next run works.
    host = hosts()
    before = host.tree()
    host.dracut(None, mode)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert result["state"] == "failed-restored"
    text = "\n".join(result["messages"])
    assert re.search(FAILURES[mode].replace("IMAGE", re.escape(_image(NEW))), text), text
    assert host.built() == [OLD, NEW]
    host.build.remove(fakes.FakeDracut.WORKDIR)
    assert host.tree() == before
    assert host.images(result["txid"]) == {OLD: "undone", NEW: "undone"}
    kernel = host.record(result["txid"])["steps"][2]["kernels"][1]
    assert (kernel["building"], kernel["regenerate"]) == (False, False)
    host.run(*SETUP)
    assert host.configured(OLD, NEW)


def test_bluevm_vfio_dracut_incomplete(hosts):
    # dracut exits 0 although it could not install the modprobe file; the
    # softdep in it is gone too, so the image is refused
    host = hosts()
    before = host.tree()
    host.dracut("item")
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    text = "\n".join(result["messages"])
    assert "%s does not hold %s." % (_image(OLD), MODPROBE_CONF) in text
    assert "dracut wrote: dracut-install: ERROR: installing '%s'" % MODPROBE_CONF in text
    assert host.tree() == before


# Files with omit_drivers, as (path, text), and the word that breaks vfio-pci
OMIT = "/etc/dracut.conf.d/10-omit.conf"
OMITTING = {
    "drill": (OMIT, 'omit_drivers+=" vfio "\n', "vfio"),
    "main-file": ("/etc/dracut.conf", "omit_drivers='nouveau irqbypass'\n", "irqbypass"),
    "package": (
        "/usr/lib/dracut/dracut.conf.d/50-site.conf",
        '# omit_drivers+=" iommufd "\nomit_drivers+=" sr_mod \\\n  vfio-pci-core " # old\n',
        "vfio-pci-core",
    ),
    "pattern": (OMIT, 'omit_drivers+=" iommu.* "\n', "iommu.*"),
}


@pytest.mark.parametrize("name", OMITTING)
def test_bluevm_vfio_omit_drivers(hosts, name):
    # drills-14: vfio-pci cannot load from an image without the module vfio,
    # so setup-vfio does not accept it, says why, and does so again
    path, content, word = OMITTING[name]
    host = hosts()
    host.build.write(path, content)
    before = host.tree()
    module = "iommufd" if name == "pattern" else word.replace("-", "_")
    for _run in range(2):
        messages = host.json(*SETUP, wanted=RESTORED)["result"]["messages"]
        assert (
            "The change failed: %s lacks modules that vfio-pci needs: %s. %s tells dracut to "
            "leave out %s. First remove %s from the omit_drivers line in %s. Then run the "
            "command again." % (_image(OLD), module, path, word, word, path)
        ) in messages
        assert host.tree() == before
    host.build.remove(path)
    host.run(*SETUP)
    host.reboot()
    assert host.binding()["status"] == "ok"


def test_bluevm_vfio_omit_drivers_harmless(hosts):
    # dracut does not leave out what force_drivers names, vfio-pci does not
    # need the others, and a file does not count with the name of another
    # one or without .conf: nothing is said about any of them
    host = hosts()
    host.build.write(OMIT, 'omit_drivers+=" vfio_pci vfio_iommu_type1 nouveau "\n')
    host.build.write("/etc/dracut.conf.d/20-other.conf", "")
    host.build.write("/usr/lib/dracut/dracut.conf.d/20-other.conf", 'omit_drivers+=" vfio "\n')
    host.build.write("/etc/dracut.conf.d/omit.conf.old", 'omit_drivers+=" vfio "\n')
    host.run(*SETUP)
    host.reboot()
    assert host.binding()["status"] == "ok"
    _take_away(host)
    for each in host.both():
        assert "omit_drivers" not in json.dumps(each.checks())


@pytest.mark.parametrize("removed", [True, False])
def test_bluevm_vfio_omit_drivers_undo(hosts, removed):
    # The same in a rollback that has to build the image of a new kernel
    # with early binding. It can end with and without the file: the next run
    # builds that image again only when that can help.
    host = _set_up(hosts)
    txid = host.apply(*REMOVE)
    _update(host)
    host.build.write(OMIT, 'omit_drivers+=" vfio "\n')
    messages = host.json(*UNDO, wanted=INCOMPLETE)["result"]["messages"]
    assert (
        "%s lacks modules that vfio-pci needs: vfio. %s tells dracut to leave out vfio. First "
        "remove vfio from the omit_drivers line in %s. Then run the command again."
        % (_image(NEWER), OMIT, OMIT)
    ) in "\n".join(messages)
    if removed:
        host.build.remove(OMIT)
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == ([NEWER] if removed else [])
    assert host.configured(OLD, NEW, NEWER)
    host.reboot()
    assert _drivers(host, RTX) == [VFIO if removed else "nouveau"]


def test_bluevm_vfio_dracut_output(hosts, monkeypatch):
    # dracut's stderr goes to the record; a line about an error is a
    # warning, except the one that a healthy run prints without a journal
    noise = "dracut[E]: No '/dev/log' or 'logger' included for syslog logging"
    said = {
        OLD: "\ndracut-install: ERROR: installing 'iscsi'\n" + noise + "\n\n",
        NEW: noise + "\ndracut[W]: No KEYMAP configured\n",
        NEWER: noise + "\n",
    }

    class Talking(fakes.FakeDracut):
        def __call__(self, argv, input_bytes):
            result = super().__call__(argv, input_bytes)
            return fakes.command_result(argv, 0, result.stdout, said[argv[3]])

    monkeypatch.setitem(fakes.SIMULATORS, "dracut", Talking)
    host = hosts(kernels=(OLD, NEW, NEWER))
    result = host.json(*SETUP)["result"]
    warning = (
        "dracut built %s but could not install everything: dracut-install: ERROR: installing "
        "'iscsi'" % _image(OLD)
    )
    assert [line for line in result["messages"] if "dracut built" in line] == [warning]
    assert not [line for line in result["messages"] if "/dev/log" in line]
    kernels = host.record(result["txid"])["steps"][2]["kernels"]
    assert {kernel["kver"]: kernel["output"] for kernel in kernels} == {
        OLD: "dracut-install: ERROR: installing 'iscsi'",
        NEW: "dracut[W]: No KEYMAP configured",
        NEWER: None,
    }
    lines = host.run("history", result["txid"])
    assert "%s: dracut wrote: dracut-install: ERROR: installing 'iscsi'" % OLD in lines
    assert NEWER + ":" not in [line.strip() for line in lines.splitlines()]
    # Of a long output the end is kept
    said[OLD] = "a" * 700 + "\ndracut[E]: the reason\n"
    host = hosts()
    txid = host.apply(*SETUP)
    output = host.record(txid)["steps"][2]["kernels"][0]["output"]
    assert output.startswith("...aaa")
    assert output.endswith("aaa; dracut[E]: the reason")
    assert len(output) == 603
    assert getattr(vfio, "_one_line")(["a" * 598, ""]) == "a" * 598 + "; "


EXITED = "/usr/bin/dracut --force %s %s exited with status 1: " % (_image(OLD), OLD)


def test_bluevm_vfio_escape_advice():
    # The kernel compares the name with the underscore, and check knows the
    # start by the same argument
    words = vfio.escape_advice().split('"')
    assert vfio._blacklisted(["quiet", words[1]])  # pylint: disable=protected-access
    assert words[3] == "linux"


@pytest.mark.parametrize(
    ("status", "said", "wanted"),
    [
        (
            1,
            "",
            "it ended with status 1 and gave no reason. It does that when the new image did not "
            "reach the disk completely.",
        ),
        (-signal.SIGHUP, "", "it was ended by the signal SIGHUP."),
        (
            -signal.SIGTERM,
            "Terminated   cp a b\n",
            "it was ended by the signal SIGTERM. dracut wrote: Terminated   cp a b",
        ),
        (1, "a\n b\n", EXITED + "a; b"),
        (1, "a" * 700 + "\n" + "b" * 300, EXITED + "..." + "a" * 298 + "; " + "b" * 300),
    ],
)
def test_bluevm_vfio_dracut_failure_text(hosts, status, said, wanted):
    # Only a dracut that ended by itself without a word says that the image
    # did not reach the disk. The line that means nothing is no reason, and
    # of the hundred lines about a full disk the end is enough.
    host = hosts()
    noise = "dracut[E]: No '/dev/log' or 'logger' included for syslog logging\n"
    host.env.runner.handlers["dracut"] = lambda argv, _input: fakes.command_result(
        argv, status, "", noise + said
    )
    messages = host.json(*SETUP, wanted=RESTORED)["result"]["messages"]
    assert "The change failed: dracut could not build %s: %s" % (_image(OLD), wanted) in messages


def _after_dracut(points, kver, count=4):
    """The fault points after each call of dracut for ``kver``"""
    call = ("runner:after", "/usr/bin/dracut --force %s %s" % (_image(kver), kver))
    passed = [(point.point, point.path) for point in points]
    return [passed[at + 1 :][:count] for at, point in enumerate(passed) if point == call]


def test_bluevm_vfio_image_on_disk(hosts):
    # dracut syncs its images only where systemd runs. Every new image is on
    # disk before the record says so, also in a rollback.
    def on_disk(kver):
        image, record = _image(kver), txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME
        points = [(point, image) for point in ("open-parent", "fsync", "fsync-dir")]
        return points + [("open-parent", record)]

    host = hosts()
    before = host.tree()
    txid = json.loads(fakes.run_cli(_copies(host)(), [*SETUP, "--json"])[1])["result"]["txid"]
    points = fakes.run_points(_copies(host), SETUP)
    for kver in (OLD, NEW):
        assert _after_dracut(points, kver) == [on_disk(kver)]
        for point in ("fsync", "fsync-dir"):
            failed = Host(_copies(host)())
            failed.env.faults = fakes.FaultPlan().at(point, 1, _image(kver))
            failed.run(*SETUP, wanted=RESTORED)
            assert failed.tree() == before
    assert host.apply(*SETUP) == txid
    _update(host)
    undo = ("rollback", txid, "--yes")
    assert _after_dracut(fakes.run_points(_copies(host), undo), NEWER) == [on_disk(NEWER)]
    host.env.faults = fakes.FaultPlan().at("fsync", 1, _image(NEWER))
    result = host.json(*undo, wanted=INCOMPLETE)["result"]
    assert result["manual_steps"][0] == "sudo dracut --force %s %s" % (_image(NEWER), NEWER)
    host.run(*undo)
    assert not host.configured(OLD, NEW, NEWER)


@pytest.mark.parametrize("deletes", [True, False])
def test_bluevm_vfio_no_new_image(hosts, monkeypatch, deletes):
    # dracut says that all is well, but there is no image, or the old one
    class Lying(fakes.FakeDracut):
        def __call__(self, argv, input_bytes):
            if deletes:
                os.unlink(os.path.join(self.env.root, argv[2].lstrip("/")))
            return fakes.command_result(argv)

    monkeypatch.setitem(fakes.SIMULATORS, "dracut", Lying)
    host = hosts()
    before = host.tree()
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    text = "dracut made no %s." if deletes else "%s does not hold " + MODPROBE_CONF
    assert text % _image(OLD) in " ".join(result["messages"])
    assert "dracut wrote" not in " ".join(result["messages"])
    assert host.tree() == before


def test_bluevm_vfio_image_changes(hosts):
    # Another program writes to an image that has its backup already; its
    # version stays
    host = hosts()
    host.env.faults = _Hook(
        "runner:after", lambda: host.build.write(_image(NEW), b"another", mode=0o600), path=DRACUT
    )
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "%s was changed by another program." % _image(NEW) in " ".join(result["messages"])
    assert host.built() == [OLD, NEW]
    # Nobody knows what is in it, so it is built again without early binding
    assert not host.configured(OLD, NEW)
    assert host.read(_image(OLD)) == _plain(OLD)

    # The same after blueVM built it: found by the final verification
    host = hosts()
    host.env.faults = _Hook(
        "runner:after",
        lambda: host.build.write(_image(OLD), _plain("another"), mode=0o600),
        2,
        DRACUT,
    )
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "%s was changed by another program." % _image(OLD) in " ".join(result["messages"])
    # That image has no early binding, as the restored files say: it stays
    assert host.read(_image(OLD)) == _plain("another")
    assert host.read(_image(NEW)) == _plain(NEW)
    assert host.images(result["txid"]) == {OLD: "undone", NEW: "undone"}


#############################
# Other builders, leftovers #
#############################

BUSY = (
    "Another dracut or kernel-install is still running, so blueVM left the initramfs images "
    "alone. Wait until 'pgrep -x dracut' and 'pgrep -x kernel-install' print nothing, then run "
    "'sudo bluevm-host rollback %s' again."
)
# The step of the images is the last one of setup-vfio and of remove-vfio
UNDO_IMAGES = "undo:2:undo"


def _starts_dracut(host):
    return lambda: host.build.write("/proc/4242/comm", "dracut\n")


def _busy_builder(host, seconds=None, comm="dracut", kver=NEW):
    """
    An administrator's build of the image of ``kver`` starts now; it ends
    after ``seconds`` of fake time, or never
    """
    host.build.write("/proc/4242/comm", comm + "\n")
    host.build.leftover(kver, 0, host.env.clock.next, b"half of another build")
    if seconds is None:
        return
    clock = host.env.monotonic
    end = clock() + seconds

    def sleep(duration):
        # Nothing of blueVM's undo may happen before this
        assert host.read(_image(kver) + ".tmp") == b"half of another build"
        clock.sleep(duration)
        if clock() >= end and host.read("/proc/4242/comm"):
            host.build.remove("/proc/4242")
            host.build.remove(_image(kver) + ".tmp")

    host.env.sleep = sleep


def _removes_leftover(kver):
    path = _image(kver) + ".tmp"
    return "pgrep -x dracut || sudo rm -f %s" % path


@pytest.mark.parametrize("command", ["restore", "rollback"])
def test_bluevm_vfio_undo_waits(hosts, command):
    # R1-SEC-NF-03: no lock stops the dracut of an administrator. The undo
    # waits for it at most 300 s and touches nothing until it has ended.
    def run(seconds):
        host = hosts()
        before = host.tree()
        if command == "rollback":
            argv = ("rollback", host.apply(*SETUP), "--yes")
        else:
            argv = SETUP
            host.dracut(None, "before")
        host.env.faults = _Hook(UNDO_IMAGES, lambda: _busy_builder(host, seconds))
        host.env.runner.calls.clear()
        return host, before, argv

    host, before, argv = run(30)
    wanted = hostcli.EXIT_OK if command == "rollback" else RESTORED
    host.run(*argv, wanted=wanted)
    assert host.env.monotonic.slept == [1] * 30
    assert host.tree() == before

    # One that never ends: the images stay as they are, with its temp file
    host, before, argv = run(None)
    result = host.json(*argv, wanted=INCOMPLETE)["result"]
    assert host.env.monotonic.slept == [1] * 300
    txid = result["txid"]
    assert result["state"] == ("rollback-failed" if command == "rollback" else "restore-failed")
    assert BUSY % txid in " ".join(result["messages"])
    assert host.images(txid) == {OLD: "undo-failed", NEW: "undo-failed"}
    assert host.read(_image(NEW) + ".tmp") == b"half of another build"
    assert host.configured(OLD)
    assert host.built() == ([] if command == "rollback" else [OLD, NEW])
    # The files are back; the images have their commands
    assert host.read(MODPROBE_CONF) is None
    steps = result["manual_steps"]
    directory = txn.TxStore.txdir(txid) + "/initramfs/"
    restores = "sudo cp -T %s%s.img /boot/initramfs-%s.img"
    restores += " && sudo restorecon /boot/initramfs-%s.img"
    kvers = (NEW, OLD) if command == "rollback" else (OLD,)
    assert steps == [_removes_leftover(NEW)] + [
        restores % (directory, kver, kver, kver) for kver in kvers
    ] + ["sudo bluevm-host rollback " + txid]
    # When it has ended, the rollback finishes the work
    host.build.remove("/proc/4242")
    host.build.remove(_image(NEW) + ".tmp")
    host.run("rollback", txid, "--yes")
    assert host.tree() == before
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}


def test_bluevm_vfio_undo_waits_first(hosts):
    # A kernel-install that still runs when the undo comes to the images:
    # the kernel that it adds has the configuration in its image
    host = hosts()
    txid = host.apply(*SETUP)
    clock = host.env.monotonic

    def sleep(duration):
        clock.sleep(duration)
        if len(clock.slept) == 30:
            _update(host)
            host.build.remove("/proc/4242")

    def start():
        host.build.write("/proc/4242/comm", "kernel-install\n")

    host.env.faults = _Hook(UNDO_IMAGES, start)
    host.env.sleep = sleep
    host.run("rollback", txid, "--yes")
    assert clock.slept == [1] * 30
    assert host.images(txid)[NEWER] == "undone"
    assert not host.configured(OLD, NEW, NEWER)
    # grubby writes boot entries, no images
    host = hosts()
    txid = host.apply(*SETUP)
    grubby = _write("/proc/4242/comm", "grubby\n")
    host.env.faults = _Hook(UNDO_IMAGES, lambda: grubby(host.build))
    host.run("rollback", txid, "--yes")
    assert host.env.monotonic.slept == []


def test_bluevm_vfio_undo_waits_once(hosts):
    # The 300 seconds are for the whole undo, not for each image
    host = hosts(kernels=(OLDEST, OLD, NEW))
    txid = host.apply(*SETUP)
    waits = []

    def busy_again(kver):
        _busy_builder(host, 200, comm="kernel-install", kver=kver)
        waits.append(kver)

    class Twice(fakes.FaultPlan):
        def hit(self, point, path, env):
            if point == UNDO_IMAGES and not waits:
                busy_again(NEW)
            if point == "rename" and path == _image(NEW) and len(waits) == 1:
                busy_again(OLDEST)
            super().hit(point, path, env)

    host.env.faults = Twice()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert BUSY % txid in " ".join(result["messages"])
    assert waits == [NEW, OLDEST]
    assert len(host.env.monotonic.slept) == 300
    assert host.images(txid) == {OLDEST: "undo-failed", OLD: "undo-failed", NEW: "undone"}
    assert not host.configured(NEW)
    assert host.configured(OLDEST, OLD)


@pytest.mark.parametrize("start", [UNDO_IMAGES, "undo:2:after-undo-all"])
def test_bluevm_vfio_undo_gives_up(hosts, start):
    # The builder ends just after the undo stopped waiting for it: that is
    # no reason to say nothing about it, nor to say it for every image
    host = hosts()
    txid = host.apply(*SETUP)
    restored = start != UNDO_IMAGES
    waiting = {NEWER, NEWEST} if restored else {OLD, NEW}
    for kver in (NEWER, NEWEST) if restored else ():
        _update(host, kver)

    class Ends(fakes.FaultPlan):
        saves = None

        def hit(self, point, path, env):
            if point == start:
                _busy_builder(host)
                self.saves = 0
            elif self.saves is not None and point == "rename" and path.endswith("/record.json"):
                self.saves += 1
                if self.saves == (2 if restored else 1):
                    host.build.remove("/proc/4242")
            super().hit(point, path, env)

    host.env.faults = Ends()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert " ".join(result["messages"]).count(BUSY % txid) == 1
    failed = {kver for kver, status in host.images(txid).items() if status == "undo-failed"}
    assert failed == waiting
    assert host.configured(*waiting)
    host.env.faults = fakes.FaultPlan()
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, *waiting)


def test_bluevm_vfio_undo_busy_late(hosts):
    # Another dracut that starts when everything is back already can still
    # replace an image at its end: the last look at the images waits for it
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    host.env.faults = _Hook("undo:2:verify", lambda: _busy_builder(host, 30))
    host.run("rollback", txid, "--yes")
    assert host.env.monotonic.slept == [1] * 30
    assert host.tree() == before
    host = hosts()
    txid = host.apply(*SETUP)
    host.env.faults = _Hook("undo:2:verify", lambda: _busy_builder(host))
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert BUSY % txid in " ".join(result["messages"])
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_undo_busy_leftover(hosts):
    # Its temp image is not swept while it runs, however old that is
    host = hosts()
    txid = host.apply(*SETUP)
    host.env.clock.advance(3600)

    def build():
        host.build.write("/proc/4242/comm", "dracut\n")
        host.build.leftover(NEW, 600, host.env.clock.next)

    host.env.faults = _Hook(UNDO_IMAGES, build)
    host.run("rollback", txid, "--yes", wanted=INCOMPLETE)
    assert host.read(_image(NEW) + ".tmp") is not None


def test_bluevm_vfio_apply_busy(hosts):
    # A build that starts after the plan was made: the step fails before
    # the first image is touched, and an old temp image stays as well
    host = hosts()
    host.build.leftover(NEW, 3600, host.env.clock.next)
    before = host.tree()

    host.env.faults = _Hook("rename", _starts_dracut(host), path=DRACUT_CONF)
    host.env.sleep = lambda _seconds: host.build.remove("/proc/4242")
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert result["messages"][0] == (
        "The change failed: dracut is changing packages or boot files; wait until it finishes, "
        "then run the command again."
    )
    assert host.built() == []
    assert host.tree() == before


def test_bluevm_vfio_verify_waits(hosts):
    # A build of somebody else that runs when blueVM's are done can still
    # delete or replace an image: the verification waits for it, and looks
    # again. After 300 s it gives up.
    def replaced(host):
        host.build.write(_image(OLD), _plain("another"), mode=0o600)

    for seconds, action in ((20, None), (20, replaced), (None, None)):
        host = hosts()
        clock = host.env.monotonic

        def sleep(duration, host=host, clock=clock, seconds=seconds, action=action):
            clock.sleep(duration)
            if len(clock.slept) == (seconds or 310):
                host.build.remove("/proc/4242")
                if action is not None:
                    action(host)

        host.env.sleep = sleep
        host.env.faults = _Hook("runner:after", _starts_dracut(host), 2, DRACUT)
        if (seconds, action) == (20, None):
            host.run(*SETUP)
            assert clock.slept == [1] * 20
            assert host.configured(OLD, NEW)
            continue
        result = host.json(*SETUP, wanted=RESTORED)["result"]
        text = " ".join(result["messages"])
        if action is not None:
            assert "%s was changed by another program." % _image(OLD) in text
            assert host.read(_image(OLD)) == _plain("another")
        else:
            assert "Another dracut or kernel-install is still writing initramfs images." in text
            assert clock.slept == [1] * 310
            assert host.read(_image(OLD)) == _plain(OLD)
        assert host.read(_image(NEW)) == _plain(NEW)


def test_bluevm_vfio_verify_skipped(hosts):
    # The image of NEW holds the configuration already, so it is skipped.
    # Somebody replaces it while that of OLD is built.
    host = hosts()
    host.run(*SETUP)
    _put_image(host.build, OLD, _plain(OLD))
    replaces = _write(_image(NEW), _plain("another"), 0o600)
    host.env.faults = _Hook("runner:after", lambda: replaces(host.build), path=DRACUT)
    host.env.runner.calls.clear()
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "%s was changed by another program." % _image(NEW) in " ".join(result["messages"])
    # The undo cannot bring back what it has no backup of, but builds it
    assert host.built() == [OLD, NEW]
    assert host.read(_image(OLD)) == _plain(OLD)
    assert host.configured(NEW)


def test_bluevm_vfio_verify_cancel(hosts):
    # Ctrl-C ends the wait of the verification, and a second one not that
    # of the undo
    host = hosts()
    before = host.tree()
    clock, phases = host.env.monotonic, []

    def sleep(duration):
        clock.sleep(duration)
        phases.append(host.env.phase)
        if len(phases) in (5, 10):
            host.env.cancel = signal.SIGTERM
        if len(phases) == 25:
            host.build.remove("/proc/4242")

    host.env.sleep = sleep
    host.env.faults = _Hook("runner:after", _starts_dracut(host), 2, DRACUT)
    host.run(*SETUP, wanted=RESTORED)
    assert phases == ["apply"] * 5 + ["undo"] * 20
    assert host.tree() == before


@pytest.mark.parametrize(
    "now", [fakes.FIXED_NOW, fakes.FIXED_NOW.replace(year=fakes.FIXED_NOW.year + 10)]
)
@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_sweep(hosts, command, now):
    # SEC-03: temp images that interrupted runs left only fill /boot. The
    # age comes from the fake clock (R2-tests-NF-B).
    def prepare(build):
        build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
        build.leftover(OLDEST, 61, now, b"o" * 100)
        build.leftover(OLD, 59, now, b"y" * 200)
        build.leftover(NEW, 86400, now, b"n" * 300)

    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False, prepare=prepare)
    host.env.clock.hold(now)
    note = (
        "The leftover %s.tmp (0.0 MiB) of an interrupted dracut run is removed before the first "
        "rebuild"
    )
    for each in host.both():
        notes = each.plan(command)["notes"]
        assert [line for line in notes if "leftover" in line.lower()] == [
            note % _image(NEW),
            note % _image(OLDEST),
        ]
    order = []

    class Order(fakes.FaultPlan):
        def hit(self, point, path, env):
            if point == "runner:before" and "dracut" in path or (path or "").endswith(".tmp"):
                order.append((point, path.split()[-1]))
            super().hit(point, path, env)

    host.env.faults = Order()
    txid = host.apply(command, "--yes")
    assert host.read(_image(OLDEST) + ".tmp") is None
    assert host.read(_image(NEW) + ".tmp") is None
    # The fallback of setup-vfio is not built, but swept like the others
    assert host.built() == ([OLD, NEW] if command == "setup-vfio" else [OLD, OLDEST, NEW])
    builds = [index for index, item in enumerate(order) if item[0] == "runner:before"]
    assert {item[1] for item in order[: builds[0]]} == {
        _image(kver) + ".tmp" for kver in (NEW, OLDEST)
    }
    [step] = [step for step in host.record(txid)["steps"] if step["kind"] == "initramfs"]
    assert step["leftovers"] == [
        {
            "path": _image(NEW) + ".tmp",
            "size": 300,
            "mtime": int(now.timestamp()) - 86400,
        },
        {"path": _image(OLDEST) + ".tmp", "size": 100, "mtime": int(now.timestamp()) - 61},
    ]
    lines = host.run("history", txid)
    assert "Removed %s.tmp (0.0 MiB), left by an interrupted dracut run" % _image(NEW) in lines


def test_bluevm_vfio_sweep_leaves(hosts):
    # Only regular files of root are dracut's
    now = fakes.FIXED_NOW

    def prepare(build):
        build.symlink(_image(OLD) + ".tmp", "/etc/machine-id")
        build.mkdir(_image(NEW) + ".tmp")

    host = hosts(prepare=prepare)
    host.env.clock.hold(now)
    assert not [line for line in host.plan("setup-vfio")["notes"] if "eftover" in line]
    assert vfio.find_leftover(host.env, _image(OLD)) is None
    assert vfio.find_leftover(host.env, _image(NEW)) is None
    path = host.build.leftover(NEWER, 3600, now)
    found = vfio.find_leftover(host.env, _image(NEWER))
    assert (found.path, found.size) == (path, len(b"half an image"))
    assert repr(found) == "<Leftover %s>" % path
    host.env.trusted_uid = os.getuid() + 1
    assert vfio.find_leftover(host.env, _image(NEWER)) is None


def test_bluevm_vfio_sweep_nothing_to_do(hosts):
    # No step runs, so the line gives the command
    host = hosts()
    host.run(*SETUP)
    host.reboot()
    path = host.build.leftover(OLD, 3600, host.env.clock.next)
    line = "Leftover %s (0.0 MiB) of an interrupted dracut run; remove it with: " % path
    assert host.run(*SETUP) == "%s\n%s%s\n" % (NOTHING, line, _removes_leftover(OLD))
    host.run(*REMOVE)
    assert host.read(path) is None
    host.build.leftover(OLD, 5, host.env.clock.next)
    assert host.run(*REMOVE) == "%s\n%s%s\n" % (NOTHING, line, _removes_leftover(OLD))
    assert host.read(path) is not None


def test_bluevm_vfio_undo_leftovers(hosts):
    # Rule 6: the temp image of blueVM's own call goes whatever its age. Of
    # those of others the undo removes what is newer than the change and old
    # enough, for the kernels in the record, and names the rest. A kernel
    # whose image has to be built again is in the record by then.
    host = hosts(kernels=(OLDEST, OLD, NEW))
    txid = host.apply(*SETUP)
    _update(host, NEWEST)
    now = host.env.clock.next + datetime.timedelta(hours=1)
    host.env.clock.hold(now)
    host.build.leftover(OLDEST, 61, now)
    host.build.leftover(NEWEST, 61, now)
    host.build.leftover(OLD, 59, now)
    created = datetime.datetime.fromisoformat(host.record(txid)["created"])
    host.build.leftover(NEW, (now - created).total_seconds() + 60, now)
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    host.build.leftover(NEWER, 61, now)
    result = host.json("rollback", txid, "--yes")["result"]
    assert host.read(_image(OLDEST) + ".tmp") is None
    for kver in (OLD, NEW, NEWER):
        line = "%s.tmp was left by another dracut run; remove it with: %s"
        assert line % (_image(kver), _removes_leftover(kver)) in result["messages"]
        assert host.read(_image(kver) + ".tmp") is not None
    assert not [line for line in result["messages"] if OLDEST in line or NEWEST in line]
    assert not host.configured(OLDEST, OLD, NEW, NEWER, NEWEST)


def test_bluevm_vfio_own_leftover(hosts):
    # S-R2-02: a crash right after the killed dracut call, whose temp image
    # is a second old. The record says that the call was started.
    host = hosts()
    before = host.tree()
    host.dracut(None, "timeout-copy")
    # The timeout is raised inside the Runner, so crash at the next point
    host = _crash(host, SETUP, UNDO_IMAGES)
    [txid] = fakes.txid_dirs(host.env.root)
    assert host.images(txid) == {OLD: "applied", NEW: "applying"}
    assert host.read(_image(NEW) + ".tmp").startswith(fakes.FakeImage.CUT)
    # It is found and removed only after an administrator's build has ended
    host.env.faults = _Hook(UNDO_IMAGES, lambda: _busy_after(host, 30))
    host.run("rollback", txid, "--yes")
    assert host.env.monotonic.slept == [1] * 30
    assert host.tree() == before


def _busy_after(host, seconds):
    """A build of an image that blueVM does not know, for ``seconds`` of fake time"""
    host.build.write("/proc/4242/comm", "dracut\n")
    clock = host.env.monotonic
    end = clock() + seconds

    def sleep(duration):
        assert host.read(_image(NEW) + ".tmp") is not None
        clock.sleep(duration)
        if clock() >= end:
            host.build.remove("/proc/4242")

    host.env.sleep = sleep


def test_bluevm_vfio_no_image_before(hosts):
    # A kernel without an image gets one; dracut builds it under its own
    # name, so an interrupted build leaves a part of it there, which the
    # undo removes (rule 4), or nothing at all, which needs no label
    for mode in (None, "timeout-copy", "killed", "before"):
        host = hosts(selinux="enforcing", prepare=lambda build: build.remove(_image(NEW)))
        before = host.tree()
        host.dracut(None, mode)
        result = host.json(*SETUP, wanted=RESTORED if mode else 0)["result"]
        if mode is None:
            assert host.images(result["txid"]) == {OLD: "applied", NEW: "applied"}
            assert host.configured(OLD, NEW)
            preview = host.run("rollback", "--last", "--dry-run")
            assert "Remove %s (there was none before the change)" % _image(NEW) in preview
            host.run(*UNDO)
        host.build.remove(fakes.FakeDracut.WORKDIR)
        assert host.tree() == before
    # Also when the crash comes before the undo
    host = hosts(prepare=lambda build: build.remove(_image(NEW)))
    before = host.tree()
    host.dracut(None, "timeout-copy")
    host = _crash(host, SETUP, UNDO_IMAGES)
    assert host.read(_image(NEW)).startswith(fakes.FakeImage.CUT)
    host.run(*UNDO)
    assert host.tree() == before


##############################
# /boot as GRUB will read it #
##############################


def _watched(host, *argv, wanted=hostcli.EXIT_OK, late=()):
    """
    Run a command; no new file may come to /boot while one that GRUB reads
    is not at its final place, and at the end none is late
    """
    host.env.faults = fakes.GrubPlan(host.env, late)
    result = host.json(*argv, wanted=wanted)["result"]
    assert host.env.faults.wrong == []
    assert host.env.filesystems.late() == []
    return result


def test_bluevm_vfio_boot_settled(hosts):
    # Without a freeze in between, the copy for one kernel can get the
    # blocks of the image that the copy before it replaced
    host = hosts(kernels=(OLDEST, OLD, NEW))
    before = host.tree()
    _watched(host, *SETUP)
    # dracut froze /boot itself
    assert host.env.filesystems.calls == []
    _watched(host, *UNDO)
    assert host.tree() == before
    assert host.env.filesystems.calls.count(("freeze", "/boot")) >= 3
    _watched(host, *SETUP)
    _watched(host, *REMOVE)
    _watched(host, *UNDO)
    assert host.configured(OLDEST, OLD, NEW)
    # An image that blueVM removes, and one that dracut builds in its place
    host = hosts(prepare=_no_image)
    _watched(host, *SETUP)
    _update(host)
    _watched(host, *UNDO)
    assert host.read(_image(OLD)) is None
    assert not host.configured(NEW, NEWER)


@pytest.mark.parametrize("mode", [mode for mode in FAILURES if mode != "module"])
def test_bluevm_vfio_boot_settled_failed(hosts, mode):
    # A dracut that failed may have replaced the image without its freeze
    host = hosts(kernels=(OLDEST, OLD, NEW))
    before = host.tree()
    host.dracut(None, None, mode)
    _watched(host, *SETUP, wanted=RESTORED)
    host.build.remove(fakes.FakeDracut.WORKDIR)
    assert host.tree() == before
    # The same when an undo has to build an image
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.dracut(mode)
    _watched(host, "rollback", txid, "--yes", wanted=INCOMPLETE)
    _watched(host, "rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, NEWER)


@pytest.mark.parametrize("point", ["freeze", "thaw"])
def test_bluevm_vfio_boot_settled_killed(hosts, point):
    # An undo that was killed between the rename and the thaw; the next one
    # finds the image back and must freeze /boot all the same
    host = hosts(kernels=(OLDEST, OLD, NEW))
    before = host.tree()
    txid = host.apply(*SETUP)
    points = fakes.run_points(_copies(host), UNDO)
    images = [each.path for each in points if each.point == point]
    images = [path for path in dict.fromkeys(images) if path.endswith(".img")]
    assert len(images) == 3
    for image in images:
        nth = len([each for each in points if (each.point, each.path) == (point, image)])
        killed = _crash(Host(_copies(host)()), UNDO, point, nth, image)
        _watched(killed, "rollback", txid, "--yes", late=[image])
        assert killed.tree() == before


def test_bluevm_vfio_boot_settled_order(hosts):
    # Right after the rename is on disk, and before the record says that the
    # image is back
    host = hosts(kernels=(NEW,), rescue=False)
    txid = host.apply(*SETUP)
    record = txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME
    points = [(each.point, each.path) for each in fakes.run_points(_copies(host), UNDO)]
    start = points.index(("rename", _image(NEW)))
    end = points.index(("rename", record), start)
    names = [point for point, path in points[start:end] if path == _image(NEW)]
    assert names[:5] == ["rename", "fsync-dir", "freeze", "thaw", "thawed"]


def test_bluevm_vfio_boot_stays_frozen(hosts):
    # Every image fails for this one reason, also the one that dracut would
    # have to build, and the reader is told once what to do
    host = hosts(kernels=(OLDEST, OLD, NEW))
    txid = host.apply(*SETUP)
    _update(host)
    host.env.filesystems.errors["thaw"] = [errno.EIO]
    host.env.runner.calls.clear()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    text = "\n".join(result["messages"])
    assert text.count("/boot stays frozen, so no program can write there: ") == 1
    assert text.count("Run 'sudo fsfreeze -u /boot' before anything else.") == 1
    assert result["manual_steps"][0] == "sudo fsfreeze -u /boot"
    assert host.built() == []


######################
# Failed and crashed #
######################


def test_bluevm_vfio_restore_fails(hosts):
    # The image cannot be written back: exit 7, and the command that does it
    # by hand. A damaged backup is never named: dracut builds the image.
    command = (
        "sudo cp -T /var/lib/bluevm/transactions/{txid}/initramfs/{kver}.img "
        "/boot/initramfs-{kver}.img && sudo restorecon /boot/initramfs-{kver}.img"
    )
    host = hosts()
    before = host.tree()
    host.dracut(None, "sync")
    host.env.faults = fakes.FaultPlan().at("rename", 1, _image(NEW))
    result = host.json(*SETUP, wanted=INCOMPLETE)["result"]
    txid = result["txid"]
    assert result["state"] == "restore-failed"
    assert result["manual_steps"] == [
        command.format(txid=txid, kver=NEW),
        "sudo bluevm-host rollback " + txid,
    ]
    assert host.images(txid) == {OLD: "undone", NEW: "undo-failed"}
    assert host.read(_image(OLD)) == _plain(OLD)
    [problem] = [each for each in host.checks("setup-transactions") if each["status"] == "error"]
    assert txid in problem["title"]
    host.env.faults = fakes.FaultPlan()
    host.run("rollback", txid, "--yes")
    assert host.tree() == before

    host = hosts()
    host.dracut(None, "sync")

    def damage():
        [txid] = fakes.txid_dirs(host.env.root)
        backup = txn.TxStore.txdir(txid) + "/initramfs/%s.img" % NEW
        host.build.write(backup, b"damaged", mode=0o600)

    host.env.faults = _Hook(UNDO_IMAGES, damage)
    result = host.json(*SETUP, wanted=INCOMPLETE)["result"]
    txid = result["txid"]
    assert "initramfs/%s.img is missing or damaged." % NEW in " ".join(result["messages"])
    assert result["manual_steps"] == [
        "sudo dracut --force %s %s" % (_image(NEW), NEW),
        "sudo bluevm-host rollback " + txid,
    ]
    # The backup does not get better, so a rollback alone cannot help
    again = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert again["manual_steps"] == result["manual_steps"]
    # After that command it only has to look
    host.build.write(_image(NEW), _plain("by hand"), mode=0o600)
    assert _preview(host, txid)[_image(NEW)][:2] == ("update", {"undo": "rebuild"})
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.read(_image(NEW)) == _plain("by hand")
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}


def _copies(host):
    """A make() that gives an env over a copy of this host as it is now"""
    frozen = fakes.freeze(host.env)
    source = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
    os.rename(frozen, source)

    def make():
        path = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(frozen)), "root")
        shutil.copytree(source, path, symlinks=True)
        return fakes.recover(path)

    return make


def _without_bookkeeping(points, txid):
    """
    test_bluevm_txn.py has a crash at every point inside the writes of
    record.json and of the journal; here one after each of them is enough
    """
    paths = (txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME, txn.JOURNAL)
    return [each for each in points if each.path not in paths or each.point == "fsync-dir"]


@pytest.mark.parametrize("run", fakes.CrashMatrix.RUNS)
@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_crash_matrix(hosts, monkeypatch, command, run):
    # T-05, T-NF-05: a crash at every point of the command, of its restore
    # and of its rollback
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", hostcli.CHECK_PROVIDERS[:1])
    host = hosts()
    if command == "remove-vfio":
        host.run(*SETUP)
        host.reboot()
    matrix = fakes.SinglePassMatrix(_copies(host), [command, "--yes"], OTHER)
    points = _without_bookkeeping(matrix.points(run), matrix.txid)
    passed = {(point.point, point.path) for point in points}
    directory = txn.TxStore.txdir(matrix.txid) + "/initramfs/"
    for kver in (OLD, NEW):
        if run == "apply":
            dracut = "/usr/bin/dracut --force %s %s" % (_image(kver), kver)
            assert {("runner:before", dracut), ("runner:after", dracut)} <= passed
            assert ("rename", "%s%s.img" % (directory, kver)) in passed
        else:
            names = ("rename", "freeze", "thaw", "thawed")
            assert {(name, _image(kver)) for name in names} <= passed
    if run != "apply":
        wanted = {
            "undo:%d:%s" % (index, name)
            for index in range(3)
            for name in ("undo", "undone", "verify")
        }
        assert wanted | {"undo:2:after-undo-all"} <= {point.point for point in points}
    assert matrix.check_all(run, points) > 25


def _resumed(host, argv, wanted, txid, expected):
    """
    Crash at every point of the undo in a run of ``argv``, and finish it with
    a rollback, which must end with the tree ``expected``
    """
    make = _copies(host)
    points = [
        point
        for point in fakes.run_points(make, argv, wanted)
        if point.window == "open" and point.point.startswith("undo:") or point.phase == "undo"
    ]
    copies = fakes.crash_copies(make, argv, _without_bookkeeping(points, txid))
    assert len(copies) > 10
    for _point, root in copies:
        crashed = Host(fakes.recover(root))
        if fakes.record_state(root, txid) in txn.OPEN_STATES:
            for each in crashed.both():
                assert each.binding()["title"] == UNFINISHED % txid, _point
            crashed.run("rollback", txid, "--yes")
        crashed.build.remove(fakes.FakeDracut.WORKDIR)
        assert crashed.tree() == expected, _point
        shutil.rmtree(os.path.dirname(root))


@pytest.mark.parametrize("mode", ["rename", "sync", "timeout-copy", "killed"])
def test_bluevm_vfio_crash_after_failure(hosts, mode):
    # dracut failed for the second kernel and left its image missing, or a
    # temp file; then the computer crashes during the undo
    host = hosts()
    before = host.tree()
    host.dracut(None, mode)
    txid = json.loads(fakes.run_cli(_copies(host)(), [*SETUP, "--json"])[1])["result"]["txid"]
    _resumed(host, SETUP, RESTORED, txid, before)


####################
# After the change #
####################


def _update(host, kver=NEWER):
    """A kernel update: dracut builds the new image from the files that are there now"""
    host.build.kernel(kver, mtime=int(host.env.clock().timestamp()))
    image, _errors = fakes.FakeDracut(host.env).build(kver)
    _put_image(host.build, kver, image.to_bytes())


def _preview(host, *argv):
    """The changes of a rollback --dry-run as {target: (action, params, summary)}"""
    changes = host.plan("rollback", *(argv or ("--last",)))["changes"]
    found = {
        change["target"]: (change["action"], change["params"], change["summary"])
        for change in changes
    }
    assert len(found) == len(changes)
    return found


def test_bluevm_vfio_added_after_setup(hosts):
    # S-NF-04: a kernel that was installed after setup-vfio has the
    # configuration in its image, so the rollback builds that image again.
    # The rescue image is never touched.
    host = hosts()
    txid = host.apply(*SETUP)
    host.reboot()
    _update(host)
    assert host.configured(OLD, NEW, NEWER)
    assert _preview(host)[_image(NEWER)] == (
        "update",
        {"undo": "rebuild"},
        "Rebuild %s (installed after the change)" % NEWER,
    )
    host.env.runner.calls.clear()
    host.run(*UNDO)
    assert host.built() == [NEWER]
    assert host.images(txid) == {OLD: "undone", NEW: "undone", NEWER: "undone"}
    assert not host.configured(OLD, NEW, NEWER)
    for kver in (OLD, NEW):
        assert host.read(_image(kver)) == _plain(kver)
    assert host.read(RESCUE_IMAGE) == _plain("rescue")
    assert host.read(MODPROBE_CONF) is None


def test_bluevm_vfio_added_after_saved(hosts):
    # The record names the added kernel before anything is undone
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    seen = []
    host.env.faults = _Hook("open-parent", lambda: seen.append(host.images(txid)), path=_image(NEW))
    host.run("rollback", txid, "--yes")
    assert seen == [{OLD: "applied", NEW: "applied", NEWER: "added-after"}]


def test_bluevm_vfio_added_after_late(hosts):
    # A kernel that appears while the rollback runs, with an image from
    # before the files went: only the last look at all images can find it
    host = hosts()
    txid = host.apply(*SETUP)
    image = fakes.FakeDracut(host.env).build(NEWER)[0].to_bytes()

    def install():
        host.build.kernel(NEWER)
        _put_image(host.build, NEWER, image)

    host.env.faults = _Hook("undo:2:after-undo-all", install)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    text = "%s does not agree with the restored configuration files." % _image(NEWER)
    assert text in " ".join(result["messages"])
    assert result["manual_steps"][0] == "sudo dracut --force %s %s" % (_image(NEWER), NEWER)
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, NEWER)


def test_bluevm_vfio_added_after_remove(hosts):
    # The other way round: the rollback of remove-vfio gives early binding
    # to a kernel that was installed without it
    host = hosts()
    host.run(*SETUP)
    images = {kver: host.read(_image(kver)) for kver in (OLD, NEW)}
    txid = host.apply(*REMOVE)
    _update(host)
    assert not host.configured(OLD, NEW, NEWER)
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEWER]
    assert host.configured(OLD, NEW, NEWER)
    assert {kver: host.read(_image(kver)) for kver in (OLD, NEW)} == images


def test_bluevm_vfio_added_after_fails(hosts):
    # dracut fails for the added kernel: exit 7, and the next rollback goes on
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.dracut("before")
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    dracut = "sudo dracut --force %s %s" % (_image(NEWER), NEWER)
    assert result["manual_steps"] == [dracut, "sudo bluevm-host rollback " + txid]
    assert host.images(txid) == {OLD: "undone", NEW: "undone", NEWER: "undo-failed"}
    assert _preview(host, txid)[_image(NEWER)][2].endswith("(installed after the change)")
    # An image that was gone after a failed rename is not there for a backup
    host.dracut("rename")
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "dracut could not build %s: " % _image(NEWER) in " ".join(result["messages"])
    assert host.read(_image(NEWER)) is None
    assert host.read(_image(NEWER) + ".tmp") is None
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, NEWER)
    assert host.images(txid)[NEWER] == "undone"


def test_bluevm_vfio_added_after_lost_backup(hosts):
    # One image cannot come back. The files are back all the same, so that
    # of the added kernel is built.
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.build.remove(txn.TxStore.txdir(txid) + "/initramfs/%s.img" % NEW)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert host.images(txid) == {OLD: "undone", NEW: "undo-failed", NEWER: "undone"}
    assert not host.configured(OLD, NEWER)
    assert result["manual_steps"] == [
        "sudo dracut --force %s %s" % (_image(NEW), NEW),
        "sudo bluevm-host rollback " + txid,
    ]


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_added_after_incomplete(hosts, monkeypatch, command):
    # dracut says nothing, but the image that it built is not good: nobody
    # can read it, or it cannot bind the GPU. That is no success, and the
    # next rollback builds it again.
    host = hosts()
    host.run(*SETUP)
    txid = host.apply(*REMOVE) if command == "remove-vfio" else fakes.txid_dirs(host.env.root)[0]
    _update(host)
    if command == "remove-vfio":
        host.dracut("module")
        problem = "does not hold"
    else:
        problem = "lsinitrd cannot read"

        class Damaging(fakes.FakeDracut):
            def __call__(self, argv, input_bytes):
                result = super().__call__(argv, input_bytes)
                host.build.write(argv[2], b"damaged", mode=0o600)
                return result

        monkeypatch.setitem(host.env.runner.handlers, "dracut", Damaging(host.env))
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert problem in " ".join(result["messages"])
    assert host.images(txid)[NEWER] == "undo-failed"
    monkeypatch.setitem(host.env.runner.handlers, "dracut", fakes.FakeDracut(host.env))
    host.run("rollback", txid, "--yes")
    assert host.configured(OLD, NEW, NEWER) == (command == "remove-vfio")


def test_bluevm_vfio_added_after_no_image(hosts):
    # A new kernel whose image nobody has built has nothing to take back
    host = hosts()
    txid = host.apply(*SETUP)
    host.build.kernel(NEWER, image=False)
    assert _image(NEWER) not in _preview(host, txid)
    host.run("rollback", txid, "--yes")
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}
    assert host.read(_image(NEWER)) is None


def test_bluevm_vfio_crash_added_after(hosts):
    # A crash at every point of a rollback that builds images: that of an
    # added kernel, and one that somebody else built
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.build.write(_image(OLD), host.read(_image(OLD)) + b" ", mode=0o600)
    argv = ("rollback", txid, "--yes")
    done = Host(_copies(host)())
    done.run(*argv)
    assert done.built() == [OLD, NEWER]
    assert not done.configured(OLD, NEW, NEWER)
    _resumed(host, argv, hostcli.EXIT_OK, txid, done.tree())


@pytest.mark.parametrize("run", ["apply", "rollback"])
@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_crash_then_update(hosts, command, run):
    # A crash at every point of the command, or of its rollback, then a
    # kernel update, and only then the rollback. dracut made the new image
    # from the configuration files that the crash left, so it is taken back
    # like the others. The kernel that has no early binding on purpose still
    # has none.
    host = hosts(rescue=False)
    if command == "remove-vfio":
        host.run(*SETUP)
        host.reboot()
        assert [host.configured(kver) for kver in (OLD, NEW)] == [False, True]
    before = host.tree()
    matrix = fakes.SinglePassMatrix(_copies(host), [command, "--yes"], OTHER)
    points = matrix.points(run)
    make, argv = _copies(host), (command, "--yes")
    if run == "rollback":
        argv = ("rollback", host.apply(command, "--yes"), "--yes")
        assert argv[1] == matrix.txid
        make = _copies(host)
    unfinished = 0
    points = _without_bookkeeping(points, matrix.txid)
    for point, root in fakes.crash_copies(make, argv, points):
        crashed = Host(fakes.recover(root))
        state = fakes.record_state(root, matrix.txid)
        if state in (*txn.OPEN_STATES, "applied"):
            unfinished += 1
            _update(crashed)
            if (state, fakes.journal_states(crashed.env)[matrix.txid]) == ("applied", "applying"):
                # Nobody knows yet that it is finished: the first one only says so
                crashed.run("rollback", matrix.txid, "--yes", wanted=hostcli.EXIT_PLAN_CHANGED)
            crashed.run("rollback", matrix.txid, "--yes")
            assert crashed.configured(NEWER) == (command == "remove-vfio"), point
            tree = crashed.tree()
            assert {name: tree.get(name) for name in before} == before, point
        shutil.rmtree(os.path.dirname(root))
    assert unfinished > 15


def test_bluevm_vfio_crash_then_built(hosts):
    # The crash came while the first backup was made: the files are there,
    # and no image is changed. Then somebody builds all images again.
    host = hosts()
    host = _crash(host, SETUP, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(host.env.root)
    plan = host.plan("rollback", txid)
    assert not plan["reboot_required"]
    assert plan["notes"] == []
    assert host.images(txid) == {OLD: "pending", NEW: "pending"}
    for kver in (OLD, NEW):
        fakes.FakeDracut(host.env)(["dracut", "--force", _image(kver), kver], None)
    assert host.configured(OLD, NEW)

    def rebuilds(kver):
        text = "Rebuild %s for %s (built again since the change)" % (_image(kver), kver)
        return ("update", {"undo": "rebuild"}, text)

    plan = host.plan("rollback", txid)
    assert plan["reboot_required"]
    assert plan["notes"] == ["Restart required.", BACK_TO_HOST, MANAGED]
    preview = _preview(host, txid)
    assert {kver: preview[_image(kver)] for kver in (OLD, NEW)} == {
        kver: rebuilds(kver) for kver in (OLD, NEW)
    }
    command = "sudo dracut --force %s %s"
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    assert [line.strip() for line in details if "dracut --force" in line] == [
        command % (_image(kver), kver) for kver in (NEW, OLD)
    ]
    host.dracut("before")
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["manual_steps"] == [
        command % (_image(OLD), OLD),
        "sudo bluevm-host rollback " + txid,
    ]
    assert host.images(txid) == {OLD: "undo-failed", NEW: "undone"}
    assert _preview(host, txid)[_image(OLD)] == rebuilds(OLD)
    assert "Restart required." in host.run("rollback", txid, "--yes")
    assert host.record(txid)["reboot_required"]
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_crash_then_unreadable(hosts):
    # Nobody knows whether this image was like that before the crash
    host = hosts(prepare=lambda build: _put_image(build, NEW, b"no image at all"))
    before = host.tree()
    crashed = _crash(Host(_copies(host)()), SETUP, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(crashed.env.root)
    result = crashed.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "lsinitrd cannot read %s" % _image(NEW) in " ".join(result["messages"])
    assert result["manual_steps"] == [
        "sudo dracut --force %s %s" % (_image(NEW), NEW),
        "sudo bluevm-host rollback " + txid,
    ]
    assert crashed.tree() == before
    # A run that only fails does know
    for point, path in (("rename", DRACUT_CONF), ("write", "*/initramfs/%s.img" % OLD)):
        failed = Host(_copies(host)())
        failed.env.faults = fakes.FaultPlan().at(point, 1, path)
        failed.run(*SETUP, wanted=RESTORED)
        assert failed.tree() == before


ANOTHER_VERSION = fakes.FakeImage(
    OLD, {MODPROBE_CONF: "# another version\n", vfio.FORCE_DRIVERS_CONF: FORCED}
).to_bytes()


@pytest.mark.parametrize("name", ["plain", "version", "added"])
def test_bluevm_vfio_crash_keeps_plain(hosts, name):
    # No record says why one image had no early binding before remove-vfio,
    # which stopped before it came to that image: it stays as it is. That
    # is no reason to keep one with another version of the configuration,
    # nor that of a kernel which is new, although its date is an old one.
    host = hosts(prepare=lambda build: _by_hand(build, [NEW]))
    if name == "version":
        _put_image(host.build, OLD, ANOTHER_VERSION)
    before = host.tree()
    host = _crash(host, REMOVE, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(host.env.root)
    assert host.images(txid) == {OLD: "pending", NEW: "pending"}
    if name == "added":
        host.build.kernel(NEWER)
        _put_image(host.build, NEWER, _plain(NEWER))
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == {"plain": [], "version": [OLD], "added": [NEWER]}[name]
    if name == "plain":
        assert host.tree() == before
    elif name == "version":
        assert host.configured(OLD, NEW)
    else:
        assert host.configured(NEW, NEWER)
        assert host.read(_image(OLD)) == _plain(OLD)


def test_bluevm_vfio_crash_then_built_at_once(hosts):
    # The record has whole seconds. An image from that very second can be
    # the one that somebody built after the files were gone.
    host = _set_up(hosts)
    host = _crash(host, REMOVE, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = [each for each in fakes.txid_dirs(host.env.root) if "remove-vfio" in each]
    _put_image(host.build, NEW, _plain("another"))
    made = datetime.datetime.fromisoformat(host.record(txid)["created"]).timestamp()
    os.utime(host.path(_image(NEW)), (made, made))
    host.run("rollback", txid, "--yes")
    assert host.configured(OLD, NEW)


def test_bluevm_vfio_crash_then_deleted(hosts):
    # The turn of this image had not come when the change stopped, but its
    # backup was there already
    host = _crash(hosts(), SETUP, "runner:before", path=DRACUT)
    [txid] = fakes.txid_dirs(host.env.root)
    host.build.remove(_image(NEW))
    assert _preview(host, txid)[_image(NEW)][1]["undo"] == "restore"
    host.run("rollback", txid, "--yes")
    assert [host.read(_image(kver)) for kver in (OLD, NEW)] == [_plain(OLD), _plain(NEW)]
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}


def _day(host, txid):
    return host.record(txid)["created"][:10]


def test_bluevm_vfio_rebuilt_by_others(hosts):
    # After the change another dracut run built two of the images again, one
    # from the configuration and one, somehow, without. The undo does not
    # put an old image over them: the first is built from the restored
    # files, the second fits those already.
    host = hosts(kernels=(OLDEST, OLD, NEW))
    txid = host.apply(*SETUP)
    again = fakes.FakeImage.read(host.env, _image(OLD))
    again.modules = [*again.modules, "ext4"]
    host.build.write(_image(OLD), again.to_bytes(), mode=0o600)
    host.build.write(_image(OLDEST), _plain("another"), mode=0o600)
    preview = _preview(host, txid)
    assert preview[_image(NEW)] == (
        "update",
        {"undo": "restore", "sha256": hashlib.sha256(_plain(NEW)).hexdigest()},
        "Restore %s from the backup taken on %s (byte-exact)" % (_image(NEW), _day(host, txid)),
    )
    for kver in (OLD, OLDEST):
        text = "Rebuild %s for %s (built again since the change)" % (_image(kver), kver)
        assert preview[_image(kver)] == ("update", {"undo": "rebuild"}, text)
    host.env.runner.calls.clear()
    # No dracut call of blueVM has begun when the files are back
    building = []
    host.env.faults = _Hook(
        "undo:2:after-undo-all",
        lambda: building.extend(
            kernel["building"] for kernel in host.record(txid)["steps"][-1]["kernels"]
        ),
    )
    host.run("rollback", txid, "--yes")
    assert building == [False] * 3
    assert host.built() == [OLD]
    assert not host.configured(OLDEST, OLD, NEW)
    assert host.read(_image(NEW)) == _plain(NEW)
    assert host.read(_image(OLDEST)) == _plain("another")
    assert host.images(txid) == {OLDEST: "undone", OLD: "undone", NEW: "undone"}


def test_bluevm_vfio_undo_preview_again(hosts):
    # The preview after a crash in the middle of an undo: one image is back,
    # the other one is not. The change had no reason to touch the third one.
    host = hosts(kernels=(OLDEST, OLD, NEW))
    host.run(*SETUP)
    for kver in (OLD, NEW):
        _put_image(host.build, kver, _plain(kver))
    txid = host.apply(*SETUP)
    assert host.images(txid) == {OLDEST: "skipped", OLD: "applied", NEW: "applied"}
    host = _crash(host, ("rollback", txid, "--yes"), "rename", path=_image(OLD))
    preview = _preview(host, txid)
    assert _image(OLDEST) not in preview
    assert preview[_image(OLD)][1]["undo"] == "restore"
    text = "Already undone: %s" % _image(NEW)
    assert preview[_image(NEW)] == ("ensure", {"undo": "done"}, text)


@pytest.mark.parametrize("built", [False, True])
def test_bluevm_vfio_undo_unexpected(hosts, built):
    # An error that nobody thought of, and that has no text: it has a name,
    # and the other image is taken back all the same
    host = hosts()
    txid = host.apply(*SETUP)
    for kver in (OLD, NEW) if built else ():
        host.build.write(_image(kver), host.read(_image(kver)) + b" ", mode=0o600)

    def fails():
        raise RuntimeError

    point, path = ("runner:before", DRACUT) if built else ("open-parent", _image(NEW))
    host.env.faults = _Hook(point, fails, path=path)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "RuntimeError" in " ".join(result["messages"])
    failed, undone = (OLD, NEW) if built else (NEW, OLD)
    assert host.images(txid) == {failed: "undo-failed", undone: "undone"}
    assert (host.configured(failed), host.configured(undone)) == (True, False)
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_kernels_removed(hosts):
    # Two updates later both kernels of the change are gone
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host, NEWER)
    _update(host, NEWEST)
    for kver in (OLD, NEW):
        host.build.remove("/lib/modules/" + kver)
        host.build.remove("/boot/vmlinuz-" + kver)
        host.build.remove(_image(kver))
    preview = _preview(host, txid)
    for kver in (OLD, NEW):
        text = "Skip %s (kernel removed since the change)" % kver
        assert preview[_image(kver)] == ("ensure", {"undo": "gone"}, text)
    text = host.run("rollback", txid, "--dry-run")
    assert "Skip %s (kernel removed since the change)" % OLD in text
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEWEST, NEWER]
    assert not host.configured(NEWER, NEWEST)
    assert host.images(txid) == {
        OLD: "gone",
        NEW: "gone",
        NEWER: "undone",
        NEWEST: "undone",
    }
    assert host.read(_image(OLD)) is None


def test_bluevm_vfio_unreadable_image(hosts):
    # lsinitrd cannot tell what the image of a kernel holds that blueVM did
    # not build: the undo leaves it alone and says so
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.build.write(_image(NEWER), fakes.FakeImage.CUT, mode=0o600)
    text = "Keep %s: lsinitrd cannot read it" % _image(NEWER)
    assert _preview(host, txid)[_image(NEWER)] == ("ensure", {"undo": "unknown"}, text)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    text = "lsinitrd cannot read %s, which blueVM did not make, so blueVM left it as it is."
    assert text % _image(NEWER) in " ".join(result["messages"])
    assert result["manual_steps"] == [
        "sudo dracut --force %s %s" % (_image(NEWER), NEWER),
        "sudo bluevm-host rollback " + txid,
    ]
    assert host.read(_image(NEWER)) == fakes.FakeImage.CUT
    assert not host.configured(OLD, NEW)
    # After that command the rollback has nothing left to do
    _update(host)
    host.run("rollback", txid, "--yes")
    assert NEWER not in host.images(txid)


def test_bluevm_vfio_undo_keeps_fallback(hosts):
    # The rollback of a second setup-vfio leaves the first one in place, so
    # the restored files say "early binding". The fallback has none, on
    # purpose, and stays so.
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    host.run(*SETUP)
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    host.build.running_kernel(NEW)
    txid = host.apply(*SETUP)
    assert host.record(txid)["fallback"] == OLDEST
    assert host.images(txid)[NEWER] == "applied"
    for image in (_plain(OLDEST), _plain("another")):
        host.build.write(_image(OLDEST), image, mode=0o600)
        again = Host(_copies(host)())
        shutil.rmtree(os.path.join(os.path.dirname(host.env.root), "frozen"), True)
        assert _image(OLDEST) not in _preview(again, txid)
        again.env.runner.calls.clear()
        again.run("rollback", txid, "--yes")
        assert again.built() == []
        assert again.read(_image(OLDEST)) == image
        assert again.read(_image(NEWER)) == _plain(NEWER)
        assert again.configured(OLD, NEW)


def _setup_removed(hosts, image=True, **kwargs):
    """
    A host without a rescue entry after setup-vfio, which left the image of
    OLD alone, and remove-vfio; with the transaction id of that. Without
    ``image`` somebody deleted that image in between.
    """
    host = hosts(rescue=False, **kwargs)
    host.run(*SETUP)
    host.reboot()
    if not image:
        host.build.remove(_image(OLD))
    txid = host.apply(*REMOVE)
    host.reboot()
    return host, txid


def test_bluevm_vfio_undo_way_back_stays(hosts):
    # S5-V-03: after remove-vfio somebody had dracut build all images again,
    # so none is blueVM's any more. The rollback brings early binding back,
    # but not for the one kernel that was the way to start without it.
    host, txid = _setup_removed(hosts)
    for kver in (OLD, NEW):
        _put_image(host.build, kver, _plain("another " + kver))
    preview = _preview(host, txid)
    assert preview[_image(NEW)][1] == {"undo": "rebuild"}
    assert preview[_image(OLD)] == (
        "ensure",
        {"undo": "stay"},
        "Keep %s: it has no early binding and stays the fallback" % _image(OLD),
    )
    assert _notes(host, "rollback", txid) == ["Restart required.", BOUND_AGAIN]
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    assert [line.split()[-1] for line in details if "dracut --force" in line] == [NEW]
    host.run("rollback", txid, "--yes")
    assert host.configured(NEW)
    assert host.read(_image(OLD)) == _plain("another " + OLD)
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]


def _with_conf(kver, text):
    """An image without blueVM's configuration, but with a modprobe file of somebody else"""
    return fakes.FakeImage(kver, {"/etc/modprobe.d/vfio.conf": text + "\n"}).to_bytes()


BUILT_IMAGES = {
    "ids": _with_conf(OLD, "options vfio-pci ids=10de:2482"),
    "command": _with_conf(OLD, "install vfio-pci /usr/sbin/vfio-bind"),
    "damaged": b"damaged",
}
NO_MORE = "%s is no fallback any more: its image gets early binding too."


@pytest.mark.parametrize("backup", ["there", "lost", "never"])
@pytest.mark.parametrize("name", BUILT_IMAGES)
def test_bluevm_vfio_undo_way_back_built(hosts, name, backup):
    # Here somebody's image of that kernel gives the card to vfio-pci, or
    # nobody can say. The backup has the one without early binding; when
    # that is lost too, or there never was one, the preview says that this
    # is no way back any more.
    host, txid = _setup_removed(hosts, image=backup != "never")
    _put_image(host.build, OLD, BUILT_IMAGES[name])
    if backup == "lost":
        host.build.remove(txn.TxStore.txdir(txid) + "/initramfs/%s.img" % OLD)
    undo = _preview(host, txid)[_image(OLD)][1]["undo"]
    notes = _notes(host, "rollback", txid)
    host.run("rollback", txid, "--yes")
    if backup == "there":
        assert (undo, notes) == ("restore", ["Restart required.", BOUND_AGAIN])
        assert host.read(_image(OLD)) == _plain(OLD)
        assert host.configured(NEW)
    else:
        assert (undo, notes) == ("rebuild", ["Restart required.", BOUND_AGAIN, NO_MORE % OLD])
        assert host.configured(OLD, NEW)


def test_bluevm_vfio_undo_way_back_earlier(hosts):
    # A second setup-vfio from a start of the fallback kernel built its
    # image too. The rollback leaves the first one in place, and with it the
    # fallback that this one recorded, also when somebody built the image
    # again in between.
    host = hosts(rescue=False)
    host.run(*SETUP)
    host.reboot(default=OLD)
    host.build.default_entry(NEW)
    txid = host.apply(*SETUP)
    # Now that of NEW was left alone, which has early binding already
    assert host.images(txid) == {OLD: "applied"}
    assert host.record(txid)["fallback"] is None
    again = fakes.FakeImage.read(host.env, _image(OLD))
    again.modules = [*again.modules, "ext4"]
    _put_image(host.build, OLD, again.to_bytes())
    host.run("rollback", txid, "--yes")
    assert host.read(_image(OLD)) == _plain(OLD)
    assert host.configured(NEW)
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]


@pytest.mark.parametrize("name", ["plain", "version", *BUILT_IMAGES])
def test_bluevm_vfio_undo_way_back_recorded(hosts, name):
    # Only the record of this setup-vfio names the kernel that it left
    # alone. It has no backup of that image, which somebody built again.
    def prepare(build):
        _by_hand(build, [NEW])

    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False, prepare=prepare)
    txid = host.apply(*SETUP)
    assert host.record(txid)["fallback"] == OLDEST
    assert host.images(txid) == {OLD: "applied", NEW: "skipped"}
    images = dict(BUILT_IMAGES, plain=_plain("another"), version=ANOTHER_VERSION)
    _put_image(host.build, OLDEST, images[name])
    lost = NO_MORE % OLDEST
    if name in ("plain", "damaged"):
        # What lsinitrd cannot read is not blueVM's to replace
        assert lost not in _notes(host, "rollback", txid)
        host.run("rollback", txid, "--yes", wanted=0 if name == "plain" else INCOMPLETE)
        assert host.read(_image(OLDEST)) == images[name]
    else:
        assert lost in _notes(host, "rollback", txid)
        host.dracut("before")
        host.run("rollback", txid, "--yes", wanted=INCOMPLETE)
        # Now the record has that kernel too
        assert lost in _notes(host, "rollback", txid)
        host.run("rollback", txid, "--yes")
        assert host.configured(OLDEST)
    assert host.read(_image(OLD)) == _plain(OLD)
    assert host.configured(NEW)


def test_bluevm_vfio_undo_way_back_all(hosts):
    # The rollback of a setup-vfio that found no early binding leaves none,
    # so every boot entry is a way back, whichever an earlier one had left
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    assert host.record(host.apply(*SETUP))["fallback"] == OLDEST
    host.run(*REMOVE)
    host.reboot(default=OLDEST)
    host.build.default_entry(NEW)
    txid = host.apply(*SETUP)
    assert host.images(txid) == {OLDEST: "applied", NEW: "applied"}
    again = fakes.FakeImage.read(host.env, _image(OLDEST))
    again.modules = [*again.modules, "ext4"]
    _put_image(host.build, OLDEST, again.to_bytes())
    host.build.remove(txn.TxStore.txdir(txid) + "/initramfs/%s.img" % OLDEST)
    assert _preview(host, txid)[_image(OLDEST)][1] == {"undo": "rebuild"}
    assert _notes(host, "rollback", txid) == ["Restart required.", BACK_TO_HOST, MANAGED]
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLDEST, OLD, NEW)


def test_bluevm_vfio_crash_way_back_lost(hosts):
    # Here somebody had given that image early binding before the change,
    # which stopped before it came to it: this undo takes nothing away
    host = hosts(rescue=False)
    host.run(*SETUP)
    host.reboot()
    _by_somebody(host, OLD)
    host = _crash(host, REMOVE, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = [each for each in fakes.txid_dirs(host.env.root) if "remove-vfio" in each]
    assert _notes(host, "rollback", txid) == []
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.configured(OLD, NEW)


def test_bluevm_vfio_crash_way_back(hosts):
    # A crash at every point of a rollback that leaves one image alone and
    # builds the other one
    host, txid = _setup_removed(hosts)
    for kver in (OLD, NEW):
        _put_image(host.build, kver, _plain("another " + kver))
    argv = ("rollback", txid, "--yes")
    done = Host(_copies(host)())
    done.run(*argv)
    assert (done.configured(OLD), done.configured(NEW)) == (False, True)
    _resumed(host, argv, hostcli.EXIT_OK, txid, done.tree())


def test_bluevm_vfio_undo_leaves_others(hosts, monkeypatch):
    # An image that setup-vfio left alone, and that nobody has changed
    # since, needs no judgement, even when lsinitrd fails for it now
    class Broken(fakes.FakeLsinitrd):
        def __call__(self, argv, input_bytes):
            if argv[-1] == _image(OLD):
                return fakes.command_result(argv, 2, "", "cpio: premature end of file\n")
            return super().__call__(argv, input_bytes)

    host = hosts(rescue=False)
    before = host.tree()
    txid = host.apply(*SETUP)
    assert host.images(txid) == {NEW: "applied"}
    monkeypatch.setitem(host.env.runner.handlers, "lsinitrd", Broken(host.env))
    host.run("rollback", txid, "--yes")
    assert host.tree() == before


def test_bluevm_vfio_undo_rerun(hosts):
    # The files of the first setup-vfio stay when a second one is rolled
    # back. Images that somebody built since are built from those files.
    host = hosts(kernels=(OLDEST, OLD, NEW))
    host.run(*SETUP)
    for kver in (OLDEST, OLD, NEW):
        _put_image(host.build, kver, _plain(kver))
    txid = host.apply(*SETUP)
    assert not host.record(txid)["steps"][-1]["config_created"]
    _put_image(host.build, OLD, _plain("another"))
    again = fakes.FakeImage.read(host.env, _image(NEW))
    again.modules = [*again.modules, "ext4"]
    _put_image(host.build, NEW, again.to_bytes())
    # One that came with a new kernel, although its date is an old one
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    assert _notes(host, "rollback", txid) == ["Restart required.", NEUTRAL]
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    # That of NEW fits already, and the backup of OLDEST is byte for byte
    # what was there before, right or wrong
    assert host.built() == [OLD, NEWER]
    assert host.configured(OLD, NEW, NEWER)
    assert host.read(_image(NEW)) == again.to_bytes()
    assert host.read(_image(OLDEST)) == _plain(OLDEST)
    assert host.read(MODPROBE_CONF) == CONFIG


def test_bluevm_vfio_undo_rerun_foreign(hosts, monkeypatch):
    # The kernel update came while a file with other ids was there, which is
    # gone again. Its image holds blueVM's file and gives vfio-pci the others.
    class Broken(fakes.FakeLsinitrd):
        def __call__(self, argv, input_bytes):
            if argv[-1] == _image(NEWER) and "*" in "".join(argv):
                return fakes.command_result(argv, 2, "", "cpio: premature end of file\n")
            return super().__call__(argv, input_bytes)

    host = hosts()
    host.run(*SETUP)
    _put_image(host.build, OLD, _plain(OLD))
    txid = host.apply(*SETUP)
    _foreign("vfio.conf")(host)
    _update(host)
    host.build.remove("/etc/modprobe.d/vfio.conf")
    assert host.read(MODPROBE_CONF) == CONFIG
    # When nobody can read the other files of the image, it is left alone
    with monkeypatch.context() as patch:
        patch.setitem(host.env.runner.handlers, "lsinitrd", Broken(host.env))
        text = "Keep %s: lsinitrd cannot read it" % _image(NEWER)
        assert _preview(host, txid)[_image(NEWER)] == ("ensure", {"undo": "unknown"}, text)
    assert _preview(host, txid)[_image(NEWER)][1] == {"undo": "rebuild"}
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEWER]
    files = fakes.FakeImage.read(host.env, _image(NEWER)).files
    assert set(files) == {MODPROBE_CONF, vfio.FORCE_DRIVERS_CONF}


def test_bluevm_vfio_undo_foreign_ids(hosts):
    # The rollback of remove-vfio brings early binding back. When another
    # setting names a disk controller by then, no image may be built with it.
    host = hosts()
    host.run(*SETUP)
    txid = host.apply(*REMOVE)
    _update(host)
    host.build.write("/etc/modprobe.d/zz.conf", "options vfio-pci ids=8086:1533\n")
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["drift"]
    assert '/etc/modprobe.d/zz.conf, line 1: "options vfio-pci ids=8086:1533"' in _texts(plan)
    before = host.tree()
    host.run("rollback", txid, "--yes", wanted=REFUSED)
    assert host.tree() == before
    # The way out is to remove the line, not to give up the record. So it is
    # for an argument of this start and for a file that nobody can read.
    again = " Then run 'sudo bluevm-host rollback %s' again." % txid
    assert plan["refusals"][0]["advice"] == REMOVE_THESE + again
    host.build.remove("/etc/modprobe.d/zz.conf")
    cmdline = host.read("/proc/cmdline").decode()
    _add_argument(host, "vfio-pci.ids=")
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert plan["refusals"][0]["advice"] == REMOVE_THESE + " Restart the computer." + again
    host.build.cmdline(cmdline)
    host.build.mkdir("/etc/modprobe.d/zz.conf")
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert (_codes(plan), plan["refusals"][0]["advice"]) == (["drift"], LOOK_AT_FILES + again)

    # The same when it appears while the rollback runs
    host.build.remove("/etc/modprobe.d/zz.conf")
    appears = _write("/etc/modprobe.d/zz.conf", "install vfio-pci /bin/true\n")
    host.env.faults = _Hook("undo:2:after-undo-all", lambda: appears(host.build))
    host.env.runner.calls.clear()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "Something else already tells vfio-pci" in " ".join(result["messages"])
    assert REMOVE_THESE + again in " ".join(result["messages"])
    assert host.built() == []
    # The rollback of setup-vfio takes early binding away and does not care
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.build.write("/etc/modprobe.d/zz.conf", "options vfio-pci ids=8086:1533\n")
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, NEWER)


def test_bluevm_vfio_added_after_busy(hosts):
    # A builder that starts when the files are back already: the images
    # that blueVM made are restored, and nothing is built beside it
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.env.faults = _Hook("undo:2:after-undo-all", _starts_dracut(host))
    host.env.runner.calls.clear()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert BUSY % txid in " ".join(result["messages"])
    assert host.env.monotonic.slept == [1] * 300
    assert host.built() == []
    assert host.images(txid) == {OLD: "undone", NEW: "undone", NEWER: "undo-failed"}
    host.build.remove("/proc/4242")
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEWER]
    assert not host.configured(OLD, NEW, NEWER)


def test_bluevm_vfio_added_after_removed(hosts):
    # The added kernel goes away while the rollback runs
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.env.faults = _Hook(
        "undo:2:after-undo-all", lambda: host.build.remove("/boot/vmlinuz-" + NEWER)
    )
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.images(txid)[NEWER] == "gone"

    # Or when that has failed: the next one has nothing to say about it
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.dracut("before")
    host.run("rollback", txid, "--yes", wanted=INCOMPLETE)
    assert host.images(txid)[NEWER] == "undo-failed"
    host.build.remove("/boot/vmlinuz-" + NEWER)
    assert _image(NEWER) not in _preview(host, txid)
    host.run("rollback", txid, "--yes")
    assert host.images(txid)[NEWER] == "gone"


def test_bluevm_vfio_added_after_files_stay(hosts):
    # Without the restored files dracut would only build early binding
    # again. When they cannot be restored, no image is built.
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.env.faults = fakes.FaultPlan().at("open-parent", 1, MODPROBE_CONF)
    host.env.runner.calls.clear()
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    text = "The configuration files are not back, so these images were not built again: %s"
    assert text % _image(NEWER) in " ".join(result["messages"])
    assert host.built() == []
    assert result["manual_steps"] == [
        "sudo rm -f " + MODPROBE_CONF,
        "sudo dracut --force %s %s" % (_image(NEWER), NEWER),
        "sudo bluevm-host rollback " + txid,
    ]
    host.env.faults = fakes.FaultPlan()
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW, NEWER)
    # No image waits for them here
    host = hosts()
    txid = host.apply(*SETUP)
    host.env.faults = fakes.FaultPlan().at("open-parent", 1, MODPROBE_CONF)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "The configuration files are not back" not in " ".join(result["messages"])


@pytest.mark.parametrize("configured", [False, True])
def test_bluevm_vfio_undo_one_file(hosts, configured):
    # Before the change there was only the modprobe file. An image that is
    # built from it holds that file, but need not load vfio-pci first.
    host = hosts(prepare=_write(MODPROBE_CONF, CONFIG))
    txid = host.apply(*SETUP)
    _update(host)
    # Built again by somebody else, the image does not fit the files, also
    # when that was before the second file went
    again = fakes.FakeImage.read(host.env, _image(OLD))
    again.modules = [*again.modules, "ext4"]
    _put_image(host.build, OLD, again.to_bytes() if configured else _plain("another"))
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [OLD]
    assert host.read(MODPROBE_CONF) == CONFIG
    assert host.read(DRACUT_CONF) is None
    image = fakes.FakeImage.read(host.env, _image(OLD))
    assert image.files == {MODPROBE_CONF: CONFIG.decode()}
    # That of the added kernel does, apart from the order of the drivers
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}


@pytest.mark.parametrize("how", ["good", "foreign", "damaged"])
def test_bluevm_vfio_undo_one_file_built(hosts, how):
    # The rollback could not build the image, and the user ran its command,
    # perhaps while a file with other ids was there, which is gone again
    host = hosts(prepare=_write(MODPROBE_CONF, CONFIG))
    txid = host.apply(*SETUP)
    _put_image(host.build, OLD, _plain("another"))
    host.dracut("before")
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["manual_steps"][0] == "sudo dracut --force %s %s" % (_image(OLD), OLD)
    if how == "foreign":
        _foreign("vfio.conf")(host)
    _by_somebody(host, OLD)
    if how == "foreign":
        host.build.remove("/etc/modprobe.d/vfio.conf")
    elif how == "damaged":
        _put_image(host.build, OLD, b"damaged")
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == ([] if how == "good" else [OLD])
    image = fakes.FakeImage.read(host.env, _image(OLD))
    assert image.files == {MODPROBE_CONF: CONFIG.decode()}


def test_bluevm_vfio_rebuild_falls_back(hosts):
    # Somebody built the image again, and dracut loses it while the undo
    # builds it once more: the backup is better than a kernel without image
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    again = fakes.FakeImage.read(host.env, _image(NEW))
    again.modules = [*again.modules, "ext4"]
    host.build.write(_image(NEW), again.to_bytes(), mode=0o600)
    host.dracut("rename")
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEW]
    assert host.tree() == before
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}

    # The image is there, but it is not the one from before: exit 7
    host = hosts()
    txid = host.apply(*SETUP)
    host.build.write(_image(NEW), again.to_bytes(), mode=0o600)
    host.dracut("before")
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["manual_steps"][0] == "sudo dracut --force %s %s" % (_image(NEW), NEW)
    assert host.read(_image(NEW)) == again.to_bytes()
    # That call of dracut has ended, and the image still has its turn
    kernel = host.record(txid)["steps"][-1]["kernels"][-1]
    assert (kernel["kver"], kernel["building"], kernel["regenerate"]) == (NEW, False, True)
    assert _preview(host, txid)[_image(NEW)][1] == {"undo": "rebuild"}

    # Beside another builder not even that is done
    host = hosts()
    txid = host.apply(*SETUP)
    host.build.write(_image(NEW), again.to_bytes(), mode=0o600)
    host.dracut("rename")
    host.env.faults = _Hook("runner:after", _starts_dracut(host), 1, DRACUT)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert host.read(_image(NEW)) is None
    assert host.read(_image(NEW) + ".tmp") is not None
    host.build.remove("/proc/4242")
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW)
    assert host.read(_image(NEW) + ".tmp") is None


def test_bluevm_vfio_undo_none_before(hosts):
    # The kernel had no image before the change. blueVM removes its own one,
    # but not that of somebody else, which follows the files like any other.
    host = hosts(prepare=_no_image)
    txid = host.apply(*SETUP)
    again = fakes.FakeImage.read(host.env, _image(OLD))
    again.modules = [*again.modules, "ext4"]
    assert _preview(host, txid)[_image(OLD)][1] == {"undo": "remove"}
    _put_image(host.build, OLD, again.to_bytes())
    assert _preview(host, txid)[_image(OLD)][1] == {"undo": "rebuild"}
    host.run("rollback", txid, "--yes")
    assert host.built() == [OLD, NEW, OLD]
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_undo_kernel_vanishes(hosts, monkeypatch):
    # Somebody removes a kernel while the undo looks at the other image
    class Removing(fakes.FakeLsinitrd):
        def __call__(self, argv, input_bytes):
            if argv[-1] == _image(NEW) and host.read(_image(OLD)) is not None:
                host.build.remove("/boot/vmlinuz-" + OLD)
                host.build.remove(_image(OLD))
            return super().__call__(argv, input_bytes)

    host = _crash(hosts(), SETUP, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(host.env.root)
    monkeypatch.setitem(host.env.runner.handlers, "lsinitrd", Removing(host.env))
    host.run("rollback", txid, "--yes")
    assert host.read(_image(OLD)) is None
    assert host.read(_image(NEW)) == _plain(NEW)
    assert host.read(MODPROBE_CONF) is None


def test_bluevm_vfio_image_vanishes(hosts):
    # An image that somebody deletes after it was restored is reported, and
    # the next rollback puts it back
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    host.env.faults = _Hook("undo:2:verify", lambda: host.build.remove(_image(NEW)))
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "%s is missing." % _image(NEW) in " ".join(result["messages"])
    host.run("rollback", txid, "--yes")
    assert host.tree() == before


def test_bluevm_vfio_image_damaged_late(hosts):
    # Nor does a rollback end well when nobody can read an image any more:
    # the next one has dracut build it
    host = hosts()
    txid = host.apply(*SETUP)

    def damage():
        host.build.write(_image(NEW), b"cut", mode=0o600)

    host.env.faults = _Hook("undo:2:verify", damage)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert "lsinitrd cannot read %s." % _image(NEW) in " ".join(result["messages"])
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == [NEW]
    assert host.read(_image(OLD)) == _plain(OLD)
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_image_not_a_file(hosts):
    # blueVM never writes over anything but a regular file
    host = hosts()
    txid = host.apply(*SETUP)
    host.build.remove(_image(NEW))
    host.build.mkdir(_image(NEW))
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["drift"]
    assert "%s is not a regular file." % _image(NEW) in _texts(plan)
    # Here only giving up the record helps when the file cannot come back
    assert "rollback %s --abandon'" % txid in plan["refusals"][0]["advice"]
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    assert "  sudo dracut --force %s %s" % (_image(NEW), NEW) in details

    # The change stopped before it came to that image: nothing to replace
    host = _crash(hosts(), SETUP, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(host.env.root)
    host.build.remove(_image(NEW))
    host.build.symlink(_image(NEW), RESCUE_IMAGE)
    host.run("rollback", txid, "--yes")
    assert os.path.islink(host.path(_image(NEW)))

    host = hosts()
    host.build.remove(_image(NEW))
    host.build.symlink(_image(NEW), RESCUE_IMAGE)
    before = host.tree()
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "%s is not a regular file." % _image(NEW) in " ".join(result["messages"])
    assert host.built() == []
    assert host.tree() == before


def test_bluevm_vfio_snapshot_fails(hosts, monkeypatch):
    # The change stops while it looks at the image that it leaves alone.
    # Nothing was built, so the old configuration in that image stays.
    def prepare(build):
        _by_hand(build, [OLD])
        for path in vfio.CONFIG_PATHS:
            build.remove(path)

    host = hosts(rescue=False, prepare=prepare)
    before = host.tree()
    state = host.env.writer.state

    def broken(path):
        if path == _image(OLD):
            raise OSError(errno.EIO, os.strerror(errno.EIO), path)
        return state(path)

    monkeypatch.setattr(host.env.writer, "state", broken)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "Input/output error" in " ".join(result["messages"])
    assert host.images(result["txid"]) == {NEW: "pending"}
    assert host.built() == []
    assert host.tree() == before


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_snapshot_fails_built(hosts, command, crash):
    # The change stops at the backup of the first image, OLD, and just
    # before that somebody had dracut build the others from the new files.
    # They follow the files back: NEW, whose turn had not come, and OLDEST,
    # the fallback, which has no early binding afterwards either way.
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    if command == "remove-vfio":
        host.run(*SETUP)
    before = host.read(_image(OLD))

    def build():
        for kver in (OLDEST, NEW):
            fakes.FakeDracut(host.env)(["dracut", "--force", _image(kver), kver], None)
        if not crash:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    host.env.faults = _Hook("write", build, path="*/initramfs/%s.img" % OLD)
    if crash:
        host.env.faults.at("write", 1, "*/initramfs/%s.img" % OLD, crash=True)
        fakes.run_cli(host.env, [command, "--yes"], expect_crash=True)
        host = _moved(host.env.faults.frozen)
        [txid] = [each for each in fakes.txid_dirs(host.env.root) if command in each]
        host.run("rollback", txid, "--yes")
    else:
        txid = host.json(command, "--yes", wanted=RESTORED)["result"]["txid"]
    assert host.read(_image(OLD)) == before
    assert host.configured(NEW) == (command == "remove-vfio")
    assert not host.configured(OLDEST)
    assert (host.read(MODPROBE_CONF) is None) == (command == "setup-vfio")
    wanted = {OLD: "pending", NEW: "undone", OLDEST: "undone"}
    if command == "remove-vfio":
        # That image fits as it is
        wanted[OLDEST] = "pending"
    assert host.images(txid) == wanted


def test_bluevm_vfio_backup_race(hosts):
    # The image changes while its backup is made: such a backup is neither
    # the old nor the new image
    host = hosts()
    before = host.tree()
    replaces = _write(_image(NEW), _plain("another"), 0o600)
    backup = "*/initramfs/%s.img" % NEW
    host.env.faults = _Hook("open-parent", lambda: replaces(host.build), path=backup)
    result = host.json(*SETUP, wanted=RESTORED)["result"]
    assert "%s was changed by another program." % _image(NEW) in " ".join(result["messages"])
    assert host.built() == []
    assert host.read(_image(NEW)) == _plain("another")
    _put_image(host.build, NEW, _plain(NEW))
    assert host.tree() == before


def test_bluevm_vfio_undo_without_boot(hosts):
    # In an emergency shell /boot may not be mounted. No kernel is there
    # then, but that does not mean that they were removed.
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    os.rename(host.path("/boot"), host.path("/elsewhere"))
    host.build.mkdir("/boot")
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["drift"]
    assert _texts(plan) == (
        "No installed kernel was found. If /boot is not mounted, mount it first.\n"
        "Mount /boot, then run 'sudo bluevm-host rollback %s' again." % txid
    )
    host.run("rollback", txid, "--yes", wanted=REFUSED)
    assert host.read(MODPROBE_CONF) == CONFIG
    os.rmdir(host.path("/boot"))
    os.rename(host.path("/elsewhere"), host.path("/boot"))
    host.run("rollback", txid, "--yes")
    assert host.tree() == before


def test_bluevm_vfio_undo_before_images(hosts):
    # The change stopped before its first image: the rollback has nothing
    # to say about images
    host = hosts()
    before = host.tree()
    host = _crash(host, SETUP, "rename", path=DRACUT_CONF)
    [txid] = fakes.txid_dirs(host.env.root)
    assert host.images(txid) == {OLD: "pending", NEW: "pending"}
    assert [target for target in _preview(host, txid) if target.startswith("/boot")] == []
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    assert not [line for line in details if "sudo" in line and "/boot" in line]
    host.run("rollback", txid, "--yes")
    assert host.tree() == before


@pytest.mark.parametrize("restarted", [False, True, None])
def test_bluevm_vfio_undo_after_restart(hosts, restarted):
    # The change stopped after the files and before the first image. When
    # the computer has started with these files, vfio-pci has the audio
    # function, and only one more restart gives it back. When nobody can
    # say whether it has, one restart too many does no harm.
    host = _crash(hosts(), SETUP, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = fakes.txid_dirs(host.env.root)
    if restarted:
        host.reboot()
        assert _drivers(host, RTX, AUDIO) == ["nouveau", VFIO]
    notes = ["Restart required.", BACK_TO_HOST, MANAGED]
    if restarted is None:
        made = datetime.datetime.fromisoformat(host.record(txid)["created"])
        host.build.btime(int(made.timestamp()))
        assert _notes(host, "rollback", txid) == notes
        host.build.write("/proc/stat", "cpu  100 0 100 1000 0 0 0 0 0 0\n", mode=0o444)
        assert _notes(host, "rollback", txid) == notes
        host.run("rollback", txid, "--yes")
        assert host.record(txid)["reboot_required"]
        return
    assert _notes(host, "rollback", txid) == (notes if restarted else [])
    host.run("rollback", txid, "--yes")
    assert host.record(txid)["reboot_required"] == restarted
    pending = "Restart to apply the rollback of %s (setup-vfio)" % txid
    assert _pending(host) == (pending if restarted else None)
    if restarted:
        host.reboot()
        assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]
        assert _pending(host) is None


def test_bluevm_vfio_undo_remove_after_restart(hosts):
    # Here the images still had early binding when the computer started, so
    # the rollback of remove-vfio changes nothing that a restart would show
    host = _crash(_set_up(hosts), REMOVE, "write", path="*/initramfs/%s.img" % OLD)
    [txid] = [each for each in fakes.txid_dirs(host.env.root) if "remove-vfio" in each]
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]
    assert _notes(host, "rollback", txid) == []
    host.run("rollback", txid, "--yes")
    assert not host.record(txid)["reboot_required"]
    assert _pending(host) is None
    assert host.binding()["status"] == "ok"


def test_bluevm_vfio_undo_before_files(hosts):
    # The change stopped before its first file. An image that held an old
    # configuration before the change is none of its business.
    def prepare(build):
        _by_hand(build, [NEW])
        for path in vfio.CONFIG_PATHS:
            build.remove(path)

    host = hosts(prepare=prepare)
    before = host.tree()
    host = _crash(host, SETUP, "fsync-dir", path="*/" + txn.RECORD_NAME)
    [txid] = fakes.txid_dirs(host.env.root)
    assert [step["status"] for step in host.record(txid)["steps"]] == ["pending"] * 3
    assert _image(NEW) not in _preview(host, txid)
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.tree() == before
    assert host.configured(NEW)


def test_bluevm_vfio_undo_full_disk(hosts):
    # When the record cannot be saved any more, the undo goes on: a half
    # changed host is worse than an old record
    class Full(fakes.FaultPlan):
        full = False

        def hit(self, point, path, env):
            self.full = self.full or point == UNDO_IMAGES
            if self.full and point == "write" and path.startswith(txn.STATE_DIR):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            super().hit(point, path, env)

    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    _update(host)
    host.env.faults = Full()
    fakes.run_cli(host.env, ["rollback", txid, "--yes"])
    assert not host.configured(OLD, NEW, NEWER)
    host.env.faults = fakes.FaultPlan()
    host.run("rollback", txid, "--yes")
    assert host.record(txid)["state"] == "rolled-back"
    assert [host.tree()[path] for path in (_image(OLD), _image(NEW))] == [
        before[path] for path in (_image(OLD), _image(NEW))
    ]


AGAIN = "Then run 'sudo bluevm-host rollback %s' again."


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_undo_read_only(hosts, command):
    # A rollback cannot begin when it cannot end: it would take the
    # configuration files back and leave the images as they are
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    if command == "remove-vfio":
        before = host.tree()
        txid = host.apply(*REMOVE)
    _mounted(host, "ro")
    changed = host.tree()
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["boot-read-only"]
    assert _texts(plan) == "%s\n%s" % (READ_ONLY, MAKE_WRITABLE)
    # Once more under the lock
    host.run("rollback", txid, "--yes", wanted=REFUSED)
    assert host.tree() == changed
    _mounted(host, "rw")
    host.run("rollback", txid, "--yes")
    host.build.remove("/proc/mounts")
    assert host.tree() == before


def test_bluevm_vfio_undo_read_only_images_back(hosts):
    # The images are back already, so nothing is left to write below /boot
    host = hosts()
    before = host.tree()
    txid = host.apply(*SETUP)
    host = _crash(host, ("rollback", txid, "--yes"), "undo:2:undone")
    _mounted(host, "ro")
    host.run("rollback", txid, "--yes")
    host.build.remove("/proc/mounts")
    assert host.tree() == before
    # Half a copy still has to go
    host = hosts()
    txid = host.apply(*SETUP)
    host = _crash(host, ("rollback", txid, "--yes"), "rename", path=_image(OLD))
    _put_image(host.build, OLD, _plain(OLD))
    _mounted(host, "ro")
    assert _codes(host.plan("rollback", txid, wanted=REFUSED)) == ["boot-read-only"]


def _set_up_sized(hosts, new=1000, old=1000, **kwargs):
    """
    (a host with setup-vfio applied, its transaction id, the size of its
    image for NEW); the images before had the sizes ``new`` and ``old``,
    where None stands for no image
    """

    def prepare(build):
        for kver, size in ((NEW, new), (OLD, old)):
            build.remove(_image(kver))
            if size is not None:
                _put_image(build, kver, b"x" * size)

    host = hosts(prepare=prepare, **kwargs)
    txid = host.apply(*SETUP)
    built = os.path.getsize(host.path(_image(NEW)))
    # The numbers in these tests need it
    assert 500 < built < 1000
    return host, txid, built


def _check_undo_limit(host, txid, need, path="/boot", reserved=0):
    """A rollback goes with ``need`` free bytes at ``path`` and is refused with one less"""

    def table(free):
        spaces = {"/": (200 * GIB, 400 * GIB), "/boot": (GIB, 2 * GIB)}
        spaces[path] = (free - reserved, 2 * GIB, reserved)
        return fakes.FakeDiskFree(spaces)

    host.env.disk_free = table(need)
    host.plan("rollback", txid)
    host.env.disk_free = table(need - 1)
    before = host.tree()
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["disk-space"]
    message = "/boot has 0.0 MiB free, but putting the images back needs 0.0 MiB."
    place = "in /boot"
    if path != "/boot":
        message = "%s has 0.0 MiB free, but dracut needs 0.0 MiB there." % path
        place = "on the disk that holds " + path
    advice = "Free some space %s: 1 MiB more is needed. " % place + AGAIN % txid
    assert _texts(plan) == "%s\n%s" % (message, advice)
    host.run("rollback", txid, "--yes", wanted=REFUSED)
    assert host.tree() == before
    host.env.disk_free = table(need)
    host.run("rollback", txid, "--yes")


def test_bluevm_vfio_undo_space(hosts):
    # Each backup is copied next to the image that it replaces, NEW first
    host, txid, built = _set_up_sized(hosts, new=1000, old=300)
    _check_undo_limit(host, txid, 1000)
    # The image of NEW takes more room afterwards than now
    host, txid, built = _set_up_sized(hosts, new=1000, old=1000)
    _check_undo_limit(host, txid, 2000 - built)
    assert host.read(_image(NEW)) == host.read(_image(OLD)) == b"x" * 1000
    # There was none before, so its room is free then
    host, txid, built = _set_up_sized(hosts, new=None, old=1000)
    _check_undo_limit(host, txid, 1000 - built)


def test_bluevm_vfio_undo_space_reserved(hosts):
    # Root can use what ext4 keeps for it, and a rollback does
    host, txid, _built = _set_up_sized(hosts, old=300)
    _check_undo_limit(host, txid, 1000, reserved=400)


def _full_ext4(monkeypatch, blocks):
    """What the production env says of an ext4 where only root finds these ``blocks`` free"""
    space = types.SimpleNamespace(
        f_bavail=0, f_bfree=blocks, f_blocks=1 << 19, f_files=1 << 17, f_frsize=4096
    )
    with monkeypatch.context() as patch:
        patch.setattr(hostrun, "tripwire_armed", lambda: False)
        patch.setattr(os, "statvfs", lambda path: space)
        return hostrun.statvfs_free("/fake", "/boot")


@pytest.mark.parametrize("command", ["rollback", "remove-vfio"])
def test_bluevm_vfio_space_of_ext4(hosts, monkeypatch, command):
    # The last 16 MiB are for ext4 itself: root does not get them either, so
    # both commands are refused before the configuration files are gone
    host, txid, _built = _set_up_sized(hosts)
    argv = (command, txid) if command == "rollback" else (command,)
    before = host.tree()
    host.env.disk_free = _space(boot=_full_ext4(monkeypatch, 4096))
    assert _codes(host.plan(*argv, wanted=REFUSED)) == ["disk-space"]
    host.run(*argv, "--yes", wanted=REFUSED)
    assert host.tree() == before
    # One block more, and there is room
    host.env.disk_free = _space(boot=_full_ext4(monkeypatch, 4097))
    host.run(*argv, "--yes")
    assert host.read(MODPROBE_CONF) is None


def test_bluevm_vfio_undo_space_unknown(hosts):
    # Nobody is kept from going back on a guess
    def disk_free(path):
        raise OSError(errno.EIO, os.strerror(errno.EIO), path)

    host, txid, _built = _set_up_sized(hosts)
    host.env.disk_free = disk_free
    host.run("rollback", txid, "--yes")


def test_bluevm_vfio_undo_space_temp_files(hosts):
    # The undo removes half a copy first, and what a killed dracut left
    host, txid, built = _set_up_sized(hosts)
    host = _crash(host, ("rollback", txid, "--yes"), "rename", path=_image(NEW))
    _check_undo_limit(host, txid, 1000 - built)

    def killed(nth):
        """dracut and the computer end while the image number ``nth`` is written: OLD, then NEW"""
        host = hosts(prepare=lambda build: _put_image(build, OLD, b"x" * 1000))
        host.dracut(*[None] * (nth - 1), "killed")
        host = _crash(host, SETUP, "runner:after", nth, DRACUT)
        [txid] = fakes.txid_dirs(host.env.root)
        return host, txid

    host, txid = killed(2)
    left = os.path.getsize(host.path(_image(NEW) + ".tmp"))
    assert left
    assert host.read(_image(NEW)) == _plain(NEW)
    _check_undo_limit(host, txid, 1000 - left)
    # While OLD has the earlier image nothing has to fit, but /boot must not
    # be read-only: what is left has to go
    host, txid = killed(1)
    assert host.read(_image(OLD)) == b"x" * 1000
    host.env.disk_free = _space(boot=(0, 2 * GIB))
    _mounted(host, "ro")
    assert _codes(host.plan("rollback", txid, wanted=REFUSED)) == ["boot-read-only"]
    _mounted(host, "rw")
    host.run("rollback", txid, "--yes")
    assert host.read(_image(OLD) + ".tmp") is None


def test_bluevm_vfio_undo_space_build(hosts):
    # Somebody built the image since. It is built again, which needs room
    # in /var/tmp too, unless it fits the restored files as it is.
    def rebuilt():
        host = hosts(kernels=(NEW,))
        txid = host.apply(*SETUP)
        _other_image(host, NEW)
        return host, txid, os.path.getsize(host.path(_image(NEW)))

    host, txid, size = rebuilt()
    _check_undo_limit(host, txid, size)
    assert host.built() == [NEW] * 2
    host, txid, size = rebuilt()
    _check_undo_limit(host, txid, math.ceil(size * 2.3), "/var/tmp")
    host, txid, _size = rebuilt()
    _put_image(host.build, NEW, _plain("another"))
    host.env.disk_free = _space(boot=(0, 2 * GIB), var_tmp=(0, 3 * GIB))
    host.run("rollback", txid, "--yes")
    assert host.read(_image(NEW)) == _plain("another")


def test_bluevm_vfio_undo_space_later_kernel(hosts):
    # A kernel that came after the change has an image with early binding,
    # which is built again too
    host = hosts()
    txid = host.apply(*SETUP)
    _update(host)
    host.env.disk_free = _space(var_tmp=(0, 3 * GIB))
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["disk-space"]
    assert "/var/tmp has 0.0 MiB free, but dracut needs " in _texts(plan)


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_undo_space_kernel(hosts, command):
    # OLDEST is the fallback, NEW runs, and nobody needs OLD
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    txid = host.apply(*SETUP)
    if command == "remove-vfio":
        txid = host.apply(*REMOVE)
    host.env.disk_free = _space(boot=(0, 2 * GIB))
    texts = _texts(host.plan("rollback", txid, wanted=REFUSED))
    advice = "Remove an old kernel with 'sudo dnf remove kernel-core-%s'. " + AGAIN
    assert texts.endswith("\n" + advice % (OLD, txid))
    _dnf_removes(host.build, OLD)
    host.env.disk_free = _space()
    host.run("rollback", txid, "--yes")
    assert host.images(txid)[OLD] == "gone"


STILL_BOUND = "The computer still starts; the GPU stays on vfio-pci until this is finished."


class _FullBoot:
    """
    /boot fills up, or becomes read-only with the mount ``options``, when
    ``begin()`` is called: after the look that the undo takes first
    """

    def __init__(self, host, monkeypatch, options=None):
        self.host = host
        self.options = options
        self.on = False
        self._open, self._write = os.open, os.write
        host.env.disk_free = self.disk_free
        monkeypatch.setattr(os, "open", self.open)
        monkeypatch.setattr(os, "write", self.write)

    def begin(self):
        self.on = True
        if self.options:
            _mounted(self.host, self.options)

    def end(self):
        self.on = False
        self.host.build.remove("/proc/mounts")

    def _in_boot(self, fd):
        path = os.readlink("/proc/self/fd/%d" % fd)
        return self.on and (path + "/").startswith(self.host.path("/boot") + "/")

    def disk_free(self, path):
        full = path == "/boot" and self.on and not self.options
        return 0 if full else 200 * GIB, 400 * GIB

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        if self.options and flags & os.O_CREAT and dir_fd is not None and self._in_boot(dir_fd):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        return self._open(path, flags, mode, dir_fd=dir_fd)

    def write(self, fd, data):
        if not self.options and self._in_boot(fd):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return self._write(fd, data)


def _latest(host):
    return fakes.txid_dirs(host.env.root)[-1]


def _undo_problems(host, txid, *argv):
    """What the result of an undo that did not get through says, as lines"""
    argv = argv or ("rollback", txid, "--yes")
    messages = host.json(*argv, wanted=INCOMPLETE)["result"]["messages"]
    start = messages.index("The previous state was not restored completely:")
    assert messages[-1] == "Finish with these commands:"
    return messages[start + 1 : -1]


@pytest.mark.parametrize(
    ("options", "error", "advice"),
    [
        (
            None,
            "No space left on device",
            "Free some space in /boot: 1 MiB more is needed. " + AGAIN,
        ),
        (
            "ro",
            "Read-only file system",
            "Restart the computer, then run 'sudo bluevm-host rollback %s' again. If /boot is "
            "still read-only then, look at its line in /etc/fstab.",
        ),
    ],
)
def test_bluevm_vfio_undo_full_boot(hosts, monkeypatch, options, error, advice):
    # Drill D4: /boot was fine when the undo looked
    host = _set_up(hosts)
    txid = _latest(host)
    boot = _FullBoot(host, monkeypatch, options)
    host.env.faults = _Hook(UNDO_IMAGES, boot.begin)
    first, *others = _undo_problems(host, txid)
    failed = " ".join("%s: %s." % (_image(kver), error) for kver in (NEW, OLD))
    assert first == "%s %s %s" % (failed, advice % txid, STILL_BOUND)
    assert STILL_BOUND not in " ".join(others)
    # That is true: a restart changes nothing
    assert host.configured(OLD, NEW)
    assert host.read(MODPROBE_CONF) is None
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]
    # Now the obstacle is seen before anything else
    plan = host.plan("rollback", txid, wanted=REFUSED)
    assert _codes(plan) == ["boot-read-only" if options else "disk-space"]
    boot.end()
    host.run("rollback", txid, "--yes")
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]


def _restarted(hosts):
    return _set_up(hosts)


def _no_restart(hosts):
    # The GPU still has its host driver
    host = hosts()
    host.run(*SETUP)
    return host


def _other_image(host, *kernels):
    """Another program built images from the same files; they never are the same twice"""
    for kver in kernels:
        host.build.write(_image(kver), host.read(_image(kver)) + b"\n", mode=0o600)


def _with_new_kernel(hosts):
    # Its image did not get ready, so it does not start
    host = _set_up(hosts)
    _update(host)
    host.build.remove(_image(NEWER))
    return host


def _removed(hosts):
    # The images have no early binding while remove-vfio is taken back
    host = _set_up(hosts)
    host.run(*REMOVE)
    return host


@pytest.mark.parametrize(
    ("prepare", "begin", "options"),
    [
        (_no_restart, (UNDO_IMAGES, None), None),
        (_with_new_kernel, (UNDO_IMAGES, None), None),
        (_removed, (UNDO_IMAGES, None), None),
        # One of the two images is back
        (_restarted, ("create-temp", _image(OLD)), None),
        # ext4 found an error, so nobody knows what GRUB can read
        (_restarted, (UNDO_IMAGES, None), "rw,relatime,emergency_ro"),
    ],
    ids=["no-restart", "new-kernel", "remove-vfio", "half", "damaged"],
)
def test_bluevm_vfio_undo_full_boot_unsure(hosts, monkeypatch, prepare, begin, options):
    # How the computer starts until then is only said when it is known
    host = prepare(hosts)
    txid = _latest(host)
    boot = _FullBoot(host, monkeypatch, options)
    point, path = begin
    host.env.faults = _Hook(point, boot.begin, path=path)
    text = " ".join(_undo_problems(host, txid))
    assert ("Restart the computer, then" if options else "Free some space in /boot: ") in text
    assert STILL_BOUND not in text
    boot.end()
    host.run("rollback", txid, "--yes")


def test_bluevm_vfio_undo_full_boot_setup(hosts, monkeypatch):
    # setup-vfio fails and cannot put back the image that it has replaced.
    # The same command again would be refused; the rollback has to run.
    host = hosts()
    boot = _FullBoot(host, monkeypatch)
    host.dracut(None, "module")
    host.env.faults = _Hook(UNDO_IMAGES, boot.begin)
    text = " ".join(_undo_problems(host, None, *SETUP))
    txid = _latest(host)
    advice = "Free some space in /boot: 1 MiB more is needed. " + AGAIN % txid
    assert "%s: No space left on device. %s" % (_image(OLD), advice) in text
    assert STILL_BOUND not in text
    boot.end()
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_undo_full_build(hosts):
    # dracut finds no room although there seemed to be enough. It says the
    # same for both images, and what to do comes once.
    host = _set_up(hosts)
    txid = _latest(host)
    _other_image(host, OLD, NEW)
    host.dracut("before", "full")
    first, *others = _undo_problems(host, txid)
    assert first.count("No space left on device") == 2
    advice = "Free some space in /boot and /var/tmp. " + AGAIN % txid
    assert (first + " ".join(others)).count("Free some space") == 1
    # Another program built them, so nobody knows what they do
    assert first.endswith(". " + advice)
    host.run("rollback", txid, "--yes")
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_undo_full_twice(hosts, monkeypatch):
    # NEW cannot be copied back, and OLD, which somebody built since, cannot
    # be built: the text about the space comes with the first of them
    host = _set_up(hosts)
    txid = _latest(host)
    _other_image(host, OLD)
    boot = _FullBoot(host, monkeypatch)
    host.env.faults = _Hook(UNDO_IMAGES, boot.begin)
    host.dracut("full")
    problems = _undo_problems(host, txid)
    assert "%s: No space left on device. Free" % _image(NEW) in problems[0]
    assert "dracut could not build %s" % _image(OLD) in problems[1]
    assert "No space left on device" in problems[1]
    assert " ".join(problems).count("Free some space") == 1


def test_bluevm_vfio_undo_leftover_stays(hosts):
    # A temp image that cannot be removed does not make a rollback fail
    host = hosts()
    txid = host.apply(*SETUP)
    now = host.env.clock.next + datetime.timedelta(hours=1)
    host.env.clock.hold(now)
    path = host.build.leftover(NEW, 61, now)
    host.env.faults = fakes.FaultPlan().at("open-parent", 1, path)
    result = host.json("rollback", txid, "--yes")["result"]
    line = "%s was left by another dracut run; remove it with: %s"
    assert line % (path, _removes_leftover(NEW)) in result["messages"]


def test_bluevm_vfio_abandon_steps(hosts):
    # An image where there was none, and one that somebody built again
    # without the configuration, which needs no command
    host = hosts(prepare=lambda build: build.remove(_image(NEW)))
    txid = host.apply(*SETUP)
    _put_image(host.build, OLD, _plain("another"))
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    steps = [line.strip() for line in details if line.startswith("  sudo ")]
    assert steps == [
        "sudo rm -f " + DRACUT_CONF,
        "sudo rm -f " + MODPROBE_CONF,
        "sudo rm -f " + _image(NEW),
    ]


def test_bluevm_vfio_abandon_half_copied(hosts):
    # The crash came while a backup was copied back: the temp file is as
    # large as an image and has its command too
    host = hosts()
    txid = host.apply(*SETUP)
    host = _crash(host, ("rollback", txid, "--yes"), "rename", path=_image(NEW))
    names = [name for name in os.listdir(host.path("/boot")) if name.endswith(".tmp")]
    assert [name.rsplit(".", 2)[0] for name in names] == [".bluevm-initramfs-%s.img" % NEW]
    # That of an image with a longer name is not meant
    host.build.write("/boot/.bluevm-initramfs-%s.img.old" % NEW, "")
    host.build.write("/boot/.bluevm-initramfs-%s.imgs.0011aabb.tmp" % NEW, "")
    details = host.plan("rollback", txid, "--abandon")["changes"][0]["details"]
    copies = "sudo cp -T %s/initramfs/%s.img /boot/initramfs-%s.img"
    copies += " && sudo restorecon /boot/initramfs-%s.img"
    txdir = txn.TxStore.txdir(txid)
    assert [line.strip() for line in details if "/boot" in line and "sudo" in line] == [
        "sudo rm -f /boot/" + names[0],
        *(copies % (txdir, kver, kver, kver) for kver in (NEW, OLD)),
    ]


################
# Lost backups #
################


def test_bluevm_vfio_retention(hosts):
    # Section 5.8: only the newest applied change of a kernel keeps the
    # backup of its image. An older one is taken back by building the image.
    host = hosts()
    first = host.apply(*SETUP)
    backups = [txn.TxStore.txdir(first) + "/initramfs/%s.img" % kver for kver in (OLD, NEW)]
    assert [host.read(path) for path in backups] == [_plain(OLD), _plain(NEW)]
    second = host.apply(*REMOVE)
    assert [host.read(path) for path in backups] == [None, None]
    host.run("rollback", second, "--yes")
    assert host.configured(OLD, NEW)
    preview = _preview(host, first)
    for kver in (OLD, NEW):
        text = "Rebuild %s for %s (backup pruned)" % (_image(kver), kver)
        assert preview[_image(kver)] == ("update", {"undo": "rebuild"}, text)
    host.env.runner.calls.clear()
    host.run("rollback", first, "--yes")
    assert host.built() == [OLD, NEW]
    assert not host.configured(OLD, NEW)
    assert host.read(MODPROBE_CONF) is None


def test_bluevm_vfio_lost_backup(hosts):
    # SEC-08: the way out when the backups are gone
    host = hosts()
    txid = host.apply(*SETUP)
    for kver in (OLD, NEW):
        host.build.remove(txn.TxStore.txdir(txid) + "/initramfs/%s.img" % kver)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["state"] == "rollback-failed"
    assert host.images(txid) == {OLD: "undo-failed", NEW: "undo-failed"}
    assert result["manual_steps"] == [
        "sudo dracut --force %s %s" % (_image(kver), kver) for kver in (NEW, OLD)
    ] + ["sudo bluevm-host rollback " + txid]
    # The images are as setup-vfio made them, and the files are gone
    assert host.configured(OLD, NEW)
    assert host.read(MODPROBE_CONF) is None
    host.run(*REMOVE, wanted=REFUSED)
    host.run("rollback", txid, "--abandon", "--yes")
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)
    host.run(*SETUP)
    assert host.configured(OLD, NEW)


@pytest.mark.parametrize("current", [True, False])
def test_bluevm_vfio_lost_backup_one_file(hosts, current):
    # Before the change there was only the modprobe file, perhaps that of
    # another card. So the image of the change, which loads vfio-pci first,
    # is not what the restored files give, and that of the user's command is.
    text = CONFIG if current else CONFIG.replace(b"10de:2482", b"10de:2484")
    host = hosts(prepare=_write(MODPROBE_CONF, text))
    txid = host.apply(*SETUP)
    backup = txn.TxStore.txdir(txid) + "/initramfs/%s.img" % OLD
    host.build.write(backup, b"damaged", mode=0o600)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    assert result["manual_steps"][0] == "sudo dracut --force %s %s" % (_image(OLD), OLD)
    _by_somebody(host, OLD)
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.images(txid) == {OLD: "undone", NEW: "undone"}


@pytest.mark.parametrize("own", ["nothing", "ids", "force"])
def test_bluevm_vfio_lost_backup_building(hosts, own):
    # Here the crash came before the record knew that dracut had ended. So
    # the image counts as blueVM's, until the user's command has built it.
    # What files of the user put into that one is none of blueVM's business.
    host = _crash(hosts(), SETUP, "runner:after", path=DRACUT)
    if own == "ids":
        _foreign("vfio.conf")(host)
    elif own == "force":
        host.build.write("/etc/dracut.conf.d/mine.conf", 'force_drivers+=" vfio-pci "\n')
    [txid] = fakes.txid_dirs(host.env.root)
    backup = txn.TxStore.txdir(txid) + "/initramfs/%s.img" % OLD
    host.build.write(backup, b"damaged", mode=0o600)
    for _attempt in range(2):
        result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
        assert "initramfs/%s.img is missing or damaged." % OLD in " ".join(result["messages"])
        assert result["manual_steps"] == [
            "sudo dracut --force %s %s" % (_image(OLD), OLD),
            "sudo bluevm-host rollback " + txid,
        ]
    _by_somebody(host, OLD)
    host.env.runner.calls.clear()
    host.run("rollback", txid, "--yes")
    assert host.built() == []
    assert host.images(txid)[OLD] == "undone"
    assert MODPROBE_CONF not in fakes.FakeImage.read(host.env, _image(OLD)).files
    assert not host.configured(NEW)


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_abandon(hosts, monkeypatch, command):
    # After a crash in the second dracut call nobody takes the change back.
    # --abandon names every command for that, also for what dracut left
    # behind, and the next change sweeps the temp image.
    host = hosts()
    host.dracut(None, "timeout-copy")
    host = _crash(host, SETUP, UNDO_IMAGES)
    host.build.mkdir(fakes.FakeDracut.WORKDIR, 0o700)
    # Not dracut's: another name, a file, and the directory of another user,
    # because everybody can write to /var/tmp
    host.build.mkdir("/var/tmp/dracut.dwO9tQp.old")
    host.build.write("/var/tmp/dracut.d123456", "")
    host.build.mkdir("/var/tmp/dracut.d654321", 0o700)
    # Nor one that is gone when blueVM looks at it
    host.build.mkdir("/var/tmp/dracut.dzzzzzz", 0o700)
    lstat = host.env.hostfs.lstat

    def with_others(path):
        if path == "/var/tmp/dracut.dzzzzzz":
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        if path == "/var/tmp/dracut.d654321":
            return _lstat_as_other(lstat, path)
        return lstat(path)

    monkeypatch.setattr(host.env.hostfs, "lstat", with_others)
    [txid] = fakes.txid_dirs(host.env.root)
    leftover = _image(NEW) + ".tmp"
    plan = host.plan("rollback", txid, "--abandon")
    details = [line.strip() for line in plan["changes"][0]["details"]]
    steps = [line for line in details if line.startswith(("sudo ", "pgrep "))]
    backup = txn.TxStore.txdir(txid) + "/initramfs/%s.img" % OLD
    assert steps == [
        "sudo rm -f " + DRACUT_CONF,
        "sudo rm -f " + MODPROBE_CONF,
        _removes_leftover(NEW),
        "sudo cp -T %s %s && sudo restorecon %s" % (backup, _image(OLD), _image(OLD)),
        "pgrep -x dracut || sudo rm -rf /var/tmp/dracut.dwO9tQp",
    ]
    # What each image is now, and what the record says about it
    now = [txn.state_text(host.env.writer.state(_image(kver)).to_json()) for kver in (OLD, NEW)]
    states = {}
    for kver, status in ((OLD, "applied"), (NEW, "applying")):
        at = details.index("%s: %s" % (kver, status)) + 1
        states[kver] = [line.split(": ", 1) for line in details[at : at + 3]]
    assert [state[0] for state in states.values()] == [["Now", text] for text in now]
    assert states[OLD][2] == ["After the change", now[0]]
    assert hashlib.sha256(_plain(OLD)).hexdigest() in states[OLD][1][1]
    assert states[NEW][1:] == [["Before the change", now[1]], ["After the change", "not recorded"]]
    host.run("rollback", txid, "--abandon", "--yes")
    assert host.read(leftover) is not None
    assert host.read(MODPROBE_CONF) == CONFIG
    host.env.clock.advance(120)
    host.env.runner.calls.clear()
    second = host.apply(command, "--yes")
    assert host.read(leftover) is None
    [step] = [step for step in host.record(second)["steps"] if step["kind"] == "initramfs"]
    assert [each["path"] for each in step["leftovers"]] == [leftover]
    assert host.built() == ([NEW] if command == "setup-vfio" else [OLD, NEW])
    assert host.configured(OLD, NEW) == (command == "setup-vfio")


###############
# remove-vfio #
###############


def _invalid(host, operation):
    """The record of a newer bluevm-host, which this one cannot read; its transaction id"""
    txid = "20261220T080000Z-%s-00aa" % operation
    txn.TxStore(host.env).ensure_layout()
    host.build.mkdir(txn.TxStore.txdir(txid), 0o700)
    data = {"format": 2, "txid": txid, "operation": operation, "state": "applied"}
    path = txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME
    host.build.write(path, json.dumps(data), mode=0o600)
    return txid


def _by_hand(build, kernels=(OLD, NEW)):
    """Early binding without any record, as after a loss of /var/lib/bluevm"""
    build.write(MODPROBE_CONF, CONFIG)
    build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    dracut = fakes.FakeDracut(fakes.make_env(build.root, root=build.root))
    for kver in kernels:
        _put_image(build, kver, dracut.build(kver)[0].to_bytes())


def test_bluevm_vfio_remove(hosts):
    # The emergency exit needs no history, and the GPU may be anywhere
    def prepare(build):
        _by_hand(build)
        for address in (RTX, AUDIO):
            build.remove("/sys/bus/pci/devices/" + address)

    host = hosts(prepare=prepare)
    assert host.configured(OLD, NEW)
    plans = [each.plan("remove-vfio") for each in host.both()]
    for plan in plans:
        assert _changes(plan) == [
            ("file:" + MODPROBE_CONF, "remove"),
            ("file:" + DRACUT_CONF, "remove"),
            ("initramfs:" + NEW, "ensure"),
            ("initramfs:" + OLD, "ensure"),
        ]
        assert [change["params"] for change in plan["changes"][2:]] == [{"vfio": False}] * 2
        assert plan["changes"][2]["summary"] == (
            "Rebuild %s for %s without early binding" % (_image(NEW), NEW)
        )
        assert plan["reboot_required"]
        size = sum(len(host.read(_image(kver))) for kver in (OLD, NEW))
        assert plan["backup_bytes"] == size
    assert plans[0]["digest"] == plans[1]["digest"]
    images = [host.read(_image(kver)) for kver in (OLD, NEW)]
    txid = host.apply(*REMOVE)
    assert not host.configured(OLD, NEW)
    assert host.read(MODPROBE_CONF) is None
    assert host.read(DRACUT_CONF) is None
    assert host.read(RESCUE_IMAGE) == _plain("rescue")
    record = host.record(txid)
    assert record["reboot_required"]
    assert "fallback" not in record
    # Its rollback puts everything back
    host.run("rollback", txid, "--yes")
    assert [host.read(_image(kver)) for kver in (OLD, NEW)] == images
    assert host.read(MODPROBE_CONF) == CONFIG
    assert host.read(DRACUT_CONF) == vfio.DRACUT_TEXT.encode()


def test_bluevm_vfio_remove_nothing(hosts):
    host = hosts()
    assert host.run(*REMOVE) == NOTHING + "\n"
    assert host.built() == []
    # A normal user cannot see that, and says so
    user = host.user().plan("remove-vfio")
    assert _changes(user) == [("initramfs:" + NEW, "ensure"), ("initramfs:" + OLD, "ensure")]
    assert not user["complete_view"]
    assert user["digest"] == host.plan("remove-vfio")["digest"]
    # One image still has the configuration, or cannot be read
    for image in (fakes.FakeImage(OLD, {MODPROBE_CONF: CONFIG.decode()}).to_bytes(), b"cut"):
        host.build.write(_image(OLD), image, mode=0o600)
        host.env.runner.calls.clear()
        host.run(*REMOVE)
        assert host.built() == [OLD, NEW]
        assert not host.configured(OLD, NEW)
    # And one file alone is enough
    for path, text in ((MODPROBE_CONF, CONFIG), (DRACUT_CONF, vfio.DRACUT_TEXT)):
        host.build.write(path, text)
        assert _changes(host.plan("remove-vfio"))[0] == ("file:" + path, "remove")
        host.run(*REMOVE)
        assert host.read(path) is None
        assert host.run(*REMOVE) == NOTHING + "\n"


def test_bluevm_vfio_remove_no_image(hosts):
    # A kernel without an image gets one without early binding, which the
    # rollback removes again
    host = hosts(prepare=lambda build: (_by_hand(build), build.remove(_image(OLD))))
    before = host.tree()
    assert _planned(host.plan("remove-vfio")) == [NEW, OLD]
    txid = host.apply(*REMOVE)
    assert host.built() == [OLD, NEW]
    assert not host.configured(OLD, NEW)
    assert _preview(host, txid)[_image(OLD)] == (
        "remove",
        {"undo": "remove"},
        "Remove %s (there was none before the change)" % _image(OLD),
    )
    host.run("rollback", txid, "--yes")
    assert host.tree() == before


def test_bluevm_vfio_remove_no_kernel(hosts):
    # /boot is empty, as when it is not mounted: only the files go, and
    # nothing says that the GPU is free after the restart
    warning = (
        "No installed kernel was found, so no initramfs image is built again. If /boot is not "
        "mounted, mount it and run remove-vfio again."
    )
    host = hosts(prepare=lambda build: (_by_hand(build), _no_kernel(build)))
    for each in host.both():
        plan = each.plan("remove-vfio")
        assert _changes(plan) == [
            ("file:" + MODPROBE_CONF, "remove"),
            ("file:" + DRACUT_CONF, "remove"),
        ]
        assert (plan["warnings"], plan["notes"]) == ([warning], [])
    txid = host.apply(*REMOVE)
    assert host.read(MODPROBE_CONF) is None
    assert host.built() == []
    assert [step["kind"] for step in host.record(txid)["steps"]] == ["file", "file"]
    assert host.run(*REMOVE) == "%s\n%s\n" % (NOTHING, warning)


REMOVE_REFUSALS = {
    "foreign-modprobe": (_write(MODPROBE_CONF), "foreign-file"),
    "foreign-dracut": (_write(DRACUT_CONF), "foreign-file"),
    "foreign-link": (
        lambda build: build.symlink(DRACUT_CONF, "/etc/machine-id"),
        "foreign-file",
    ),
    "no-dracut": (lambda build: build.remove("/usr/bin/dracut"), "no-dracut"),
    "no-lsinitrd": (lambda build: build.remove("/usr/bin/lsinitrd"), "no-dracut"),
    "container": (_write("/run/.containerenv", ""), "container"),
    "package-manager": (_write("/proc/4242/comm", "dracut\n"), "package-manager"),
}


@pytest.mark.parametrize("name", REMOVE_REFUSALS)
def test_bluevm_vfio_remove_refusals(hosts, name):
    prepare, code = REMOVE_REFUSALS[name]
    host = hosts(prepare=lambda build: (_by_hand(build), prepare(build)))
    before = host.tree()
    plans = [each.plan("remove-vfio", wanted=REFUSED) for each in host.both()]
    assert [_codes(plan) for plan in plans] == [[code]] * 2
    assert plans[0]["digest"] == plans[1]["digest"]
    host.run(*REMOVE, wanted=REFUSED)
    assert host.tree() == before
    assert host.built() == []


def test_bluevm_vfio_remove_emergency(hosts):
    # What stops setup-vfio does not stop the emergency exit: no GPU, no
    # IOMMU, no monitor, another setting of vfio-pci, a default boot entry
    # that nobody knows, a host without BLS entries
    def prepare(build):
        _by_hand(build)
        _no_iommu(build)
        _monitor("disconnected")(build)
        build.write("/etc/modprobe.d/zz.conf", "options vfio-pci ids=8086:1533\n")
        build.write("/run/ostree-booted", "")

    host = hosts(prepare=prepare)
    fakes.FakeGrubby(host.env).script(fail=["default-index", "info"])
    assert len(set(_codes(host.plan("setup-vfio", wanted=REFUSED)))) > 3
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_remove_rescue(hosts):
    # The rescue image is never written, not even when somebody built it
    # again with the configuration; the plan says what that means
    host = hosts(prepare=_by_hand)
    image = fakes.FakeImage("rescue", {MODPROBE_CONF: CONFIG.decode()}).to_bytes()
    host.build.write(RESCUE_IMAGE, image, mode=0o600)
    text = (
        "The rescue image %s holds the configuration too, and blueVM never changes it: the rescue "
        "entry still gives the GPU to vfio-pci." % RESCUE_IMAGE
    )
    assert host.plan("remove-vfio")["warnings"] == [text]
    assert host.user().plan("remove-vfio")["warnings"] == []
    host.run(*REMOVE)
    assert host.read(RESCUE_IMAGE) == image
    assert host.run(*REMOVE) == "%s\n%s\n%s\n" % (NOTHING, text, RESCUE_AGAIN)


def _refused(host, argv):
    """The codes of the refusals of a real run"""
    return _codes(host.json(*argv, wanted=REFUSED)["plan"])


def test_bluevm_vfio_remove_beside_others(hosts):
    # The open-record rule of an emergency exit: only a record that shares
    # a change with it stops it. setup-vfio waits for every record.
    def half_done(build):
        _by_hand(build, (OLD,))

    host = _crash(hosts(prepare=half_done), ("setup-iommu", "--yes"), "rename", path=OTHER_IMAGE)
    [opened] = fakes.txid_dirs(host.env.root)
    assert host.record(opened)["state"] in txn.OPEN_STATES
    assert _refused(host, SETUP) == ["open-transaction"]
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)
    assert host.record(opened)["state"] in txn.OPEN_STATES

    host = _crash(hosts(), SETUP, "runner:after", path=DRACUT)
    assert _refused(host, REMOVE) == ["open-transaction"]
    host.run(*UNDO)
    assert host.run(*REMOVE) == NOTHING + "\n"

    for operation in ("setup-iommu", "install-hooks"):
        host = hosts(prepare=half_done)
        _invalid(host, operation)
        assert _refused(host, SETUP) == ["record-invalid"]
        host.run(*REMOVE)
        assert not host.configured(OLD, NEW)
    host = hosts(prepare=half_done)
    invalid = _invalid(host, "setup-vfio")
    assert _refused(host, REMOVE) == ["record-invalid"]
    host.run("rollback", invalid, "--abandon", "--yes")
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)


@pytest.mark.parametrize("argv", [SETUP, REMOVE])
def test_bluevm_vfio_satisfied(hosts, argv):
    # Only root can say that nothing is left to do. A record that is not
    # finished counts also when the files and images look finished, and so
    # does every refusal.
    setup = argv == SETUP
    operation = vfio.setup_vfio_operation() if setup else vfio.remove_vfio_operation()

    def satisfied(host):
        args = types.SimpleNamespace(gpu=None)
        return operation.plan(operation.inspect(host.env, args), args).satisfied

    host = hosts(prepare=_by_hand if setup else None)
    assert satisfied(host)
    assert not satisfied(host.user())
    plan = host.plan(argv[0])
    assert (plan["backup_bytes"], plan["reboot_required"]) == (0, False)
    assert host.run(*argv).startswith(NOTHING)
    host.build.write("/proc/77/comm", "dracut\n")
    assert not satisfied(host)
    assert _refused(host, argv) == ["package-manager"]
    host.build.remove("/proc/77")
    _invalid(host, "setup-vfio")
    assert not satisfied(host)
    assert _refused(host, argv) == ["record-invalid"]
    # A normal user does not see either that there is no image to look into
    host = hosts(prepare=lambda build: [build.remove(_image(kver)) for kver in (OLD, NEW)])
    assert satisfied(host) == (not setup)
    assert not satisfied(host.user())


@pytest.mark.parametrize("rollback_first", [True, False])
def test_bluevm_vfio_remove_open_beside_invalid(hosts, rollback_first):
    # S-R2-01: neither record keeps the other from being finished
    host = hosts(prepare=_by_hand)
    before = host.tree()
    host = _crash(host, REMOVE, "runner:after", path=DRACUT)
    [opened] = fakes.txid_dirs(host.env.root)
    invalid = _invalid(host, "setup-iommu")
    commands = [("rollback", opened, "--yes"), ("rollback", invalid, "--abandon", "--yes")]
    for argv in commands if rollback_first else reversed(commands):
        host.run(*argv)
    assert host.tree() == before
    assert host.record(opened)["state"] == "rolled-back"
    assert host.record(invalid)["state"] == "abandoned"
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)


@pytest.mark.parametrize(
    "order", [("setup-vfio", "install-hooks"), ("install-hooks", "setup-vfio")]
)
def test_bluevm_vfio_remove_after_downgrade(hosts, order):
    # As after a downgrade of the package: two records of a newer version
    host = hosts(prepare=_by_hand)
    for txid in [_invalid(host, operation) for operation in order]:
        host.run("rollback", txid, "--abandon", "--yes")
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)


##############
# The record #
##############

_GONE = object()


def _with(record, path, value):
    """A copy of ``record`` with ``value`` at ``path`` in its step of the images"""
    data = copy.deepcopy(record)
    target = data["steps"][-1]
    for name in path[:-1]:
        target = target[name]
    if value is _GONE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return data


def _why_invalid(record):
    """The reason why ``record`` is not valid, or None"""
    try:
        txn.validate_record(record, record["txid"])
    except txn.RecordInvalid as e:
        return str(e)
    return None


KERNEL = ("kernels", 0)
# (path in the step of the images, value, part of the reason)
BAD_STEPS = [
    (("purpose",), _GONE, "why it builds images"),
    (("purpose",), "other", "why it builds images"),
    # R7-H-08: the notes of a rollback depend on it
    (("config_created",), _GONE, "whether it created the configuration"),
    (("config_created",), None, "whether it created the configuration"),
    (("config_created",), 1, "config_created has a value that is not valid"),
    (("config_created",), "true", "config_created has a value that is not valid"),
    (("before_sha256",), "abc", "before_sha256 has a value that is not valid"),
    (("after_sha256",), None, "which configuration it set up"),
    (("kernels",), None, "does not list its kernels"),
    (("kernels",), [], "does not list its kernels"),
    (("others",), None, "the images that it left alone"),
    (("others",), [{"kver": OLDEST}], "cannot be read"),
    (("leftovers",), [{"path": 5, "size": 1, "mtime": 1}], "which leftovers it removed"),
    (("leftovers",), [{"path": "/boot/x.tmp", "size": 1, "mtime": "1"}], "which leftovers"),
    (("leftovers",), [{"path": "/boot/x.tmp"}], "cannot be read"),
    (KERNEL + ("status",), "done", "a kernel has an unknown status"),
    (KERNEL + ("status",), _GONE, "a kernel has an unknown status"),
    (KERNEL + ("image",), "/boot/initramfs-%s.img" % NEWER, "the image of another one"),
    (KERNEL + ("image",), _GONE, "the image of another one"),
    (KERNEL + ("pruned",), _GONE, "how far its image came"),
    (KERNEL + ("building",), None, "how far its image came"),
    (KERNEL + ("regenerate",), 1, "how far its image came"),
    (KERNEL + ("output",), 5, "the output of dracut is not a text"),
    (KERNEL + ("before",), None, "what its image was before"),
    (KERNEL + ("before", "ftype"), "dir", "was not a regular file"),
    (KERNEL + ("before", "sha256"), None, "cannot be read"),
    (KERNEL + ("backup",), None, "no backup of its earlier image"),
    (KERNEL + ("backup",), "../../etc/passwd", "backup has a value that is not valid"),
    (KERNEL + ("kver",), "../x", "kernels has a value that is not valid"),
]


def test_bluevm_vfio_record_validation(hosts):
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    host.build.leftover(NEW, 3600, host.env.clock.next)
    record = host.record(host.apply(*SETUP))
    assert _why_invalid(record) is None
    for path, value, text in BAD_STEPS:
        reason = _why_invalid(_with(record, path, value))
        assert text in str(reason), (path, value, reason)
    twice = _with(record, ("kernels", 1), record["steps"][-1]["kernels"][0])
    assert "lists a kernel twice" in _why_invalid(twice)
    # A kernel without its "before" in a step that has made its change
    added = vfio.KernelBuild(NEWER, vfio.ADDED_AFTER)
    added.regenerate = True
    more = _with(record, ("kernels",), record["steps"][-1]["kernels"] + [added.to_json()])
    assert "what was there before" in _why_invalid(more)

    # What the engine writes on its way there and back, also while dracut
    # builds the image of that kernel
    building = _with(more, ("kernels", -1, "building"), True)
    for status in ("undoing", "undo-failed", "undone"):
        assert _why_invalid(_with(more, ("status",), status)) is None
        assert _why_invalid(_with(building, ("status",), status)) is None
    # Only the undo builds the image of a kernel without its "before", and
    # an image that dracut may have replaced has a backup
    unasked = _with(_with(building, ("status",), "undoing"), ("kernels", -1, "regenerate"), False)
    assert "what its image was before" in _why_invalid(unasked)
    lost = _with(_with(record, KERNEL + ("status",), "undo-failed"), KERNEL + ("backup",), None)
    assert _why_invalid(lost) is None
    assert "no backup" in _why_invalid(_with(lost, KERNEL + ("building",), True))
    fresh = vfio.KernelBuild(OLD)
    pending = _with(_with(record, ("kernels",), [fresh.to_json()]), ("others",), None)
    assert _why_invalid(_with(pending, ("status",), "pending")) is None
    pruned = _with(_with(record, KERNEL + ("backup",), None), KERNEL + ("pruned",), True)
    assert _why_invalid(pruned) is None
    for status in vfio.KERNEL_STATUSES:
        assert _why_invalid(_with(record, KERNEL + ("status",), status)) is None
    assert _why_invalid(_with(record, KERNEL + ("output",), "dracut[W]: x")) is None
    # An image that was not there before has no backup
    absent = _with(
        _with(record, KERNEL + ("before",), {"exists": False}), KERNEL + ("backup",), None
    )
    assert _why_invalid(absent) is None

    # The step writes what it read
    [step] = [step for step in record["steps"] if step["kind"] == "initramfs"]
    assert vfio.InitramfsStep.from_json(step).to_json() == step


def test_bluevm_vfio_step_purpose():
    with pytest.raises(ValueError, match="Unknown purpose: other"):
        vfio.InitramfsStep([NEW], "other")
    step = vfio.InitramfsStep([NEW], vfio.REGENERATE)
    # The planner makes one line per kernel
    with pytest.raises(NotImplementedError):
        step.change()
    assert repr(step.kernels[0]) == "<KernelBuild %s pending>" % NEW


def test_bluevm_vfio_invalid_record(hosts):
    # The same on the host: nothing is concluded from such a record, and
    # nothing goes on before it is put aside
    host = hosts()
    txid = host.apply(*SETUP)
    path = txn.TxStore.txdir(txid) + "/" + txn.RECORD_NAME
    data = _with(host.record(txid), ("config_created",), "yes")
    host.build.write(path, json.dumps(data), mode=0o600)
    assert _refused(host, REMOVE) == ["record-invalid"]
    assert _refused(host, ("rollback", txid, "--yes")) == ["record-invalid"]
    host.run("rollback", txid, "--abandon", "--yes")
    host.run(*REMOVE)
    assert not host.configured(OLD, NEW)


def test_bluevm_vfio_record_fields(hosts):
    # Section 5.6
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    host.build.leftover(OLD, 3600, host.env.clock.next)
    record = host.record(host.apply(*SETUP))
    assert record["fallback"] == OLDEST
    assert record["reboot_required"] is True
    step = record["steps"][-1]
    assert set(step) == set(fakes.STEP_SAMPLES["initramfs"]) | {"index"}
    assert (step["purpose"], step["config_created"], step["derived"]) == ("configure", True, True)
    assert step["before_sha256"] is None
    assert step["after_sha256"] == hashlib.sha256(CONFIG).hexdigest()
    old = hashlib.sha256(_plain(OLDEST)).hexdigest()
    assert step["others"] == [{"kver": OLDEST, "sha256": old}]
    assert [each["path"] for each in step["leftovers"]] == [_image(OLD) + ".tmp"]
    for kernel, kver in zip(step["kernels"], (OLD, NEW)):
        assert set(kernel) == set(fakes.STEP_SAMPLES["initramfs"]["kernels"][0])
        assert (kernel["kver"], kernel["image"], kernel["status"]) == (
            kver,
            _image(kver),
            "applied",
        )
        assert kernel["before"]["sha256"] == hashlib.sha256(_plain(kver)).hexdigest()
        assert kernel["after"]["sha256"] == hashlib.sha256(host.read(_image(kver))).hexdigest()
        assert kernel["backup"] == "initramfs/%s.img" % kver
        assert {kernel[name] for name in ("building", "regenerate", "pruned")} == {False}
    record = host.record(host.apply(*REMOVE))
    step = record["steps"][-1]
    assert (step["purpose"], step["config_created"]) == ("regenerate", False)
    assert step["before_sha256"] == hashlib.sha256(CONFIG).hexdigest()
    assert step["after_sha256"] is None
    assert step["others"] == []


###############
# gpu-binding #
###############

BOUND = "Passthrough GPU binding at 0000:01:00.0"
PENDING = "Restart to apply the early binding of 0000:01:00.0"
NO_EFFECT = "Early binding did not take effect for 0000:01:00.0 (driver: %s)"
UNFINISHED = "0000:01:00.0 is not on vfio-pci while %s is unfinished"
STAYS = "After a normal restart 0000:01:00.0 stays with its host driver."
NONE_REMAINS = "No boot entry without early binding remains"
PRIMARY = "0000:01:00.0 is the primary display of the firmware"
RESCUE_LEFT = "The rescue entry is the fallback"
KERNEL_LEFT = "%s is the fallback kernel: it keeps the host driver until a kernel update removes it"
WOULD_START = "%s would start without the early binding that is set up for 0000:01:00.0"
OTHER_SETTING = "Another setting tells vfio-pci which devices to take"
UNREADABLE = "Files that can tell vfio-pci which devices to take cannot be read"

RUN_SETUP = (
    'Run "sudo bluevm-host setup-vfio" and restart. The integrated GPU keeps driving the desktop.'
)
REBUILD = "Run 'sudo bluevm-host setup-vfio', then restart."
NORMAL_BOOT = (
    "Restart into the default boot entry. If its screen stays dark, run "
    '"sudo bluevm-host remove-vfio" here first.'
)
ASK_ROOT = (
    " If the default boot entry starts this boot again, run 'sudo bluevm-host check' for the "
    "reason."
)
DIAGNOSE = (
    "Look at 'lspci -nnk -s 0000:01:00' and 'journalctl -k -b | grep -i vfio' for the reason."
)
TEST_IMAGE = " Run 'sudo bluevm-host check' to test the running kernel's initramfs image."
SSH = "Keep the monitor on the motherboard output and keep another way to log in, such as SSH."
RESCUE_COMMANDS = (
    "sudo rm -f /boot/vmlinuz-0-rescue-* /boot/initramfs-0-rescue-*.img\n"
    'sudo sh -c "rm -f /boot/loader/entries/*-0-rescue.conf"\n'
    'sudo kernel-install add "$(uname -r)" "/lib/modules/$(uname -r)/vmlinuz"'
)
RESCUE_NEEDS = (
    "A new rescue entry needs about 400 MB of free space in /boot; 'df -h /boot' shows how much is "
    "left. To make one, run "
)
NEW_RESCUE = (
    RESCUE_NEEDS + "'sudo bluevm-host remove-vfio', then these commands, which take a few minutes, "
    "and then 'sudo bluevm-host setup-vfio':\n" + RESCUE_COMMANDS
)
# The same while early binding is off
RESCUE_AGAIN = RESCUE_NEEDS + "these commands, which take a few minutes:\n" + RESCUE_COMMANDS
GET_BACK = "%s\n%s\n%s" % (SSH, NEW_RESCUE, DARK)
NOT_BOUND = "blueVM VMs that use this GPU do not start until every function is on vfio-pci."
NO_RECORD = (
    "No record shows when the configuration was written; if that was after the last restart, "
    "restart first."
)
NO_DETACH = "Do not detach the card by hand ('virsh nodedev-detach') while the host runs"


def _titles(host):
    """[(status, title)] of the results of gpu-binding"""
    return [(item["status"], item["title"]) for item in host.checks()]


def _add_argument(host, text):
    """This start had ``text`` on the kernel command line too"""
    host.build.cmdline("%s %s" % (host.read("/proc/cmdline").decode().strip(), text))


def _set_up(hosts, **kwargs):
    """A host with setup-vfio applied and the restart done"""
    host = hosts(**kwargs)
    host.run(*SETUP)
    host.reboot()
    assert host.binding()["status"] == "ok"
    return host


def _take_away(host, driver="nouveau"):
    """The display function as after a start without early binding, or on no driver at all"""
    host.build.rebind(RTX, driver, driver)


def test_bluevm_vfio_binding_none(hosts):
    # Without an NVIDIA GPU there is nothing to say
    host = hosts(prepare=lambda build: build.remove("/sys/bus/pci/devices/" + RTX))
    for each in host.both():
        assert each.checks() == []


@pytest.mark.parametrize("driver", ["nouveau", None])
def test_bluevm_vfio_binding(hosts, driver):
    # O-W17: a function on no driver stops a VM as well as one on nouveau
    host = hosts()
    _take_away(host, driver)
    for each in host.both():
        [item] = each.checks()
        assert item["id"] == "gpu-binding:" + RTX
        assert (item["status"], item["title"]) == ("error", BOUND)
        assert (item["advice"], item["action"]) == (RUN_SETUP, "setup-vfio")
        lines = item["detail"].splitlines()
        assert lines[1:3] == ["0000:01:00.1 (audio, 10de:228b): driver snd_hda_intel.", NOT_BOUND]
        if driver is None:
            assert lines[0] == "0000:01:00.0 (display, 10de:2482): no driver."
        else:
            assert re.fullmatch(
                r"0000:01:00\.0 \(display, 10de:2482\): driver nouveau; /dev/dri/card\d and "
                r"/dev/dri/render\w+ exist\.",
                lines[0],
            )
        assert lines[3].startswith(NO_DETACH)
        assert len(lines) == 4

    # The configuration waits for a restart: root knows it from the record,
    # a normal user from the journal
    host.run(*SETUP)
    for each in host.both():
        item, fallback = each.checks()
        assert (item["status"], item["title"]) == ("warning", PENDING)
        assert (item["advice"], item["action"]) == ("Restart the computer.", None)
        assert "\n" + NOT_BOUND in item["detail"]
        assert (fallback["status"], fallback["title"]) == ("info", RESCUE_LEFT)

    # Without the bookkeeping nobody knows whether a restart is all it takes
    kept = host.path(txn.STATE_DIR) + ".kept"
    os.rename(host.path(txn.STATE_DIR), kept)
    for each in host.both():
        item = each.binding()
        assert (item["status"], item["action"]) == ("error", None)
        name = "nouveau, snd_hda_intel" if driver else "snd_hda_intel"
        assert item["title"] == NO_EFFECT % name
        assert NO_RECORD in item["detail"].splitlines()
    os.rename(kept, host.path(txn.STATE_DIR))

    host.reboot()
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("info", RESCUE_LEFT)]
        assert each.binding()["detail"] == (
            "0000:01:00.0 (display, 10de:2482): driver vfio-pci.\n"
            "0000:01:00.1 (audio, 10de:228b): driver vfio-pci."
        )
    # The information is complete for root only
    lines = host.run("check", "--setup-only").splitlines()
    assert lines[-1] == "No problems found."
    lines = host.user().run("check", "--setup-only").splitlines()
    assert lines[-1] != "No problems found."


def test_bluevm_vfio_binding_function_lines(hosts):
    # Every kind of function, known or not
    def prepare(build):
        _usb_function(build)
        build.pci("0000:01:00.3", 0x10DE, 0x1AD9, 0x0C8000, None, group=1)
        build.pci("0000:01:00.4", 0x10DE, 0x1111, 0x020000, None, group=1)
        build.remove("/sys/class/drm/renderD129")
        build.remove(build.devpaths[RTX] + "/drm/renderD129")
        build.remove("/dev/dri/renderD129")

    host = hosts(prepare=prepare)
    host.build.write(host.build.devpaths["0000:01:00.4"] + "/class", "x\n")
    lines = host.binding()["detail"].splitlines()
    assert lines[:5] == [
        "0000:01:00.0 (display, 10de:2482): driver nouveau; /dev/dri/card1 exists.",
        "0000:01:00.1 (audio, 10de:228b): driver snd_hda_intel.",
        "0000:01:00.2 (USB, 10de:1ad8): driver xhci_hcd.",
        "0000:01:00.3 (serial bus, 10de:1ad9): no driver.",
        "0000:01:00.4 (unknown class, 10de:1111): no driver.",
    ]
    host.build.write(host.build.devpaths["0000:01:00.4"] + "/class", "0x020000\n")
    host.build.write(host.build.devpaths["0000:01:00.4"] + "/device", "x\n")
    assert host.binding()["detail"].splitlines()[4] == (
        "0000:01:00.4 (class 020000, unknown id): no driver."
    )


USB_CARD = (
    "This card has a USB controller of its own, which some cards use for a USB-C port. The host "
    "takes the controller at every boot, so a restart does not help, and blueVM cannot give such a "
    "card to a VM yet."
)
OTHER_CARD = "The VM needs an NVIDIA GPU without a USB controller."


@pytest.mark.parametrize("driver", ["xhci_hcd", "pci-stub", None])
def test_bluevm_vfio_binding_usb_card(hosts, driver):
    # S7N-01: setup-vfio refuses a card with a USB controller, so nobody is
    # sent there, whatever else is wrong with this start. U-1: the other
    # results would do so, or ask for a change that does not help the card.
    def prepare(build):
        _builtin("usb/host/xhci-pci")(build)
        build.rebind(THIRD, driver, driver and driver.replace("-", "_"))

    host = hosts(prepare=prepare)
    assert _codes(host.plan("setup-vfio", wanted=REFUSED)) == ["builtin-driver"]
    lines = [
        "0000:01:00.0 (display, 10de:2482): driver nouveau; /dev/dri/card1 and "
        "/dev/dri/renderD129 exist.",
        "0000:01:00.1 (audio, 10de:228b): driver snd_hda_intel.",
        "0000:01:00.2 (USB, 10de:1ad8): %s." % ("driver " + driver if driver else "no driver"),
        NOT_BOUND,
        USB_CARD,
        NO_DETACH + "; that is the runtime detach blueVM avoids.",
    ]

    def check():
        for each in host.both():
            [item] = each.checks()
            assert (item["status"], item["title"]) == ("error", BOUND)
            assert item["detail"].splitlines() == lines
            assert (item["advice"], item["action"]) == (OTHER_CARD, None)

    check()
    # From here on the card is the boot display too
    host.build.write(host.build.devpaths[RTX] + "/boot_vga", "1\n")
    check()
    # Settings of somebody else, and a file in the place of blueVM's
    _foreign("vfio.conf")(host)
    _add_argument(host, "module_blacklist=vfio_pci")
    check()
    host.build.write(MODPROBE_CONF, "options vfio-pci ids=10de:2482\n")
    check()
    # Files of blueVM for the whole card, from a kernel with that driver as a
    # module, bind the rest of the card
    ids = "10de:228b,10de:2482"
    host.build.write(MODPROBE_CONF, CONFIG.decode().replace(ids, "10de:1ad8," + ids))
    host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    check()
    host.build.rebind(RTX, "vfio-pci", "vfio_pci")
    host.build.rebind(AUDIO, "vfio-pci", "vfio_pci")
    lines[0] = "0000:01:00.0 (display, 10de:2482): driver vfio-pci."
    lines[1] = "0000:01:00.1 (audio, 10de:228b): driver vfio-pci."
    check()
    # While a change is unfinished, only finishing it helps, and nobody knows
    # what the next start gives to vfio-pci
    txid = _invalid(host, "setup-vfio")
    assert _titles(host) == [("error", UNFINISHED % txid), ("error", PRIMARY)]
    assert USB_CARD not in host.binding()["detail"]
    # Once somebody has bound the controller too, the card is like any other
    host.build.rebind(THIRD, "vfio-pci", "vfio_pci")
    for each in host.both():
        assert _titles(each)[:2] == [("ok", BOUND), ("error", PRIMARY)]


def test_bluevm_vfio_binding_usb_card_beside(hosts):
    # Beside it, or beside a USB controller of the computer, any other card
    # keeps its way to vfio-pci
    second = "0000:05:00.0"

    def two(build):
        _builtin("usb/host/xhci-pci")(build)
        build.pci(second, 0x10DE, 0x2204, 0x030000, "nouveau", "nouveau", False, 12)
        build.pci("0000:05:01.0", 0x10DE, 0x1AD8, 0x0C0330, "xhci_hcd", "xhci_pci", group=13)

    host = hosts(prepare=two)
    advice = RUN_SETUP.replace("setup-vfio", "setup-vfio --gpu " + second)
    for each in host.both():
        assert [(item["id"], item["advice"], item["action"]) for item in each.checks()] == [
            ("gpu-binding:" + RTX, OTHER_CARD, None),
            ("gpu-binding:" + second, advice, "setup-vfio"),
        ]


def _with_argument(text):
    return lambda host: _add_argument(host, text)


def _rescue_booted(host):
    host.build.cmdline("BOOT_IMAGE=(hd0,gpt2)/vmlinuz-0-rescue-%s ro quiet" % fakes.MACHINE_ID)


def _iommu_off(argument):
    def prepare(host):
        _no_iommu(host.build)
        _add_argument(host, argument)

    return prepare


def _plain_kernel(host):
    """The running kernel is a new one whose image knows nothing of vfio-pci"""
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    host.build.running_kernel(NEWER)


def _foreign(name, text="options vfio-pci ids=8086:1533\n"):
    return lambda host: host.build.write("/etc/modprobe.d/" + name, text)


BLACKLISTED = "This start had vfio_pci in the module_blacklist= argument of the kernel."
UNKNOWN_CAUSE = "The configuration files are in place, but they had no effect."
# An image can hold the lines of a file; an argument ends with the restart
REMOVE_FILE = REMOVE_THESE + " Then run 'sudo bluevm-host setup-vfio' and restart the computer."
REMOVE_ARGUMENT = REMOVE_THESE + " Restart the computer."
REMOVE_BOTH = REMOVE_FILE.replace(
    " Then", " Run 'sudo bluevm-host remove-vfio' and restart the computer. Then"
)
IOMMU_ADVICE = "Do what the check of the IOMMU parameters says, then restart."
# name: (what is wrong with this start, a line of the detail, the advice for
# root, that for a normal user)
CAUSES = {
    "blacklist": (
        _with_argument("module_blacklist=vfio_pci"),
        BLACKLISTED,
        NORMAL_BOOT,
        NORMAL_BOOT + ASK_ROOT,
    ),
    "blacklist-list": (
        _with_argument("module_blacklist=x module_blacklist=nouveau,vfio_pci"),
        BLACKLISTED,
        NORMAL_BOOT,
        NORMAL_BOOT + ASK_ROOT,
    ),
    # R5-S-10: with the GRUB device in front only the file name tells
    "rescue": (
        _rescue_booted,
        "The rescue entry was started, whose image has no early binding.",
        NORMAL_BOOT,
        NORMAL_BOOT + ASK_ROOT,
    ),
    "foreign-ids": (
        _foreign("vfio.conf"),
        'line 1: "options vfio-pci ids=8086:1533"',
        REMOVE_FILE,
        REMOVE_FILE,
    ),
    "foreign-command": (
        _foreign("a.conf", "install vfio-pci /usr/local/bin/override\n"),
        'a.conf, line 1: "install vfio-pci /usr/local/bin/override"',
        REMOVE_FILE,
        REMOVE_FILE,
    ),
    "foreign-argument": (
        _with_argument("vfio_pci.ids="),
        '/proc/cmdline: "vfio_pci.ids="',
        REMOVE_ARGUMENT,
        REMOVE_ARGUMENT,
    ),
    "foreign-both": (
        lambda host: (_foreign("vfio.conf")(host), _add_argument(host, "vfio_pci.ids=1:2")),
        '"options vfio-pci ids=8086:1533"; /proc/cmdline: "vfio_pci.ids=1:2"',
        REMOVE_BOTH,
        REMOVE_BOTH,
    ),
    "iommu": (
        _iommu_off("amd_iommu=off"),
        "The IOMMU is off: this computer has no IOMMU groups. The kernel command line has "
        "amd_iommu=off.",
        IOMMU_ADVICE,
        IOMMU_ADVICE,
    ),
    "iommu-unsaid": (
        lambda host: _no_iommu(host.build),
        "The IOMMU is off: this computer has no IOMMU groups.",
        IOMMU_ADVICE,
        IOMMU_ADVICE,
    ),
    "image": (
        _plain_kernel,
        None,
        REBUILD,
        DIAGNOSE + TEST_IMAGE,
    ),
    "unknown": (lambda host: None, UNKNOWN_CAUSE, DIAGNOSE, DIAGNOSE + TEST_IMAGE),
    # These have no effect on vfio-pci, so they are no cause
    "blacklist-dash": (
        _with_argument("module_blacklist=vfio-pci modprobe.blacklist=vfio_pci"),
        UNKNOWN_CAUSE,
        DIAGNOSE,
        DIAGNOSE + TEST_IMAGE,
    ),
    "blacklist-replaced": (
        _with_argument("module_blacklist=vfio_pci module_blacklist=vfio"),
        UNKNOWN_CAUSE,
        DIAGNOSE,
        DIAGNOSE + TEST_IMAGE,
    ),
    # Only GRUB passes BOOT_IMAGE=, and nothing else names the kernel
    "other-boot-loader": (
        lambda host: host.build.cmdline("initrd=/vmlinuz-0-rescue-1 ro quiet"),
        UNKNOWN_CAUSE,
        DIAGNOSE,
        DIAGNOSE + TEST_IMAGE,
    ),
    "foreign-earlier": (_foreign("a.conf"), UNKNOWN_CAUSE, DIAGNOSE, DIAGNOSE + TEST_IMAGE),
    "foreign-same": (
        _foreign("zz.conf", "options vfio-pci ids=10de:228B,10de:2482,8086:1533\n"),
        UNKNOWN_CAUSE,
        DIAGNOSE,
        DIAGNOSE + TEST_IMAGE,
    ),
}


@pytest.mark.parametrize("driver", ["nouveau", None])
@pytest.mark.parametrize("name", CAUSES)
def test_bluevm_vfio_binding_causes(hosts, name, driver):
    # R4-S-01: after the restart it is never "Restart to apply" again, and
    # the advice fits what is wrong
    prepare, text, *wanted = CAUSES[name]
    host = _set_up(hosts)
    prepare(host)
    _take_away(host, driver)
    for each, advice in zip(host.both(), wanted):
        item = each.binding()
        assert (item["status"], item["title"]) == ("error", NO_EFFECT % (driver or "none"))
        assert item["advice"] == advice
        assert item["action"] == ("setup-vfio" if advice == REBUILD else None)
        lines = item["detail"].splitlines()
        assert NO_RECORD not in lines
        assert lines[-1].startswith(NO_DETACH)
        if text is not None:
            assert lines[-2] == text if text.endswith(".") else text in lines[-2]
        elif each is host:
            assert lines[-2] == (
                "%(image)s does not hold /etc/modprobe.d/bluevm-vfio.conf. %(image)s does not "
                "load vfio-pci before the other drivers. %(image)s does not hold the module "
                "vfio-pci." % {"image": _image(NEWER)}
            )
        else:
            assert lines[-2] == UNKNOWN_CAUSE


def test_bluevm_vfio_binding_running_unknown(hosts):
    # Without the version of the running kernel nothing is said about it
    host = _set_up(hosts, kernels=(NEW,), rescue=False)
    host.build.write("/proc/sys/kernel/osrelease", "-not a version\n")
    _take_away(host)
    for each, advice in zip(host.both(), (DIAGNOSE, DIAGNOSE + TEST_IMAGE)):
        item = each.binding()
        assert item["detail"].splitlines()[-2] == UNKNOWN_CAUSE
        assert item["advice"] == advice


def _by_somebody(host, *kernels):
    """Another dracut run, such as that of a kernel update, builds images from the files in /etc"""
    for kver in kernels:
        fakes.FakeDracut(host.env)(["dracut", "--force", _image(kver), kver], None)


def test_bluevm_vfio_binding_kept_setting(hosts):
    # S5-V-01: dracut copies every modprobe file into the images, and there
    # its ids stay when the file is gone from /etc. The advice of each step
    # leads out.
    name, line = "/etc/modprobe.d/vfio.conf", "options vfio-pci ids=8086:1533"
    host = _set_up(hosts)
    _foreign("vfio.conf")(host)
    _by_somebody(host, OLD, NEW)
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]
    item = host.binding()
    assert item["title"] == NO_EFFECT % "nouveau, snd_hda_intel"
    assert '%s, line 1: "%s"' % (name, line) in item["detail"]
    assert item["advice"] == REMOVE_FILE
    host.build.remove(name)

    # Whoever restarts before setup-vfio runs is told where the ids are now
    host.reboot()
    text = '%s holds another setting of vfio-pci that replaces blueVM\'s: %s, line 1: "%s".'
    items = host.checks()
    assert items[0]["title"] == NO_EFFECT % "nouveau, snd_hda_intel"
    assert items[0]["detail"].splitlines()[-2] == text % (_image(NEW), name, line)
    assert (items[0]["advice"], items[0]["action"]) == (REBUILD, "setup-vfio")
    assert items[1]["title"] == WOULD_START % ("%s and %s" % (NEW, OLD))
    assert (items[1]["advice"], items[1]["action"]) == (REBUILD, "setup-vfio")
    assert items[1]["detail"].splitlines() == [
        text % (_image(kver), name, line) for kver in (NEW, OLD)
    ]
    # A normal user cannot look into the images
    assert host.user().binding()["detail"].splitlines()[-2] == UNKNOWN_CAUSE
    host.env.runner.calls.clear()
    host.run(*SETUP)
    assert host.built() == [OLD, NEW]
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]


def test_bluevm_vfio_binding_omit_drivers(hosts):
    # drills-14: images as an older blueVM accepted them, or as dracut built
    # them after the file came. The next steps lead out.
    leaves_out = OMIT + " tells dracut to leave out vfio."
    first = "First remove vfio from the omit_drivers line in %s. " % OMIT
    host = _set_up(hosts)
    host.build.write(OMIT, 'omit_drivers+=" [ vfio vfio "\n')
    for each in host.both():
        # Nothing is wrong yet
        assert _titles(each) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    host.build.write(OMIT, 'omit_drivers+=" vfio "\n')
    _by_somebody(host, OLD, NEW)
    host.reboot()
    # What the drill saw
    assert _drivers(host, RTX, AUDIO) == ["nouveau", VFIO]
    lacks = "%s lacks modules that vfio-pci needs: vfio."
    causes = (lacks % _image(NEW), "The boot images can lack modules that vfio-pci needs.")
    for each, text in zip(host.both(), causes):
        item = each.binding()
        assert (item["status"], item["title"]) == ("error", NO_EFFECT % "nouveau")
        assert item["detail"].splitlines()[-2] == "%s %s" % (text, leaves_out)
        assert (item["advice"], item["action"]) == (first + REBUILD, "setup-vfio")
    [item] = [item for item in host.checks() if "would start" in item["title"]]
    assert (item["title"], item["advice"]) == (
        WOULD_START % ("%s and %s" % (NEW, OLD)),
        first + REBUILD,
    )
    wanted = [line for kver in (NEW, OLD) for line in (lacks % _image(kver), leaves_out)]
    assert item["detail"].splitlines() == wanted
    host.build.remove(OMIT)
    host.env.runner.calls.clear()
    host.run(*SETUP)
    assert host.built() == [OLD, NEW]
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    # Before the first setup-vfio, which would fail
    host = hosts()
    host.build.write(OMIT, 'omit_drivers+=" [ vfio vfio "\n')
    for each in host.both():
        assert each.binding()["advice"] == first + RUN_SETUP


NVME, NVME_LINE = "0000:02:00.0", "options vfio-pci ids=144d:a808\n"


def _nvme_root(build):
    """The controller of the root disk"""
    build.pci(NVME, 0x144D, 0xA808, 0x010802, "nvme", "nvme", group=5)
    build.block("nvme0n1", NVME, ("nvme0n1p1",), devnum="259:0")
    build.mountinfo([(60, 1, "259:1", "/", "/", "ext4", "/dev/nvme0n1p1", "rw")])
    build.mounts([("/dev/nvme0n1p1", "/", "ext4", "rw")])


def test_bluevm_vfio_binding_kept_disk(hosts):
    # The same while everything is still bound: with the next start vfio-pci
    # would take the controller of the root disk
    host = _set_up(hosts, prepare=_nvme_root)
    _foreign("vfio.conf", NVME_LINE)(host)
    _by_somebody(host, NEW)
    host.build.remove("/etc/modprobe.d/vfio.conf")
    [bound, item, fallback] = host.checks()
    assert (bound["status"], fallback["status"]) == ("ok", "info")
    assert (item["status"], item["title"]) == ("warning", WOULD_START % NEW)
    assert item["detail"].splitlines()[-1] == (
        "%s holds file systems of this computer, so it might not start any more." % NVME
    )
    assert (item["advice"], item["action"]) == (REBUILD, "setup-vfio")
    restarted = Host(_copies(host)())
    restarted.reboot()
    assert _drivers(restarted, RTX, NVME) == ["nouveau", VFIO]
    host.run(*SETUP)
    host.reboot()
    assert _drivers(host, RTX, NVME) == [VFIO, "nvme"]
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]


def test_bluevm_vfio_foreign_advice_followed(hosts):
    # An argument of this start only goes with a restart, and here that
    # would lose the root disk to the images, so remove-vfio comes first
    host = _set_up(hosts, prepare=_nvme_root)
    _foreign("vfio.conf", NVME_LINE)(host)
    _by_somebody(host, OLD, NEW)
    _add_argument(host, "vfio-pci." + FOREIGN)
    item = host.checks()[2]
    assert (item["title"], item["advice"]) == (OTHER_SETTING, REMOVE_BOTH)
    host.build.remove("/etc/modprobe.d/vfio.conf")
    restarted = Host(_copies(host)())
    restarted.reboot()
    assert _drivers(restarted, NVME) == [VFIO]
    host.run("remove-vfio", "--yes")
    host.reboot()
    assert _drivers(host, RTX, NVME) == ["nouveau", "nvme"]
    host.run(*SETUP)
    host.reboot()
    assert _drivers(host, RTX, NVME) == [VFIO, "nvme"]
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]


def test_bluevm_vfio_binding_kept_fallback(hosts):
    # Images from before setup-vfio, with the files of an old guide that is
    # gone from /etc: neither the plan nor the check may call such an image
    # a way back
    def prepare(build):
        text = "options vfio-pci ids=10de:2482,10de:228b\nsoftdep nouveau pre: vfio-pci\n"
        text += "softdep snd_hda_intel pre: vfio-pci\n"
        build.write("/etc/modprobe.d/vfio.conf", text)
        dracut = fakes.FakeDracut(fakes.make_env(build.root, root=build.root))
        for kver in (OLD, NEW):
            _put_image(build, kver, dracut.build(kver)[0].to_bytes())
        build.remove("/etc/modprobe.d/vfio.conf")

    host = hosts(rescue=False, prepare=prepare)
    plan = host.plan("setup-vfio")
    assert plan["warnings"] == ["%s has early binding already." % _image(OLD), WARN_NONE_LEFT]
    assert not [note for note in plan["notes"] if OLD in note]
    host.run(*SETUP)
    host.reboot()
    assert _titles(host)[-1] == ("warning", NONE_REMAINS)
    host.reboot(OLD)
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]


def _own_card(host):
    """Another model in the slot of the passthrough GPU, whose configuration is not the old one"""
    host.build.pci(
        RTX, 0x10DE, 0x2484, 0x030000, "nouveau", "nouveau", False, 1, ("card1", "renderD129")
    )


LEFT_ALONE = "setup-vfio leaves this image alone, so build it with 'sudo dracut --force %s %s'."


@pytest.mark.parametrize("name", ["damaged", "other-card"])
def test_bluevm_vfio_binding_left_alone(hosts, name):
    # S5-V-02: without a rescue entry setup-vfio leaves the image of one
    # kernel alone, also when that image is no way back. A second run would
    # do nothing about it, so the advice is another command.
    host = hosts(rescue=False)
    if name == "damaged":
        _put_image(host.build, OLD, b"damaged")
    else:
        host.run(*SETUP)
        _by_somebody(host, OLD)
        _own_card(host)
    assert host.record(host.apply(*SETUP))["fallback"] is None
    host.reboot()
    assert _titles(host) == [
        ("ok", BOUND),
        ("warning", WOULD_START % OLD),
        ("warning", NONE_REMAINS),
    ]
    item = host.checks()[1]
    assert (item["advice"], item["action"]) == (LEFT_ALONE % (_image(OLD), OLD), None)
    host.env.runner.calls.clear()
    assert NOTHING in host.run(*SETUP)
    assert host.built() == []

    # A kernel that setup-vfio builds has a result of its own
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    items = [item for item in host.checks() if "would start" in item["title"]]
    assert [(item["title"], item["advice"], item["action"]) for item in items] == [
        (WOULD_START % NEWER, REBUILD, "setup-vfio"),
        (WOULD_START % OLD, LEFT_ALONE % (_image(OLD), OLD), None),
    ]
    # Another setting would go into that image too
    _foreign("a.conf")(host)
    first = "First remove the other settings of vfio-pci that are named here. "
    items = [item for item in host.checks() if "would start" in item["title"]]
    assert items[1]["advice"] == first + LEFT_ALONE % (_image(OLD), OLD)
    # and dracut would leave a module out of it
    host.build.write(OMIT, 'omit_drivers+=" vfio "\n')
    first += "First remove vfio from the omit_drivers line in %s. " % OMIT
    items = [item for item in host.checks() if "would start" in item["title"]]
    assert items[1]["advice"] == first + LEFT_ALONE % (_image(OLD), OLD)
    host.build.remove(OMIT)
    host.build.remove("/etc/modprobe.d/a.conf")
    # An argument of a boot entry does not
    entry = host.read(_entry_path(OLD))
    _entry_argument(host, OLD, "vfio-pci.ids=8086:1533")
    items = [item for item in host.checks() if "would start" in item["title"]]
    assert items[1]["advice"] == LEFT_ALONE % (_image(OLD), OLD)
    host.build.write(_entry_path(OLD), entry)

    # The command helps
    _by_somebody(host, OLD)
    host.run(*SETUP)
    assert _titles(host) == [("ok", BOUND), ("warning", NONE_REMAINS)]


def test_bluevm_vfio_binding_left_recorded(hosts):
    # setup-vfio goes on leaving the recorded fallback alone when a kernel
    # that is even older appears, and builds the image of that one
    host = _set_up(hosts, rescue=False)
    host.build.kernel(OLDEST)
    _put_image(host.build, OLDEST, _plain(OLDEST))
    [item] = [item for item in host.checks() if "would start" in item["title"]]
    assert (item["title"], item["advice"], item["action"]) == (
        WOULD_START % OLDEST,
        REBUILD,
        "setup-vfio",
    )
    host.run(*SETUP)
    assert host.configured(OLDEST, NEW)
    assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]


def test_bluevm_vfio_binding_first_cause(hosts):
    # What stops vfio-pci at all comes before what only replaces its ids
    host = _set_up(hosts)
    _take_away(host)
    _foreign("vfio.conf")(host)
    _no_iommu(host.build)
    assert "vfio.conf, line 1" in host.binding()["detail"].splitlines()[-2]
    _add_argument(host, "module_blacklist=vfio_pci")
    assert host.binding()["detail"].splitlines()[-2] == BLACKLISTED
    # A second line that names the same devices replaces nothing
    host = _set_up(hosts)
    _take_away(host)
    _foreign("vfio.conf", "options vfio-pci ids=10de:228b,10de:2482\n")(host)
    assert host.binding()["detail"].splitlines()[-2] == UNKNOWN_CAUSE


def test_bluevm_vfio_binding_fallback_booted(hosts):
    # The recorded fallback is running, which a normal user knows from the
    # journal. After a manual "dracut --regenerate-all" its image has the
    # configuration, so it is not the cause any more.
    host = _set_up(hosts, rescue=False)
    host.reboot(OLD)
    text = "The fallback kernel %s is running, whose image has no early binding." % OLD
    host.build.default_entry(NEW)
    for each, advice in zip(host.both(), (NORMAL_BOOT, NORMAL_BOOT + ASK_ROOT)):
        item = each.binding()
        assert item["title"] == NO_EFFECT % "nouveau"
        assert item["detail"].splitlines()[-2] == text
        assert (item["advice"], item["action"]) == (advice, None)
        assert _titles(each)[1:] == [("info", KERNEL_LEFT % OLD)]
    _put_image(host.build, OLD, fakes.FakeDracut(host.env).build(OLD)[0].to_bytes())
    item = host.binding()
    assert item["detail"].splitlines()[-2] == UNKNOWN_CAUSE
    assert item["advice"] == DIAGNOSE
    assert ("warning", NONE_REMAINS) in _titles(host)


# Restart pending


def _pending(host):
    """The WARNING of check 1 about a restart, or None"""
    titles = [item["title"] for item in host.checks("setup-transactions")]
    return next((title for title in titles if title.startswith("Restart to apply")), None)


def test_bluevm_vfio_binding_after_remove(hosts):
    # R7-T-10: remove-vfio takes the files away, but the slot stays on
    # vfio-pci until the restart, which check 1 asks for
    host = _set_up(hosts)
    host.run(*REMOVE)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]
        assert _pending(each) == "Restart to apply remove-vfio"
    host.reboot()
    for each in host.both():
        assert _titles(each) == [("error", BOUND)]
        assert (each.binding()["advice"], each.binding()["action"]) == (RUN_SETUP, "setup-vfio")
        assert _pending(each) is None


def _start_with_old_images(host):
    """
    Restart as after a power cut right after a rollback or a remove-vfio:
    GRUB reads the images of ``host.build`` that the change has replaced
    """
    images = {_image(kver): host.read(_image(kver)) for kver in (OLD, NEW)}
    _by_somebody_with_config(host, OLD, NEW)
    host.reboot()
    for path, data in images.items():
        host.build.write(path, data, mode=0o600)


def _by_somebody_with_config(host, *kernels):
    """Images as setup-vfio has built them, whatever is in /etc now"""
    for kver in kernels:
        files = {MODPROBE_CONF: CONFIG.decode(), fakes.FakeImage.FORCED: FORCED}
        modules = [*fakes.FakeImage.HOST_MODULES, *fakes.FakeImage.VFIO_MODULES]
        data = fakes.FakeImage(kver, files, modules).to_bytes()
        host.build.write(_image(kver), data, mode=0o600)


CONFIG_GONE = "The card is on vfio-pci, but blueVM's configuration is gone."
RESTART_THEN = (
    "Restart the computer. If the card is still on vfio-pci then, run 'sudo bluevm-host "
    "remove-vfio'."
)
GIVEN_BACK = "After the next restart its host driver should have the card again."


@pytest.mark.parametrize("command", ["remove-vfio", "rollback"])
def test_bluevm_vfio_binding_old_image(hosts, command):
    # drills-06: a power cut right after the change, and GRUB still finds
    # the images from before it
    host = _set_up(hosts)
    host.run(*(REMOVE if command == "remove-vfio" else UNDO))
    for each in host.both():
        assert each.binding()["status"] == "ok"
        assert each.binding()["detail"].splitlines()[-1] == GIVEN_BACK
    _start_with_old_images(host)
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]
    for each in host.both():
        [item] = each.checks()
        assert (item["status"], item["title"]) == ("warning", CONFIG_GONE)
        assert item["detail"].splitlines()[-1] == (
            "This start used an older boot image, which still had early binding."
        )
        assert (item["advice"], item["action"]) == (RESTART_THEN, None)
    # The advice helps
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]
    assert _titles(host) == [("error", BOUND)]


def test_bluevm_vfio_binding_removed_without_boot(hosts):
    # drills-06: remove-vfio took the files away and found no image. No
    # restart gives the card back then, so nobody is told to restart first.
    def says_so():
        for each in host.both():
            [item] = each.checks()
            assert (item["status"], item["title"]) == ("warning", CONFIG_GONE)
            assert item["detail"].splitlines()[-1] == (
                "remove-vfio found no installed kernel, so it built no boot image without early "
                "binding."
            )
            assert item["advice"] == (
                "If /boot is not mounted, run 'sudo mount /boot'. Then run 'sudo bluevm-host "
                "remove-vfio' again and restart the computer."
            )
            assert [each["status"] for each in each.checks("setup-transactions")] == ["ok"]

    host = _set_up(hosts)
    os.rename(host.path("/boot"), host.path("/elsewhere"))
    host.build.mkdir("/boot")
    assert "Restart required." not in host.run(*REMOVE)
    says_so()
    os.rmdir(host.path("/boot"))
    os.rename(host.path("/elsewhere"), host.path("/boot"))
    says_so()
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]
    says_so()
    # The advice helps
    assert "Restart required." in host.run(*REMOVE)
    for each in host.both():
        assert each.binding()["detail"].splitlines()[-1] == GIVEN_BACK
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]


def test_bluevm_vfio_binding_one_file_gone(hosts):
    # Somebody has deleted the file with the ids: the image still has it
    host = _set_up(hosts)
    data = host.read(DRACUT_CONF)
    host.build.remove(DRACUT_CONF)
    for each in host.both():
        assert _titles(each)[0] == ("ok", BOUND)
    host.build.write(DRACUT_CONF, data)
    host.build.remove(MODPROBE_CONF)
    for each in host.both():
        assert _titles(each) == [("warning", CONFIG_GONE)]
    host.reboot()
    assert _titles(host) == [("warning", CONFIG_GONE)]
    # The advice helps
    host.run(*REMOVE)
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]


OVERRIDE = "/sys/bus/pci/devices/%s/driver_override"
# Ways to give the card to vfio-pci without blueVM
ON_PURPOSE = {
    # driverctl, libvirt and scripts
    "override": lambda host: host.build.write(OVERRIDE % RTX, VFIO + "\n"),
    "override-audio": lambda host: host.build.write(OVERRIDE % AUDIO, VFIO + "\n"),
    "file": lambda host: host.build.write(
        "/etc/modprobe.d/vfio.conf", "options vfio-pci ids=10de:2482,10de:228b\n"
    ),
    "command": lambda host: host.build.write(
        "/etc/modprobe.d/vfio.conf", "install vfio-pci /usr/local/sbin/vfio.sh\n"
    ),
    "argument": lambda host: _add_argument(host, "vfio-pci.ids=10de:2482"),
    "dracut": lambda host: host.build.write(
        "/etc/dracut.conf.d/20-vfio.conf", 'install_items+=" /usr/local/sbin/vfio.sh "\n'
    ),
    "dracut-main": lambda host: host.build.write("/etc/dracut.conf", 'add_drivers+=" vfio "\n'),
}


@pytest.mark.parametrize("name", ON_PURPOSE)
def test_bluevm_vfio_binding_on_purpose(hosts, name):
    # Who has done without blueVM since gets no warning
    host = _set_up(hosts)
    host.run(*REMOVE)
    _start_with_old_images(host)
    host.build.write(OVERRIDE % RTX, "(null)\n")
    host.build.write(OVERRIDE % AUDIO, "(null)\n")
    assert _titles(host.user()) == [("warning", CONFIG_GONE)]
    ON_PURPOSE[name](host)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]


def test_bluevm_vfio_binding_not_for_this_card(hosts):
    # The setting of another device explains nothing
    host = _set_up(hosts)
    host.run(*REMOVE)
    _start_with_old_images(host)
    host.build.write("/etc/modprobe.d/vfio.conf", "options vfio-pci ids=8086:1533\n")
    for each in host.both():
        assert _titles(each) == [("warning", CONFIG_GONE)]
    # A file that this user cannot read may be about it
    assert _titles(host.user(["/etc/modprobe.d/vfio.conf"])) == [("ok", BOUND)]


def test_bluevm_vfio_binding_never_set_up(hosts):
    # Without any trace of blueVM the card is none of its business
    host = hosts()
    for bdf in (RTX, AUDIO):
        host.build.rebind(bdf, VFIO, "vfio_pci")
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]
    # A setup-vfio that failed has changed nothing
    host.dracut("before")
    host.run(*SETUP, wanted=RESTORED)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]
    # The records are lost, but root finds the file in the image
    host.build.remove(txn.STATE_DIR)
    _by_somebody_with_config(host, NEW)
    assert _titles(host) == [("warning", CONFIG_GONE)]
    assert _titles(host.user()) == [("ok", BOUND)]


RESCUE_BOUND = "The rescue entry still has early binding."


def _rescue_again(host):
    """The rescue entry is made again from the files that are in /etc now"""
    data = fakes.FakeDracut(host.env).build("rescue")[0].to_bytes()
    host.build.write(RESCUE_IMAGE, data, mode=0o600)


def _rescue_with(host, config):
    """The rescue image holds ``config`` as the configuration of blueVM"""
    data = fakes.FakeImage("rescue", {MODPROBE_CONF: config}).to_bytes()
    host.build.write(RESCUE_IMAGE, data, mode=0o600)


@pytest.mark.parametrize("command", ["remove-vfio", "rollback"])
def test_bluevm_vfio_rescue_bound(hosts, command):
    # drills-13: the rescue entry was made again while early binding was on
    host = _set_up(hosts)
    _rescue_again(host)
    argv = REMOVE if command == "remove-vfio" else UNDO
    messages = host.json(*argv)["result"]["messages"]
    note = "The rescue entry still has early binding: %s was made while that was on." % RESCUE_IMAGE
    start = messages.index(note)
    assert messages[start + 1 : start + 5] == RESCUE_AGAIN.split("\n")
    # As long as it is there, check says so, whatever the card is bound to
    for _start in range(2):
        items = host.checks()
        assert [(item["status"], item["title"]) for item in items[1:]] == [
            ("warning", RESCUE_BOUND)
        ]
        assert items[1]["detail"] == (
            "%s was made while early binding was on, so it gives this GPU to vfio-pci."
            % RESCUE_IMAGE
        )
        assert (items[1]["advice"], items[1]["action"]) == (RESCUE_AGAIN, None)
        # Only root can look into it
        assert len(host.user().checks()) == 1
        host.reboot()
    if command == "remove-vfio":
        # Once more there is nothing to do, but the way out is still named
        out = host.run(*REMOVE)
        assert out.startswith(NOTHING)
        assert "\n".join(line.strip() for line in out.splitlines()).count(RESCUE_AGAIN) == 1
    _rescue_again(host)
    assert len(host.checks()) == 1


def test_bluevm_vfio_rescue_not_bound(hosts):
    # Nothing is said where it does not matter
    def said(host, *argv, wanted=hostcli.EXIT_OK):
        return "rescue entry still has early" in host.run(*argv, wanted=wanted)

    host = _set_up(hosts)
    assert not said(host, *REMOVE)
    # Early binding comes back with this rollback
    _rescue_with(host, CONFIG.decode())
    assert not said(host, *UNDO)
    assert RESCUE_BOUND not in [item["title"] for item in host.checks()]
    # A setup-vfio that failed says what is wrong with it, and no more
    host = hosts()
    _rescue_with(host, CONFIG.decode())
    host.dracut("before")
    assert not said(host, *SETUP, wanted=RESTORED)
    assert RESCUE_BOUND in [item["title"] for item in host.checks()]
    # The configuration is for a card that is not there any more
    _rescue_with(host, "options vfio-pci ids=10de:1f08\n")
    assert RESCUE_BOUND not in [item["title"] for item in host.checks()]


def test_bluevm_vfio_binding_rollbacks(hosts):
    # R5-S-01: the rollback of remove-vfio puts the configuration back
    host = _set_up(hosts)
    removed = host.apply(*REMOVE)
    host.reboot()
    host.run(*UNDO)
    for each in host.both():
        assert _titles(each)[0] == ("warning", PENDING)
        assert _pending(each) == "Restart to apply the rollback of %s (remove-vfio)" % removed
    host.reboot()
    for each in host.both():
        assert _titles(each)[0] == ("ok", BOUND)

    # That of setup-vfio takes it away
    [first] = [txid for txid in fakes.txid_dirs(host.env.root) if "setup-vfio" in txid]
    host.run("rollback", first, "--yes")
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]
        assert _pending(each) == "Restart to apply the rollback of %s (setup-vfio)" % first
    host.reboot()
    for each in host.both():
        assert _titles(each) == [("error", BOUND)]
        assert each.binding()["action"] == "setup-vfio"


def test_bluevm_vfio_binding_two_rollbacks(hosts):
    # R6-H-01: the change that came last decides, not the newest record
    host = _set_up(hosts)
    host.run(*REMOVE)
    host.reboot()
    host.run(*SETUP)
    host.env.runner.calls.clear()
    host.run(*UNDO)
    host.run(*UNDO)
    # The backups of remove-vfio were pruned
    assert host.built() == [OLD, NEW]
    states = [host.record(txid)["state"] for txid in sorted(fakes.txid_dirs(host.env.root))]
    assert states == ["applied", "rolled-back", "rolled-back"]
    for each in host.both():
        assert _titles(each)[0] == ("warning", PENDING)
    host.reboot()
    for each in host.both():
        assert _titles(each)[0] == ("ok", BOUND)


def test_bluevm_vfio_binding_rerun_rolled_back(hosts):
    # R7-H-09: the rollback of a second setup-vfio, which only built the
    # image of a kernel without the configuration, does not decide
    host = hosts()
    host.run(*SETUP)
    host.build.kernel(NEWER)
    _put_image(host.build, NEWER, _plain(NEWER))
    host.env.runner.calls.clear()
    host.run(*SETUP)
    assert host.built() == [NEWER]
    host.run(*UNDO)
    assert host.read(_image(NEWER)) == _plain(NEWER)
    for each in host.both():
        item = each.binding()
        assert (item["status"], item["title"]) == ("warning", PENDING)
        assert item["advice"] == "Restart the computer."


def test_bluevm_vfio_binding_early_rollback(hosts):
    # R7-H-01: a remove-vfio that crashed before the first image and was
    # rolled back needs no restart. The setup-vfio before it still does.
    host = hosts()
    host.run(*SETUP)
    host = _crash(host, REMOVE, "fsync-dir", path=DRACUT_CONF)
    [removed] = [txid for txid in fakes.txid_dirs(host.env.root) if "remove" in txid]
    assert not host.plan("rollback", removed)["reboot_required"]
    assert "Restart required." not in host.run("rollback", removed, "--yes")
    record = host.record(removed)
    assert (record["state"], record["reboot_required"]) == ("rolled-back", False)
    assert host.read(DRACUT_CONF) is not None
    for each in host.both():
        assert _titles(each)[0] == ("warning", PENDING)
        assert _pending(each) == "Restart to apply setup-vfio"
    host.reboot()
    assert _titles(host)[0] == ("ok", BOUND)


@pytest.mark.parametrize("abandoned", [True, False])
def test_bluevm_vfio_binding_abandoned(hosts, abandoned):
    # R6-H-05: after an --abandon only a person knows what was written when,
    # and so it is when somebody writes the files again after remove-vfio
    host = _set_up(hosts)
    removed = host.apply(*REMOVE)
    if abandoned:
        host.run("rollback", removed, "--abandon", "--yes")
    host.build.write(MODPROBE_CONF, CONFIG)
    host.build.write(DRACUT_CONF, vfio.DRACUT_TEXT)
    _take_away(host)
    for each in host.both():
        item = each.binding()
        assert (item["status"], item["title"]) == ("error", NO_EFFECT % "nouveau")
        assert item["detail"].splitlines()[-2] == NO_RECORD


# Unfinished changes


def _crashed_remove(host):
    host = _crash(host, REMOVE, "runner:before", path=DRACUT)
    _take_away(host)
    return host


@pytest.mark.parametrize("command", ["setup-vfio", "remove-vfio"])
def test_bluevm_vfio_binding_unfinished(hosts, command):
    # While a change is unfinished, the files and images may be half
    # changed: only finishing it helps, and check 1 says how
    if command == "setup-vfio":
        host = _crash(hosts(), SETUP, "runner:before", path=DRACUT)
    else:
        host = _crashed_remove(_set_up(hosts))
    [txid] = [txid for txid in fakes.txid_dirs(host.env.root) if command in txid]
    # Other causes do not count now, nor does the record of another change
    _add_argument(host, "module_blacklist=vfio_pci")
    _foreign("vfio.conf")(host)
    other = _invalid(host, "setup-iommu")
    _write_journal(host)
    for each in host.both():
        [item] = each.checks()
        assert (item["status"], item["title"]) == ("error", UNFINISHED % txid)
        results = {result["title"]: result for result in each.checks("setup-transactions")}
        [problem] = [result for title, result in results.items() if txid in title]
        [second] = [result for title, result in results.items() if other in title]
        assert problem["detail"] in item["detail"]
        assert second["detail"] not in item["detail"]
        assert item["action"] == problem["action"] == "rollback"
        first = (
            ""
            if each is host
            else ("Run 'sudo bluevm-host check' first: it reads the record itself. ")
        )
        assert item["advice"] == first + problem["advice"]
        assert BLACKLISTED not in item["detail"]
        assert item["detail"].splitlines()[-1].startswith(NO_DETACH)
    # The bound slot is fine in any state
    host.build.rebind(RTX, "vfio-pci", "vfio_pci")
    host.build.rebind(AUDIO, "vfio-pci", "vfio_pci")
    for each in host.both():
        assert _titles(each) == [("ok", BOUND)]


def _write_journal(host):
    """What the next command that changes the host does first"""
    store = txn.TxStore(host.env)
    with store.lock():
        store.reconcile()


def test_bluevm_vfio_binding_invalid(hosts, monkeypatch):
    # R6-T-05: an unreadable record. A normal user knows it only after root
    # has written the journal again (R7-T-07).
    host = hosts()
    txid = _invalid(host, "setup-vfio")
    [item] = host.checks()
    assert (item["status"], item["title"]) == ("error", UNFINISHED % txid)
    assert "sudo bluevm-host rollback %s --abandon" % txid in item["advice"]
    assert item["action"] is None
    _write_journal(host)
    [item] = host.user().checks()
    assert (item["status"], item["title"]) == ("error", UNFINISHED % txid)
    ask_root = "Run 'sudo bluevm-host check' first: it reads the record itself."
    assert item["advice"].startswith(ask_root + " ")
    assert "sudo bluevm-host rollback %s --abandon" % txid in item["advice"]
    assert item["action"] is None
    # When the journal changes between the two looks, this is all there is
    monkeypatch.setattr(vfio.txncmd, "check_transactions", lambda _env, _conn: [])
    assert host.user().binding()["advice"] == ask_root


def test_bluevm_vfio_binding_journal_behind(hosts):
    # R6-H-06: the journal can say "applying" although the record says
    # "applied", after a crash between the two
    host = hosts()
    host = _crash(host, SETUP, "write", nth=2, path=txn.JOURNAL)
    [txid] = fakes.txid_dirs(host.env.root)
    assert host.record(txid)["state"] == "applied"
    assert fakes.journal_states(host.env)[txid] == "applying"
    assert _titles(host)[0] == ("warning", PENDING)
    user = host.user().binding()
    assert (user["status"], user["title"]) == ("error", UNFINISHED % txid)
    assert user["advice"].startswith("Run 'sudo bluevm-host check' first: ")


# The default boot entry


def _entry_path(name):
    return "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, name)


def _entry_argument(host, name, text):
    """Add ``text`` to the options of the boot entry ``name``"""
    entry = host.read(_entry_path(name)).decode()
    host.build.write(_entry_path(name), re.sub(r"(?m)^(options .*)$", r"\1 " + text, entry))


FROM_FALLBACK = (
    "The default boot entry starts the fallback kernel %s. Run 'sudo bluevm-host setup-vfio' "
    "again from a boot of that entry, which then rebuilds its image with early binding, and "
    "restart." % OLD
)
FROM_RESCUE = (
    "The default boot entry is the rescue entry, which keeps the host driver; make a normal "
    "kernel entry the default boot entry, then restart."
)
FROM_BLACKLIST = (
    "The default boot entry blacklists vfio_pci; remove vfio_pci from its module_blacklist= "
    "argument, then restart."
)


def _default_fallback(host):
    host.build.default_entry(OLD)


def _default_rescue(host):
    host.build.default_entry("rescue")


def _default_blacklist(host):
    host.build.default_entry(NEW)
    _entry_argument(host, NEW, "module_blacklist=x,vfio_pci")


# name: (is there a rescue entry, what makes the default entry, the text and
# the advice for root)
DEFAULTS = {
    "fallback": (
        False,
        _default_fallback,
        "The default boot entry starts the fallback kernel %s." % OLD,
        FROM_FALLBACK,
    ),
    "rescue": (
        True,
        _default_rescue,
        "The default boot entry is the rescue entry.",
        FROM_RESCUE,
    ),
    "blacklist": (
        True,
        _default_blacklist,
        "The default boot entry has vfio_pci in its module_blacklist= argument.",
        FROM_BLACKLIST,
    ),
}


@pytest.mark.parametrize("name", DEFAULTS)
def test_bluevm_vfio_binding_default_entry(hosts, name):
    # R5-S-04: a restart does not help when the default entry has the same
    # cause. Only root can read it.
    rescue, prepare, text, advice = DEFAULTS[name]
    action = "setup-vfio" if name == "fallback" else None

    # Without configuration the ERROR says all there is to say (R6-T-07)
    host = hosts(rescue=rescue)
    prepare(host)
    assert _titles(host) == [("error", BOUND)]

    # The default changed after the restart: the slot is still bound
    host = _set_up(hosts, rescue=rescue)
    left = ("info", RESCUE_LEFT if rescue else KERNEL_LEFT % OLD)
    prepare(host)
    assert _titles(host) == [("ok", BOUND), ("warning", STAYS), left]
    item = host.checks()[1]
    assert (item["detail"], item["advice"], item["action"]) == (text, advice, action)
    assert _titles(host.user()) == [("ok", BOUND), left]

    # And after the next restart, with that entry
    host.reboot()
    for each in host.both():
        item = each.binding()
        assert item["title"] == NO_EFFECT % (
            "nouveau, snd_hda_intel" if name == "blacklist" else "nouveau"
        )
        wanted = (advice, action) if each is host else (NORMAL_BOOT + ASK_ROOT, None)
        assert (item["advice"], item["action"]) == wanted
    assert ("warning", STAYS) in _titles(host)
    assert ("warning", STAYS) not in _titles(host.user())


def test_bluevm_vfio_binding_from_fallback(hosts):
    # Doing what the check says about a default entry with the fallback
    host = _set_up(hosts, rescue=False)
    host.reboot(OLD)
    assert host.binding()["advice"] == FROM_FALLBACK
    host.run(*SETUP)
    assert host.configured(OLD, NEW)
    assert _titles(host)[0] == ("warning", PENDING)
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("warning", NONE_REMAINS)]


def test_bluevm_vfio_binding_default_with_image(hosts):
    # A default entry whose image binds the GPU is none of these
    for rescue, kver in ((False, OLD), (True, "0-rescue-" + fakes.MACHINE_ID)):
        host = _set_up(hosts, rescue=rescue)
        image = fakes.FakeDracut(host.env).build(OLD)[0].to_bytes()
        host.build.write(_image(kver), image, mode=0o600)
        host.build.default_entry("rescue" if rescue else OLD)
        assert ("warning", STAYS) not in _titles(host)


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("default-index", ".*grubby --default-index.*"),
        ("info", ".*grubby --info=ALL.*"),
        ("no-entry", "the saved default entry names no boot entry"),
    ],
)
def test_bluevm_vfio_binding_default_unknown(hosts, how, reason):
    # R6-H-02, R7-T-04: root says so in the two states where the next start
    # matters
    start = "The default boot entry could not be read "
    line = start + r"\(" + reason + r"\); check 'sudo grubby --default-index'\."

    def told():
        """Whether root is told, and a normal user"""
        found = []
        for each in host.both():
            lines = [text for text in each.binding()["detail"].splitlines() if start in text]
            found.append(bool(lines))
            assert all(re.fullmatch(line, text) for text in lines), lines
        return found

    host = hosts()
    host.run(*SETUP)
    assert _titles(host)[0] == ("warning", PENDING)
    assert told() == [False, False]
    if how == "no-entry":
        host.build.default_entry(NEWER)
    else:
        fakes.FakeGrubby(host.env).script(fail=[how])
    assert _titles(host)[0] == ("warning", PENDING)
    assert told() == [True, False]
    host.reboot()
    # Nor does anybody know then that the rescue entry is gone
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    assert told() == [False, False]
    _take_away(host)
    assert _titles(host)[0] == ("error", NO_EFFECT % "nouveau")
    assert told() == [True, False]
    assert host.binding()["advice"] == DIAGNOSE


def test_bluevm_vfio_binding_default_bare(hosts, monkeypatch):
    # grubby need not print a kernel or arguments for the default entry
    host = _set_up(hosts)
    look = hostinspect.boot_snapshot

    def without(env):
        boot = look(env)
        [entry] = [each for each in boot.entries if each.index == boot.default_index]
        entry.kernel = entry.args = None
        return boot

    monkeypatch.setattr(hostinspect, "boot_snapshot", without)
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT)]


# The way back


NO_FALLBACK = {
    "rescue-image": (
        True,
        lambda host: host.build.remove(RESCUE_IMAGE),
        "The rescue entry has no initramfs image any more.",
        True,
    ),
    "rescue-kernel": (
        True,
        lambda host: host.build.remove("/boot/vmlinuz-0-rescue-" + fakes.MACHINE_ID),
        "The rescue entry has no initramfs image any more.",
        True,
    ),
    "kernel-removed": (
        False,
        lambda host: host.build.remove("/boot/vmlinuz-" + OLD),
        "The fallback kernel %s is not installed any more." % OLD,
        True,
    ),
    "kernel-image": (
        False,
        lambda host: host.build.remove(_image(OLD)),
        "The fallback kernel %s is not installed any more." % OLD,
        True,
    ),
    # The kernel that the rescue entry was made from is gone, as after dnf
    # has installed three others; or nobody knows which one that is
    "rescue-old": (
        True,
        lambda host: host.build.remove("/usr/lib/modules/" + OLD),
        "The rescue entry no longer starts: the kernel %s it was made from has been removed." % OLD,
        True,
    ),
    "rescue-header": (
        True,
        lambda host: host.build.write("/boot/vmlinuz-0-rescue-" + fakes.MACHINE_ID, b"kernel"),
        "The rescue entry has no kernel version that blueVM can read, so it does not count as a "
        "way back.",
        True,
    ),
    # What only root sees
    "rescue-entry": (
        True,
        lambda host: host.build.remove(_entry_path("0-rescue")),
        "No boot entry starts the rescue kernel any more.",
        False,
    ),
    "rescue-cut": (
        True,
        lambda host: host.build.write(RESCUE_IMAGE, b"cut", mode=0o600),
        "lsinitrd cannot read %s." % RESCUE_IMAGE,
        False,
    ),
    # The rescue image was created again after setup-vfio
    "rescue-again": (
        True,
        lambda host: host.build.write(
            RESCUE_IMAGE, fakes.FakeDracut(host.env).build("rescue")[0].to_bytes(), mode=0o600
        ),
        "%s has early binding as well." % RESCUE_IMAGE,
        False,
    ),
    "kernel-again": (
        False,
        lambda host: host.build.write(
            _image(OLD), fakes.FakeDracut(host.env).build(OLD)[0].to_bytes()
        ),
        "%s has early binding as well." % _image(OLD),
        False,
    ),
    # The configuration of somebody else gives it the card too
    "kernel-ids": (
        False,
        lambda host: host.build.write(
            _image(OLD), _with_conf(OLD, "options vfio-pci ids=10de:2482")
        ),
        "%s has early binding as well." % _image(OLD),
        False,
    ),
    "rescue-command": (
        True,
        lambda host: host.build.write(
            RESCUE_IMAGE, _with_conf("rescue", "install vfio-pci /usr/local/bin/override"), 0o600
        ),
        "%s has early binding as well." % RESCUE_IMAGE,
        False,
    ),
}


@pytest.mark.parametrize("name", NO_FALLBACK)
def test_bluevm_vfio_binding_no_fallback(hosts, name):
    # S-NF-05: setup-vfio left a way back, and it is gone
    rescue, prepare, text, seen_by_all = NO_FALLBACK[name]
    host = _set_up(hosts, rescue=rescue)
    left = ("info", RESCUE_LEFT if rescue else KERNEL_LEFT % OLD)
    for each in host.both():
        assert _titles(each)[-1] == left
    prepare(host)
    item = host.checks()[-1]
    assert (item["status"], item["title"]) == ("warning", NONE_REMAINS)
    assert (item["detail"], item["advice"], item["action"]) == (text, GET_BACK, None)
    item = host.user().checks()[-1]
    if seen_by_all:
        assert (item["status"], item["title"], item["detail"]) == ("warning", NONE_REMAINS, text)
    else:
        assert (item["status"], item["title"]) == left
        assert item["detail"].splitlines()[-1].startswith("Needs root to check: ")


def test_bluevm_vfio_binding_fallback_recorded(hosts):
    # None in the record, and no record at all
    text = "setup-vfio found no boot entry that could stay without early binding."
    host = _set_up(hosts, kernels=(NEW,), rescue=False)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("warning", NONE_REMAINS)]
        assert each.checks()[-1]["detail"] == text
    host.build.remove(txn.STATE_DIR)
    assert host.checks()[-1]["detail"] == text
    host = _set_up(hosts)
    host.build.remove(txn.STATE_DIR)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    # Then a rescue kernel without an image was never the fallback. Whether
    # one of the kernels is, a normal user does not see.
    host.build.remove(RESCUE_IMAGE)
    assert host.checks()[-1]["detail"] == text
    assert _titles(host.user())[-1] == ("info", ONLY_ROOT)


@pytest.mark.parametrize("rescue", [True, False])
def test_bluevm_vfio_binding_no_boot(hosts, rescue):
    # drills-15 (d): one sentence about /boot, and none about what is not there
    host = _set_up(hosts, rescue=rescue)
    shutil.rmtree(host.path("/boot"))
    host.build.mkdir("/boot")
    for each in host.both():
        results = each.checks()
        assert [(item["status"], item["title"]) for item in results] == [
            ("ok", BOUND),
            ("warning", "No kernel was found in /boot"),
        ]
        assert results[-1]["detail"] == (
            "/boot is empty or not mounted, so the boot entries are not known."
        )
        assert results[-1]["advice"] == (
            "If /boot is not mounted, run 'sudo mount /boot', then run this check again."
        )
        assert "rescue" not in json.dumps(results)


ONLY_ROOT = "Only root can see whether a boot entry without early binding remains"
LOOK_THERE = (
    "Another installed kernel may start without early binding, but only root can look into its "
    "image."
)
CHECK_AS_ROOT = "Run 'sudo bluevm-host check'."


def _lose_record(host):
    host.build.remove(txn.STATE_DIR)


def _dnf_removes(build, kver):
    """What goes with the package of a kernel"""
    for path in ("/boot/vmlinuz-" + kver, _image(kver), _entry_path(kver), "/lib/modules/" + kver):
        build.remove(path)


def test_bluevm_vfio_binding_way_back_lost(hosts):
    # S5-R-01: the records are gone, or setup-vfio crashed when its last one
    # was written and was abandoned. The older kernel still is the way back,
    # and no advice may take it away.
    def lost():
        host = _set_up(hosts, rescue=False)
        _lose_record(host)
        return host

    def abandoned():
        host = hosts(rescue=False)
        path = "%s/*/%s" % (txn.TRANSACTIONS, txn.RECORD_NAME)
        writes = [
            point
            for point in fakes.run_points(_copies(host), SETUP)
            if point.point == "rename" and fnmatch.fnmatchcase(point.path, path)
        ]
        host = _crash(host, SETUP, "rename", len(writes), path)
        host.reboot()
        [txid] = fakes.txid_dirs(host.env.root)
        host.run("rollback", txid, "--abandon", "--yes")
        return host

    for host in (lost(), abandoned()):
        assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]
        user = host.user().checks()
        assert [(each["status"], each["title"]) for each in user] == [
            ("ok", BOUND),
            ("info", ONLY_ROOT),
        ]
        assert (user[-1]["detail"], user[-1]["advice"]) == (LOOK_THERE, CHECK_AS_ROOT)
        assert user[-1]["note"] is False
        # Also when it was started: nothing is wrong with its image
        host.reboot(OLD)
        host.build.default_entry(NEW)
        assert _drivers(host, RTX) == ["nouveau"]
        item = host.binding()
        assert (item["status"], item["advice"]) == ("error", NORMAL_BOOT)
        assert "The fallback kernel %s is running" % OLD in item["detail"]
        assert _titles(host)[1:] == [("info", KERNEL_LEFT % OLD)]


def test_bluevm_vfio_binding_way_back_other_kernel(hosts):
    # The recorded kernel is gone, and the image of another one has no early
    # binding; the oldest one that is left has it
    host = _set_up(hosts, kernels=("6.16.9-200.fc45.x86_64", OLDEST, OLD, NEW), rescue=False)
    [txid] = fakes.txid_dirs(host.env.root)
    gone = host.record(txid)["fallback"]
    _put_image(host.build, OLD, _plain(OLD))
    _dnf_removes(host.build, gone)
    assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]
    item = host.user().checks()[-1]
    assert (item["status"], item["title"], item["advice"]) == ("info", ONLY_ROOT, CHECK_AS_ROOT)
    removed = "The fallback kernel %s is not installed any more." % gone
    assert item["detail"].splitlines() == [removed, LOOK_THERE]
    # That one gets early binding too, with a kernel update for example
    image, _errors = fakes.FakeDracut(host.env).build(OLD)
    _put_image(host.build, OLD, image.to_bytes())
    assert _titles(host) == [("ok", BOUND), ("warning", NONE_REMAINS)]
    assert host.checks()[-1]["detail"] == removed


def test_bluevm_vfio_binding_way_back_new_rescue(hosts):
    # Fedora makes a missing rescue image at the next kernel update, and
    # later that update takes the recorded kernel away
    host = _set_up(hosts, rescue=False)
    host.build.rescue(kver=NEW)
    host.build.write(RESCUE_IMAGE, _plain("rescue"), mode=0o600)
    _update(host)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("info", KERNEL_LEFT % OLD)]
    _dnf_removes(host.build, OLD)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    # Made while early binding is on, it has early binding too. Only root
    # sees that, and a normal user is told so.
    image, _errors = fakes.FakeDracut(host.env).build("rescue")
    host.build.write(RESCUE_IMAGE, image.to_bytes(), mode=0o600)
    assert _titles(host) == [("ok", BOUND), ("warning", NONE_REMAINS)]
    assert host.checks()[-1]["advice"] == GET_BACK
    item = host.user().checks()[-1]
    assert item["title"] == RESCUE_LEFT
    assert item["detail"].splitlines()[-1].startswith("Needs root to check: ")


def _starts(host):
    """
    {boot entry, named as in a record: True when the display function has
    its host driver then} for the entries that start the computer: each one
    is started in a copy
    """
    trial = Host(_copies(host)())
    found = {}
    for entry in fakes.FakeGrubby(trial.env).entries():
        name = "rescue" if entry["kver"].startswith("0-rescue-") else entry["kver"]
        with contextlib.suppress(fakes.DoesNotStart):
            trial.reboot(name)
            found[name] = _drivers(trial, RTX) == ["nouveau"]
    return found


def _newest(host):
    return hostinspect.installed_kernels(host.env.hostfs)[0].kver


def _new_kernel(host):
    """dnf installs a kernel, and of four the oldest goes, but never the running one"""
    others = [each.kver for each in hostinspect.installed_kernels(host.env.hostfs)[2:]]
    _update(host, "6.%d.1-300.fc45.x86_64" % (int(_newest(host).split(".")[1]) + 1))
    old = [kver for kver in others if kver != vfio.running_kernel(host.env.hostfs)]
    if old:
        _dnf_removes(host.build, old[-1])


def _new_rescue(host):
    """A rescue entry from the newest kernel, with the configuration of now"""
    host.build.rescue(kver=_newest(host))
    image, _errors = fakes.FakeDracut(host.env).build("rescue")
    host.build.write(RESCUE_IMAGE, image.to_bytes(), mode=0o600)


def _new_rescue_advised(host):
    """The same as the check advises it"""
    host.run(*REMOVE)
    _new_rescue(host)
    host.run(*SETUP)


def _start_way_back(host):
    """The user chooses the way back in the boot menu, for one start"""
    ways = [name for name, free in _starts(host).items() if free]
    if ways:
        host.reboot(ways[0])
        host.build.default_entry(_newest(host))


# What can happen to a computer with early binding
EVENTS = {
    "update": _new_kernel,
    "restart": Host.reboot,
    "way-back": _start_way_back,
    "new-rescue": _new_rescue,
    "new-rescue-advised": _new_rescue_advised,
    "lost-record": _lose_record,
    "setup": lambda host: host.run(*SETUP),
}


@pytest.mark.parametrize("rescue", [True, False])
@pytest.mark.parametrize("first", EVENTS)
def test_bluevm_vfio_binding_way_back_true(hosts, first, rescue):
    # What check says about the way back is what a start of the boot entries
    # shows, whatever happened before. The first update takes the kernel
    # away that is the way back, or that the rescue entry was made from.
    for second in (None, *EVENTS):
        host = _set_up(hosts, kernels=(OLDEST, OLD, NEW), rescue=rescue)
        for event in filter(None, (first, second)):
            EVENTS[event](host)
        starts = _starts(host)
        ways = [name for name, free in starts.items() if free]
        titles = {"rescue": RESCUE_LEFT}
        titles.update((name, KERNEL_LEFT % name) for name in starts if name != "rescue")
        for each in host.both():
            results = each.checks()
            said = results[-1]["title"]
            if said == NONE_REMAINS:
                assert ways == [], second
            elif each.env.privileged:
                assert said in [titles[name] for name in ways], second
            else:
                assert said in [ONLY_ROOT, *titles.values()], second
                assert (said == RESCUE_LEFT) <= ("rescue" in starts), second
            # Nobody is told to build the image of the last way back again
            for name in ways if len(ways) == 1 else ():
                assert "dracut --force " + _image(name) not in json.dumps(results), second


KEEPS_DISPLAY = "When it is started, the display function of 0000:01:00.0 keeps its host driver."
OTHERS_GO = " The other functions go to vfio-pci, because the files in /etc apply there as well."


def test_bluevm_vfio_binding_fallback_driver(hosts):
    # An image without the graphics driver of the host is no way to use the
    # card again, but still one to start the computer. Nothing here may say
    # that the card keeps its driver.
    text = "Its image does not hold the host's graphics driver: vfio-pci takes it all."
    host = _set_up(hosts, rescue=False)
    assert host.checks()[-1]["detail"] == KEEPS_DISPLAY + OTHERS_GO
    unseen = "Needs root to check: whether its image still has no early binding."
    detail = "%s%s\n%s" % (KEEPS_DISPLAY, OTHERS_GO, unseen)
    assert host.user().checks()[-1]["detail"] == detail
    # The files in /etc come too late for a vfio-pci that the image loads
    modules = [*fakes.FakeImage.HOST_MODULES, *fakes.FakeImage.VFIO_MODULES]
    host.build.write(_image(OLD), _plain(OLD, modules), mode=0o600)
    assert host.checks()[-1]["detail"] == KEEPS_DISPLAY
    host.build.write(_image(OLD), _plain(OLD, fakes.FakeImage.HOST_MODULES[:1]), mode=0o600)
    item = host.checks()[-1]
    assert (item["status"], item["title"], item["detail"]) == (
        "info",
        "%s is the fallback kernel until a kernel update removes it" % OLD,
        text,
    )
    host = _set_up(hosts)
    assert host.checks()[-1]["detail"] == KEEPS_DISPLAY + OTHERS_GO
    image = _plain("rescue", fakes.FakeImage.HOST_MODULES[:1])
    host.build.write(RESCUE_IMAGE, image, mode=0o600)
    item = host.checks()[-1]
    assert (item["status"], item["title"], item["detail"]) == ("info", RESCUE_LEFT, text)


def test_bluevm_vfio_binding_rebuilt_fallback(hosts):
    # R7-H-02: two rollbacks bring the first record back, whose fallback
    # was built again in between. The record of remove-vfio kept its image,
    # so it has no early binding, as the check says.
    host = _set_up(hosts, rescue=False)
    [first] = fakes.txid_dirs(host.env.root)
    images = [host.read(_image(kver)) for kver in (OLD, NEW)]
    host.run(*REMOVE)
    host.reboot(OLD)
    again = host.apply(*SETUP)
    assert (host.record(first)["fallback"], host.record(again)["fallback"]) == (OLD, NEW)
    host.run(*UNDO)
    host.run(*UNDO)
    assert host.record(first)["state"] == "applied"
    assert [host.read(_image(kver)) for kver in (OLD, NEW)] == images
    assert host.checks()[-1]["title"] == KERNEL_LEFT % OLD
    # After "dracut --regenerate-all" by hand it has. Root looks into the
    # image; a normal user is told that nobody did.
    image = fakes.FakeDracut(host.env).build(OLD)[0].to_bytes()
    host.build.write(_image(OLD), image, mode=0o600)
    item = host.checks()[-1]
    assert (item["status"], item["title"]) == ("warning", NONE_REMAINS)
    assert item["detail"] == "%s has early binding as well." % _image(OLD)
    user = host.user().checks()[-1]
    assert (user["status"], user["title"]) == ("info", KERNEL_LEFT % OLD)
    assert user["detail"].splitlines()[-1] == (
        "Needs root to check: whether its image still has no early binding."
    )


# Other results


def test_bluevm_vfio_binding_images(hosts):
    # Kernels that start without early binding although they should not
    host = _set_up(hosts, kernels=(OLDEST, OLD, NEW), rescue=False)
    _put_image(host.build, OLD, _plain(OLD))
    now = int(host.env.clock().timestamp())
    host.build.kernel(NEWER, image=False, mtime=now)
    host.build.kernel(NEWEST, mtime=now + 60)
    host.build.write(_image(NEWEST), b"cut", mode=0o600)
    [item] = [item for item in host.checks() if "would start" in item["title"]]
    assert item["title"] == WOULD_START % ("%s, %s and %s" % (NEWEST, NEWER, OLD))
    assert (item["status"], item["advice"], item["action"]) == ("warning", REBUILD, "setup-vfio")
    lines = item["detail"].splitlines()
    assert "%s does not exist." % _image(NEWER) in lines
    assert "lsinitrd cannot read %s." % _image(NEWEST) in lines
    assert "%s does not hold /etc/modprobe.d/bluevm-vfio.conf." % _image(OLD) in lines
    # Nothing about the fallback, and a normal user cannot look
    assert not [line for line in lines if OLDEST in line]
    assert _titles(host.user()) == [("ok", BOUND), ("info", KERNEL_LEFT % OLDEST)]
    host.run(*SETUP)
    assert _titles(host) == [("ok", BOUND), ("info", KERNEL_LEFT % OLDEST)]


def test_bluevm_vfio_binding_boot_vga(hosts):
    # SEC-21
    firmware = "Make the integrated graphics the primary display in the firmware settings."
    host = hosts(prepare=lambda build: _gpu(build, boot_vga=True))
    for each in host.both():
        assert _titles(each) == [("error", BOUND), ("error", PRIMARY)]
        item = each.checks()[1]
        assert (item["advice"], item["action"]) == (firmware, None)
    host = _set_up(hosts)
    host.build.write(host.build.devpaths[RTX] + "/boot_vga", "1\n")
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("error", PRIMARY), ("info", RESCUE_LEFT)]
        assert each.checks()[1]["advice"] == firmware + " " + SSH


def test_bluevm_vfio_binding_foreign_settings(hosts):
    # Note 16: a warning while everything is still bound, also for a setting
    # that does not replace blueVM's
    host = _set_up(hosts)
    _foreign("a.conf")(host)
    for each in host.both():
        assert _titles(each) == [("ok", BOUND), ("warning", OTHER_SETTING), ("info", RESCUE_LEFT)]
        item = each.checks()[1]
        assert 'a.conf, line 1: "options vfio-pci ids=8086:1533"' in item["detail"]
        assert (item["advice"], item["action"]) == (REMOVE_FILE, None)
    # A boot entry has them: only root knows, and no restart is needed
    host.build.remove("/etc/modprobe.d/a.conf")
    _entry_argument(host, OLD, "vfio-pci.ids=8086:1533")
    assert _titles(host) == [("ok", BOUND), ("warning", OTHER_SETTING), ("info", RESCUE_LEFT)]
    assert host.checks()[1]["advice"] == REMOVE_THESE
    assert _titles(host.user()) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    # A file that cannot be read may hold some; there are no lines to remove
    host = _set_up(hosts)
    path = "/etc/modprobe.d/secret.conf"
    host.build.mkdir(path)
    assert _titles(host) == [("ok", BOUND), ("warning", UNREADABLE), ("info", RESCUE_LEFT)]
    item = host.checks()[1]
    assert item["detail"] == (
        "These files could not be read, and they can hold ids for vfio-pci: " + path
    )
    assert (item["advice"], item["action"]) == (LOOK_AT_FILES, None)
    assert _titles(host.user()) == [("ok", BOUND), ("info", RESCUE_LEFT)]
    # Both at once: the lines come first, and the file is named too
    _foreign("a.conf")(host)
    item = host.checks()[1]
    assert (item["title"], item["advice"]) == (OTHER_SETTING, REMOVE_FILE)
    assert item["detail"].splitlines()[-1].endswith(" ids for vfio-pci: " + path)
    # The advice ends with setup-vfio, which is refused beside this record
    host = _crash(host, ("setup-iommu", "--yes"), "rename", path=OTHER_IMAGE)
    [opened] = [txid for txid in fakes.txid_dirs(host.env.root) if "setup-iommu" in txid]
    assert host.checks()[1]["advice"] == "%s %s" % (FINISH_FIRST % (opened, opened), REMOVE_FILE)


def test_bluevm_vfio_binding_foreign_config(hosts):
    # A file of somebody else in the place of blueVM's
    host = _set_up(hosts)
    host.build.write(MODPROBE_CONF, "options vfio-pci ids=10de:2482,10de:228b\n")
    _take_away(host)
    advice = "Look at the file. Move it away if it is not needed, then run setup-vfio."
    for each in host.both():
        assert _titles(each) == [("error", BOUND)]
        item = each.binding()
        assert MODPROBE_CONF + " was not written by bluevm-host." in item["detail"]
        assert item["action"] is None
    assert host.binding()["advice"] == advice
    assert host.user().binding()["advice"] == (
        advice + " 'sudo bluevm-host check' can read every file."
    )


def test_bluevm_vfio_binding_other_gpu(hosts):
    # Files for another card, and a card with one more function
    host = _set_up(hosts)
    text = CONFIG.decode().replace("10de:228b,10de:2482", "10de:228b")
    host.build.write(MODPROBE_CONF, text)
    _take_away(host)
    line = "The configuration files of blueVM do not cover this GPU completely."
    for each in host.both():
        [item] = each.checks()
        assert (item["title"], item["advice"], item["action"]) == (BOUND, RUN_SETUP, "setup-vfio")
        assert line in item["detail"].splitlines()
    host.build.write(MODPROBE_CONF, CONFIG)
    host.build.remove(DRACUT_CONF)
    for each in host.both():
        assert line in each.binding()["detail"].splitlines()


def test_bluevm_vfio_binding_two_gpus(hosts):
    # Each card has its results, and the commands name the card
    second = "0000:05:00.0"

    def two(build):
        build.pci(second, 0x10DE, 0x2204, 0x030000, "nouveau", "nouveau", False, 12)

    host = hosts(prepare=two)
    advice = (
        'Run "sudo bluevm-host setup-vfio --gpu %s" and restart. The integrated GPU keeps driving '
        "the desktop."
    )
    for each in host.both():
        items = each.checks()
        assert [item["id"] for item in items] == ["gpu-binding:" + RTX, "gpu-binding:" + second]
        assert [item["advice"] for item in items] == [advice % RTX, advice % second]
    host.run(*SETUP, "--gpu", RTX)
    host.reboot()
    for each in host.both():
        items = each.checks()
        assert [(item["id"], item["status"]) for item in items] == [
            ("gpu-binding:" + RTX, "ok"),
            ("gpu-binding:" + RTX, "info"),
            ("gpu-binding:" + second, "info"),
        ]
        # The files name the other card, so this one belongs to the host
        assert items[2]["title"] == second + " is not the passthrough GPU"
        assert items[2]["detail"].splitlines()[1:] == [
            "The configuration files of blueVM name another NVIDIA GPU."
        ]
        assert (items[2]["advice"], items[2]["action"]) == (None, None)
    assert host.run("check", "--setup-only").splitlines()[-1] == "No problems found."
    # The one that they name is still the passthrough GPU without vfio-pci,
    # and a card that vfio-pci has needs no explanation
    _take_away(host)
    host.build.rebind(second, "vfio-pci", "vfio_pci")
    for each in host.both():
        titles = _titles(each)
        assert titles[0] == ("error", NO_EFFECT % "nouveau")
        assert titles[-1] == ("ok", BOUND.replace(RTX, second))


NOT_THE_ONE = "%s is not the passthrough GPU"
HAS_MONITOR = "%s drives the monitor of this computer"


def test_bluevm_vfio_binding_host_card(hosts):
    # S5-V-05: an NVIDIA card that drives the desktop beside the one for the
    # virtual machine. It is no error that this computer keeps it.
    second = "0000:05:00.0"

    def two(build):
        _monitor("disconnected")(build)
        drm = ("card2", "renderD130")
        build.pci(second, 0x10DE, 0x2204, 0x030000, "nouveau", "nouveau", False, 12, drm)
        build.drm_connector("card2", "DP-1", "connected", second)

    host = hosts(prepare=two)
    for each in host.both():
        assert _titles(each) == [("error", BOUND), ("info", HAS_MONITOR % second)]
        item = each.checks()[1]
        assert item["detail"].splitlines()[1:] == [
            "It is the only graphics card that a monitor is connected to.",
            "To give this card to a virtual machine, connect the monitor to another graphics card "
            "first, then run 'sudo bluevm-host setup-vfio --gpu %s'." % second,
        ]
        assert (item["advice"], item["action"]) == (None, None)
    host.run(*SETUP, "--gpu", RTX)
    host.reboot()
    for each in host.both():
        titles = [("ok", BOUND), ("info", RESCUE_LEFT), ("info", NOT_THE_ONE % second)]
        assert _titles(each) == titles
    # A second monitor on the other card: nobody knows which one is meant
    host = hosts(prepare=two)
    host.build.remove("/sys/class/drm/card1-DP-1")
    host.build.drm_connector("card1", "DP-1", "connected", RTX)
    assert [item["status"] for item in host.checks()] == ["error", "error"]

    # Nor with no monitor on any card, only the picture of the firmware
    host = hosts(prepare=two)
    host.build.remove("/sys/class/drm/card2-DP-1")
    host.build.drm_connector("card2", "DP-1", "disconnected", second)
    host.build.write("/sys/class/drm/card3-Unknown-1/status", "connected\n")
    assert [item["status"] for item in host.checks()] == ["error", "error"]

    # S5-R-02: as long as no file names a card, the one with the monitor can
    # just as well be meant, and the detail says how it gets to a VM
    def plug_into(card):
        for each in ("card1", "card2"):
            status = "connected\n" if each == card else "disconnected\n"
            host.build.write("/sys/class/drm/%s-DP-1/status" % each, status)

    host = hosts(prepare=two)
    plug_into("card1")
    for each in host.both():
        assert _titles(each) == [
            ("info", HAS_MONITOR % RTX),
            ("error", BOUND.replace(RTX, second)),
        ]
    command = re.search("'sudo bluevm-host (.*)'", host.checks()[0]["detail"]).group(1).split()
    assert command == ["setup-vfio", "--gpu", RTX]
    assert _codes(host.plan(*command, wanted=REFUSED)) == ["no-host-display"]
    plug_into("card2")
    host.run(*command, "--yes")
    host.reboot()
    assert _titles(host) == [("ok", BOUND), ("info", RESCUE_LEFT), ("info", NOT_THE_ONE % second)]


def test_bluevm_vfio_binding_only_card(hosts):
    # A single NVIDIA card with the monitor on it is still the one for the
    # virtual machine. setup-vfio is refused until the monitor is elsewhere.
    host = hosts(prepare=_monitor("connected", RTX, "card1"))
    first = "First connect the monitor to the motherboard output. "
    for each in host.both():
        assert _titles(each) == [("error", BOUND)]
        assert each.binding()["advice"] == first + RUN_SETUP
    assert _codes(host.plan("setup-vfio", wanted=REFUSED)) == ["no-host-display"]


FINISH_FIRST = "First finish %s with 'sudo bluevm-host rollback %s'."
SETTINGS_FIRST = "First remove the other settings of vfio-pci that are named here."


def test_bluevm_vfio_binding_before_setup(hosts):
    # Section 5.5: setup-vfio is refused beside any unfinished record, so
    # the advice names what comes first
    host = _crash(hosts(), ("setup-iommu", "--yes"), "rename", path=OTHER_IMAGE)
    [opened] = fakes.txid_dirs(host.env.root)
    invalid = _invalid(host, "install-hooks")
    _foreign("vfio.conf")(host)
    item = host.binding()
    # In the order of the transaction ids
    assert item["advice"] == " ".join(
        [
            FINISH_FIRST % (invalid, invalid + " --abandon"),
            FINISH_FIRST % (opened, opened),
            SETTINGS_FIRST,
            RUN_SETUP,
        ]
    )
    assert item["action"] == "setup-vfio"
    assert 'vfio.conf, line 1: "options vfio-pci ids=8086:1533"' in item["detail"]
    # An argument of this start stays until the next one
    host = hosts()
    _add_argument(host, "vfio-pci.ids=8086:1533")
    for _file in range(2):
        for each in host.both():
            advice = "%s Restart the computer. %s" % (SETTINGS_FIRST, RUN_SETUP)
            assert each.binding()["advice"] == advice
        _foreign("vfio.conf")(host)
    # With early binding, that one must not come with an image that can
    # hold the lines of a file
    host = _set_up(hosts)
    _put_image(host.build, OLD, _plain(OLD))
    _add_argument(host, "vfio-pci.ids=8086:1533")
    _foreign("vfio.conf")(host)
    [item] = [item for item in host.checks() if "would start" in item["title"]]
    middle = "Run 'sudo bluevm-host remove-vfio' and restart the computer."
    assert item["advice"] == "%s %s %s" % (SETTINGS_FIRST, middle, REBUILD)


def test_bluevm_vfio_binding_holders(hosts):
    # For root: who uses the nodes of the card
    host = hosts()
    for pid, comm in ((812, "gnome-shell\n"), (813, None)):
        host.build.mkdir("/proc/%d/fd" % pid)
        os.symlink("/dev/dri/card1", host.path("/proc/%d/fd/7" % pid))
        if comm is not None:
            host.build.write("/proc/%d/comm" % pid, comm)
    lines = host.binding()["detail"].splitlines()
    assert lines[2:4] == [
        "gnome-shell (pid 812) has /dev/dri/card1 open.",
        # It ended in between
        "unknown (pid 813) has /dev/dri/card1 open.",
    ]
    assert "pid" not in host.user().binding()["detail"]


#########
# Notes #
#########


def _notes(host, *argv):
    """The notes of a --dry-run, the same in the text and in the JSON"""
    notes = host.plan(*argv)["notes"]
    lines = host.run(*argv, "--dry-run").splitlines()
    assert [line for line in lines if line in notes] == notes
    return notes


def test_bluevm_vfio_notes(hosts, monkeypatch):
    # R5-tests-F-03: what happens to the VMs when the GPU goes back
    host = hosts()
    first = host.apply(*SETUP)
    for each in host.both():
        assert _notes(each, "remove-vfio")[-3:] == ["Restart required.", BACK_TO_HOST, MANAGED]
    notes = _notes(host, "rollback", first)
    assert notes == ["Restart required.", BACK_TO_HOST, MANAGED]
    # R6-H-07: the rollback of a second run leaves the files in place
    _put_image(host.build, OLD, _plain(OLD))
    again = host.apply(*SETUP)
    assert host.images(again) == {OLD: "applied", NEW: "skipped"}
    assert not host.record(again)["steps"][-1]["config_created"]
    assert _notes(host, "rollback", again) == ["Restart required.", NEUTRAL]
    host.run("rollback", again, "--yes")
    # That of remove-vfio brings early binding back, before and after it
    result = host.json(*REMOVE)["result"]
    assert _after(result) == []
    removed = result["txid"]
    assert _notes(host, "rollback", removed) == ["Restart required.", BOUND_AGAIN]
    assert _after(host.json("rollback", removed, "--yes")["result"]) == [BOUND_AGAIN]

    # No note is part of what a person confirms
    argvs = (("remove-vfio",), ("rollback", first))
    digests = [host.plan(*argv)["digest"] for argv in argvs]
    monkeypatch.setattr(vfio, "host_driver_notes", lambda: ["another text"])
    assert _notes(host, "remove-vfio")[-1] == "another text"
    assert [host.plan(*argv)["digest"] for argv in argvs] == digests


def test_bluevm_vfio_notes_one_file(hosts):
    # Only one of the files was there before: the rollback removes the other
    # one, so the GPU goes back to its host driver
    host = hosts(prepare=_write(DRACUT_CONF, vfio.DRACUT_TEXT))
    txid = host.apply(*SETUP)
    assert host.record(txid)["steps"][-1]["config_created"]
    assert _notes(host, "rollback", txid)[1:] == [BACK_TO_HOST, MANAGED]
    host.run("rollback", txid, "--yes")
    assert host.read(DRACUT_CONF) == vfio.DRACUT_TEXT.encode()


def test_bluevm_vfio_notes_bound_again(hosts):
    # A power cut in the middle of remove-vfio: its rollback gives the card
    # to vfio-pci again, and says how to keep it
    host = _crash(_set_up(hosts), REMOVE, "runner:after", path=DRACUT)
    [txid] = [each for each in fakes.txid_dirs(host.env.root) if "remove-vfio" in each]
    assert host.record(txid)["state"] == "applying"
    host.reboot()
    assert _notes(host, "rollback", txid) == ["Restart required.", BOUND_AGAIN]
    assert _after(host.json("rollback", txid, "--yes")["result"]) == [BOUND_AGAIN]
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]


def test_bluevm_vfio_notes_bound_again_image(hosts):
    # Nothing was set up: remove-vfio only built the images again because
    # lsinitrd cannot read one of them
    host = hosts(prepare=_write(_image(OLD), "damaged", 0o600))
    txid = host.apply(*REMOVE)
    assert _notes(host, "rollback", txid) == ["Restart required.", OPEN_DRIVER]
    assert _after(host.json("rollback", txid, "--yes")["result"]) == [OPEN_DRIVER]
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == ["nouveau", "snd_hda_intel"]
    # Somebody took the files away before, but not from the newest image
    host = _set_up(hosts)
    for path in vfio.CONFIG_PATHS:
        host.build.remove(path)
    _put_image(host.build, OLD, _plain(OLD))
    txid = host.apply(*REMOVE)
    assert _notes(host, "rollback", txid) == ["Restart required.", BOUND_AGAIN]
    # Also after a power cut, when that image is back already
    host = _crash(host, ("rollback", txid, "--yes"), "rename", path=_image(OLD))
    assert _notes(host, "rollback", txid) == ["Restart required.", BOUND_AGAIN]
    assert _after(host.json("rollback", txid, "--yes")["result"]) == [BOUND_AGAIN]
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]


def test_bluevm_vfio_notes_interrupts(hosts, monkeypatch):
    # As the Host Check has it. No refusal: a new BIOS or kernel can bring it
    # back. Another version of the check may not know it.
    host = hosts()
    warning = (
        "Interrupt remapping is off, so no PCI device can be given to a VM. Update the firmware "
        "(BIOS) of the motherboard. If it worked before a kernel update, choose the previous "
        "kernel in the boot menu."
    )
    for state, warnings in (({}, []), (None, []), (True, []), (False, [warning])):
        facts = {"group_count": 2}
        if state != {}:
            facts["remaps_interrupts"] = state
        found = types.SimpleNamespace(**facts)
        monkeypatch.setattr(hostinspect, "iommu_state", lambda _hostfs, found=found: found)
        for each in host.both():
            plan = each.plan("setup-vfio")
            assert (plan["warnings"], plan["refusals"]) == (warnings, [])
    # Also when there is nothing left to do
    host.run(*SETUP)
    host.reboot()
    assert host.run(*SETUP).splitlines() == [NOTHING, warning]


################
# The way back #
################


def _history(host, txid):
    """The end of "history" after the steps, without the list of files"""
    lines = host.run("history", txid).splitlines()
    lines = lines[: lines.index("Files:")]
    return lines[lines.index("2. initramfs /boot: applied") + 1 :]


def test_bluevm_vfio_recovery(hosts):
    # What to do in front of a dark screen names an entry only when that
    # entry starts, and only when its image leaves the card to the host
    def no_title(build):
        path = "/boot/loader/entries/%s-0-rescue.conf" % fakes.MACHINE_ID
        with open(build.local(path), encoding="utf-8") as f:
            text = f.read()
        build.write(path, re.sub("(?m)^title .*$", "title", text))

    def no_modules(build):
        build.write("/boot/vmlinuz-0-rescue-" + fakes.MACHINE_ID, fakes.kernel_head(OLDEST), 0o755)

    def no_driver(build):
        build.write(RESCUE_IMAGE, fakes.FakeImage("rescue", modules=()).to_bytes(), 0o600)

    guides = [_write(RESCUE_IMAGE, _with_guide(text)) for text in OLD_GUIDES]
    assert bootargs.boot_menu_step().startswith("1. ")
    cases = [(hosts(), RESCUE_FIRST), (hosts(rescue=False), _recovery(_choose(OLD)))]
    # With a rescue entry that does not start, the older kernel keeps its image
    cases.append((hosts(prepare=no_modules), _recovery(_choose(OLD))))
    for prepare in (no_title, no_driver, *guides):
        cases.append((hosts(prepare=prepare), _recovery(ESCAPE)))
    cases.append((hosts(kernels=(NEW,), rescue=False), _recovery(ESCAPE)))
    for host, wanted in cases:
        result = host.json(*SETUP)["result"]
        assert _after(result) == [PLUG_IN, *wanted]
        assert _history(host, result["txid"])[-4:] == wanted


def test_bluevm_vfio_recovery_history(hosts):
    # "history" looks at the host as it is now
    host = hosts()
    txid = host.apply(*SETUP)
    # Somebody makes a new rescue entry, which gets early binding from the
    # files of blueVM or from another one. A file for other devices is fine.
    rescue = host.read(RESCUE_IMAGE)
    for data in (host.read(_image(NEW)), *map(_with_guide, OLD_GUIDES)):
        host.build.write(RESCUE_IMAGE, data, mode=0o600)
        assert _history(host, txid)[-4:] == _recovery(ESCAPE)
    for data in (_with_guide("options vfio-pci ids=8086:1533\n"), rescue):
        host.build.write(RESCUE_IMAGE, data, mode=0o600)
        assert _history(host, txid)[-4:] == RESCUE_FIRST
    host.build.remove("/usr/lib/modules/" + OLD)
    assert _history(host, txid)[-4:] == _recovery(ESCAPE)
    # Once the change is undone there is no way back to show, and there is
    # none for a remove-vfio, nor for a setup-vfio whose files it took away
    host = hosts(rescue=False)
    txid = host.apply(*SETUP)
    host.reboot()
    removed = host.apply(*REMOVE)
    for each in (removed, txid):
        assert host.json("history", each)["transaction"]["state"] == "applied"
        assert "If the desktop" not in host.run("history", each)
    host.run("rollback", removed, "--yes")
    assert _history(host, txid)[-4:] == _recovery(_choose(OLD))
    assert "vfio-pci again" not in host.run("history", removed)
    host.run("rollback", txid, "--yes")
    assert "If the desktop" not in host.run("history", txid)


def test_bluevm_vfio_recovery_history_json(hosts):
    # The JSON has none of these lines, so nothing is read for them
    host = hosts()
    txid = host.apply(*SETUP)
    for argv, looks in (
        (["history", txid], True),
        (["history", txid, "--json"], False),
        (["--debug", "history", txid, "--json"], True),
    ):
        host.env.runner.calls.clear()
        code, out, err = fakes.run_cli(host.env, argv)
        assert code == hostcli.EXIT_OK, err
        assert bool(host.env.runner.calls) == looks
        assert (RESCUE_FIRST[2] in out + err) == looks


#########################
# While a command works #
#########################

READING = "Reading the boot images; this can take a minute."
WAITING = "Waiting for dracut to finish, then the boot images are restored. Please wait."
OTHERS = (
    "Another program is working on the boot files. Waiting until it has finished, at most five "
    "minutes."
)


def _building(kver, number=""):
    return (
        "Building the boot image for %s%s. This can take several minutes. Do not switch the "
        "computer off." % (kver, number)
    )


def _restoring(kver):
    return "Restoring the boot image of %s." % kver


LOOK = "lsinitrd"


@pytest.fixture(name="diary")
def _diary(monkeypatch):
    """
    diary(host, *argv): what a run writes to stderr and what takes long in
    it, in the order in which that happens: a LOOK into one or more images,
    each call of dracut, and each image that comes to its place
    """
    write = hostcli.write_best_effort

    def run(host, *argv, wanted=hostcli.EXIT_OK):
        found = []
        env = host.env

        def told(stream, text):
            if stream is env.stderr:
                found.extend(text.splitlines())
            write(stream, text)

        def tool(name, words):
            real = env.runner.handlers.get(name) or fakes.SIMULATORS[name](env)
            return lambda argv, data: found.append(words(argv)) or real(argv, data)

        def placed(point, path, _env, hit=env.faults.hit):
            if point == "rename" and path.startswith("/boot/"):
                found.append("rename " + path)
            hit(point, path, _env)

        with monkeypatch.context() as patch:
            patch.setattr(hostcli, "write_best_effort", told)
            patch.setattr(env.faults, "hit", placed)
            handlers = env.runner.handlers
            patch.setitem(handlers, "lsinitrd", tool("lsinitrd", lambda argv: LOOK))
            patch.setitem(handlers, "dracut", tool("dracut", lambda argv: "dracut " + argv[-1]))
            host.run(*argv, wanted=wanted)
        return [line for line, _same in itertools.groupby(found)]

    return run


def _builds(*kvers):
    """How the images of ``kvers`` are built: only one image has no number"""
    lines = []
    for number, kver in enumerate(kvers, 1):
        number = " (%d of %d)" % (number, len(kvers)) if len(kvers) > 1 else ""
        lines += [_building(kver, number), "dracut " + kver, LOOK]
    return lines


def _restores(*kvers):
    """How the backups of ``kvers`` are copied back"""
    return [line for kver in kvers for line in (_restoring(kver), "rename " + _image(kver))]


def test_bluevm_vfio_progress(hosts, diary):
    # Each line comes right before what takes long
    host = hosts()
    assert diary(host, "setup-vfio", "--dry-run") == [READING, LOOK]
    assert diary(host, *SETUP) == [READING, LOOK, *_builds(OLD, NEW)]
    # With nothing to do, and in the check
    assert diary(host, *SETUP) == [READING, LOOK]
    check = ("check", "--setup-only")
    assert diary(host, *check, wanted=hostcli.EXIT_CHECK_WARNINGS) == [READING, LOOK]
    # One of the two images fits already, so only the other one is built
    host.build.write(_image(OLD), _plain(OLD), mode=0o600)
    assert diary(host, *SETUP) == [READING, LOOK, *_builds(OLD)]
    # remove-vfio looks at the rescue image only
    assert diary(host, *REMOVE) == [READING, LOOK, *_builds(OLD, NEW)]
    # Without one its first look comes after a build, whose line covers it
    host = hosts(kernels=(OLDEST, OLD, NEW), rescue=False)
    assert diary(host, *SETUP) == [READING, LOOK, *_builds(OLD, NEW)]
    assert diary(host, *REMOVE) == _builds(OLD, OLDEST, NEW)


def test_bluevm_vfio_progress_undo(hosts, diary):
    # A rollback copies the backups back, and then looks whether the rescue
    # image has early binding
    host = hosts()
    host.run(*SETUP)
    assert diary(host, *UNDO) == [*_restores(NEW, OLD), LOOK]
    # It builds the images that came with kernel updates
    for updates in ((NEWER,), (NEWER, NEWEST)):
        host = hosts()
        host.run(*SETUP)
        for kver in updates:
            _update(host, kver)
        lines = [line for line in diary(host, *UNDO) if line != LOOK]
        builds = [line for line in _builds(*updates[::-1]) if line != LOOK]
        assert lines == [READING, *_restores(NEW, OLD), *builds]
    # A change that failed is undone in the same way
    host = hosts()
    host.dracut(None, "before")
    lines = diary(host, *SETUP, wanted=RESTORED)
    assert lines == [READING, LOOK, *_builds(OLD, NEW)[:-1], *_restores(OLD)]


def test_bluevm_vfio_progress_silent(hosts, diary):
    # A command that looks at no image says nothing, and a user cannot look
    host = hosts()
    txid = host.apply(*SETUP)
    host.reboot()
    for argv in (("setup-vfio", "--dry-run"), ("remove-vfio", "--dry-run"), ("history",)):
        assert diary(host.user(), *argv) == []
    assert host.user().binding()["status"] == "ok"
    assert READING not in fakes.run_cli(host.user().env, ["check", "--setup-only"])[2]
    for argv in (("history",), ("rollback", txid, "--dry-run"), ("test-other", "--dry-run")):
        assert diary(host, *argv) == []
    # That the files come back is enough to know what the restart brings
    txid = host.apply(*REMOVE)
    assert diary(host, "rollback", txid, "--dry-run") == []


def test_bluevm_vfio_progress_json(hosts, diary):
    # The application gets the lines too, and can tell them from an error
    host = hosts(kernels=(NEW,))
    lines = [line for line in diary(host, *SETUP, "--json") if line != LOOK]
    said = [READING, _building(NEW), "dracut " + NEW]
    assert lines == [hostcli.PROGRESS_PREFIX + line for line in said[:2]] + said[2:]
    [line, _rename, _look] = diary(host, *UNDO, "--json")
    assert line == hostcli.PROGRESS_PREFIX + _restoring(NEW)


def test_bluevm_vfio_progress_others(hosts, diary):
    # The wait for a dracut of somebody else can take minutes too
    host = hosts()
    host.run(*SETUP)
    host.env.faults = _Hook(UNDO_IMAGES, lambda: _busy_builder(host, 30))
    assert diary(host, *UNDO) == [OTHERS, *_restores(NEW, OLD), LOOK]
    # One that never ends is asked for again, but no longer waited for
    host = hosts()
    host.run(*SETUP)
    host.env.faults = _Hook(UNDO_IMAGES, lambda: _busy_builder(host))
    assert _stderr(host, *UNDO, wanted=INCOMPLETE).count(OTHERS) == 1


def _signals(host, *signums, nth=1):
    """The ``nth`` call of dracut gets these signals, as after Ctrl-C in a terminal"""
    host.env.signal_guard = functools.partial(hostrun.SignalGuard, host.env)
    real = fakes.FakeDracut(host.env)
    calls = []

    def dracut(argv, input_bytes):
        calls.append(argv)
        for signum in signums if len(calls) == nth else ():
            signal.raise_signal(signum)
        return real(argv, input_bytes)

    host.env.runner.handlers["dracut"] = dracut


def _stderr(host, *argv, wanted):
    code, _out, err = fakes.run_cli(host.env, argv)
    assert code == wanted, err
    return err.splitlines()


def test_bluevm_vfio_progress_signal(hosts):
    # After Ctrl-C dracut goes on for a minute or more, and then the images
    # are restored: one line says so at once, however often it is pressed
    stops = "WARNING  Received %s; stopping at the next safe point"
    host = hosts()
    before = host.tree()
    _signals(host, signal.SIGINT, signal.SIGTERM)
    assert _stderr(host, *SETUP, wanted=RESTORED) == [
        READING,
        _building(OLD, " (1 of 2)"),
        stops % "SIGINT",
        WAITING,
        stops % "SIGTERM",
        _restoring(OLD),
    ]
    assert host.tree() == before
    # The application sees it as well, without the line of the log
    _signals(host, signal.SIGHUP, nth=2)
    lines = _stderr(host, *SETUP, "--json", wanted=RESTORED)
    said = [READING, _building(OLD, " (1 of 2)"), _building(NEW, " (2 of 2)"), WAITING]
    said += [_restoring(NEW), _restoring(OLD)]
    assert lines == [hostcli.PROGRESS_PREFIX + line for line in said]
    assert host.tree() == before


def test_bluevm_vfio_progress_signal_early(hosts):
    # A signal while no dracut runs has nothing to wait for. In a rollback
    # dracut starts all the same afterwards.
    host = hosts()
    host.env.signal_guard = functools.partial(hostrun.SignalGuard, host.env)
    host.env.faults = _Hook(
        "write", lambda: signal.raise_signal(signal.SIGINT), path="*/initramfs/%s.img" % OLD
    )
    assert WAITING not in _stderr(host, *SETUP, wanted=RESTORED)
    host.env.faults = fakes.FaultPlan()
    host.run(*SETUP)
    _update(host)
    host.env.faults = _Hook(UNDO_IMAGES, lambda: signal.raise_signal(signal.SIGINT))
    lines = _stderr(host, *UNDO, wanted=hostcli.EXIT_OK)
    assert lines[-4:] == [_restoring(NEW), _restoring(OLD), _building(NEWER), WAITING]
    # What a run leaves for the next one
    assert host.env.cancel_note is None


###########
# SELinux #
###########


def test_bluevm_vfio_selinux(hosts):
    host = hosts(selinux="enforcing")
    before = host.tree()
    first = host.apply(*SETUP)
    host.reboot()
    host.run(*UNDO)
    host.reboot()
    assert host.tree() == before
    label = fakes.FakeRestorecon.policy_label(_image(NEW))
    assert host.env.writer.state(_image(NEW)).context == label
    # With remove-vfio in between, the first rollback has to build images
    first = host.apply(*SETUP)
    host.run(*REMOVE)
    host.run(*UNDO)
    host.run("rollback", first, "--yes")
    after = host.tree()
    assert {path for path in before if before[path] != after[path]} == {_image(OLD), _image(NEW)}
    assert not host.configured(OLD, NEW)


@pytest.mark.parametrize("known", [True, False])
def test_bluevm_vfio_selinux_interrupted(hosts, monkeypatch, known):
    # The undo puts the image back and is interrupted before its label is
    # right: the next one corrects that, although the content is the old
    # one. Two labels that nobody can read are not equal for that.
    host = hosts(selinux="enforcing")
    before = host.tree()
    host.dracut(None, "sync")
    restorecon = "/usr/bin/restorecon " + _image(NEW)
    with monkeypatch.context() as patch:
        if not known:
            patch.setattr(type(host.env.labeler), "context", lambda _self, _path: None)
        host = _crash(host, SETUP, "runner:before", path=restorecon)
        [txid] = fakes.txid_dirs(host.env.root)
        assert host.read(_image(NEW)) == _plain(NEW)
        fakes.FakeRestorecon.mislabel(host.env, _image(NEW))
        host.run("rollback", txid, "--yes")
    assert host.tree() == before
    label = fakes.FakeRestorecon.policy_label(_image(NEW))
    assert host.env.writer.state(_image(NEW)).context == label


def test_bluevm_vfio_selinux_undo(hosts):
    # dracut failed before it touched the image: whatever label that has is
    # the one from before the change
    host = hosts(selinux="enforcing")
    fakes.FakeRestorecon.mislabel(host.env, _image(NEW))
    wrong = host.env.writer.state(_image(NEW)).context
    assert wrong != fakes.FakeRestorecon.policy_label(_image(NEW))
    host.dracut(None, "before")
    host.run(*SETUP, wanted=RESTORED)
    assert host.env.writer.state(_image(NEW)).context == wrong

    # When it cannot, the undo is not finished
    host = hosts(selinux="enforcing")
    txid = host.apply(*SETUP)
    fakes.FakeRestorecon.mislabel(host.env, _image(NEW), sticky=True)
    result = host.json("rollback", txid, "--yes", wanted=INCOMPLETE)["result"]
    text = "%s does not have the SELinux label of the policy." % _image(NEW)
    assert text in " ".join(result["messages"])
    assert host.read(_image(NEW)) == _plain(NEW)

    # An image that nobody touched keeps the label it has
    host = hosts(selinux="enforcing")
    host.run(*SETUP)
    _put_image(host.build, OLD, _plain(OLD))
    txid = host.apply(*SETUP)
    fakes.FakeRestorecon.mislabel(host.env, _image(NEW))
    wrong = host.env.writer.state(_image(NEW)).context
    host.run("rollback", txid, "--yes")
    assert host.env.writer.state(_image(NEW)).context == wrong

    # So does one that somebody else built and that stays
    host, txid = _setup_removed(hosts, selinux="enforcing")
    _put_image(host.build, OLD, _plain("another"))
    fakes.FakeRestorecon.mislabel(host.env, _image(OLD))
    host.run("rollback", txid, "--yes")
    assert host.read(_image(OLD)) == _plain("another")
    assert host.env.writer.state(_image(OLD)).context == wrong


def test_bluevm_vfio_no_selinux(hosts):
    # Without SELinux there need not be a restorecon either
    host = hosts(prepare=lambda build: build.remove("/usr/bin/restorecon"))
    before = host.tree()
    host.run(*SETUP)
    host.run(*UNDO)
    assert host.tree() == before


#########################
# The simulated restart #
#########################


def _drivers(host, *addresses):
    found = [hostinspect.function_state(host.env.hostfs, each) for each in addresses]
    return [state.driver for state in found]


@pytest.mark.parametrize("fresh", [True, False])
def test_bluevm_vfio_reference_restart(tmp_path, fresh):
    # R7-T-01: with the real rules, on the reference host
    env = fakes.make_env(tmp_path)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host(fresh=fresh)
    before = fakes.host_tree(env.root)
    builder.simulate_reboot(fakes.FIXED_NOW)
    assert fakes.host_tree(env.root) == before
    host = Host(env)
    slot = ["nouveau", "snd_hda_intel"] if fresh else [VFIO] * 2
    assert _drivers(host, RTX, AUDIO, IGPU) == slot + ["amdgpu"]


def test_bluevm_vfio_reference_configured(tmp_path, monkeypatch):
    # reference_host(fresh=False) is what setup-vfio and a restart make of
    # the fresh host. The hook, which other commands install, stays out.
    [configured] = [each for each in fakes.CONFIGURED_STATE if "vfio" in each.__name__]
    monkeypatch.setattr(fakes, "CONFIGURED_STATE", [configured])
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    trees = []
    for fresh in (True, False):
        env = fakes.make_env(tmp_path / str(fresh))
        builder = fakes.SysfsBuilder(env.root, env)
        builder.reference_host(fresh=fresh)
        host = Host(env)
        user = host.user()
        for command in ("setup-vfio", "remove-vfio"):
            plans = [each.plan(command) for each in (host, user)]
            assert [plan["refusals"] for plan in plans] == [[], []]
            assert plans[0]["digest"] == plans[1]["digest"]
        changes = json.dumps(host.plan("setup-vfio")["changes"])
        assert builder.IGPU not in changes
        assert "1002:" not in changes
        if fresh:
            assert host.record(host.apply(*SETUP))["fallback"] == "rescue"
            host.reboot()
        else:
            assert host.run(*SETUP) == NOTHING + "\n"
        assert host.read(MODPROBE_CONF) == CONFIG
        assert host.configured(*builder.KERNELS)
        trees.append(host.tree())
        results = {
            item["id"]: item["status"]
            for each in (host, user)
            for item in each.checks()
            if item["status"] != "info"
        }
        assert results == {"gpu-binding:" + RTX: "ok"}
        shutil.rmtree(env.root)
    assert trees[0] == trees[1]


def test_bluevm_vfio_restart_per_function(hosts):
    # Correction 3: at a start with the rescue or the fallback entry only
    # the display function has its host driver, from the image. The files in
    # /etc give the sound function to vfio-pci there as well.
    host = _set_up(hosts)
    assert _drivers(host, RTX, AUDIO, IGPU) == [VFIO, VFIO, "amdgpu"]
    host.reboot("rescue")
    assert _drivers(host, RTX, AUDIO) == ["nouveau", VFIO]
    rescue = "BOOT_IMAGE=(hd0,gpt2)/vmlinuz-0-rescue-%s " % fakes.MACHINE_ID
    assert host.read("/proc/cmdline").decode().startswith(rescue)
    assert host.read("/proc/sys/kernel/osrelease").decode() == OLD + "\n"
    host = _set_up(hosts, rescue=False)
    host.reboot(OLD)
    assert _drivers(host, RTX, AUDIO) == ["nouveau", VFIO]
    # An image without the graphics driver leaves the card to vfio-pci
    host.build.write(_image(OLD), _plain(OLD, fakes.FakeImage.HOST_MODULES[:1]), mode=0o600)
    host.reboot(OLD)
    assert _drivers(host, RTX, AUDIO) == [VFIO, VFIO]


def test_bluevm_vfio_restart_escape(hosts):
    # H-9, note 10: only the spelling with the underscore stops vfio-pci
    host_drivers = ["nouveau", "snd_hda_intel"]
    for text, wanted in (
        ("module_blacklist=vfio_pci", host_drivers),
        ("module_blacklist=vfio-pci", [VFIO] * 2),
        ("modprobe.blacklist=vfio_pci rd.driver.blacklist=vfio_pci", [VFIO] * 2),
        ("module_blacklist=vfio_pci module_blacklist=x", [VFIO] * 2),
    ):
        host = _set_up(hosts)
        _entry_argument(host, NEW, text)
        host.reboot()
        assert _drivers(host, RTX, AUDIO) == wanted, text
    host = _set_up(hosts)
    _no_iommu(host.build)
    host.reboot()
    assert _drivers(host, RTX, AUDIO) == host_drivers


def test_bluevm_vfio_restart_other_ids(hosts):
    # Note 16: of several settings only the last one counts, by the name of
    # the file, and the kernel command line comes after all files
    nic = "0000:04:00.0"
    slot = [VFIO] * 2
    host_drivers = ["nouveau", "snd_hda_intel"]
    for name, text, wanted in (
        ("/etc/modprobe.d/a.conf", "options vfio-pci ids=fffe:0003\n", slot + [None]),
        ("/etc/modprobe.d/vfio.conf", "options vfio-pci ids=fffe:0003\n", host_drivers + [VFIO]),
        ("/usr/lib/modprobe.d/vfio.conf", "options vfio_pci ids=\n", host_drivers + [None]),
        ("argument", "vfio_pci.ids=10de:228b", ["nouveau", VFIO, None]),
    ):
        host = _set_up(
            hosts, prepare=lambda build: build.pci(nic, 0xFFFE, 0x0003, 0x020000, group=5)
        )
        if name == "argument":
            _entry_argument(host, NEW, text)
        else:
            host.build.write(name, text)
            for kver in (OLD, NEW):
                image = fakes.FakeDracut(host.env).build(kver)[0].to_bytes()
                host.build.write(_image(kver), image, mode=0o600)
        host.reboot()
        found = _drivers(host, RTX, AUDIO, nic)
        assert found == wanted, name
        assert host.binding()["status"] == ("ok" if found[:2] == slot else "error")
