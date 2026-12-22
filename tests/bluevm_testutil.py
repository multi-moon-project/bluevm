# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Shared pure helpers of the blueVM Phase 3 tests (provisioning and wizard).
Everything here uses libvirt test-driver URIs and fake host trees under a
temporary directory: no test reads the real host or changes it.
"""

import importlib.util
import os
import shutil

import libvirt
import pytest

from tests import utils

from virtinst import DeviceDisk, diskbackend, xmlbuilder
from virtinst.bluevm.detect import PCIAddress
from virtinst.bluevm.hostfs import HostFS
from virtinst.bluevm.plan import plan_cpus, plan_memory
from virtinst.bluevm.profile import BLUEVM_XMLNS, ProfileOptions
from virtinst.bluevm.provisioning import PROVISIONING_XMLNS
from virtinst.bluevm.topology import HostTopology
from virtinst.xmletree import ETreeAPI
from virtinst.xmllibxml2 import Libxml2API

WIZARD_XML = os.path.join(utils.DATADIR, "testdriver", "bluevm-wizard.xml")
CAPSDIR = os.path.join(utils.DATADIR, "bluevm", "caps")
COMPAREDIR = os.path.join(utils.DATADIR, "bluevm", "compare")
KVM_CAPS = os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64.xml")
KVM_DOMCAPS = os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64-domcaps-latest.xml")

VARIANT_MAIN = "main"
VARIANT_SESSION = "session"
VARIANT_REMOTE = "remote"
VARIANT_NONQEMU = "nonqemu"
# The URI each test connection advertises; None: a plain test:/// URI
_FAKEURIS = {
    VARIANT_MAIN: "qemu:///system",
    VARIANT_SESSION: "qemu:///session",
    VARIANT_REMOTE: "qemu+tls://fakeuri.example.com/system",
    VARIANT_NONQEMU: None,
}

# Objects of bluevm-wizard.xml
HOST_MEMORY_KIB = 32559108
GPU_ADDRESSES = [PCIAddress(0, 1, 0, 0), PCIAddress(0, 1, 0, 1)]
SECOND_GPU_ADDRESSES = [PCIAddress(0, 4, 0, 0), PCIAddress(0, 4, 0, 1)]
IGPU_ADDRESS = PCIAddress(0, 0x0A, 0, 0)
IGPU_AUDIO_ADDRESS = PCIAddress(0, 0x0A, 0, 1)
NVME_ADDRESS = PCIAddress(0, 2, 0, 0)
USB_ADDRESS = PCIAddress(0, 5, 0, 0)
# (vendor, PCI class) of the fixture's PCI functions, as sysfs shows them
PCI_FUNCTIONS = {
    "0000:01:00.0": (0x10DE, 0x030000),
    "0000:01:00.1": (0x10DE, 0x040300),
    "0000:02:00.0": (0x144D, 0x010802),
    "0000:04:00.0": (0x10DE, 0x030000),
    "0000:04:00.1": (0x10DE, 0x040300),
    "0000:05:00.0": (0x1022, 0x0C0330),
    "0000:0a:00.0": (0x1002, 0x030000),
    "0000:0a:00.1": (0x1002, 0x040300),
}
IMAGES = "/bluevm-images/"
WINDOWS_ISO = IMAGES + "Win11_24H2_x64.iso"
VIRTIO_WIN_ISO = IMAGES + "virtio-win.iso"
EXISTING_DISK = IMAGES + "existing.qcow2"
SHARED_DISK = IMAGES + "shared.qcow2"
OTHER_ISO = "/bluevm-isos/other.iso"
BLOCK_VOLUME = "/dev/bluevm-vg/winpart"
STATIC_UUIDS = {
    "plain-vm": "b1e0a000-0000-4000-8000-000000000001",
    "busy-vm": "b1e0a000-0000-4000-8000-000000000002",
    "clone-vm": "b1e0a000-0000-4000-8000-000000000003",
    "win11-recorded": "b1e0a000-0000-4000-8000-000000000011",
    "win11-newer": "b1e0a000-0000-4000-8000-000000000012",
    "win11-norecord": "b1e0a000-0000-4000-8000-000000000013",
    "win11-badrecord": "b1e0a000-0000-4000-8000-000000000014",
    "win11-futurerecord": "b1e0a000-0000-4000-8000-000000000015",
    "win11-mismatch": "b1e0a000-0000-4000-8000-000000000016",
}

_INACTIVE_SECURE = libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE

# Copied from test_bluevm_profile_no_disguise in tests/test_bluevm_profile.py:
# keep in sync
_QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
FORBIDDEN_XPATHS = (
    "./features/kvm",
    "./features/hyperv/vendor_id",
    "./sysinfo",
    "./os/smbios",
    "./os/acpi",
    "./cpu/feature",
    "./cpu/model",
    "./cpu/vendor",
    "./devices/disk/serial",
    "./devices/disk/vendor",
    "./devices/disk/product",
    "./devices/disk/wwn",
    "./devices/hostdev/rom",
    "{%s}commandline" % _QEMU_NS,
    "{%s}override" % _QEMU_NS,
)
FORBIDDEN_TEXT = ("hidden", "vendor_id", "smbios", "sysinfo", "hypervisor", "qemu:")


################
# Connections  #
################


def wizard_uri(variant=VARIANT_MAIN):
    """
    Magic test-driver URI for bluevm-wizard.xml. main advertises
    qemu:///system, session qemu:///session, remote a qemu+tls URI, and
    nonqemu is the plain test:/// file URI.
    """
    uri = "__virtinst_test__test://%s,predictable" % WIZARD_XML
    fakeuri = _FAKEURIS[variant]
    if fakeuri:
        uri += ",fakeuri=%s,caps=%s,domcaps=%s" % (fakeuri, KVM_CAPS, KVM_DOMCAPS)
    return uri


def wizard_conn(variant=VARIANT_MAIN):
    """
    A fresh connection to bluevm-wizard.xml with the pool "offline" and
    the network "isolated" stopped: the test driver loads every pool and
    network of the file active.
    """
    conn = utils.URIs.openconn(wizard_uri(variant))
    conn.storagePoolLookupByName("offline").destroy()
    conn.networkLookupByName("isolated").destroy()
    return conn


def topo(name):
    """HostTopology of tests/data/bluevm/caps/<name>"""
    with open(os.path.join(CAPSDIR, name), encoding="utf-8") as f:
        return HostTopology.from_caps_xml(f.read())


def reference_options(looking_glass=True, **overrides):
    """
    ProfileOptions of the reference choices: GPU 01:00.0/.1, 24 GiB of a
    32,559,108 KiB host, the amd-6c12t-apu topology (10 vCPUs), Looking
    Glass 1920x1080 (or direct mode), the setup display, existing.qcow2 and
    both ISOs.
    """
    values = {
        "setup_display": True,
        "disk_path": EXISTING_DISK,
        "install_iso": WINDOWS_ISO,
        "virtio_win_iso": VIRTIO_WIN_ISO,
        "looking_glass": looking_glass,
    }
    values.update(overrides)
    return ProfileOptions(
        list(GPU_ADDRESSES),
        plan_memory(host_total_kib=HOST_MEMORY_KIB),
        plan_cpus(topo("amd-6c12t-apu.xml")),
        **values,
    )


#####################
# Fake host trees   #
#####################


_DEVDIR = "/sys/bus/pci/devices/"


def meminfo_text(total_kib=HOST_MEMORY_KIB, hugepage_kib=2048):
    """/proc/meminfo text; hugepage_kib=None leaves out Hugepagesize"""
    lines = [
        "MemTotal:       %8d kB" % total_kib,
        "MemFree:        28013520 kB",
        "HugePages_Total:       0",
        "HugePages_Free:        0",
        "HugePages_Rsvd:        0",
        "HugePages_Surp:        0",
    ]
    if hugepage_kib is not None:
        lines.append("Hugepagesize:    %6d kB" % hugepage_kib)
    lines.append("Hugetlb:               0 kB")
    return "\n".join(lines) + "\n"


class FakeHostTree:
    """
    A fake host tree under ``root``, read through ``hostfs``
    (HostFS(root)): /proc/meminfo, the free and reserved huge pages of
    one page size (hugepage_kib=None leaves Hugepagesize out of meminfo),
    and PCI devices with a vendor, a class, a driver link and a boot_vga
    file. Modelled on _FakeHost of test_bluevm_hostcheck.py.
    """

    def __init__(self, root, free_pages=0, resv_pages=0, hugepage_kib=2048):
        self.root = str(root)
        self.hostfs = HostFS(self.root)
        self.write("/proc/meminfo", meminfo_text(hugepage_kib=hugepage_kib))
        self.hugepages(free_pages, resv_pages, hugepage_kib or 2048)

    def path(self, hostpath):
        return os.path.join(self.root, hostpath.lstrip("/"))

    def write(self, hostpath, text=""):
        path = self.path(hostpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def mkdir(self, hostpath):
        os.makedirs(self.path(hostpath), exist_ok=True)

    def remove(self, hostpath):
        path = self.path(hostpath)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)

    def hugepages(self, free, resv=0, size_kib=2048):
        base = "/sys/kernel/mm/hugepages/hugepages-%dkB/" % size_kib
        self.write(base + "free_hugepages", "%d\n" % free)
        self.write(base + "resv_hugepages", "%d\n" % resv)

    def pci_device(self, address, pci_class=None, driver=None, boot_vga=None, vendor=None):
        """
        Create the sysfs directory of a PCI function with its class and
        vendor files, its driver link (None or "": no driver) and its
        boot_vga file (None: no file).
        """
        devdir = _DEVDIR + str(address)
        self.mkdir(devdir)
        if pci_class is not None:
            self.write(devdir + "/class", "0x%06x\n" % pci_class)
        if vendor is not None:
            self.write(devdir + "/vendor", "0x%04x\n" % vendor)
        link = self.path(devdir + "/driver")
        if os.path.lexists(link):
            os.unlink(link)
        if driver:
            os.symlink("../../../bus/pci/drivers/" + driver, link)
        if os.path.exists(self.path(devdir + "/boot_vga")):
            self.remove(devdir + "/boot_vga")
        if boot_vga is not None:
            self.write(devdir + "/boot_vga", boot_vga + "\n")

    def fixture_device(self, address, driver=None, boot_vga=None):
        """pci_device() with the vendor and class of PCI_FUNCTIONS[address]"""
        vendor, pci_class = PCI_FUNCTIONS[address]
        self.pci_device(PCIAddress.from_string(address), pci_class, driver, boot_vga, vendor)


class RecordingHostFS:
    """A HostFS stand-in that records every call and reads nothing"""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return record


#####################
# XML backends      #
#####################


def _xml_backends():
    """virtinst's XML backends: etree, and libxml2 where its bindings exist"""
    backends = [ETreeAPI]
    if importlib.util.find_spec("libxml2"):
        backends.append(Libxml2API)
    return backends


