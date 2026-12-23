# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import collections
import os

import pytest

from virtinst import NodeDevice
from virtinst import xmlutil
from virtinst.bluevm import detect
from virtinst.bluevm.detect import PCIAddress
from virtinst.bluevm.hostfs import HostFS
from virtinst.domcapabilities import DomainCapabilities

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

# Options that make a test-driver URI look like a local KVM host, as in
# utils.URIs.kvm_x86
_KVM_OPTS = ",fakeuri=qemu:///system,caps=%s,domcaps=%s" % (
    os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64.xml"),
    os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64-domcaps-latest.xml"),
)

_GPU_FIXTURE_ADDRESSES = [
    "0000:00:00.0",
    "0000:00:01.0",
    "0000:00:02.0",
    "0000:00:1c.0",
    "0000:00:1c.4",
    "0000:01:00.0",
    "0000:01:00.1",
    "0000:04:00.0",
    "0000:04:00.1",
    "0000:05:00.0",
]

_USB_XML = """<device>
  <name>usb_usb1</name>
  <parent>pci_0000_05_00_0</parent>
  <capability type='usb_device'>
    <bus>1</bus>
    <device>1</device>
    <product id='0x0002'>2.0 root hub</product>
    <vendor id='0x1d6b'>Linux Foundation</vendor>
  </capability>
</device>
"""

_MDEV_XML = """<device>
  <name>mdev_4b20d080_1b54_4048_85b3_a6a62d165c01</name>
  <parent>pci_0000_00_02_0</parent>
  <capability type='mdev'>
    <type id='i915-GVTg_V5_4'/>
    <iommuGroup number='12'/>
  </capability>
</device>
"""


def _uri(driverxml, extra=""):
    """Magic test-driver URI for tests/data/testdriver/<driverxml>"""
    # Same template as tests/utils.py, where it is a local variable
    path = os.path.join(utils.DATADIR, "testdriver", driverxml)
    return "__virtinst_test__test://%s,predictable%s" % (path, extra)


def _addr(text):
    return PCIAddress.from_string(text)


def _addrs(*texts):
    return [_addr(text) for text in texts]


def _pci_xml(
    address,
    vendor="0x10de",
    product="0x2b10",
    pci_class="0x030000",
    group=None,
    members=None,
    driver=None,
    bridge=False,
):
    """
    PCI node device XML in libvirt's layout. pci_class and group are
    written verbatim and None leaves the element out. members defaults to
    the device itself when a group is given.
    """
    addr = _addr(address)
    lines = ["<device>", "  <name>%s</name>" % addr.nodedev_name, "  <parent>computer</parent>"]
    if driver:
        lines += ["  <driver>", "    <name>%s</name>" % driver, "  </driver>"]
    lines.append("  <capability type='pci'>")
    if pci_class is not None:
        lines.append("    <class>%s</class>" % pci_class)
    lines += [
        "    <domain>%d</domain>" % addr.domain,
        "    <bus>%d</bus>" % addr.bus,
        "    <slot>%d</slot>" % addr.slot,
        "    <function>%d</function>" % addr.function,
        "    <product id='%s'>Test Product</product>" % product,
        "    <vendor id='%s'>Test Vendor</vendor>" % vendor,
    ]
    if bridge:
        lines.append("    <capability type='pci-bridge'/>")
    if group is not None:
        lines.append("    <iommuGroup number='%s'>" % group)
        for member in _addrs(*(members if members is not None else [address])):
            lines.append(
                "      <address domain='0x%04x' bus='0x%02x' slot='0x%02x' function='0x%x'/>"
                % member
            )
        lines.append("    </iommuGroup>")
    lines += ["  </capability>", "</device>", ""]
    return "\n".join(lines)


def _info(address, conn=None, **kwargs):
    return detect.pci_device_from_xml(conn, _pci_xml(address, **kwargs))


def _testconn():
    """A test-driver connection: libvirt's test driver drops <driver>"""
    return utils.URIs.openconn(_uri("bluevm-gpu.xml"))


def _devices(*infos):
    return {info.address: info for info in infos}


def _summary(gpus):
    return [(str(gpu.address), gpu.kind, gpu.iommu_status) for gpu in gpus]


def _problems(problems):
    return [(problem.address, problem.code, problem.device, problem.group) for problem in problems]


