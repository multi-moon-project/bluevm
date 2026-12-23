# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Creation model of the blueVM setup wizard, without GTK: the host facts,
the user's choices with the checks of each page, storage safety, the
access of QEMU's user to the images, the preview, and Create with its
rollback.

Everything before create_vm() only reads, except fix_access(), which a UI
calls after its own confirmation, and refresh_pools(), which has libvirt
read the folders of its storage pools again. No function here creates or
starts a storage pool, and none starts a VM: provisioning.start_vm() does
that later, behind the start gate.

The VM disk and both ISOs must be regular files or file volumes. Windows
Setup can erase the disk it gets, and on a dual boot computer a disk or
partition of the host can hold Fedora, Windows and the EFI system
partition. The acknowledgements of the user (disk_growth_ack,
disk_shared_ack) are checked here and not only in the UI.

Functions take a virtinst connection (in virt-manager:
vmmConnection.get_backend()). They block on libvirt calls and file reads,
so a UI calls them from a worker thread.
"""

import copy
import dataclasses
import os
import re
import stat
import traceback
import typing

import libvirt

from .. import diskbackend, generatename
from ..devices import DeviceDisk
from ..guest import Guest
from ..logger import log
from ..storage import StoragePool
from . import hostcheck, provisioning, qemuhook
from .cpulist import format_cpulist
from .detect import (
    GPU_NVIDIA,
    IOMMU_NONE,
    IOMMU_READY,
    PROBLEM_FOREIGN,
    PCIAddress,
    find_gpus,
    sysfs_class_lookup,
    sysfs_driver_lookup,
    usb_gpu_advice,
    usb_gpu_reason,
)
from .diskusers import (
    DiskUsers,
    disk_users,
    is_host_device,
    is_within,
    same_file,
    storage_path,
    volume_at,
)
from .hostfs import local_hostfs
from .plan import (
    HOST_MIN_GIB,
    PROFILE_DEFAULT,
    STRATEGY_DEFAULT,
    STRATEGY_HYBRID,
    STRATEGY_L3,
    CPUPlan,
    MemoryPlan,
    max_vm_gib,
    plan_cpus,
    plan_memory,
)
from .profile import (
    DEFAULT_VM_NAME,
    WIN11_MIN_MEMORY_GIB,
    ProfileOptions,
    build_guest,
    looking_glass_shmem_mib,
    parse_guest,
)
from .provisioning import AccessProblem, find_access_problems
from .topology import HostTopology

PAGE_HOST = "host"
PAGE_RESOURCES = "resources"
PAGE_MEDIA = "media"
PAGE_GPU = "gpu"
PAGE_SUMMARY = "summary"
PAGES = (PAGE_HOST, PAGE_RESOURCES, PAGE_MEDIA, PAGE_GPU, PAGE_SUMMARY)

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"

# A memory choice in addition to plan.PROFILE_DEFAULT and PROFILE_BALANCED
MEMORY_CUSTOM = "custom"
DISK_NEW = "new"
DISK_EXISTING = "existing"
# Owner decision O-W2: the largest suggested size, the free space that a new
# disk may not take without the growth tick, and the size below which
# Windows 11 gets a warning
DEFAULT_DISK_GIB = 128
HOST_DISK_RESERVE_GIB = 20
MIN_DISK_GIB = 64
QCOW2_POOL_TYPES = ("dir", "fs", "netfs")
# Those of them that refresh_pools() refreshes: the active ones, without netfs
_REFRESHED_POOLS = (
    libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE
    | libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_DIR
    | libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_FS
)
LG_RESOLUTIONS = ((1920, 1080), (2560, 1440), (3840, 2160))
# build_guest() or libvirt's define needs these: without them there is no VM
CREATE_BLOCKING_CHECKS = (
    hostcheck.CHECK_KVM,
    hostcheck.CHECK_SPICE,
    hostcheck.CHECK_FIRMWARE,
    hostcheck.CHECK_TPM,
)
VIRTIO_WIN_HINT = "/usr/share/virtio-win/virtio-win.iso"
# On top of Guest.validate_name(). Use fullmatch(): "$" accepts a newline
VM_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# The setup record and the file systems take names of up to 255 characters. The
# VM's name leaves room for what blueVM and libvirt add to it in the names of
# files, for example "-2.qcow2" and "_VARS.qcow2".
MAX_VOLUME_NAME_CHARS = 255
MAX_VM_NAME_CHARS = 200

# Roles of storage_problems(), the ISO ones as in the setup record
ROLE_DISK = "disk"
ROLE_WINDOWS = provisioning.ROLE_WINDOWS
ROLE_VIRTIO_WIN = provisioning.ROLE_VIRTIO_WIN
# The WizardChoices field of each role
_ROLE_FIELDS = {
    ROLE_DISK: "disk_path",
    ROLE_WINDOWS: "install_iso",
    ROLE_VIRTIO_WIN: "virtio_win_iso",
}

MEMORY_SOURCE_MEMINFO = "meminfo"
MEMORY_SOURCE_NODEINFO = "nodeinfo"

_DEFAULT_POOL_NAME = "default"
_DISK_FORMAT = "qcow2"
# The primary volume descriptor of an ISO 9660 image (ECMA-119), which each
# ISO of Windows 11 has too: where it is, and its size
_ISO_DESCRIPTOR = 16 * 2048
_ISO_DESCRIPTOR_BYTES = 2048
_VFIO_DRIVER = "vfio-pci"
# The video memory that libvirt gives the emulated VGA display
_SETUP_VIDEO_KIB = 16 * 1024
_SUBCLASS_AUDIO = 0x0403
_MIB = 1024 * 1024
_GIB = 1024 * _MIB
_KIB = 1024

# Ids of provisioning.readiness_items() and the Host Check results about the
# same thing. gpu-binding:<addr> comes with Phase 4.
_ITEM_GPU_DRIVER = "start-gpu-driver:"
_ITEM_HOSTDEV = "start-hostdev:"
_ITEM_HUGEPAGES = "start-hugepages"
_CHECK_GPU_BINDING = "gpu-binding:"


##############
# Host facts #
##############


@dataclasses.dataclass
class FunctionInfo:
    """
    One PCI function of a GPU. ``driver`` is its host driver, "" when no
    driver uses it, and None when blueVM cannot tell.
    """

    address: PCIAddress
    name: str
    pci_class: typing.Optional[int]
    is_display: bool
    driver: typing.Optional[str]


@dataclasses.dataclass
class GPUChoice:
    """
    An NVIDIA GPU of the host: the address of its display function and
    every function of its slot, which all go to the VM. ``boot_vga`` is
    provisioning.boot_vga_state(). ``not_ready_reason`` is translated, and
    None for a GPU that is ``ready``. ``vms`` holds every VM that has one of
    the functions already, and whether it runs with it now.
    """

    address: PCIAddress
    name: str
    functions: typing.List[FunctionInfo]
    boot_vga: typing.Optional[bool]
    ready: bool
    not_ready_reason: typing.Optional[str] = None
    vms: typing.Dict[str, bool] = dataclasses.field(default_factory=dict)

    @property
    def passthrough_addresses(self):
        return [function.address for function in self.functions]


@dataclasses.dataclass
class PoolInfo:
    """An active storage pool; the sizes are bytes as libvirt last measured them"""

    name: str
    uuid: str
    pool_type: str
    target_path: typing.Optional[str]
    capacity: int
    available: int
    is_default: bool
    can_create_qcow2: bool


@dataclasses.dataclass
class HostFacts:
    """
    What the wizard knows about the host. ``conn_problem`` (translated)
    blocks the wizard. ``gpus`` holds every NVIDIA GPU, ready or not,
    ``pools`` the active pools with "default" first, and ``networks`` every
    libvirt network with its active state.
    """

    uri: str
    is_remote: bool
    conn_problem: typing.Optional[str]
    host_files_read: bool
    host_memory_kib: typing.Optional[int]
    host_memory_source: typing.Optional[str]
    topology: typing.Optional[HostTopology]
    topology_error: typing.Optional[str]
    gpus: typing.List[GPUChoice]
    pools: typing.List[PoolInfo]
    networks: typing.Dict[str, bool]
    virtio_win_hint: typing.Optional[str] = None

    @property
    def ready_gpus(self):
        return [gpu for gpu in self.gpus if gpu.ready]

    def gpu(self, address):
        """The GPUChoice whose display function is ``address``, or None"""
        return next((gpu for gpu in self.gpus if gpu.address == address), None)

    def pool(self, name):
        """The PoolInfo of the active pool ``name``, or None"""
        return next((pool for pool in self.pools if pool.name == name), None)


def _connection_problem(conn):
    if not conn.is_qemu():
        return _("blueVM creates QEMU/KVM VMs. Connect to qemu:///system.")
    if conn.is_qemu_unprivileged():
        return _(
            "PCI passthrough of the GPU needs the system libvirt daemon (qemu:///system). This "
            "connection is a user session."
        )
    return None


def _host_memory(conn, hfs):
    """(KiB, source) of the host memory, or (None, None)"""
    if hfs is not None:
        kib = provisioning.meminfo_value_kib(hfs.read_text("/proc/meminfo"), "MemTotal")
        if kib:
            return kib, MEMORY_SOURCE_MEMINFO
    try:
        # virNodeInfo, whose memory the Python binding gives in MiB
        mib = int(conn.getInfo()[1])
    except Exception as e:
        log.debug("Cannot read the memory size of the host: %s", e)
        return None, None
    if mib <= 0:
        return None, None
    return mib * 1024, MEMORY_SOURCE_NODEINFO


def _host_topology(conn, hfs, topology):
    """(HostTopology, None), or (None, translated error)"""
    if topology is not None:
        return topology, None
    try:
        return HostTopology.from_conn(conn, hostfs=hfs), None
    except ValueError as e:
        log.debug("Cannot read the CPU topology of the host: %s", e)
        return None, str(e)


def _device_name(info):
    """libvirt's product name of a PCIDeviceInfo, or its ids"""
    if info.product_name:
        return info.product_name
    if info.vendor_id is not None and info.product_id is not None:
        return "%04x:%04x" % (info.vendor_id, info.product_id)
    return _("Unknown device")


