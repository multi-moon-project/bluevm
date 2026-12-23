# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/wizard.py (Phase 3, slice W2): the host facts, the
choices with the checks of each page, storage safety, path access, the
preview, the confirmations, and Create with its rollback. Only libvirt
test-driver connections (bluevm-wizard.xml), fake host trees and files under
tmp_path are used; static fixture domains are never changed.
"""

import dataclasses
import logging
import os
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

import libvirt
import pytest

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from tests.bluevm_testutil import (
    BLOCK_VOLUME,
    COMPAREDIR,
    EXISTING_DISK,
    FORBIDDEN_TEXT,
    FORBIDDEN_XPATHS,
    GPU_ADDRESSES,
    IMAGES,
    OTHER_ISO,
    SECOND_GPU_ADDRESSES,
    SHARED_DISK,
    VARIANT_MAIN,
    VARIANT_NONQEMU,
    VARIANT_REMOTE,
    VARIANT_SESSION,
    VIRTIO_WIN_ISO,
    WINDOWS_ISO,
    FailingDomain,
    FakeHostTree,
    RecordingDomain,
    RecordingHostFS,
    counting,
    forbid_real_access,
    libvirt_error,
    meminfo_text,
    state_snapshot,
    topo,
    wizard_conn,
)
from tests.bluevm_testutil import xml_backend_fixture  # noqa: F401  # pylint: disable=unused-import

from virtinst import DeviceDisk, Guest, StorageVolume, diskbackend
from virtinst.bluevm import provisioning, qemuhook, wizard
from virtinst.bluevm.detect import (
    GPU_NVIDIA,
    IOMMU_NONE,
    IOMMU_PROBLEM,
    IOMMU_READY,
    PROBLEM_NO_DRIVER,
    PROBLEM_UNKNOWN,
    GPUInfo,
    IOMMUProblem,
    PCIAddress,
    PCIDeviceInfo,
)
from virtinst.bluevm.hostcheck import (
    CHECK_FIRMWARE,
    CHECK_HUGEPAGES,
    CHECK_IOMMU,
    CHECK_KVM,
    CHECK_NESTED,
    CHECK_SPICE,
    CHECK_TPM,
    STATUS_ERROR,
    STATUS_INFO,
    STATUS_OK,
    STATUS_WARNING,
    CheckResult,
)
from virtinst.bluevm.plan import (
    PROFILE_BALANCED,
    PROFILE_DEFAULT,
    STRATEGY_DEFAULT,
    STRATEGY_HYBRID,
    STRATEGY_L3,
)
from virtinst.bluevm.profile import BLUEVM_XMLNS, DEFAULT_VM_NAME, build_guest, parse_guest
from virtinst.bluevm.topology import HostTopology
from virtinst.bluevm.wizard import (
    CREATE_BLOCKING_CHECKS,
    DISK_EXISTING,
    DISK_NEW,
    LG_RESOLUTIONS,
    MAX_VM_NAME_CHARS,
    MAX_VOLUME_NAME_CHARS,
    MEMORY_CUSTOM,
    PAGE_GPU,
    PAGE_HOST,
    PAGE_MEDIA,
    PAGE_RESOURCES,
    PAGE_SUMMARY,
    PAGES,
    ROLE_DISK,
    ROLE_VIRTIO_WIN,
    ROLE_WINDOWS,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    VIRTIO_WIN_HINT,
    VM_NAME_RE,
    AccessFixResult,
    AccessProblem,
    CreateError,
    DiskUsers,
    PoolInfo,
    WizardChoices,
    access_fix_confirmation,
    build_preview,
    check_page,
    cpu_options,
    cpu_plan,
    create_confirmation,
    create_vm,
    disk_room_gib,
    disk_users,
    find_access_problems,
    fix_access,
    format_size,
    gather_host_facts,
    guest_storage_problems,
    max_memory_gib,
    memory_plan,
    refresh_pools,
    storage_problems,
    suggest_disk_gib,
    suggest_vm_name,
    suggest_volume_name,
)

NOW = "2026-12-21T10:00:00Z"
APU = "amd-6c12t-apu.xml"
GIB = 1024 * 1024 * 1024
GPU, GPU_AUDIO = GPU_ADDRESSES
GPU_2 = SECOND_GPU_ADDRESSES[0]
USED_DISK = IMAGES + "used.qcow2"
BUSY_DISK = IMAGES + "busy.qcow2"
BASE_DISK = IMAGES + "base.qcow2"
NEW_VOLUME = "win11-nvidia.qcow2"
NEW_DISK = IMAGES + NEW_VOLUME
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_POOL_TEXT = (
    "This pool is usually on the same file system as the host system. As Windows fills its disk, "
    "the host has less space."
)
DISK_DEVICE_TEXT = (
    "'%s' is a disk or partition of this computer, not a disk image. Windows Setup could erase it, "
    "and with it Fedora, a native Windows installation or the shared EFI system partition. blueVM "
    "uses disk image files and file volumes only; dedicated disks are not supported yet."
)
ISO_DEVICE_TEXT = (
    "'%s' is a device, not an ISO image file. blueVM attaches ISO image files and file volumes "
    "only."
)
VOLUME_KIND_TEXT = (
    "The storage volume '%s' is a %s volume. blueVM uses file volumes only, so that Windows Setup "
    "never writes to a disk or partition of this computer."
)
REMOTE_PATH_TEXT = (
    "'%s' cannot be used. On a remote connection, the path must be a volume of an active storage "
    "pool."
)
ERASE_TEXT = "Windows Setup can erase everything on %s."
SHARED_TEXT = (
    "The VM 'plain-vm' also uses /bluevm-images/used.qcow2. Windows Setup can erase that disk, and "
    "then this VM loses its data."
)
# The VMs of the fixture with the GPU at 0000:01:00.0. None of them runs.
CARD_VMS = [
    "win11-badrecord",
    "win11-futurerecord",
    "win11-mismatch",
    "win11-newer",
    "win11-norecord",
    "win11-recorded",
]
CARD_VM_TEXT = "The VM '%s' uses this card too. Only one of them can run at a time."
UNGUARDED_TEXT = (
    "Start this VM only with blueVM's Start button. virt-manager's Run button, virsh and autostart "
    "skip blueVM's checks. While the host driver uses the GPU, a start from there can freeze the "
    "desktop."
)


@pytest.fixture(autouse=True)
def _forbid_real_access_fixture(monkeypatch):
    """T-09: no test reaches upstream's real path access check or fix"""
    forbid_real_access(monkeypatch)


###########
# Helpers #
###########


def _result(check_id, status=STATUS_OK, detail="synthetic detail", advice=None, action=None):
    return CheckResult(check_id, status, "Title of %s" % check_id, detail, advice, action)


def _results(*extra):
    """Host Check results that let Create go on, then ``extra``"""
    return [_result(check_id) for check_id in CREATE_BLOCKING_CHECKS] + list(extra)


class _Search:
    """What DeviceDisk.check_path_search() returns"""

    def __init__(self, fixlist=(), user="qemu"):
        self.user = user
        self.uid = 107
        self.fixlist = list(fixlist)


class _Checker:
    """A path access checker that records its paths; ``closed`` maps a path to its folders"""

    def __init__(self, closed=None):
        self.closed = closed or {}
        self.paths = []

    def __call__(self, _conn, path):
        self.paths.append(path)
        return _Search(self.closed.get(path, ()))


class _Session:
    """What the wizard window holds: a connection, the host facts and the Host Check results"""

    def __init__(self, tree=None, variant=VARIANT_MAIN, results=None):
        self.conn = wizard_conn(variant)
        self.hostfs = tree.hostfs if tree is not None else None
        self.results = _results() if results is None else results
        self.facts = gather_host_facts(self.conn, hostfs=self.hostfs, topology=topo(APU))
        self.checker = _Checker()

    def choices(self, **overrides):
        """The reference choices with a new disk in the pool "default" """
        values = {
            "install_iso": WINDOWS_ISO,
            "virtio_win_iso": VIRTIO_WIN_ISO,
            "pool_name": "default",
            "gpu_address": GPU,
        }
        values.update(overrides)
        pool = self.facts.pool(values["pool_name"])
        values.setdefault("pool_uuid", pool.uuid if pool else None)
        return WizardChoices(**values)

    def existing(self, path=EXISTING_DISK, **overrides):
        """The reference choices with an existing disk"""
        return self.choices(
            disk_mode=DISK_EXISTING, disk_path=path, pool_name=None, pool_uuid=None, **overrides
        )

    def check(self, page, choices):
        return check_page(self.conn, page, choices, self.facts, self.results)

    def preview(self, choices):
        return build_preview(
            self.conn,
            choices,
            self.facts,
            self.results,
            checker=self.checker,
            hostfs=self.hostfs,
        )

    def pool(self, name):
        return self.conn.storagePoolLookupByName(name)

    def volumes(self, pool="default"):
        return sorted(vol.name() for vol in self.pool(pool).listAllVolumes())


def _texts(problems, severity, field=None):
    return [
        problem.message
        for problem in problems
        if problem.severity == severity and field in (None, problem.field)
    ]


def _errors(problems, field=None):
    return _texts(problems, SEVERITY_ERROR, field)


def _warnings(problems, field=None):
    return _texts(problems, SEVERITY_WARNING, field)


def _make_iso(path, name="CCCOMA_X64FRE_EN-US_DV9", total=40 * 2048, size=None, block=2048):
    """
    Make the file ``path`` with the header of an ISO image: the volume
    ``name`` and ``total`` bytes in blocks of ``block`` bytes. The file has
    ``size`` bytes, or all of them.
    """
    sector = 2048
    descriptor = bytearray(sector)
    descriptor[:7] = b"\x01CD001\x01"
    descriptor[40:72] = name.encode().ljust(32)
    for offset, value, length in ((80, total // block, 4), (128, block, 2)):
        # Each number is there twice, for both byte orders
        numbers = value.to_bytes(length, "little") + value.to_bytes(length, "big")
        descriptor[offset : offset + 2 * length] = numbers
    with open(path, "wb") as image:
        image.seek(16 * sector)
        image.write(descriptor)
        image.truncate(total if size is None else size)
    return str(path)


def _pool_info(free_gib, **overrides):
    values = {
        "name": "built",
        "uuid": "b1e0b000-0000-4000-8000-0000000000b1",
        "pool_type": "dir",
        "target_path": "/built",
        "capacity": 500 * GIB,
        "available": free_gib * GIB,
        "is_default": False,
        "can_create_qcow2": True,
    }
    values.update(overrides)
    return PoolInfo(**values)


def _set_free(monkeypatch, name, free):
    """From now on libvirt measures ``free`` bytes in the pool ``name``"""
    original = libvirt.virStoragePool.info

    def info(pool):
        state = original(pool)
        return state[:3] + [free] if pool.name() == name else state

    monkeypatch.setattr(libvirt.virStoragePool, "info", info)


class _Folders:
    """
    The folders of the storage pools. As with libvirt's storage driver,
    info() gives what the last refresh() found there. ``free`` maps a pool to
    the GiB that it has free now, ``errors`` one to what its refresh raises,
    and ``refreshed`` names the pools in the order of the refreshes.
    """

    def __init__(self, monkeypatch, **free):
        self.free = free
        self.errors = {}
        self.refreshed = []
        self._found = dict(free)
        self._info = libvirt.virStoragePool.info
        self._refresh = libvirt.virStoragePool.refresh
        monkeypatch.setattr(libvirt.virStoragePool, "info", lambda pool: self.info(pool))
        monkeypatch.setattr(
            libvirt.virStoragePool, "refresh", lambda pool, flags=0: self.refresh(pool, flags)
        )

    def info(self, pool):
        state = self._info(pool)
        found = self._found.get(pool.name())
        return state if found is None else state[:3] + [found * GIB]

    def refresh(self, pool, flags):
        name = pool.name()
        self.refreshed.append(name)
        if name in self.errors:
            raise self.errors[name]
        # A call that libvirt refuses measures nothing
        result = self._refresh(pool, flags)
        if name in self.free:
            self._found[name] = self.free[name]
        return result


def _host(tmp_path, driver="nouveau", audio_driver="snd_hda_intel", **kwargs):
    """A fake host tree with the reference GPU on the given drivers"""
    tree = FakeHostTree(tmp_path / "host", **kwargs)
    tree.fixture_device("0000:01:00.0", driver, "0")
    tree.fixture_device("0000:01:00.1", audio_driver)
    return tree


def _define_plain(conn, name, devices=""):
    """A runtime VM, without disks unless ``devices`` has some"""
    return conn.defineXML(
        "<domain type='test'><name>%s</name><memory>1024</memory>"
        "<os><type>hvm</type></os><devices>%s</devices></domain>" % (name, devices)
    )


def _listed_vm(conn, name, devices="", boot="", extra=""):
    """The VM ``name`` with this XML, as libvirt would list it"""
    xml = (
        "<domain type='test'><name>%s</name>%s<os><type>hvm</type>%s</os>"
        "<devices>%s</devices></domain>" % (name, extra, boot, devices)
    )
    return Guest(conn, parsexml=xml)


def _only_vm(monkeypatch, conn, devices="", boot="", extra=""):
    """Let libvirt list one VM, the running "busy-vm", with this XML"""
    guest = _listed_vm(conn, "busy-vm", devices, boot, extra)
    monkeypatch.setattr(conn, "fetch_all_domains", lambda: [guest])


def _overlay_on(monkeypatch, conn, path):
    """Let a pool have one overlay, which names ``path`` as its backing file"""
    overlay = StorageVolume(conn)
    overlay.target_path = "/bluevm-images/other-overlay.qcow2"
    monkeypatch.setattr(DeviceDisk, "get_volmap", staticmethod(lambda _conn: {str(path): overlay}))


def _never(what):
    def fail(*args, **kwargs):
        pytest.fail("%s was called: %r %r" % (what, args, kwargs))

    return fail


def _fail(error):
    def fail(*_args, **_kwargs):
        raise error

    return fail


##############
# Host facts #
##############


def test_bluevm_wizard_facts_main():
    """
    Without a HostFS: the NVIDIA GPUs with their state, the size of the host
    from libvirt's node info, and the active pools and every network
    """
    conn = wizard_conn()
    topology = topo(APU)
    before = state_snapshot(conn)
    facts = gather_host_facts(conn, topology=topology)
    assert state_snapshot(conn) == before

    assert (facts.uri, facts.is_remote, facts.conn_problem) == ("qemu:///system", False, None)
    assert not facts.host_files_read
    assert facts.virtio_win_hint is None
    # The test driver reports 31,796 MiB for <memory>32559108</memory>
    assert (facts.host_memory_kib, facts.host_memory_source) == (32559104, "nodeinfo")
    # T-12
    assert facts.topology is topology
    assert facts.topology_error is None

    assert [gpu.address for gpu in facts.gpus] == [GPU, GPU_2]
    assert facts.ready_gpus == [facts.gpus[0]]
    first, second = facts.gpus
    assert (first.ready, first.not_ready_reason, first.boot_vga) == (True, None, None)
    assert first.name == "GA104 [GeForce RTX 3070 Ti]"
    assert first.passthrough_addresses == GPU_ADDRESSES
    assert [
        (function.address, function.name, function.pci_class, function.is_display, function.driver)
        for function in first.functions
    ] == [
        (GPU, "GA104 [GeForce RTX 3070 Ti]", 0x030000, True, None),
        (GPU_AUDIO, "GA104 High Definition Audio Controller", 0x040300, False, None),
    ]
    assert not second.ready
    assert second.not_ready_reason == (
        "This GPU shares its IOMMU group with devices that the host uses: 0000:05:00.0. The Host "
        "Check shows the details."
    )
    assert facts.gpu(GPU_2) is second
    assert facts.gpu(GPU_AUDIO) is None
    assert facts.gpu(None) is None

    assert [pool.name for pool in facts.pools] == ["default", "blockpool", "isos", "small"]
    assert facts.pool("default") == PoolInfo(
        name="default",
        uuid="b1e0b000-0000-4000-8000-000000000001",
        pool_type="dir",
        target_path="/bluevm-images",
        capacity=100 * GIB,
        available=100 * GIB,
        is_default=True,
        can_create_qcow2=True,
    )
    small = facts.pool("small")
    assert (small.available, small.is_default, small.can_create_qcow2) == (50 * GIB, False, True)
    block = facts.pool("blockpool")
    assert (block.pool_type, block.can_create_qcow2) == ("logical", False)
    # T-13: an inactive pool or network is neither offered nor started
    assert facts.pool("offline") is None
    assert not conn.storagePoolLookupByName("offline").isActive()
    assert facts.networks == {"default": True, "isolated": False}


def test_bluevm_wizard_facts_host_tree(tmp_path):
    """The drivers, the memory and the virtio-win ISO come from the host files"""
    tree = _host(tmp_path)
    tree.fixture_device("0000:04:00.0", "vfio-pci", "0")
    tree.fixture_device("0000:04:00.1")
    conn = wizard_conn()
    facts = gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU))
    assert facts.host_files_read
    assert (facts.host_memory_kib, facts.host_memory_source) == (32559108, "meminfo")
    assert [[function.driver for function in gpu.functions] for gpu in facts.gpus] == [
        ["nouveau", "snd_hda_intel"],
        # "" is no driver, None would be unknown
        ["vfio-pci", ""],
    ]
    assert facts.virtio_win_hint is None

    tree.write(VIRTIO_WIN_HINT)
    facts = gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU))
    assert facts.virtio_win_hint == "/usr/share/virtio-win/virtio-win.iso"


def test_bluevm_wizard_facts_sysfs_lookups(tmp_path, monkeypatch):
    """find_gpus() gets the class and the driver lookup of the HostFS"""
    tree = _host(tmp_path)
    seen = []
    monkeypatch.setattr(
        wizard, "find_gpus", lambda conn, *lookups: seen.append((conn, lookups)) or []
    )
    conn = wizard_conn()
    gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU))
    assert [found for found, _lookups in seen] == [conn]
    class_of, driver_of = seen[0][1]
    assert (class_of(GPU), driver_of(GPU)) == (0x030000, "nouveau")
    assert (class_of(GPU_AUDIO), driver_of(GPU_AUDIO)) == (0x040300, "snd_hda_intel")

    # Without host files there is nothing to look up
    del seen[:]
    gather_host_facts(conn, topology=topo(APU))
    assert seen == [(conn, ())]


def test_bluevm_wizard_facts_boot_vga(tmp_path):
    """T-20: "1" keeps the GPU with the host, no file is False, no directory is unknown"""
    tree = _host(tmp_path)
    conn = wizard_conn()

    def first_gpu():
        return gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU)).gpu(GPU)

    gpu = first_gpu()
    assert (gpu.boot_vga, gpu.ready, gpu.not_ready_reason) == (False, True, None)

    tree.fixture_device("0000:01:00.0", "nouveau", "1")
    gpu = first_gpu()
    assert (gpu.boot_vga, gpu.ready) == (True, False)
    assert gpu.not_ready_reason == (
        "The firmware uses this GPU for its boot display, so it must stay with the host. Make the "
        "integrated GPU the primary display in the firmware setup, then check again."
    )

    # The kernel creates boot_vga only for VGA devices
    tree.fixture_device("0000:01:00.0", "nouveau", None)
    gpu = first_gpu()
    assert gpu.boot_vga is False
    assert gpu.ready

    tree.remove("/sys/bus/pci/devices/0000:01:00.0")
    gpu = first_gpu()
    assert gpu.boot_vga is None
    assert gpu.ready
    # And it has no driver that blueVM knows
    assert gpu.functions[0].driver is None


def _gpu_info(status, problems=(), name="Synthetic GPU", vendor_id=0x10DE, product_id=0x2482):
    info = PCIDeviceInfo(
        "pci_0000_01_00_0",
        GPU,
        vendor_id=vendor_id,
        product_id=product_id,
        product_name=name,
        pci_class=0x030000,
    )
    return GPUInfo(info, GPU_NVIDIA, [info], status, list(problems))


def test_bluevm_wizard_facts_iommu(monkeypatch):
    """The reason names the devices of a shared group, or says that the IOMMU is off"""
    conn = wizard_conn()

    def choice(*args, **kwargs):
        gpu = _gpu_info(*args, **kwargs)
        monkeypatch.setattr(wizard, "find_gpus", lambda _conn: [gpu])
        [found] = gather_host_facts(conn, topology=topo(APU)).gpus
        assert found.ready == (found.not_ready_reason is None)
        return found

    # A driverless device in the group is a problem that does not block
    ready = choice(IOMMU_READY, [IOMMUProblem(PCIAddress(0, 5, 0, 0), PROBLEM_NO_DRIVER)])
    assert ready.ready
    assert choice(IOMMU_NONE).not_ready_reason == (
        "The IOMMU is off, so this GPU cannot go to a VM. The Host Check shows how to turn it on."
    )
    unknown = choice(IOMMU_PROBLEM, [IOMMUProblem(PCIAddress(0, 5, 0, 0), PROBLEM_UNKNOWN)])
    assert unknown.not_ready_reason == (
        "blueVM cannot tell whether the IOMMU group of this GPU can go to a VM. The Host Check "
        "shows the details."
    )
    # A device without a product name shows its ids
    assert choice(IOMMU_READY).name == "Synthetic GPU"
    assert choice(IOMMU_READY, name=None).name == "10de:2482"
    assert choice(IOMMU_READY, name=None, product_id=None).name == "Unknown device"
    assert choice(IOMMU_READY, name=None, vendor_id=None).name == "Unknown device"


def test_bluevm_wizard_facts_usb_c(tmp_path, monkeypatch):
    """
    A GPU whose USB controller stays with the host is no choice, because no
    restart gives that controller to vfio-pci
    """
    conn = wizard_conn()
    tree = _host(tmp_path)

    def choice(driver, known=True, status=IOMMU_READY, pci_class=0x0C0330):
        gpu = _gpu_info(status)
        usb = {"pci_class": pci_class, "driver": driver, "driver_known": known}
        gpu.functions += [
            PCIDeviceInfo("", GPU_AUDIO, pci_class=0x040300, driver="snd_hda_intel"),
            PCIDeviceInfo("", PCIAddress(0, 1, 0, 2), **usb),
            # The fourth function of a real card is no USB controller
            PCIDeviceInfo("", PCIAddress(0, 1, 0, 3), pci_class=0x0C8000, driver="nvidia-gpu"),
        ]
        monkeypatch.setattr(wizard, "find_gpus", lambda *_args: [gpu])
        [found] = gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU)).gpus
        assert found.ready == (found.not_ready_reason is None)
        return found.not_ready_reason

    reason = (
        "This GPU has a USB controller of its own, which some cards use for a USB-C port. The host "
        "takes the controller at every boot, so blueVM cannot give this GPU to a VM yet. The VM "
        "needs an NVIDIA GPU without a USB controller."
    )
    assert choice("xhci_hcd") == reason
    assert choice("ehci-pci", pci_class=0x0C0320) == reason
    # Without a driver now: the next boot changes that
    assert choice(None) == reason
    # The host does not use it then, but the VM cannot have it either
    assert choice("pci-stub") == reason
    assert choice("vfio-pci") is None
    # Only libvirt's test driver leaves the driver open
    assert choice(None, known=False) is None
    # Nobody has to repair the IOMMU or the boot display first for nothing
    tree.fixture_device("0000:01:00.0", "nouveau", "1")
    assert choice("xhci_hcd", status=IOMMU_NONE) == reason
    assert choice("vfio-pci").startswith("The firmware uses this GPU for its boot display")