def _write(root, hostpath, text):
    path = os.path.join(str(root), hostpath.lstrip("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


##############
# PCIAddress #
##############


def test_pci_address_from_string():
    assert PCIAddress.from_string("0000:01:00.0") == (0, 1, 0, 0)
    assert PCIAddress.from_string("01:00.1") == (0, 1, 0, 1)
    assert PCIAddress.from_string(" 0000:0A:1f.7\n") == (0, 0x0A, 0x1F, 7)
    assert PCIAddress.from_string("10000:e0:00.0") == (0x10000, 0xE0, 0, 0)

    addr = PCIAddress.from_string("0000:01:00.1")
    assert isinstance(addr, PCIAddress)
    assert (addr.domain, addr.bus, addr.slot, addr.function) == (0, 1, 0, 1)

    bad = [
        None,
        1,
        (0, 1, 0, 0),
        "",
        "garbage",
        "01:00",
        "0000:01:00",
        "0000:01:00.8",
        "0000:01:20.0",
        "0000:001:00.0",
        "0x01:00.0",
        "01:00.0.0",
        "01-00.0",
        "0000:01:00.0 extra",
        "pci_0000_01_00_0",
    ]
    for text in bad:
        with pytest.raises(ValueError, match="Invalid PCI address"):
            PCIAddress.from_string(text)


def test_pci_address_format():
    gpu = PCIAddress(0, 1, 0, 0)
    assert str(gpu) == "0000:01:00.0"
    assert gpu.nodedev_name == "pci_0000_01_00_0"
    assert gpu.slot_key == (0, 1, 0)
    assert gpu.hostdev_attrs() == {
        "domain": "0x0000",
        "bus": "0x01",
        "slot": "0x00",
        "function": "0x0",
    }

    port = PCIAddress(0, 0, 0x1C, 4)
    assert str(port) == "0000:00:1c.4"
    assert port.nodedev_name == "pci_0000_00_1c_4"
    assert port.slot_key == (0, 0, 0x1C)
    assert port.hostdev_attrs() == {
        "domain": "0x0000",
        "bus": "0x00",
        "slot": "0x1c",
        "function": "0x4",
    }

    for addr in [gpu, port, PCIAddress(0x10000, 0xE0, 0x1F, 7)]:
        assert PCIAddress.from_string(str(addr)) == addr

    # Bus order, usable as dict keys, no per-instance __dict__
    unsorted = _addrs("04:00.0", "00:1c.0", "01:00.1", "01:00.0")
    assert sorted(unsorted) == _addrs("00:1c.0", "01:00.0", "01:00.1", "04:00.0")
    assert {gpu: "gpu"}[PCIAddress(0, 1, 0, 0)] == "gpu"
    assert not hasattr(gpu, "__dict__")


def test_pci_address_from_nodedev_and_address():
    xml = _pci_xml("0000:05:00.0", group=5, members=["00:1c.4", "05:00.0"])
    dev = detect.BlueVMPCIDevice(None, xml)
    assert PCIAddress.from_nodedev(dev) == (0, 5, 0, 0)
    members = [PCIAddress.from_address(child) for child in dev.iommu_group_addresses]
    assert members == _addrs("00:1c.4", "05:00.0")

    # Plain upstream NodeDevice objects work too; libvirt prints decimal,
    # 0x-prefixed text is read as hex like upstream nodedev.py does
    assert PCIAddress.from_nodedev(NodeDevice(None, xml)) == (0, 5, 0, 0)
    hexbus = xml.replace("<bus>5</bus>", "<bus>0x05</bus>")
    assert PCIAddress.from_nodedev(NodeDevice(None, hexbus)) == (0, 5, 0, 0)

    # Missing or invalid fields
    nofunction = xml.replace("    <function>0</function>\n", "")
    assert PCIAddress.from_nodedev(NodeDevice(None, nofunction)) is None
    badbus = xml.replace("<bus>5</bus>", "<bus>five</bus>")
    assert PCIAddress.from_nodedev(NodeDevice(None, badbus)) is None

    # is_int leaves bad attribute values as raw strings
    dev = detect.BlueVMPCIDevice(None, xml.replace("bus='0x05'", "bus='zz'"))
    assert dev.iommu_group_addresses[1].bus == "zz"
    assert PCIAddress.from_address(dev.iommu_group_addresses[1]) is None
    dev = detect.BlueVMPCIDevice(None, xml.replace(" function='0x4'", ""))
    assert dev.iommu_group_addresses[0].function is None
    assert PCIAddress.from_address(dev.iommu_group_addresses[0]) is None

    # Invalid member addresses are left out of PCIDeviceInfo.iommu_members
    info = detect.pci_device_from_xml(None, xml.replace("bus='0x05'", "bus='zz'"))
    assert info.iommu_members == _addrs("00:1c.4")


#####################################
# BlueVMPCIDevice and PCIDeviceInfo #
#####################################


def test_bluevm_pci_device_properties():
    xml = _pci_xml("0000:01:00.0", group=14, members=["01:00.0", "01:00.1"], driver="vfio-pci")
    dev = detect.BlueVMPCIDevice(None, xml)
    assert dev.pci_class == 0x030000
    assert dev.iommu_group == 14
    assert dev.driver_name == "vfio-pci"
    assert [(a.domain, a.bus, a.slot, a.function) for a in dev.iommu_group_addresses] == [
        (0, 1, 0, 0),
        (0, 1, 0, 1),
    ]
    # Inherited upstream fields
    assert dev.name == "pci_0000_01_00_0"
    assert dev.vendor_id == "0x10de"
    assert dev.device_type == "pci"

    bare = detect.BlueVMPCIDevice(None, _pci_xml("0000:01:00.0", pci_class=None))
    assert bare.pci_class is None
    assert bare.iommu_group is None
    assert bare.driver_name is None
    assert len(bare.iommu_group_addresses) == 0
    info = detect.pci_device_from_xml(None, bare.get_xml())
    assert info.driver is None
    assert info.iommu_members == []


def test_driver_known():
    # Without a connection the XML counts as real libvirt output, where a
    # missing <driver> means that the device has no driver
    info = _info("0000:05:00.0", pci_class="0x0c0330")
    assert (info.driver, info.driver_known) == (None, True)
    info = _info("0000:05:00.0", pci_class="0x0c0330", driver="vfio-pci")
    assert (info.driver, info.driver_known) == ("vfio-pci", True)

    # libvirt's test driver drops <driver>: there no <driver> means unknown
    conn = _testconn()
    info = _info("0000:05:00.0", conn=conn, pci_class="0x0c0330")
    assert (info.driver, info.driver_known) == (None, False)
    info = _info("0000:05:00.0", conn=conn, pci_class="0x0c0330", driver="xhci_hcd")
    assert (info.driver, info.driver_known) == ("xhci_hcd", True)

    # A driver lookup that knows the device wins over <driver>; "" means
    # "no driver" and None means that the lookup knows nothing
    xml = _pci_xml("0000:05:00.0", pci_class="0x0c0330", driver="xhci_hcd")
    lookups = [
        (lambda ignore: "vfio-pci", ("vfio-pci", True)),
        (lambda ignore: "", (None, True)),
        (lambda ignore: None, ("xhci_hcd", True)),
    ]
    for lookup, expected in lookups:
        info = detect.pci_device_from_xml(conn, xml, driver_lookup=lookup)
        assert (info.driver, info.driver_known) == expected
    xml = _pci_xml("0000:05:00.0", pci_class="0x0c0330")
    info = detect.pci_device_from_xml(conn, xml, driver_lookup=lambda ignore: "")
    assert (info.driver, info.driver_known) == (None, True)
    info = detect.pci_device_from_xml(conn, xml, driver_lookup=lambda ignore: None)
    assert (info.driver, info.driver_known) == (None, False)

    # Hand-built snapshots: a driver name is always known
    addr = _addr("05:00.0")
    assert not detect.PCIDeviceInfo("usb", addr).driver_known
    assert detect.PCIDeviceInfo("usb", addr, driver_known=True).driver_known
    assert detect.PCIDeviceInfo("usb", addr, driver="xhci_hcd").driver_known


def test_is_int_values():
    # is_int reads 0x-prefixed text as hex and any other text as decimal
    xml = _pci_xml("0000:01:00.0", pci_class="196608", group="0x0e")
    dev = detect.BlueVMPCIDevice(None, xml)
    assert dev.pci_class == 0x030000
    assert dev.iommu_group == 14
    info = detect.pci_device_from_xml(None, xml)
    assert info.pci_class == 0x030000
    assert info.iommu_group == 14

    # Bad values come back from is_int as raw strings: PCIDeviceInfo has None
    xml = _pci_xml("0000:01:00.0", pci_class="VGA", group="first")
    dev = detect.BlueVMPCIDevice(None, xml)
    assert dev.pci_class == "VGA"
    assert dev.iommu_group == "first"
    info = detect.pci_device_from_xml(None, xml)
    assert info.pci_class is None
    assert info.iommu_group is None
    assert info.iommu_members == _addrs("01:00.0")
    assert not info.is_display

    # Out of range
    info = _info("0000:01:00.0", pci_class="0x1000000", group="-1")
    assert info.pci_class is None
    assert info.iommu_group is None

    # Vendor and product ids
    info = _info("0000:01:00.0", vendor="nvidia", product="0x10000")
    assert info.vendor_id is None
    assert info.product_id is None
    assert detect.classify_gpu(info) == detect.GPU_OTHER


def test_pci_device_from_xml():
    members = ["01:00.1", "00:01.0", "01:00.0", "01:00.0"]
    xml = _pci_xml(
        "0000:01:00.1",
        product="0x2b11",
        pci_class="0x040300",
        group=1,
        members=members,
        driver="snd_hda_intel",
    )
    info = detect.pci_device_from_xml(None, xml)
    assert info.name == "pci_0000_01_00_1"
    assert info.address == PCIAddress(0, 1, 0, 1)
    assert info.vendor_id == detect.VENDOR_NVIDIA
    assert info.product_id == 0x2B11
    assert info.vendor_name == "Test Vendor"
    assert info.product_name == "Test Product"
    assert info.pci_class == 0x040300
    assert info.iommu_group == 1
    # Sorted, without duplicates
    assert info.iommu_members == _addrs("00:01.0", "01:00.0", "01:00.1")
    assert info.driver == "snd_hda_intel"
    assert not info.bridge_header
    assert not info.is_display
    assert not info.is_bridge
    assert detect.classify_gpu(info) is None
    assert repr(info) == "<PCIDeviceInfo 0000:01:00.1 pci_0000_01_00_1 class=0x040300 group=1>"

    # Not PCI devices: mdevs carry an IOMMU group but are not PCI functions
    assert detect.pci_device_from_xml(None, _USB_XML) is None
    assert detect.pci_device_from_xml(None, _MDEV_XML) is None

    # A PCI device without a complete address
    noslot = _pci_xml("0000:01:00.0").replace("    <slot>0</slot>\n", "")
    assert detect.pci_device_from_xml(None, noslot) is None

    # Without a <product> element
    noproduct = _pci_xml("0000:01:00.0").replace(
        "    <product id='0x2b10'>Test Product</product>\n", ""
    )
    info = detect.pci_device_from_xml(None, noproduct)
    assert info.product_id is None
    assert info.product_name is None
    assert info.vendor_id == detect.VENDOR_NVIDIA


class _NodedevConn:
    """Stand-in for a real (not test-driver) connection with node devices"""

    def __init__(self, *xmls):
        self._nodedevs = [NodeDevice(None, xml) for xml in xmls]

    def fetch_all_nodedevs(self):
        return self._nodedevs[:]

    def is_test(self):
        return False

    def is_really_test(self):
        return False


def test_read_pci_devices_skips():
    gpu = _pci_xml("0000:01:00.0", group=1)
    # Same address under another name: the first device wins
    duplicate = gpu.replace("pci_0000_01_00_0", "pci_10de_2b10")
    noslot = _pci_xml("0000:02:00.0").replace("    <slot>0</slot>\n", "")
    igpu = _pci_xml("0000:00:02.0", vendor="0x8086", product="0x0b12")
    conn = _NodedevConn(_USB_XML, duplicate, _MDEV_XML, noslot, gpu, igpu)

    devices = detect.read_pci_devices(conn)
    assert list(devices) == _addrs("00:02.0", "01:00.0")
    assert devices[_addr("01:00.0")].name == "pci_10de_2b10"
    assert _summary(detect.find_gpus(conn)) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_NONE),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
    ]