@pytest.fixture(name="xml_backend", params=_xml_backends(), ids=lambda api: api.__name__)
def xml_backend_fixture(request, monkeypatch):
    """
    xml_backend: run the test with each XML backend, as
    VIRTINST_XML_BACKEND would pick it (copied from test_bluevm_profile.py).
    """
    monkeypatch.setattr(xmlbuilder, "XMLAPI", request.param)
    return request.param


#####################
# Wrappers          #
#####################


def libvirt_error(code=libvirt.VIR_ERR_INTERNAL_ERROR, message="synthetic test failure"):
    """A libvirtError with ``code``, as libvirt raises it"""
    error = libvirt.libvirtError(message)
    error.err = (code, libvirt.VIR_FROM_NONE, message, libvirt.VIR_ERR_ERROR, None, None, None)
    return error


class RecordingDomain:
    """
    Wraps a test-driver virDomain and records the calls of RECORDED as
    (name, *args). A name in ``fail`` raises its error instead of calling
    libvirt. A name in ``accept`` succeeds with the nearest operation the
    test driver supports, whatever the flags: createWithFlags() runs
    create() and undefineFlags() runs undefine(). Everything else goes to
    the wrapped domain.
    """

    RECORDED = ("create", "createWithFlags", "destroy", "undefine", "undefineFlags", "setMetadata")

    def __init__(self, dom, accept=(), fail=None):
        self.dom = dom
        self.accept = set(accept)
        self.fail = dict(fail or {})
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self.dom, name)
        if name not in self.RECORDED:
            return attr

        def call(*args):
            self.calls.append((name,) + args)
            if name in self.fail:
                raise self.fail[name]
            if name in self.accept:
                if name == "createWithFlags":
                    return self.dom.create()
                if name == "undefineFlags":
                    return self.dom.undefine()
            return attr(*args)

        return call

    def names(self):
        return [call[0] for call in self.calls]