def test_bluevm_wizard_facts_reference_gpu(tmp_path):
    """The GPU of the reference computer has no USB controller, so it stays a choice"""
    conn = wizard_conn()
    for drivers in (("nouveau", "snd_hda_intel"), ("vfio-pci", "vfio-pci"), (None, None)):
        tree = _host(tmp_path / str(drivers[0]), *drivers)
        gpu = gather_host_facts(conn, hostfs=tree.hostfs, topology=topo(APU)).gpu(GPU)
        assert [function.pci_class for function in gpu.functions] == [0x030000, 0x040300]
        assert [function.driver for function in gpu.functions] == [name or "" for name in drivers]
        assert (gpu.ready, gpu.not_ready_reason) == (True, None)


def test_bluevm_wizard_facts_gpu_vms(monkeypatch):
    """
    The VMs that have a function of the card, and whether they run with it
    now. A running VM can lose the card, or get it, at its next start.
    """
    conn = wizard_conn()

    def card_vms(address=GPU):
        return gather_host_facts(conn, topology=topo(APU)).gpu(address).vms

    def define(number, name, *addresses):
        """Define the VM ``name``, or change what its next start has"""
        hostdevs = [
            "<hostdev mode='subsystem' type='pci'><source><address domain='0x%04x' bus='0x%02x' "
            "slot='0x%02x' function='0x%x'/></source></hostdev>" % tuple(address)
            for address in addresses
        ]
        return conn.defineXML(
            "<domain type='test'><name>%s</name><uuid>b1e0b000-0000-4000-8000-0000000000a%d</uuid>"
            "<memory>1024</memory><os><type>hvm</type></os><devices>%s</devices></domain>"
            % (name, number, "".join(hostdevs))
        )

    assert card_vms() == dict.fromkeys(CARD_VMS, False)
    assert card_vms(GPU_2) == {}

    define(1, "c-gets-it", GPU_2).create()
    define(1, "c-gets-it", GPU, GPU_AUDIO)
    define(2, "b-audio-only", GPU_AUDIO).create()
    define(3, "a-loses-it", GPU, GPU_AUDIO).create()
    define(3, "a-loses-it")
    define(4, "d-other-card", GPU_2).create()
    found = card_vms()
    assert list(found) == ["a-loses-it", "b-audio-only", "c-gets-it"] + CARD_VMS
    assert [name for name, runs in found.items() if runs] == ["a-loses-it", "b-audio-only"]
    assert card_vms(GPU_2) == {"c-gets-it": True, "d-other-card": True}

    # A VM that somebody undefines meanwhile is left out
    original = libvirt.virDomain.XMLDesc

    def read(dom, flags=0):
        if dom.name() in ("a-loses-it", "win11-newer"):
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN)
        return original(dom, flags)

    monkeypatch.setattr(libvirt.virDomain, "XMLDesc", read)
    names = ["b-audio-only", "c-gets-it"] + [name for name in CARD_VMS if name != "win11-newer"]
    assert list(card_vms()) == names


def test_bluevm_wizard_facts_only_nvidia(tmp_path):
    """The integrated GPU of the host is never offered"""
    facts = gather_host_facts(
        wizard_conn(), hostfs=_host(tmp_path).hostfs, topology=topo("amd-6c12t-apu.xml")
    )
    assert PCIAddress(0, 0x0A, 0, 0) not in [gpu.address for gpu in facts.gpus]


def test_bluevm_wizard_facts_memory(tmp_path, monkeypatch):
    """meminfo, then libvirt's node info, then unknown"""
    tree = _host(tmp_path)
    conn = wizard_conn()

    def memory(hostfs):
        facts = gather_host_facts(conn, hostfs=hostfs, topology=topo(APU))
        return facts.host_memory_kib, facts.host_memory_source

    tree.write("/proc/meminfo", meminfo_text(total_kib=16777216))
    assert memory(tree.hostfs) == (16777216, "meminfo")
    tree.write("/proc/meminfo", "MemFree: 5 kB\n")
    assert memory(tree.hostfs) == (32559104, "nodeinfo")
    tree.remove("/proc/meminfo")
    assert memory(tree.hostfs) == (32559104, "nodeinfo")

    monkeypatch.setattr(conn, "getInfo", lambda: ["x86_64", 1])
    assert memory(None) == (1024, "nodeinfo")
    for info in (["x86_64", 0], ["x86_64", None], []):
        monkeypatch.setattr(conn, "getInfo", lambda info=info: info)
        assert memory(None) == (None, None)

    def broken():
        raise libvirt_error()

    monkeypatch.setattr(conn, "getInfo", broken)
    assert memory(None) == (None, None)


def test_bluevm_wizard_facts_topology(tmp_path, monkeypatch):
    """Without the argument the topology is the connection's, with the same HostFS"""
    tree = _host(tmp_path)
    conn = wizard_conn()
    seen = []

    def from_conn(seen_conn, hostfs=None):
        seen.append((seen_conn, hostfs))
        return topo(APU)

    monkeypatch.setattr(HostTopology, "from_conn", from_conn)
    facts = gather_host_facts(conn, hostfs=tree.hostfs)
    assert seen == [(conn, tree.hostfs)]
    assert (len(facts.topology.cores), facts.topology_error) == (6, None)

    def failing(_conn, hostfs=None):
        raise ValueError("no CPUs, hostfs=%s" % hostfs)

    monkeypatch.setattr(HostTopology, "from_conn", failing)
    facts = gather_host_facts(conn)
    assert (facts.topology, facts.topology_error) == (None, "no CPUs, hostfs=None")

    # The argument wins, also when the connection cannot tell
    topology = topo(APU)
    assert gather_host_facts(conn, topology=topology).topology is topology


def test_bluevm_wizard_facts_connection_gate():
    """Only a QEMU connection to the system daemon can create the VM (W-D12)"""
    session = gather_host_facts(wizard_conn(VARIANT_SESSION), topology=topo(APU))
    assert session.conn_problem == (
        "PCI passthrough of the GPU needs the system libvirt daemon (qemu:///system). This "
        "connection is a user session."
    )
    assert (session.uri, session.is_remote) == ("qemu:///session", False)
    # T-20: a plain test:/// connection
    nonqemu = gather_host_facts(wizard_conn(VARIANT_NONQEMU), topology=topo(APU))
    assert nonqemu.conn_problem == "blueVM creates QEMU/KVM VMs. Connect to qemu:///system."


def test_bluevm_wizard_facts_remote(monkeypatch):
    """T-10: no file of this computer is read for a remote host"""
    monkeypatch.setattr(wizard, "local_hostfs", _never("local_hostfs"))
    recorder = RecordingHostFS()
    conn = wizard_conn(VARIANT_REMOTE)
    facts = gather_host_facts(conn, hostfs=recorder, topology=topo(APU))
    assert not recorder.calls
    assert facts.is_remote
    assert facts.uri == "qemu+tls://fakeuri.example.com/system"
    assert facts.conn_problem is None
    assert not facts.host_files_read
    assert facts.host_memory_source == "nodeinfo"
    assert facts.virtio_win_hint is None
    assert [gpu.boot_vga for gpu in facts.gpus] == [None, None]
    assert [function.driver for function in facts.gpu(GPU).functions] == [None, None]

    seen = []
    monkeypatch.setattr(
        HostTopology, "from_conn", lambda _conn, hostfs: seen.append(hostfs) or topo(APU)
    )
    gather_host_facts(conn, hostfs=recorder)
    assert seen == [None]


def test_bluevm_wizard_facts_gone(monkeypatch):
    """A pool or network that was undefined since libvirt listed it is left out"""
    original_info = libvirt.virStoragePool.info
    original_active = libvirt.virNetwork.isActive

    def info(pool):
        if pool.name() == "small":
            raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_POOL)
        return original_info(pool)

    def is_active(net):
        if net.name() == "default":
            raise libvirt_error(libvirt.VIR_ERR_NO_NETWORK)
        return original_active(net)

    monkeypatch.setattr(libvirt.virStoragePool, "info", info)
    monkeypatch.setattr(libvirt.virNetwork, "isActive", is_active)
    facts = gather_host_facts(wizard_conn(), topology=topo(APU))
    assert [pool.name for pool in facts.pools] == ["default", "blockpool", "isos"]
    assert facts.networks == {"isolated": False}


@pytest.mark.parametrize(
    ("names", "missing", "empty", "other"),
    [
        (["listAllStoragePools"], "pools", [], "networks"),
        (["listNetworks", "listAllNetworks"], "networks", {}, "pools"),
    ],
)
def test_bluevm_wizard_facts_driver_support(monkeypatch, names, missing, empty, other):
    """
    W-D12: a libvirt driver without storage pools or networks still gets the
    text of the connection gate. Any other failure is an error, not "none".
    """
    for name in names:
        monkeypatch.setattr(
            libvirt.virConnect, name, _fail(libvirt_error(libvirt.VIR_ERR_NO_SUPPORT))
        )
    facts = gather_host_facts(wizard_conn(VARIANT_NONQEMU), topology=topo(APU))
    assert facts.conn_problem == "blueVM creates QEMU/KVM VMs. Connect to qemu:///system."
    assert getattr(facts, missing) == empty
    assert getattr(facts, other)

    for name in names:
        monkeypatch.setattr(libvirt.virConnect, name, _fail(libvirt_error(message="no daemon")))
    with pytest.raises(libvirt.libvirtError, match="no daemon"):
        gather_host_facts(wizard_conn(), topology=topo(APU))


def _free_gib(conn):
    """The free space of each pool for a new disk, as the wizard shows it"""
    facts = gather_host_facts(conn, topology=topo(APU))
    return {pool.name: pool.available // GIB for pool in facts.pools if pool.can_create_qcow2}


@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_wizard_refresh_pools(monkeypatch, variant):
    """
    POOL-1: libvirt measures a pool only when it is refreshed. The facts have
    the free space of now after refresh_pools(), and never refresh by
    themselves. Nothing else changes, also not the pool that is stopped.
    """
    folders = _Folders(monkeypatch, default=82, small=50, isos=100)
    conn = wizard_conn(variant)
    folders.free.update(default=95, small=5)
    before = state_snapshot(conn)
    assert _free_gib(conn) == {"default": 82, "small": 50, "isos": 100}
    assert not folders.refreshed
    refresh_pools(conn)
    # Each once, and not the logical pool
    assert sorted(folders.refreshed) == ["default", "isos", "small"]
    assert _free_gib(conn) == {"default": 95, "small": 5, "isos": 100}
    assert state_snapshot(conn) == before


def test_bluevm_wizard_refresh_pools_network_share(monkeypatch):
    """
    A pool on a network share can hold a new disk too, but its refresh would
    wait for a server that is gone, and the wizard with it
    """
    folders = _Folders(monkeypatch)
    conn = wizard_conn()
    for pool_type, source in (
        ("fs", "<device path='/dev/bluevm-vg/data'/>"),
        ("netfs", "<host name='nas.example.com'/><dir path='/export'/>"),
    ):
        xml = (
            "<pool type='%s'><name>on-%s</name><source>%s</source>"
            "<target><path>/bluevm-%s</path></target></pool>"
            % (pool_type, pool_type, source, pool_type)
        )
        conn.storagePoolDefineXML(xml, 0).create(0)
    assert sorted(_free_gib(conn)) == ["default", "isos", "on-fs", "on-netfs", "small"]
    refresh_pools(conn)
    assert sorted(folders.refreshed) == ["default", "isos", "on-fs", "small"]


@pytest.mark.parametrize("name", ["default", "isos", "small"])
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (libvirt.VIR_ERR_INTERNAL_ERROR, "the pool has asynchronous jobs running"),
        (libvirt.VIR_ERR_OPERATION_DENIED, "read only access"),
        (libvirt.VIR_ERR_NO_STORAGE_POOL, "no pool with matching uuid"),
    ],
)
def test_bluevm_wizard_refresh_pools_error(monkeypatch, caplog, name, code, reason):
    """
    A pool that libvirt cannot refresh now keeps its old number and stops
    nothing, whichever it is. The log has the reason.
    """
    caplog.set_level(logging.DEBUG, logger="virtinst")
    folders = _Folders(monkeypatch, default=82, small=82, isos=82)
    folders.free.update(default=95, small=95, isos=95)
    folders.errors[name] = libvirt_error(code, reason)
    conn = wizard_conn()
    refresh_pools(conn)
    assert sorted(folders.refreshed) == ["default", "isos", "small"]
    assert _free_gib(conn) == dict({"default": 95, "small": 95, "isos": 95}, **{name: 82})
    assert "Cannot refresh the storage pool %s: %s" % (name, reason) in caplog.text


@pytest.mark.parametrize("code", [libvirt.VIR_ERR_NO_SUPPORT, libvirt.VIR_ERR_INTERNAL_ERROR])
def test_bluevm_wizard_refresh_pools_no_list(monkeypatch, caplog, code):
    """
    Without storage pools, or without an answer about them, there is nothing
    to refresh: gather_host_facts() tells the two apart. The log has the
    reason.
    """
    caplog.set_level(logging.DEBUG, logger="virtinst")
    conn = wizard_conn(VARIANT_NONQEMU)
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", _never("virStoragePool.refresh"))
    error = libvirt_error(code, "synthetic answer")
    monkeypatch.setattr(libvirt.virConnect, "listAllStoragePools", _fail(error))
    refresh_pools(conn)
    assert "Cannot list the storage pools to refresh them: synthetic answer" in caplog.text


###########
# Choices #
###########


def test_bluevm_wizard_suggest_vm_name():
    conn = wizard_conn()
    assert suggest_vm_name(conn) == "win11-nvidia"
    _define_plain(conn, "win11-nvidia")
    assert suggest_vm_name(conn) == "win11-nvidia-2"
    _define_plain(conn, "win11-nvidia-2")
    assert suggest_vm_name(conn) == "win11-nvidia-3"


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("win11-nvidia", True),
        ("win11_nvidia-2.test", True),
        ("7", True),
        ("win 11; x", False),
        ("a/b", False),
        ("", False),
        ("win11\n", False),
        ("win11'", False),
        ("w\u00efn", False),
    ],
)
def test_bluevm_wizard_vm_name_re(name, valid):
    """SAF-11: names that are safe in a file name and in every text"""
    assert bool(VM_NAME_RE.fullmatch(name)) == valid
    session = _Session()
    problems = session.check(PAGE_RESOURCES, session.choices(name=name))
    expected = [] if valid else ["Use only letters, digits, dots, hyphens and underscores."]
    assert _errors(problems, "name") == expected


def test_bluevm_wizard_name_limits():
    """A name that is no file name, or too long for the setup record, stops at its page"""
    session = _Session()

    def vm_errors(name):
        return _errors(session.check(PAGE_RESOURCES, session.choices(name=name)), "name")

    def volume_errors(name):
        choices = session.choices(volume_name=name)
        return _errors(session.check(PAGE_MEDIA, choices), "volume_name")

    dots = "The name cannot be '.' or '..'. Add a letter or a digit."
    volume = "The name of the disk volume is not valid. "
    for name in (".", ".."):
        assert vm_errors(name) == [dots]
        assert volume_errors(name) == [volume + dots]
    assert vm_errors("...") == volume_errors("...") == []

    assert vm_errors("x" * 200) == []
    assert vm_errors("x" * 201) == ["Use at most 200 characters."]
    assert volume_errors("x" * 255) == []
    assert volume_errors("x" * 256) == [volume + "Use at most 255 characters."]


def test_bluevm_wizard_suggest_volume_name(monkeypatch):
    """T-13: from the volumes that libvirt lists, without touching the pool"""
    conn = wizard_conn()
    before = state_snapshot(conn)
    for method in ("refresh", "create"):
        monkeypatch.setattr(libvirt.virStoragePool, method, _never("virStoragePool." + method))
    monkeypatch.setattr(StorageVolume, "__init__", _never("StorageVolume"))
    assert suggest_volume_name(conn, "default", "win11-nvidia") == "win11-nvidia.qcow2"
    assert suggest_volume_name(conn, "default", "existing") == "existing-2.qcow2"
    assert suggest_volume_name(conn, "small", "existing") == "existing.qcow2"
    # An inactive pool lists nothing, and stays inactive
    assert suggest_volume_name(conn, "offline", "win11") == "win11.qcow2"
    assert state_snapshot(conn) == before


def test_bluevm_wizard_suggest_volume_name_skips():
    conn = wizard_conn()
    pool = conn.storagePoolLookupByName("default")
    pool.createXML("<volume><name>existing-2.qcow2</name><capacity>1</capacity></volume>", 0)
    assert suggest_volume_name(conn, "default", "existing") == "existing-3.qcow2"


@pytest.mark.parametrize(
    ("free", "size"),
    [
        (500, 128),
        (148, 128),
        (147, 127),
        (120, 100),
        (110, 90),
        (84, 64),
        # Above the room: the media page then asks for the tick
        (83, 64),
        (60, 64),
        (5, 64),
    ],
)
def test_bluevm_wizard_suggest_disk_gib(free, size):
    """SAF-05: the suggestion leaves 20 GiB for the host, or is Windows 11's minimum"""
    pool = _pool_info(free)
    assert suggest_disk_gib(pool) == size
    assert disk_room_gib(pool) == free - 20
    # Part of a GiB does not count
    pool.available += GIB - 1
    assert suggest_disk_gib(pool) == size


def test_bluevm_wizard_suggest_disk_gib_fixture():
    facts = _Session().facts
    # 100 and 50 GiB free: the test driver ignores the pool sizes of the file
    assert suggest_disk_gib(facts.pool("default")) == 80
    assert suggest_disk_gib(facts.pool("small")) == 64
    assert disk_room_gib(facts.pool("small")) == 30


def _hybrid_topology():
    with open(
        os.path.join(REPO, "tests", "data", "bluevm", "caps", "intel-hybrid-8p16e.xml"),
        encoding="utf-8",
    ) as f:
        return HostTopology.from_caps_xml(
            f.read(), p_cpus=list(range(16)), e_cpus=list(range(16, 32))
        )


def test_bluevm_wizard_cpu_options_apu():
    """The reference 5500GT has one strategy: 10 vCPUs, and the host keeps core 0"""
    [option] = cpu_options(topo(APU))
    assert (option.strategy, option.recommended) == (STRATEGY_DEFAULT, True)
    assert option.label == "All cores but the first for Windows"
    assert option.plan.vcpus == 10
    assert option.plan.vm_cpus == [1, 2, 3, 4, 5, 7, 8, 9, 10, 11]
    assert option.plan.host_cpus == [0, 6]
    # The cap of the VM's cores goes to the plan
    [capped] = cpu_options(topo(APU), max_vm_cores=4)
    assert capped.plan.vcpus == 8


def test_bluevm_wizard_cpu_options_others():
    """Only strategies that work on the host, with the automatic one marked"""

    def offered(topology):
        return [(option.strategy, option.recommended) for option in cpu_options(topology)]

    assert offered(_hybrid_topology()) == [(STRATEGY_HYBRID, True), (STRATEGY_DEFAULT, False)]
    assert offered(topo("amd-16c32t-x3d.xml")) == [(STRATEGY_L3, True), (STRATEGY_DEFAULT, False)]
    # One core cannot be shared between the host and the VM
    assert not cpu_options(topo("singlecore.xml"))
    assert not cpu_options(None)
    labels = [option.label for option in cpu_options(_hybrid_topology())]
    labels += [option.label for option in cpu_options(topo("amd-16c32t-x3d.xml"))]
    assert labels == [
        "P-cores for Windows, E-cores for the host",
        "All cores but the first for Windows",
        "The cores of one L3 cache for Windows, the others for the host",
        "All cores but the first for Windows",
    ]


def test_bluevm_wizard_cpu_plan():
    session = _Session()
    assert cpu_plan(session.choices(), session.facts).strategy == STRATEGY_DEFAULT
    assert cpu_plan(session.choices(max_vm_cores=2), session.facts).vcpus == 4
    # A forced strategy that the host cannot do is an error, never replaced
    with pytest.raises(ValueError):
        cpu_plan(session.choices(cpu_strategy=STRATEGY_HYBRID), session.facts)
    session.facts.topology = None
    session.facts.topology_error = "synthetic topology error"
    with pytest.raises(ValueError, match="^synthetic topology error$"):
        cpu_plan(session.choices(), session.facts)
    session.facts.topology_error = None
    with pytest.raises(ValueError, match="could not read the CPU topology"):
        cpu_plan(session.choices(), session.facts)


def test_bluevm_wizard_memory_plan():
    session = _Session()

    def plan(**overrides):
        return memory_plan(session.choices(**overrides), session.facts)

    assert (plan().vm_gib, plan().profile) == (24, PROFILE_DEFAULT)
    assert plan().host_total_kib == 32559104
    assert not plan().warnings
    balanced = plan(memory_profile=PROFILE_BALANCED)
    assert (balanced.vm_gib, balanced.profile) == (16, PROFILE_BALANCED)
    # The size of an earlier custom choice does not count for a profile
    assert plan(memory_profile=PROFILE_BALANCED, custom_gib=8).vm_gib == 16
    assert plan(memory_profile=MEMORY_CUSTOM, custom_gib=8).vm_gib == 8
    # The host keeps 5 of its 31 GiB: a warning
    warnings = plan(memory_profile=MEMORY_CUSTOM, custom_gib=26).warnings
    assert len(warnings) == 1
    assert warnings[0].startswith("The host keeps only 5.0 GiB of memory.")
    with pytest.raises(ValueError, match="less than the 4 GiB it needs"):
        plan(memory_profile=MEMORY_CUSTOM, custom_gib=30)
    with pytest.raises(ValueError, match="Enter how much memory the VM gets"):
        plan(memory_profile=MEMORY_CUSTOM)
    with pytest.raises(ValueError, match="Unknown memory profile"):
        plan(memory_profile="other")
    # Unknown host memory: a plan without a check of what is left
    session.facts.host_memory_kib = None
    assert plan(memory_profile=MEMORY_CUSTOM, custom_gib=30).host_kib is None


@pytest.mark.parametrize("max_vm_cores", [1, 3, None])
@pytest.mark.parametrize("resolution", LG_RESOLUTIONS + (None,))
def test_bluevm_wizard_memory_start_hook(resolution, max_vm_cores):
    """
    On every host the largest size that the wizard takes is the largest that
    the start hook takes. The hook reads the memory that QEMU needs from the
    XML that libvirt has of the VM.
    """
    session = _Session()
    choices = session.choices(
        memory_profile=MEMORY_CUSTOM, custom_gib=8, max_vm_cores=max_vm_cores, looking_glass=False
    )
    if resolution:
        choices.looking_glass = True
        choices.lg_width, choices.lg_height = resolution
    dom = session.conn.defineXML(session.preview(choices).install_xml)
    overhead_kib = qemuhook.parse_domain(dom.XMLDesc()).overhead_kib

    def hook_takes(gib):
        meminfo = {"MemTotal": host_kib, "MemAvailable": host_kib}
        no_pages = qemuhook.Pool(0, 0, 0, 0, 0)
        numbers = qemuhook.capacity(meminfo, no_pages, gib * 512, 2048, overhead_kib)
        return numbers["refusal"] is None

    for host_kib in range(8 * 1024 * 1024, 64 * 1024 * 1024 + 1, 64 * 1024):
        session.facts.host_memory_kib = host_kib
        max_gib = max_memory_gib(choices, session.facts)
        assert hook_takes(max_gib)
        assert not hook_takes(max_gib + 1)
        choices.custom_gib = max_gib + 1
        with pytest.raises(ValueError) as error:
            memory_plan(choices, session.facts)
        choices.custom_gib = max_gib
        if max_gib >= 4:
            assert str(error.value).endswith(" Choose %d GiB or less." % max_gib)
            assert memory_plan(choices, session.facts).vm_gib == max_gib
        else:
            assert "too little for Windows 11" in str(error.value)
            with pytest.raises(ValueError, match="too little for Windows 11"):
                memory_plan(choices, session.facts)