def test_class_lookup_fallback():
    calls = []

    def lookup(address):
        calls.append(address)
        return 0x030000

    xml = _pci_xml("0000:04:00.0", pci_class=None)
    info = detect.pci_device_from_xml(None, xml)
    assert info.pci_class is None
    assert detect.classify_gpu(info) is None

    info = detect.pci_device_from_xml(None, xml, lookup)
    assert calls == _addrs("04:00.0")
    assert info.pci_class == 0x030000
    assert detect.classify_gpu(info) == detect.GPU_NVIDIA

    # A valid <class> wins and the lookup is not called
    del calls[:]
    audio = _pci_xml("0000:04:00.1", pci_class="0x040300")
    assert detect.pci_device_from_xml(None, audio, lookup).pci_class == 0x040300
    assert not calls

    # An invalid <class> counts as missing
    invalid = _pci_xml("0000:04:00.0", pci_class="VGA")
    assert detect.pci_device_from_xml(None, invalid, lookup).pci_class == 0x030000
    assert calls == _addrs("04:00.0")

    # Lookups that know nothing, or return junk
    assert detect.pci_device_from_xml(None, xml, lambda ignore: None).pci_class is None
    assert detect.pci_device_from_xml(None, xml, lambda ignore: "0x030000").pci_class is None
    assert detect.pci_device_from_xml(None, xml, lambda ignore: 0x1000000).pci_class is None