class FailingDomain(RecordingDomain):
    """A RecordingDomain whose ``method`` raises ``error`` (a libvirtError)"""

    def __init__(self, dom, method, error=None):
        RecordingDomain.__init__(self, dom, fail={method: error or libvirt_error()})


class Counter:
    """The calls a counting() wrapper saw, as argument tuples"""

    def __init__(self):
        self.calls = []

    @property
    def count(self):
        return len(self.calls)


def counting(obj, name, monkeypatch=None):
    """
    Replace ``obj.name`` with a wrapper that counts its calls and calls the
    original. With ``monkeypatch`` the change is undone after the test.
    """
    original = getattr(obj, name)
    counter = Counter()

    def wrapper(*args, **kwargs):
        counter.calls.append(args)
        return original(*args, **kwargs)

    if monkeypatch is not None:
        monkeypatch.setattr(obj, name, wrapper)
    else:
        setattr(obj, name, wrapper)
    return counter


#####################
# State snapshots   #
#####################


def _metadata_or_none(dom, namespace):
    try:
        return dom.metadata(
            libvirt.VIR_DOMAIN_METADATA_ELEMENT, namespace, libvirt.VIR_DOMAIN_AFFECT_CURRENT
        )
    except libvirt.libvirtError as e:
        if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN_METADATA:
            return None
        raise