def test_bluevm_wizard_memory_texts():
    """What the user reads when the memory does not fit"""
    session = _Session()

    def error(host_mib, custom_gib, **overrides):
        session.facts.host_memory_kib = host_mib * 1024
        choices = session.choices(memory_profile=MEMORY_CUSTOM, custom_gib=custom_gib, **overrides)
        (message,) = _errors(session.check(PAGE_RESOURCES, choices), "memory_profile")
        return message

    # A computer with 32 GB, of which the firmware keeps a part
    assert error(31440, 27) == (
        "The host has 30.7 GiB of memory. 27 GiB for the VM and about 560 MiB for QEMU would "
        "leave it less than the 4 GiB it needs. Choose 26 GiB or less."
    )
    for profile, vm_gib in ((PROFILE_DEFAULT, 24), (PROFILE_BALANCED, 16)):
        choices = session.choices(memory_profile=profile)
        assert memory_plan(choices, session.facts).vm_gib == vm_gib
    assert "about 528 MiB for QEMU" in error(31440, 27, looking_glass=False)
    # A computer with 8 GB
    assert error(7900, 4) == (
        "The host has 7.7 GiB of memory. That is too little for Windows 11 in a VM: Windows needs "
        "4 GiB, the host 4 GiB and QEMU about 560 MiB."
    )


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (100 * GIB, "100 GiB"),
        (100 * GIB - 1, "99.9 GiB"),
        (7 * GIB + GIB // 2, "7.5 GiB"),
        (GIB + 1, "1.0 GiB"),
        (GIB, "1 GiB"),
        (GIB - 1, "1023 MiB"),
        (2 * 1024 * 1024, "2 MiB"),
        (0, "0 MiB"),
        (-5, "0 MiB"),
    ],
)
def test_bluevm_wizard_format_size(size, text):
    """Rounded down: never more than there is"""
    assert format_size(size) == text


#############
# Host page #
#############


def test_bluevm_wizard_page_host():
    session = _Session()
    assert session.check(PAGE_HOST, session.choices()) == []

    for results in (None, []):
        [problem] = check_page(
            session.conn, PAGE_HOST, session.choices(), session.facts, results=results
        )
        assert (problem.page, problem.field, problem.severity, problem.message) == (
            PAGE_HOST,
            None,
            SEVERITY_ERROR,
            "The Host Check has no results yet.",
        )

    # The Host Check calls a GPU with a USB controller ready, so the text does
    # not send anybody there; it also fits a host without a GPU
    for gpus in ([gpu for gpu in session.facts.gpus if not gpu.ready], []):
        session.facts.gpus = gpus
        assert _errors(session.check(PAGE_HOST, session.choices())) == [
            "No NVIDIA GPU is ready for passthrough. The lines below say why."
        ]


def test_bluevm_wizard_page_host_blocking_checks():
    """Only an ERROR of a check that Create needs blocks the wizard"""
    assert set(CREATE_BLOCKING_CHECKS) == {CHECK_KVM, CHECK_SPICE, CHECK_FIRMWARE, CHECK_TPM}
    session = _Session()
    for check_id in CREATE_BLOCKING_CHECKS:
        session.results = _results(_result(check_id, STATUS_ERROR, detail="It is missing."))
        assert _errors(session.check(PAGE_HOST, session.choices())) == [
            "Title of %s: It is missing." % check_id
        ]
        for status in (STATUS_WARNING, STATUS_INFO):
            session.results = [_result(check_id, status)]
            assert not session.check(PAGE_HOST, session.choices())
    # The page lists every other problem of the host itself
    session.results = _results(
        _result(CHECK_IOMMU, STATUS_ERROR), _result(CHECK_NESTED, STATUS_WARNING)
    )
    assert not session.check(PAGE_HOST, session.choices())


@pytest.mark.parametrize("variant", [VARIANT_SESSION, VARIANT_NONQEMU])
def test_bluevm_wizard_page_host_connection(variant):
    session = _Session(variant=variant)
    assert _errors(session.check(PAGE_HOST, session.choices())) == [session.facts.conn_problem]


##################
# Resources page #
##################


def test_bluevm_wizard_page_resources():
    session = _Session()
    assert session.check(PAGE_RESOURCES, session.choices()) == []

    problems = session.check(
        PAGE_RESOURCES,
        session.choices(
            memory_profile=MEMORY_CUSTOM, custom_gib=30, cpu_strategy=STRATEGY_L3, name="a b"
        ),
    )
    assert [(problem.field, problem.severity) for problem in problems] == [
        ("name", SEVERITY_ERROR),
        ("memory_profile", SEVERITY_ERROR),
        ("cpu_strategy", SEVERITY_ERROR),
    ]
    assert {problem.page for problem in problems} == {PAGE_RESOURCES}
    assert "less than the 4 GiB it needs" in problems[1].message


def test_bluevm_wizard_page_resources_name_in_use():
    session = _Session()
    [message] = _errors(session.check(PAGE_RESOURCES, session.choices(name="busy-vm")), "name")
    assert message == "Guest name 'busy-vm' is already in use. The name 'win11-nvidia' is free."
    _define_plain(session.conn, "win11-nvidia")
    [message] = _errors(session.check(PAGE_RESOURCES, session.choices()), "name")
    assert message == (
        "Guest name 'win11-nvidia' is already in use. The name 'win11-nvidia-2' is free."
    )


def test_bluevm_wizard_page_resources_warnings():
    """The warnings of both plans, and unknown host memory"""
    session = _Session()
    memory = session.choices(memory_profile=MEMORY_CUSTOM, custom_gib=26)
    [problem] = session.check(PAGE_RESOURCES, memory)
    assert (problem.field, problem.severity) == ("memory_profile", SEVERITY_WARNING)
    assert problem.message == memory_plan(memory, session.facts).warnings[0]

    # The other strategy of a hybrid CPU mixes cores: plan.py warns about it
    session.facts.topology = _hybrid_topology()
    mixed = session.choices(cpu_strategy=STRATEGY_DEFAULT)
    expected = cpu_plan(mixed, session.facts).warnings
    assert expected
    assert _warnings(session.check(PAGE_RESOURCES, mixed), "cpu_strategy") == expected

    session.facts.host_memory_kib = None
    assert _warnings(session.check(PAGE_RESOURCES, session.choices()), "memory_profile") == [
        "blueVM could not read how much memory the host has, so it cannot check what is left for "
        "the host."
    ]


##################
# Storage safety #
##################

_ROLE_FIELDS = {
    ROLE_DISK: "disk_path",
    ROLE_WINDOWS: "install_iso",
    ROLE_VIRTIO_WIN: "virtio_win_iso",
}
_NOT_FOUND = {
    ROLE_DISK: "The disk image '%s' was not found or cannot be read.",
    ROLE_WINDOWS: "The Windows ISO '%s' was not found or cannot be read.",
    ROLE_VIRTIO_WIN: "The virtio-win ISO '%s' was not found or cannot be read.",
}


DRIVERS_AS_WINDOWS_TEXT = (
    "'%s' is the virtio-win ISO with the drivers, not the Windows 11 ISO. It belongs in the field "
    "'virtio-win ISO'."
)
WINDOWS_AS_DRIVERS_TEXT = (
    "'%s' looks like the Windows ISO, not like the virtio-win ISO. Choose the virtio-win ISO: "
    "without its storage driver, Windows Setup cannot see the disk of the VM."
)
OTHER_DRIVERS_TEXT = (
    "'%s' does not look like the virtio-win ISO. If it has no virtio storage driver, Windows Setup "
    "cannot see the disk of the VM. The virtio-win ISO has that driver."
)


def _device_text(role):
    return DISK_DEVICE_TEXT if role == ROLE_DISK else ISO_DEVICE_TEXT


def _storage_message(conn, path, role):
    """The one storage error of ``path``, or None"""
    problems = storage_problems(conn, path, role)
    assert len(problems) <= 1
    for problem in problems:
        assert (problem.page, problem.field, problem.severity) == (
            PAGE_MEDIA,
            _ROLE_FIELDS[role],
            SEVERITY_ERROR,
        )
        return problem.message
    return None


@pytest.fixture(name="role", params=sorted(_ROLE_FIELDS))
def _role_fixture(request):
    return request.param


def test_bluevm_wizard_storage_accepted(tmp_path, role):
    """Regular files and file volumes, also through a link or file://"""
    conn = wizard_conn()
    image = tmp_path / "image file"
    _make_iso(image, "virtio-win-0.1.302" if role == ROLE_VIRTIO_WIN else "CCCOMA_X64FRE")
    link = tmp_path / "link"
    link.symlink_to(image)
    for path in (str(image), str(link), "file://%s" % image, WINDOWS_ISO, EXISTING_DISK):
        assert _storage_message(conn, path, role) is None


@pytest.mark.parametrize("path", [None, ""])
def test_bluevm_wizard_storage_missing(path):
    conn = wizard_conn()
    texts = [_storage_message(conn, path, role) for role in (ROLE_WINDOWS, ROLE_VIRTIO_WIN)]
    assert texts == [
        "Choose the Windows 11 ISO.",
        "Choose the virtio-win ISO. Windows Setup needs its storage driver to see the disk of the "
        "VM.",
    ]
    assert _storage_message(conn, path, ROLE_DISK) == "Choose the disk image file for the VM."


def test_bluevm_wizard_storage_not_regular(tmp_path, role):
    """A path that is not there, a directory, a FIFO and a URL are errors"""
    conn = wizard_conn()
    missing = str(tmp_path / "missing.iso")
    assert _storage_message(conn, missing, role) == _NOT_FOUND[role] % missing
    fifo = str(tmp_path / "fifo")
    os.mkfifo(fifo)
    kind = "a disk image" if role == ROLE_DISK else "an ISO image"
    for path in (str(tmp_path), fifo):
        assert _storage_message(conn, path, role) == (
            "'%s' is not a regular file, so it cannot be %s." % (path, kind)
        )
    # profile.py would take a URL for an ISO; the wizard does not
    url = "https://example.com/win11.iso"
    assert _storage_message(conn, url, role) == _NOT_FOUND[role] % url


@pytest.mark.parametrize("test", ["S_ISBLK", "S_ISCHR"])
def test_bluevm_wizard_storage_device_node(tmp_path, monkeypatch, role, test):
    """SAF-01: a device node anywhere. A regular file stands in for it"""
    conn = wizard_conn()
    device = tmp_path / "nvme1n1"
    device.write_bytes(b"data")
    monkeypatch.setattr(stat, test, stat.S_ISREG)
    assert _storage_message(conn, str(device), role) == _device_text(role) % device


def test_bluevm_wizard_storage_link_to_dev(tmp_path, monkeypatch, role):
    """SAF-01: a link to a path under /dev is the device that it names"""
    conn = wizard_conn()
    # The link dangles: nothing in /dev is read
    link = tmp_path / "innocent.img"
    link.symlink_to("/dev/bluevm-no-such-disk")
    assert _storage_message(conn, str(link), role) == _device_text(role) % link

    plain = tmp_path / "plain.img"
    _make_iso(plain, "virtio-win-0.1.302" if role == ROLE_VIRTIO_WIN else "CCCOMA_X64FRE")
    assert _storage_message(conn, str(plain), role) is None
    original = os.path.realpath
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda path, **kwargs: (
            "/dev/disk/by-id/x" if path == str(plain) else original(path, **kwargs)
        ),
    )
    assert _storage_message(conn, str(plain), role) == _device_text(role) % plain
    for path in ("/dev/bluevm-no-such-disk", "/dev", "/tmp/../dev/bluevm-no-such-disk"):
        message = _storage_message(conn, path, role)
        assert message == _device_text(role) % os.path.abspath(path)
    # Only /dev itself, not every path that starts with these letters
    assert _storage_message(conn, "/devel/x.img", role) == _NOT_FOUND[role] % "/devel/x.img"


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (libvirt.VIR_STORAGE_VOL_BLOCK, "block device"),
        (libvirt.VIR_STORAGE_VOL_DIR, "directory"),
        (libvirt.VIR_STORAGE_VOL_NETWORK, "network"),
        (libvirt.VIR_STORAGE_VOL_NETDIR, "network directory"),
        (libvirt.VIR_STORAGE_VOL_PLOOP, "ploop"),
        (77, "type 77"),
    ],
)
def test_bluevm_wizard_storage_volume_kinds(monkeypatch, role, kind, name):
    """SAF-01: a volume must be a file volume, on every connection"""
    monkeypatch.setattr(libvirt.virStorageVol, "info", lambda _vol: [kind, 1, 1])
    for variant in (VARIANT_MAIN, VARIANT_REMOTE):
        conn = wizard_conn(variant)
        expected = VOLUME_KIND_TEXT % (EXISTING_DISK, name)
        assert _storage_message(conn, EXISTING_DISK, role) == expected


def test_bluevm_wizard_storage_block_volume(role):
    """SAF-01: the logical volume of the fixture"""
    for variant in (VARIANT_MAIN, VARIANT_REMOTE):
        message = _storage_message(wizard_conn(variant), BLOCK_VOLUME, role)
        assert message == VOLUME_KIND_TEXT % (BLOCK_VOLUME, "block device")


def test_bluevm_wizard_storage_volume_to_dev(monkeypatch, role):
    """A directory pool lists a link to a device as a file volume"""
    conn = wizard_conn()
    remote = wizard_conn(VARIANT_REMOTE)
    monkeypatch.setattr(
        os.path, "realpath", lambda path, **_kw: "/dev/sdz9" if path == EXISTING_DISK else path
    )
    assert _storage_message(conn, EXISTING_DISK, role) == _device_text(role) % EXISTING_DISK
    # The links of this computer say nothing about a remote host
    assert _storage_message(remote, EXISTING_DISK, role) is None
    # There, only the path itself can tell
    volume = remote.storageVolLookupByPath(EXISTING_DISK)
    for path in ("/dev/sdz9", "/dev//sdz9", "//dev/sdz9"):
        monkeypatch.setattr(remote, "storageVolLookupByPath", {path: volume}.__getitem__)
        assert _storage_message(remote, path, role) == _device_text(role) % path


def test_bluevm_wizard_storage_volume_unreadable(monkeypatch, role):
    def info(_vol):
        raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_VOL)

    monkeypatch.setattr(libvirt.virStorageVol, "info", info)
    assert _storage_message(wizard_conn(), EXISTING_DISK, role) == _NOT_FOUND[role] % EXISTING_DISK


def test_bluevm_wizard_storage_remote(tmp_path, monkeypatch, role):
    """Remote: volumes only, and no path is looked up on this computer"""
    conn = wizard_conn(VARIANT_REMOTE)
    image = tmp_path / "local.iso"
    image.write_bytes(b"data")
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat"):
            patch.setattr(os, name, _never("os." + name))
        patch.setattr(os.path, "realpath", _never("os.path.realpath"))
        message = _storage_message(conn, str(image), role)
        accepted = _storage_message(conn, WINDOWS_ISO, role)
    assert message == REMOTE_PATH_TEXT % image
    assert accepted is None
    # The path stays as it is: the folders of this computer do not count
    for path in ("x.iso", "/images/../x.iso"):
        assert _storage_message(conn, path, role) == REMOTE_PATH_TEXT % path


@pytest.mark.parametrize(
    ("role", "name", "severity", "text"),
    [
        (ROLE_WINDOWS, "CCCOMA_X64FRE_EN-US_DV9", None, None),
        # Another edition, or an ISO that somebody made: no word
        (ROLE_WINDOWS, "CPBA_X64FRE_DE-DE_DV9", None, None),
        (ROLE_WINDOWS, "MY_WINDOWS", None, None),
        (ROLE_WINDOWS, "", None, None),
        (ROLE_WINDOWS, "virtio-win-0.1.302", SEVERITY_ERROR, DRIVERS_AS_WINDOWS_TEXT),
        (ROLE_WINDOWS, "VIRTIO-WIN", SEVERITY_ERROR, DRIVERS_AS_WINDOWS_TEXT),
        (ROLE_VIRTIO_WIN, "virtio-win-0.1.302", None, None),
        (ROLE_VIRTIO_WIN, "VIRTIO-WIN", None, None),
        (ROLE_VIRTIO_WIN, "CCCOMA_X64FRE_EN-US_DV9", SEVERITY_WARNING, WINDOWS_AS_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "cccoma_a64fre_en-us_dv9", SEVERITY_WARNING, WINDOWS_AS_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "SSS_X64FREE_EN-US_DV9", SEVERITY_WARNING, WINDOWS_AS_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "SSS_X64", SEVERITY_WARNING, WINDOWS_AS_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "CPBA_X64FRE_DE-DE_DV9", SEVERITY_WARNING, WINDOWS_AS_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "MY_DRIVERS", SEVERITY_WARNING, OTHER_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "MY virtio-win", SEVERITY_WARNING, OTHER_DRIVERS_TEXT),
        (ROLE_VIRTIO_WIN, "", SEVERITY_WARNING, OTHER_DRIVERS_TEXT),
    ],
)
def test_bluevm_wizard_storage_iso_name(tmp_path, role, name, severity, text):
    """The name in the header of an ISO tells which of the two it is"""
    path = _make_iso(tmp_path / "x.iso", name)
    problems = storage_problems(wizard_conn(), path, role)
    found = [(problem.page, problem.severity, problem.message) for problem in problems]
    assert found == ([(PAGE_MEDIA, severity, text % path)] if text else [])
    assert [problem.field for problem in problems] == [_ROLE_FIELDS[role]] * len(problems)


@pytest.mark.parametrize("role", [ROLE_WINDOWS, ROLE_VIRTIO_WIN])
def test_bluevm_wizard_storage_iso_content(tmp_path, role):
    """A file that is no ISO image, or only the first part of one"""
    conn = wizard_conn()
    name = "virtio-win-0.1.302" if role == ROLE_VIRTIO_WIN else "CCCOMA_X64FRE"
    path = str(tmp_path / "x.iso")
    # A text, an empty file, and one that ends before the header does
    iso = _make_iso(path, name)
    for content in (b"milk, bread\n" * 4000, b"", (tmp_path / "x.iso").read_bytes()[:32770]):
        (tmp_path / "x.iso").write_bytes(content)
        assert _storage_message(conn, path, role) == "'%s' is not an ISO image." % path

    # A download that stopped, a byte too few, and data after the image
    mib = 1024 * 1024
    incomplete = "'%s' is incomplete: %%s are missing. Download it again." % path
    for total, size, missing in (
        (8 * GIB, 100 * 1024, "7.9 GiB of 8 GiB"),
        (3 * mib, 3 * mib - 1, "1 MiB of 3 MiB"),
        (3 * mib, 3 * mib, None),
        (3 * mib, 4 * mib, None),
    ):
        assert _make_iso(path, name, total, size) == iso
        message = _storage_message(conn, path, role)
        assert message == (incomplete % missing if missing else None)
    # The header names the size of a block too
    _make_iso(path, name, 3 * mib, block=1024)
    assert _storage_message(conn, path, role) is None


@pytest.mark.parametrize("role", [ROLE_WINDOWS, ROLE_VIRTIO_WIN])
def test_bluevm_wizard_storage_iso_volume(tmp_path, monkeypatch, role):
    """
    virt-manager makes a pool of the folder of a chosen ISO, so a download
    can be a volume: its content counts like that of any other file
    """
    conn = wizard_conn()
    xml = "<pool type='dir'><name>downloads</name><target><path>%s</path></target></pool>"
    pool = conn.storagePoolDefineXML(xml % tmp_path, 0)
    pool.create(0)
    pool.createXML("<volume><name>x.iso</name><capacity>1024</capacity></volume>", 0)
    image = tmp_path / "x.iso"
    assert conn.storageVolLookupByPath(str(image)).name() == "x.iso"
    image.write_text("milk, bread")
    message = _storage_message(conn, str(image), role)
    assert message == "'%s' is not an ISO image." % image
    _make_iso(image, "virtio-win-0.1.302" if role == ROLE_VIRTIO_WIN else "CCCOMA_X64FRE")
    assert _storage_message(conn, str(image), role) is None

    # A FIFO is a file volume too, and open() would wait for its other end
    image.unlink()
    os.mkfifo(image)
    monkeypatch.setattr(wizard, "open", _never("open()"), raising=False)
    assert _storage_message(conn, str(image), role) is None


def test_bluevm_wizard_storage_iso_unreadable(tmp_path, monkeypatch):
    """
    libvirt gives the files of its pools to root: what blueVM cannot read
    is no problem. Of a file that it can read it reads only the header.
    """
    conn = wizard_conn()
    path = tmp_path / "x.iso"
    path.write_bytes(b"milk, bread\n" * 40000)
    ends = []

    class Image:
        """A file whose end of use is noted"""

        def __init__(self, *args, **kwargs):
            self._image = open(*args, **kwargs)  # pylint: disable=consider-using-with

        def __enter__(self):
            return self._image

        def __exit__(self, *_args):
            ends.append(os.lseek(self._image.fileno(), 0, os.SEEK_CUR))
            self._image.close()

    monkeypatch.setattr(wizard, "open", Image, raising=False)
    assert _storage_message(conn, str(path), ROLE_WINDOWS) == "'%s' is not an ISO image." % path
    assert len(ends) == 1
    assert ends[0] <= 40 * 1024
    monkeypatch.setattr(wizard, "open", _fail(PermissionError(13, "no")), raising=False)
    for role in (ROLE_WINDOWS, ROLE_VIRTIO_WIN):
        assert _storage_message(conn, str(path), role) is None


def test_bluevm_wizard_storage_relative(tmp_path, monkeypatch):
    """A relative path is made absolute, as build_guest() does"""
    conn = wizard_conn()
    with monkeypatch.context() as patch:
        patch.setattr(os, "getcwd", lambda: str(tmp_path))
        message = _storage_message(conn, "x.iso", ROLE_WINDOWS)
    assert message == _NOT_FOUND[ROLE_WINDOWS] % (tmp_path / "x.iso")


def test_bluevm_wizard_storage_volume_path(monkeypatch):
    """A volume keeps its path, which is not absolute in a network pool"""
    conn = wizard_conn()
    volume = conn.storageVolLookupByPath(EXISTING_DISK)
    monkeypatch.setattr(volume, "info", lambda: [libvirt.VIR_STORAGE_VOL_NETWORK, 1, 1])
    monkeypatch.setattr(conn, "storageVolLookupByPath", {"images/win11": volume}.__getitem__)
    assert _storage_message(conn, "images/win11", ROLE_DISK) == (
        VOLUME_KIND_TEXT % ("images/win11", "network")
    )