def test_sysfs_class_lookup(tmp_path):
    devdir = "/sys/bus/pci/devices/"
    _write(tmp_path, devdir + "0000:04:00.0/class", "0x030000\n")
    _write(tmp_path, devdir + "0000:05:00.0/class", "0c0330")
    _write(tmp_path, devdir + "0000:06:00.0/class", "unknown\n")
    _write(tmp_path, devdir + "0000:07:00.0/class", "")
    _write(tmp_path, devdir + "0000:08:00.0/class", "0x1000000")

    lookup = detect.sysfs_class_lookup(HostFS(str(tmp_path)))
    assert lookup(_addr("04:00.0")) == 0x030000
    assert lookup(_addr("05:00.0")) == 0x0C0330
    assert lookup(_addr("06:00.0")) is None
    assert lookup(_addr("07:00.0")) is None
    assert lookup(_addr("08:00.0")) is None
    assert lookup(_addr("09:00.0")) is None


def test_sysfs_driver_lookup(tmp_path):
    devdir = tmp_path / "sys" / "bus" / "pci" / "devices"
    for address in ("0000:01:00.0", "0000:05:00.0"):
        (devdir / address).mkdir(parents=True)
    (devdir / "0000:01:00.0" / "driver").symlink_to("../../../bus/pci/drivers/vfio-pci")
    lookup = detect.sysfs_driver_lookup(HostFS(str(tmp_path)))
    assert lookup(_addr("01:00.0")) == "vfio-pci"
    # Listed in sysfs without a driver link: no driver
    assert lookup(_addr("05:00.0")) == ""
    # Not in sysfs: the lookup knows nothing
    assert lookup(_addr("09:00.0")) is None

    # On a test-driver connection the sysfs data makes the driver known
    conn = _testconn()
    xml = _pci_xml("0000:05:00.0", pci_class="0x0c0330")
    info = detect.pci_device_from_xml(conn, xml, driver_lookup=lookup)
    assert (info.driver, info.driver_known) == (None, True)


def test_classify_gpu():
    cases = [
        ({"vendor": "0x10de", "pci_class": "0x030000"}, detect.GPU_NVIDIA),
        # 3D controller, for example a compute card without display outputs
        ({"vendor": "0x10de", "pci_class": "0x030200"}, detect.GPU_NVIDIA),
        ({"vendor": "0x8086", "pci_class": "0x030000"}, detect.GPU_IGPU),
        # AMD iGPU, also with the "other display controller" subclass
        ({"vendor": "0x1002", "pci_class": "0x030000"}, detect.GPU_IGPU),
        ({"vendor": "0x1002", "pci_class": "0x038000"}, detect.GPU_IGPU),
        # Another vendor, for example a server BMC display
        ({"vendor": "0x1a03", "pci_class": "0x030000"}, detect.GPU_OTHER),
        # Not display devices
        ({"vendor": "0x10de", "pci_class": "0x040300"}, None),
        ({"vendor": "0x8086", "pci_class": "0x060400"}, None),
        ({"vendor": "0x1b21", "pci_class": "0x0c0330"}, None),
        ({"vendor": "0x10de", "pci_class": None}, None),
    ]
    for kwargs, expected in cases:
        assert detect.classify_gpu(_info("0000:01:00.0", **kwargs)) == expected, kwargs
    assert detect.VENDOR_AMD == 0x1002
    assert detect.VENDOR_INTEL == 0x8086


def test_is_bridge():
    assert _info("0000:00:01.0", vendor="0x8086", pci_class="0x060400", bridge=True).is_bridge
    # The class or the bridge header alone is enough
    assert _info("0000:00:01.0", vendor="0x8086", pci_class="0x060400").is_bridge
    header_only = _info("0000:00:01.0", vendor="0x8086", pci_class=None, bridge=True)
    assert header_only.bridge_header
    assert header_only.is_bridge
    # Host and ISA bridges are not PCI-to-PCI bridges
    host_bridge = _info("0000:00:00.0", vendor="0x8086", pci_class="0x060000")
    assert not host_bridge.is_bridge
    assert host_bridge.is_host_bridge
    isa = _info("0000:00:1f.0", vendor="0x8086", pci_class="0x060100")
    assert not isa.is_bridge
    assert not isa.is_host_bridge
    assert not _info("0000:00:1f.0", vendor="0x8086", pci_class=None).is_bridge
    assert not _info("0000:00:1f.0", vendor="0x8086", pci_class=None).is_host_bridge
    assert not header_only.is_host_bridge


def test_is_host_usb():
    # The interfaces UHCI, OHCI, EHCI, xHCI and USB4. The next boot gives the
    # controller to the host again, also from pci-stub or from no driver.
    for pci_class in (0x0C0300, 0x0C0310, 0x0C0320, 0x0C0330, 0x0C0340):
        for driver in ("xhci_hcd", "pci-stub", "", None):
            assert detect.is_host_usb(pci_class, driver), (hex(pci_class), driver)
        assert not detect.is_host_usb(pci_class, "vfio-pci")
    # The other functions of such a card, two serial buses, no class at all
    for pci_class in (0x030000, 0x040300, 0x0C8000, 0x0C0010, 0x0C0500, 0x000C03, None):
        assert not detect.is_host_usb(pci_class, "xhci_hcd"), pci_class