def _iommu_reason(gpu):
    """Translated reason why the IOMMU group keeps a GPUInfo from a VM"""
    if gpu.iommu_status == IOMMU_NONE:
        return _(
            "The IOMMU is off, so this GPU cannot go to a VM. The Host Check shows how to turn "
            "it on."
        )
    shared = [str(problem.address) for problem in gpu.problems if problem.code == PROBLEM_FOREIGN]
    if shared:
        return _(
            "This GPU shares its IOMMU group with devices that the host uses: %(devices)s. The "
            "Host Check shows the details."
        ) % {"devices": ", ".join(shared)}
    return _(
        "blueVM cannot tell whether the IOMMU group of this GPU can go to a VM. The Host Check "
        "shows the details."
    )


def _pci_devices(conn, dom, flags):
    """The addresses of the PCI devices in the XML of a VM"""
    hostdevs = parse_guest(conn, dom.XMLDesc(flags)).devices.hostdev
    return {provisioning.hostdev_address(dev) for dev in hostdevs if dev.type == "pci"}


def _vm_devices(conn):
    """
    (name, PCI devices that it runs with, PCI devices of its next start) of
    each VM, sorted by name
    """
    vms = []
    for dom in conn.listAllDomains():
        name = dom.name()
        try:
            stored = _pci_devices(conn, dom, libvirt.VIR_DOMAIN_XML_INACTIVE)
            used = _pci_devices(conn, dom, 0) if dom.isActive() else set()
        except libvirt.libvirtError as e:
            # Undefined since libvirt listed it
            log.debug("Skipping the VM %s: %s", name, e)
            continue
        vms.append((name, used, stored))
    return sorted(vms, key=lambda vm: vm[0])


def _gpu_choice(gpu, hfs, vm_devices):
    boot_vga = provisioning.boot_vga_state(hfs, gpu.address)
    reason = None
    # First what the user cannot change
    if gpu.has_host_usb:
        reason = usb_gpu_reason() + " " + usb_gpu_advice()
    elif boot_vga is True:
        reason = _(
            "The firmware uses this GPU for its boot display, so it must stay with the host. "
            "Make the integrated GPU the primary display in the firmware setup, then check again."
        )
    elif gpu.iommu_status != IOMMU_READY:
        reason = _iommu_reason(gpu)
    functions = [
        FunctionInfo(
            info.address,
            _device_name(info),
            info.pci_class,
            info.is_display,
            (info.driver or "") if info.driver_known else None,
        )
        for info in sorted(gpu.functions, key=lambda info: info.address)
    ]
    addresses = {function.address for function in functions}
    vms = {
        name: bool(used & addresses)
        for name, used, stored in vm_devices
        if (used | stored) & addresses
    }
    return GPUChoice(
        gpu.address, _device_name(gpu.device), functions, boot_vga, reason is None, reason, vms
    )


def _nvidia_gpus(conn, hfs):
    if hfs is None:
        gpus = find_gpus(conn)
    else:
        gpus = find_gpus(conn, sysfs_class_lookup(hfs), sysfs_driver_lookup(hfs))
    vm_devices = _vm_devices(conn)
    return [_gpu_choice(gpu, hfs, vm_devices) for gpu in gpus if gpu.kind == GPU_NVIDIA]