def _guest_with(conn, **overrides):
    """The parsed install build with attributes of its disk set"""
    guest = build_guest(conn, _install_options(conn))
    disk = guest.devices.disk[0]
    for name, value in overrides.items():
        if name == "path":
            disk.set_source_path(value)
        else:
            setattr(disk, name, value)
    return parse_guest(conn, guest.get_xml())


def _install_options(conn, choices=None):
    """The ProfileOptions that the preview of an existing disk would build"""
    session = _Session()
    preview = build_preview(
        conn, choices or session.existing(), session.facts, session.results, checker=_Checker()
    )
    assert preview.options is not None
    return preview.options


def test_bluevm_wizard_guest_storage(tmp_path, monkeypatch):
    """SAF-01: the check of what libvirt would get, for every disk and DVD"""
    conn = wizard_conn()
    assert not guest_storage_problems(_guest_with(conn), False)

    link = tmp_path / "image.qcow2"
    link.symlink_to("/dev/bluevm-no-such-disk")
    guest = _guest_with(conn, path=str(link))
    assert guest.devices.disk[0].type == "file"
    assert guest_storage_problems(guest, False) == [DISK_DEVICE_TEXT % link]
    # The links of this computer say nothing about a remote host
    assert not guest_storage_problems(guest, True)
    for remote in (False, True):
        guest = _guest_with(conn, path="/dev/sdz9", type="file")
        assert guest_storage_problems(guest, remote) == [DISK_DEVICE_TEXT % "/dev/sdz9"]
        guest = _guest_with(conn, path="/dev/sdz9", type="block")
        assert guest_storage_problems(guest, remote) == [DISK_DEVICE_TEXT % "/dev/sdz9"]

    guest = _guest_with(conn)
    dvd = guest.devices.disk[1]
    dvd.set_source_path("/dev/sr9")
    assert dvd.is_cdrom()
    assert guest_storage_problems(guest, False) == [ISO_DEVICE_TEXT % "/dev/sr9"]

    # An empty DVD drive is no problem
    dvd.set_source_path(None)
    assert dvd.type == "file"
    assert not guest_storage_problems(guest, False)

    def text(**attributes):
        guest = Guest(conn)
        disk = DeviceDisk(conn)
        disk.target = "vda"
        for name, value in attributes.items():
            setattr(disk, name, value)
        guest.devices.add_child(disk)
        problems = guest_storage_problems(guest, False)
        assert len(problems) == 1
        assert guest_storage_problems(guest, True) == problems
        return problems[0]

    kind_text = (
        "The storage '%s' has the type %s. blueVM uses disk image files, ISO image files and file "
        "volumes only."
    )
    assert text(type="volume") == kind_text % ("vda", "volume")
    assert text(type="block") == DISK_DEVICE_TEXT % "block"
    # What build_guest() makes of an ISO on a web server
    url = "https://example.com/win11.iso"
    options = _install_options(conn)
    options.install_iso = url
    guest = build_guest(conn, options)
    assert guest_storage_problems(guest, False) == [kind_text % (url, "network")]

    guest = _guest_with(conn)
    device = tmp_path / "nvme1n1"
    device.write_bytes(b"data")
    guest.devices.disk[0].set_source_path(str(device))
    assert not guest_storage_problems(guest, False)
    monkeypatch.setattr(stat, "S_ISBLK", stat.S_ISREG)
    assert guest_storage_problems(guest, False) == [DISK_DEVICE_TEXT % device]


##############
# Disk users #
##############


def test_bluevm_wizard_disk_users():
    """SAF-08: the VMs of an image, those that run, and overlays in the pools"""
    conn = wizard_conn()
    assert disk_users(conn, USED_DISK) == DiskUsers(["plain-vm"], [], False)
    assert disk_users(conn, BUSY_DISK) == DiskUsers(["busy-vm"], ["busy-vm"], False)
    assert disk_users(conn, SHARED_DISK) == DiskUsers(["clone-vm"], [], False)
    assert disk_users(conn, BASE_DISK) == DiskUsers([], [], True)
    assert disk_users(conn, EXISTING_DISK) == DiskUsers([], [], False)
    assert disk_users(conn, "file://" + USED_DISK).names == ["plain-vm"]
    assert disk_users(wizard_conn(VARIANT_REMOTE), BUSY_DISK).running == ["busy-vm"]


def test_bluevm_wizard_disk_users_vanished(monkeypatch):
    """A VM that is gone does not run; an unknown state is never "shut off" """
    conn = wizard_conn()
    monkeypatch.setattr(DeviceDisk, "path_in_use_by", staticmethod(lambda _conn, _path: ["gone"]))
    assert disk_users(conn, EXISTING_DISK) == DiskUsers(["gone"], [], False)

    def broken(_name):
        raise libvirt_error()

    monkeypatch.setattr(conn, "lookupByName", broken)
    with pytest.raises(libvirt.libvirtError):
        disk_users(conn, EXISTING_DISK)


def test_bluevm_wizard_disk_users_links(tmp_path, monkeypatch):
    """The image can be in a VM, or be a backing file, under the name of a link"""
    conn = wizard_conn()
    image = tmp_path / "image.qcow2"
    image.write_bytes(b"data")
    link = tmp_path / "link.qcow2"
    link.symlink_to(image)
    hardlink = tmp_path / "hardlink.qcow2"
    os.link(image, hardlink)

    guest = Guest(conn)
    guest.name = "busy-vm"
    disk = DeviceDisk(conn)
    disk.set_source_path(str(link))
    guest.devices.add_child(disk)
    # A VM that has the image twice is one user
    second = DeviceDisk(conn)
    second.set_source_path(str(hardlink))
    guest.devices.add_child(second)
    # An empty DVD drive has no path
    drive = DeviceDisk(conn)
    drive.device = "cdrom"
    guest.devices.add_child(drive)
    # As libvirt would list it: get_xml() of a disk that was only added can be empty
    guest = Guest(conn, parsexml=guest.get_xml())
    monkeypatch.setattr(conn, "fetch_all_domains", lambda: [guest])
    for path in (image, link, hardlink):
        assert disk_users(conn, str(path)) == DiskUsers(["busy-vm"], ["busy-vm"], False)
    other = tmp_path / "other.qcow2"
    other.write_bytes(b"data")
    assert disk_users(conn, str(other)) == DiskUsers([], [], False)

    # An overlay in a pool names the image as its backing file
    for path in (image, link):
        _overlay_on(monkeypatch, conn, path)
        assert disk_users(conn, str(image)) == DiskUsers(["busy-vm"], ["busy-vm"], True)
        assert disk_users(conn, str(other)) == DiskUsers([], [], False)
    # Also when no VM leads to the other name
    monkeypatch.setattr(conn, "fetch_all_domains", lambda: [])
    for chosen, named in ((image, link), (link, image)):
        _overlay_on(monkeypatch, conn, named)
        assert disk_users(conn, str(chosen)) == DiskUsers([], [], True)


def test_bluevm_wizard_disk_users_several_links(tmp_path, monkeypatch):
    """SAF-08: two VMs name the image, each through a link of its own"""
    session = _Session()
    image = tmp_path / "image.qcow2"
    image.write_bytes(b"data")
    guests = []
    for number, name in enumerate(("plain-vm", "busy-vm")):
        link = tmp_path / ("link%d" % number)
        link.symlink_to(image)
        guests.append(_listed_vm(session.conn, name, _disk_xml(link)))
    monkeypatch.setattr(session.conn, "fetch_all_domains", lambda: guests)
    users = disk_users(session.conn, str(image))
    assert users == DiskUsers(["plain-vm", "busy-vm"], ["busy-vm"], False)

    # The tick covers plain-vm, but never the running VM
    preview = session.preview(session.existing(str(image), disk_shared_ack=True))
    assert not preview.can_create
    assert _errors(preview.problems) == [
        "The VM 'busy-vm' is running and uses %s. Writing Windows onto that disk would corrupt "
        "it. Shut the VM down or choose another disk." % image
    ]


def _disk_xml(path, inside="", after=""):
    return (
        "<disk type='file' device='disk'><source file='%s'>%s</source>%s<target dev='vda'/></disk>"
        % (path, inside, after)
    )


def test_bluevm_wizard_disk_users_remote_links(tmp_path, monkeypatch):
    """The links of this computer say nothing about the paths of a remote host"""
    conn = wizard_conn(VARIANT_REMOTE)
    image = tmp_path / "image.qcow2"
    image.write_bytes(b"data")
    link = tmp_path / "link.qcow2"
    link.symlink_to(image)
    _only_vm(monkeypatch, conn, _disk_xml(link))
    _overlay_on(monkeypatch, conn, link)
    assert disk_users(conn, str(link)) == DiskUsers(["busy-vm"], ["busy-vm"], True)
    assert disk_users(conn, str(image)) == DiskUsers([], [], False)


@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
@pytest.mark.parametrize("name", [IMAGES + "/existing.qcow2", "/" + EXISTING_DISK])
def test_bluevm_wizard_disk_users_slashes(monkeypatch, variant, name):
    """SAF-08: a VM or an overlay can name the image with extra slashes in the path"""
    conn = wizard_conn(variant)
    _only_vm(monkeypatch, conn, _disk_xml(name))
    assert disk_users(conn, EXISTING_DISK) == DiskUsers(["busy-vm"], ["busy-vm"], False)
    _only_vm(monkeypatch, conn)
    assert disk_users(conn, EXISTING_DISK) == DiskUsers([], [], False)
    _overlay_on(monkeypatch, conn, name)
    assert disk_users(conn, EXISTING_DISK) == DiskUsers([], [], True)


@pytest.mark.parametrize("tag", ["kernel", "initrd", "dtb"])
def test_bluevm_wizard_disk_users_boot_files(tmp_path, monkeypatch, tag):
    """A VM can also boot from the file, under any of its names"""
    conn = wizard_conn()
    image = tmp_path / "image"
    image.write_bytes(b"data")
    link = tmp_path / "link"
    link.symlink_to(image)
    for chosen, named in ((image, image), (image, link), (link, image)):
        _only_vm(monkeypatch, conn, boot="<%s>%s</%s>" % (tag, named, tag))
        assert disk_users(conn, str(chosen)) == DiskUsers(["busy-vm"], ["busy-vm"], False)


_BACKING = "<backingStore type='file'><format type='qcow2'/><source file='%s'/>%s</backingStore>"
_BACKING_VOLUME = (
    "<backingStore type='volume'><format type='qcow2'/><source pool='%s' volume='%s'/>"
    "</backingStore>"
)
_TOP = "/outside/top.qcow2"


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize(
    "disk",
    [
        _disk_xml(_TOP, after=_BACKING % (EXISTING_DISK, "<backingStore/>")),
        _disk_xml(_TOP, after=_BACKING % ("/outside/a", _BACKING % (EXISTING_DISK, ""))),
        # The data file of a qcow2 image, and the target of a running copy
        _disk_xml(_TOP, "<dataStore type='file'><source file='%s'/></dataStore>" % EXISTING_DISK),
        _disk_xml(_TOP, after="<mirror type='file'><source file='%s'/></mirror>" % EXISTING_DISK),
        # libvirt keeps the pool and the volume when the XML names them
        _disk_xml(_TOP, after=_BACKING_VOLUME % ("default", "existing.qcow2")),
        _disk_xml(
            _TOP, after=_BACKING % ("/outside/a", _BACKING_VOLUME % ("default", "existing.qcow2"))
        ),
    ],
)
def test_bluevm_wizard_disk_users_running_chain(monkeypatch, disk):
    """
    SAF-08: an overlay outside the pools is not listed, but the XML of a
    running VM names the files behind its disks
    """
    session = _Session()
    _only_vm(monkeypatch, session.conn, disk)
    # Not as a user: shutting that VM down would only hide the file, not free it
    assert disk_users(session.conn, EXISTING_DISK) == DiskUsers([], [], True)
    assert disk_users(session.conn, SHARED_DISK) == DiskUsers([], [], False)
    preview = session.preview(session.existing(disk_shared_ack=True))
    assert _errors(preview.problems) == [
        "%s is the backing file of another disk image. Windows Setup would corrupt every image "
        "built on it." % EXISTING_DISK
    ]


def test_bluevm_wizard_disk_users_backing_volume(monkeypatch):
    """Only the pool and the volume together name a file behind a disk"""
    conn = wizard_conn()
    for pool, volume in (("default", "old.qcow2"), ("offline", "existing.qcow2"), ("gone", "x")):
        _only_vm(monkeypatch, conn, _disk_xml(_TOP, after=_BACKING_VOLUME % (pool, volume)))
        assert disk_users(conn, EXISTING_DISK) == DiskUsers([], [], False)
    # The pool need not be active
    _only_vm(monkeypatch, conn, _disk_xml(_TOP, after=_BACKING_VOLUME % ("offline", "old.qcow2")))
    assert not conn.storagePoolLookupByName("offline").isActive()
    assert disk_users(conn, "/bluevm-offline/old.qcow2") == DiskUsers([], [], True)


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_wizard_disk_users_foreign_metadata(monkeypatch, variant):
    """
    The etree backend writes xmlns="unraid" as invalid XML. A VM with that
    metadata of another program must not stop the media page or Create, and
    the search still sees its disks
    """
    session = _Session(variant=variant)
    template = "<metadata><vmtemplate xmlns='unraid' name='Windows 11' icon='w.png'/></metadata>"
    disk = _disk_xml(USED_DISK, after=_BACKING % (SHARED_DISK, ""))
    _only_vm(monkeypatch, session.conn, disk, extra=template)
    [guest] = session.conn.fetch_all_domains()
    assert "unraid" in guest.get_xml()
    assert disk_users(session.conn, USED_DISK) == DiskUsers(["busy-vm"], ["busy-vm"], False)
    assert disk_users(session.conn, SHARED_DISK) == DiskUsers([], [], True)
    for choices in (session.existing(), session.choices()):
        assert not _errors(session.check(PAGE_MEDIA, choices))
    assert _create(session, session.preview(session.choices())).volume.name == NEW_VOLUME


_OFFLINE_NAMES = [
    "/bluevm-offline/old.qcow2",
    "/bluevm-offline//old.qcow2",
    "//bluevm-offline/old.qcow2",
]


@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
@pytest.mark.parametrize(
    ("pool", "found"),
    [("default", [IMAGES + "old.qcow2"]), ("offline", _OFFLINE_NAMES), ("gone", [])],
)
def test_bluevm_wizard_disk_users_volume_disk(monkeypatch, variant, pool, found):
    """
    VMs can name their disk by pool and volume. That disk has no path while
    the volume is missing or the pool is stopped
    """
    conn = wizard_conn(variant)
    disk = (
        "<disk type='volume' device='disk'><source pool='%s' volume='old.qcow2'/>"
        "<target dev='vda'/></disk>" % pool
    )
    guests = [_listed_vm(conn, name, disk) for name in ("plain-vm", "busy-vm")]
    monkeypatch.setattr(conn, "fetch_all_domains", lambda: guests)
    assert guests[0].devices.disk[0].get_source_path() is None
    for path in [IMAGES + "old.qcow2", IMAGES + "other.qcow2"] + _OFFLINE_NAMES:
        users = ["plain-vm", "busy-vm"] if path in found else []
        assert disk_users(conn, path) == DiskUsers(users, users[1:], False)


_QEMU_ARG = (
    "<qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
    "<qemu:arg value='-drive'/><qemu:arg %s/></qemu:commandline>"
)


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_wizard_disk_users_command_line(monkeypatch, variant):
    """
    W1B-5: a VM can also have the image in an argument for QEMU, which is no
    disk for libvirt. Only the text is searched: a needless warning does less
    harm than an erased disk
    """
    conn = wizard_conn(variant)

    def users(arg, disk=""):
        _only_vm(monkeypatch, conn, disk, extra=_QEMU_ARG % arg)
        return disk_users(conn, EXISTING_DISK)

    for value in (
        EXISTING_DISK,
        "file=%s,if=none,id=drive0" % EXISTING_DISK,
        '{"driver": "file", "filename": "%s"}' % EXISTING_DISK,
        "/" + EXISTING_DISK,
        EXISTING_DISK + ".bak",
    ):
        assert users("value='%s'" % value) == DiskUsers(["busy-vm"], ["busy-vm"], False), value
    for arg in ("", "value=''", "value='file=%s'" % SHARED_DISK, "value='existing.qcow2'"):
        assert users(arg) == DiskUsers([], [], False), arg

    # Another spelling is known only when a disk has it too
    slashes = IMAGES + "/existing.qcow2"
    arg = "value='file=%s'" % slashes
    assert users(arg) == DiskUsers([], [], False)
    disk = _disk_xml(_TOP, after=_BACKING % (slashes, ""))
    assert users(arg, disk) == DiskUsers(["busy-vm"], ["busy-vm"], True)


##############
# Media page #
##############


def test_bluevm_wizard_page_media_reference():
    """The reference choices have one warning, about the default pool"""
    session = _Session()
    [problem] = session.check(PAGE_MEDIA, session.choices())
    assert (problem.page, problem.field, problem.severity, problem.message) == (
        PAGE_MEDIA,
        "pool_name",
        SEVERITY_WARNING,
        DEFAULT_POOL_TEXT,
    )
    assert session.check(PAGE_MEDIA, session.choices(pool_name="isos")) == []


def test_bluevm_wizard_page_media_isos(tmp_path):
    session = _Session()
    choices = session.choices(install_iso=None, virtio_win_iso=str(tmp_path), pool_name="isos")
    problems = session.check(PAGE_MEDIA, choices)
    assert _errors(problems) == [
        "Choose the Windows 11 ISO.",
        "'%s' is not a regular file, so it cannot be an ISO image." % tmp_path,
    ]
    assert [problem.field for problem in problems] == ["install_iso", "virtio_win_iso"]

    remote = _Session(variant=VARIANT_REMOTE)
    choices = remote.choices(install_iso=str(tmp_path / "x.iso"), pool_name="isos")
    assert _errors(remote.check(PAGE_MEDIA, choices)) == [REMOTE_PATH_TEXT % (tmp_path / "x.iso")]


def test_bluevm_wizard_page_media_swapped_isos(tmp_path):
    """
    Both ISO files in each other's field: an error that says so. A driver
    ISO that somebody made is only a warning, also on the summary.
    """
    session = _Session()
    windows = _make_iso(tmp_path / "windows.iso")
    virtio_win = _make_iso(tmp_path / "virtio-win.iso", "virtio-win-0.1.302")
    own = _make_iso(tmp_path / "own.iso", "MY_DRIVERS")

    def check(install_iso, virtio_win_iso):
        choices = session.choices(
            install_iso=install_iso, virtio_win_iso=virtio_win_iso, pool_name="isos"
        )
        preview = session.preview(choices)
        problems = session.check(PAGE_MEDIA, choices)
        assert _errors(preview.problems) == _errors(problems)
        assert set(_warnings(problems)) <= set(preview.warnings)
        return _errors(problems, "install_iso"), _warnings(problems, "virtio_win_iso")

    assert check(windows, virtio_win) == ([], [])
    assert check(virtio_win, windows) == (
        [DRIVERS_AS_WINDOWS_TEXT % virtio_win],
        [WINDOWS_AS_DRIVERS_TEXT % windows],
    )
    assert check(windows, own) == ([], [OTHER_DRIVERS_TEXT % own])


def test_bluevm_wizard_page_media_same_file(tmp_path):
    """The three images must be different files, under any name"""
    session = _Session()
    image = tmp_path / "win.iso"
    _make_iso(image)
    (tmp_path / "link.iso").symlink_to(image)
    (tmp_path / "sub").mkdir()

    def twice(**overrides):
        problems = session.check(PAGE_MEDIA, session.choices(pool_name="isos", **overrides))
        errors = [problem for problem in problems if problem.severity == SEVERITY_ERROR]
        for problem in errors:
            assert "is chosen twice. The Windows ISO, the virtio-win" in problem.message
        return [problem.field for problem in errors]

    assert twice(install_iso=str(image)) == []
    assert twice(virtio_win_iso=WINDOWS_ISO) == ["virtio_win_iso"]
    for other in (str(image), "%s/sub/../win.iso" % tmp_path, str(tmp_path / "link.iso")):
        assert twice(install_iso=str(image), virtio_win_iso=other) == ["virtio_win_iso"]
    # Two names of a file that does not exist are one file too
    (tmp_path / "sub-link").symlink_to(tmp_path / "sub")
    problems = session.check(
        PAGE_MEDIA,
        session.choices(
            install_iso="%s/sub/missing.iso" % tmp_path,
            virtio_win_iso="%s/sub-link/missing.iso" % tmp_path,
        ),
    )
    assert "is chosen twice" in _errors(problems, "virtio_win_iso")[1]
    # A path from a new disk does not count: disk_path belongs to the other mode
    assert twice(install_iso=str(image), disk_path=str(image)) == []

    choices = session.existing(str(tmp_path / "link.iso"), install_iso=str(image))
    problems = session.check(PAGE_MEDIA, choices)
    assert _errors(problems, "disk_path") == [
        "'%s' is chosen twice. The Windows ISO, the virtio-win ISO and the disk must be different "
        "files." % (tmp_path / "link.iso")
    ]
    assert len(_errors(problems)) == 1


def test_bluevm_wizard_page_media_same_file_remote():
    """On a remote connection the names are compared, not the files of this computer"""
    session = _Session(variant=VARIANT_REMOTE)
    choices = session.choices(
        install_iso="/bluevm-images/../bluevm-images/x.iso", virtio_win_iso="/bluevm-images/x.iso"
    )
    messages = _errors(session.check(PAGE_MEDIA, choices), "virtio_win_iso")
    assert len(messages) == 2
    assert messages[1].startswith("'/bluevm-images/x.iso' is chosen twice.")


def _new_disk_errors(session, field, **overrides):
    problems = session.check(PAGE_MEDIA, session.choices(**overrides))
    assert {problem.field for problem in problems if problem.severity == SEVERITY_ERROR} <= {field}
    return _errors(problems, field)


def test_bluevm_wizard_page_media_pool():
    """SAF-24: the pool must be the one that the user chose, active and of a file type"""
    session = _Session()
    for name in (None, ""):
        assert _new_disk_errors(session, "pool_name", pool_name=name) == [
            "Choose a storage pool for the new disk."
        ]
    gone = "The storage pool '%s' is not active or does not exist any more. Choose another pool."
    changed = (
        "The storage pool '%s' is not the one you chose: its UUID changed. Choose the pool again."
    )
    assert _new_disk_errors(session, "pool_name", pool_name="offline") == [gone % "offline"]
    assert _new_disk_errors(session, "pool_name", pool_name="blockpool") == [
        "blueVM cannot create a qcow2 volume in the storage pool 'blockpool' of type logical. "
        "Choose a pool of type dir, fs or netfs."
    ]
    other = "b1e0b000-0000-4000-8000-0000000000ff"
    for uuid in (other, None):
        assert _new_disk_errors(session, "pool_name", pool_uuid=uuid) == [changed % "default"]
    # The error comes alone: nothing else about the disk can be checked
    assert len(session.check(PAGE_MEDIA, session.choices(pool_uuid=other, disk_gib=1))) == 1