def test_has_host_usb(tmp_path):
    def gpu(conn=None, address="0000:01:00.2", **kwargs):
        controller = _info(address, conn, pci_class="0x0c0330", **kwargs)
        display = _info("0000:01:00.0", conn, driver="vfio-pci")
        return detect.gpus_from_devices(_devices(display, controller))[0]

    for driver in ("xhci_hcd", "pci-stub", None):
        assert gpu(driver=driver).has_host_usb is True
        assert gpu(driver=driver, address="0000:01:00.7").has_host_usb is True
        # In the next slot
        assert gpu(driver=driver, address="0000:01:01.2").has_host_usb is False
    assert gpu(driver="vfio-pci").has_host_usb is False
    # libvirt's test driver does not tell the driver
    assert gpu(_testconn()).has_host_usb is False

    # The reference computer: the RTX has no such controller, but two are in
    # the slot of the integrated graphics
    conn = utils.URIs.openconn(_uri("bluevm-b550.xml"))
    assert [gpu.has_host_usb for gpu in detect.find_gpus(conn)] == [False, False]
    _write(tmp_path, "/sys/bus/pci/devices/0000:07:00.3/class", "0x0c0330")
    lookup = detect.sysfs_driver_lookup(HostFS(str(tmp_path)))
    gpus = detect.find_gpus(conn, driver_lookup=lookup)
    assert [(gpu.kind, gpu.has_host_usb) for gpu in gpus] == [
        (detect.GPU_NVIDIA, False),
        (detect.GPU_IGPU, True),
    ]


################
# assess_iommu #
################


def test_assess_iommu_ready_with_bridge():
    members = ["00:01.0", "01:00.0", "01:00.1"]
    gpu = _info("0000:01:00.0", group=1, members=members)
    audio = _info("0000:01:00.1", pci_class="0x040300", group=1, members=members)
    port = _info(
        "0000:00:01.0", vendor="0x8086", pci_class="0x060400", group=1, members=members, bridge=True
    )
    assert detect.assess_iommu([audio, gpu], _devices(gpu, audio, port)) == (
        detect.IOMMU_READY,
        [],
    )

    # A bridge without <class> is still known by its header type
    port = _info(
        "0000:00:01.0", vendor="0x8086", pci_class=None, group=1, members=members, bridge=True
    )
    assert detect.assess_iommu([gpu, audio], _devices(gpu, audio, port)) == (
        detect.IOMMU_READY,
        [],
    )

    # Slot functions in separate groups, each group clean
    gpu = _info("0000:01:00.0", group=14, members=["01:00.0"])
    audio = _info("0000:01:00.1", pci_class="0x040300", group=15, members=["01:00.1"])
    assert detect.assess_iommu([gpu, audio], _devices(gpu, audio)) == (detect.IOMMU_READY, [])


def test_assess_iommu_foreign_and_unknown():
    members = ["00:01.0", "01:00.0", "01:00.1", "02:00.0", "03:00.0", "06:00.0"]
    gpu = _info("0000:01:00.0", group=1, members=members)
    audio = _info("0000:01:00.1", pci_class="0x040300", group=1, members=members)
    port = _info("0000:00:01.0", vendor="0x8086", pci_class="0x060400", bridge=True)
    nvme = _info(
        "0000:02:00.0",
        vendor="0x144d",
        pci_class="0x010802",
        group=1,
        members=members,
        driver="nvme",
    )
    noclass = _info("0000:06:00.0", vendor="0x1b21", pci_class=None, group=1, members=members)
    # 03:00.0 is a group member that libvirt does not report
    devices = _devices(gpu, audio, port, nvme, noclass)

    status, problems = detect.assess_iommu([gpu, audio], devices)
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [
        (_addr("02:00.0"), detect.PROBLEM_FOREIGN, nvme, 1),
        (_addr("03:00.0"), detect.PROBLEM_UNKNOWN, None, 1),
        (_addr("06:00.0"), detect.PROBLEM_UNKNOWN, noclass, 1),
    ]
    assert repr(problems[0]) == "<IOMMUProblem foreign 0000:02:00.0 group=1>"
    assert [problem.blocking for problem in problems] == [True, True, True]

    # Only the second group of the slot is shared
    gpu = _info("0000:01:00.0", group=14, members=["01:00.0"])
    audio = _info("0000:01:00.1", pci_class="0x040300", group=15, members=["01:00.1", "02:00.0"])
    status, problems = detect.assess_iommu([gpu, audio], _devices(gpu, audio, nvme))
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("02:00.0"), detect.PROBLEM_FOREIGN, nvme, 15)]


def _amd_assess(*peers, conn=None):
    """
    assess_iommu() for an AMD-style GPU slot 09:00 in IOMMU group 13, which
    also holds the GPP bridge 00:03.1 and the PCIDeviceInfo ``peers``
    """
    members = ["00:03.1", "09:00.0", "09:00.1"] + [str(peer.address) for peer in peers]
    kwargs = {"conn": conn, "group": 13, "members": members}
    gpu = _info("0000:09:00.0", driver="nvidia", **kwargs)
    audio = _info("0000:09:00.1", pci_class="0x040300", **kwargs)
    gpp = _info("0000:00:03.1", vendor="0x1022", pci_class="0x060400", bridge=True, **kwargs)
    return detect.assess_iommu([gpu, audio], _devices(gpu, audio, gpp, *peers))