def _active_pools(conn):
    # The connection gate also has to work for a driver without storage pools
    if not conn.support.conn_storage():
        return []
    pools = []
    for pool in conn.listAllStoragePools(libvirt.VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
        name = pool.name()
        try:
            info = pool.info()
            uuid = pool.UUIDString()
            xmlobj = StoragePool(conn, parsexml=pool.XMLDesc(0))
        except libvirt.libvirtError as e:
            # Undefined since libvirt listed it
            log.debug("Skipping the storage pool %s: %s", name, e)
            continue
        pools.append(
            PoolInfo(
                name=name,
                uuid=uuid,
                pool_type=xmlobj.type,
                target_path=xmlobj.target_path,
                capacity=info[1],
                available=info[3],
                is_default=name == _DEFAULT_POOL_NAME,
                can_create_qcow2=xmlobj.type in QCOW2_POOL_TYPES,
            )
        )
    return sorted(pools, key=lambda pool: (not pool.is_default, pool.name))


def _network_states(conn):
    if not conn.support.conn_network():
        return {}
    networks = {}
    for net in conn.listAllNetworks():
        name = net.name()
        try:
            networks[name] = bool(net.isActive())
        except libvirt.libvirtError as e:
            # Undefined since libvirt listed it
            log.debug("Skipping the network %s: %s", name, e)
    return networks


def refresh_pools(conn):
    """
    Have libvirt read the folders of the active storage pools for a new disk
    again, one after the other. Only then does it measure the free space and
    see which files are there. Without this, gather_host_facts() gives the
    free space of the last refresh, and disk_users() can fail on a file that
    was deleted by hand. A refresh changes nothing in the folder, but
    libvirt stops a pool whose folder it cannot read.

    A pool that libvirt cannot refresh now, for example while a volume is
    made in it, keeps its old numbers and is no error. So does every pool of
    the type netfs: its refresh waits for the server, without an end when
    that is gone.
    """
    try:
        pools = conn.listAllStoragePools(_REFRESHED_POOLS)
    except libvirt.libvirtError as e:
        # Also from a driver without storage pools
        log.debug("Cannot list the storage pools to refresh them: %s", e)
        return
    for pool in pools:
        try:
            pool.refresh(0)
        except libvirt.libvirtError as e:
            log.debug("Cannot refresh the storage pool %s: %s", pool.name(), e)


def gather_host_facts(conn, hostfs=None, topology=None):
    """
    Read what the wizard needs to know about the host behind ``conn`` and
    return it as HostFacts. Reads only: no pool or network is refreshed or
    started, so call refresh_pools() first for the free space of now. Host
    files come from local_hostfs(conn, hostfs), and never on a remote
    connection, whatever ``hostfs`` is. ``topology`` replaces the
    HostTopology of the connection, for example in tests.
    """
    remote = conn.is_remote()
    hfs = None if remote else local_hostfs(conn, hostfs)
    memory_kib, memory_source = _host_memory(conn, hfs)
    topology, topology_error = _host_topology(conn, hfs, topology)
    hint = None
    if hfs is not None and hfs.exists(VIRTIO_WIN_HINT):
        hint = VIRTIO_WIN_HINT
    return HostFacts(
        uri=conn.getURI(),
        is_remote=remote,
        conn_problem=_connection_problem(conn),
        host_files_read=hfs is not None,
        host_memory_kib=memory_kib,
        host_memory_source=memory_source,
        topology=topology,
        topology_error=topology_error,
        gpus=_nvidia_gpus(conn, hfs),
        pools=_active_pools(conn),
        networks=_network_states(conn),
        virtio_win_hint=hint,
    )


###########
# Choices #
###########


@dataclasses.dataclass
class WizardChoices:
    """
    What the user chose. ``cpu_strategy`` None is the automatic choice of
    plan_cpus(), ``disk_gib`` None the size of suggest_disk_gib(), and
    ``volume_name`` None the name of suggest_volume_name(). ``pool_uuid``
    is PoolInfo.uuid from when the pool was chosen: another pool under the
    same name is refused. ``disk_growth_ack`` and ``disk_shared_ack`` are
    the ticks of the media page.
    """

    name: str = DEFAULT_VM_NAME
    memory_profile: str = PROFILE_DEFAULT
    custom_gib: typing.Optional[int] = None
    cpu_strategy: typing.Optional[str] = None
    max_vm_cores: typing.Optional[int] = None
    install_iso: typing.Optional[str] = None
    virtio_win_iso: typing.Optional[str] = None
    disk_mode: str = DISK_NEW
    pool_name: typing.Optional[str] = None
    pool_uuid: typing.Optional[str] = None
    volume_name: typing.Optional[str] = None
    disk_gib: typing.Optional[int] = None
    disk_path: typing.Optional[str] = None
    disk_growth_ack: bool = False
    disk_shared_ack: bool = False
    gpu_address: typing.Optional[PCIAddress] = None
    looking_glass: bool = True
    lg_width: int = 1920
    lg_height: int = 1080


@dataclasses.dataclass
class Problem:
    """
    A translated message about a choice. SEVERITY_ERROR blocks Forward and
    Create, SEVERITY_WARNING is only shown. ``field`` names the
    WizardChoices field, or is None.
    """

    page: str
    field: typing.Optional[str]
    severity: str
    message: str


@dataclasses.dataclass
class CPUOption:
    """A CPU strategy that this host supports; ``label`` is translated"""

    strategy: str
    plan: CPUPlan
    recommended: bool
    label: str


def _error(page, field, message):
    return Problem(page, field, SEVERITY_ERROR, message)


def _warning(page, field, message):
    return Problem(page, field, SEVERITY_WARNING, message)


def _quoted(names):
    return ", ".join("'%s'" % name for name in names)


def format_size(size):
    """``size`` bytes as text, rounded down: it never shows more than there is"""
    size = max(0, int(size))
    if size < _GIB:
        return "%d MiB" % (size // _MIB)
    if size % _GIB == 0:
        return "%d GiB" % (size // _GIB)
    return "%d.%d GiB" % divmod(size * 10 // _GIB, 10)


def suggest_vm_name(conn):
    """DEFAULT_VM_NAME, or with -2, -3 ... when a VM has that name"""

    def collides(name):
        return generatename.check_libvirt_collision(conn.lookupByName, name)

    if not collides(DEFAULT_VM_NAME):
        return DEFAULT_VM_NAME
    return generatename.generate_name(DEFAULT_VM_NAME, collides, start_num=2)


def suggest_volume_name(conn, pool_name, vm_name):
    """
    <vm_name>.qcow2, or <vm_name>-2.qcow2 and so on: the first name that the
    pool does not list. The pool is neither refreshed nor started, so unlike
    upstream this never assigns it to a StorageVolume.
    """
    pool = conn.storagePoolLookupByName(pool_name)

    def collides(name):
        return generatename.check_libvirt_collision(pool.storageVolLookupByName, name)

    return generatename.generate_name(vm_name, collides, suffix="." + _DISK_FORMAT, start_num=2)


def _room_gib(available):
    return available // _GIB - HOST_DISK_RESERVE_GIB


def disk_room_gib(pool):
    """
    The largest new disk, in GiB, that leaves HOST_DISK_RESERVE_GIB of the
    pool free when it is full. A larger one needs the growth tick. Zero or
    negative when the pool has not even the reserve.
    """
    return _room_gib(pool.available)


def suggest_disk_gib(pool):
    """The suggested size of a new disk in ``pool`` (a PoolInfo), see O-W2"""
    return max(MIN_DISK_GIB, min(DEFAULT_DISK_GIB, disk_room_gib(pool)))


def _overhead_kib(choices):
    """What the start hook counts for QEMU while the VM installs Windows"""
    domain = qemuhook.DomainInfo(choices.name, None)
    domain.video_kib = _SETUP_VIDEO_KIB
    if choices.looking_glass:
        domain.shmem_kib = looking_glass_shmem_mib(choices.lg_width, choices.lg_height) * 1024
    return qemuhook.overhead_kib(domain)


def max_memory_gib(choices, facts):
    """
    The most memory, in GiB, that this host can give the VM of ``choices``,
    or None when the size of the host memory is unknown
    """
    if not facts.host_memory_kib:
        return None
    return max_vm_gib(facts.host_memory_kib, _overhead_kib(choices))


def memory_plan(choices, facts):
    """The MemoryPlan of the memory choice; raises ValueError"""
    total = facts.host_memory_kib
    overhead = _overhead_kib(choices)
    max_gib = max_memory_gib(choices, facts)
    if max_gib is not None and max_gib < WIN11_MIN_MEMORY_GIB:
        raise ValueError(
            _(
                "The host has %(total)s of memory. That is too little for Windows 11 in a VM: "
                "Windows needs %(windows)d GiB, the host %(min)d GiB and QEMU about %(qemu)d MiB."
            )
            % {
                "total": format_size(total * _KIB),
                "windows": WIN11_MIN_MEMORY_GIB,
                "min": HOST_MIN_GIB,
                "qemu": overhead // 1024,
            }
        )
    if choices.memory_profile != MEMORY_CUSTOM:
        return plan_memory(choices.memory_profile, host_total_kib=total, overhead_kib=overhead)
    if choices.custom_gib is None:
        # plan_memory() would use the size of the default profile
        raise ValueError(_("Enter how much memory the VM gets."))
    return plan_memory(
        PROFILE_DEFAULT, vm_gib=choices.custom_gib, host_total_kib=total, overhead_kib=overhead
    )


def cpu_plan(choices, facts):
    """The CPUPlan of the CPU choice; raises ValueError"""
    if facts.topology is None:
        raise ValueError(
            facts.topology_error or _("blueVM could not read the CPU topology of the host.")
        )
    return plan_cpus(facts.topology, choices.max_vm_cores, choices.cpu_strategy)


def _strategy_label(strategy):
    return {
        STRATEGY_HYBRID: _("P-cores for Windows, E-cores for the host"),
        STRATEGY_L3: _("The cores of one L3 cache for Windows, the others for the host"),
        STRATEGY_DEFAULT: _("All cores but the first for Windows"),
    }[strategy]


def cpu_options(topology, max_vm_cores=None):
    """
    The CPU strategies that work on ``topology`` (a HostTopology or None),
    as CPUOption. ``recommended`` marks the one that plan_cpus() picks on
    its own.
    """
    if topology is None:
        return []
    try:
        automatic = plan_cpus(topology, max_vm_cores).strategy
    except ValueError as e:
        log.debug("No automatic CPU plan: %s", e)
        automatic = None
    options = []
    for strategy in (STRATEGY_HYBRID, STRATEGY_L3, STRATEGY_DEFAULT):
        try:
            plan = plan_cpus(topology, max_vm_cores, strategy)
        except ValueError as e:
            log.debug("Not offering the CPU strategy %s: %s", strategy, e)
            continue
        options.append(CPUOption(strategy, plan, strategy == automatic, _strategy_label(strategy)))
    return options


##################
# Storage safety #
##################


def _device_text(path, is_disk):
    if is_disk:
        text = _(
            "'%(path)s' is a disk or partition of this computer, not a disk image. Windows Setup "
            "could erase it, and with it Fedora, a native Windows installation or the shared EFI "
            "system partition. blueVM uses disk image files and file volumes only; dedicated "
            "disks are not supported yet."
        )
    else:
        text = _(
            "'%(path)s' is a device, not an ISO image file. blueVM attaches ISO image files and "
            "file volumes only."
        )
    return text % {"path": path}


def _volume_kind_text(path, kind):
    kinds = {
        libvirt.VIR_STORAGE_VOL_BLOCK: _("block device"),
        libvirt.VIR_STORAGE_VOL_DIR: _("directory"),
        libvirt.VIR_STORAGE_VOL_NETWORK: _("network"),
        libvirt.VIR_STORAGE_VOL_NETDIR: _("network directory"),
        libvirt.VIR_STORAGE_VOL_PLOOP: _("ploop"),
    }
    return _(
        "The storage volume '%(path)s' is a %(kind)s volume. blueVM uses file volumes only, so "
        "that Windows Setup never writes to a disk or partition of this computer."
    ) % {"path": path, "kind": kinds.get(kind) or _("type %d") % kind}


def _missing_text(role):
    return {
        ROLE_DISK: _("Choose the disk image file for the VM."),
        ROLE_WINDOWS: _("Choose the Windows 11 ISO."),
        ROLE_VIRTIO_WIN: _(
            "Choose the virtio-win ISO. Windows Setup needs its storage driver to see the disk "
            "of the VM."
        ),
    }[role]


def _not_found_text(path, role):
    return {
        ROLE_DISK: _("The disk image '%s' was not found or cannot be read."),
        ROLE_WINDOWS: _("The Windows ISO '%s' was not found or cannot be read."),
        ROLE_VIRTIO_WIN: _("The virtio-win ISO '%s' was not found or cannot be read."),
    }[role] % path


def _storage_error(conn, path, role):
    """Translated reason why ``path`` is not safe or not usable, or None"""
    is_disk = role == ROLE_DISK
    remote = conn.is_remote()
    vol = volume_at(conn, path)
    if vol is not None:
        try:
            kind = vol.info()[0]
        except libvirt.libvirtError as e:
            log.debug("Cannot read the volume %s: %s", path, e)
            return _not_found_text(path, role)
        if kind != libvirt.VIR_STORAGE_VOL_FILE:
            return _volume_kind_text(path, kind)
        return _device_text(path, is_disk) if is_host_device(path, remote) else None
    if remote:
        return _(
            "'%(path)s' cannot be used. On a remote connection, the path must be a volume of an "
            "active storage pool."
        ) % {"path": path}
    if is_host_device(path, remote):
        return _device_text(path, is_disk)
    try:
        mode = os.stat(path).st_mode
    except OSError as e:
        log.debug("Cannot stat %s: %s", path, e)
        return _not_found_text(path, role)
    if not stat.S_ISREG(mode):
        if is_disk:
            text = _("'%(path)s' is not a regular file, so it cannot be a disk image.")
        else:
            text = _("'%(path)s' is not a regular file, so it cannot be an ISO image.")
        return text % {"path": path}
    return None


def _read_iso_descriptor(path):
    """
    (size of the file, its volume descriptor) of the local file ``path``, or
    None when blueVM cannot read it. That is no problem: QEMU has to read the
    file, and libvirt often gives the images of its pools to root alone.
    """
    try:
        info = os.stat(path)
        # Opening a FIFO would block
        if not stat.S_ISREG(info.st_mode):
            return None
        with open(path, "rb", buffering=0) as image:
            image.seek(_ISO_DESCRIPTOR)
            return info.st_size, image.read(_ISO_DESCRIPTOR_BYTES)
    except OSError as e:
        log.debug("Cannot read the header of %s: %s", path, e)
        return None


def _iso_problems(path, role):
    """What the content of the local file ``path`` says against its ISO ``role``"""
    found = _read_iso_descriptor(path)
    if found is None:
        return []
    size, descriptor = found
    field = _ROLE_FIELDS[role]
    names = {"path": path}
    if descriptor[1:6] != b"CD001":
        return [_error(PAGE_MEDIA, field, _("'%(path)s' is not an ISO image.") % names)]
    blocks = int.from_bytes(descriptor[80:84], "little")
    total = blocks * int.from_bytes(descriptor[128:130], "little")
    if total > size:
        # Not "0 MiB" when only the last bytes are missing
        names.update(missing=format_size(max(_MIB, total - size)), total=format_size(total))
        message = _(
            "'%(path)s' is incomplete: %(missing)s of %(total)s are missing. Download it again."
        )
        return [_error(PAGE_MEDIA, field, message % names)]

    volume_name = descriptor[40:72].decode("ascii", "replace").upper()
    is_virtio_win = volume_name.startswith("VIRTIO-WIN")
    if role == ROLE_WINDOWS and is_virtio_win:
        message = _(
            "'%(path)s' is the virtio-win ISO with the drivers, not the Windows 11 ISO. It "
            "belongs in the field 'virtio-win ISO'."
        )
        return [_error(PAGE_MEDIA, field, message % names)]
    if role == ROLE_VIRTIO_WIN and not is_virtio_win:
        if volume_name.startswith(("CCCOMA_", "SSS_X64")) or "X64FRE" in volume_name:
            message = _(
                "'%(path)s' looks like the Windows ISO, not like the virtio-win ISO. Choose the "
                "virtio-win ISO: without its storage driver, Windows Setup cannot see the disk "
                "of the VM."
            )
        else:
            message = _(
                "'%(path)s' does not look like the virtio-win ISO. If it has no virtio storage "
                "driver, Windows Setup cannot see the disk of the VM. The virtio-win ISO has "
                "that driver."
            )
        return [_warning(PAGE_MEDIA, field, message % names)]
    return []


def storage_problems(conn, path, role):
    """
    The problems of the media page with one storage path. ``role`` is
    ROLE_DISK, ROLE_WINDOWS or ROLE_VIRTIO_WIN. A volume must be a file
    volume; any other path must be a regular file of this computer and not
    a device, also behind a link. On a remote connection only volumes are
    accepted. An ISO of this computer must also have the content of its role,
    as far as blueVM can read it. Reads only.
    """
    path = storage_path(conn, path)
    message = _storage_error(conn, path, role) if path else _missing_text(role)
    if message:
        return [_error(PAGE_MEDIA, _ROLE_FIELDS[role], message)]
    if role == ROLE_DISK or conn.is_remote():
        return []
    return _iso_problems(path, role)


def guest_storage_problems(guest, is_remote):
    """
    Translated reasons why a disk or DVD drive of the built ``guest`` is not
    an image file: the authoritative check, on what libvirt would get. A
    path can have become a device since the media page checked it.
    """
    problems = []
    for disk in guest.devices.disk:
        path = disk.get_source_path()
        if disk.type == DeviceDisk.TYPE_FILE and not (path and is_host_device(path, is_remote)):
            continue
        if disk.type in (DeviceDisk.TYPE_FILE, DeviceDisk.TYPE_BLOCK):
            problems.append(_device_text(path or disk.type, not disk.is_cdrom()))
        else:
            problems.append(
                _(
                    "The storage '%(path)s' has the type %(type)s. blueVM uses disk image files, "
                    "ISO image files and file volumes only."
                )
                % {"path": path or disk.target, "type": disk.type}
            )
    return problems


def _shared_text(users, names):
    return ngettext(
        "The VM %(names)s also uses %(path)s. Windows Setup can erase that disk, and then this "
        "VM loses its data.",
        "The VMs %(names)s also use %(path)s. Windows Setup can erase that disk, and then these "
        "VMs lose their data.",
        len(users),
    ) % dict(names, names=_quoted(users))


def _disk_user_errors(path, users, accepted):
    """
    Translated reasons not to install Windows on the image ``path`` with
    the DiskUsers ``users``. ``accepted`` names the VMs that the user knows
    and ticked; a running VM or an image built on ``path`` stays an error.
    """
    names = {"path": path}
    errors = []
    if users.running:
        errors.append(
            ngettext(
                "The VM %(names)s is running and uses %(path)s. Writing Windows onto that disk "
                "would corrupt it. Shut the VM down or choose another disk.",
                "The VMs %(names)s are running and use %(path)s. Writing Windows onto that disk "
                "would corrupt it. Shut the VMs down or choose another disk.",
                len(users.running),
            )
            % dict(names, names=_quoted(users.running))
        )
    if users.is_backing_file:
        errors.append(
            _(
                "%(path)s is the backing file of another disk image. Windows Setup would corrupt "
                "every image built on it."
            )
            % names
        )
    others = [name for name in users.names if name not in users.running and name not in accepted]
    if others:
        errors.append(
            _shared_text(others, names)
            + " "
            + _("Tick 'Use this disk anyway' only if you are sure.")
        )
    return errors


def _volume_user_errors(path, users):
    """
    Translated reasons not to make a new volume at ``path`` with the
    DiskUsers ``users``. A VM or an overlay can still name a volume that was
    deleted, and would get this one.
    """
    names = {"path": path, "names": _quoted(users.names)}
    errors = []
    if users.names:
        errors.append(
            ngettext(
                "The VM %(names)s already uses %(path)s, so both VMs would have the same disk. "
                "Choose another name for the new VM or its disk volume, or remove that disk from "
                "the VM %(names)s first.",
                "The VMs %(names)s already use %(path)s, so all these VMs would have the same "
                "disk. Choose another name for the new VM or its disk volume, or remove that disk "
                "from the VMs %(names)s first.",
                len(users.names),
            )
            % names
        )
    if users.is_backing_file:
        errors.append(
            _(
                "%(path)s is the backing file of another disk image, which would then be built on "
                "the new disk. Choose another name for the new VM or its disk volume."
            )
            % names
        )
    return errors


def _erase_text(path):
    return _("Windows Setup can erase everything on %(path)s.") % {"path": path}


###############
# Page checks #
###############


def _host_problems(facts, results):
    problems = []
    if facts.conn_problem:
        problems.append(_error(PAGE_HOST, None, facts.conn_problem))
    if not results:
        problems.append(_error(PAGE_HOST, None, _("The Host Check has no results yet.")))
    for result in results or ():
        if result.check_id in CREATE_BLOCKING_CHECKS and result.status == hostcheck.STATUS_ERROR:
            message = _("%(title)s: %(detail)s") % {
                "title": result.title,
                "detail": result.detail,
            }
            problems.append(_error(PAGE_HOST, None, message))
    if not facts.ready_gpus:
        # The host page goes on with each GPU and its reason. Without a GPU, the
        # Host Check results further down say so.
        message = _("No NVIDIA GPU is ready for passthrough. The lines below say why.")
        problems.append(_error(PAGE_HOST, None, message))
    return problems


def _name_error(name, max_chars):
    """Translated reason why ``name`` cannot name a VM or its volume, or None"""
    if not VM_NAME_RE.fullmatch(name):
        return _("Use only letters, digits, dots, hyphens and underscores.")
    if name in (".", ".."):
        return _("The name cannot be '.' or '..'. Add a letter or a digit.")
    if len(name) > max_chars:
        return _("Use at most %(max)d characters.") % {"max": max_chars}
    return None


def _name_problems(conn, name):
    message = _name_error(name, MAX_VM_NAME_CHARS)
    if message:
        return [_error(PAGE_RESOURCES, "name", message)]
    try:
        Guest.validate_name(conn, name)
    except ValueError as e:
        message = _("%(error)s The name '%(name)s' is free.") % {
            "error": e,
            "name": suggest_vm_name(conn),
        }
        return [_error(PAGE_RESOURCES, "name", message)]
    return []


def _resource_plans(choices, facts):
    """(MemoryPlan, CPUPlan, problems); a plan that is an error is None"""
    plans = []
    problems = []
    for field, make_plan in (("memory_profile", memory_plan), ("cpu_strategy", cpu_plan)):
        try:
            plans.append(make_plan(choices, facts))
        except ValueError as e:
            plans.append(None)
            problems.append(_error(PAGE_RESOURCES, field, str(e)))
    return plans[0], plans[1], problems


def _resource_problems(conn, choices, facts):
    memory, cpu, problems = _resource_plans(choices, facts)
    problems = _name_problems(conn, choices.name) + problems
    for field, plan in (("memory_profile", memory), ("cpu_strategy", cpu)):
        if plan is not None:
            problems += [_warning(PAGE_RESOURCES, field, text) for text in plan.warnings]
    if facts.host_memory_kib is None:
        message = _(
            "blueVM could not read how much memory the host has, so it cannot check what is left "
            "for the host."
        )
        problems.append(_warning(PAGE_RESOURCES, "memory_profile", message))
    return problems


def _growth_text(pool_name, available, gib):
    return _(
        "The pool '%(pool)s' has %(free)s free. A disk of %(size)d GiB can grow until less than "
        "%(reserve)d GiB is left for the host, and then the host system and the VM stop working "
        "properly."
    ) % {
        "pool": pool_name,
        "free": format_size(available),
        "size": gib,
        "reserve": HOST_DISK_RESERVE_GIB,
    }


def _growth_error(pool_name, available, gib):
    """The growth text and what to do about it, for a disk above the room"""
    room = _room_gib(available)
    if room > 0:
        advice = _(
            "Choose at most %(max)d GiB, or tick 'I understand that this disk can grow until it "
            "fills this computer's storage'."
        ) % {"max": room}
    else:
        advice = _(
            "Choose a pool with more free space, or tick 'I understand that this disk can grow "
            "until it fills this computer's storage'."
        )
    return _growth_text(pool_name, available, gib) + " " + advice


def _default_pool_text():
    return _(
        "This pool is usually on the same file system as the host system. As Windows fills its "
        "disk, the host has less space."
    )


def _pool_changed_text(name):
    return _(
        "The storage pool '%(pool)s' is not the one you chose: its UUID changed. Choose the pool "
        "again."
    ) % {"pool": name}


def _pool_gone_text(name):
    return _(
        "The storage pool '%(pool)s' is not active or does not exist any more. Choose another pool."
    ) % {"pool": name}


def _pool_moved_text(name):
    return _(
        "The storage pool '%(pool)s' has another folder now. Review the choices and create again."
    ) % {"pool": name}


def _pool_folder(conn, pool):
    """The folder that libvirt has now for ``pool``, a virStoragePool"""
    return StoragePool(conn, parsexml=pool.XMLDesc(0)).target_path


def _chosen_pool(conn, choices, facts):
    """
    (PoolInfo, None) of the chosen pool, with the folder and the free space
    that it has now, or (None, translated reason) when the new disk cannot go
    there.
    """
    name = choices.pool_name
    if not name:
        return None, _("Choose a storage pool for the new disk.")
    pool = facts.pool(name)
    if pool is None:
        return None, _pool_gone_text(name)
    if not pool.can_create_qcow2:
        return None, _(
            "blueVM cannot create a qcow2 volume in the storage pool '%(pool)s' of type %(type)s. "
            "Choose a pool of type dir, fs or netfs."
        ) % {"pool": name, "type": pool.pool_type}
    if pool.uuid != choices.pool_uuid:
        return None, _pool_changed_text(name)
    # The facts can be older than this check
    try:
        live = conn.storagePoolLookupByName(name)
        if live.UUIDString() != pool.uuid:
            return None, _pool_changed_text(name)
        if not live.isActive():
            return None, _pool_gone_text(name)
        folder = _pool_folder(conn, live)
        return dataclasses.replace(pool, target_path=folder, available=live.info()[3]), None
    except libvirt.libvirtError as e:
        log.debug("Cannot look up the storage pool %s: %s", name, e)
        return None, _pool_gone_text(name)


def _volume_name_error(conn, pool, name):
    """Translated reason why the pool cannot create the volume ``name``, or None"""
    reason = _name_error(name, MAX_VOLUME_NAME_CHARS)
    if reason:
        return _("The name of the disk volume is not valid. %(reason)s") % {"reason": reason}
    live = conn.storagePoolLookupByName(pool.name)
    if generatename.check_libvirt_collision(live.storageVolLookupByName, name):
        return _(
            "The storage pool '%(pool)s' already has a volume '%(name)s'. Choose another name."
        ) % {"pool": pool.name, "name": name}
    return None


def _is_disk_size(gib):
    return isinstance(gib, int) and not isinstance(gib, bool) and gib > 0


def _size_problems(choices, pool, gib):
    problems = []
    if gib > disk_room_gib(pool):
        if choices.disk_growth_ack:
            message = _growth_text(pool.name, pool.available, gib)
            problems.append(_warning(PAGE_MEDIA, "disk_gib", message))
        else:
            message = _growth_error(pool.name, pool.available, gib)
            problems.append(_error(PAGE_MEDIA, "disk_gib", message))
    if gib < MIN_DISK_GIB:
        message = _(
            "Windows 11 needs a disk of at least %(min)d GiB. Windows Setup may refuse a disk of "
            "%(size)d GiB."
        ) % {"min": MIN_DISK_GIB, "size": gib}
        problems.append(_warning(PAGE_MEDIA, "disk_gib", message))
    return problems


def _plan_volume(conn, choices, facts):
    """
    (NewVolume, problems) of a new disk. The volume is None when an error
    of the pool, the name or the size keeps blueVM from planning it.
    """
    pool, message = _chosen_pool(conn, choices, facts)
    if message:
        return None, [_error(PAGE_MEDIA, "pool_name", message)]
    problems = []
    name = choices.volume_name
    if name is None:
        name = suggest_volume_name(conn, pool.name, choices.name)
    message = _volume_name_error(conn, pool, name)
    if message:
        problems.append(_error(PAGE_MEDIA, "volume_name", message))
    gib = suggest_disk_gib(pool) if choices.disk_gib is None else choices.disk_gib
    if not _is_disk_size(gib):
        message = _("The disk size must be a whole number of GiB, at least 1.")
        problems.append(_error(PAGE_MEDIA, "disk_gib", message))
    volume = None
    if not problems:
        path = os.path.join(pool.target_path, name)
        volume = NewVolume(pool.name, pool.uuid, name, gib, path, pool.available)
        errors = _volume_user_errors(path, disk_users(conn, path))
        problems += [_error(PAGE_MEDIA, "volume_name", text) for text in errors]
        problems += _size_problems(choices, pool, gib)
    if pool.is_default:
        problems.append(_warning(PAGE_MEDIA, "pool_name", _default_pool_text()))
    return volume, problems


def _existing_disk_problems(conn, choices):
    problems = storage_problems(conn, choices.disk_path, ROLE_DISK)
    path = storage_path(conn, choices.disk_path)
    if not path:
        return problems
    users = disk_users(conn, path)
    accepted = users.names if choices.disk_shared_ack else ()
    problems += [
        _error(PAGE_MEDIA, "disk_path", text) for text in _disk_user_errors(path, users, accepted)
    ]
    problems.append(_warning(PAGE_MEDIA, "disk_path", _erase_text(path)))
    if choices.disk_shared_ack and users.names:
        text = _shared_text(users.names, {"path": path})
        problems.append(_warning(PAGE_MEDIA, "disk_path", text))
    return problems


def _same_file_problems(conn, choices):
    """The errors for a file that is chosen for two roles"""
    chosen = [("install_iso", choices.install_iso), ("virtio_win_iso", choices.virtio_win_iso)]
    if choices.disk_mode == DISK_EXISTING:
        chosen.append(("disk_path", choices.disk_path))
    problems = []
    seen = []
    for field, path in chosen:
        path = storage_path(conn, path)
        if not path:
            continue
        if any(same_file(conn, path, other) for other in seen):
            message = _(
                "'%(path)s' is chosen twice. The Windows ISO, the virtio-win ISO and the disk "
                "must be different files."
            ) % {"path": path}
            problems.append(_error(PAGE_MEDIA, field, message))
        seen.append(path)
    return problems


def _media_problems(conn, choices, facts):
    problems = storage_problems(conn, choices.install_iso, ROLE_WINDOWS)
    problems += storage_problems(conn, choices.virtio_win_iso, ROLE_VIRTIO_WIN)
    if choices.disk_mode == DISK_NEW:
        problems += _plan_volume(conn, choices, facts)[1]
    elif choices.disk_mode == DISK_EXISTING:
        problems += _existing_disk_problems(conn, choices)
    else:
        raise ValueError("Unknown disk mode %r" % (choices.disk_mode,))
    return problems + _same_file_problems(conn, choices)


def _gpu_error(choices, facts):
    """Translated reason why the VM cannot get the chosen GPU, or None"""
    if choices.gpu_address is None:
        return _("Choose the NVIDIA GPU for the VM.")
    gpu = facts.gpu(choices.gpu_address)
    if gpu is None:
        return _("The host has no NVIDIA GPU at %(address)s. Check the host again.") % {
            "address": str(choices.gpu_address)
        }
    if not gpu.ready:
        return _("%(name)s at %(address)s is not ready for passthrough: %(reason)s") % {
            "name": gpu.name,
            "address": str(gpu.address),
            "reason": gpu.not_ready_reason,
        }
    return None


def gpu_vm_texts(gpu):
    """
    A translated note for each VM that has the GPUChoice ``gpu`` already. The
    new VM may get it too: libvirt runs only one of them at a time.
    """
    texts = []
    for name, runs in gpu.vms.items():
        text = _("The VM %(name)s uses this card too. Only one of them can run at a time.")
        if runs:
            text += " " + _("It runs now.")
        texts.append(text % {"name": _quoted([name])})
    return texts


def _driver_text(function):
    """Translated state of a GPU function that is not known to be on vfio-pci"""
    names = {"address": str(function.address), "driver": function.driver}
    if function.driver is None:
        return _("blueVM cannot see which host driver uses %(address)s.") % names
    if function.driver == "":
        return _("No host driver uses %(address)s, but it is not bound to vfio-pci.") % names
    return _("The host driver %(driver)s uses %(address)s.") % names


def _gpu_warning(gpu, results):
    """
    What the start needs from the chosen GPU, translated, or None when its
    functions are on vfio-pci. The drivers are those of the host facts:
    readiness_items() tells the same before Create and before every start.
    """
    busy = [function for function in gpu.functions if function.driver != _VFIO_DRIVER]
    if not busy:
        return None
    # Without a driver: the sentences before the hand-off name them all
    texts = [_driver_text(function) for function in busy]
    texts.append(provisioning.gpu_handoff_text(results, busy[0].address, None))
    return " ".join(texts)


def _gpu_problems(choices, facts, results):
    problems = []
    message = _gpu_error(choices, facts)
    if message:
        problems.append(_error(PAGE_GPU, "gpu_address", message))
    else:
        text = _gpu_warning(facts.gpu(choices.gpu_address), results)
        if text:
            problems.append(_warning(PAGE_GPU, "gpu_address", text))
    if choices.looking_glass and (choices.lg_width, choices.lg_height) not in LG_RESOLUTIONS:
        message = _("blueVM does not offer the Looking Glass resolution %(width)sx%(height)s.") % {
            "width": choices.lg_width,
            "height": choices.lg_height,
        }
        problems.append(_error(PAGE_GPU, "lg_width", message))
    return problems


def check_page(conn, page, choices, facts, results=None):
    """
    The Problems of one wizard page (a PAGE_* value) for ``choices`` on the
    host described by ``facts``. ``results`` are the Host Check results.
    build_preview() runs the checks of every page again, so a UI cannot skip
    an error or an acknowledgement. Local paths are checked as profile.py
    does, on the real path. Reads only.
    """
    if page == PAGE_HOST:
        return _host_problems(facts, results)
    if page == PAGE_RESOURCES:
        return _resource_problems(conn, choices, facts)
    if page == PAGE_MEDIA:
        return _media_problems(conn, choices, facts)
    if page == PAGE_GPU:
        return _gpu_problems(choices, facts, results)
    if page == PAGE_SUMMARY:
        preview = build_preview(conn, choices, facts, results)
        return preview.problems + [_warning(PAGE_SUMMARY, None, text) for text in preview.warnings]
    raise ValueError("Unknown wizard page %r" % (page,))


###############
# Path access #
###############


@dataclasses.dataclass
class AccessFixResult:
    """
    The folders that fix_access() opened for ``user``, the error text of
    each folder that failed, and the folders it left out because the user
    chose to ignore them.
    """

    user: typing.Optional[str]
    fixed: typing.List[str]
    errors: typing.Dict[str, str]
    skipped: typing.List[str]

    @property
    def access_fixes(self):
        """``fixed`` as provisioning.AccessFix, for create_vm()"""
        return [provisioning.AccessFix(folder, self.user) for folder in self.fixed]


def fix_access(problems, *, ignored_dirs=(), fixer=None):
    """
    Let QEMU's user search the folders of the AccessProblems, in one call
    of ``fixer(folders, user)``. It defaults to
    diskbackend.set_dirs_searchable(), which changes the folders on this
    computer with setfacl, or with chmod after the first setfacl failure:
    call this only after the user confirmed access_fix_confirmation().
    ``ignored_dirs`` are the folders the user does not want to be asked
    about; they are never changed.
    """
    users = {problem.user for problem in problems}
    if len(users) > 1:
        raise ValueError("Access problems of several users: %s" % sorted(users))
    folders = []
    skipped = []
    for problem in problems:
        for folder in problem.dirs:
            chosen = skipped if folder in ignored_dirs else folders
            if folder not in chosen:
                chosen.append(folder)
    user = users.pop() if users else None
    errors = {}
    if folders:
        if fixer is None:
            fixer = diskbackend.set_dirs_searchable
        errors = dict(fixer(folders, user) or {})
    fixed = [folder for folder in folders if folder not in errors]
    return AccessFixResult(user, fixed, errors, skipped)


def _access_text(problem):
    return _(
        "QEMU runs as user %(user)s and may not search a folder above %(path)s: the first start "
        "fails until QEMU can read %(path)s."
    ) % {"user": problem.user, "path": problem.path}


###########
# Preview #
###########


@dataclasses.dataclass
class NewVolume:
    """
    The disk volume that Create makes. ``path`` is planned, and
    ``available`` the free bytes of the pool as libvirt last measured them.
    """

    pool_name: str
    pool_uuid: str
    name: str
    gib: int
    path: str
    available: int = 0


@dataclasses.dataclass
class CreatePreview:
    """
    What Create would do with a copy of the choices, for the summary page
    and for create_vm(). The texts are translated.

    options: the ProfileOptions of the install build, None when an error
    keeps blueVM from building it; its disk_path is None for a new volume.
    install_xml: the domain XML of that build, without a new volume.
    guest_warnings: the warnings of build_guest(); Create stops when the
    real build has others.
    warnings: memory, CPU, guest and wizard warnings, without duplicates.
    install_only_text, final_change_text, kept_text: the devices that only
    the installation has, the later change, and what stays.
    readiness: "Before the first start". An error there does not block
    Create.
    unguarded_start: another start path would skip blueVM's checks.
    host_items: the other Host Check problems that concern this VM.
    problems: the errors. While there is one, create_vm() refuses.
    """

    choices: WizardChoices
    options: typing.Optional[ProfileOptions]
    memory: typing.Optional[MemoryPlan]
    cpu: typing.Optional[CPUPlan]
    gpu: typing.Optional[GPUChoice]
    new_volume: typing.Optional[NewVolume]
    disk_users: typing.Optional[DiskUsers]
    install_xml: typing.Optional[str]
    guest_warnings: typing.List[str]
    warnings: typing.List[str]
    resources_text: typing.List[str]
    disk_text: typing.List[str]
    install_only_text: typing.List[str]
    final_change_text: typing.List[str]
    kept_text: typing.List[str]
    readiness: typing.List[provisioning.GateItem]
    unguarded_start: bool
    host_items: typing.List[hostcheck.CheckResult]
    access_problems: typing.List[AccessProblem]
    problems: typing.List[Problem]

    @property
    def can_create(self):
        return not self.problems

    @property
    def start_errors(self):
        """The readiness items that keep the VM from starting"""
        return [item for item in self.readiness if item.status == hostcheck.STATUS_ERROR]

    @property
    def before_start_text(self):
        """The sentence above the start errors, or None without one"""
        if not self.start_errors:
            return None
        return _("You can create this VM now, but it cannot start until these are fixed:")

    @property
    def start_warning(self):
        """
        The warning about other start paths while a host driver uses the
        GPU, or None. VMs with managed='no' hostdevs do not need it: libvirt
        refuses to start them then.
        """
        if self.unguarded_start and any(
            item.check_id.startswith(_ITEM_GPU_DRIVER) for item in self.start_errors
        ):
            return _unguarded_text()
        return None


def _unguarded_text():
    return _(
        "Start this VM only with blueVM's Start button. virt-manager's Run button, virsh and "
        "autostart skip blueVM's checks. While the host driver uses the GPU, a start from there "
        "can freeze the desktop."
    )


def memory_text(plan):
    """One line about a MemoryPlan"""
    text = _(
        "Memory: %(vm)d GiB for Windows, in %(page)s huge pages (%(count)s pages), locked while "
        "the VM runs."
    ) % {
        "vm": plan.vm_gib,
        "page": format_size(plan.hugepage_kib * _KIB),
        "count": format(plan.hugepage_count, ","),
    }
    if plan.host_kib is not None:
        host = format_size(plan.host_kib * _KIB)
        text += " " + _("The host keeps about %(host)s.") % {"host": host}
    return text


def cpu_text(plan):
    """One line about a CPUPlan"""
    vcpus = ngettext("%d vCPU", "%d vCPUs", plan.vcpus) % plan.vcpus
    cores = ngettext("%d core", "%d cores", plan.cores) % plan.cores
    threads = ngettext("%d thread each", "%d threads each", plan.threads) % plan.threads
    return _(
        "CPU: %(vcpus)s (%(cores)s, %(threads)s) on host CPUs %(vm)s. The host and QEMU keep "
        "CPUs %(host)s."
    ) % {
        "vcpus": vcpus,
        "cores": cores,
        "threads": threads,
        "vm": format_cpulist(plan.vm_cpus),
        "host": plan.emulator_cpuset,
    }


def _gpu_text(gpu):
    names = {"name": gpu.name, "address": str(gpu.address)}
    others = [function for function in gpu.functions if function.address != gpu.address]
    if not others:
        return _("GPU: %(name)s at %(address)s.") % names
    names["others"] = ", ".join(str(function.address) for function in others)
    if len(others) == 1 and (others[0].pci_class or 0) >> 8 == _SUBCLASS_AUDIO:
        return _("GPU: %(name)s at %(address)s, with its audio function %(others)s.") % names
    return _("GPU: %(name)s at %(address)s, with its other functions %(others)s.") % names


def _display_text(options):
    if not options.looking_glass:
        return _(
            "Display: the monitor on the NVIDIA card. The console window keeps an emulated "
            "second display."
        )
    return _("Display: Looking Glass at %(width)dx%(height)d (%(shmem)d MiB shared memory).") % {
        "width": options.lg_width,
        "height": options.lg_height,
        "shmem": looking_glass_shmem_mib(options.lg_width, options.lg_height),
    }


def _volume_names(volume):
    return {
        "gib": volume.gib,
        "name": volume.name,
        "pool": volume.pool_name,
        "free": format_size(volume.available),
    }


def _disk_line(volume, path):
    if volume is not None:
        return _(
            "Disk: a new %(gib)d GiB qcow2 volume '%(name)s' in pool '%(pool)s'. It grows as "
            "Windows writes."
        ) % _volume_names(volume)
    return _("Disk: the existing image %(path)s.") % {"path": path}


def _disk_text(choices, volume, path, users):
    """What the summary says about the disk"""
    if volume is not None:
        lines = [
            _(
                "A new %(gib)d GiB qcow2 volume '%(name)s' in pool '%(pool)s'. It grows as "
                "Windows writes, up to %(gib)d GiB."
            )
            % _volume_names(volume)
        ]
        if volume.pool_name == _DEFAULT_POOL_NAME:
            lines.append(_default_pool_text())
        return lines
    if not path:
        return []
    lines = [_erase_text(path)]
    if choices.disk_shared_ack and users.names:
        lines.append(_shared_text(users.names, {"path": path}))
    return lines


def _install_only_text(plan):
    """The devices that the finalization ``plan`` removes or switches off"""
    lines = []
    for change in plan.changes:
        if change.kind == provisioning.CHANGE_REMOVE_CDROM:
            lines.append(
                _("The DVD drive %(target)s with %(name)s")
                % {
                    "target": change.device.target,
                    "name": os.path.basename(change.device.get_source_path()),
                }
            )
        elif change.kind == provisioning.CHANGE_VIDEO_NONE:
            lines.append(_("The emulated VGA display"))
    return lines


def _kept_text(options):
    count = len(options.gpu_addresses)
    lines = [
        ngettext(
            "The NVIDIA GPU (%(count)d function)", "The NVIDIA GPU (%(count)d functions)", count
        )
        % {"count": count},
        _("TPM 2.0"),
        _("Configured for UEFI with Secure Boot"),
        _("The virtio disk and network card"),
        _("SPICE input and clipboard"),
    ]
    if options.looking_glass:
        lines.append(_("The Looking Glass shared memory and its sound card"))
    lines.append(_("The USB 3 controller"))
    if not options.looking_glass:
        lines.append(_("The emulated display, as the console's keyboard and mouse path"))
    return lines


def _covered_checks(readiness):
    """The ids of Host Check results that a readiness problem tells already"""
    covered = set()
    for item in readiness:
        if item.status == hostcheck.STATUS_OK:
            continue
        covered.add(item.check_id)
        if item.check_id == _ITEM_HUGEPAGES:
            covered.add(hostcheck.CHECK_HUGEPAGES)
        for prefix in (_ITEM_GPU_DRIVER, _ITEM_HOSTDEV):
            if item.check_id.startswith(prefix):
                covered.add(_CHECK_GPU_BINDING + item.check_id[len(prefix) :])
    return covered


def _host_items(results, gpu, readiness):
    addresses = gpu.passthrough_addresses if gpu is not None else []
    covered = _covered_checks(readiness)
    return [
        result
        for result in provisioning.relevant_results(results, addresses)
        if result.status not in (hostcheck.STATUS_OK, hostcheck.STATUS_INFO)
        and result.check_id not in covered
    ]


def _unique(texts):
    return list(dict.fromkeys(texts))


def build_preview(conn, choices, facts, results, *, checker=None, hostfs=None):
    """
    Check ``choices`` once more and build the guest without changing
    anything: the CreatePreview for the summary page and create_vm().
    ``checker`` goes to find_access_problems(), and ``hostfs`` to
    provisioning.readiness_items(). A new disk volume does not exist yet, so
    the build has no disk then; Create builds again with the real one.
    """
    choices = dataclasses.replace(choices)
    found = []
    for page in (PAGE_HOST, PAGE_RESOURCES, PAGE_MEDIA, PAGE_GPU):
        found += check_page(conn, page, choices, facts, results)
    problems = [problem for problem in found if problem.severity == SEVERITY_ERROR]
    page_warnings = [problem.message for problem in found if problem.severity == SEVERITY_WARNING]

    def add_error(page, field, message):
        problem = _error(page, field, message)
        if problem not in problems:
            problems.append(problem)

    memory, cpu, plan_problems = _resource_plans(choices, facts)
    gpu = facts.gpu(choices.gpu_address)
    if gpu is None:
        plan_problems.append(_error(PAGE_GPU, "gpu_address", _gpu_error(choices, facts)))

    windows_iso = storage_path(conn, choices.install_iso)
    virtio_win_iso = storage_path(conn, choices.virtio_win_iso)
    volume = disk_path = users = None
    if choices.disk_mode == DISK_EXISTING:
        disk_path = storage_path(conn, choices.disk_path)
        users = disk_users(conn, disk_path) if disk_path else None
    else:
        # The pool can have changed since the page check
        volume, volume_problems = _plan_volume(conn, choices, facts)
        plan_problems += volume_problems
    for problem in plan_problems:
        if problem.severity == SEVERITY_ERROR:
            add_error(problem.page, problem.field, problem.message)

    options = guest = plan = None
    if memory is not None and cpu is not None and gpu is not None:
        options = ProfileOptions(
            gpu.passthrough_addresses,
            memory,
            cpu,
            name=choices.name,
            looking_glass=choices.looking_glass,
            lg_width=choices.lg_width,
            lg_height=choices.lg_height,
            setup_display=True,
            network=True,
            disk_path=disk_path,
            install_iso=windows_iso,
            virtio_win_iso=virtio_win_iso,
        )
        try:
            guest = build_guest(conn, options)
            # The planner that finalization uses, so the two cannot differ
            plan = provisioning.plan_finalization(guest, provisioning.new_record(guest, options))
        except ValueError as e:
            add_error(PAGE_SUMMARY, None, str(e))
    readiness = []
    unguarded = False
    if guest is not None:
        for message in guest_storage_problems(guest, facts.is_remote):
            add_error(PAGE_SUMMARY, None, message)
        readiness = provisioning.readiness_items(conn, guest, results, hostfs=hostfs)
        unguarded = provisioning.start_paths_unguarded(guest, results)

    planned_path = volume.path if volume is not None else disk_path
    access_problems = find_access_problems(
        conn, [windows_iso, virtio_win_iso, planned_path], checker=checker
    )

    resources = []
    if memory is not None:
        resources.append(memory_text(memory))
    if cpu is not None:
        resources.append(cpu_text(cpu))
    if gpu is not None:
        resources += [_gpu_text(gpu)] + gpu_vm_texts(gpu)
    if planned_path:
        resources.append(_disk_line(volume, disk_path))
    if guest is not None:
        resources.append(_display_text(options))

    guest_warnings = list(guest.warnings) if guest is not None else []
    warnings = (
        (list(memory.warnings) if memory is not None else [])
        + (list(cpu.warnings) if cpu is not None else [])
        + guest_warnings
        + page_warnings
        + [_access_text(problem) for problem in access_problems]
    )
    return CreatePreview(
        choices=choices,
        options=options,
        memory=memory,
        cpu=cpu,
        gpu=gpu,
        new_volume=volume,
        disk_users=users,
        install_xml=guest.get_xml() if guest is not None else None,
        guest_warnings=guest_warnings,
        warnings=_unique(warnings),
        resources_text=resources,
        disk_text=_disk_text(choices, volume, disk_path, users),
        install_only_text=_install_only_text(plan) if plan is not None else [],
        final_change_text=provisioning.describe_finalization(plan) if plan is not None else [],
        kept_text=_kept_text(options) if guest is not None else [],
        readiness=readiness,
        unguarded_start=unguarded,
        host_items=_host_items(results, gpu, readiness),
        access_problems=access_problems,
        problems=problems,
    )


#################
# Confirmations #
#################


def create_confirmation(preview):
    """The Create confirmation (provisioning.Confirmation) for a preview without problems"""
    details = []
    volume = preview.new_volume
    if volume is not None:
        names = _volume_names(volume)
        details.append(
            _(
                "blueVM creates the %(gib)d GiB qcow2 volume '%(name)s' in the storage pool "
                "'%(pool)s'. It grows as Windows writes, up to %(gib)d GiB; the pool has %(free)s "
                "free."
            )
            % names
        )
        if volume.gib > _room_gib(volume.available):
            details.append(_("This disk can grow until it fills this computer's storage."))
        details.append(
            _(
                "If Create fails, blueVM deletes this volume again unless the new VM still "
                "refers to it."
            )
        )
    else:
        details.append(_erase_text(preview.options.disk_path))
        users = preview.disk_users.names
        if users:
            details.append(
                ngettext(
                    "The VM %(names)s also uses it.", "The VMs %(names)s also use it.", len(users)
                )
                % {"names": _quoted(users)}
            )
    details.append(_("Create defines the VM. It does not start it and does not touch the GPU."))
    if preview.start_errors:
        lines = [preview.before_start_text]
        lines += ["- %s: %s" % (item.title, item.detail) for item in preview.start_errors]
        details.append("\n".join(lines))
    if preview.unguarded_start:
        details.append(_unguarded_text())
    count = len(preview.warnings)
    if count:
        details.append(
            ngettext(
                "The summary shows %(count)d warning.",
                "The summary shows %(count)d warnings.",
                count,
            )
            % {"count": count}
        )
    details += [_access_text(problem) for problem in preview.access_problems]
    return provisioning.Confirmation(
        _("Create the VM '%(name)s'?") % {"name": preview.choices.name}, details
    )


def access_fix_confirmation(problems, pools):
    """
    The confirmation before fix_access(). ``pools`` are HostFacts.pools: the
    folder of the first one that is made for image files and that QEMU can
    reach is named as the alternative.
    """
    details = [
        _(
            "QEMU runs as user %(user)s and cannot open %(path)s, because it may not search these "
            "folders: %(dirs)s."
        )
        % {"user": problem.user, "path": problem.path, "dirs": ", ".join(problem.dirs)}
        for problem in problems
    ]
    names = {"user": problems[0].user}
    details.append(
        _(
            "blueVM first runs 'setfacl --modify user:%(user)s:x' on each folder. If that fails "
            "once, it uses 'chmod o+x' for that folder and every folder after it, which lets "
            "every user of this computer search them."
        )
        % names
    )
    details.append(
        _(
            "To undo: 'setfacl -x user:%(user)s FOLDER', and 'chmod o-x FOLDER' where chmod was "
            "used. The Setup tab lists the folders."
        )
        % names
    )
    # A file copied below /dev is only in memory
    avoid = ["/dev"] + [folder for problem in problems for folder in problem.dirs]
    for pool in pools:
        path = pool.target_path
        if pool.can_create_qcow2 and not any(is_within(path, folder) for folder in avoid):
            details.append(
                _(
                    "Alternatively, copy the ISO or the disk image into the storage pool folder "
                    "%(pool_path)s, which needs administrator rights (for example 'sudo cp'), and "
                    "choose it from the pool."
                )
                % {"pool_path": path}
            )
            break
    return provisioning.Confirmation(
        _("Let QEMU read %(path)s?") % {"path": ", ".join(problem.path for problem in problems)},
        details,
        _("Don't ask about these folders again"),
    )


##########
# Create #
##########


@dataclasses.dataclass
class CreateResult:
    """The VM that create_vm() defined, and the volume it made for it, or None"""

    name: str
    uuid: str
    volume: typing.Optional[provisioning.CreatedVolume]
    warnings: typing.List[str]
    notices: typing.List[str]


class CreateError(Exception):
    """
    create_vm() failed or refused, and took back what it had made.
    ``message`` is a translated summary, ``details`` translated text or the
    text of libvirt and virtinst (never None), and ``leftovers`` translated
    lines that name what could not be removed.
    """

    def __init__(self, message, details="", leftovers=()):
        Exception.__init__(self, message)
        self.message = message
        self.details = details or ""
        self.leftovers = list(leftovers)


# What libvirt, virtinst and provisioning raise for a failed operation. For
# anything else, a bug in blueVM, the details have the traceback.
_OPERATION_ERRORS = (
    libvirt.libvirtError,
    provisioning.ActionError,
    OSError,
    RuntimeError,
    ValueError,
)


def _error_details(error):
    if isinstance(error, _OPERATION_ERRORS):
        return str(error)
    return "".join(traceback.format_exception(type(error), error, error.__traceback__)).strip()


def _domain_gone(conn, uuid):
    """True or False, or None when libvirt does not say whether the VM exists"""
    try:
        conn.lookupByUUIDString(uuid)
    except libvirt.libvirtError as e:
        if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            return True
        log.debug("Cannot look up the VM %s: %s", uuid, e)
        return None
    return False


class _Creation:
    """One run of create_vm(), with what it made so far for the rollback"""

    def __init__(self, conn, preview):
        self._conn = conn
        self._preview = preview
        self.name = preview.options.name
        # The virStorageVol that this run made, and its record entry
        self._vol = None
        self._created = None
        # The UUID from the moment libvirt may have the VM, and the
        # virDomain that this run's define returned
        self._uuid = None
        self._dom = None
        self._leftovers = []

    def _check_growth(self, pool):
        volume = self._preview.new_volume
        available = pool.info()[3]
        if volume.gib > _room_gib(available) and not self._preview.choices.disk_growth_ack:
            raise CreateError(
                _("The storage pool has less free space now."),
                _growth_error(volume.pool_name, available, volume.gib),
            )

    def _users_now(self, path):
        """
        The DiskUsers of ``path`` right before Create writes anything. The
        page checks use the lists of the connection, which can be old. Without
        an answer of libvirt another VM may use the disk, so Create stops.
        """
        try:
            return disk_users(self._conn, path, fresh=True)
        except Exception as e:
            raise CreateError(
                _(
                    "blueVM could not check whether another VM uses %(path)s. Nothing was created "
                    "or changed. Click Create again. If that fails too and the details name a "
                    "missing file, refresh its storage pool in Connection Details > Storage."
                )
                % {"path": path},
                _error_details(e),
            ) from e

    @staticmethod
    def _refuse_users(errors):
        if errors:
            raise CreateError(
                _("The disk image is in use now. Review the choices and create again."),
                "\n".join(errors),
            )

    def _create_volume(self, meter):
        """Create the planned volume and return its path"""
        volume = self._preview.new_volume
        pool = self._conn.storagePoolLookupByName(volume.pool_name)
        if pool.UUIDString() != volume.pool_uuid:
            raise CreateError(_pool_changed_text(volume.pool_name))
        # build_vol_install() starts an inactive pool, so this comes first. A
        # pool that stops right after the check would still be started.
        if not pool.isActive():
            raise CreateError(_pool_gone_text(volume.pool_name))
        # The user confirmed the path of the preview, and the checks are for it
        if os.path.join(_pool_folder(self._conn, pool), volume.name) != volume.path:
            raise CreateError(_pool_moved_text(volume.pool_name))
        self._check_growth(pool)
        self._refuse_users(_volume_user_errors(volume.path, self._users_now(volume.path)))
        vol_install = DeviceDisk.build_vol_install(
            self._conn, volume.name, pool, volume.gib, sparse=True, fmt=_DISK_FORMAT
        )
        # Raises when the name is taken now
        vol_install.validate()
        try:
            self._vol = vol_install.install(meter=meter)
        except Exception:
            if generatename.check_libvirt_collision(pool.storageVolLookupByName, volume.name):
                # It was not there before, but another client can have made it
                self._leftovers.append(
                    _(
                        "The storage pool '%(pool)s' now has a volume '%(name)s'. blueVM did not "
                        "delete it, because it cannot tell who created it."
                    )
                    % {"pool": volume.pool_name, "name": volume.name}
                )
            raise
        self._created = provisioning.CreatedVolume(
            volume.pool_name, volume.name, self._vol.key(), self._vol.path()
        )
        return self._created.path

    def _check_disk_users(self):
        """Refuse an existing disk that got a user since the preview"""
        path = self._preview.options.disk_path
        accepted = ()
        if self._preview.choices.disk_shared_ack:
            accepted = self._preview.disk_users.names
        self._refuse_users(_disk_user_errors(path, self._users_now(path), accepted))

    def _build(self, options):
        guest = build_guest(self._conn, options)
        known = self._preview.guest_warnings
        new = [warning for warning in guest.warnings if warning not in known]
        if new:
            raise CreateError(
                _("The checks found new problems. Review them and create again."), "\n".join(new)
            )
        unsafe = guest_storage_problems(guest, self._conn.is_remote())
        if unsafe:
            raise CreateError(
                _("blueVM does not define a VM with this storage."), "\n".join(unsafe)
            )
        return guest

    def run(self, meter, now, access_fixes):
        conn = self._conn
        options = copy.copy(self._preview.options)
        # libvirt redefines a VM whose name and UUID match, and a volume for a
        # name that is taken would be made in vain
        Guest.validate_name(conn, options.name)
        if self._preview.choices.disk_mode == DISK_EXISTING:
            self._check_disk_users()
        else:
            options.disk_path = self._create_volume(meter)
        guest = self._build(options)
        self._uuid = guest.uuid
        self._dom = conn.defineXML(guest.get_xml())
        checked = provisioning.require_bluevm_domain(conn, self._dom, guest.uuid)
        record = provisioning.new_record(checked.guest, options, self._created, now, access_fixes)
        provisioning.write_record(conn, self._dom, record, now)
        log.debug("blueVM created the VM %s (%s)", options.name, guest.uuid)
        return CreateResult(
            options.name, guest.uuid, self._created, list(self._preview.warnings), []
        )

    def _remove_vm(self):
        """
        Undefine the VM that this run defined. True when libvirt has no such
        VM any more, None when it does not say.
        """
        if self._uuid is None:
            return True
        notices = []
        if self._dom is not None:
            try:
                # Without a record, discard_vm() takes only a VM that is still
                # as Create made it
                result = provisioning.discard_vm(self._conn, self._dom, None, delete_volume=False)
                log.debug("Discarded the VM %s: %s", self.name, result)
                # Undefined but running: the notice says so. What else may
                # remain, firmware variables and TPM state, exists only after
                # a first start.
                notices = result.notices if result.undefined else []
            except Exception as e:
                log.debug("Cannot undefine the VM %s: %s", self.name, e)
        # Also after a failed define: libvirt can have the VM even so, for
        # example when the connection broke
        gone = _domain_gone(self._conn, self._uuid)
        names = {"name": self.name}
        if gone is None:
            self._leftovers.append(
                _(
                    "blueVM could not check whether the VM '%(name)s' still exists. Look for it "
                    "in the main window."
                )
                % names
            )
        elif not gone:
            self._leftovers += notices or [
                _("The VM '%(name)s' is still defined. Delete it in the main window.") % names
            ]
        return gone

    def _remove_volume(self, gone):
        """
        Delete the volume that this run made, only when no VM refers to it:
        libvirt would also delete it under a running VM.
        """
        names = {"path": self._preview.new_volume.path}
        if gone is None:
            self._leftovers.append(
                _("The disk volume '%(path)s' was kept because the VM may still refer to it.")
                % names
            )
            return
        if not gone:
            self._leftovers.append(
                _("The disk volume '%(path)s' was kept because the VM still refers to it.") % names
            )
            return
        try:
            self._vol.delete(0)
        except Exception as e:
            self._leftovers.append(
                _("The disk volume '%(path)s' could not be deleted: %(error)s")
                % dict(names, error=e)
            )

    def roll_back(self):
        """
        Take back what this run made, and return the translated lines that
        name what stays. Storage that the user chose is never touched.
        """
        gone = self._remove_vm()
        if self._vol is not None:
            self._remove_volume(gone)
        return self._leftovers


def create_vm(conn, preview, *, meter=None, now=None, access_fixes=()):
    """
    Create the VM of ``preview`` (a CreatePreview) after the user confirmed
    create_confirmation(): make the new disk volume if there is one, build
    the guest again with the real disk, define it, and store its setup
    record with the ``access_fixes`` (provisioning.AccessFix) of the
    session. The VM is not started. ``meter`` shows the progress of the
    volume, and ``now`` replaces the time of the record.

    Raises CreateError when the preview has problems, when something
    changed since, or when a step fails. Create is all or nothing: the VM
    and the volume that this run made are deleted again, the volume only
    when no VM refers to it, and CreateError.leftovers names what stays.
    """
    if preview.problems:
        raise CreateError(
            _("blueVM cannot create this VM. Correct the choices first."),
            "\n".join(problem.message for problem in preview.problems),
        )
    creation = _Creation(conn, preview)
    try:
        return creation.run(meter, now, access_fixes)
    except Exception as e:
        log.debug("Creating the VM %s failed, rolling back", creation.name, exc_info=True)
        leftovers = creation.roll_back()
        if isinstance(e, CreateError):
            raise CreateError(e.message, e.details, leftovers) from e
        raise CreateError(
            _("blueVM could not create the VM '%(name)s'.") % {"name": creation.name},
            _error_details(e),
            leftovers,
        ) from e