def test_bluevm_wizard_page_media_pool_changed_since():
    """The facts are older than the check: the live pool counts too"""
    session = _Session()
    small = session.pool("small")
    xml = small.XMLDesc(0)
    gone = [
        "The storage pool 'small' is not active or does not exist any more. Choose another pool."
    ]
    small.destroy()
    assert _new_disk_errors(session, "pool_name", pool_name="small") == gone
    small.undefine()
    assert _new_disk_errors(session, "pool_name", pool_name="small") == gone
    other = session.conn.storagePoolDefineXML(xml.replace("000000000002", "0000000000aa"), 0)
    other.create(0)
    assert other.UUIDString() != session.facts.pool("small").uuid
    assert _new_disk_errors(session, "pool_name", pool_name="small") == [
        "The storage pool 'small' is not the one you chose: its UUID changed. Choose the pool "
        "again."
    ]


def _move_isos(session):
    """Give the pool "isos" the folder /bluevm-moved. Its UUID stays"""
    pool = session.pool("isos")
    xml = pool.XMLDesc(0)
    pool.destroy()
    pool.undefine()
    moved = session.conn.storagePoolDefineXML(xml.replace("/bluevm-isos", "/bluevm-moved"), 0)
    moved.create(0)
    assert moved.UUIDString() == session.facts.pool("isos").uuid
    assert session.facts.pool("isos").target_path == "/bluevm-isos"


def test_bluevm_wizard_page_media_pool_moved(monkeypatch):
    """W2R-4: the pool got another folder since the facts, so the new disk has another path"""
    session = _Session()
    _move_isos(session)
    choices = session.choices(pool_name="isos")
    # The users of the new path count, not those of the old one
    _only_vm(monkeypatch, session.conn, _disk_xml("/bluevm-moved/" + NEW_VOLUME))
    [message] = _errors(session.check(PAGE_MEDIA, choices))
    assert message.startswith("The VM 'busy-vm' already uses /bluevm-moved/" + NEW_VOLUME)
    _only_vm(monkeypatch, session.conn, _disk_xml("/bluevm-isos/" + NEW_VOLUME))
    assert not _errors(session.check(PAGE_MEDIA, choices))
    preview = session.preview(choices)
    assert preview.new_volume.path == "/bluevm-moved/" + NEW_VOLUME
    assert _create(session, preview).volume.path == preview.new_volume.path


def test_bluevm_wizard_page_media_volume_name():
    session = _Session()
    taken = "The storage pool 'default' already has a volume '%s'. Choose another name."
    assert _new_disk_errors(session, "volume_name", volume_name="new.qcow2") == []
    assert _new_disk_errors(session, "volume_name", volume_name="existing.qcow2") == [
        taken % "existing.qcow2"
    ]
    invalid = [
        "The name of the disk volume is not valid. Use only letters, digits, dots, hyphens and "
        "underscores."
    ]
    for name in ("", "a/b.qcow2", "../x.qcow2", "a b.qcow2", "x\n"):
        assert _new_disk_errors(session, "volume_name", volume_name=name) == invalid
    # Without a name, blueVM's suggestion counts: it is free, but as good as the VM's name
    assert _new_disk_errors(session, "volume_name", name="existing") == []
    assert _new_disk_errors(session, "volume_name", name="../x") == invalid


_PATH_USED = (
    "The VM 'plain-vm' already uses /bluevm-images/used.qcow2, so both VMs would have the same "
    "disk. Choose another name for the new VM or its disk volume, or remove that disk from the VM "
    "'plain-vm' first."
)


@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
def test_bluevm_wizard_page_media_path_used(monkeypatch, variant):
    """A VM can still name a volume that was deleted: it must not get the new disk"""
    session = _Session(variant=variant)
    session.conn.storageVolLookupByPath(USED_DISK).delete(0)
    acks = {"disk_growth_ack": True, "disk_shared_ack": True}
    for overrides in ({"volume_name": "used.qcow2"}, {"name": "used"}, {"name": "used", **acks}):
        assert _new_disk_errors(session, "volume_name", **overrides) == [_PATH_USED]
        preview = session.preview(session.choices(**overrides))
        assert [(problem.field, problem.message) for problem in preview.problems] == [
            ("volume_name", _PATH_USED)
        ]
        assert preview.new_volume.path == USED_DISK
    assert _new_disk_errors(session, "volume_name") == []

    # An overlay can still name it too
    with monkeypatch.context() as patch:
        users = DiskUsers(["one", "two"], ["two"], True)
        patch.setattr(wizard, "disk_users", lambda _conn, _path: users)
        assert _new_disk_errors(session, "volume_name") == [
            "The VMs 'one', 'two' already use %(path)s, so all these VMs would have the same disk. "
            "Choose another name for the new VM or its disk volume, or remove that disk from the "
            "VMs 'one', 'two' first." % {"path": NEW_DISK},
            "%s is the backing file of another disk image, which would then be built on the new "
            "disk. Choose another name for the new VM or its disk volume." % NEW_DISK,
        ]

    # Without an answer of libvirt the path is not free
    monkeypatch.setattr(session.conn, "fetch_all_domains", _fail(libvirt_error()))
    with pytest.raises(libvirt.libvirtError):
        session.check(PAGE_MEDIA, session.choices())


def test_bluevm_wizard_page_media_size():
    session = _Session()
    for size in (0, -1, 12.5, True, "80"):
        assert _new_disk_errors(session, "disk_gib", pool_name="isos", disk_gib=size) == [
            "The disk size must be a whole number of GiB, at least 1."
        ]
    small = "Windows 11 needs a disk of at least 64 GiB. Windows Setup may refuse a disk of %d GiB."
    for size, expected in ((1, [small % 1]), (63, [small % 63]), (64, []), (80, [])):
        problems = session.check(PAGE_MEDIA, session.choices(pool_name="isos", disk_gib=size))
        assert _warnings(problems, "disk_gib") == expected
        assert not _errors(problems)


def test_bluevm_wizard_page_media_growth():
    """SAF-05: a disk that can fill the host's storage needs the tick"""
    session = _Session()
    numbers = (
        "The pool 'small' has 50 GiB free. A disk of %d GiB can grow until less than 20 GiB is "
        "left for the host, and then the host system and the VM stop working properly."
    )
    advice = (
        " Choose at most 30 GiB, or tick 'I understand that this disk can grow until it fills this "
        "computer's storage'."
    )

    def check(**overrides):
        problems = session.check(PAGE_MEDIA, session.choices(pool_name="small", **overrides))
        assert {problem.field for problem in problems} <= {"disk_gib"}
        return problems

    # The suggestion of a small pool is above its room too
    for overrides in ({"disk_gib": 64}, {}):
        problems = check(**overrides)
        assert _errors(problems) == [numbers % 64 + advice]
        assert not _warnings(problems)
        problems = check(disk_growth_ack=True, **overrides)
        assert _warnings(problems) == [numbers % 64]
        assert not _errors(problems)
    assert _errors(check(disk_gib=31)) == [numbers % 31 + advice]
    assert not _errors(check(disk_gib=30))
    # A larger room needs no tick, and the tick changes nothing there
    for ack in (False, True):
        choices = session.choices(pool_name="isos", disk_gib=80, disk_growth_ack=ack)
        assert session.check(PAGE_MEDIA, choices) == []


def test_bluevm_wizard_page_media_no_room(monkeypatch):
    """A pool with less than the reserve: there is no size to advise"""
    session = _Session()
    _set_free(monkeypatch, "isos", 21 * GIB)
    [message] = _errors(session.check(PAGE_MEDIA, session.choices(pool_name="isos")))
    assert " Choose at most 1 GiB, or tick " in message
    for free in (20 * GIB, 5 * GIB, 0):
        _set_free(monkeypatch, "isos", free)
        [message] = _errors(session.check(PAGE_MEDIA, session.choices(pool_name="isos")))
        assert message.startswith("The pool 'isos' has %s free" % format_size(free))
        assert message.endswith(
            " Choose a pool with more free space, or tick 'I understand that this disk can grow "
            "until it fills this computer's storage'."
        )


def test_bluevm_wizard_page_media_pool_shrunk(monkeypatch):
    """SAF-05: the page counts the free space of now, as Create does, not that of the facts"""
    session = _Session()
    suggested = session.choices(disk_gib=suggest_disk_gib(session.facts.pool("default")))
    automatic = session.choices()
    for choices in (suggested, automatic):
        volume = session.preview(choices).new_volume
        assert (volume.gib, volume.available) == (80, 100 * GIB)

    _set_free(monkeypatch, "default", 100 * GIB - 1)
    [message] = _errors(session.check(PAGE_MEDIA, suggested))
    assert message.startswith("The pool 'default' has 99.9 GiB free")
    assert " Choose at most 79 GiB, or tick " in message
    assert _errors(session.preview(suggested).problems, "disk_gib") == [message]
    # The suggested size follows, and what the page takes, Create takes
    preview = session.preview(automatic)
    assert (preview.new_volume.gib, preview.new_volume.available) == (79, 100 * GIB - 1)
    assert _create(session, preview).volume.name == NEW_VOLUME


def test_bluevm_wizard_page_media_existing():
    """An existing image always gets the warning that Setup can erase it"""
    session = _Session()
    for ack in (False, True):
        problems = session.check(PAGE_MEDIA, session.existing(disk_shared_ack=ack))
        assert [(problem.field, problem.severity, problem.message) for problem in problems] == [
            ("disk_path", SEVERITY_WARNING, ERASE_TEXT % EXISTING_DISK)
        ]
    assert _errors(session.check(PAGE_MEDIA, session.existing(None))) == [
        "Choose the disk image file for the VM."
    ]
    # The pool of a new disk does not matter here
    choices = dataclasses.replace(session.existing(), pool_name="nope", disk_gib=0)
    assert not _errors(session.check(PAGE_MEDIA, choices))


def test_bluevm_wizard_page_media_shared():
    """SAF-08: a disk of another VM needs the tick, and names the VM"""
    session = _Session()
    problems = session.check(PAGE_MEDIA, session.existing(USED_DISK))
    assert _errors(problems) == [SHARED_TEXT + " Tick 'Use this disk anyway' only if you are sure."]
    assert _warnings(problems) == [ERASE_TEXT % USED_DISK]
    problems = session.check(PAGE_MEDIA, session.existing(USED_DISK, disk_shared_ack=True))
    assert not _errors(problems)
    assert _warnings(problems) == [ERASE_TEXT % USED_DISK, SHARED_TEXT]


@pytest.mark.parametrize("disk_path", [None, EXISTING_DISK])
def test_bluevm_wizard_disk_users_cheap_lists(monkeypatch, disk_path):
    """
    The media page and the preview search the lists that the connection
    already has. Only Create and Start Over read every pool and VM again
    """
    session = _Session()
    asked = []

    def search(conn, path, **kwargs):
        asked.append((path, kwargs))
        return disk_users(conn, path, **kwargs)

    monkeypatch.setattr(wizard, "disk_users", search)
    choices = session.existing(disk_path) if disk_path else session.choices()
    assert not _errors(session.check(PAGE_MEDIA, choices))
    assert asked == [(disk_path or NEW_DISK, {})]
    asked.clear()
    assert not _errors(session.preview(choices).problems)
    assert asked
    assert all(call == (disk_path or NEW_DISK, {}) for call in asked)


def test_bluevm_wizard_page_media_running():
    """SAF-08: no tick allows the disk of a running VM"""
    session = _Session()
    expected = (
        "The VM 'busy-vm' is running and uses %s. Writing Windows onto that disk would corrupt it. "
        "Shut the VM down or choose another disk." % BUSY_DISK
    )
    for ack in (False, True):
        problems = session.check(PAGE_MEDIA, session.existing(BUSY_DISK, disk_shared_ack=ack))
        assert _errors(problems) == [expected]


def test_bluevm_wizard_page_media_backing_file():
    """SAF-08: no tick allows the backing file of another image"""
    session = _Session()
    for ack in (False, True):
        problems = session.check(PAGE_MEDIA, session.existing(BASE_DISK, disk_shared_ack=ack))
        assert _errors(problems) == [
            "%s is the backing file of another disk image. Windows Setup would corrupt every image "
            "built on it." % BASE_DISK
        ]


@pytest.mark.parametrize("spelling", [IMAGES + "/%s", IMAGES + "%s/"])
@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("busy.qcow2", "The VM 'busy-vm' is running and uses %s."),
        ("used.qcow2", "The VM 'plain-vm' also uses %s."),
        ("base.qcow2", "%s is the backing file of another disk image."),
    ],
)
def test_bluevm_wizard_remote_disk_slashes(monkeypatch, spelling, name, text):
    """
    SAF-08: libvirt ignores extra slashes in the path of a volume, so they
    must not hide who uses it, neither from the page nor from Create
    """
    session = _Session(variant=VARIANT_REMOTE)
    lookup = session.conn.storageVolLookupByPath
    # The test driver takes only the exact path
    monkeypatch.setattr(
        session.conn, "storageVolLookupByPath", lambda path: lookup(os.path.normpath(path))
    )
    path = spelling % name
    [message] = _errors(session.preview(session.existing(path)).problems)
    assert message.startswith(text % path)

    with monkeypatch.context() as patch:
        patch.setattr(wizard, "disk_users", lambda _conn, _path: DiskUsers([], [], False))
        preview = session.preview(session.existing(path))
    assert preview.can_create
    before = state_snapshot(session.conn)
    assert _create_error(session, preview).details == message
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_page_media_several_users(monkeypatch):
    """Each problem of the image is one error, and the texts name every VM"""
    session = _Session()
    users = DiskUsers(["one", "two", "three", "four"], ["two", "four"], True)
    monkeypatch.setattr(wizard, "disk_users", lambda _conn, _path: users)
    running, backing, shared = _errors(session.check(PAGE_MEDIA, session.existing()))
    assert running == (
        "The VMs 'two', 'four' are running and use %s. Writing Windows onto that disk would "
        "corrupt it. Shut the VMs down or choose another disk." % EXISTING_DISK
    )
    assert backing.startswith("%s is the backing file" % EXISTING_DISK)
    assert shared == (
        "The VMs 'one', 'three' also use %s. Windows Setup can erase that disk, and then these VMs "
        "lose their data. Tick 'Use this disk anyway' only if you are sure." % EXISTING_DISK
    )
    problems = session.check(PAGE_MEDIA, session.existing(disk_shared_ack=True))
    assert _errors(problems) == [running, backing]
    # The warning about data loss names every VM, running ones too
    assert "The VMs 'one', 'two', 'three', 'four' also use" in _warnings(problems)[1]


def test_bluevm_wizard_page_media_existing_block():
    """SAF-01: the page refuses a logical volume, with every tick set"""
    session = _Session()
    choices = session.existing(BLOCK_VOLUME, disk_shared_ack=True, disk_growth_ack=True)
    assert _errors(session.check(PAGE_MEDIA, choices), "disk_path") == [
        VOLUME_KIND_TEXT % (BLOCK_VOLUME, "block device")
    ]


def test_bluevm_wizard_page_media_unknown_mode():
    session = _Session()
    with pytest.raises(ValueError, match="Unknown disk mode"):
        session.check(PAGE_MEDIA, session.choices(disk_mode="other"))


############
# GPU page #
############

_HANDOFF = (
    "Before the VM can start, the card must be bound to vfio-pci when the computer boots, so that "
    "the host desktop never uses it. To set this up, run 'sudo bluevm-host setup-vfio' in a "
    "terminal on the host, then restart the host. The blueVM guide explains the step in 'Prepare "
    "the GPU for the VM'. The VM can be created without it, but it cannot start."
)


def test_bluevm_wizard_page_gpu_choice():
    session = _Session()
    [problem] = session.check(PAGE_GPU, session.choices(gpu_address=None))
    assert (problem.page, problem.field, problem.severity, problem.message) == (
        PAGE_GPU,
        "gpu_address",
        SEVERITY_ERROR,
        "Choose the NVIDIA GPU for the VM.",
    )
    # Not a GPU of the host, or not its display function
    for address in (PCIAddress(0, 9, 0, 0), GPU_AUDIO):
        assert _errors(session.check(PAGE_GPU, session.choices(gpu_address=address))) == [
            "The host has no NVIDIA GPU at %s. Check the host again." % str(address)
        ]
    problems = session.check(PAGE_GPU, session.choices(gpu_address=GPU_2))
    assert _errors(problems) == [
        "GA104 [GeForce RTX 3070 Ti] at 0000:04:00.0 is not ready for passthrough: %s"
        % session.facts.gpu(GPU_2).not_ready_reason
    ]
    assert not _warnings(problems)


@pytest.mark.parametrize("size", LG_RESOLUTIONS)
def test_bluevm_wizard_page_gpu_resolution(size):
    session = _Session()
    width, height = size
    choices = session.choices(lg_width=width, lg_height=height)
    assert not _errors(session.check(PAGE_GPU, choices))
    for other in ((width, height + 1), (height, width)):
        choices = session.choices(lg_width=other[0], lg_height=other[1])
        assert _errors(session.check(PAGE_GPU, choices), "lg_width") == [
            "blueVM does not offer the Looking Glass resolution %dx%d." % other
        ]
        # Without Looking Glass the resolution does not matter
        choices.looking_glass = False
        assert not _errors(session.check(PAGE_GPU, choices))


def test_bluevm_wizard_page_gpu_drivers(tmp_path):
    """Section 3.9: the page names each function that is not on vfio-pci. It never blocks"""

    def warnings(driver, audio_driver):
        session = _Session(_host(tmp_path, driver, audio_driver))
        problems = session.check(PAGE_GPU, session.choices())
        assert not _errors(problems)
        assert _warnings(problems, "gpu_address") == _warnings(problems)
        return _warnings(problems)

    assert warnings("vfio-pci", "vfio-pci") == []
    assert warnings("nouveau", "snd_hda_intel") == [
        "The host driver nouveau uses 0000:01:00.0. The host driver snd_hda_intel uses "
        "0000:01:00.1. " + _HANDOFF
    ]
    assert warnings("vfio-pci", "snd_hda_intel") == [
        "The host driver snd_hda_intel uses 0000:01:00.1. " + _HANDOFF
    ]
    assert warnings(None, "vfio-pci") == [
        "No host driver uses 0000:01:00.0, but it is not bound to vfio-pci. " + _HANDOFF
    ]


def test_bluevm_wizard_page_gpu_unknown_drivers():
    session = _Session(variant=VARIANT_REMOTE)
    assert _warnings(session.check(PAGE_GPU, session.choices())) == [
        "blueVM cannot see which host driver uses 0000:01:00.0. blueVM cannot see which host "
        "driver uses 0000:01:00.1. " + _HANDOFF
    ]


def test_bluevm_wizard_page_gpu_handoff_advice(tmp_path):
    """Section 3.9: the advice of a Host Check result about the card replaces the guide's text"""
    session = _Session(_host(tmp_path))
    session.results = _results(
        _result("gpu-binding:0000:04:00.0", STATUS_ERROR, advice="Other card."),
        _result("gpu-binding:0000:01:00.0", STATUS_ERROR, advice="Run the synthetic setup."),
    )
    [text] = _warnings(session.check(PAGE_GPU, session.choices()))
    assert text.endswith(
        "uses 0000:01:00.1. The Host Check shows how to change that: Run the synthetic setup."
    )
    assert _HANDOFF not in text


def test_bluevm_wizard_page_unknown():
    session = _Session()
    with pytest.raises(ValueError, match="Unknown wizard page 'other'"):
        session.check("other", session.choices())


def test_bluevm_wizard_page_summary(monkeypatch):
    """The summary page has the problems and the warnings of a preview"""
    session = _Session()
    checker = _Checker()
    monkeypatch.setattr(DeviceDisk, "check_path_search", staticmethod(checker))
    problems = session.check(PAGE_SUMMARY, session.choices())
    assert not _errors(problems)
    preview = session.preview(session.choices())
    assert _warnings(problems) == preview.warnings
    assert {(problem.page, problem.field) for problem in problems} == {(PAGE_SUMMARY, None)}
    assert checker.paths == session.checker.paths

    # An error keeps the page that owns the choice
    problems = session.check(PAGE_SUMMARY, session.choices(gpu_address=None, install_iso=None))
    assert {problem.page for problem in problems if problem.severity == SEVERITY_ERROR} == {
        PAGE_MEDIA,
        PAGE_GPU,
    }


###############
# Path access #
###############

_HOME_DIRS = ["/home/user", "/home/user/isos"]
_FIRST_START_TEXT = (
    "QEMU runs as user qemu and may not search a folder above %s: the first start fails until QEMU "
    "can read %s."
)


def test_bluevm_wizard_find_access_problems():
    conn = wizard_conn()
    checker = _Checker({"/home/user/isos/a.iso": _HOME_DIRS, "/home/user/b.iso": _HOME_DIRS[:1]})
    paths = ["/home/user/isos/a.iso", None, "", WINDOWS_ISO, "/home/user/b.iso"]
    problems = find_access_problems(conn, paths, checker=checker)
    assert problems == [
        AccessProblem("/home/user/isos/a.iso", "qemu", _HOME_DIRS),
        AccessProblem("/home/user/b.iso", "qemu", ["/home/user"]),
    ]
    assert checker.paths == ["/home/user/isos/a.iso", WINDOWS_ISO, "/home/user/b.iso"]
    # T-09: the checker is keyword-only
    with pytest.raises(TypeError):
        find_access_problems(conn, paths, checker)  # pylint: disable=too-many-function-args


def test_bluevm_wizard_find_access_problems_remote():
    """The folders of this computer say nothing about a remote host"""
    conn = wizard_conn(VARIANT_REMOTE)
    checker = _never("the checker")
    assert not find_access_problems(conn, [WINDOWS_ISO], checker=checker)


def test_bluevm_wizard_find_access_problems_default(monkeypatch):
    conn = wizard_conn()
    checker = _Checker({WINDOWS_ISO: ["/bluevm-images"]})
    monkeypatch.setattr(DeviceDisk, "check_path_search", staticmethod(checker))
    [problem] = find_access_problems(conn, [WINDOWS_ISO])
    assert problem.dirs == ["/bluevm-images"]


class _Fixer:
    """A folder fixer that records its calls and reports ``errors``"""

    def __init__(self, errors=None):
        self.errors = errors or {}
        self.calls = []

    def __call__(self, folders, user):
        self.calls.append((list(folders), user))
        return self.errors


def test_bluevm_wizard_fix_access():
    """T-10: one call with exactly the folders and the user of the problems"""
    problems = [
        AccessProblem("/home/user/isos/a.iso", "qemu", _HOME_DIRS),
        AccessProblem("/home/user/x/b.iso", "qemu", ["/home/user", "/home/user/x"]),
    ]
    fixer = _Fixer()
    result = fix_access(problems, fixer=fixer)
    folders = ["/home/user", "/home/user/isos", "/home/user/x"]
    assert fixer.calls == [(folders, "qemu")]
    assert result == AccessFixResult("qemu", folders, {}, [])
    # What create_vm() stores
    assert result.access_fixes == [provisioning.AccessFix(folder, "qemu") for folder in folders]

    # A folder that failed is not fixed, and its error is passed on
    fixer = _Fixer({"/home/user/isos": "chmod: synthetic failure"})
    result = fix_access(problems, fixer=fixer)
    assert result.fixed == ["/home/user", "/home/user/x"]
    assert result.errors == {"/home/user/isos": "chmod: synthetic failure"}
    # Upstream's fixer returns {} without an error; None is taken as that
    fixer.errors = None
    assert fix_access(problems, fixer=fixer).fixed == folders

    for args in ((problems, (), fixer), (problems, ())):
        with pytest.raises(TypeError):
            fix_access(*args)