def test_group_peer_role():
    conn = _testconn()
    usb = {"vendor": "0x1b21", "pci_class": "0x0c0330"}
    host_bridge = {"vendor": "0x1022", "pci_class": "0x060000"}
    cases = [
        # Bridges stay with the host, whatever their driver
        (_info("0000:00:03.1", pci_class="0x060400", driver="pcieport"), detect.PEER_BRIDGE),
        (_info("0000:00:03.1", pci_class=None, bridge=True), detect.PEER_BRIDGE),
        # Held for passthrough, also without a known class
        (_info("0000:0c:00.0", driver="vfio-pci", **usb), detect.PEER_HELD),
        (_info("0000:0c:00.0", driver="pci-stub", **usb), detect.PEER_HELD),
        (_info("0000:0c:00.0", pci_class=None, driver="vfio-pci"), detect.PEER_HELD),
        (None, detect.PROBLEM_UNKNOWN),
        (_info("0000:0c:00.0", pci_class=None), detect.PROBLEM_UNKNOWN),
        # A host bridge without a driver, such as AMD's dummy host bridge,
        # also on the test driver where its driver is unknown
        (_info("0000:00:03.0", **host_bridge), detect.PEER_BRIDGE),
        (_info("0000:00:03.0", conn=conn, **host_bridge), detect.PEER_BRIDGE),
        (_info("0000:00:03.0", driver="amd64_edac", **host_bridge), detect.PROBLEM_FOREIGN),
        # No driver on real data: not blocking; unknown on the test driver
        (_info("0000:0c:00.0", **usb), detect.PROBLEM_NO_DRIVER),
        (_info("0000:0c:00.0", conn=conn, **usb), detect.PROBLEM_FOREIGN),
        (_info("0000:0c:00.0", driver="xhci_hcd", **usb), detect.PROBLEM_FOREIGN),
        (_info("0000:0c:00.0", conn=conn, driver="xhci_hcd", **usb), detect.PROBLEM_FOREIGN),
    ]
    for device, expected in cases:
        assert detect.group_peer_role(device) == expected, device
    assert detect.HOLDING_DRIVERS == ("vfio-pci", "pci-stub")


def test_assess_iommu_driver_rules():
    host_bridge = {"vendor": "0x1022", "pci_class": "0x060000"}
    usb = {"vendor": "0x1b21", "pci_class": "0x0c0330"}

    # The kernel accepts a driverless host bridge in the group (AMD's
    # "PCIe Dummy Host Bridge"), but not one bound to a host driver
    dummy = _info("0000:00:03.0", **host_bridge)
    assert _amd_assess(dummy) == (detect.IOMMU_READY, [])
    bound = _info("0000:00:03.0", driver="amd64_edac", **host_bridge)
    status, problems = _amd_assess(bound)
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("00:03.0"), detect.PROBLEM_FOREIGN, bound, 13)]

    # A device that vfio-pci or pci-stub holds is fine
    for driver in detect.HOLDING_DRIVERS:
        held = _info("0000:0c:00.0", driver=driver, **usb)
        assert _amd_assess(held) == (detect.IOMMU_READY, [])

    # A device without a driver does not block, but it is reported
    idle = _info("0000:0c:00.0", **usb)
    status, problems = _amd_assess(idle)
    assert status == detect.IOMMU_READY
    assert _problems(problems) == [(_addr("0c:00.0"), detect.PROBLEM_NO_DRIVER, idle, 13)]
    assert not problems[0].blocking
    assert detect.NONBLOCKING_PROBLEMS == frozenset([detect.PROBLEM_NO_DRIVER])

    # A device bound to a host driver blocks; every problem is still listed
    xhci = _info("0000:0c:00.0", driver="xhci_hcd", **usb)
    status, problems = _amd_assess(dummy, xhci)
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("0c:00.0"), detect.PROBLEM_FOREIGN, xhci, 13)]
    status, problems = _amd_assess(bound, idle)
    assert status == detect.IOMMU_PROBLEM
    assert [(p.address, p.code, p.blocking) for p in problems] == [
        (_addr("00:03.0"), detect.PROBLEM_FOREIGN, True),
        (_addr("0c:00.0"), detect.PROBLEM_NO_DRIVER, False),
    ]

    # libvirt's test driver drops <driver>, so there "no driver" is unknown;
    # the host bridge rule still applies
    conn = _testconn()
    unknown = _info("0000:0c:00.0", conn=conn, **usb)
    status, problems = _amd_assess(unknown, conn=conn)
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("0c:00.0"), detect.PROBLEM_FOREIGN, unknown, 13)]
    dummy = _info("0000:00:03.0", conn=conn, **host_bridge)
    assert _amd_assess(dummy, conn=conn) == (detect.IOMMU_READY, [])


def test_assess_iommu_no_group():
    # The audio function has no group while the GPU has one
    gpu = _info("0000:01:00.0", group=1, members=["01:00.0"])
    audio = _info("0000:01:00.1", pci_class="0x040300")
    status, problems = detect.assess_iommu([gpu, audio], _devices(gpu, audio))
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("01:00.1"), detect.PROBLEM_NO_GROUP, audio, None)]

    # No group on the GPU itself means the IOMMU is off: nothing to report
    gpu = _info("0000:01:00.0")
    audio = _info("0000:01:00.1", pci_class="0x040300", group=1, members=["01:00.1"])
    assert detect.assess_iommu([gpu, audio], _devices(gpu, audio)) == (detect.IOMMU_NONE, [])


def test_assess_iommu_no_members():
    # libvirt's test driver drops an empty <iommuGroup>, hence the XML string
    gpu = _info("0000:01:00.0", group=1, members=[])
    assert gpu.iommu_group == 1
    assert gpu.iommu_members == []
    status, problems = detect.assess_iommu([gpu], _devices(gpu))
    assert status == detect.IOMMU_PROBLEM
    assert _problems(problems) == [(_addr("01:00.0"), detect.PROBLEM_NO_MEMBERS, gpu, 1)]

    # The members of a group are what all slot functions in it list
    audio = _info("0000:01:00.1", pci_class="0x040300", group=1, members=["01:00.0", "01:00.1"])
    assert detect.assess_iommu([gpu, audio], _devices(gpu, audio)) == (detect.IOMMU_READY, [])


def test_assess_iommu_no_functions():
    with pytest.raises(xmlutil.DevError):
        detect.assess_iommu([], {})


######################################
# Test-driver fixtures and find_gpus #
######################################


def _check_fixture_structure(conn, devices):
    """Every group member lists the whole group, and parents form a PCI tree"""
    nodedevs = {nodedev.name: nodedev for nodedev in conn.fetch_all_nodedevs()}
    assert nodedevs["computer"].device_type == "system"
    by_name = {info.name: info for info in devices.values()}
    groups = collections.defaultdict(set)
    for info in devices.values():
        if info.iommu_group is not None:
            groups[info.iommu_group].add(info.address)

    bus_parents = {}
    for address, info in devices.items():
        assert info.name == address.nodedev_name
        if info.iommu_group is not None:
            assert set(info.iommu_members) == groups[info.iommu_group], info
        parent = nodedevs[info.name].parent
        if address.bus == 0:
            assert parent == "computer", info
        else:
            assert by_name[parent].is_bridge, info
            assert bus_parents.setdefault(address.bus, parent) == parent, info
    # One bridge per secondary bus
    assert len(set(bus_parents.values())) == len(bus_parents)