def state_snapshot(conn):
    """
    The libvirt state that blueVM must not change by reading: pools
    (active, autostart, persistent, volume names), networks (active) and
    domains (name, SECURE inactive XML, both metadata namespaces, active,
    persistent).
    """
    pools = {}
    for pool in conn.listAllStoragePools():
        active = bool(pool.isActive())
        volumes = sorted(vol.name() for vol in pool.listAllVolumes()) if active else None
        pools[pool.name()] = (active, bool(pool.autostart()), bool(pool.isPersistent()), volumes)
    networks = {net.name(): bool(net.isActive()) for net in conn.listAllNetworks()}
    domains = {}
    for dom in conn.listAllDomains():
        domains[dom.UUIDString()] = (
            dom.name(),
            dom.XMLDesc(_INACTIVE_SECURE),
            _metadata_or_none(dom, BLUEVM_XMLNS),
            _metadata_or_none(dom, PROVISIONING_XMLNS),
            bool(dom.isActive()),
            bool(dom.isPersistent()),
        )
    return {"pools": pools, "networks": networks, "domains": domains}


def forbid_real_access(monkeypatch):
    """
    Make upstream's path access check and fix fail the test: they read the
    real filesystem (os.stat, getfacl) or change it (setfacl, chmod).
    """

    def fail(*args, **kwargs):
        pytest.fail("A test reached the real path access check or fix: %r %r" % (args, kwargs))

    monkeypatch.setattr(DeviceDisk, "check_path_search", staticmethod(fail))
    monkeypatch.setattr(DeviceDisk, "fix_path_search", staticmethod(fail))
    monkeypatch.setattr(diskbackend, "set_dirs_searchable", fail)
    monkeypatch.setattr(diskbackend, "is_path_searchable", fail)