def test_bluevm_wizard_fix_access_ignored():
    """W-D20: the pure function leaves out the folders that the user ignores"""
    problems = [
        AccessProblem("/home/user/isos/a.iso", "qemu", _HOME_DIRS),
        AccessProblem("/home/user/isos/b.iso", "qemu", _HOME_DIRS),
    ]
    fixer = _Fixer()
    result = fix_access(problems, ignored_dirs=["/home/user", "/other"], fixer=fixer)
    assert fixer.calls == [(["/home/user/isos"], "qemu")]
    assert result == AccessFixResult("qemu", ["/home/user/isos"], {}, ["/home/user"])

    # Nothing is left to fix: the fixer is not called
    fixer = _never("the fixer")
    result = fix_access(problems, ignored_dirs=_HOME_DIRS, fixer=fixer)
    assert result == AccessFixResult("qemu", [], {}, _HOME_DIRS)
    assert result.access_fixes == []
    assert fix_access([], fixer=fixer) == AccessFixResult(None, [], {}, [])


def test_bluevm_wizard_fix_access_users():
    """One call has one user: problems of several users are a bug of the caller"""
    problems = [AccessProblem("/a/x", "qemu", ["/a"]), AccessProblem("/b/x", "other", ["/b"])]
    with pytest.raises(ValueError, match="several users"):
        fix_access(problems, fixer=_never("the fixer"))


def test_bluevm_wizard_fix_access_default(monkeypatch):
    fixer = _Fixer()
    monkeypatch.setattr(diskbackend, "set_dirs_searchable", fixer)
    fix_access([AccessProblem("/a/x", "qemu", ["/a"])])
    assert fixer.calls == [(["/a"], "qemu")]


###########
# Preview #
###########


def _build_with(monkeypatch, change):
    """Let ``change(guest)`` edit every guest that the wizard builds"""

    def build(conn, options):
        guest = build_guest(conn, options)
        change(guest)
        return guest

    monkeypatch.setattr(wizard, "build_guest", build)


def _items(preview):
    return {item.check_id: item for item in preview.readiness}


def _summary_problems(preview):
    return [problem.message for problem in preview.problems if problem.page == PAGE_SUMMARY]


def test_bluevm_wizard_preview_checker():
    """T-09: the checker gets both ISOs and the disk, and nothing else"""
    session = _Session()
    session.preview(session.choices())
    assert session.checker.paths == [WINDOWS_ISO, VIRTIO_WIN_ISO, NEW_DISK]
    session.checker.paths = []
    session.preview(session.choices(volume_name="other.qcow2", pool_name="isos"))
    assert session.checker.paths == [WINDOWS_ISO, VIRTIO_WIN_ISO, "/bluevm-isos/other.qcow2"]
    session.checker.paths = []
    session.preview(session.existing())
    assert session.checker.paths == [WINDOWS_ISO, VIRTIO_WIN_ISO, EXISTING_DISK]


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_wizard_preview_reference(tmp_path):
    """The reference choices with a new disk, on a host that is ready"""
    session = _Session(_host(tmp_path, "vfio-pci", "vfio-pci", free_pages=12288))
    choices = session.choices()
    before = state_snapshot(session.conn)
    preview = session.preview(choices)
    assert state_snapshot(session.conn) == before

    assert preview.can_create
    assert not preview.problems
    assert preview.choices == choices
    assert preview.choices is not choices
    assert preview.new_volume == wizard.NewVolume(
        "default",
        "b1e0b000-0000-4000-8000-000000000001",
        NEW_VOLUME,
        80,
        NEW_DISK,
        100 * GIB,
    )
    assert preview.disk_users is None
    assert preview.gpu is session.facts.gpu(GPU)
    assert (preview.memory.vm_gib, preview.cpu.vcpus) == (24, 10)

    options = preview.options
    assert options.gpu_addresses == GPU_ADDRESSES
    assert (options.name, options.disk_path) == (DEFAULT_VM_NAME, None)
    assert (options.install_iso, options.virtio_win_iso) == (WINDOWS_ISO, VIRTIO_WIN_ISO)
    assert options.setup_display
    assert options.network
    assert (options.looking_glass, options.lg_width, options.lg_height) == (True, 1920, 1080)
    assert preview.install_xml == build_guest(session.conn, options).get_xml()

    assert preview.resources_text == [
        "Memory: 24 GiB for Windows, in 2 MiB huge pages (12,288 pages), locked while the VM runs. "
        "The host keeps about 7.0 GiB.",
        "CPU: 10 vCPUs (5 cores, 2 threads each) on host CPUs 1-5,7-11. The host and QEMU keep "
        "CPUs 0,6.",
        "GPU: GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0, with its audio function 0000:01:00.1.",
        *[CARD_VM_TEXT % name for name in CARD_VMS],
        "Disk: a new 80 GiB qcow2 volume 'win11-nvidia.qcow2' in pool 'default'. It grows as "
        "Windows writes.",
        "Display: Looking Glass at 1920x1080 (32 MiB shared memory).",
    ]
    assert preview.disk_text == [
        "A new 80 GiB qcow2 volume 'win11-nvidia.qcow2' in pool 'default'. It grows as Windows "
        "writes, up to 80 GiB.",
        DEFAULT_POOL_TEXT,
    ]
    assert preview.warnings == [DEFAULT_POOL_TEXT]
    assert not preview.guest_warnings
    assert preview.install_only_text == [
        "The DVD drive sda with Win11_24H2_x64.iso",
        "The DVD drive sdb with virtio-win.iso",
        "The emulated VGA display",
    ]
    assert preview.kept_text == [
        "The NVIDIA GPU (2 functions)",
        "TPM 2.0",
        "Configured for UEFI with Secure Boot",
        "The virtio disk and network card",
        "SPICE input and clipboard",
        "The Looking Glass shared memory and its sound card",
        "The USB 3 controller",
    ]
    # W-D6: the same planner as the later finalization
    guest = build_guest(session.conn, options)
    plan = provisioning.plan_finalization(guest, provisioning.new_record(guest, options))
    assert preview.final_change_text == provisioning.describe_finalization(plan)
    assert len(preview.final_change_text) == 3

    assert {item.status for item in preview.readiness} == {STATUS_OK}
    assert not preview.start_errors
    assert preview.before_start_text is None
    assert not preview.unguarded_start
    assert preview.start_warning is None
    assert not preview.host_items
    assert not preview.access_problems


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_wizard_preview_existing():
    """The install XML of an existing disk is the reference build of the profile"""
    session = _Session()
    # What /proc/meminfo of the reference host says
    session.facts.host_memory_kib = 32559108
    preview = session.preview(session.existing())
    assert preview.can_create
    utils.diff_compare(preview.install_xml, os.path.join(COMPAREDIR, "wizard-install.xml"))
    root = ET.fromstring(preview.install_xml)
    for xpath in FORBIDDEN_XPATHS:
        assert root.find(xpath) is None, xpath
    for text in FORBIDDEN_TEXT:
        assert text not in preview.install_xml, text

    assert preview.new_volume is None
    assert preview.options.disk_path == EXISTING_DISK
    assert preview.disk_users == DiskUsers([], [], False)
    assert preview.resources_text[-2] == "Disk: the existing image %s." % EXISTING_DISK
    assert preview.disk_text == [ERASE_TEXT % EXISTING_DISK]
    assert ERASE_TEXT % EXISTING_DISK in preview.warnings
    # The tick alone says nothing about other VMs
    preview = session.preview(session.existing(disk_shared_ack=True))
    assert preview.disk_text == [ERASE_TEXT % EXISTING_DISK]

    preview = session.preview(session.existing(USED_DISK, disk_shared_ack=True))
    assert preview.can_create
    assert preview.disk_users.names == ["plain-vm"]
    assert preview.disk_text == [ERASE_TEXT % USED_DISK, SHARED_TEXT]
    assert SHARED_TEXT in preview.warnings


def test_bluevm_wizard_new_volume():
    """The free space of the pool is for the texts only: a caller can leave it out"""
    volume = wizard.NewVolume("default", "a-uuid", NEW_VOLUME, 64, NEW_DISK)
    assert volume.available == 0


def test_bluevm_wizard_preview_direct():
    """Without Looking Glass the emulated display stays, and the texts say so"""
    session = _Session()
    preview = session.preview(session.choices(looking_glass=False))
    assert preview.can_create
    assert not preview.options.looking_glass
    assert preview.resources_text[-1] == (
        "Display: the monitor on the NVIDIA card. The console window keeps an emulated second "
        "display."
    )
    assert preview.install_only_text == [
        "The DVD drive sda with Win11_24H2_x64.iso",
        "The DVD drive sdb with virtio-win.iso",
    ]
    assert preview.kept_text[-2:] == [
        "The USB 3 controller",
        "The emulated display, as the console's keyboard and mouse path",
    ]
    assert not [text for text in preview.kept_text if "Looking Glass" in text]


def test_bluevm_wizard_preview_unknown_memory():
    """What the host keeps is not guessed"""
    session = _Session()
    session.facts.host_memory_kib = None
    preview = session.preview(session.choices())
    assert preview.can_create
    assert preview.resources_text[0] == (
        "Memory: 24 GiB for Windows, in 2 MiB huge pages (12,288 pages), locked while the VM runs."
    )
    assert "could not read how much memory the host has" in preview.warnings[0]


def test_bluevm_wizard_preview_resolution():
    session = _Session()
    preview = session.preview(session.choices(lg_width=3840, lg_height=2160))
    assert (preview.options.lg_width, preview.options.lg_height) == (3840, 2160)
    assert preview.resources_text[-1] == (
        "Display: Looking Glass at 3840x2160 (128 MiB shared memory)."
    )


def test_bluevm_wizard_preview_warnings(monkeypatch):
    """Memory, CPU, guest, page and access warnings, in this order and once each"""
    session = _Session()
    session.facts.topology = _hybrid_topology()
    choices = session.choices(
        memory_profile=MEMORY_CUSTOM,
        custom_gib=26,
        cpu_strategy=STRATEGY_DEFAULT,
        pool_name="small",
        disk_growth_ack=True,
    )
    _build_with(monkeypatch, lambda guest: guest.warnings.append("synthetic guest warning"))
    session.checker.closed = {NEW_VOLUME: ["/never"], "/bluevm-small/" + NEW_VOLUME: ["/bluevm-s"]}
    preview = session.preview(choices)
    assert preview.can_create

    memory = memory_plan(choices, session.facts).warnings
    cpu = cpu_plan(choices, session.facts).warnings
    media = _warnings(session.check(PAGE_MEDIA, choices))
    gpu = _warnings(session.check(PAGE_GPU, choices))
    path = "/bluevm-small/" + NEW_VOLUME
    access = [_FIRST_START_TEXT % (path, path)]
    parts = (memory, cpu, ["synthetic guest warning"], media, gpu, access)
    assert all(parts)
    assert preview.warnings == [text for part in parts for text in part]
    # The resources page says them too
    assert set(memory + cpu) <= set(_warnings(session.check(PAGE_RESOURCES, choices)))
    assert preview.guest_warnings == ["synthetic guest warning"]
    assert preview.access_problems == [AccessProblem(path, "qemu", ["/bluevm-s"])]


def test_bluevm_wizard_preview_guest_warnings():
    """The profile's own warnings, for example about too little memory for Windows 11"""
    session = _Session()
    preview = session.preview(session.choices(memory_profile=MEMORY_CUSTOM, custom_gib=2))
    assert preview.can_create
    assert preview.guest_warnings
    assert set(preview.guest_warnings) <= set(preview.warnings)


def test_bluevm_wizard_preview_not_ready_host(tmp_path):
    """SAF-09: the VM can be created before the host is prepared, and the summary says so"""
    session = _Session(_host(tmp_path))
    preview = session.preview(session.choices())
    assert preview.can_create
    items = _items(preview)
    gpu = items["start-gpu-driver:0000:01:00.0"]
    assert (gpu.status, gpu.driver) == (STATUS_ERROR, "nouveau")
    assert gpu.advice == "The host driver nouveau uses the NVIDIA card. " + _HANDOFF
    assert items["start-hostdev:0000:01:00.1"].status == STATUS_ERROR
    assert items["start-hugepages"].status == STATUS_WARNING
    assert "The host has 0 bytes free in huge pages" in items["start-hugepages"].detail
    assert items["start-connection"].status == STATUS_OK
    assert items["start-network:default"].status == STATUS_OK
    assert preview.start_errors == [gpu, items["start-hostdev:0000:01:00.1"]]
    assert preview.before_start_text == (
        "You can create this VM now, but it cannot start until these are fixed:"
    )
    # W0: libvirt itself refuses other start paths of a managed='no' build
    assert not preview.unguarded_start
    assert preview.start_warning is None


def test_bluevm_wizard_preview_hook(tmp_path):
    """The hook of Phase 4 reserves the huge pages"""
    session = _Session(_host(tmp_path))
    session.results = _results(_result("hook"))
    items = _items(session.preview(session.choices()))
    assert items["start-hugepages"].status == STATUS_INFO


def test_bluevm_wizard_preview_unguarded(tmp_path, monkeypatch):
    """SAF-03: a managed GPU without the hook can be started around blueVM's checks"""

    def managed(guest):
        for hostdev in guest.devices.hostdev:
            hostdev.managed = True

    _build_with(monkeypatch, managed)
    session = _Session(_host(tmp_path))
    preview = session.preview(session.choices())
    assert preview.unguarded_start
    assert preview.start_warning == UNGUARDED_TEXT

    session.results = _results(_result("hook"))
    preview = session.preview(session.choices())
    assert not preview.unguarded_start
    assert preview.start_warning is None
    session.results = _results(_result("hook", STATUS_WARNING))
    assert session.preview(session.choices()).unguarded_start

    # No host driver holds the GPU: no desktop can freeze
    ready = _Session(_host(tmp_path, "vfio-pci", "vfio-pci"))
    preview = ready.preview(ready.choices())
    assert preview.unguarded_start
    assert preview.start_warning is None


def test_bluevm_wizard_preview_handoff_advice(tmp_path):
    """Section 3.9: a Host Check result about the card has the better advice"""
    session = _Session(_host(tmp_path))
    session.results = _results(
        _result("gpu-binding:0000:01:00.0", STATUS_ERROR, advice="Run the synthetic setup.")
    )
    preview = session.preview(session.choices())
    assert _items(preview)["start-gpu-driver:0000:01:00.0"].advice == (
        "The host driver nouveau uses the NVIDIA card. The Host Check shows how to change that: "
        "Run the synthetic setup."
    )


def test_bluevm_wizard_preview_missing_iso(tmp_path):
    """T-21: one summary problem carries the message of the profile"""
    session = _Session()
    missing = str(tmp_path / "virtio-win.iso")
    preview = session.preview(session.choices(virtio_win_iso=missing))
    assert not preview.can_create
    with pytest.raises(ValueError) as error:
        build_guest(session.conn, preview.options)
    assert missing in str(error.value)
    assert _summary_problems(preview) == [str(error.value)]
    assert [problem.page for problem in preview.problems] == [PAGE_MEDIA, PAGE_SUMMARY]
    # Without a build there is nothing to show about it
    assert preview.install_xml is None
    assert (preview.readiness, preview.kept_text, preview.final_change_text) == ([], [], [])
    assert not preview.unguarded_start


def test_bluevm_wizard_preview_no_iso():
    """A VM without the installation media is an error, although the profile builds it"""
    session = _Session()
    preview = session.preview(session.choices(install_iso=None, virtio_win_iso=""))
    assert _errors(preview.problems) == [
        "Choose the Windows 11 ISO.",
        "Choose the virtio-win ISO. Windows Setup needs its storage driver to see the disk of the "
        "VM.",
    ]
    assert not preview.can_create


def test_bluevm_wizard_preview_unticked():
    """W-D20: the acknowledgements are checked again, whatever the UI did"""
    session = _Session()
    cases = [
        (session.choices(pool_name="small"), {"disk_growth_ack": True}),
        (session.existing(USED_DISK), {"disk_shared_ack": True}),
    ]
    for choices, tick in cases:
        preview = session.preview(choices)
        assert not preview.can_create
        assert len(preview.problems) == 1
        assert " tick " in preview.problems[0].message.replace("Tick", "tick")
        assert SHARED_TEXT not in preview.disk_text
        assert session.preview(dataclasses.replace(choices, **tick)).can_create
    for path in (BUSY_DISK, BASE_DISK):
        assert not session.preview(session.existing(path, disk_shared_ack=True)).can_create


def test_bluevm_wizard_preview_every_page(monkeypatch):
    """Errors of every page keep the VM from being created"""
    session = _Session()
    session.results = _results(_result(CHECK_KVM, STATUS_ERROR))
    choices = session.choices(
        name="busy-vm", install_iso=None, gpu_address=GPU_2, memory_profile=MEMORY_CUSTOM
    )
    preview = session.preview(choices)
    assert [problem.page for problem in preview.problems] == [
        PAGE_HOST,
        PAGE_RESOURCES,
        PAGE_RESOURCES,
        PAGE_MEDIA,
        PAGE_GPU,
    ]
    # Each error is told once, also when the preview finds it again
    messages = [problem.message for problem in preview.problems]
    assert len(set(messages)) == len(messages)

    # The page checks alone do not decide: what the build needs is checked again
    monkeypatch.setattr(wizard, "check_page", lambda *_args: [])
    preview = session.preview(session.choices(pool_name="offline", gpu_address=None))
    assert [problem.page for problem in preview.problems] == [PAGE_GPU, PAGE_MEDIA]
    assert (preview.options, preview.install_xml, preview.new_volume) == (None, None, None)
    preview = session.preview(session.choices(pool_name="small"))
    assert [problem.field for problem in preview.problems] == ["disk_gib"]
    assert preview.new_volume.gib == 64
    session.facts.topology = None
    preview = session.preview(session.choices(memory_profile=MEMORY_CUSTOM))
    assert [problem.field for problem in preview.problems] == ["memory_profile", "cpu_strategy"]


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"memory_profile": MEMORY_CUSTOM}, "memory_profile"),
        ({"cpu_strategy": STRATEGY_L3}, "cpu_strategy"),
        ({"gpu_address": None}, "gpu_address"),
    ],
)
def test_bluevm_wizard_preview_partial(overrides, field):
    """Without one of the plans there is no build, but the summary shows the others"""
    session = _Session()
    session.facts.gpu(GPU).vms = {}
    preview = session.preview(session.choices(**overrides))
    assert [problem.field for problem in preview.problems] == [field]
    assert (preview.options, preview.install_xml, preview.readiness) == (None, None, [])
    assert (preview.install_only_text, preview.kept_text) == ([], [])
    # Three of the lines about memory, CPU, GPU and disk; the display needs the build
    assert len(preview.resources_text) == 3
    assert preview.disk_text


def test_bluevm_wizard_preview_not_ready_gpu():
    """A GPU that is not ready is never given to the VM, whatever a page said"""
    session = _Session()
    preview = session.preview(session.choices(gpu_address=GPU_2))
    assert [problem.field for problem in preview.problems] == ["gpu_address"]
    assert not preview.can_create


def test_bluevm_wizard_preview_block_disk(monkeypatch):
    """SAF-01: the check after the build catches a disk that the page check missed"""
    session = _Session()
    monkeypatch.setattr(wizard, "storage_problems", lambda *_args: [])
    preview = session.preview(session.existing(BLOCK_VOLUME))
    assert _summary_problems(preview) == [DISK_DEVICE_TEXT % BLOCK_VOLUME]
    assert len(preview.problems) == 1
    assert not preview.can_create


def test_bluevm_wizard_preview_remote(tmp_path):
    """Remote: pool volumes only, no access check, and no file of this computer"""
    session = _Session(variant=VARIANT_REMOTE)
    session.checker = _never("the checker")
    session.hostfs = RecordingHostFS()
    preview = session.preview(session.choices(virtio_win_iso=OTHER_ISO, pool_name="isos"))
    assert preview.can_create
    assert not session.hostfs.calls
    assert not preview.access_problems
    assert _items(preview)["start-hostdev-remote"].status == STATUS_INFO
    preview = session.preview(session.choices(install_iso=str(tmp_path / "x.iso")))
    assert _errors(preview.problems)[0] == REMOTE_PATH_TEXT % (tmp_path / "x.iso")


def test_bluevm_wizard_preview_host_items(tmp_path):
    """Host Check problems of this VM that "Before the first start" does not tell already"""
    tree = _host(tmp_path)
    session = _Session(tree)
    session.results = _results(
        _result(CHECK_NESTED, STATUS_WARNING),
        _result(CHECK_IOMMU, STATUS_INFO),
        _result(CHECK_HUGEPAGES, STATUS_WARNING),
        _result("gpu-iommu:0000:01:00.0", STATUS_WARNING),
        _result("gpu-iommu:0000:04:00.0", STATUS_ERROR),
        _result("gpu-binding:0000:01:00.0", STATUS_ERROR, advice="Bind it."),
        _result("gpu-binding:0000:01:00.1", STATUS_ERROR, advice="Bind it."),
        _result("future-check", STATUS_ERROR),
    )

    def shown():
        return [result.check_id for result in session.preview(session.choices()).host_items]

    others = [CHECK_NESTED, "gpu-iommu:0000:01:00.0", "future-check"]
    assert shown() == others
    # The start checks have no problem now, so the Host Check's ones are shown
    tree.fixture_device("0000:01:00.0", "vfio-pci", "0")
    tree.fixture_device("0000:01:00.1", "vfio-pci")
    tree.hugepages(12288)
    assert shown() == [
        CHECK_NESTED,
        CHECK_HUGEPAGES,
        "gpu-iommu:0000:01:00.0",
        "gpu-binding:0000:01:00.0",
        "gpu-binding:0000:01:00.1",
        "future-check",
    ]


def test_bluevm_wizard_preview_host_items_huge_pages(tmp_path):
    """The Host Check's huge page result is left out only while the start check has a problem"""
    for driver, free_pages, shown in (("vfio-pci", 0, []), ("nouveau", 12288, [CHECK_HUGEPAGES])):
        session = _Session(_host(tmp_path / driver, driver, driver, free_pages=free_pages))
        session.results = _results(_result(CHECK_HUGEPAGES, STATUS_WARNING))
        preview = session.preview(session.choices())
        assert [result.check_id for result in preview.host_items] == shown


def test_bluevm_wizard_preview_host_items_same_id(monkeypatch):
    """A start check can have the id of a Host Check result: the summary shows it once"""
    items = [
        provisioning.GateItem("one", STATUS_WARNING, "One", "detail"),
        provisioning.GateItem("two", STATUS_OK, "Two", "detail"),
    ]
    monkeypatch.setattr(provisioning, "readiness_items", lambda *_args, **_kwargs: items)
    session = _Session()
    session.results = _results(_result("one", STATUS_ERROR), _result("two", STATUS_ERROR))
    preview = session.preview(session.choices())
    assert preview.readiness == items
    assert [result.check_id for result in preview.host_items] == ["two"]