_AMD_FIXTURE_ADDRESSES = [
    "0000:00:00.0",
    "0000:00:01.0",
    "0000:00:01.1",
    "0000:00:08.1",
    "0000:01:00.0",
    "0000:01:00.1",
    "0000:0a:00.0",
]


def test_fixture_structure():
    fixtures = [
        ("bluevm-gpu.xml", _GPU_FIXTURE_ADDRESSES),
        ("bluevm-noiommu.xml", _GPU_FIXTURE_ADDRESSES),
        ("bluevm-amd.xml", _AMD_FIXTURE_ADDRESSES),
    ]
    for driverxml, addresses in fixtures:
        conn = utils.URIs.openconn(_uri(driverxml))
        devices = detect.read_pci_devices(conn)
        assert [str(address) for address in devices] == addresses
        _check_fixture_structure(conn, devices)
        # libvirt's test driver drops <driver>: every driver is unknown
        assert {(info.driver, info.driver_known) for info in devices.values()} == {(None, False)}


def test_gpu_fixture_devices():
    conn = utils.URIs.openconn(_uri("bluevm-gpu.xml"))
    devices = detect.read_pci_devices(conn)
    assert {info.iommu_group for info in devices.values()} == {0, 1, 2, 5}

    gpu = devices[_addr("01:00.0")]
    assert gpu.name == "pci_0000_01_00_0"
    assert gpu.vendor_id == detect.VENDOR_NVIDIA
    assert gpu.product_id == 0x2B10
    assert gpu.vendor_name == "NVIDIA Corporation"
    assert gpu.product_name == "GeForce RTX Graphics"
    assert gpu.pci_class == 0x030000
    assert gpu.iommu_group == 1
    assert gpu.iommu_members == _addrs("00:01.0", "01:00.0", "01:00.1")
    assert gpu.is_display

    port = devices[_addr("00:01.0")]
    assert port.bridge_header
    assert port.is_bridge
    assert not devices[_addr("00:00.0")].is_bridge
    assert devices[_addr("05:00.0")].pci_class == 0x0C0330
    assert devices[_addr("05:00.0")].vendor_id == 0x1B21


def test_find_gpus():
    conn = utils.URIs.openconn(_uri("bluevm-gpu.xml"))
    gpus = detect.find_gpus(conn)
    assert _summary(gpus) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_READY),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
        ("0000:04:00.0", detect.GPU_NVIDIA, detect.IOMMU_PROBLEM),
    ]
    igpu = gpus[0]
    ready = gpus[1]
    problem = gpus[2]

    assert igpu.name == "pci_0000_00_02_0"
    assert igpu.passthrough_addresses == _addrs("00:02.0")
    assert igpu.problems == []
    assert igpu.group_peers == []

    # Ready: root port 00:01.0 shares group 1 and stays with the host
    assert ready.name == "pci_0000_01_00_0"
    assert ready.device.product_name == "GeForce RTX Graphics"
    assert [info.address for info in ready.functions] == _addrs("01:00.0", "01:00.1")
    assert ready.passthrough_addresses == _addrs("01:00.0", "01:00.1")
    assert ready.problems == []
    assert [info.address for info in ready.group_peers] == _addrs("00:01.0")
    assert repr(ready) == "<GPUInfo 0000:01:00.0 nvidia iommu=ready>"

    # Problem: the USB controller shares group 5; the root ports are fine.
    # The test driver drops <driver>, so its driver is unknown.
    assert problem.name == "pci_0000_04_00_0"
    assert problem.passthrough_addresses == _addrs("04:00.0", "04:00.1")
    assert [(p.address, p.code, p.group) for p in problem.problems] == [
        (_addr("05:00.0"), detect.PROBLEM_FOREIGN, 5)
    ]
    assert problem.problems[0].device.product_name == "USB 3.2 Host Controller"
    assert [info.address for info in problem.group_peers] == _addrs("00:1c.0", "00:1c.4", "05:00.0")


def test_find_gpus_amd_dummy_host_bridge(tmp_path):
    # An AMD host bridge without a driver shares the group of the GPU and
    # its GPP bridge: the kernel lets the group go to a VM
    conn = utils.URIs.openconn(_uri("bluevm-amd.xml"))
    gpus = detect.find_gpus(conn)
    assert _summary(gpus) == [
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
        ("0000:0a:00.0", detect.GPU_IGPU, detect.IOMMU_READY),
    ]
    nvidia = gpus[0]
    assert nvidia.problems == []
    assert nvidia.passthrough_addresses == _addrs("01:00.0", "01:00.1")
    dummy, gpp = nvidia.group_peers
    assert dummy.product_name == "PCIe Dummy Host Bridge"
    assert dummy.is_host_bridge
    assert gpp.is_bridge
    assert [detect.group_peer_role(info) for info in nvidia.group_peers] == [
        detect.PEER_BRIDGE,
        detect.PEER_BRIDGE,
    ]
    assert detect.classify_gpu(gpus[1].device) == detect.GPU_IGPU
    assert gpus[1].device.vendor_id == detect.VENDOR_AMD

    # With sysfs data: a host bridge bound to a host driver blocks
    devdir = tmp_path / "sys" / "bus" / "pci" / "devices"
    (devdir / "0000:00:01.0").mkdir(parents=True)
    (devdir / "0000:00:01.0" / "driver").symlink_to("../../../bus/pci/drivers/amd64_edac")
    lookup = detect.sysfs_driver_lookup(HostFS(str(tmp_path)))
    nvidia = detect.find_gpus(conn, driver_lookup=lookup)[0]
    assert nvidia.iommu_status == detect.IOMMU_PROBLEM
    assert [(str(p.address), p.code, p.device.driver) for p in nvidia.problems] == [
        ("0000:00:01.0", detect.PROBLEM_FOREIGN, "amd64_edac")
    ]
    # ... and the same bridge without a driver link is fine
    (devdir / "0000:00:01.0" / "driver").unlink()
    nvidia = detect.find_gpus(conn, driver_lookup=lookup)[0]
    assert nvidia.iommu_status == detect.IOMMU_READY
    assert nvidia.group_peers[0].driver_known


