# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Standard blueVM profile: the libvirt domain of the Windows 11 VM that gets
the NVIDIA GPU, following "Konfigurasi VM target" in docs/ARSITEKTUR.md.

build_guest() builds the guest the way virt-install does. The profile sets
what it needs explicitly, then upstream Guest.set_defaults() fills in the
details it owns: emulator, disk targets, MAC address, PCIe controllers,
clock, Hyper-V enlightenments and power management. The skip_default_*
flags keep set_defaults() from adding devices the profile does not want.
A <bluevm:vm> element in the domain <metadata> marks the VM as blueVM's.

Building the guest only reads: disk and ISO paths are looked up, the
first and last bytes of local image files are read to detect their
format and to check qcow2 images, and nothing is created, started or
written on the host.
"""

import os
import re
import shlex
import stat

import libvirt

from .. import diskbackend
from ..devices import (
    DeviceAudio,
    DeviceChannel,
    DeviceController,
    DeviceDisk,
    DeviceGraphics,
    DeviceHostdev,
    DeviceInput,
    DeviceInterface,
    DeviceMemballoon,
    DeviceShMem,
    DeviceSound,
    DeviceTpm,
    DeviceVideo,
)
from ..domain import DomainOs
from ..guest import Guest
from ..logger import log
from ..storage import StoragePool, StorageVolume
from ..xmlbuilder import XMLBuilder, XMLChildProperty, XMLProperty
from .detect import PCIAddress
from .plan import PROFILE_VM_GIB

BLUEVM_XMLNS = "urn:bluevm:libvirt:domain:1.0"
XMLBuilder.register_namespace("bluevm", BLUEVM_XMLNS)

MARKER_VERSION = 1
# Marker profile of a VM whose memory is not the size of its preset
MARKER_PROFILE_CUSTOM = "custom"
DEFAULT_VM_NAME = "win11-nvidia"
LOOKING_GLASS_SHMEM_NAME = "looking-glass"

# Windows 11 minimums (Microsoft's system requirements, also in libosinfo).
# Windows Setup refuses to install on less.
WIN11_MIN_MEMORY_GIB = 4
WIN11_MIN_VCPUS = 2

# libosinfo short id of the guest OS
_OS_NAME = "win11"
# libvirt network of the optional NIC
_NETWORK_NAME = "default"
# Sound card and audio backend of the Looking Glass documentation
_SOUND_MODEL = "ich9"
_AUDIO_ID = "1"
_MIB = 1024 * 1024
_GIB_KIB = 1024 * 1024

# The cookie that starts a VHD footer (QEMU block/vpc.c: VHDFooter.creator)
_VHD_COOKIE = b"conectix"  # codespell:ignore conectix

# Image formats recognized by their first bytes: (offset, magic, format).
# Each magic and offset was checked against the format probe of libvirt
# (src/storage_file/storage_file_probe.c: fileTypeInfo[] and
# luksEncryptionInfo[]) or the probe of the QEMU block driver named.
_IMAGE_MAGICS = (
    # QCOW_MAGIC of QEMU block/qcow.c and block/qcow2.h. libvirt matches
    # only "QFI" and the same version field (_QCOW1_VERSION,
    # _QCOW2_VERSIONS)
    (0, b"QFI\xfb", "qcow2"),
    # QED_MAGIC of QEMU block/qed.h: 'Q' | 'E' << 8 | 'D' << 16 | '\0' << 24,
    # little endian. libvirt matches "QED"
    (0, b"QED\0", "qed"),
    # VMDK4_MAGIC (a sparse extent, also in libvirt) and VMDK3_MAGIC of
    # QEMU block/vmdk.c, compared big endian
    (0, b"KDMV", "vmdk"),
    (0, b"COWD", "vmdk"),
    # VDI_SIGNATURE 0xbeda107f of QEMU block/vdi.c, little endian after the
    # 0x40 bytes of VdiHeader.text. libvirt matches it at offset 64
    (0x40, b"\x7f\x10\xda\xbe", "vdi"),
    # vpc_probe() of QEMU block/vpc.c, also in libvirt: the copy of the
    # footer at the start of a dynamic VHD. A fixed VHD is raw data with
    # the footer only at its end (_VHD_FOOTER_BYTES).
    (0, _VHD_COOKIE, "vpc"),
    # vhdx_probe() of QEMU block/vhdx.c (VHDX_FILE_SIGNATURE)
    (0, b"vhdxfile", "vhdx"),
    # HEADER_MAGIC and HEADER_MAGIC2 of QEMU block/parallels.c. libvirt
    # matches the second as ploop
    (0, b"WithoutFreeSpace", "parallels"),
    (0, b"WithouFreSpacExt", "parallels"),
    # HEADER_MAGIC of QEMU block/bochs.c, a NUL-terminated string
    (0, b"Bochs Virtual HD Image\0", "bochs"),
    # cloop_probe() of QEMU block/cloop.c
    (
        0,
        b"#!/bin/sh\n#V2.0 Format\n"
        b"modprobe cloop file=$0 && mount -r -t iso9660 /dev/cloop $1\n",
        "cloop",
    ),
    # User Mode Linux COW: VIR_STORAGE_FILE_COW of libvirt
    (0, b"OOOM", "cow"),
    # A LUKS encrypted image: luksEncryptionInfo[] of libvirt and
    # qcrypto_block_luks_magic of QEMU crypto/block-luks-priv.h
    (0, b"LUKS\xba\xbe", "luks"),
    # The ISO 9660 volume descriptor in sector 16: VIR_STORAGE_FILE_ISO of
    # libvirt
    (32769, b"CD001", "iso"),
)
# Big endian fields of QEMU's QCowHeader (block/qcow2.h), which libvirt's
# probe reads too (storage_file_probe.c): the version after QCOW_MAGIC, 1
# for qcow and 2 or 3 for qcow2 (_QCOW2_VERSIONS); the offset and the
# length of the backing file name, where QEMU's qcow2_do_open() and
# libvirt's qcowXGetBackingStore() find a backing file only when both
# are not 0; crypt_method, 0 without encryption (1 is AES, 2 is LUKS);
# and, from version 3 on, the incompatible feature bits, of which
# QCOW2_INCOMPAT_DATA_FILE means that the guest data is in an external
# data file named in a header extension. A version 2 header ends where
# the version 3 feature bits start: its header extensions follow.
#
# QEMU's qcow2_do_open() opens versions 2 and 3 only, and libvirt's probe
# reports a file of another version, or one too short to hold the whole
# version field, as raw. But when the domain XML gives a disk the format
# qcow2, libvirt parses its header at VM start without checking the
# version: it resolves the backing file named in a header of any
# version, and the external data file of every version except 2
# (qcow2GetFeatures()), and gives QEMU access to them before QEMU
# refuses the image. So blueVM refuses a qcow2 header of another version
# (_qcow2_version()) instead of leaving the refusal to QEMU.
_QCOW_VERSION = slice(4, 8)
_QCOW1_VERSION = (1).to_bytes(4, "big")
_QCOW2_VERSIONS = (2, 3)
# The part of QCOW_MAGIC that libvirt's probe compares: a file that starts
# with it and has the version 2 or 3 is qcow2 for libvirt whatever its
# fourth byte holds, unless the magic of a format that the probe checks
# first matches too (_LIBVIRT_PROBED_BEFORE_QCOW2)
_LIBVIRT_QCOW_MAGIC = b"QFI"
# The magics that libvirt's probe checks before qcow2's and that a file
# starting with "QFI" can hold too, as fileTypeInfo[] of libvirt's
# storage_file_probe.c gives them: (offset, bytes). The ISO 9660
# descriptor has no version; the VDI signature counts only with the VDI
# version 0x00010001, little endian, right after it.
_LIBVIRT_PROBED_BEFORE_QCOW2 = (
    (32769, b"CD001"),
    (0x40, b"\x7f\x10\xda\xbe" + (0x00010001).to_bytes(4, "little")),
)
_QCOW_BACKING_FILE_OFFSET = slice(8, 16)
_QCOW_BACKING_FILE_SIZE = slice(16, 20)
_QCOW_CRYPT_METHOD = slice(32, 36)
_QCOW2_INCOMPATIBLE_FEATURES = slice(72, 80)
_QCOW2_FEATURES_VERSION = 3
_QCOW2_INCOMPAT_DATA_FILE = 1 << 2
# A VMDK descriptor is a text file. vmdk_probe() of QEMU block/vmdk.c reads
# the first BLOCK_PROBE_BUF_SIZE (512) bytes: comment lines (up to "\n")
# and lines of spaces (ending in "\n" or "\r\n"), then "version=" 1, 2 or
# 3 and "\n" or "\r\n". _VMDK_DESCRIPTOR is exactly that rule. blueVM also
# takes any file that starts with "# Disk DescriptorFile", as VMware's
# descriptors and the ones QEMU writes do, for a descriptor.
_VMDK_DESCRIPTOR = re.compile(rb"(?:#[^\n]*\n| +\r?\n)*version=[123]\r?\n")
_VMDK_DESCRIPTOR_START = b"# Disk DescriptorFile"
_QEMU_PROBE_BYTES = 512
# Archives and compressed files, which can hold a disk image but are not
# one: (offset, magic, format). The probes of libvirt and QEMU know none
# of them, so both would use such a file as raw. The magics are the ones
# of the format specifications.
_ARCHIVE_MAGICS = (
    # The header of the first member of a POSIX or GNU tar archive, such
    # as an OVA
    (257, b"ustar", "tar"),
    # The local file header of a ZIP archive
    (0, b"PK\x03\x04", "zip"),
    # ID1 and ID2 of gzip (RFC 1952)
    (0, b"\x1f\x8b", "gzip"),
    # The magic of an xz stream header
    (0, b"\xfd7zXZ\0", "xz"),
    # bzip2: "BZh", then the block size from "1" to "9"
    *((0, b"BZh%d" % size, "bzip2") for size in range(1, 10)),
    # The Zstandard frame magic 0xFD2FB528, little endian (RFC 8878)
    (0, b"\x28\xb5\x2f\xfd", "zstd"),
    # The signature of a 7z archive
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
)
# Bytes read from the start of an image: enough for every magic above
_HEADER_BYTES = max(offset + len(magic) for offset, magic, _fmt in _IMAGE_MAGICS + _ARCHIVE_MAGICS)
# A fixed VHD (VHD_FIXED of QEMU block/vpc.c) is raw data followed by the
# 512 byte footer, VHDFooter. Only a dynamic or differencing VHD has a
# copy of the footer at the start; QEMU's vpc_open() reads the end of the
# file when the start has none, and opens it only when that footer's
# disk type (VHDFooter.type, big endian) is VHD_FIXED. The probes of QEMU
# and libvirt read only the start, so they see raw data, and the guest
# would see, and overwrite, the footer. blueVM refuses a file whose last
# 512 bytes start with the cookie, whatever disk type the footer names.
_VHD_FOOTER_BYTES = 512
_VHD_DISK_TYPE = slice(60, 64)
_VHD_FIXED = 2
# Names of the formats that the VM disk may not have, for messages
_FORMAT_NAMES = {
    "qcow": "QCOW",
    "qed": "QED",
    "vmdk": "VMware VMDK",
    "vdi": "VirtualBox VDI",
    "vpc": "VHD",
    "vhdx": "VHDX",
    "parallels": "Parallels",
    "bochs": "Bochs",
    "cloop": "cloop",
    "cow": "UML COW",
    "luks": "LUKS",
}
# Names of the archive and compression formats, for messages
_ARCHIVE_NAMES = {
    "tar": "tar",
    "zip": "ZIP",
    "gzip": "gzip",
    "xz": "xz",
    "bzip2": "bzip2",
    "zstd": "Zstandard",
    "7z": "7-Zip",
}
# Formats of storage volumes that name no image format
_NO_VOLUME_FORMAT = (None, "", "none", "unknown")
# Formats of file volumes that blueVM checks as the VM disk like an image
# outside the pools, when it can read the file. libvirt's probe
# (storage_file_probe.c) reports raw for every file it has no magic for:
# VHDX, a VMDK descriptor or COWD extent, Bochs, cloop, the first
# Parallels format, VDI, VHD or UML COW of an unexpected version, qcow2
# of a version other than 2 or 3, LUKS (raw with <encryption>), archives
# and fixed VHDs. File volumes of format qcow2 get the qcow2 checks only
# (_check_volume_qcow2()).
_RAW_VOLUME_FORMATS = ("raw",) + _NO_VOLUME_FORMAT


class BlueVMMarker(XMLBuilder):
    """
    The <bluevm:vm version="1" profile="default"/> element in the domain
    <metadata>. It marks a VM built by blueVM. ``profile`` is the memory
    preset the VM was built with, or MARKER_PROFILE_CUSTOM when its memory
    size is not the preset's. Compare versions with marker_version():
    ``version`` returns the raw text of a value that is not a number.
    """

    XML_NAME = "bluevm:vm"
    _XML_PROP_ORDER = ["version", "profile"]

    version = XMLProperty("./@version", is_int=True)
    profile = XMLProperty("./@profile")


def _guest_prop_order():
    # A copy of upstream's order with the marker in <metadata> right after
    # the libosinfo entry, and <cputune> right after <vcpu> as libvirt
    # writes it, instead of after </devices>
    order = list(Guest._XML_PROP_ORDER)  # pylint: disable=protected-access
    order.insert(order.index("_metadata") + 1, "bluevm")
    order.insert(order.index("vcpulist") + 1, "cputune")
    return order


class BlueVMGuest(Guest):
    """
    Guest that also reads and writes the blueVM marker as ``bluevm``.
    Use parse_guest() to parse domain XML. ``warnings`` holds translated
    messages from build_guest() about choices that keep Windows from
    installing; it is empty for a parsed guest.
    """

    _XML_PROP_ORDER = _guest_prop_order()

    bluevm = XMLChildProperty(BlueVMMarker, relative_xpath="./metadata", is_single=True)

    def __init__(self, *args, **kwargs):
        Guest.__init__(self, *args, **kwargs)
        self.warnings = []


def parse_guest(conn, xml):
    """Parse domain XML into a BlueVMGuest."""
    return BlueVMGuest(conn, parsexml=xml)


def _is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _as_bluevm_guest(guest):
    # A plain Guest, such as a domain parsed by virt-manager, is parsed
    # again from its XML
    if isinstance(guest, BlueVMGuest):
        return guest
    return parse_guest(guest.conn, guest.get_xml())


def is_bluevm_guest(guest):
    """
    Return True when ``guest`` (a BlueVMGuest or a plain Guest) has a
    blueVM marker element in <metadata>.
    """
    # get_xml() of the marker is empty when the element does not exist
    return bool(_as_bluevm_guest(guest).bluevm.get_xml())


def marker_version(guest):
    """
    Return the version of the blueVM marker of ``guest`` (a BlueVMGuest or
    a plain Guest) as an int, or None when there is no marker or its
    version is not a positive whole number. Use it for every version
    comparison.
    """
    version = _as_bluevm_guest(guest).bluevm.version
    return version if _is_positive_int(version) else None


def looking_glass_shmem_mib(width, height):
    """
    Return the size in MiB of the Looking Glass shared memory for a guest
    display of ``width`` x ``height`` pixels: two frames of 4 bytes per
    pixel plus 10 MiB, rounded up to a power of two. 1920x1080 gives 32,
    2560x1440 gives 64 and 3840x2160 gives 128. Raises ValueError unless
    both values are positive integers.
    """
    if not (_is_positive_int(width) and _is_positive_int(height)):
        raise ValueError(
            _("Invalid Looking Glass resolution '%(width)s x %(height)s'")
            % {"width": width, "height": height}
        )
    needed = width * height * 4 * 2 + 10 * _MIB
    size = 1
    while size * _MIB < needed:
        size *= 2
    return size


class ProfileOptions:
    """
    Choices for build_guest().

    gpu_addresses: the PCI functions given to the VM, normally
    GPUInfo.passthrough_addresses (PCIAddress objects or address text).
    They are attached with managed='no', so they must be bound to
    vfio-pci before the VM starts (see _add_hostdevs()).
    memory: a plan.MemoryPlan. cpu: a plan.CPUPlan.
    name: the domain name.
    looking_glass, lg_width, lg_height: add the Looking Glass shared memory,
    sized for that guest resolution, and an emulated sound card whose
    audio the Looking Glass client plays through SPICE. Without Looking
    Glass the VM has no emulated sound card.
    setup_display: give the VM an emulated VGA display, for example for the
    Windows installation before the NVIDIA driver and the Looking Glass
    host run. Without it the VM has no emulated display.
    network: add a virtio NIC on the libvirt network "default".
    disk_path: path of an existing disk image or storage volume, attached
    as a virtio disk. Outside the storage pools it must be a qcow2 or raw
    image file, or a block device.
    install_iso, virtio_win_iso: paths of the Windows and virtio-win ISO
    images (not directories), attached as SATA cdroms.
    Images and volumes must be standalone and not encrypted: no backing
    file, and no external data file in a qcow2 image. A qcow2 image must
    have a header of qcow2 version 2 or 3, the versions QEMU opens. A
    snapshot LV of a logical pool is fine: QEMU opens only its device node.

    Paths are volumes of an active libvirt storage pool or, on a local
    connection, existing files (see build_guest()). Windows has no drivers
    for the virtio disk and NIC: to install from a stock Windows ISO, also
    attach virtio_win_iso and load its storage driver in Windows Setup.
    """

    def __init__(
        self,
        gpu_addresses,
        memory,
        cpu,
        name=DEFAULT_VM_NAME,
        looking_glass=True,
        lg_width=1920,
        lg_height=1080,
        setup_display=False,
        network=True,
        disk_path=None,
        install_iso=None,
        virtio_win_iso=None,
    ):
        self.gpu_addresses = gpu_addresses
        self.memory = memory
        self.cpu = cpu
        self.name = name
        self.looking_glass = looking_glass
        self.lg_width = lg_width
        self.lg_height = lg_height
        self.setup_display = setup_display
        self.network = network
        self.disk_path = disk_path
        self.install_iso = install_iso
        self.virtio_win_iso = virtio_win_iso


def _passthrough_addresses(addresses):
    result = set()
    for address in addresses or []:
        if not isinstance(address, PCIAddress):
            address = PCIAddress.from_string(address)
        result.add(address)
    if not result:
        raise ValueError(_("The VM needs at least one GPU PCI address to pass through."))
    return sorted(result)


def _set_memory(guest, memory):
    guest.memory = memory.vm_kib
    guest.currentMemory = memory.vm_kib
    guest.memoryBacking.hugepages = True


def _set_cpu(guest, cpu):
    guest.vcpus = cpu.vcpus
    guest.vcpu_placement = "static"
    for vcpu, hostcpu in cpu.pins:
        pin = guest.cputune.vcpupins.add_new()
        pin.vcpu = vcpu
        pin.cpuset = str(hostcpu)
    guest.cputune.emulatorpin_cpuset = cpu.emulator_cpuset

    guest.cpu.set_special_mode(guest, guest.cpu.SPECIAL_MODE_HOST_PASSTHROUGH)
    guest.cpu.check = "none"
    topology = guest.cpu.topology
    topology.sockets = cpu.sockets
    topology.dies = cpu.dies
    topology.cores = cpu.cores
    topology.threads = cpu.threads


def _set_firmware_and_features(guest):
    # UEFI picked by libvirt's firmware autoselection, with Secure Boot and
    # the default keys enrolled. Secure Boot needs q35 and SMM.
    guest.os.firmware = "efi"
    guest.os.set_firmware_feature("secure-boot", True)
    guest.os.set_firmware_feature("enrolled-keys", True)

    features = guest.features
    features.acpi = True
    features.apic = True
    # set_defaults() adds the other Hyper-V enlightenments for Windows
    features.hyperv_relaxed = True
    features.hyperv_vapic = True
    features.hyperv_spinlocks = True
    features.hyperv_spinlocks_retries = 8191
    features.smm = True


class _StorageVolumeXML(StorageVolume):
    """
    The XML of an existing storage volume, with the <encryption> element
    that libvirt reports for a LUKS or qcow encrypted volume. The
    inherited StorageVolume.backing_store is the path in <backingStore>,
    which libvirt reports for a volume with a backing file and reads back
    as the sign of one, and for a snapshot LV of a logical pool, whose
    origin LV it names.
    """

    encryption_format = XMLProperty("./target/encryption/@format")


def _lookup_volume(conn, path):
    """
    Return (volume, pool) when ``path`` is a volume of an active libvirt
    storage pool, else (None, None). Lookups only: unlike
    DeviceDisk.set_source_path(), this never creates, starts or refreshes
    a pool.
    """
    try:
        vol = conn.storageVolLookupByPath(path)
        # Fails when the file was removed behind libvirt's back
        vol.info()
        return vol, vol.storagePoolLookupByVolume()
    except libvirt.libvirtError as e:
        log.debug("%s is not a storage volume: %s", path, e)
        return None, None


def _find_storage(conn, path, not_found):
    """
    Return (path, volume, pool) for a volume of an active storage pool, or
    (path, None, None) for a URL or an existing local path outside the
    pools. Raises ValueError with ``not_found``, a translated message with
    %s for the path, otherwise.
    """
    path = path.removeprefix("file://")
    is_url = diskbackend.path_is_url(path)
    # As diskbackend.manage_path() does: the path of a network volume, such
    # as "pool/image" of an rbd pool, is not relative to the current
    # directory
    if not (is_url or conn.is_remote() or diskbackend.path_is_network_vol(conn, path)):
        path = os.path.abspath(path)
    searchpath = path
    if is_url:
        # libvirt knows an rbd volume by "pool/image", not by an rbd:// URL
        searchpath = diskbackend._get_storage_search_path(path)  # pylint: disable=protected-access
    vol, pool = _lookup_volume(conn, searchpath)
    if vol:
        return path, vol, pool
    if is_url:
        # A network source outside the pools, used unchecked as upstream does
        return path, None, None
    if not conn.is_remote() and os.path.exists(path):
        return path, None, None

    msg = not_found % path
    if conn.is_remote():
        msg += " " + _(
            "On a remote connection, the path must be a volume of an active storage pool."
        )
    raise ValueError(msg)


def _image_format(header):
    """
    Return the format of an image whose first bytes are ``header``: a
    format of _IMAGE_MAGICS, "vmdk" for a VMDK descriptor, a format of
    _ARCHIVE_MAGICS, or "raw" when none of them matches.
    """
    for offset, magic, fmt in _IMAGE_MAGICS:
        if not header.startswith(magic, offset):
            continue
        if fmt == "qcow2" and header[_QCOW_VERSION] == _QCOW1_VERSION:
            return "qcow"
        # Any other version stays qcow2 here, so that the callers refuse a
        # version other than 2 or 3 (_qcow2_version()) instead of taking
        # the file for raw data
        return fmt
    if header.startswith(_VMDK_DESCRIPTOR_START) or _VMDK_DESCRIPTOR.match(
        header[:_QEMU_PROBE_BYTES]
    ):
        return "vmdk"
    for offset, magic, fmt in _ARCHIVE_MAGICS:
        if header.startswith(magic, offset):
            return fmt
    return "raw"


def _read_image(path):
    """
    Return the first _HEADER_BYTES bytes of the file ``path`` and its last
    _VHD_FOOTER_BYTES bytes, or b"" for the latter in a smaller file
    """
    with open(path, "rb") as image:
        header = image.read(_HEADER_BYTES)
        size = image.seek(0, os.SEEK_END)
        if size < _VHD_FOOTER_BYTES:
            return header, b""
        image.seek(size - _VHD_FOOTER_BYTES)
        return header, image.read(_VHD_FOOTER_BYTES)


def _iso_error(path):
    return (
        _(
            "The disk image '%s' is an ISO 9660 CD or DVD image, not a disk image. "
            "Use it as the Windows ISO or the virtio-win ISO."
        )
        % path
    )


def _be_uint(data):
    """The big endian unsigned integer in ``data``, 0 for no bytes"""
    return int.from_bytes(data, "big")


def _qcow2_version(header):
    """
    The version in ``header``, the first bytes of a file that starts with
    QEMU's QCOW_MAGIC, or 0 when the file is too short to hold the whole
    version field: libvirt's probe then finds no version and reports the
    file as raw (storage_file_probe.c: virStorageFileMatchesVersion())
    """
    if len(header) < _QCOW_VERSION.stop:
        return 0
    return _be_uint(header[_QCOW_VERSION])


def _libvirt_probes_qcow2(header):
    """
    True when libvirt's probe takes a file whose first bytes are
    ``header`` for qcow2: it starts with "QFI" (_LIBVIRT_QCOW_MAGIC) and
    has the version 2 or 3, and no magic that the probe checks first
    matches (_LIBVIRT_PROBED_BEFORE_QCOW2)
    """
    if not header.startswith(_LIBVIRT_QCOW_MAGIC):
        return False
    if _qcow2_version(header) not in _QCOW2_VERSIONS:
        return False
    return not any(
        header.startswith(magic, offset) for offset, magic in _LIBVIRT_PROBED_BEFORE_QCOW2
    )


def _check_qcow2_header(path, header):
    """
    Raise ValueError when ``header``, the first bytes of the qcow2 image
    file ``path``, has a version other than 2 or 3 (_qcow2_version()), or
    shows encryption, a backing file or an external data file. QEMU opens
    no other version, but libvirt resolves the files named in a header of
    another version before QEMU refuses it (see _QCOW2_VERSIONS). QEMU
    needs a secret, which blueVM does not set up, to open an encrypted
    image. A file named inside an image decides which host file QEMU
    opens, and libvirt grants QEMU access to the backing chain it finds in
    the image, so blueVM uses standalone images only.
    """
    version = _qcow2_version(header)
    if version not in _QCOW2_VERSIONS:
        raise ValueError(
            _(
                "The qcow2 image '%(path)s' has a header of qcow2 version %(version)d. "
                "QEMU opens qcow2 versions 2 and 3 only, so the VM could not start with "
                "it. Check where the image comes from, or use another image."
            )
            % {"path": path, "version": version}
        )
    if _be_uint(header[_QCOW_CRYPT_METHOD]):
        raise ValueError(
            _(
                "The qcow2 image '%s' is encrypted. blueVM does not set up the secret "
                "that QEMU needs to open it: decrypt it into a new image first, or use "
                "an image without encryption."
            )
            % path
        )
    if _be_uint(header[_QCOW_BACKING_FILE_OFFSET]) and _be_uint(header[_QCOW_BACKING_FILE_SIZE]):
        raise ValueError(
            _(
                "The qcow2 image '%s' has a backing file. blueVM uses standalone images "
                "only, because a backing file named inside an image decides which host "
                "file QEMU opens. If you trust the image, flatten it into a new image "
                "first, for example with qemu-img convert -O qcow2."
            )
            % path
        )
    if (
        version >= _QCOW2_FEATURES_VERSION
        and _be_uint(header[_QCOW2_INCOMPATIBLE_FEATURES]) & _QCOW2_INCOMPAT_DATA_FILE
    ):
        raise ValueError(
            _(
                "The qcow2 image '%s' has an external data file. blueVM uses standalone "
                "images only, because a data file named inside an image decides which "
                "host file QEMU opens. If you trust the image, convert it into a new "
                "image first, for example with qemu-img convert -O qcow2."
            )
            % path
        )


def _check_vhd_footer(path, footer):
    """
    Raise ValueError when ``footer``, the last bytes of the VM disk image
    file ``path`` whose start shows no other format, is a VHD footer
    """
    if not footer.startswith(_VHD_COOKIE):
        return
    if _be_uint(footer[_VHD_DISK_TYPE]) == _VHD_FIXED:
        raise ValueError(
            _(
                "The disk image '%s' is a fixed-size VHD image: its last 512 bytes are a "
                "VHD footer, which the VM would see as disk data and overwrite. Convert "
                "it first, for example with qemu-img convert -f vpc -O qcow2."
            )
            % path
        )
    # A dynamic or differencing VHD that lost the copy of its footer at the
    # start: QEMU's vpc driver refuses it, so no qemu-img hint helps
    raise ValueError(
        _(
            "The disk image '%s' is a damaged VHD image: it ends in the footer of a VHD "
            "that is not fixed-size, but the copy of that footer at the start of the "
            "file is missing or damaged, so QEMU cannot open it. Repair the image first, "
            "or use another one."
        )
        % path
    )


def _check_disk_image(path, header, footer):
    """
    Return "qcow2" or "raw", the driver type of the VM disk image file
    ``path`` whose first and last bytes are ``header`` and ``footer`` (see
    _read_image()). Raises ValueError for an image in another format, an
    ISO image, an archive or compressed file, and a file that ends in a
    VHD footer: attached as raw, the guest would see the bytes of the
    file, and Windows Setup could overwrite them. Raises ValueError for a
    qcow2 image as _check_qcow2_header() does.
    """
    fmt = _image_format(header)
    if fmt == "raw":
        _check_vhd_footer(path, footer)
    if fmt == "qcow2":
        _check_qcow2_header(path, header)
    if fmt in ("qcow2", "raw"):
        return fmt
    if fmt == "iso":
        raise ValueError(_iso_error(path))
    if fmt in _ARCHIVE_NAMES:
        raise ValueError(
            _(
                "The disk image '%(path)s' is an archive or compressed file (%(format)s), "
                "not a disk image. Extract the disk image from it first."
            )
            % {"path": path, "format": _ARCHIVE_NAMES[fmt]}
        )
    raise ValueError(
        _(
            "The disk image '%(path)s' is in %(format)s format. The VM disk must be a "
            "qcow2 or raw image: convert it first, for example with "
            "qemu-img convert -O qcow2."
        )
        % {"path": path, "format": _FORMAT_NAMES[fmt]}
    )


def _disk_image_format(path, wrong_kind):
    """
    Return the driver type of ``path``, the local VM disk outside the
    storage pools: "qcow2" or "raw" from the first and last bytes of a
    regular file (_check_disk_image()), or None for a block device.
    Raises ValueError for an image that is not a qcow2 or raw disk image,
    a file that cannot be read, and with ``wrong_kind`` for any other
    kind of file.
    """
    try:
        mode = os.stat(path).st_mode
        if stat.S_ISBLK(mode):
            # Used as raw without reading it, as virt-install and libvirt
            # do: reading a disk device usually needs root
            return None
        image = _read_image(path) if stat.S_ISREG(mode) else None
    except OSError as e:
        log.debug("Cannot read the format of %s: %s", path, e)
        raise ValueError(
            _(
                "blueVM could not read the disk image '%(path)s' to detect its format: "
                "%(error)s. Make the image readable for your user, or use a volume of a "
                "libvirt storage pool, whose format libvirt detects."
            )
            % {"path": path, "error": e.strerror or e}
        ) from None
    if image is None:
        # A directory, FIFO, socket or character device
        raise ValueError(wrong_kind % path)
    return _check_disk_image(path, *image)


def _iso_image_format(path, wrong_kind):
    """
    Return "qcow2" or "raw" from the header of ``path``, a local ISO, or
    None (libvirt then uses raw) when it is not a regular file or cannot
    be read. A cdrom is read-only, so a wrong format cannot damage the
    image. Only a regular file is read: opening a FIFO would block.
    Raises ValueError with ``wrong_kind`` for a directory, which libvirt
    would refuse as a cdrom when the VM starts, and for a qcow2 image as
    _check_qcow2_header() does.
    """
    if os.path.isdir(path):
        raise ValueError(wrong_kind % path)
    if not os.path.isfile(path):
        return None
    try:
        header, _footer = _read_image(path)
    except OSError as e:
        log.debug("Cannot read the format of %s: %s", path, e)
        return None
    if _image_format(header) != "qcow2":
        return "raw"
    _check_qcow2_header(path, header)
    return "qcow2"


def _read_volume_image(conn, path):
    """
    Return the first and last bytes of ``path``, the file of a storage
    volume, as _read_image() does, or None when the connection is remote,
    whose files are on the other host, or the file is not a regular file
    that blueVM can read. libvirt, which runs as root for qemu:///system,
    keeps the images of its default pool unreadable for users.
    """
    if conn.is_remote():
        return None
    try:
        # Only a regular file is read: opening a FIFO would block, and
        # reading a disk device usually needs root
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        return _read_image(path)
    except OSError as e:
        log.debug("Cannot read the format of %s, using libvirt's: %s", path, e)
        return None


def _refresh_command(conn, pool):
    """
    The virsh command that refreshes the storage pool ``pool`` of the
    connection ``conn``, quoted for the shell. It names the connection:
    virsh run by a user without -c usually connects to qemu:///session,
    not to the qemu:///system of blueVM. The pool is one "--pool=<name>"
    word, so that a name like "-x" is no option, and a name with spaces,
    quotes, ";" or "$", which libvirt allows, stays one word. Messages put
    the command at their end after a colon, so that no sentence
    punctuation touches it.
    """
    return "virsh -c %s pool-refresh %s" % (
        shlex.quote(conn.getURI()),
        shlex.quote("--pool=" + pool.name()),
    )


def _volume_image_format(conn, path, pool):
    """
    Return the driver type of ``path``, a file volume of the storage pool
    ``pool`` that libvirt reports as raw or without a format, as the VM
    disk: "raw" when the first and last bytes of the file pass
    _check_disk_image(), or None to keep libvirt's format when blueVM
    cannot read the file (_read_volume_image()).

    Raises ValueError as _check_disk_image() does, and for a qcow2 header.
    libvirt's probe reports a file with a qcow2 header of version 2 or 3
    as qcow2, so the file got that header after the last refresh of the
    pool: a qcow2 image replaced it, or the guest of a raw disk wrote the
    header. A header that a guest wrote must not decide the format of the
    disk, so the user decides: refresh the pool, after which blueVM checks
    the volume as a qcow2 image (_check_volume_qcow2()), or keep the disk
    out of blueVM. The message names the refresh command
    (_refresh_command()). libvirt and QEMU support no other qcow2 version,
    and the volume stays raw after any refresh, so the message for another
    version names it and gives no refresh advice. A file too short to hold
    the whole version field counts as version 0 (_qcow2_version()).
    """
    image = _read_volume_image(conn, path)
    if image is None:
        return None
    header, footer = image
    if _image_format(header) == "qcow2":
        version = _qcow2_version(header)
        if version not in _QCOW2_VERSIONS:
            raise ValueError(
                _(
                    "libvirt reports the storage volume '%(path)s' as a raw image, but the "
                    "file has a header of qcow2 version %(version)d, which libvirt and QEMU "
                    "do not support, so refreshing the storage pool does not help. Check "
                    "where the image comes from: the guest of a raw disk can write such a "
                    "header. Use another image."
                )
                % {"path": path, "version": version}
            )
        raise ValueError(
            _(
                "libvirt reports the storage volume '%(path)s' as a raw image, but the "
                "file has a qcow2 header. Check where the image comes from: the guest "
                "of a raw disk can write such a header. If it is a qcow2 image, refresh "
                "the storage pool '%(pool)s' and try again, with the refresh button in "
                "the Storage tab of the connection details in virt-manager or with this "
                "command: %(command)s"
            )
            % {"path": path, "pool": pool.name(), "command": _refresh_command(conn, pool)}
        )
    return _check_disk_image(path, header, footer)


def _check_volume_qcow2(conn, path, pool):
    """
    Raise ValueError when ``path``, a file volume of the storage pool
    ``pool`` that libvirt reports as qcow2, has no header of qcow2 version
    2 or 3 with QEMU's QCOW_MAGIC, or a qcow2 header that shows
    encryption, a backing file or an external data file
    (_check_qcow2_header()). The format stays libvirt's when blueVM cannot
    read the file (_read_volume_image()).

    libvirt's volume XML shows encryption and a backing file only as the
    header held them at the last refresh of the pool, and no external
    data file at all. A header that the guest of a raw disk wrote is
    reported as qcow2 after a refresh too, and the guest can change it
    again afterwards. libvirt's probe also takes a header whose magic is
    only "QFI" for qcow2. When the VM starts, libvirt parses the file as
    qcow2 whatever it holds: it resolves the backing file named in a QCOW
    header, in a "QFI" header and in a header of any version, and the
    external data file of every version except 2, and gives QEMU access
    to them before QEMU refuses an image that is no qcow2 of version 2 or
    3. So such a file is refused, with the advice to check where it comes
    from and to refresh the pool (_refresh_command()), after which
    libvirt reports the format its probe sees, or to use another image.
    A file that the probe takes for qcow2 although its header does not
    start with QEMU's QCOW_MAGIC stays qcow2 after any refresh
    (_libvirt_probes_qcow2()), so its refusal gives no refresh advice.
    """
    image = _read_volume_image(conn, path)
    if image is None:
        return
    header = image[0]
    if _image_format(header) != "qcow2" or _qcow2_version(header) not in _QCOW2_VERSIONS:
        if _libvirt_probes_qcow2(header):
            raise ValueError(
                _(
                    "libvirt reports the storage volume '%s' as a qcow2 image, but the file "
                    "is not a qcow2 image that QEMU opens: its header starts with 'QFI' and "
                    "qcow2 version 2 or 3, which libvirt takes for qcow2, but not with QEMU's "
                    "qcow2 magic, so refreshing the storage pool does not help. Check where "
                    "the image comes from: the guest of a raw disk can write such a header. "
                    "Use another image."
                )
                % path
            )
        raise ValueError(
            _(
                "libvirt reports the storage volume '%(path)s' as a qcow2 image, but the "
                "file has no header of qcow2 version 2 or 3. Check where the image comes "
                "from: the guest of a raw disk can overwrite a qcow2 header. Refresh the "
                "storage pool '%(pool)s' and try again, or use another image. To refresh "
                "the pool, use the refresh button in the Storage tab of the connection "
                "details in virt-manager or this command: %(command)s"
            )
            % {"path": path, "pool": pool.name(), "command": _refresh_command(conn, pool)}
        )
    _check_qcow2_header(path, header)


def _is_lvm_snapshot(conn, volxml, pool):
    """
    Return True when ``volxml`` is the XML of a block volume of the
    logical storage pool ``pool``. libvirt's logical backend reports the
    origin LV of a snapshot LV as its <backingStore>. DeviceDisk attaches
    every block disk as raw, so QEMU opens only the device-mapper node of
    the snapshot: the origin is no file that QEMU opens.
    """
    if volxml.type != "block":
        return False
    return StoragePool(conn, parsexml=pool.XMLDesc(0)).type == StoragePool.TYPE_LOGICAL


def _volume_format(conn, vol, pool, is_disk, wrong_kind):
    """
    Return the driver type of the storage volume ``vol`` of the storage
    pool ``pool``, or None to let DeviceDisk.set_defaults() pick it, which
    uses the format libvirt reports for a file volume and raw for a block
    or network volume.

    A network volume keeps the format libvirt reports: libvirt's gluster
    backend probes the format of its volumes, and a qcow2 image there is
    no raw disk. libvirt reports raw for the formats its probe does not
    know (_RAW_VOLUME_FORMATS), so a local file volume of format raw, or
    without one, as the VM disk is checked like an image outside the
    pools when blueVM can read it (_volume_image_format()). A local file
    volume of format qcow2 must have a header of qcow2 version 2 or 3,
    and gets the qcow2 checks of an image outside the pools, for every
    role, when blueVM can read it (_check_volume_qcow2()). Other formats
    are used without reading.

    Raises ValueError for an encrypted volume, a volume with a backing
    file, except a snapshot LV (_is_lvm_snapshot()), a directory (with
    ``wrong_kind``), an ISO image as the VM disk, a VM disk whose first or
    last bytes show another format, and a qcow2 volume whose file has no
    header of qcow2 version 2 or 3, or a header that shows encryption, a
    backing file or an external data file.
    """
    volxml = _StorageVolumeXML(conn, parsexml=vol.XMLDesc(0))
    path = volxml.target_path
    fmt = volxml.format
    if volxml.encryption_format:
        raise ValueError(
            _(
                "The storage volume '%s' is encrypted. blueVM does not set up the secret "
                "that QEMU needs to open it: decrypt it into a new volume first, or use "
                "a volume without encryption."
            )
            % path
        )
    if volxml.backing_store and not _is_lvm_snapshot(conn, volxml, pool):
        raise ValueError(
            _(
                "The storage volume '%s' has a backing file. blueVM uses standalone images "
                "only, because a backing file named inside an image decides which host "
                "file QEMU opens. If you trust the volume, flatten it into a new volume "
                "first, for example with qemu-img convert -O qcow2."
            )
            % path
        )
    # libvirt reports a directory in a pool (volume type dir or netdir)
    # with the format dir
    if fmt == "dir":
        raise ValueError(wrong_kind % path)
    if fmt == "iso":
        if is_disk:
            raise ValueError(_iso_error(path))
        # set_defaults() uses raw: QEMU has no iso format
        return None
    if volxml.type == "network":
        return None if fmt in _NO_VOLUME_FORMAT else fmt
    if volxml.type == "file" and fmt == "qcow2":
        _check_volume_qcow2(conn, path, pool)
    if is_disk and volxml.type == "file" and fmt in _RAW_VOLUME_FORMATS:
        return _volume_image_format(conn, path, pool)
    return None


def _driver_type(conn, path, vol, pool, device, wrong_kind):
    """
    Return the driver type of a disk or ISO found by _find_storage(), or
    None to let DeviceDisk.set_defaults() pick it. An image file as the VM
    disk is raw only when its header was read and matches no other
    format, or when it is a volume whose file blueVM cannot read and
    libvirt reports as raw. Raises ValueError when the VM disk is not a
    qcow2 or raw image, or its format cannot be detected, for a qcow2
    image or volume without a header of qcow2 version 2 or 3, for an
    encrypted volume or qcow2 image, a backing file (except the origin of
    a snapshot LV) or an external data file, and with ``wrong_kind``, a
    translated message with %s for the path, for a directory or, as the
    VM disk outside the pools, any file that is not a regular file or a
    block device.
    """
    is_disk = device == DeviceDisk.DEVICE_DISK
    if vol:
        return _volume_format(conn, vol, pool, is_disk, wrong_kind)
    if diskbackend.path_is_url(path):
        if is_disk:
            raise ValueError(
                _(
                    "blueVM cannot read the network disk image '%s' to detect its format. "
                    "Use a volume of a libvirt storage pool, whose format libvirt detects."
                )
                % path
            )
        # An ISO from the network, used unchecked as upstream does
        return None
    if is_disk:
        return _disk_image_format(path, wrong_kind)
    return _iso_image_format(path, wrong_kind)


def _find_all_storage(conn, options):
    """
    Look up the disk image and ISOs of ``options``, and detect the format
    of the disk image, before anything is built. Returns (path, volume,
    pool, driver_type, device, bus) for each one that is set; see
    _find_storage() and _driver_type().
    """
    requests = [
        (
            options.disk_path,
            DeviceDisk.DEVICE_DISK,
            "virtio",
            _("The disk image '%s' was not found."),
            _("The disk image '%s' is not a regular file or a block device."),
        ),
        (
            options.install_iso,
            DeviceDisk.DEVICE_CDROM,
            "sata",
            _("The Windows ISO '%s' was not found."),
            _("The Windows ISO '%s' is a directory, not an ISO image file."),
        ),
        (
            options.virtio_win_iso,
            DeviceDisk.DEVICE_CDROM,
            "sata",
            _("The virtio-win ISO '%s' was not found."),
            _("The virtio-win ISO '%s' is a directory, not an ISO image file."),
        ),
    ]
    found = []
    for path, device, bus, not_found, wrong_kind in requests:
        if not path:
            continue
        path, vol, pool = _find_storage(conn, path, not_found)
        driver_type = _driver_type(conn, path, vol, pool, device, wrong_kind)
        found.append((path, vol, pool, driver_type, device, bus))
    return found


def _set_plain_path(disk, path):
    # DeviceDisk.set_source_path() turns the directory of a path outside
    # the storage pools into a new autostarted pool. Building the XML must
    # not change the host, so set the path as it is, the way
    # set_source_path() does for a path it does not manage.
    disk._change_backend(path, None, None)  # pylint: disable=protected-access
    disk._set_xmlpath(disk.get_source_path())  # pylint: disable=protected-access


def _build_disk(conn, storage):
    path, vol, pool, driver_type, device, bus = storage
    disk = DeviceDisk(conn)
    disk.device = device
    if vol:
        disk.set_vol_object(vol, pool)
    else:
        _set_plain_path(disk, path)
    if driver_type:
        disk.driver_type = driver_type
    disk.bus = bus
    return disk


def _add_hostdevs(guest, addresses):
    # Every function of the GPU slot, the audio function too, is
    # managed='no' (owner decision O-W17, wizard design W-D18): libvirt
    # then never unbinds the card from its host driver when the VM
    # starts, which can freeze a running desktop, and never gives it back
    # when the VM stops. Phase 4 binds the card to vfio-pci at boot
    # (decision D-01). Without that binding libvirt refuses to start the
    # VM with a clear error ("Unmanaged PCI device ... must be manually
    # detached from the host").
    for address in addresses:
        attrs = address.hostdev_attrs()
        hostdev = DeviceHostdev(guest.conn)
        hostdev.mode = "subsystem"
        hostdev.type = "pci"
        hostdev.managed = False
        hostdev.domain = attrs["domain"]
        hostdev.bus = attrs["bus"]
        hostdev.slot = attrs["slot"]
        hostdev.function = attrs["function"]
        guest.add_device(hostdev)


def _check_spice(guest):
    # libvirt rejects SPICE devices when QEMU is built without SPICE
    domcaps = guest.lookup_domcaps()
    if not (domcaps.supports_graphics_spice() and domcaps.supports_channel_spicevmc()):
        raise ValueError(
            _(
                "QEMU on this host does not support SPICE graphics or the spicevmc "
                "channel. The blueVM profile needs both: Looking Glass uses SPICE for "
                "the keyboard, mouse, clipboard and audio."
            )
        )


def _add_looking_glass_devices(guest, shmem_mib):
    conn = guest.conn
    shmem = DeviceShMem(conn)
    shmem.name = LOOKING_GLASS_SHMEM_NAME
    shmem.type = DeviceShMem.MODEL_IVSHMEM_PLAIN
    shmem.size = shmem_mib
    shmem.size_unit = "M"
    guest.add_device(shmem)

    # The guest audio: with a dummy plug on the NVIDIA card nobody hears
    # its HDMI audio. As the Looking Glass libvirt documentation shows, an
    # Intel HDA sound card sends it to the SPICE audio backend, and the
    # Looking Glass client plays it.
    audio = DeviceAudio(conn)
    audio.id = _AUDIO_ID
    audio.type = "spice"
    sound = DeviceSound(conn)
    sound.model = _SOUND_MODEL
    sound.audio_id = audio.id
    guest.add_device(sound)
    guest.add_device(audio)


def _add_display_devices(guest, options, shmem_mib):
    # Looking Glass: input, clipboard and audio through SPICE, the picture
    # through the shared memory
    conn = guest.conn
    graphics = DeviceGraphics(conn)
    graphics.type = DeviceGraphics.TYPE_SPICE
    guest.add_device(graphics)

    channel = DeviceChannel(conn)
    channel.type = DeviceChannel.TYPE_SPICEVMC
    guest.add_device(channel)

    video = DeviceVideo(conn)
    video.model = "vga" if options.setup_display else "none"
    guest.add_device(video)

    for input_type in (DeviceInput.TYPE_MOUSE, DeviceInput.TYPE_KEYBOARD):
        dev = DeviceInput(conn)
        dev.type = input_type
        dev.bus = DeviceInput.BUS_VIRTIO
        guest.add_device(dev)

    if options.looking_glass:
        _add_looking_glass_devices(guest, shmem_mib)


def _add_devices(guest, options, addresses, shmem_mib, storage):
    conn = guest.conn
    for found in storage:
        guest.add_device(_build_disk(conn, found))

    guest.add_device(DeviceController.get_usb3_controller(conn, guest))
    if options.network:
        iface = DeviceInterface(conn)
        iface.type = DeviceInterface.TYPE_VIRTUAL
        iface.source = _NETWORK_NAME
        iface.model = "virtio"
        guest.add_device(iface)

    tpm = DeviceTpm(conn)
    tpm.model = DeviceTpm.MODEL_CRB
    tpm.type = DeviceTpm.TYPE_EMULATOR
    tpm.version = DeviceTpm.VERSION_2_0
    guest.add_device(tpm)

    _add_display_devices(guest, options, shmem_mib)
    _add_hostdevs(guest, addresses)

    # All VM memory is locked for the GPU's DMA, so a balloon is useless
    balloon = DeviceMemballoon(conn)
    balloon.model = "none"
    guest.add_device(balloon)


def _set_boot_order(guest):
    # Disk first: Windows setup reboots several times and must boot from
    # the disk, not the installer again. The empty disk of a new VM falls
    # through to the cdrom.
    if not any(disk.is_cdrom() for disk in guest.devices.disk):
        return
    order = [DomainOs.BOOT_DEVICE_HARDDISK, DomainOs.BOOT_DEVICE_CDROM]
    if guest.can_use_device_boot_order():
        order = guest.convert_old_boot_order(order)
    guest.set_boot_order(order)


def _skip_unwanted_defaults(guest):
    # The profile adds its own devices, so set_defaults() must not add a
    # console, a qemu-ga channel, a USB tablet, an RNG, a sound card (the
    # profile has one only with Looking Glass), USB redirection, or its
    # own graphics and TPM
    guest.skip_default_console = True
    guest.skip_default_channel = True
    guest.skip_default_input = True
    guest.skip_default_rng = True
    guest.skip_default_sound = True
    guest.skip_default_usbredir = True
    guest.skip_default_graphics = True
    guest.skip_default_tpm = True


def _marker_profile(memory):
    # The plan's preset, unless vm_gib changed the preset's size
    preset_gib = PROFILE_VM_GIB.get(memory.profile)
    if preset_gib is not None and memory.vm_kib == preset_gib * _GIB_KIB:
        return memory.profile
    return MARKER_PROFILE_CUSTOM


def _windows_warnings(options):
    """Translated warnings for choices that keep Windows from installing"""
    warnings = []
    if options.memory.vm_kib < WIN11_MIN_MEMORY_GIB * _GIB_KIB:
        warnings.append(
            _(
                "The VM gets %(vm)d GiB of memory. Windows 11 needs at least %(min)d GiB, "
                "and Windows Setup refuses to install with less."
            )
            % {"vm": options.memory.vm_gib, "min": WIN11_MIN_MEMORY_GIB}
        )
    vcpus = options.cpu.vcpus
    if vcpus < WIN11_MIN_VCPUS:
        warnings.append(
            ngettext(
                "The VM gets %(vcpus)d vCPU. Windows 11 needs at least %(min)d, "
                "and Windows Setup refuses to install with fewer.",
                "The VM gets %(vcpus)d vCPUs. Windows 11 needs at least %(min)d, "
                "and Windows Setup refuses to install with fewer.",
                vcpus,
            )
            % {"vcpus": vcpus, "min": WIN11_MIN_VCPUS}
        )
    if options.install_iso and options.disk_path and not options.virtio_win_iso:
        warnings.append(
            _(
                "Windows Setup has no driver for the virtio disk and will not show it. "
                "Also attach the virtio-win ISO and load the storage driver from it."
            )
        )
    return warnings


def build_guest(conn, options):
    """
    Build the blueVM Windows 11 guest described by ``options`` (a
    ProfileOptions) for ``conn``, a virtinst connection to a QEMU/KVM host
    (in virt-manager: vmmConnection.get_backend()). Returns a BlueVMGuest
    that is not defined yet: define it with conn.defineXML(guest.get_xml()).

    Building changes nothing on the host: no storage pool is created,
    started or refreshed, and nothing is written. A disk or ISO path is a
    volume of an active storage pool, by path or URL, or on a local
    connection an existing path used as it is. Unlike virt-manager, a
    directory outside the pools does not become a new pool. A volume keeps
    the format libvirt reports (raw for a block device), except a local
    file volume as the VM disk that libvirt reports as raw (see below).
    Checking that QEMU may read the path (DeviceDisk.check_path_search) is
    left to the caller.

    Every GPU function is a PCI hostdev with managed='no' (_add_hostdevs()):
    libvirt neither unbinds the card from a host driver when the VM starts
    nor gives it back when the VM stops, and it refuses to start the VM
    while a function is not bound to vfio-pci.

    A wrong format would show the guest the bytes of the image file, and
    Windows Setup could overwrite the image. So the VM disk outside the
    pools must be a block device, used as raw, or an image file whose
    first and last bytes blueVM reads: qcow2, or raw when no other format
    of libvirt's or QEMU's probes matches and the file is no archive,
    compressed file or VHD. libvirt reports raw for the formats its probe
    does not know, so a file volume of a local connection that libvirt
    reports as raw, or without a format, gets the same check as the VM
    disk when blueVM can read the file; else it keeps libvirt's format.
    Such a volume with a qcow2 header is refused: the pool needs a
    refresh, or the guest of a raw disk wrote that header, which must not
    decide the format. A qcow2 version other than 2 or 3 is named in the
    refusal instead of a refresh advice: libvirt and QEMU do not support
    it. The refresh advice names the virsh command with the connection
    URI and the pool, quoted for the shell. An ISO outside the pools is
    qcow2 or else raw, and a URL that is not a volume becomes a network
    ISO without a check, as upstream does. A directory is no ISO: libvirt
    would refuse it when the VM starts.

    blueVM sets up no disk secrets and uses standalone images only, for
    every disk and ISO: an encrypted volume or qcow2 image is refused, and
    so is a volume with a backing file or a qcow2 image with a backing
    file or an external data file, because a file named inside an image
    decides which host file QEMU opens. A snapshot LV, a block volume of a
    logical pool whose backing store is its origin LV, is accepted: it is
    attached as raw, so QEMU opens only the device node of the snapshot.
    blueVM reads the header of a qcow2 image outside the pools, and of a
    file volume of a local connection that libvirt reports as qcow2 when
    blueVM can read the file, which keeps libvirt's format: libvirt's
    volume XML shows no external data file, and shows the header as it
    was at the last refresh of the pool. Such an image or volume must have
    a header of qcow2 version 2 or 3: QEMU opens no other version, but
    libvirt, which parses a qcow2 disk when the VM starts, resolves the
    backing file and the data file named in another header before QEMU
    refuses it.

    Choices that libvirt accepts but that keep Windows Setup from
    installing do not raise. The returned guest's ``warnings`` lists them
    as translated messages: less memory or fewer vCPUs than Windows 11
    needs (WIN11_MIN_MEMORY_GIB, WIN11_MIN_VCPUS), and a disk with an
    install ISO but without the virtio-win ISO.

    Raises ValueError for invalid options, a name that is invalid or in
    use, a disk or ISO path that is not found or is a directory, an
    encrypted image or volume or one with a backing file or an external
    data file (see above), a qcow2 image or volume without a header of
    qcow2 version 2 or 3, a VM disk in another format (or an ISO image,
    an archive, a compressed file or a VHD) or whose format cannot be read
    outside the pools, a local volume that libvirt reports as raw with a
    qcow2 header, a URL as the VM disk that is not a volume, a host
    without KVM for x86_64 q35 guests, a QEMU without SPICE, or an osinfo
    database without Windows 11.
    """
    addresses = _passthrough_addresses(options.gpu_addresses)
    Guest.validate_name(conn, options.name)
    shmem_mib = None
    if options.looking_glass:
        shmem_mib = looking_glass_shmem_mib(options.lg_width, options.lg_height)
    storage = _find_all_storage(conn, options)

    guest = BlueVMGuest(conn)
    guest.name = options.name
    guest.type = "kvm"
    guest.os.os_type = "hvm"
    guest.os.arch = "x86_64"
    guest.os.machine = "q35"
    guest.set_capabilities_defaults()
    _check_spice(guest)
    guest.set_os_name(_OS_NAME)
    guest.bluevm.version = MARKER_VERSION
    guest.bluevm.profile = _marker_profile(options.memory)

    _set_memory(guest, options.memory)
    _set_cpu(guest, options.cpu)
    _set_firmware_and_features(guest)
    _add_devices(guest, options, addresses, shmem_mib, storage)
    _set_boot_order(guest)

    _skip_unwanted_defaults(guest)
    guest.set_defaults(guest)
    guest.warnings = _windows_warnings(options)
    return guest