def test_bluevm_wizard_preview_gpu_vms():
    """
    Another VM with the card is a note after the line about the card, and no
    problem: the user may have several VMs for it
    """
    session = _Session()
    choices = session.choices()
    gpu = session.facts.gpu(GPU)
    notes = {}
    checks = []
    for vms in ({}, {"work": False}, {"games": True, "work": False}):
        gpu.vms = vms
        preview = session.preview(choices)
        assert preview.can_create
        checks.append((session.check(PAGE_GPU, choices), preview.warnings))
        assert preview.resources_text[2].startswith("GPU: ")
        assert preview.resources_text[-2].startswith("Disk: ")
        notes[len(vms)] = preview.resources_text[3:-2]
        assert notes[len(vms)] == wizard.gpu_vm_texts(gpu)
    assert checks[1:] == checks[:1] * 2
    assert notes == {
        0: [],
        1: [CARD_VM_TEXT % "work"],
        2: [CARD_VM_TEXT % "games" + " It runs now.", CARD_VM_TEXT % "work"],
    }


def test_bluevm_wizard_preview_gpu_text():
    """The other functions of the card, by kind"""
    session = _Session()
    gpu = session.facts.gpu(GPU)
    usb = dataclasses.replace(
        gpu.functions[1], address=PCIAddress(0, 1, 0, 2), pci_class=0x0C0330, name="USB"
    )

    def text(functions):
        gpu.functions = functions
        return session.preview(session.choices()).resources_text[2]

    name = "GPU: GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0"
    video, audio = gpu.functions
    assert text([video]) == name + "."
    assert text([video, usb]) == name + ", with its other functions 0000:01:00.2."
    unknown = dataclasses.replace(audio, pci_class=None)
    assert text([video, unknown]) == name + ", with its other functions 0000:01:00.1."
    assert text([video, audio, usb]) == name + (
        ", with its other functions 0000:01:00.1, 0000:01:00.2."
    )


def test_bluevm_wizard_preview_iso_paths(tmp_path):
    """
    A file:// prefix does not hide the media from the setup record, which
    compares the paths with those of the stored VM
    """
    session = _Session()
    choices = session.choices(
        install_iso="file://" + WINDOWS_ISO, virtio_win_iso="file://" + VIRTIO_WIN_ISO
    )
    preview = session.preview(choices)
    assert preview.can_create
    assert (preview.options.install_iso, preview.options.virtio_win_iso) == (
        WINDOWS_ISO,
        VIRTIO_WIN_ISO,
    )
    assert len(preview.install_only_text) == 3
    # A local path with ".." is the path that libvirt gets
    image = tmp_path / "win.iso"
    _make_iso(image)
    (tmp_path / "sub").mkdir()
    preview = session.preview(session.choices(install_iso="%s/sub/../win.iso" % tmp_path))
    assert preview.options.install_iso == str(image)
    assert "The DVD drive sda with win.iso" in preview.install_only_text


#################
# Confirmations #
#################


def test_bluevm_wizard_create_confirmation_new(tmp_path):
    session = _Session(_host(tmp_path, "vfio-pci", "vfio-pci", free_pages=12288))
    confirmation = create_confirmation(session.preview(session.choices()))
    assert confirmation.text == "Create the VM 'win11-nvidia'?"
    assert confirmation.checkbox is None
    assert not confirmation.checkbox_required
    assert confirmation.details == [
        "blueVM creates the 80 GiB qcow2 volume 'win11-nvidia.qcow2' in the storage pool "
        "'default'. It grows as Windows writes, up to 80 GiB; the pool has 100 GiB free.",
        "If Create fails, blueVM deletes this volume again unless the new VM still refers to it.",
        "Create defines the VM. It does not start it and does not touch the GPU.",
        "The summary shows 1 warning.",
    ]

    choices = session.choices(pool_name="small", disk_growth_ack=True)
    details = create_confirmation(session.preview(choices)).details
    growth = "This disk can grow until it fills this computer's storage."
    assert details[1] == growth
    assert "50 GiB free" in details[0]
    # The tick can be older than the size: 30 GiB leave the reserve of 20 GiB
    for size, shown in ((31, True), (30, False)):
        choices = session.choices(pool_name="small", disk_gib=size, disk_growth_ack=True)
        assert (growth in create_confirmation(session.preview(choices)).details) == shown


def test_bluevm_wizard_create_confirmation_existing():
    session = _Session()
    details = create_confirmation(session.preview(session.existing())).details
    assert details[:2] == [
        ERASE_TEXT % EXISTING_DISK,
        "Create defines the VM. It does not start it and does not touch the GPU.",
    ]
    preview = session.preview(session.existing(USED_DISK, disk_shared_ack=True))
    details = create_confirmation(preview).details
    assert details[:2] == [ERASE_TEXT % USED_DISK, "The VM 'plain-vm' also uses it."]
    preview.disk_users.names.append("clone-vm")
    assert create_confirmation(preview).details[1] == (
        "The VMs 'plain-vm', 'clone-vm' also use it."
    )


def test_bluevm_wizard_create_confirmation_problems(tmp_path, monkeypatch):
    """The start errors, the start path warning, the warning count and closed folders"""

    def managed(guest):
        for hostdev in guest.devices.hostdev:
            hostdev.managed = True

    session = _Session(_host(tmp_path))
    session.checker.closed = {WINDOWS_ISO: ["/bluevm-images"]}
    preview = session.preview(session.choices())
    details = create_confirmation(preview).details
    errors = details[3].split("\n")
    assert errors[0] == preview.before_start_text
    assert errors[1:] == ["- %s: %s" % (item.title, item.detail) for item in preview.start_errors]
    assert len(errors) == 3
    assert UNGUARDED_TEXT not in details
    assert details[4:] == [
        "The summary shows 3 warnings.",
        _FIRST_START_TEXT % (WINDOWS_ISO, WINDOWS_ISO),
    ]

    _build_with(monkeypatch, managed)
    details = create_confirmation(session.preview(session.choices())).details
    assert UNGUARDED_TEXT in details


def test_bluevm_wizard_access_fix_confirmation():
    problems = [
        AccessProblem("/home/user/isos/a.iso", "qemu", _HOME_DIRS),
        AccessProblem("/home/user/b.iso", "qemu", ["/home/user"]),
    ]
    closed = [_pool_info(1, target_path=path) for path in ("/home/user/isos/pool", "/home/user")]
    # Not a place for a file: no folder, in memory, or not made for image files
    unfit = [
        _pool_info(1, target_path=None, pool_type="rbd", can_create_qcow2=False),
        _pool_info(1, target_path="/dev/bluevm-vg", pool_type="logical", can_create_qcow2=False),
        _pool_info(1, target_path="/dev/shm/images"),
        _pool_info(1, target_path="//dev"),
        _pool_info(1, target_path="/iscsi", pool_type="iscsi", can_create_qcow2=False),
    ]
    good = [_pool_info(1, target_path=path) for path in ("/home/username/images", "/srv")]
    confirmation = access_fix_confirmation(problems, closed + unfit + good)
    assert confirmation.text == "Let QEMU read /home/user/isos/a.iso, /home/user/b.iso?"
    assert confirmation.details == [
        "QEMU runs as user qemu and cannot open /home/user/isos/a.iso, because it may not search "
        "these folders: /home/user, /home/user/isos.",
        "QEMU runs as user qemu and cannot open /home/user/b.iso, because it may not search these "
        "folders: /home/user.",
        "blueVM first runs 'setfacl --modify user:qemu:x' on each folder. If that fails once, it "
        "uses 'chmod o+x' for that folder and every folder after it, which lets every user of this "
        "computer search them.",
        "To undo: 'setfacl -x user:qemu FOLDER', and 'chmod o-x FOLDER' where chmod was used. The "
        "Setup tab lists the folders.",
        "Alternatively, copy the ISO or the disk image into the storage pool folder "
        "/home/username/images, which needs administrator rights (for example 'sudo cp'), and "
        "choose it from the pool.",
    ]
    assert confirmation.checkbox == "Don't ask about these folders again"
    assert not confirmation.checkbox_required

    # Without such a pool there is no alternative
    confirmation = access_fix_confirmation(problems[:1], closed + unfit)
    assert confirmation.text == "Let QEMU read /home/user/isos/a.iso?"
    assert len(confirmation.details) == 3
    assert not [text for text in confirmation.details if text.startswith("Alternatively")]


def test_bluevm_wizard_access_fix_confirmation_facts():
    """The caller passes the pools of the host facts as they are"""

    def alternative(path, folder):
        problem = AccessProblem(path, "qemu", [folder])
        return access_fix_confirmation([problem], _Session().facts.pools).details[-1]

    # "blockpool", in /dev, comes before "isos"
    assert "the storage pool folder /bluevm-isos, " in alternative(WINDOWS_ISO, "/bluevm-images")
    assert "the storage pool folder /bluevm-images, " in alternative("/home/a.iso", "/home")
    # A closed folder can have extra slashes, as the path that the user typed
    assert "/bluevm-isos, " in alternative("//bluevm-images/a.iso", "//bluevm-images")


##########
# Create #
##########

_FAILED = "blueVM could not create the VM 'win11-nvidia'."
_IN_USE = "The disk image is in use now. Review the choices and create again."
_NO_ANSWER = (
    "blueVM could not check whether another VM uses %s. Nothing was created or changed. Click "
    "Create again. If that fails too and the details name a missing file, refresh its storage "
    "pool in Connection Details > Storage."
)
_STILL_DEFINED = "The VM 'win11-nvidia' is still defined. Delete it in the main window."
_VOLUME_KEPT = "The disk volume '%s' was kept because the VM still refers to it." % NEW_DISK
_ACCESS_FIXES = [
    provisioning.AccessFix("/home/user", "qemu"),
    provisioning.AccessFix("/home/user/isos", "qemu"),
]

both_disks = pytest.mark.parametrize("disk_mode", [DISK_NEW, DISK_EXISTING])


def _preview_for(session, disk_mode):
    """The preview of the reference choices with a new or an existing disk"""
    choices = session.choices() if disk_mode == DISK_NEW else session.existing()
    preview = session.preview(choices)
    assert preview.can_create
    return preview


def _disk_of(preview):
    """The path of the VM's disk, also of one that Create still has to make"""
    return preview.new_volume.path if preview.new_volume else preview.options.disk_path


def _create(session, preview, **kwargs):
    return create_vm(session.conn, preview, now=NOW, **kwargs)


def _create_error(session, preview, **kwargs):
    with pytest.raises(CreateError) as error:
        _create(session, preview, **kwargs)
    # A UI shows the details as they are: with None it would add a traceback
    assert isinstance(error.value.details, str)
    assert str(error.value) == error.value.message
    return error.value


def _refused(monkeypatch, session, preview, *patches):
    """
    The CreateError when Create stops before it makes a volume or a VM.
    ``patches``, the arguments of setattr(), hold only during that Create.
    """
    before = state_snapshot(session.conn)
    with monkeypatch.context() as patch:
        patch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
        patch.setattr(session.conn, "defineXML", _never("defineXML"))
        for target, name, value in patches:
            patch.setattr(target, name, value)
        error = _create_error(session, preview)
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before
    return error


def _wrap_define(monkeypatch, conn, wrap):
    """Let conn.defineXML() return ``wrap(dom)``"""
    original = conn.defineXML
    monkeypatch.setattr(conn, "defineXML", lambda xml: wrap(original(xml)))


def _domain_gone(conn, name=DEFAULT_VM_NAME):
    return name not in [dom.name() for dom in conn.listAllDomains()]


class _StartsOnUndefine(RecordingDomain):
    """Another client starts the VM right before each undefineFlags() (SAF-06)"""

    def __getattr__(self, name):
        call = RecordingDomain.__getattr__(self, name)
        if name != "undefineFlags":
            return call

        def start_then_undefine(*args):
            if not self.dom.isActive():
                self.dom.create()
            return call(*args)

        return start_then_undefine


class _Meter:
    """An upstream progress meter that records its calls"""

    def __init__(self):
        self.calls = []

    def is_started(self):
        return bool(self.calls)

    def start(self, text, size):
        self.calls.append(("start", text, size))

    def update(self, size):
        self.calls.append(("update", size))

    def end(self):
        self.calls.append(("end",))


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_wizard_create_new_volume(monkeypatch):
    """The volume, the VM with its marker and the setup record. Nothing starts"""
    session = _Session()
    preview = session.preview(session.choices())
    before = state_snapshot(session.conn)
    for name in ("create", "createWithFlags"):
        monkeypatch.setattr(libvirt.virDomain, name, _never("virDomain." + name))
    for name in ("create", "refresh", "setAutostart"):
        monkeypatch.setattr(libvirt.virStoragePool, name, _never("virStoragePool." + name))
    meter = _Meter()
    result = _create(session, preview, access_fixes=_ACCESS_FIXES, meter=meter)

    dom = session.conn.lookupByName(DEFAULT_VM_NAME)
    assert (result.name, result.uuid) == (DEFAULT_VM_NAME, dom.UUIDString())
    assert result.volume == provisioning.CreatedVolume("default", NEW_VOLUME, NEW_DISK, NEW_DISK)
    assert (result.warnings, result.notices) == (preview.warnings, [])
    assert not dom.isActive()
    assert dom.isPersistent()
    # The preview can be shown again after an error: it does not change
    assert preview.options.disk_path is None

    volume = session.conn.storageVolLookupByPath(NEW_DISK)
    root = ET.fromstring(volume.XMLDesc(0))
    assert root.find("target/format").get("type") == "qcow2"
    assert (volume.info()[1], volume.info()[2]) == (80 * GIB, 0)
    # The thread that watches the allocation may add an update after the end
    assert [call for call in meter.calls if call[0] != "update"] == [
        ("start", "Allocating '%s'" % NEW_VOLUME, 80 * GIB),
        ("end",),
    ]

    guest = provisioning.require_bluevm_domain(session.conn, dom).guest
    assert [disk.get_source_path() for disk in guest.devices.disk] == [
        NEW_DISK,
        WINDOWS_ISO,
        VIRTIO_WIN_ISO,
    ]
    assert guest.devices.disk[0].driver_type == "qcow2"
    assert [hostdev.managed for hostdev in guest.devices.hostdev if hostdev.type == "pci"] == [
        False,
        False,
    ]

    assert provisioning.read_record(session.conn, dom) == provisioning.ProvisioningRecord(
        version=1,
        uuid=result.uuid,
        created=NOW,
        updated=NOW,
        setup_video="vga",
        media=[
            provisioning.InstallMedia("windows", "sata", "sda", WINDOWS_ISO),
            provisioning.InstallMedia("virtio-win", "sata", "sdb", VIRTIO_WIN_ISO),
        ],
        created_volume=result.volume,
        access_fixes=_ACCESS_FIXES,
    )

    # Only the VM and the volume are new
    after = state_snapshot(session.conn)
    assert after["domains"].pop(result.uuid)
    active, autostart, persistent, volumes = after["pools"]["default"]
    volumes.remove(NEW_VOLUME)
    after["pools"]["default"] = (active, autostart, persistent, volumes)
    assert after == before


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_wizard_create_existing_disk(monkeypatch):
    """No volume is made, and the record says that the disk is not blueVM's"""
    session = _Session()
    preview = session.preview(session.existing())
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    volumes = session.volumes()
    result = _create(session, preview)
    assert result.volume is None
    assert session.volumes() == volumes
    dom = session.conn.lookupByName(result.name)
    assert not dom.isActive()
    record = provisioning.read_record(session.conn, dom)
    assert record.created_volume is None
    assert record.access_fixes == []
    assert [medium.target for medium in record.media] == ["sda", "sdb"]
    guest = provisioning.require_bluevm_domain(session.conn, dom).guest
    assert guest.devices.disk[0].get_source_path() == EXISTING_DISK


def test_bluevm_wizard_create_choices():
    """The choices reach the VM: name, memory, CPUs, volume and display"""
    session = _Session()
    choices = session.choices(
        name="other_vm",
        memory_profile=PROFILE_BALANCED,
        max_vm_cores=4,
        pool_name="isos",
        volume_name="my-disk.qcow2",
        disk_gib=70,
        looking_glass=False,
    )
    result = _create(session, session.preview(choices))
    assert result.volume.path == "/bluevm-isos/my-disk.qcow2"
    assert session.conn.storageVolLookupByPath(result.volume.path).info()[1] == 70 * GIB
    guest = provisioning.require_bluevm_domain(
        session.conn, session.conn.lookupByName("other_vm"), result.uuid
    ).guest
    assert (guest.memory, guest.vcpus) == (16 * 1024 * 1024, 8)
    assert provisioning.display_mode(guest) == provisioning.DISPLAY_DIRECT


def test_bluevm_wizard_create_longest_names():
    """Names as long as the pages take them fit the setup record, blueVM's suggestion too"""
    longest = "v" * MAX_VOLUME_NAME_CHARS
    for volume_name, created in ((longest, longest), (None, "x" * MAX_VM_NAME_CHARS + ".qcow2")):
        session = _Session()
        choices = session.choices(name="x" * MAX_VM_NAME_CHARS, volume_name=volume_name)
        result = _create(session, session.preview(choices))
        record = provisioning.read_record(session.conn, session.conn.lookupByName(result.name))
        assert record.created_volume.name == created


def test_bluevm_wizard_create_remote():
    """O-W20: a remote system connection, with everything in its pools"""
    session = _Session(variant=VARIANT_REMOTE)
    result = _create(session, session.preview(session.choices()))
    assert result.volume.path == NEW_DISK
    assert not _domain_gone(session.conn)


def test_bluevm_wizard_create_media_paths(tmp_path):
    """The record finds the media whatever form of the path the user chose"""
    session = _Session()
    image = tmp_path / "Win 11.iso"
    _make_iso(image)
    (tmp_path / "sub").mkdir()
    choices = session.existing(
        "file://" + EXISTING_DISK, install_iso="file://%s/sub/../Win 11.iso" % tmp_path
    )
    result = _create(session, session.preview(choices))
    record = provisioning.read_record(session.conn, session.conn.lookupByName(result.name))
    assert [(medium.role, medium.source) for medium in record.media] == [
        ("windows", str(image)),
        ("virtio-win", VIRTIO_WIN_ISO),
    ]


@both_disks
def test_bluevm_wizard_create_define_fails(monkeypatch, disk_mode):
    """T-08 (a): the new volume is deleted, a chosen disk is not touched"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    before = state_snapshot(session.conn)
    monkeypatch.setattr(session.conn, "defineXML", _fail(libvirt_error(message="no define")))
    error = _create_error(session, preview)
    assert (error.message, error.details, error.leftovers) == (_FAILED, "no define", [])
    assert state_snapshot(session.conn) == before
    assert "existing.qcow2" in session.volumes()


@both_disks
def test_bluevm_wizard_create_define_half_fails(monkeypatch, disk_mode):
    """The define fails for the client, but libvirt has the VM: it refers to the volume"""
    session = _Session()
    preview = _preview_for(session, disk_mode)

    def broken(_dom):
        raise libvirt_error(message="connection lost")

    _wrap_define(monkeypatch, session.conn, broken)
    error = _create_error(session, preview)
    assert (error.message, error.details) == (_FAILED, "connection lost")
    new = disk_mode == DISK_NEW
    assert error.leftovers == [_STILL_DEFINED] + ([_VOLUME_KEPT] if new else [])
    assert not _domain_gone(session.conn)
    assert (NEW_VOLUME in session.volumes()) == new


@both_disks
def test_bluevm_wizard_create_record_fails(monkeypatch, disk_mode):
    """T-08 (b): the VM goes first, and the new volume only after it"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    before = state_snapshot(session.conn)
    wrapped = []

    def wrap(dom):
        wrapped.append(FailingDomain(dom, "setMetadata", libvirt_error(message="no metadata")))
        return wrapped[-1]

    _wrap_define(monkeypatch, session.conn, wrap)
    original = libvirt.virStorageVol.delete
    deleted = []

    def delete(vol, flags=0):
        assert _domain_gone(session.conn)
        deleted.append(vol.path())
        return original(vol, flags)

    monkeypatch.setattr(libvirt.virStorageVol, "delete", delete)
    error = _create_error(session, preview)
    assert (error.message, error.details, error.leftovers) == (_FAILED, "no metadata", [])
    assert deleted == ([NEW_DISK] if disk_mode == DISK_NEW else [])
    assert "setMetadata" in wrapped[0].names()
    assert "create" not in wrapped[0].names()
    assert state_snapshot(session.conn) == before
    assert "existing.qcow2" in session.volumes()


def test_bluevm_wizard_create_discard_call(monkeypatch):
    """The rollback passes no record, and deletes the volume itself once the VM is gone"""
    session = _Session()
    preview = session.preview(session.choices())
    before = state_snapshot(session.conn)
    original = provisioning.discard_vm
    calls = []

    def discard(conn, dom, record, **kwargs):
        calls.append((conn, dom.name(), record, kwargs))
        return original(conn, dom, record, **kwargs)

    monkeypatch.setattr(provisioning, "discard_vm", discard)
    monkeypatch.setattr(provisioning, "write_record", _fail(libvirt_error()))
    assert _create_error(session, preview).leftovers == []
    assert calls == [(session.conn, DEFAULT_VM_NAME, None, {"delete_volume": False})]
    assert state_snapshot(session.conn) == before


@both_disks
def test_bluevm_wizard_create_marker_stripped(monkeypatch, disk_mode):
    """T-08 (c): blueVM does not undefine a VM without its marker, and keeps its volume"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    original = session.conn.defineXML

    def define(xml):
        root = ET.fromstring(xml)
        metadata = root.find("metadata")
        metadata.remove(metadata.find("{%s}vm" % BLUEVM_XMLNS))
        return original(ET.tostring(root, encoding="unicode"))

    monkeypatch.setattr(session.conn, "defineXML", define)
    error = _create_error(session, preview)
    assert error.message == _FAILED
    assert "was not created by blueVM" in error.details
    new = disk_mode == DISK_NEW
    assert error.leftovers == [_STILL_DEFINED] + ([_VOLUME_KEPT] if new else [])
    assert not _domain_gone(session.conn)
    assert (NEW_VOLUME in session.volumes()) == new
    assert "existing.qcow2" in session.volumes()


def test_bluevm_wizard_create_install_fails(monkeypatch):
    """T-08 (d): without a volume there is nothing to take back"""
    session = _Session()
    preview = session.preview(session.choices())
    before = state_snapshot(session.conn)
    monkeypatch.setattr(StorageVolume, "install", _fail(RuntimeError("no space left")))
    monkeypatch.setattr(session.conn, "defineXML", _never("defineXML"))
    monkeypatch.setattr(libvirt.virStorageVol, "delete", _never("virStorageVol.delete"))
    error = _create_error(session, preview)
    assert (error.message, error.details, error.leftovers) == (_FAILED, "no space left", [])
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_install_half_fails(monkeypatch):
    """A failed install that left a volume: blueVM cannot tell whose it is, and names it"""
    session = _Session()
    preview = session.preview(session.choices())
    original = StorageVolume.install

    def install(vol_install, meter=None):
        original(vol_install, meter=meter)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(StorageVolume, "install", install)
    error = _create_error(session, preview)
    assert (error.message, error.details) == (_FAILED, "connection lost")
    assert error.leftovers == [
        "The storage pool 'default' now has a volume 'win11-nvidia.qcow2'. blueVM did not delete "
        "it, because it cannot tell who created it."
    ]
    assert NEW_VOLUME in session.volumes()
    assert _domain_gone(session.conn)


@both_disks
def test_bluevm_wizard_create_undefine_fails(monkeypatch, disk_mode):
    """T-08 (e): the VM stays, so its volume stays"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    error = libvirt_error()
    fail = {"setMetadata": error, "undefineFlags": error, "undefine": error}
    _wrap_define(monkeypatch, session.conn, lambda dom: RecordingDomain(dom, fail=fail))
    error = _create_error(session, preview)
    new = disk_mode == DISK_NEW
    assert error.leftovers == [_STILL_DEFINED] + ([_VOLUME_KEPT] if new else [])
    assert not _domain_gone(session.conn)
    assert (NEW_VOLUME in session.volumes()) == new
    assert "existing.qcow2" in session.volumes()