def test_reference_pc_real_devices():
    # The real PCI devices of the reference PC (22 December 2026)
    conn = utils.URIs.openconn(_uri("bluevm-b550.xml"))
    devices = detect.read_pci_devices(conn)
    assert len(devices) == 35
    gpus = detect.find_gpus(conn)
    assert len(gpus) == 2
    nvidia = gpus[0]
    igpu = gpus[1]
    assert (nvidia.device.vendor_id, nvidia.device.product_id) == (0x10DE, 0x2482)
    assert detect.classify_gpu(nvidia.device) == detect.GPU_NVIDIA
    assert nvidia.iommu_status == detect.IOMMU_READY
    assert nvidia.problems == []
    assert nvidia.passthrough_addresses == _addrs("01:00.0", "01:00.1")
    assert [info.address for info in nvidia.group_peers] == _addrs("00:01.0", "00:01.1")

    assert (str(igpu.device.address), igpu.device.product_id) == ("0000:07:00.0", 0x1638)
    assert detect.classify_gpu(igpu.device) == detect.GPU_IGPU

    # Both NVMe controllers, SATA, Ethernet and the chipset USB controller
    # share one group: none of them can go to a VM without the others
    shared = _addrs("02:00.0", "02:00.1", "04:00.0", "05:00.0", "06:00.0")
    assert {devices[address].iommu_group for address in shared} == {1}


def test_gpus_from_devices():
    assert not detect.gpus_from_devices({})
    gpu = _info("0000:01:00.0", group=1, members=["01:00.0", "01:00.1"])
    audio = _info("0000:01:00.1", pci_class="0x040300", group=1, members=["01:00.0", "01:00.1"])
    igpu = _info("0000:00:02.0", vendor="0x8086")
    # Any dict order: the GPUs come back sorted by address
    gpus = detect.gpus_from_devices({gpu.address: gpu, igpu.address: igpu, audio.address: audio})
    assert _summary(gpus) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_NONE),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
    ]
    assert gpus[1].functions == [gpu, audio]
    assert gpus[1].group_peers == []


def test_find_gpus_kvm_uri():
    # The fixture as a local KVM host, the way hostcheck and the UI open it
    conn = utils.URIs.openconn(_uri("bluevm-gpu.xml", _KVM_OPTS))
    assert conn.is_qemu()
    assert conn.is_really_test()
    assert not conn.is_remote()
    assert conn.caps.host.cpu.arch == "x86_64"
    domcaps = DomainCapabilities.build_from_params(conn, None, "x86_64", "q35", "kvm")
    assert domcaps.supports_firmware_efi()
    assert _summary(detect.find_gpus(conn)) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_READY),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_READY),
        ("0000:04:00.0", detect.GPU_NVIDIA, detect.IOMMU_PROBLEM),
    ]


def test_find_gpus_noiommu():
    conn = utils.URIs.openconn(_uri("bluevm-noiommu.xml"))
    devices = detect.read_pci_devices(conn)
    assert [info.iommu_group for info in devices.values()] == [None] * len(devices)
    assert devices[_addr("04:00.0")].pci_class is None

    # Without a class lookup the GPU without <class> is not found
    assert _summary(detect.find_gpus(conn)) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_NONE),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_NONE),
    ]

    calls = []

    def lookup(address):
        calls.append(address)
        return 0x030000

    gpus = detect.find_gpus(conn, class_lookup=lookup)
    # Only the device without <class> is looked up
    assert calls == _addrs("04:00.0")
    assert _summary(gpus) == [
        ("0000:00:02.0", detect.GPU_IGPU, detect.IOMMU_NONE),
        ("0000:01:00.0", detect.GPU_NVIDIA, detect.IOMMU_NONE),
        ("0000:04:00.0", detect.GPU_NVIDIA, detect.IOMMU_NONE),
    ]
    assert gpus[2].passthrough_addresses == _addrs("04:00.0", "04:00.1")
    assert [gpu.problems for gpu in gpus] == [[], [], []]


def test_find_gpus_sysfs_class(tmp_path):
    _write(tmp_path, "/sys/bus/pci/devices/0000:04:00.0/class", "0x030000\n")
    conn = utils.URIs.openconn(_uri("bluevm-noiommu.xml"))
    lookup = detect.sysfs_class_lookup(HostFS(str(tmp_path)))
    gpus = detect.find_gpus(conn, lookup)
    assert [str(gpu.address) for gpu in gpus] == ["0000:00:02.0", "0000:01:00.0", "0000:04:00.0"]
    assert gpus[2].kind == detect.GPU_NVIDIA
    assert gpus[2].device.product_name == "GeForce GTX Graphics"


def test_upstream_testdriver():
    # Upstream test data has no <class>, mdevs with groups, a duplicate
    # address and unrealistic functions: detection must cope with it
    conn = utils.URIs.open_testdriver_cached()
    devices = detect.read_pci_devices(conn)
    names = {info.name for info in devices.values()}
    mdevs = {nodedev.name for nodedev in conn.fetch_all_nodedevs() if nodedev.device_type == "mdev"}
    assert mdevs
    assert not mdevs & names
    assert [info.pci_class for info in devices.values()] == [None] * len(devices)
    sriov = devices[_addr("0000:81:00.1")]
    assert sriov.name == "pci_8086_10fb"
    assert sriov.iommu_group == 47
    assert sriov.iommu_members == [sriov.address]
    assert not detect.find_gpus(conn)
