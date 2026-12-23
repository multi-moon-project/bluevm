# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
GPU and IOMMU detection.

blueVM gives an NVIDIA GPU to the VM while the host keeps its own display
GPU. This module reads the PCI node devices of a libvirt connection, finds
the display devices, and checks whether the IOMMU group(s) of each GPU let
its PCI functions go to a VM.

Upstream NodeDevice does not parse the PCI class or the IOMMU group, so
BlueVMPCIDevice adds them without changing virtinst/nodedev.py.
"""

import collections
import re

from .. import xmlutil
from ..devices.device import DeviceAddress
from ..logger import log
from ..nodedev import NodeDevice
from ..xmlbuilder import XMLChildProperty, XMLProperty
from .hostfs import is_test_connection

VENDOR_NVIDIA = 0x10DE
VENDOR_INTEL = 0x8086
# ATI/AMD graphics
VENDOR_AMD = 0x1002

GPU_NVIDIA = "nvidia"
GPU_IGPU = "igpu"
GPU_OTHER = "other"

IOMMU_READY = "ready"
IOMMU_PROBLEM = "problem"
IOMMU_NONE = "none"

# Another device in the IOMMU group of the GPU is bound to a host driver,
# or its driver is unknown (libvirt's test driver drops <driver>)
PROBLEM_FOREIGN = "foreign"
# A group member that libvirt does not report, or whose PCI class is unknown
PROBLEM_UNKNOWN = "unknown"
# A function of the GPU slot has no IOMMU group while the GPU has one
PROBLEM_NO_GROUP = "no-group"
# An IOMMU group lists no member addresses
PROBLEM_NO_MEMBERS = "no-members"
# Another device in the IOMMU group of the GPU has no host driver. The GPU
# can still go to the VM, but no host driver may bind that device while the
# VM runs.
PROBLEM_NO_DRIVER = "no-driver"
# Problem codes that do not stop the GPU from going to a VM
NONBLOCKING_PROBLEMS = frozenset([PROBLEM_NO_DRIVER])

# Roles of a device that shares an IOMMU group with a GPU slot without being
# one of its functions, when it does not stop passthrough (group_peer_role()):
# a bridge that stays with the host
PEER_BRIDGE = "bridge"
# a device bound to one of HOLDING_DRIVERS
PEER_HELD = "held"

_VFIO_DRIVER = "vfio-pci"
# Host drivers that only hold a device for passthrough: the host does not
# use the device, and VFIO accepts it in the IOMMU group of a VM device
HOLDING_DRIVERS = (_VFIO_DRIVER, "pci-stub")

# PCI class codes are 0xBBSSPP: base class, subclass, programming interface
_CLASS_MAX = 0xFFFFFF
_BASE_CLASS_DISPLAY = 0x03
_SUBCLASS_HOST_BRIDGE = 0x0600
_SUBCLASS_PCI_BRIDGE = 0x0604
_SUBCLASS_USB = 0x0C03

# [domain:]bus:slot.function in hex, as lspci and libvirt print it
_ADDRESS_RE = re.compile(
    r"(?:([0-9a-f]{1,8}):)?([0-9a-f]{1,2}):([0-9a-f]{1,2})\.([0-7])", re.IGNORECASE
)
_SLOT_MAX = 0x1F


def _valid_int(value, maximum=None):
    """
    Return ``value`` if it is an int in 0..maximum, else None. XMLProperty
    is_int returns the raw string when the XML holds a bad value.
    """
    if not isinstance(value, int) or value < 0:
        return None
    if maximum is not None and value > maximum:
        return None
    return value


def _parse_int(text):
    """
    Parse decimal or 0x-prefixed hex text the way upstream nodedev.py
    compares values. Return None for missing or invalid text.
    """
    if text is None:
        return None
    try:
        value = int(text, 16) if "0x" in text else int(text)
    except ValueError:
        return None
    return _valid_int(value)


def _parse_hex_id(text):
    """Parse a vendor or product id such as '0x10de'; None if invalid."""
    if text is None:
        return None
    try:
        return _valid_int(int(text, 16), 0xFFFF)
    except ValueError:
        return None


class PCIAddress(collections.namedtuple("PCIAddress", ["domain", "bus", "slot", "function"])):
    """
    Address of one PCI function with int fields: PCIAddress(0, 1, 0, 0) is
    0000:01:00.0. Instances sort in bus order and work as dict keys.
    """

    __slots__ = ()

    @classmethod
    def from_string(cls, text):
        """
        Parse "0000:01:00.0", or "01:00.0" for domain 0. The fields are hex
        like lspci prints them. Raise ValueError on bad text.
        """
        match = None
        if isinstance(text, str):
            match = _ADDRESS_RE.fullmatch(text.strip())
        if not match or int(match.group(3), 16) > _SLOT_MAX:
            raise ValueError(_("Invalid PCI address '%s'") % (text,))
        return cls(*[int(field or "0", 16) for field in match.groups()])

    @classmethod
    def from_nodedev(cls, nodedev):
        """
        Build the address from the domain/bus/slot/function strings of a
        NodeDevice (libvirt prints them in decimal). Return None when one
        of them is missing or invalid.
        """
        fields = [
            _parse_int(text)
            for text in (nodedev.domain, nodedev.bus, nodedev.slot, nodedev.function)
        ]
        if None in fields:
            return None
        return cls(*fields)

    @classmethod
    def from_address(cls, addr):
        """
        Build the address from a DeviceAddress object, such as a member of
        an <iommuGroup>. Return None when a field is missing or invalid.
        """
        fields = [_valid_int(value) for value in (addr.domain, addr.bus, addr.slot, addr.function)]
        if None in fields:
            return None
        return cls(*fields)

    def __str__(self):
        return "%04x:%02x:%02x.%x" % self

    @property
    def nodedev_name(self):
        """libvirt node device name, for example "pci_0000_01_00_0"."""
        return "pci_%04x_%02x_%02x_%x" % self

    @property
    def slot_key(self):
        """(domain, bus, slot): shared by every function of one device."""
        return (self.domain, self.bus, self.slot)

    def hostdev_attrs(self):
        """
        Address attributes for a domain <hostdev> in libvirt's canonical
        hex form: {"domain": "0x0000", "bus": "0x01", "slot": "0x00",
        "function": "0x0"}.
        """
        return {
            "domain": "0x%04x" % self.domain,
            "bus": "0x%02x" % self.bus,
            "slot": "0x%02x" % self.slot,
            "function": "0x%x" % self.function,
        }


class BlueVMPCIDevice(NodeDevice):
    """
    NodeDevice plus the PCI fields upstream nodedev.py does not parse: the
    PCI class, the IOMMU group with its member addresses, and the host
    driver. Parse-only; blueVM never builds node device XML.
    """

    pci_class = XMLProperty("./capability/class", is_int=True)
    iommu_group = XMLProperty("./capability/iommuGroup/@number", is_int=True)
    driver_name = XMLProperty("./driver/name")
    iommu_group_addresses = XMLChildProperty(
        DeviceAddress, relative_xpath="./capability/iommuGroup"
    )


class PCIDeviceInfo:
    """
    Plain snapshot of one PCI node device.

    vendor_id, product_id, pci_class and iommu_group are ints or None.
    iommu_members is a sorted list of PCIAddress; libvirt lists every
    member of the group, the device itself included. bridge_header is True
    when libvirt reports a PCI-to-PCI bridge header
    (<capability type='pci-bridge'/>).

    driver is the name of the host driver or None. driver_known says
    whether driver None means "no driver" (True) or "unknown" (False);
    it is always True when driver is set.
    """

    def __init__(
        self,
        name,
        address,
        vendor_id=None,
        product_id=None,
        vendor_name=None,
        product_name=None,
        pci_class=None,
        iommu_group=None,
        iommu_members=None,
        driver=None,
        bridge_header=False,
        driver_known=False,
    ):
        self.name = name
        self.address = address
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.vendor_name = vendor_name
        self.product_name = product_name
        self.pci_class = pci_class
        self.iommu_group = iommu_group
        self.iommu_members = sorted(set(iommu_members or []))
        self.driver = driver
        self.bridge_header = bridge_header
        self.driver_known = driver is not None or bool(driver_known)

    def __repr__(self):
        return "<PCIDeviceInfo %s %s class=%s group=%s>" % (
            self.address,
            self.name,
            None if self.pci_class is None else "0x%06x" % self.pci_class,
            self.iommu_group,
        )

    @property
    def is_display(self):
        """True for display controllers (class 0x03xxxx: VGA, 3D, other)."""
        return self.pci_class is not None and self.pci_class >> 16 == _BASE_CLASS_DISPLAY

    @property
    def is_bridge(self):
        """True for PCI-to-PCI bridges such as PCIe root ports (class 0x0604xx)."""
        if self.pci_class is not None and self.pci_class >> 8 == _SUBCLASS_PCI_BRIDGE:
            return True
        return bool(self.bridge_header)

    @property
    def is_host_bridge(self):
        """True for host bridges (class 0x0600xx)."""
        return self.pci_class is not None and self.pci_class >> 8 == _SUBCLASS_HOST_BRIDGE


def pci_device_from_xml(conn, xml, class_lookup=None, driver_lookup=None):
    """
    Parse one node device XML document into a PCIDeviceInfo.

    Return None for non-PCI devices (and for PCI devices without a complete
    address). When the XML has no valid <class> and ``class_lookup`` is
    given, ``class_lookup(address)`` supplies the class (int or None).

    The host driver comes from ``driver_lookup(address)`` when it is given
    and knows the device (see sysfs_driver_lookup()), else from <driver>.
    A missing <driver> means "no driver" unless ``conn`` uses libvirt's
    test driver, which drops <driver>: there the driver is unknown. With
    ``conn`` None the XML counts as real libvirt output.
    """
    dev = BlueVMPCIDevice(conn, xml)
    if dev.device_type != NodeDevice.CAPABILITY_TYPE_PCI:
        return None
    address = PCIAddress.from_nodedev(dev)
    if address is None:
        log.debug("Ignoring PCI node device %s without a valid address", dev.name)
        return None

    pci_class = _valid_int(dev.pci_class, _CLASS_MAX)
    if pci_class is None and class_lookup is not None:
        pci_class = _valid_int(class_lookup(address), _CLASS_MAX)

    driver = dev.driver_name or None
    driver_known = conn is None or not is_test_connection(conn)
    if driver_lookup is not None:
        found = driver_lookup(address)
        if found is not None:
            driver = found or None
            driver_known = True

    members = []
    for child in dev.iommu_group_addresses:
        member = PCIAddress.from_address(child)
        if member is None:
            log.debug("Ignoring invalid IOMMU group member address of %s", dev.name)
            continue
        members.append(member)

    return PCIDeviceInfo(
        dev.name,
        address,
        vendor_id=_parse_hex_id(dev.vendor_id),
        product_id=_parse_hex_id(dev.product_id),
        vendor_name=dev.vendor_name,
        product_name=dev.product_name,
        pci_class=pci_class,
        iommu_group=_valid_int(dev.iommu_group),
        iommu_members=members,
        driver=driver,
        bridge_header=dev.is_pci_bridge(),
        driver_known=driver_known,
    )


def read_pci_devices(conn, class_lookup=None, driver_lookup=None):
    """
    Return {PCIAddress: PCIDeviceInfo} for the PCI node devices of ``conn``,
    in address order. Other device types are skipped; mdev devices also
    carry an IOMMU group but are not PCI functions. The lookups are passed
    to pci_device_from_xml().
    """
    devices = {}
    for nodedev in conn.fetch_all_nodedevs():
        if nodedev.device_type != NodeDevice.CAPABILITY_TYPE_PCI:
            continue
        info = pci_device_from_xml(conn, nodedev.get_xml(), class_lookup, driver_lookup)
        if info is None:
            continue
        if info.address in devices:
            log.debug(
                "Ignoring node device %s: address %s also belongs to %s",
                info.name,
                info.address,
                devices[info.address].name,
            )
            continue
        devices[info.address] = info
    return dict(sorted(devices.items()))


def sysfs_class_lookup(hostfs):
    """
    Return a ``class_lookup`` callable that reads the PCI class from
    /sys/bus/pci/devices/<address>/class (hex text) through ``hostfs``.
    The callable returns an int, or None when the file is missing or
    invalid. Callers decide whether host files may be read at all.
    """

    def lookup(address):
        # str(): a PCIAddress is a tuple, so "%s" % address would unpack it
        path = "/sys/bus/pci/devices/%s/class" % str(address)
        text = hostfs.read_text(path)
        if not text:
            return None
        try:
            return _valid_int(int(text, 16), _CLASS_MAX)
        except ValueError:
            log.debug("Invalid PCI class %r in %s", text, path)
            return None

    return lookup


def sysfs_driver_lookup(hostfs):
    """
    Return a ``driver_lookup`` callable that reads the host driver of a PCI
    device from the /sys/bus/pci/devices/<address>/driver link through
    ``hostfs``. The callable returns the driver name, "" when the device
    has no driver, or None when sysfs does not list the device. Callers
    decide whether host files may be read at all.
    """

    def lookup(address):
        # str(): a PCIAddress is a tuple, so "%s" % address would unpack it
        devdir = "/sys/bus/pci/devices/%s" % str(address)
        if not hostfs.isdir(devdir):
            return None
        return hostfs.readlink_basename(devdir + "/driver") or ""

    return lookup


def classify_gpu(info):
    """
    Return GPU_NVIDIA, GPU_IGPU or GPU_OTHER for a display device, or None
    when ``info`` is not a display device.

    The iGPU is defined by vendor, as in docs/ROADMAP.md: any Intel or AMD
    display device counts as GPU_IGPU. Limitation: a discrete AMD or Intel
    card is therefore also classified GPU_IGPU.
    """
    if not info.is_display:
        return None
    if info.vendor_id == VENDOR_NVIDIA:
        return GPU_NVIDIA
    if info.vendor_id in (VENDOR_INTEL, VENDOR_AMD):
        return GPU_IGPU
    return GPU_OTHER


class IOMMUProblem:
    """
    One thing in the IOMMU group(s) of a GPU that the user should know
    about before the GPU goes to a VM.

    address: PCIAddress of the device the problem is about.
    code: one of the PROBLEM_* constants.
    device: PCIDeviceInfo of that device, or None when libvirt does not
    report it.
    group: IOMMU group number, or None for PROBLEM_NO_GROUP.
    """

    def __init__(self, address, code, device=None, group=None):
        self.address = address
        self.code = code
        self.device = device
        self.group = group

    def __repr__(self):
        return "<IOMMUProblem %s %s group=%s>" % (self.code, self.address, self.group)

    @property
    def blocking(self):
        """False for codes in NONBLOCKING_PROBLEMS: the GPU can still go to a VM."""
        return self.code not in NONBLOCKING_PROBLEMS


class GPUInfo:
    """
    A display-class PCI function with the other functions of its slot and
    the result of assess_iommu().

    device: PCIDeviceInfo of the display function.
    kind: GPU_NVIDIA, GPU_IGPU or GPU_OTHER.
    functions: every PCI function on the same domain:bus:slot, the GPU
    included, sorted by function.
    iommu_status: IOMMU_READY, IOMMU_PROBLEM or IOMMU_NONE.
    problems: list of IOMMUProblem. With IOMMU_READY it holds only problems
    that do not block (NONBLOCKING_PROBLEMS).
    group_peers: PCIDeviceInfo of the other devices that libvirt reports in
    the IOMMU group(s) of the functions, sorted by address. They are not
    passed to the VM.
    """

    def __init__(self, device, kind, functions, iommu_status, problems, group_peers=()):
        self.device = device
        self.kind = kind
        self.functions = functions
        self.iommu_status = iommu_status
        self.problems = problems
        self.group_peers = list(group_peers)

    def __repr__(self):
        return "<GPUInfo %s %s iommu=%s>" % (self.address, self.kind, self.iommu_status)

    @property
    def address(self):
        return self.device.address

    @property
    def name(self):
        """Node device name of the display function, e.g. pci_0000_01_00_0."""
        return self.device.name

    @property
    def passthrough_addresses(self):
        """Sorted addresses of every function in the slot: what the VM gets."""
        return sorted(info.address for info in self.functions)

    @property
    def has_host_usb(self):
        """is_host_usb() for any function of the slot whose driver is known."""
        return any(
            info.driver_known and is_host_usb(info.pci_class, info.driver)
            for info in self.functions
        )


def is_host_usb(pci_class, driver):
    """
    True for a USB controller that is not bound to vfio-pci. ``driver`` is
    its host driver, None or "" for none; the caller has to know it.

    In the slot of an NVIDIA GPU such a controller keeps the whole card from
    a VM. Its driver is built into Fedora's kernel, so at every boot it is
    there before vfio-pci, also when nothing or pci-stub has the controller
    now, and "setup-vfio" refuses the card.
    """
    return pci_class is not None and pci_class >> 8 == _SUBCLASS_USB and driver != _VFIO_DRIVER


def usb_card_reason():
    """Why a card with such a controller has no way to vfio-pci, translated"""
    return _(
        "This card has a USB controller of its own, which some cards use for a USB-C port. The "
        "host takes the controller at every boot, so a restart does not help, and blueVM cannot "
        "give such a card to a VM yet."
    )


def usb_gpu_reason():
    """The same where a GPU is chosen or checked, translated"""
    return _(
        "This GPU has a USB controller of its own, which some cards use for a USB-C port. The "
        "host takes the controller at every boot, so blueVM cannot give this GPU to a VM yet."
    )


def usb_gpu_advice():
    """What helps then, translated"""
    return _("The VM needs an NVIDIA GPU without a USB controller.")


def group_peer_role(device):
    """
    Classify ``device``, a member of the IOMMU group of a GPU slot that is
    not one of the slot functions (None when libvirt does not report it).

    The rules follow the kernel's VFIO group viability: the group can go to
    a VM when each other device in it is a bridge, has no driver, or is
    bound to vfio-pci or pci-stub. Return, in this order:

    - PEER_BRIDGE for a PCI-to-PCI bridge such as a root port;
    - PEER_HELD for a device bound to one of HOLDING_DRIVERS;
    - PROBLEM_UNKNOWN when libvirt does not report the device or its class
      is unknown;
    - PEER_BRIDGE for a host bridge without a driver, such as AMD's "PCIe
      Dummy Host Bridge" (also when the driver is unknown);
    - PROBLEM_NO_DRIVER for a device known to have no driver, a problem
      that does not block;
    - PROBLEM_FOREIGN for a device bound to another host driver, or whose
      driver is unknown because libvirt's test driver drops <driver>.
    """
    if device is None:
        return PROBLEM_UNKNOWN
    if device.is_bridge:
        return PEER_BRIDGE
    if device.driver in HOLDING_DRIVERS:
        return PEER_HELD
    if device.pci_class is None:
        return PROBLEM_UNKNOWN
    if device.driver is None and device.is_host_bridge:
        return PEER_BRIDGE
    if device.driver is None and device.driver_known:
        return PROBLEM_NO_DRIVER
    return PROBLEM_FOREIGN


def assess_iommu(functions, devices):
    """
    Check whether the PCI functions of one GPU slot can be passed to a VM.

    ``functions`` are the PCIDeviceInfo objects of the slot (the GPU
    included); ``devices`` maps PCIAddress to PCIDeviceInfo for every PCI
    device of the host. Return (status, problems):

    - IOMMU_NONE and no problems when the GPU (the first display function)
      has no IOMMU group, which means the IOMMU is off.
    - Every other member of the groups of the slot functions gets a role
      from group_peer_role(); a PROBLEM_* role is a problem. A slot
      function without a group gives PROBLEM_NO_GROUP and a group without
      member addresses gives PROBLEM_NO_MEMBERS.
    - IOMMU_READY when no problem blocks passthrough (the list can still
      hold NONBLOCKING_PROBLEMS codes), else IOMMU_PROBLEM.

    Problems are sorted by address.
    """
    if not functions:
        raise xmlutil.DevError("assess_iommu() needs at least one PCI function")
    functions = sorted(functions, key=lambda info: info.address)
    gpu = next((info for info in functions if info.is_display), functions[0])
    if gpu.iommu_group is None:
        return IOMMU_NONE, []

    own_addresses = {info.address for info in functions}
    problems = []
    # group number -> (first slot function in the group, members)
    groups = {}
    for info in functions:
        if info.iommu_group is None:
            problems.append(IOMMUProblem(info.address, PROBLEM_NO_GROUP, info))
            continue
        groups.setdefault(info.iommu_group, (info, set()))[1].update(info.iommu_members)

    for group, (first, members) in groups.items():
        if not members:
            problems.append(IOMMUProblem(first.address, PROBLEM_NO_MEMBERS, first, group))
            continue
        for member in sorted(members - own_addresses):
            device = devices.get(member)
            role = group_peer_role(device)
            if role not in (PEER_BRIDGE, PEER_HELD):
                problems.append(IOMMUProblem(member, role, device, group))

    problems.sort(key=lambda problem: problem.address)
    blocked = any(problem.blocking for problem in problems)
    return (IOMMU_PROBLEM if blocked else IOMMU_READY), problems


def _group_peers(functions, devices):
    """The reported members of the groups of ``functions`` that are not functions"""
    own = {info.address for info in functions}
    members = {member for info in functions for member in info.iommu_members}
    return [devices[address] for address in sorted(members - own) if address in devices]


def gpus_from_devices(devices):
    """
    Return a GPUInfo for every display-class function in ``devices`` (as
    read_pci_devices() returns them), sorted by address.
    """
    slots = collections.defaultdict(list)
    for info in devices.values():
        slots[info.address.slot_key].append(info)

    gpus = []
    for address, info in sorted(devices.items()):
        kind = classify_gpu(info)
        if kind is None:
            continue
        functions = sorted(slots[address.slot_key], key=lambda func: func.address)
        status, problems = assess_iommu(functions, devices)
        log.debug("GPU %s (%s): kind=%s iommu=%s %s", address, info.name, kind, status, problems)
        peers = _group_peers(functions, devices)
        gpus.append(GPUInfo(info, kind, functions, status, problems, peers))
    return gpus


def find_gpus(conn, class_lookup=None, driver_lookup=None):
    """
    Return a GPUInfo for every display-class PCI function of ``conn``,
    sorted by address. The lookups are passed to read_pci_devices().
    """
    return gpus_from_devices(read_pci_devices(conn, class_lookup, driver_lookup))