@both_disks
def test_bluevm_wizard_create_with_problems(monkeypatch, disk_mode):
    """T-08 (f): a preview with problems is refused before any write"""
    session = _Session()
    overrides = {"gpu_address": GPU_2, "install_iso": None}
    if disk_mode == DISK_NEW:
        choices = session.choices(**overrides)
    else:
        choices = session.existing(USED_DISK, **overrides)
    preview = session.preview(choices)
    before = state_snapshot(session.conn)
    monkeypatch.setattr(session.conn, "defineXML", _never("defineXML"))
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    error = _create_error(session, preview)
    assert error.message == "blueVM cannot create this VM. Correct the choices first."
    assert error.details == "\n".join(problem.message for problem in preview.problems)
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before


@both_disks
def test_bluevm_wizard_create_started_meanwhile(monkeypatch, disk_mode):
    """T-08 (g): the VM runs from the volume while the rollback undefines it"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    fail = {"setMetadata": libvirt_error()}
    _wrap_define(monkeypatch, session.conn, lambda dom: _StartsOnUndefine(dom, fail=fail))
    error = _create_error(session, preview)
    new = disk_mode == DISK_NEW
    assert error.leftovers == [
        "The VM 'win11-nvidia' was started while blueVM deleted it. It runs until it stops; its "
        "disk was kept."
    ] + ([_VOLUME_KEPT] if new else [])
    assert session.conn.lookupByName(DEFAULT_VM_NAME).isActive()
    assert (NEW_VOLUME in session.volumes()) == new
    assert "existing.qcow2" in session.volumes()


@pytest.mark.parametrize("failure", [libvirt_error(message="busy"), RuntimeError("busy")])
def test_bluevm_wizard_create_delete_fails(monkeypatch, failure):
    """T-08 (h): the volume that could not be deleted is named"""
    session = _Session()
    preview = session.preview(session.choices())
    monkeypatch.setattr(session.conn, "defineXML", _fail(libvirt_error(message="no define")))
    monkeypatch.setattr(libvirt.virStorageVol, "delete", _fail(failure))
    error = _create_error(session, preview)
    assert error.details == "no define"
    assert error.leftovers == ["The disk volume '%s' could not be deleted: busy" % NEW_DISK]
    assert NEW_VOLUME in session.volumes()


def test_bluevm_wizard_create_state_unknown(monkeypatch):
    """Without an answer of libvirt the volume may belong to a VM: it is kept"""
    session = _Session()
    preview = session.preview(session.choices())
    monkeypatch.setattr(session.conn, "defineXML", _fail(libvirt_error(message="no define")))
    monkeypatch.setattr(session.conn, "lookupByUUIDString", _fail(libvirt_error()))
    error = _create_error(session, preview)
    assert error.leftovers == [
        "blueVM could not check whether the VM 'win11-nvidia' still exists. Look for it in the "
        "main window.",
        "The disk volume '%s' was kept because the VM may still refer to it." % NEW_DISK,
    ]
    assert NEW_VOLUME in session.volumes()


@both_disks
def test_bluevm_wizard_create_drift(monkeypatch, disk_mode):
    """A warning that the summary did not show stops Create, and all of it is taken back"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    before = state_snapshot(session.conn)
    monkeypatch.setattr(session.conn, "defineXML", _never("defineXML"))
    _build_with(monkeypatch, lambda guest: guest.warnings.append("a new problem"))
    error = _create_error(session, preview)
    assert error.message == "The checks found new problems. Review them and create again."
    assert (error.details, error.leftovers) == ("a new problem", [])
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_drift_delete_fails(monkeypatch):
    """SAF-06: what stays is also named when Create itself refuses to go on"""
    session = _Session()
    preview = session.preview(session.choices())
    _build_with(monkeypatch, lambda guest: guest.warnings.append("a new problem"))
    monkeypatch.setattr(libvirt.virStorageVol, "delete", _fail(libvirt_error(message="busy")))
    error = _create_error(session, preview)
    assert error.details == "a new problem"
    assert error.leftovers == ["The disk volume '%s' could not be deleted: busy" % NEW_DISK]
    assert NEW_VOLUME in session.volumes()


def test_bluevm_wizard_create_known_warnings(monkeypatch):
    """Warnings that the summary showed do not stop Create, and may be gone by now"""
    session = _Session()
    _build_with(monkeypatch, lambda guest: guest.warnings.extend(["one", "two"]))
    preview = session.preview(session.choices())
    assert preview.guest_warnings == ["one", "two"]
    _build_with(monkeypatch, lambda guest: guest.warnings.append("two"))
    _create(session, preview)
    assert not _domain_gone(session.conn)


def test_bluevm_wizard_create_storage_check(monkeypatch):
    """SAF-01: Create checks the storage of the built VM itself, before the define"""
    session = _Session()
    with monkeypatch.context() as patch:
        patch.setattr(wizard, "storage_problems", lambda *_args: [])
        patch.setattr(wizard, "guest_storage_problems", lambda *_args: [])
        preview = session.preview(session.existing(BLOCK_VOLUME))
    assert preview.can_create
    before = state_snapshot(session.conn)
    monkeypatch.setattr(session.conn, "defineXML", _never("defineXML"))
    error = _create_error(session, preview)
    assert error.message == "blueVM does not define a VM with this storage."
    assert (error.details, error.leftovers) == (DISK_DEVICE_TEXT % BLOCK_VOLUME, [])
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_iso_became_device(tmp_path, monkeypatch):
    """SAF-01: a file that is a device since the preview. The new volume is deleted again"""
    session = _Session()
    image = tmp_path / "win.iso"
    _make_iso(image)
    preview = session.preview(session.choices(install_iso=str(image)))
    assert preview.can_create
    before = state_snapshot(session.conn)
    original = wizard.guest_storage_problems
    monkeypatch.setattr(
        wizard,
        "guest_storage_problems",
        lambda guest, remote: monkeypatch.setattr(stat, "S_ISBLK", stat.S_ISREG)
        or original(guest, remote),
    )
    error = _create_error(session, preview)
    assert error.details == ISO_DEVICE_TEXT % image
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_pool_stopped(monkeypatch):
    """T-13: a pool that is stopped now is refused, not started"""
    session = _Session()
    preview = session.preview(session.choices())
    pool = session.pool("default")
    pool.destroy()
    before = state_snapshot(session.conn)
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    error = _create_error(session, preview)
    assert error.message == (
        "The storage pool 'default' is not active or does not exist any more. Choose another pool."
    )
    assert error.leftovers == []
    assert not pool.isActive()
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_pool_replaced(monkeypatch):
    """SAF-24: another pool under the same name does not get the volume"""
    session = _Session()
    preview = session.preview(session.choices(pool_name="isos"))
    pool = session.pool("isos")
    xml = pool.XMLDesc(0).replace("000000000003", "0000000000aa")
    pool.destroy()
    pool.undefine()
    session.conn.storagePoolDefineXML(xml, 0).create(0)
    before = state_snapshot(session.conn)
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    error = _create_error(session, preview)
    assert "its UUID changed" in error.message
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_pool_gone():
    session = _Session()
    preview = session.preview(session.choices(pool_name="isos"))
    pool = session.pool("isos")
    pool.destroy()
    pool.undefine()
    before = state_snapshot(session.conn)
    error = _create_error(session, preview)
    assert error.message == _FAILED
    assert "isos" in error.details
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_volume_taken():
    """T-15: another client made the volume since. It is not blueVM's to delete"""
    session = _Session()
    preview = session.preview(session.choices())
    xml = (
        "<volume><name>%s</name><capacity>1024</capacity><allocation>0</allocation></volume>"
        % NEW_VOLUME
    )
    session.pool("default").createXML(xml, 0)
    before = state_snapshot(session.conn)
    error = _create_error(session, preview)
    assert error.message == _FAILED
    assert "already in use" in error.details
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_path_used(monkeypatch):
    """The planned path got a user since the preview: no volume is made there"""
    session = _Session()
    session.conn.storageVolLookupByPath(USED_DISK).delete(0)
    with monkeypatch.context() as patch:
        patch.setattr(session.conn, "fetch_all_domains", lambda: [])
        preview = session.preview(session.choices(volume_name="used.qcow2"))
    assert preview.can_create
    before = state_snapshot(session.conn)
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    error = _create_error(session, preview)
    assert (error.message, error.details, error.leftovers) == (_IN_USE, _PATH_USED, [])
    assert state_snapshot(session.conn) == before

    # Without an answer of libvirt the path is not free
    monkeypatch.setattr(session.conn, "fetch_all_domains", _fail(libvirt_error(message="broken")))
    error = _create_error(session, preview)
    assert (error.message, error.leftovers) == (_NO_ANSWER % USED_DISK, [])
    assert error.details == "broken"
    assert state_snapshot(session.conn) == before


_NEW_USERS = {
    (DISK_EXISTING, "shut-off"): "The VM 'new-vm' also uses %s. ",
    (DISK_EXISTING, "running"): "The VM 'new-vm' is running and uses %s. ",
    (DISK_EXISTING, "overlay"): "%s is the backing file of another disk image. ",
    (DISK_NEW, "shut-off"): "The VM 'new-vm' already uses %s, ",
    (DISK_NEW, "running"): "The VM 'new-vm' already uses %s, ",
    (DISK_NEW, "overlay"): "%s is the backing file of another disk image, ",
}


@pytest.mark.usefixtures("xml_backend")
@pytest.mark.parametrize("variant", [VARIANT_MAIN, VARIANT_REMOTE])
@pytest.mark.parametrize(("disk_mode", "user"), list(_NEW_USERS))
def test_bluevm_wizard_create_new_user(monkeypatch, variant, disk_mode, user):
    """
    W1B-1: another program gave the disk a user after the preview. The lists
    of the connection do not show it yet, so Create asks libvirt again
    """
    session = _Session(variant=variant)
    preview = _preview_for(session, disk_mode)
    path = _disk_of(preview)
    if user == "overlay":
        session.pool("default").createXML(
            "<volume><name>top.qcow2</name><capacity>1024</capacity><allocation>0</allocation>"
            "<backingStore><path>%s</path><format type='qcow2'/></backingStore></volume>" % path,
            0,
        )
    else:
        dom = _define_plain(session.conn, "new-vm", _disk_xml(path))
        if user == "running":
            dom.create()
    assert disk_users(session.conn, path) == DiskUsers([], [], False)
    error = _refused(monkeypatch, session, preview)
    assert error.message == _IN_USE
    assert error.details.startswith(_NEW_USERS[disk_mode, user] % path)
    assert "\n" not in error.details


@pytest.mark.usefixtures("xml_backend")
@both_disks
@pytest.mark.parametrize(
    ("owner", "call"),
    [
        (libvirt.virConnect, "listAllDomains"),
        (libvirt.virConnect, "listAllStoragePools"),
        (libvirt.virStoragePool, "listAllVolumes"),
    ],
)
def test_bluevm_wizard_create_no_answer(monkeypatch, disk_mode, owner, call):
    """
    W1B-1: no answer does not mean that nobody uses the disk. Upstream only
    logs an error of these calls, and goes on without the list
    """
    session = _Session()
    preview = _preview_for(session, disk_mode)
    broken = _fail(libvirt_error(message="broken"))
    error = _refused(monkeypatch, session, preview, (owner, call, broken))
    assert error.message == _NO_ANSWER % _disk_of(preview)
    assert error.details == "broken"
    # The preview is still good when libvirt answers
    assert _create(session, preview).name == DEFAULT_VM_NAME


@pytest.mark.usefixtures("xml_backend")
@both_disks
def test_bluevm_wizard_create_missing_file(monkeypatch, disk_mode):
    """
    W1B-2: libvirt still lists a file that was deleted by hand, until its
    pool is refreshed. The error names the file, and the text what to do
    """
    session = _Session()
    preview = _preview_for(session, disk_mode)
    missing = "no storage vol with matching path '%s'" % OTHER_ISO
    describe = libvirt.virStorageVol.XMLDesc

    def broken(vol, *args):
        if vol.path() == OTHER_ISO:
            raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_VOL, missing)
        return describe(vol, *args)

    error = _refused(monkeypatch, session, preview, (libvirt.virStorageVol, "XMLDesc", broken))
    assert error.message == _NO_ANSWER % _disk_of(preview)
    assert error.details == missing


@pytest.mark.usefixtures("xml_backend")
@both_disks
def test_bluevm_wizard_create_after_refresh(monkeypatch, disk_mode):
    """
    POOL-1: after refresh_pools(), which the wizard calls before the summary,
    libvirt does not list a file any more that was deleted by hand
    """
    session = _Session()
    preview = _preview_for(session, disk_mode)
    describe = libvirt.virStorageVol.XMLDesc
    refresh = libvirt.virStoragePool.refresh

    def no_file(vol, *args):
        if vol.path() == OTHER_ISO:
            raise libvirt_error(libvirt.VIR_ERR_NO_STORAGE_VOL)
        return describe(vol, *args)

    def read_folder(pool, flags=0):
        if pool.name() == "isos":
            pool.storageVolLookupByName("other.iso").delete(0)
        return refresh(pool, flags)

    monkeypatch.setattr(libvirt.virStorageVol, "XMLDesc", no_file)
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", read_folder)
    assert _refused(monkeypatch, session, preview).message == _NO_ANSWER % _disk_of(preview)
    refresh_pools(session.conn)
    assert _create(session, preview).name == DEFAULT_VM_NAME


def test_bluevm_wizard_create_search_bug(monkeypatch):
    """A bug in the search is no answer either, and its traceback is in the details"""
    session = _Session()
    preview = session.preview(session.existing())
    bug = _fail(TypeError("synthetic bug"))
    error = _refused(monkeypatch, session, preview, (wizard, "disk_users", bug))
    assert error.message == _NO_ANSWER % EXISTING_DISK
    assert error.details.startswith("Traceback (most recent call last):")
    assert error.details.endswith("TypeError: synthetic bug")


@pytest.mark.usefixtures("xml_backend")
def test_bluevm_wizard_create_pool_moved(monkeypatch):
    """
    W1B-7: the pool got another folder since the preview, so the volume would
    not be at the path that the user confirmed
    """
    session = _Session()
    choices = session.choices(pool_name="isos")
    preview = session.preview(choices)
    assert preview.new_volume.path == "/bluevm-isos/" + NEW_VOLUME
    _move_isos(session)
    error = _refused(monkeypatch, session, preview)
    assert error.message == (
        "The storage pool 'isos' has another folder now. Review the choices and create again."
    )
    assert error.details == ""
    preview = session.preview(choices)
    assert _create(session, preview).volume.path == "/bluevm-moved/" + NEW_VOLUME


def test_bluevm_wizard_create_pool_shrunk(monkeypatch):
    """SAF-05: the growth tick is needed for the free space that the pool has now"""
    session = _Session()
    preview = session.preview(session.choices())
    ticked = session.preview(session.choices(disk_growth_ack=True))
    before = state_snapshot(session.conn)
    state = [libvirt.VIR_STORAGE_POOL_RUNNING, 100 * GIB, 40 * GIB, 60 * GIB]
    monkeypatch.setattr(libvirt.virStoragePool, "info", lambda _pool: state)
    with monkeypatch.context() as patch:
        patch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
        error = _create_error(session, preview)
    assert error.message == "The storage pool has less free space now."
    assert error.details.startswith("The pool 'default' has 60 GiB free")
    assert "Choose at most 40 GiB" in error.details
    assert state_snapshot(session.conn) == before
    assert _create(session, ticked).volume.name == NEW_VOLUME


def test_bluevm_wizard_create_name_taken(monkeypatch):
    """A VM of that name appeared: nothing is made for it, and that VM stays"""
    session = _Session()
    preview = session.preview(session.choices())
    _define_plain(session.conn, DEFAULT_VM_NAME)
    before = state_snapshot(session.conn)
    monkeypatch.setattr(DeviceDisk, "build_vol_install", _never("build_vol_install"))
    error = _create_error(session, preview)
    assert error.message == _FAILED
    assert error.details == "Guest name 'win11-nvidia' is already in use."
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before


@both_disks
def test_bluevm_wizard_create_twice(disk_mode):
    """A second Create from the same preview leaves the first VM and its volume alone"""
    session = _Session()
    preview = _preview_for(session, disk_mode)
    _create(session, preview)
    before = state_snapshot(session.conn)
    error = _create_error(session, preview)
    assert "already in use" in error.details
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before


@pytest.mark.parametrize(
    ("users", "texts"),
    [
        # The VM of the disk was started since the preview
        (DiskUsers(["plain-vm"], ["plain-vm"], False), ["The VM 'plain-vm' is running and uses"]),
        # An overlay on the image was made
        (DiskUsers(["plain-vm"], [], True), ["is the backing file of another disk image"]),
        # Another VM got the disk: the tick was about plain-vm only
        (DiskUsers(["plain-vm", "clone-vm"], [], False), ["The VM 'clone-vm' also uses"]),
        (
            DiskUsers(["busy-vm", "clone-vm"], ["busy-vm"], True),
            ["The VM 'busy-vm' is running", "backing file", "The VM 'clone-vm' also uses"],
        ),
    ],
)
def test_bluevm_wizard_create_disk_got_users(monkeypatch, users, texts):
    """SAF-08: the disk is checked again right before Create"""
    session = _Session()
    preview = session.preview(session.existing(USED_DISK, disk_shared_ack=True))
    assert preview.can_create
    before = state_snapshot(session.conn)
    seen = []

    def found(_conn, path, *, fresh=False):
        seen.append((path, fresh))
        return users

    monkeypatch.setattr(wizard, "disk_users", found)
    monkeypatch.setattr(session.conn, "defineXML", _never("defineXML"))
    error = _create_error(session, preview)
    assert seen == [(USED_DISK, True)]
    assert error.message == _IN_USE
    lines = error.details.split("\n")
    assert len(lines) == len(texts)
    for line, text in zip(lines, texts):
        assert text in line
    assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_disk_users_ticked(monkeypatch):
    """The users that the tick covered do not stop Create; without a tick any user does"""
    session = _Session()
    preview = session.preview(session.existing(USED_DISK, disk_shared_ack=True))
    unticked = session.preview(session.existing(name="second"))
    _create(session, preview)
    assert not _domain_gone(session.conn)
    users = DiskUsers(["plain-vm"], [], False)
    monkeypatch.setattr(wizard, "disk_users", lambda _conn, _path, **_kwargs: users)
    error = _create_error(session, unticked)
    assert "The VM 'plain-vm' also uses %s." % EXISTING_DISK in error.details
    # The preview knew no user, so there was nothing to accept
    unticked.choices.disk_shared_ack = True
    assert "The VM 'plain-vm' also uses" in _create_error(session, unticked).details
    assert _domain_gone(session.conn, "second")


def test_bluevm_wizard_create_checks_ticks():
    """W-D20: Create needs the ticks too, not only a preview that lost its problems"""
    session = _Session()
    growing = session.preview(session.choices(pool_name="small"))
    shared = session.preview(session.existing(USED_DISK))
    before = state_snapshot(session.conn)
    for preview, text in (
        (growing, "The pool 'small' has 50 GiB free"),
        (shared, "The VM 'plain-vm' also uses"),
    ):
        preview.problems.clear()
        error = _create_error(session, preview)
        assert error.details.startswith(text)
        assert error.leftovers == []
        assert state_snapshot(session.conn) == before


def test_bluevm_wizard_create_unexpected_error(monkeypatch):
    """A bug in blueVM is rolled back too, and its traceback is in the details"""
    session = _Session()
    preview = session.preview(session.choices())
    before = state_snapshot(session.conn)
    monkeypatch.setattr(provisioning, "new_record", _fail(TypeError("synthetic bug")))
    error = _create_error(session, preview)
    assert error.message == _FAILED
    assert error.details.startswith("Traceback (most recent call last):")
    assert error.details.endswith("TypeError: synthetic bug")
    assert error.leftovers == []
    assert state_snapshot(session.conn) == before

    # What an operation raises is shown as it is
    monkeypatch.setattr(provisioning, "new_record", _fail(provisioning.RecordError("bad path")))
    assert _create_error(session, preview).details == "bad path"


def test_bluevm_wizard_create_error_details():
    """The details are never None: upstream's dialog would add a traceback"""
    error = CreateError("summary", None)
    assert (error.details, error.leftovers) == ("", [])


###################
# No side effects #
###################


def test_bluevm_wizard_reads_only(tmp_path, monkeypatch):
    """
    T-13: before Create, nothing in libvirt changes and no pool or network
    starts. No pool is refreshed either: only refresh_pools() does that.
    """
    monkeypatch.setattr(DeviceDisk, "check_path_search", staticmethod(_Checker()))
    monkeypatch.setattr(libvirt.virStoragePool, "refresh", _never("virStoragePool.refresh"))
    session = _Session(_host(tmp_path))
    conn = session.conn
    before = state_snapshot(conn)
    defines = [
        counting(conn, name, monkeypatch)
        for name in ("defineXML", "storagePoolDefineXML", "networkDefineXML")
    ]
    gather_host_facts(conn, hostfs=session.hostfs, topology=topo(APU))
    assert state_snapshot(conn) == before
    for choices in (
        session.choices(),
        session.existing(),
        session.existing(BLOCK_VOLUME),
        session.choices(pool_name="offline", pool_uuid="b1e0b000-0000-4000-8000-000000000004"),
        session.choices(pool_name="small", name="busy-vm", gpu_address=None),
    ):
        for page in PAGES:
            session.check(page, choices)
            assert state_snapshot(conn) == before, page
        preview = session.preview(choices)
        if preview.can_create:
            create_confirmation(preview)
        suggest_vm_name(conn)
        assert state_snapshot(conn) == before
    assert [counter.count for counter in defines] == [0, 0, 0]


def test_bluevm_wizard_check_page_builds_no_volume(monkeypatch):
    """T-13: assigning a pool to a StorageVolume would start an inactive pool"""
    session = _Session()
    monkeypatch.setattr(
        StorageVolume, "pool", property(lambda _vol: None, _never("the StorageVolume.pool setter"))
    )
    for choices in (session.choices(), session.choices(pool_name="small"), session.existing()):
        for page in PAGES[:-1]:
            session.check(page, choices)


def test_bluevm_wizard_import_hygiene():
    """The pure module loads neither virtManager nor Gtk"""
    code = (
        "import sys\n"
        "import virtinst.bluevm.wizard\n"
        "bad = [name for name in sys.modules if name == 'virtManager'\n"
        "       or name.startswith('virtManager.') or name == 'gi.repository.Gtk']\n"
        "print(','.join(sorted(bad)))\n"
    )
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""
