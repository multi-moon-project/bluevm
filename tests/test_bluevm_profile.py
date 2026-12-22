# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import bz2
import functools
import gzip
import importlib.util
import io
import lzma
import os
import re
import shlex
import stat
import struct
import tarfile
import xml.etree.ElementTree as ET
import zipfile

import pytest

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

from virtinst import DeviceInterface, Guest, StoragePool, StorageVolume, xmlbuilder
from virtinst.bluevm.detect import GPU_NVIDIA, IOMMU_READY, PCIAddress, find_gpus
from virtinst.bluevm.plan import HUGEPAGE_1G_KIB, PROFILE_BALANCED, plan_cpus, plan_memory
from virtinst.bluevm.profile import (
    BLUEVM_XMLNS,
    DEFAULT_VM_NAME,
    LOOKING_GLASS_SHMEM_NAME,
    MARKER_PROFILE_CUSTOM,
    MARKER_VERSION,
    WIN11_MIN_MEMORY_GIB,
    WIN11_MIN_VCPUS,
    BlueVMGuest,
    ProfileOptions,
    build_guest,
    is_bluevm_guest,
    looking_glass_shmem_mib,
    marker_version,
    parse_guest,
)
from virtinst.bluevm.topology import HostCPU, HostTopology
from virtinst.xmletree import ETreeAPI
from virtinst.xmllibxml2 import Libxml2API

COMPAREDIR = os.path.join(utils.DATADIR, "bluevm", "compare")
CAPSDIR = os.path.join(utils.DATADIR, "bluevm", "caps")
KVM_CAPS = os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64.xml")
KVM_DOMCAPS = os.path.join(utils.DATADIR, "capabilities", "kvm-x86_64-domcaps-latest.xml")

# Options that make a test-driver URI look like a local KVM host, as in
# utils.URIs.kvm_x86
_KVM_OPTS = ",fakeuri=qemu:///system,caps=%s,domcaps=%s" % (KVM_CAPS, KVM_DOMCAPS)

# The NVIDIA GPU of the ARSITEKTUR example: VGA and HDMI audio functions
GPU_ADDRESSES = [PCIAddress(0, 1, 0, 0), PCIAddress(0, 1, 0, 1)]

# Volumes of the pool-dir pool in tests/data/testdriver/testdriver.xml
DISK_PATH = "/pool-dir/testvol1.img"
WINDOWS_ISO = "/pool-dir/iso-vol"
# Upstream test_cli uses this volume as the driver ISO ('cdrom-double').
# Its qcow2 format becomes the driver type of the cdrom.
VIRTIO_WIN_ISO = "/pool-dir/testvol2.img"
MISSING_PATH = "/pool-dir/bluevm-missing.img"
# A volume of pool-dir of type file and format dir, as libvirt reports a
# directory in a dir pool
DIR_VOLUME = "/pool-dir/dir-vol"
# Network volumes of testdriver.xml: rbd (raw), gluster (qcow2 and raw)
# and an iscsi-direct LUN without a format: libvirt drops the "unknown"
# of testdriver.xml
RBD_VOLUME = "rbd-sourcename/some-rbd-vol"
RBD_URL = "rbd://ceph-mon-1.example.com:6789/" + RBD_VOLUME
GLUSTER_QCOW2_URL = "gluster://192.168.1.100/test-volume/test-gluster.qcow2"
GLUSTER_RAW_URL = "gluster://192.168.1.100/test-volume/some/dir/test-gluster.raw"
ISCSI_DIRECT_VOLUME = (
    "ip-10.66.144.87:3260-iscsi-iqn.2017-12.com.virttest:emulated-iscsi-noauth.target2-lun-1"
)
# The ProfileOptions of the VM disk and the two ISOs
_ROLES = ("disk_path", "install_iso", "virtio_win_iso")

_QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
_GIB_KIB = 1024 * 1024


def _be32(value):
    return struct.pack(">I", value)


def _le32(value):
    return struct.pack("<I", value)


def _be64(value):
    return struct.pack(">Q", value)


# The virtual size of the test images: 100 GB, not a multiple of 4 GiB,
# so the low 32 bits of the size field next to crypt_method are not 0
_IMAGE_SIZE = 100 * 10**9


def _qcow2_header(version=3, backing_offset=0, backing_size=0, crypt_method=0, incompatible=0):
    """
    QEMU's QCowHeader (block/qcow2.h) of a 100 GB image with 64 KiB
    clusters: magic, version, backing file offset and size, cluster_bits,
    size, crypt_method, l1_size (one L2 table per 512 MiB), l1_table_offset,
    refcount_table_offset, refcount_table_clusters, nb_snapshots and
    snapshots_offset (72 bytes), then from version 3 on the incompatible,
    compatible (lazy refcounts) and autoclear feature bits, refcount_order
    and header_length. The fields around the ones blueVM reads are not 0,
    so a field read at the wrong offset or with the wrong width shows.
    """
    header = (
        b"QFI\xfb"
        + _be32(version)
        + _be64(backing_offset)
        + _be32(backing_size)
        + _be32(16)
        + _be64(_IMAGE_SIZE)
        + _be32(crypt_method)
        + _be32(187)
        + _be64(0x30000)
        + _be64(0x10000)
        + _be32(1)
        + _be32(0)
        + _be64(0)
    )
    if version >= 3:
        header += _be64(incompatible) + _be64(1) + _be64(0) + _be32(4) + _be32(104)
    return header


# QEMU's QCowHeader of a QCOW (version 1) image (block/qcow.c): magic,
# version, backing file offset and size, mtime, size, cluster_bits,
# l2_bits, padding, crypt_method at offset 36, l1_table_offset. Where
# qcow2 has crypt_method, it has cluster_bits and l2_bits.
_QCOW1_HEADER = (
    b"QFI\xfb"
    + _be32(1)
    + _be64(0)
    + _be32(0)
    + _be32(0x65A0BC00)
    + _be64(_IMAGE_SIZE)
    + bytes([12, 9, 0, 0])
    + _be32(0)
    + _be64(48)
)


# QCOW2_INCOMPAT_DATA_FILE of QEMU block/qcow2.h: the guest data is in an
# external data file named in a header extension
_QCOW2_DATA_FILE_BIT = 1 << 2

# Image headers, written after the format specifications: QEMU's
# QCowHeader, VdiHeader, VMDK descriptor, ISO 9660, ...
_QCOW2_HEADER = _qcow2_header()
_VMDK_DESCRIPTOR = (
    b"# Disk DescriptorFile\nversion=1\nCID=fffffffe\nparentCID=ffffffff\n"
    b'createType="monolithicFlat"\n\n# Extent description\n'
    b'RW 134217728 FLAT "win11-flat.vmdk" 0\n'
)
_VDI_HEADER = (
    b"<<< Oracle VM VirtualBox Disk Image >>>\n".ljust(0x40, b"\0")
    + _le32(0xBEDA107F)
    + _le32(0x00010001)
    + bytes(64)
)
_ISO_HEADER = bytes(32768) + b"\x01CD001\x01" + bytes(2041)
# The cookie of a VHD footer, spelled as in the format
_VHD_COOKIE = b"conectix"  # codespell:ignore conectix
# A protective MBR, then the GPT header in sector 1
_GPT_HEADER = bytes(446) + b"\0\0\x02\0\xee" + bytes(59) + b"\x55\xaa" + b"EFI PART" + bytes(504)
_VHDX_HEADER = b"vhdxfile" + "QEMU".encode("utf-16-le") + bytes(504)
_LUKS_HEADER = b"LUKS\xba\xbe" + struct.pack(">H", 1) + b"aes".ljust(32, b"\0") + bytes(96)


# The disk data of the VHD test images: 272 sectors, 4 cylinders of 4
# heads and 17 sectors per track, a size that QEMU's vpc_create() keeps
# (it rounds a size up to whole cylinders of calculate_geometry())
_VHD_DATA = _GPT_HEADER.ljust(272 * 512, b"\0")


def _vhd_footer(disk_type, size=len(_VHD_DATA)):
    """
    The 512 byte footer of a VHD (QEMU block/vpc.c: VHDFooter) of ``size``
    bytes, as QEMU's vpc driver writes it: the cookie, features, version,
    the data offset (none for a fixed disk, else the dynamic disk header
    after the copy of the footer), the time stamp, creator application,
    creator version and host OS, the original and current size, the CHS
    geometry of QEMU's calculate_geometry() for a disk of less than 34 MiB
    (4 heads, 17 sectors per track), the disk type at offset 60 (2 is
    VHD_FIXED), the checksum at offset 64, the UUID and the saved state.
    The fields around the disk type are not 0, so a disk type read at the
    wrong offset or with the wrong width shows.
    """
    heads, sectors_per_track = 4, 17
    cylinders = size // 512 // sectors_per_track // heads
    footer = (
        _VHD_COOKIE
        + _be32(2)
        + _be32(0x10000)
        + (b"\xff" * 8 if disk_type == 2 else _be64(512))
        + _be32(0x30F1E7A5)
        + b"qemu"
        + _be32(0x50003)
        + b"Wi2k"
        + _be64(size)
        + _be64(size)
        + struct.pack(">HBB", cylinders, heads, sectors_per_track)
        + _be32(disk_type)
    )
    rest = bytes.fromhex("6e9f8a2c41b35d07a1c4e2b9f0d38c56") + bytes(428)
    checksum = ~(sum(footer) + sum(rest)) & 0xFFFFFFFF
    return footer + _be32(checksum) + rest


def _vhd_image(disk_type):
    """A VHD whose only footer, of ``disk_type``, follows the disk data"""
    return _VHD_DATA + _vhd_footer(disk_type)


# A fixed VHD: the disk data, then the footer only at the end
_FIXED_VHD = _vhd_image(2)

# Headers of VM disk images that blueVM attaches: id, header, driver type
_DISK_HEADERS = [
    ("qcow2-v2", _qcow2_header(version=2), "qcow2"),
    ("qcow2-v3", _QCOW2_HEADER, "qcow2"),
    # The last cluster of a qcow2 image may hold any guest data
    ("qcow2-ending-in-vhd-footer", _QCOW2_HEADER + bytes(1024) + _vhd_footer(2), "qcow2"),
    # QEMU and libvirt find a backing file only when the offset and the
    # length of its name are both set
    ("qcow2-backing-size-without-offset", _qcow2_header(backing_size=27), "qcow2"),
    ("qcow2-backing-offset-empty-name", _qcow2_header(backing_offset=0x150), "qcow2"),
    # The dirty, compression type and extended L2 bits: no other file
    ("qcow2-v3-feature-bits", _qcow2_header(incompatible=1 | 8 | 16), "qcow2"),
    # Version 2 has no feature bits: its header extensions start there
    ("qcow2-v2-extension", _qcow2_header(version=2) + _be64(_QCOW2_DATA_FILE_BIT), "qcow2"),
    ("raw-zeros", bytes(65536), "raw"),
    ("raw-gpt", _GPT_HEADER, "raw"),
    ("raw-zero-length", b"", "raw"),
    # Magics at another offset, or incomplete, are raw data
    ("raw-vdi-signature-at-0", _le32(0xBEDA107F) + bytes(124), "raw"),
    ("raw-cd001-at-32768", bytes(32768) + b"CD001" + bytes(16), "raw"),
    ("raw-qfi-without-fb", b"QFI\0" + _be32(3) + bytes(56), "raw"),
    ("raw-shell-script", b"#!/bin/sh\necho version=1\n", "raw"),
    ("raw-ustar-at-0", b"ustar\x0000" + bytes(1024), "raw"),
    ("raw-bzh0", b"BZh0" + bytes(64), "raw"),
    ("raw-pk-without-zip-header", b"PK\0\0" + bytes(64), "raw"),
    ("raw-xz-magic-start", b"\xfd7zXZ\x01" + bytes(64), "raw"),
    ("raw-7z-signature-start", b"7z\xbc\xaf\0\0" + bytes(64), "raw"),
    ("raw-zstd-magic-start", b"\x28\xb5\x2f\0" + bytes(64), "raw"),
    # A VHD footer that does not end the file
    ("raw-vhd-footer-not-at-end", _FIXED_VHD + b"\0", "raw"),
    # Text that QEMU's vmdk_probe() does not take for a descriptor: a
    # version it does not know, an empty line, "version=1" not followed by
    # a line end, or a "version=" line ending in byte 513, after the 512
    # bytes it reads
    ("raw-vmdk-version-4", b"# Disk\nversion=4\nCID=1\n", "raw"),
    ("raw-vmdk-version-10", b"# Disk\nversion=10\n", "raw"),
    ("raw-vmdk-empty-line", b"# Disk\n\nversion=1\n", "raw"),
    ("raw-vmdk-past-512", b"#" + b"x" * 501 + b"\nversion=1\n", "raw"),
    # Text like the start of a VMware descriptor, but not at the start of
    # the file or not "# Disk DescriptorFile"
    ("raw-descriptor-not-at-start", bytes(512) + b"# Disk DescriptorFile\nversion=1\n", "raw"),
    ("raw-descriptor-other-comment", b"# Disk Descriptor\n" + bytes(64), "raw"),
]
# The qcow2 images of _DISK_HEADERS
_QCOW2_DISK_HEADERS = [entry for entry in _DISK_HEADERS if entry[2] == "qcow2"]

# qcow2 images that blueVM refuses for every role: id, header, the
# message after "The qcow2 image '<path>' "
_QCOW2_ENCRYPTED = (
    "is encrypted. blueVM does not set up the secret that QEMU needs to open it: decrypt "
    "it into a new image first, or use an image without encryption."
)
_QCOW2_BACKING_FILE = (
    "has a backing file. blueVM uses standalone images only, because a backing file named "
    "inside an image decides which host file QEMU opens. If you trust the image, flatten "
    "it into a new image first, for example with qemu-img convert -O qcow2."
)
_QCOW2_DATA_FILE = (
    "has an external data file. blueVM uses standalone images only, because a data file "
    "named inside an image decides which host file QEMU opens. If you trust the image, "
    "convert it into a new image first, for example with qemu-img convert -O qcow2."
)
_QCOW2_REFUSED_HEADERS = [
    # crypt_method: 1 is AES, 2 is LUKS, and QEMU refuses any other
    ("qcow2-aes", _qcow2_header(crypt_method=1), _QCOW2_ENCRYPTED),
    ("qcow2-luks", _qcow2_header(crypt_method=2), _QCOW2_ENCRYPTED),
    ("qcow2-v2-aes", _qcow2_header(version=2, crypt_method=1), _QCOW2_ENCRYPTED),
    ("qcow2-crypt-method-high-byte", _qcow2_header(crypt_method=1 << 24), _QCOW2_ENCRYPTED),
    # The backing file name follows the header
    ("qcow2-backing", _qcow2_header(backing_offset=0x150, backing_size=27), _QCOW2_BACKING_FILE),
    (
        "qcow2-v2-backing",
        _qcow2_header(version=2, backing_offset=0x150, backing_size=27),
        _QCOW2_BACKING_FILE,
    ),
    (
        "qcow2-backing-offset-high-byte",
        _qcow2_header(backing_offset=1 << 56, backing_size=27),
        _QCOW2_BACKING_FILE,
    ),
    # A name longer than QEMU takes still names a backing file
    (
        "qcow2-backing-size-high-byte",
        _qcow2_header(backing_offset=0x150, backing_size=1 << 24),
        _QCOW2_BACKING_FILE,
    ),
    ("qcow2-data-file", _qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT), _QCOW2_DATA_FILE),
]


def _with_version(header, version):
    """``header`` with ``version`` in its version field"""
    return header[:4] + _be32(version) + header[8:]


# A QCOW (version 1) image whose 8 byte backing file name follows its
# 48 byte header
_QCOW1_BACKING_HEADER = _QCOW1_HEADER[:8] + _be64(48) + _be32(8) + _QCOW1_HEADER[20:] + b"base.img"

# qcow2 headers of a version that QEMU does not open: id, header, the
# version in the message. A file too short to hold the whole version
# field counts as version 0.
_QCOW2_OTHER_VERSIONS = [
    ("version-0", _qcow2_header(version=0), 0),
    # libvirt reads the data file of every version except 2
    ("version-0-data-file", _with_version(_qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT), 0), 0),
    ("version-0-aes", _with_version(_qcow2_header(crypt_method=1), 0), 0),
    ("version-4", _qcow2_header(version=4), 4),
    # libvirt reads the backing file of any version
    ("version-4-backing", _qcow2_header(version=4, backing_offset=0x150, backing_size=27), 4),
    # The version is a 32 bit field: its last byte alone would say 3
    ("version-0x103", _qcow2_header(version=0x103), 0x103),
    ("version-max", _qcow2_header(version=0xFFFFFFFF), 0xFFFFFFFF),
    ("magic-only", b"QFI\xfb", 0),
    ("short-version-3", b"QFI\xfb\x03", 0),
    ("short-version-0-0-3", b"QFI\xfb\x00\x00\x03", 0),
    # Part of a version field that would read as 1 is no QCOW header either
    ("short-version-1", b"QFI\xfb\x01", 0),
    ("short-version-0-0-1", b"QFI\xfb\x00\x00\x01", 0),
]

# A qcow2 version 3 header whose magic is "QFI" and a NUL, not QEMU's
# QCOW_MAGIC
_QFI0_V3 = b"QFI\0" + _QCOW2_HEADER[4:]

# Files that libvirt may report as qcow2 but that are no qcow2 image of
# version 2 or 3 with QEMU's QCOW_MAGIC, and that a refresh of the pool
# makes libvirt report in another format: id, file
_NOT_QCOW2_HEADERS = [
    # QCOW: libvirt parses its backing file as qcow2's
    ("qcow-v1", _QCOW1_HEADER),
    ("qcow-v1-backing", _QCOW1_BACKING_HEADER),
    # libvirt's probe matches only "QFI" and the version: version 1 is
    # QCOW for it, and another version than 1, 2 or 3 is raw
    ("qfi0-v1", b"QFI\0" + _QCOW1_HEADER[4:]),
    ("qfi0-v4", b"QFI\0" + _qcow2_header(version=4)[4:]),
    # The probe checks the ISO 9660 descriptor and the VDI signature with
    # its version before "QFI": these are an ISO and a VDI image for it
    ("qfi0-v3-iso", _QFI0_V3 + _ISO_HEADER[len(_QFI0_V3) :]),
    ("qfi0-v3-vdi", _QFI0_V3[:0x40] + _VDI_HEADER[0x40:]),
    # Without "QFI", a version field of 2 or 3 is no qcow2 for the probe
    ("qfj-v3", b"QFJ\xfb" + _QCOW2_HEADER[4:]),
    *((name, header) for name, header, _version in _QCOW2_OTHER_VERSIONS),
    # Other data
    ("gpt", _GPT_HEADER),
    ("zeros", bytes(65536)),
    ("empty", b""),
    ("vhdx", _VHDX_HEADER),
]
# Files whose header starts with "QFI" and has qcow2 version 2 or 3, but
# not QEMU's QCOW_MAGIC, and that hold no magic that libvirt's probe
# checks first: the probe compares only "QFI" and the version, so it
# reports them as qcow2 after any refresh of the pool, and QEMU does not
# open them: id, file
_QFI_QCOW2_HEADERS = [
    ("qfi0-v3", _QFI0_V3),
    ("qfi0-v3-backing", b"QFI\0" + _qcow2_header(backing_offset=0x150, backing_size=27)[4:]),
    ("qfi0-v3-data-file", b"QFI\0" + _qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT)[4:]),
    ("qfi0-v2", b"QFI\0" + _qcow2_header(version=2)[4:]),
    ("qfix-v3", b"QFIX" + _QCOW2_HEADER[4:]),
    ("qfi-fa-v3", b"QFI\xfa" + _QCOW2_HEADER[4:]),
    # The version field alone is enough for the probe
    ("qfi0-v3-8-bytes", b"QFI\0" + _be32(3)),
    # Near misses of the magics that the probe checks first: "CD001" one
    # byte early, and the VDI signature with another VDI version
    ("qfi0-v3-cd001-at-32768", _QFI0_V3.ljust(32768, b"\0") + b"CD001" + bytes(16)),
    (
        "qfi0-v3-vdi-version-0x10000",
        _QFI0_V3[:0x40] + _VDI_HEADER[0x40:0x44] + _le32(0x00010000) + _VDI_HEADER[0x48:],
    ),
]
# Headers of the other image formats that libvirt's or QEMU's probes
# detect: id, header, the format's name in the error message
_OTHER_FORMAT_HEADERS = [
    ("qcow-v1", _QCOW1_HEADER, "QCOW"),
    ("qed", b"QED\0" + _le32(65536) + _le32(16) + bytes(56), "QED"),
    ("vmdk-sparse", b"KDMV" + _le32(1) + _le32(3) + bytes(64), "VMware VMDK"),
    ("vmdk3-cowd", b"COWD" + _le32(1) + bytes(64), "VMware VMDK"),
    ("vmdk-descriptor", _VMDK_DESCRIPTOR, "VMware VMDK"),
    ("vmdk-descriptor-crlf", _VMDK_DESCRIPTOR.replace(b"\n", b"\r\n"), "VMware VMDK"),
    # QEMU's vmdk_probe(): comment lines and lines of spaces, which may
    # end in "\r\n", before "version=" 1, 2 or 3 and "\n" or "\r\n", all
    # in the first 512 bytes. No "# Disk DescriptorFile" needed.
    ("vmdk-descriptor-qemu", b"# written by hand\n   \nversion=2\nCID=1\n", "VMware VMDK"),
    ("vmdk-descriptor-qemu-crlf", b"# x\r\nversion=1\r\n", "VMware VMDK"),
    ("vmdk-descriptor-qemu-bare-comment", b"#\nversion=1\n", "VMware VMDK"),
    ("vmdk-descriptor-qemu-spaces-crlf", b"# x\n  \r\nversion=3\n", "VMware VMDK"),
    ("vmdk-descriptor-qemu-at-512", b"#" + b"x" * 500 + b"\nversion=1\n", "VMware VMDK"),
    # A descriptor that vmdk_probe() misses but that starts like VMware's
    (
        "vmdk-descriptor-start",
        b'# Disk DescriptorFile\nencoding="UTF-8"\nversion=1\n',
        "VMware VMDK",
    ),
    # A descriptor with "ustar" at offset 257 of its text, where a tar
    # header has its magic, is still a descriptor: QEMU's vmdk_probe()
    # takes it, and tar would refuse it for its header checksum
    ("vmdk-descriptor-ustar-at-257", _VMDK_DESCRIPTOR.ljust(257, b"#") + b"ustar\n", "VMware VMDK"),
    ("vdi", _VDI_HEADER, "VirtualBox VDI"),
    # A dynamic VHD: the copy of its footer, then the dynamic disk header
    ("vpc", _vhd_footer(3) + b"cxsparse" + bytes(1016), "VHD"),
    ("vhdx", _VHDX_HEADER, "VHDX"),
    ("parallels", b"WithoutFreeSpace" + _le32(2) + bytes(48), "Parallels"),
    ("ploop", b"WithouFreSpacExt" + _le32(2) + bytes(48), "Parallels"),
    (
        "bochs",
        b"Bochs Virtual HD Image".ljust(32, b"\0")
        + b"Redolog".ljust(16, b"\0")
        + b"Growing".ljust(16, b"\0")
        + _le32(0x20000)
        + bytes(64),
        "Bochs",
    ),
    (
        "cloop",
        b"#!/bin/sh\n#V2.0 Format\n"
        b"modprobe cloop file=$0 && mount -r -t iso9660 /dev/cloop $1\n" + bytes(64),
        "cloop",
    ),
    ("uml-cow", b"OOOM" + _be32(2) + bytes(1040), "UML COW"),
    ("luks", _LUKS_HEADER, "LUKS"),
]


def _tar(tar_format):
    """A tar archive whose first member is an OVF descriptor, as in an OVA"""
    ovf = b"<?xml version='1.0'?><Envelope/>\n"
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tar_format) as tar:
        member = tarfile.TarInfo("WinDevEval.ovf")
        member.size = len(ovf)
        tar.addfile(member, io.BytesIO(ovf))
    return data.getvalue()


def _zip():
    """A ZIP archive with a VHDX, as Windows evaluation VMs are downloaded"""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("WinDevEval.vhdx", _VHDX_HEADER)
    return data.getvalue()


# Archives and compressed files that hold a disk image: id, file, the
# format's name in the error message. Python writes the first ones; the
# Zstandard frame and the 7z signature header are written by hand.
_ARCHIVE_HEADERS = [
    ("tar-ustar", _tar(tarfile.USTAR_FORMAT), "tar"),
    ("tar-gnu", _tar(tarfile.GNU_FORMAT), "tar"),
    ("tar-pax", _tar(tarfile.PAX_FORMAT), "tar"),
    ("zip", _zip(), "ZIP"),
    ("gzip", gzip.compress(_QCOW2_HEADER, mtime=0), "gzip"),
    # gzip is known by its two ID bytes, whatever compression method follows
    ("gzip-reserved-method", b"\x1f\x8b\x00" + bytes(64), "gzip"),
    ("xz", lzma.compress(_QCOW2_HEADER), "xz"),
    # "BZh" and the block size of each compression level
    *(
        ("bzip2-level-%d" % level, bz2.compress(_QCOW2_HEADER, level), "bzip2")
        for level in range(1, 10)
    ),
    ("zstd", b"\x28\xb5\x2f\xfd\x24\x48" + bytes(64), "Zstandard"),
    ("7z", b"7z\xbc\xaf\x27\x1c\x00\x04" + bytes(64), "7-Zip"),
]

# The messages after "The disk image '<path>' " for a file whose last 512
# bytes are a VHD footer
_VHD_FIXED = (
    "is a fixed-size VHD image: its last 512 bytes are a VHD footer, which the VM would "
    "see as disk data and overwrite. Convert it first, for example with "
    "qemu-img convert -f vpc -O qcow2."
)
_VHD_DAMAGED = (
    "is a damaged VHD image: it ends in the footer of a VHD that is not fixed-size, but "
    "the copy of that footer at the start of the file is missing or damaged, so QEMU "
    "cannot open it. Repair the image first, or use another one."
)

# Every VM disk that blueVM refuses by its first or last bytes: id, file,
# the message after "The disk image '<path>' "
_REFUSED_DISKS = (
    [(fmt, header, "is in %s format." % name) for fmt, header, name in _OTHER_FORMAT_HEADERS]
    + [
        (fmt, header, "is an archive or compressed file (%s), not a disk image." % name)
        for fmt, header, name in _ARCHIVE_HEADERS
    ]
    + [
        ("vhd-fixed", _FIXED_VHD, _VHD_FIXED),
        ("vhd-dynamic-footer-only", _vhd_image(3), _VHD_DAMAGED),
        ("iso", _ISO_HEADER, "is an ISO 9660 CD or DVD image, not a disk image."),
    ]
)


def _xml_backends():
    """virtinst's XML backends: etree, and libxml2 where its bindings exist"""
    backends = [ETreeAPI]
    if importlib.util.find_spec("libxml2"):
        backends.append(Libxml2API)
    return backends


@pytest.fixture(name="xml_backend", params=_xml_backends(), ids=lambda api: api.__name__)
def _xml_backend_fixture(request, monkeypatch):
    """
    xml_backend: run the test with each XML backend, as
    VIRTINST_XML_BACKEND would pick it. They handle XML namespaces, and so
    the marker, differently.
    """
    monkeypatch.setattr(xmlbuilder, "XMLAPI", request.param)
    return request.param


def _uri(driverxml, extra=""):
    """Magic test-driver URI for tests/data/testdriver/<driverxml>"""
    path = os.path.join(utils.DATADIR, "testdriver", driverxml)
    return "__virtinst_test__test://%s,predictable%s" % (path, extra)


def _topo(name, **kwargs):
    with open(os.path.join(CAPSDIR, name), encoding="utf-8") as f:
        return HostTopology.from_caps_xml(f.read(), **kwargs)


def _default_options(**kwargs):
    """profile-default.xml: plain 8c/16t plan, 24 GiB, LG 1080p, network"""
    return ProfileOptions(
        GPU_ADDRESSES, plan_memory(), plan_cpus(_topo("intel-8c16t.xml")), **kwargs
    )


def _install_options():
    """profile-install.xml: hybrid plan, 16 GiB, LG 1440p, install media"""
    hybrid = _topo("intel-hybrid-8p16e.xml", p_cpus=range(16), e_cpus=range(16, 32))
    return ProfileOptions(
        GPU_ADDRESSES,
        plan_memory(PROFILE_BALANCED),
        plan_cpus(hybrid),
        lg_width=2560,
        lg_height=1440,
        setup_display=True,
        network=False,
        disk_path=DISK_PATH,
        install_iso=WINDOWS_ISO,
        virtio_win_iso=VIRTIO_WIN_ISO,
    )


def _define(conn, xml):
    """Define ``xml`` in the test driver, undefine it, return libvirt's XML"""
    dom = conn.defineXML(xml)
    try:
        return dom.XMLDesc(0)
    finally:
        dom.undefine()


def _hostdev_addresses(guest):
    return [
        (dev.mode, dev.type, dev.managed, dev.domain, dev.bus, dev.slot, dev.function)
        for dev in guest.devices.hostdev
    ]


def _looking_glass_audio(guest):
    """(sound cards, audio backends) of ``guest``"""
    return (
        [(dev.model, dev.audio_id) for dev in guest.devices.sound],
        [(dev.id, dev.type) for dev in guest.devices.audio],
    )


def _check_target(guest, vm_gib, pins, emulator_cpuset, topology, shmem_mib):
    """The parts of docs/ARSITEKTUR.md 'Konfigurasi VM target'"""
    assert guest.type == "kvm"
    assert guest.name == DEFAULT_VM_NAME
    assert guest.os.machine == "q35"
    assert guest.os.arch == "x86_64"
    assert guest.memory == guest.currentMemory == vm_gib * 1024 * 1024
    assert guest.memoryBacking.hugepages
    assert guest.vcpus == len(pins)
    assert guest.vcpu_placement == "static"
    assert [(pin.vcpu, pin.cpuset) for pin in guest.cputune.vcpupins] == [
        (vcpu, str(cpu)) for vcpu, cpu in pins
    ]
    assert guest.cputune.emulatorpin_cpuset == emulator_cpuset

    assert guest.os.firmware == "efi"
    assert [(f.name, f.enabled) for f in guest.os.firmware_features] == [
        ("secure-boot", True),
        ("enrolled-keys", True),
    ]
    features = guest.features
    assert (features.acpi, features.apic, features.smm) == (True, True, True)
    assert (features.hyperv_relaxed, features.hyperv_vapic, features.hyperv_spinlocks) == (
        True,
        True,
        True,
    )
    assert features.hyperv_spinlocks_retries == 8191

    assert (guest.cpu.mode, guest.cpu.check) == ("host-passthrough", "none")
    cputopo = guest.cpu.topology
    assert (cputopo.sockets, cputopo.dies, cputopo.cores, cputopo.threads) == topology

    # managed='no' (O-W17): libvirt never unbinds the GPU from a host driver
    assert _hostdev_addresses(guest) == [
        ("subsystem", "pci", False, "0x0000", "0x01", "0x00", "0x0"),
        ("subsystem", "pci", False, "0x0000", "0x01", "0x00", "0x1"),
    ]
    [tpm] = guest.devices.tpm
    assert (tpm.model, tpm.type, tpm.version) == ("tpm-crb", "emulator", "2.0")
    assert [(ctrl.type, ctrl.model) for ctrl in guest.devices.controller][:3] == [
        ("usb", "qemu-xhci"),
        ("pci", "pcie-root"),
        ("pci", "pcie-root-port"),
    ]
    [graphics] = guest.devices.graphics
    assert (graphics.type, graphics.autoport) == ("spice", True)
    [channel] = guest.devices.channel
    assert (channel.type, channel.target_name) == ("spicevmc", "com.redhat.spice.0")
    assert [(dev.type, dev.bus) for dev in guest.devices.input] == [
        ("mouse", "virtio"),
        ("keyboard", "virtio"),
    ]
    [shmem] = guest.devices.shmem
    assert (shmem.name, shmem.type, shmem.size, shmem.size_unit) == (
        LOOKING_GLASS_SHMEM_NAME,
        "ivshmem-plain",
        shmem_mib,
        "M",
    )
    # Looking Glass audio: an ich9 sound card linked to the SPICE backend
    assert _looking_glass_audio(guest) == ([("ich9", "1")], [("1", "spice")])
    assert [dev.model for dev in guest.devices.memballoon] == ["none"]
    # Nothing set_defaults() would add without the skip flags
    for devtype in ("console", "serial", "redirdev", "rng"):
        assert not getattr(guest.devices, devtype)
    assert guest.osinfo.name == "win11"
    # Within the Windows 11 minimums, with the virtio-win ISO if installing
    assert not guest.warnings


def _check_marker(guest, profile_name):
    assert isinstance(guest, BlueVMGuest)
    assert is_bluevm_guest(guest)
    assert guest.bluevm.version == MARKER_VERSION == 1
    assert marker_version(guest) == MARKER_VERSION
    assert guest.bluevm.profile == profile_name


###########
# Profile #
###########


def test_bluevm_profile_default(xml_backend):
    conn = utils.URIs.open_kvm()
    guest = build_guest(conn, _default_options())
    xml = guest.get_xml()
    utils.diff_compare(xml, os.path.join(COMPAREDIR, "profile-default.xml"))

    pins = list(zip(range(14), [1, 9, 2, 10, 3, 11, 4, 12, 5, 13, 6, 14, 7, 15]))
    _check_target(guest, 24, pins, "0,8", (1, 1, 7, 2), 32)
    _check_marker(guest, "default")
    [video] = guest.devices.video
    assert video.model == "none"
    [iface] = guest.devices.interface
    assert (iface.type, iface.source, iface.model) == ("network", "default", "virtio")
    assert not guest.devices.disk
    assert not guest.get_boot_order()

    # libvirt accepts the XML and keeps the marker and the audio devices
    stored = parse_guest(conn, _define(conn, xml))
    _check_marker(stored, "default")
    assert len(stored.devices.hostdev) == 2
    assert _looking_glass_audio(stored) == ([("ich9", "1")], [("1", "spice")])
    assert xmlbuilder.XMLAPI is xml_backend


def test_bluevm_profile_install(xml_backend):
    conn = utils.URIs.open_kvm()
    guest = build_guest(conn, _install_options())
    xml = guest.get_xml()
    utils.diff_compare(xml, os.path.join(COMPAREDIR, "profile-install.xml"))

    # Hybrid plan: VM on the P-cores 0-15, host and emulator on the E-cores
    pins = [(cpu, cpu) for cpu in range(16)]
    _check_target(guest, 16, pins, "16-31", (1, 1, 8, 2), 64)
    _check_marker(guest, "balanced")
    [video] = guest.devices.video
    assert video.model == "vga"
    assert not guest.devices.interface

    disks = [
        (disk.device, disk.get_source_path(), disk.bus, disk.target, disk.read_only)
        for disk in guest.devices.disk
    ]
    assert disks == [
        ("disk", DISK_PATH, "virtio", "vda", False),
        ("cdrom", WINDOWS_ISO, "sata", "sda", True),
        ("cdrom", VIRTIO_WIN_ISO, "sata", "sdb", True),
    ]
    # Boot from the disk first, then the Windows ISO
    assert [disk.boot.order for disk in guest.devices.disk] == [1, 2, None]
    assert not guest.os.bootorder

    stored = parse_guest(conn, _define(conn, xml))
    _check_marker(stored, "balanced")
    assert xmlbuilder.XMLAPI is xml_backend


def test_bluevm_profile_reparse():
    # A parsed BlueVMGuest writes the profile XML back unchanged
    conn = utils.URIs.open_kvm()
    for options in (_default_options(), _install_options()):
        xml = build_guest(conn, options).get_xml()
        guest = parse_guest(conn, xml)
        assert guest.get_xml() == xml
        assert not guest.warnings


def test_bluevm_profile_options():
    conn = utils.URIs.open_kvm()
    # Addresses as text, unsorted and repeated: one hostdev each, sorted
    options = _default_options(
        name="gaming",
        looking_glass=False,
        lg_width=0,
        network=False,
        disk_path=DISK_PATH,
    )
    options.gpu_addresses = ["01:00.1", "0000:01:00.0", PCIAddress(0, 1, 0, 1)]
    guest = build_guest(conn, options)
    assert guest.name == "gaming"
    assert [(dev.function, dev.managed) for dev in guest.devices.hostdev] == [
        ("0x0", False),
        ("0x1", False),
    ]
    # No Looking Glass: no shared memory and no sound card, and the
    # resolution is not checked
    assert not guest.devices.shmem
    assert _looking_glass_audio(guest) == ([], [])
    assert not guest.devices.interface
    # A disk without cdrom gets no boot order
    assert [disk.target for disk in guest.devices.disk] == ["vda"]
    assert not guest.get_boot_order()
    assert is_bluevm_guest(guest)

    # The hugepage size is a host setting: the XML only asks for hugepages
    options = _default_options()
    options.memory = plan_memory(hugepage_kib=HUGEPAGE_1G_KIB)
    guest = build_guest(conn, options)
    assert guest.memoryBacking.hugepages
    assert not guest.memoryBacking.pages
    assert guest.memory == 24 * 1024 * 1024

    # Any cdrom gets the boot entry after the disk, here the virtio-win ISO.
    # A file:// prefix from a file manager is dropped, as upstream does.
    options = _default_options(virtio_win_iso="file://" + VIRTIO_WIN_ISO)
    guest = build_guest(conn, options)
    assert [
        (disk.device, disk.target, disk.boot.order, disk.get_source_path())
        for disk in guest.devices.disk
    ] == [("cdrom", "sda", 1, VIRTIO_WIN_ISO)]


def test_bluevm_profile_from_detect():
    # Detection, planning and the profile together on the GPU fixture
    conn = utils.URIs.openconn(_uri("bluevm-gpu.xml", _KVM_OPTS))
    gpus = [gpu for gpu in find_gpus(conn) if gpu.kind == GPU_NVIDIA]
    assert [(str(gpu.address), gpu.iommu_status) for gpu in gpus] == [
        ("0000:01:00.0", IOMMU_READY),
        ("0000:04:00.0", "problem"),
    ]
    gpu = gpus[0]
    cpu = plan_cpus(HostTopology.from_conn(conn))
    guest = build_guest(conn, ProfileOptions(gpu.passthrough_addresses, plan_memory(), cpu))
    assert _hostdev_addresses(guest) == [
        ("subsystem", "pci", False, "0x0000", "0x01", "0x00", "0x0"),
        ("subsystem", "pci", False, "0x0000", "0x01", "0x00", "0x1"),
    ]
    # kvm-x86_64.xml caps: 4 cores x 2 threads, the host keeps core 0
    assert guest.cputune.emulatorpin_cpuset == "0,4"
    assert guest.vcpus == 6
    _define(conn, guest.get_xml())


def test_bluevm_profile_no_domcaps():
    # Without domain capabilities upstream adds no Hyper-V defaults; the
    # enlightenments of the ARSITEKTUR target are there anyway
    conn = utils.URIs.openconn(utils.URIs.kvm_x86_nodomcaps)
    guest = build_guest(conn, _default_options())
    xml = guest.get_xml()
    hyperv = ET.fromstring(xml).find("./features/hyperv")
    assert [(child.tag, child.attrib) for child in hyperv] == [
        ("relaxed", {"state": "on"}),
        ("vapic", {"state": "on"}),
        ("spinlocks", {"state": "on", "retries": "8191"}),
    ]
    assert guest.os.firmware == "efi"
    assert [dev.model for dev in guest.devices.tpm] == ["tpm-crb"]
    # Without domcaps SPICE support is assumed, as upstream does
    assert [dev.type for dev in guest.devices.graphics] == ["spice"]
    _define(conn, xml)


def test_bluevm_profile_looking_glass_audio():
    # Looking Glass B7 libvirt documentation: an Intel HDA sound card whose
    # audio goes to SPICE, where the Looking Glass client plays it
    conn = utils.URIs.open_kvm()
    devices = ET.fromstring(build_guest(conn, _default_options()).get_xml()).find("./devices")
    [sound] = devices.findall("sound")
    assert sound.attrib == {"model": "ich9"}
    assert [(child.tag, child.attrib) for child in sound] == [("audio", {"id": "1"})]
    [audio] = devices.findall("audio")
    assert audio.attrib == {"id": "1", "type": "spice"}

    # Without Looking Glass the VM has no emulated sound card
    xml = build_guest(conn, _default_options(looking_glass=False)).get_xml()
    devices = ET.fromstring(xml).find("./devices")
    assert devices.find("sound") is None
    assert devices.find("audio") is None


def _hostdev_elements(xml):
    """(attributes, source address) of every <hostdev> of domain ``xml``"""
    return [
        (hostdev.attrib, hostdev.find("./source/address").attrib)
        for hostdev in ET.fromstring(xml).findall("./devices/hostdev")
    ]


def test_bluevm_profile_hostdev_unmanaged(xml_backend):
    """
    O-W17 (wizard design W-D18, slice W0): every GPU function, the audio
    function too, is a hostdev with managed='no' in every build, also on
    a remote connection and for a card with four functions in another PCI
    domain, on another bus and in another slot, and libvirt stores it so,
    also across a start and a stop. libvirt then never unbinds the card
    from a host driver when the VM starts. The test driver starts such a
    VM whatever driver holds the card, so libvirt's refusal of a card that
    is not on vfio-pci is a hardware check.
    """
    conn = utils.URIs.open_kvm()
    remote = utils.URIs.openconn(utils.URIs.kvm_x86_remote)
    # Addresses as text, unsorted, without Looking Glass or a network
    gaming = _default_options(name="gaming", looking_glass=False, network=False)
    gaming.gpu_addresses = ["01:00.1", "0000:01:00.0"]
    # A card with four functions (an NVIDIA card with USB-C also has an
    # xHCI and a UCSI function) in another PCI domain, on another bus and
    # in another slot, unsorted: every function is unmanaged, not only the
    # first two
    four = _default_options(name="four-functions")
    four.gpu_addresses = ["0001:2b:05.3", "0001:2b:05.0", "0001:2b:05.2", "0001:2b:05.1"]
    unmanaged = {"mode": "subsystem", "type": "pci", "managed": "no"}
    expected = [
        (unmanaged, {"domain": "0x0000", "bus": "0x01", "slot": "0x00", "function": function})
        for function in ("0x0", "0x1")
    ]
    expected_four = [
        (unmanaged, {"domain": "0x0001", "bus": "0x2b", "slot": "0x05", "function": function})
        for function in ("0x0", "0x1", "0x2", "0x3")
    ]
    builds = (
        (conn, _default_options(), expected),
        (conn, _install_options(), expected),
        (conn, gaming, expected),
        (remote, _default_options(), expected),
        (conn, four, expected_four),
        (remote, four, expected_four),
    )
    for build_conn, options, hostdevs in builds:
        guest = build_guest(build_conn, options)
        assert [dev.managed for dev in guest.devices.hostdev] == [False] * len(hostdevs)
        xml = guest.get_xml()
        assert _hostdev_elements(xml) == hostdevs
        stored = _define(build_conn, xml)
        assert _hostdev_elements(stored) == hostdevs
        stored_guest = parse_guest(conn, stored)
        assert [dev.managed for dev in stored_guest.devices.hostdev] == [False] * len(hostdevs)

    # libvirt keeps managed='no' in the live XML and after the VM stops
    for options, hostdevs in ((_default_options(), expected), (four, expected_four)):
        dom = conn.defineXML(build_guest(conn, options).get_xml())
        try:
            dom.create()
            assert _hostdev_elements(dom.XMLDesc(0)) == hostdevs
            dom.destroy()
            assert _hostdev_elements(dom.XMLDesc(0)) == hostdevs
        finally:
            if dom.isActive():
                dom.destroy()
            dom.undefine()
    assert xmlbuilder.XMLAPI is xml_backend


##########
# Marker #
##########


def test_bluevm_profile_marker(xml_backend):
    conn = utils.URIs.open_kvm()
    xml = build_guest(conn, _default_options()).get_xml()

    # The marker sits in <metadata> after the libosinfo entry, in our
    # namespace
    metadata = ET.fromstring(xml).find("./metadata")
    assert [child.tag for child in metadata] == [
        "{http://libosinfo.org/xmlns/libvirt/domain/1.0}libosinfo",
        "{%s}vm" % BLUEVM_XMLNS,
    ]
    assert BLUEVM_XMLNS == "urn:bluevm:libvirt:domain:1.0"
    assert metadata[1].attrib == {"version": "1", "profile": "default"}
    # The marker value for a VM whose memory is not its preset's size
    assert MARKER_PROFILE_CUSTOM == "custom"

    # Round trip through parse_guest(), and a plain upstream Guest
    guest = parse_guest(conn, xml)
    # The fixture switched the XML backend
    assert isinstance(guest._xmlstate.xmlapi, xml_backend)  # pylint: disable=protected-access
    _check_marker(guest, "default")
    assert is_bluevm_guest(Guest(conn, parsexml=xml))
    assert marker_version(Guest(conn, parsexml=xml)) == MARKER_VERSION

    # The marker is found by namespace, whatever the prefix
    other_prefix = xml.replace("<bluevm:vm xmlns:bluevm=", "<b:vm xmlns:b=")
    assert "<b:vm xmlns:b=" in other_prefix
    assert parse_guest(conn, other_prefix).bluevm.version == 1

    # Changing the marker of a parsed guest
    guest.bluevm.version = 2
    guest.bluevm.profile = PROFILE_BALANCED
    guest = parse_guest(conn, guest.get_xml())
    assert (guest.bluevm.version, guest.bluevm.profile) == (2, "balanced")
    assert marker_version(guest) == 2


def test_bluevm_profile_marker_absent(xml_backend):
    conn = utils.URIs.open_kvm()
    # Domains without the marker: upstream test domains and a plain build
    plain_xml = conn.lookupByName("test-many-devices").XMLDesc(0)
    guest = parse_guest(conn, plain_xml)
    assert isinstance(guest._xmlstate.xmlapi, xml_backend)  # pylint: disable=protected-access
    assert not is_bluevm_guest(guest)
    assert guest.bluevm.version is None
    assert guest.bluevm.profile is None
    assert marker_version(guest) is None
    assert not is_bluevm_guest(Guest(conn, parsexml=plain_xml))
    assert marker_version(Guest(conn, parsexml=plain_xml)) is None
    assert not is_bluevm_guest(BlueVMGuest(conn))

    # Other metadata or another namespace is not a marker
    nometa = "<domain type='kvm'><name>x</name>%s</domain>"
    for metadata in (
        "",
        "<metadata><app1:vm xmlns:app1='http://app1.org/app1/' version='1'/></metadata>",
        "<metadata><bluevm:vm xmlns:bluevm='urn:example:other' version='1'/></metadata>",
    ):
        assert not is_bluevm_guest(parse_guest(conn, nometa % metadata))

    # A marker without a version still marks the VM
    marker = "<metadata><bluevm:vm xmlns:bluevm='%s' profile='default'/></metadata>"
    guest = parse_guest(conn, nometa % (marker % BLUEVM_XMLNS))
    assert is_bluevm_guest(guest)
    assert guest.bluevm.version is None
    assert marker_version(guest) is None

    # Adding the marker to a parsed domain without <metadata>
    guest = parse_guest(conn, nometa % "")
    guest.bluevm.version = MARKER_VERSION
    guest.bluevm.profile = "default"
    guest = parse_guest(conn, guest.get_xml())
    _check_marker(guest, "default")


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1", 1),
        ("2", 2),
        # Upstream's is_int accepts hex and surrounding blanks
        ("0x2", 2),
        (" 3 ", 3),
        # XMLProperty returns these as the raw text
        ("x1", None),
        ("1.0", None),
        ("", None),
        # Versions start at 1
        ("0", None),
        ("-1", None),
    ],
)
def test_bluevm_profile_marker_version(version, expected):
    conn = utils.URIs.open_kvm()
    xml = (
        "<domain type='kvm'><name>x</name><metadata>"
        "<bluevm:vm xmlns:bluevm='%s' version='%s'/></metadata></domain>"
    ) % (BLUEVM_XMLNS, version)
    guest = parse_guest(conn, xml)
    assert is_bluevm_guest(guest)
    assert marker_version(guest) == expected
    assert marker_version(Guest(conn, parsexml=xml)) == expected


@pytest.mark.parametrize(
    ("memory", "profile_name"),
    [
        ({}, "default"),
        ({"profile": PROFILE_BALANCED}, "balanced"),
        ({"vm_gib": 24}, "default"),
        ({"profile": PROFILE_BALANCED, "vm_gib": 16}, "balanced"),
        # vm_gib changed the preset's size
        ({"vm_gib": 20}, MARKER_PROFILE_CUSTOM),
        ({"vm_gib": 16}, MARKER_PROFILE_CUSTOM),
        ({"profile": PROFILE_BALANCED, "vm_gib": 30}, MARKER_PROFILE_CUSTOM),
    ],
)
def test_bluevm_profile_marker_profile(memory, profile_name):
    conn = utils.URIs.open_kvm()
    options = _default_options()
    options.memory = plan_memory(**memory)
    guest = build_guest(conn, options)
    assert guest.memory == options.memory.vm_kib
    assert guest.bluevm.profile == profile_name
    assert parse_guest(conn, guest.get_xml()).bluevm.profile == profile_name


#################
# Shared memory #
#################


@pytest.mark.parametrize(
    ("width", "height", "mib"),
    [
        (1920, 1080, 32),
        (2560, 1440, 64),
        (3840, 2160, 128),
        (1, 1, 16),
        # Exactly 22 MiB of frames + 10 MiB fits 32 MiB; one more pixel row does not
        (1024, 2816, 32),
        (1024, 2817, 64),
        (7680, 4320, 512),
    ],
)
def test_bluevm_profile_shmem_size(width, height, mib):
    assert looking_glass_shmem_mib(width, height) == mib


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (0, 1080),
        (1920, 0),
        (-1920, 1080),
        (1920.0, 1080),
        ("1920", 1080),
        (True, 1080),
        (1920, None),
    ],
)
def test_bluevm_profile_shmem_size_invalid(width, height):
    with pytest.raises(ValueError, match="Invalid Looking Glass resolution"):
        looking_glass_shmem_mib(width, height)


###########
# Storage #
###########


def _pool_states(conn):
    """Name -> (active, autostart, persistent) of every storage pool"""
    return {
        pool.name(): (pool.isActive(), pool.autostart(), pool.isPersistent())
        for pool in conn.listAllStoragePools()
    }


def _host_state(conn, root):
    """Storage pools, domain names, and the files under ``root``"""
    files = sorted(
        (str(path.relative_to(root)), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
    )
    return _pool_states(conn), sorted(dom.name() for dom in conn.listAllDomains()), files


def test_bluevm_profile_storage_no_side_effects(tmp_path):
    """
    Building the XML changes nothing on the host: a path outside the
    storage pools stays a plain path, and no pool is created or started,
    also when the build fails.
    """
    # A new libvirt connection: the test driver keeps pools per connection
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    windows_iso = downloads / "Win11.iso"
    windows_iso.write_bytes(bytes(4096))
    # Upstream's test suite fails any pool install for this directory
    failing = tmp_path / "virtinst-testsuite-fail-pool-install"
    failing.mkdir()
    virtio_iso = failing / "virtio-win.iso"
    virtio_iso.write_bytes(bytes(4096))
    # A defined but inactive pool holds the disk image: set_source_path()
    # would start it
    inactive = tmp_path / "inactive-pool"
    inactive.mkdir()
    image = inactive / "win11.qcow2"
    image.write_bytes(_QCOW2_HEADER)
    pool = conn.storagePoolDefineXML(
        "<pool type='dir'><name>bluevm-inactive</name>"
        "<target><path>%s</path></target></pool>" % inactive,
        0,
    )
    try:
        before = _host_state(conn, tmp_path)
        assert before[0]["bluevm-inactive"] == (0, 0, 1)

        options = _default_options(
            disk_path=str(image), install_iso=str(windows_iso), virtio_win_iso=str(virtio_iso)
        )
        guest = build_guest(conn, options)
        disks = [
            (disk.type, disk.device, disk.get_source_path(), disk.driver_type)
            for disk in guest.devices.disk
        ]
        assert disks == [
            ("file", "disk", str(image), "qcow2"),
            ("file", "cdrom", str(windows_iso), "raw"),
            ("file", "cdrom", str(virtio_iso), "raw"),
        ]
        assert not guest.warnings
        stored = parse_guest(conn, _define(conn, guest.get_xml()))
        assert [disk.get_source_path() for disk in stored.devices.disk] == [
            str(image),
            str(windows_iso),
            str(virtio_iso),
        ]

        # Missing paths outside every pool: a typo in the file name or in
        # the directory
        roles = {
            "disk_path": "disk image",
            "install_iso": "Windows ISO",
            "virtio_win_iso": "virtio-win ISO",
        }
        for key, role in roles.items():
            for missing in (downloads / "Win11_typo.iso", tmp_path / "NoSuchDir" / "x.img"):
                msg = "The %s '%s' was not found." % (role, missing)
                with pytest.raises(ValueError, match=re.escape(msg)):
                    build_guest(conn, _default_options(**{key: str(missing)}))

        after = _host_state(conn, tmp_path)
        assert len(after[0]) == len(before[0])
        assert after == before
    finally:
        pool.undefine()


def test_bluevm_profile_storage_unreadable(tmp_path, monkeypatch):
    """
    A VM disk whose format blueVM cannot read is refused, and so is a VM
    disk that is not a regular file or a block device. An ISO whose
    format cannot be read gets none (libvirt then uses raw): a cdrom is
    read-only. Only regular files are read: opening a FIFO blocks.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.qcow2"
    image.write_bytes(_QCOW2_HEADER)
    windows_iso = tmp_path / "Win11.iso"
    windows_iso.write_bytes(_QCOW2_HEADER)
    fifo = tmp_path / "virtio-win.iso"
    os.mkfifo(fifo)

    opened = []

    def _no_permission(path, *_args, **_kwargs):
        opened.append(str(path))
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("virtinst.bluevm.profile.open", _no_permission, raising=False)
    options = _default_options(install_iso=str(windows_iso), virtio_win_iso=str(fifo))
    guest = build_guest(conn, options)
    assert opened == [str(windows_iso)]
    assert [(disk.get_source_path(), disk.driver_type) for disk in guest.devices.disk] == [
        (str(windows_iso), None),
        (str(fifo), None),
    ]

    opened.clear()
    msg = (
        "blueVM could not read the disk image '%s' to detect its format: Permission denied. "
        "Make the image readable for your user, or use a volume of a libvirt storage pool"
    ) % image
    with pytest.raises(ValueError, match=re.escape(msg)):
        build_guest(conn, _default_options(disk_path=str(image)))
    assert opened == [str(image)]

    opened.clear()
    for path in (fifo, tmp_path):
        msg = "The disk image '%s' is not a regular file or a block device." % path
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=str(path)))
    assert not opened


@pytest.mark.parametrize(
    ("header", "driver_type"),
    [pytest.param(header, driver_type, id=name) for name, header, driver_type in _DISK_HEADERS],
)
def test_bluevm_profile_disk_format(tmp_path, header, driver_type):
    """
    The format of a VM disk outside the pools comes from its first bytes:
    qcow2, or raw when no other format of libvirt's or QEMU's probes
    matches. An ISO outside the pools gets the same driver type.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.img"
    image.write_bytes(header)
    guest = build_guest(conn, _default_options(disk_path=str(image)))
    [disk] = guest.devices.disk
    assert (disk.type, disk.device, disk.driver_type) == ("file", "disk", driver_type)
    stored = parse_guest(conn, _define(conn, guest.get_xml()))
    assert [disk.driver_type for disk in stored.devices.disk] == [driver_type]

    guest = build_guest(conn, _default_options(install_iso=str(image)))
    assert [(disk.device, disk.driver_type) for disk in guest.devices.disk] == [
        ("cdrom", driver_type)
    ]


@pytest.mark.parametrize(
    ("header", "message"),
    [pytest.param(header, message, id=name) for name, header, message in _QCOW2_REFUSED_HEADERS],
)
def test_bluevm_profile_qcow2_refused(tmp_path, header, message):
    """
    blueVM sets up no disk secrets and uses standalone images only: an
    encrypted qcow2 image, or one that names a backing file or an external
    data file, is refused for every role. A file named inside an image
    decides which host file QEMU opens, and libvirt grants QEMU access to
    the backing chain it finds there.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.qcow2"
    image.write_bytes(header)
    msg = "The qcow2 image '%s' %s" % (image, message)
    for key in ("disk_path", "install_iso", "virtio_win_iso"):
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(**{key: str(image)}))


@pytest.mark.parametrize(
    ("header", "version"),
    [pytest.param(header, version, id=name) for name, header, version in _QCOW2_OTHER_VERSIONS],
)
def test_bluevm_profile_qcow2_version(tmp_path, header, version):
    """
    QEMU opens qcow2 versions 2 and 3 only. When the VM starts, libvirt
    parses a qcow2 disk without checking the version: it resolves the
    backing file named in a header of any version, and the data file of
    every version except 2, before QEMU refuses the image. So a qcow2
    image outside the pools of another version is refused for every role
    before any other check, with the version named. A file too short to
    hold the whole version field counts as version 0. Versions 2 and 3
    are accepted (test_bluevm_profile_disk_format).
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.qcow2"
    image.write_bytes(header)
    msg = (
        "The qcow2 image '%s' has a header of qcow2 version %d. QEMU opens qcow2 versions 2 "
        "and 3 only, so the VM could not start with it. Check where the image comes from, or "
        "use another image."
    ) % (image, version)
    for key in _ROLES:
        with pytest.raises(ValueError) as error:
            build_guest(conn, _default_options(**{key: str(image)}))
        assert str(error.value) == msg


@pytest.mark.parametrize(
    ("header", "name"),
    [pytest.param(header, name, id=fmt) for fmt, header, name in _OTHER_FORMAT_HEADERS],
)
def test_bluevm_profile_disk_format_other(tmp_path, header, name):
    """
    A VM disk outside the pools in another format is refused: attached as
    raw, the guest would see the bytes of the image file, and Windows
    Setup could overwrite them. As a read-only ISO the file stays raw.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.img"
    image.write_bytes(header)
    msg = "The disk image '%s' is in %s format. The VM disk must be a qcow2 or raw image" % (
        image,
        name,
    )
    with pytest.raises(ValueError, match=re.escape(msg)) as error:
        build_guest(conn, _default_options(disk_path=str(image)))
    assert "qemu-img convert -O qcow2" in str(error.value)

    guest = build_guest(conn, _default_options(install_iso=str(image)))
    assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]


def test_bluevm_profile_disk_iso(tmp_path):
    """
    An ISO image, outside or inside a pool, is no VM disk: Windows cannot
    be installed on it, and Setup could overwrite it
    """
    conn = utils.URIs.open_kvm()
    iso = tmp_path / "Win11.iso"
    iso.write_bytes(_ISO_HEADER)
    for path in (str(iso), WINDOWS_ISO):
        msg = "The disk image '%s' is an ISO 9660 CD or DVD image, not a disk image." % path
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

    guest = build_guest(conn, _default_options(install_iso=str(iso), virtio_win_iso=WINDOWS_ISO))
    assert [disk.driver_type for disk in guest.devices.disk] == ["raw", "raw"]


@pytest.mark.parametrize(
    ("header", "name"),
    [pytest.param(header, name, id=fmt) for fmt, header, name in _ARCHIVE_HEADERS],
)
def test_bluevm_profile_disk_archive(tmp_path, header, name):
    """
    An archive or a compressed file, such as an OVA or a downloaded
    Windows evaluation VM, is no VM disk. libvirt's and QEMU's probes
    would take it for raw, and Windows Setup could overwrite it.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "WinDevEval.img"
    image.write_bytes(header)
    msg = (
        "The disk image '%s' is an archive or compressed file (%s), not a disk image. "
        "Extract the disk image from it first."
    ) % (image, name)
    with pytest.raises(ValueError, match=re.escape(msg)):
        build_guest(conn, _default_options(disk_path=str(image)))

    guest = build_guest(conn, _default_options(install_iso=str(image)))
    assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]


@pytest.mark.parametrize(
    ("disk_type", "message"),
    [
        (2, _VHD_FIXED),
        # QEMU's vpc_open() opens a VHD whose only footer is at the end
        # when the footer's disk type is VHD_FIXED (2), else it refuses
        # the image: a dynamic (3) or differencing (4) VHD needs the copy
        # of its footer at the start, so no qemu-img hint would help
        (3, _VHD_DAMAGED),
        (4, _VHD_DAMAGED),
        (0, _VHD_DAMAGED),
        # The deprecated type next to VHD_FIXED
        (1, _VHD_DAMAGED),
        # The disk type is a 32 bit field
        (0x01000002, _VHD_DAMAGED),
    ],
    ids=["fixed", "dynamic", "differencing", "none", "reserved-1", "type-0x01000002"],
)
def test_bluevm_profile_disk_vhd_footer(tmp_path, disk_type, message):
    """
    A fixed VHD is raw data with the VHD footer only in its last 512
    bytes, which QEMU's vpc driver reads. Attached as raw, the guest
    would see the footer as its last sector, where Windows writes the
    backup GPT header. Any VHD footer at the end is refused; only a fixed
    VHD gets the conversion hint.
    """
    conn = utils.URIs.open_kvm()
    image = tmp_path / "win11.vhd"
    image.write_bytes(_vhd_image(disk_type))
    msg = "The disk image '%s' %s" % (image, message)
    with pytest.raises(ValueError, match=re.escape(msg)) as error:
        build_guest(conn, _default_options(disk_path=str(image)))
    assert ("qemu-img" in str(error.value)) == (disk_type == 2)

    guest = build_guest(conn, _default_options(install_iso=str(image)))
    assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]


def test_bluevm_profile_storage_directory(tmp_path):
    """
    A directory is no VM disk or ISO, inside or outside the pools, also
    behind a symlink: as a cdrom libvirt would refuse it when the VM
    starts. libvirt reports a directory of a dir pool as a volume of
    format dir, on a remote connection too.
    """
    conn = utils.URIs.open_kvm()
    remote = utils.URIs.openconn(utils.URIs.kvm_x86_remote)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    link = tmp_path / "Downloads-link"
    link.symlink_to(downloads)
    roles = {
        "disk_path": "The disk image '%s' is not a regular file or a block device.",
        "install_iso": "The Windows ISO '%s' is a directory, not an ISO image file.",
        "virtio_win_iso": "The virtio-win ISO '%s' is a directory, not an ISO image file.",
    }
    for key, msg in roles.items():
        for path in (str(downloads), str(link)):
            with pytest.raises(ValueError, match=re.escape(msg % path)):
                build_guest(conn, _default_options(**{key: path}))
        for connection in (conn, remote):
            with pytest.raises(ValueError, match=re.escape(msg % DIR_VOLUME)):
                build_guest(connection, _default_options(**{key: DIR_VOLUME}))
        # A file:// prefix from a file manager is dropped first
        with pytest.raises(ValueError, match=re.escape(msg % downloads)):
            build_guest(conn, _default_options(**{key: "file://%s" % downloads}))


def test_bluevm_profile_disk_block_device(tmp_path, monkeypatch):
    """
    A block device as the VM disk is raw without being read, as
    virt-install and libvirt do: reading a disk device usually needs
    root. A regular file stands in for the device, so nothing in /dev is
    touched.
    """
    conn = utils.URIs.open_kvm()
    device = tmp_path / "nvme1n1"
    device.write_bytes(_QCOW2_HEADER)
    # Every regular file is a block device for this test
    monkeypatch.setattr(stat, "S_ISBLK", stat.S_ISREG)
    opened = []
    monkeypatch.setattr(
        "virtinst.bluevm.profile.open",
        lambda path, *_args, **_kwargs: opened.append(path),
        raising=False,
    )
    guest = build_guest(conn, _default_options(disk_path=str(device)))
    [disk] = guest.devices.disk
    assert (disk.type, disk.get_source_path(), disk.driver_type) == ("block", str(device), "raw")
    assert not opened
    _define(conn, guest.get_xml())


def test_bluevm_profile_storage_url():
    # An ISO URL that is not a volume becomes a network source without a
    # check, as upstream does
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    before = _pool_states(conn)
    url = "https://example.com/isos/virtio-win.iso"
    guest = build_guest(conn, _default_options(virtio_win_iso=url))
    [disk] = guest.devices.disk
    source = disk.source
    assert (disk.type, disk.device, disk.get_source_path()) == ("network", "cdrom", url)
    assert (source.protocol, source.hosts[0].name, source.name) == (
        "https",
        "example.com",
        "isos/virtio-win.iso",
    )
    # No format: libvirt uses raw, right for a read-only ISO
    assert disk.driver_type is None
    assert _pool_states(conn) == before
    _define(conn, guest.get_xml())

    # blueVM cannot read the format of a VM disk behind such a URL
    url = "https://example.com/images/win11.qcow2"
    msg = (
        "blueVM cannot read the network disk image '%s' to detect its format. "
        "Use a volume of a libvirt storage pool"
    ) % url
    with pytest.raises(ValueError, match=re.escape(msg)):
        build_guest(conn, _default_options(disk_path=url))
    assert _pool_states(conn) == before


@pytest.mark.parametrize("path", [RBD_VOLUME, RBD_URL])
def test_bluevm_profile_storage_rbd(path):
    """
    An rbd volume, by its volume path or its URL, becomes a network disk
    with the pool's monitors and auth. On a local connection too: the
    volume path "pool/image" is not relative to the current directory.
    """
    local = utils.URIs.open_kvm()
    remote = utils.URIs.openconn(utils.URIs.kvm_x86_remote)
    for conn in (local, remote):
        guest = build_guest(conn, _default_options(disk_path=path))
        [disk] = guest.devices.disk
        assert (disk.type, disk.device, disk.driver_type) == ("network", "disk", "raw")
        assert (disk.source.protocol, disk.source.name) == ("rbd", RBD_VOLUME)
        assert [(host.name, host.port) for host in disk.source.hosts] == [
            ("ceph-mon-%d.example.com" % index, 6789) for index in (1, 2, 3)
        ]
        assert (disk.auth_username, disk.auth_secret_type) == ("admin", "ceph")
        _define(conn, guest.get_xml())


@pytest.mark.parametrize(
    ("path", "disk_type", "driver_type"),
    [
        # dir pool volumes: the format libvirt probed, also another one
        (DISK_PATH, "file", "qcow2"),
        ("/pool-dir/backingl3.img", "file", "raw"),
        ("/pool-dir/bochs-vol", "file", "bochs"),
        # libvirt's gluster backend probes its volumes; upstream would
        # attach the qcow2 one as raw
        (GLUSTER_QCOW2_URL, "network", "qcow2"),
        (GLUSTER_RAW_URL, "network", "raw"),
        # A LUN whose format libvirt does not report is raw, as upstream
        (ISCSI_DIRECT_VOLUME, "network", "raw"),
    ],
)
def test_bluevm_profile_storage_volume_format(path, disk_type, driver_type):
    # A storage volume keeps the format libvirt reports. The file of the
    # raw pool-dir volume does not exist, so blueVM cannot check it.
    conn = utils.URIs.open_kvm()
    guest = build_guest(conn, _default_options(disk_path=path))
    [disk] = guest.devices.disk
    assert (disk.type, disk.device, disk.driver_type) == (disk_type, "disk", driver_type)
    assert disk.get_vol_object()
    _define(conn, guest.get_xml())


class _EditedVolume:
    """A libvirt storage volume whose XMLDesc() passes through ``edit``"""

    def __init__(self, vol, edit):
        self._vol = vol
        self._edit = edit

    def XMLDesc(self, flags=0):
        return self._edit(self._vol.XMLDesc(flags))

    def __getattr__(self, name):
        return getattr(self._vol, name)


def _edit_volume_xml(monkeypatch, conn, edit):
    """
    Let the volumes that ``conn`` looks up by path report the XML
    edit(xml), for XML that the test driver does not keep
    """
    lookup = conn.storageVolLookupByPath
    monkeypatch.setattr(
        conn, "storageVolLookupByPath", lambda path: _EditedVolume(lookup(path), edit)
    )


def _with_format(fmt, xml):
    """Volume ``xml`` with the format ``fmt``, or without one for None"""
    xml = re.sub(r"<format type=['\"][^'\"]*['\"]/>", "", xml)
    if fmt is None:
        return xml
    return xml.replace("</target>", "<format type='%s'/></target>" % fmt, 1)


def _dir_pool(conn, path, name=None):
    """
    Start a dir pool of the test driver for the new directory ``path``,
    named ``name`` or bluevm-<directory name>
    """
    path.mkdir()
    return conn.storagePoolCreateXML(
        "<pool type='dir'><name>%s</name><target><path>%s</path></target></pool>"
        % (name or "bluevm-" + path.name, path),
        0,
    )


def _pool_target(pool):
    """The target directory of the dir pool ``pool``"""
    return ET.fromstring(pool.XMLDesc(0)).findtext("./target/path")


def _add_volume(pool, name, target="<format type='raw'/>", extra=""):
    """
    Add the volume ``name`` to the dir pool ``pool``, with ``target``, the
    elements of its <target>, and ``extra``, the elements after it, and
    return its path. The test driver does not probe the file, so the
    volume has the format of ``target`` whatever the data: libvirt's probe
    reports most formats as raw anyway.
    """
    vol = pool.createXML(
        "<volume><name>%s</name><capacity>1048576</capacity><target>%s</target>%s</volume>"
        % (name, target, extra),
        0,
    )
    return vol.path()


def _pool_volume(pool, name, data, target="<format type='raw'/>", extra=""):
    """Write ``data`` into the file ``name`` of ``pool`` and add its volume"""
    with open(os.path.join(_pool_target(pool), name), "wb") as image:
        image.write(data)
    return _add_volume(pool, name, target, extra)


def _default_refresh_command(pool_name):
    """
    The refresh command for the pool ``pool_name`` of utils.URIs.kvm_x86,
    for a name that the shell needs no quotes for
    """
    return "virsh -c qemu:///system pool-refresh --pool=" + pool_name


def _raw_qcow2_message(path, pool_name, command=None):
    """
    The refusal of a volume that libvirt reports as raw with a qcow2
    header. ``command`` is the refresh command, for a pool name or a
    connection URI that the shell needs quoted.
    """
    return (
        "libvirt reports the storage volume '%(path)s' as a raw image, but the file has a "
        "qcow2 header. Check where the image comes from: the guest of a raw disk can write "
        "such a header. If it is a qcow2 image, refresh the storage pool '%(pool)s' and try "
        "again, with the refresh button in the Storage tab of the connection details in "
        "virt-manager or with this command: %(command)s"
    ) % {
        "path": path,
        "pool": pool_name,
        "command": command or _default_refresh_command(pool_name),
    }


def _qcow2_volume_message(path, pool_name, command=None):
    """
    The refusal of a volume that libvirt reports as qcow2 whose file has
    no header of qcow2 version 2 or 3. ``command`` as for
    _raw_qcow2_message().
    """
    return (
        "libvirt reports the storage volume '%(path)s' as a qcow2 image, but the file has "
        "no header of qcow2 version 2 or 3. Check where the image comes from: the guest of "
        "a raw disk can overwrite a qcow2 header. Refresh the storage pool '%(pool)s' and "
        "try again, or use another image. To refresh the pool, use the refresh button in "
        "the Storage tab of the connection details in virt-manager or this command: "
        "%(command)s"
    ) % {
        "path": path,
        "pool": pool_name,
        "command": command or _default_refresh_command(pool_name),
    }


@pytest.mark.parametrize(
    "header",
    [pytest.param(header, id=name) for name, header, fmt in _DISK_HEADERS if fmt == "raw"],
)
def test_bluevm_profile_storage_volume_header(tmp_path, header):
    """
    libvirt's probe reports VHDX, a VMDK descriptor, LUKS and most other
    formats as raw. So a file volume of format raw gets the checks of a VM
    disk outside the pools when blueVM can read its file: raw data stays
    raw.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.img", header)
        guest = build_guest(conn, _default_options(disk_path=path))
        [disk] = guest.devices.disk
        assert (disk.type, disk.get_source_path(), disk.driver_type) == ("file", path, "raw")
        assert disk.get_vol_object()
        _define(conn, guest.get_xml())
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(header, id=name)
        for name, header, _result in _QCOW2_DISK_HEADERS + _QCOW2_REFUSED_HEADERS
    ]
    # libvirt's probe reads the version of a file of just 8 bytes too
    + [pytest.param(b"QFI\xfb" + _be32(3), id="qcow2-v3-8-bytes")],
)
def test_bluevm_profile_storage_volume_qcow2_header(tmp_path, header):
    """
    libvirt's probe knows qcow2, so a local file volume that libvirt
    reports as raw, but whose file has a qcow2 header, got that header
    after the last refresh of the pool: a qcow2 image replaced the file,
    or the guest of a raw disk wrote it. Whatever the header holds, it must
    not decide the format of the VM disk or a backing file, so the volume
    is refused until the user refreshes the pool, after which libvirt
    reports qcow2 and blueVM checks the header of the qcow2 volume. As a
    read-only ISO it stays raw.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.img", header)
        msg = _raw_qcow2_message(path, "bluevm-images")
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

        guest = build_guest(conn, _default_options(install_iso=path))
        assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    ("header", "version"),
    [
        (_qcow2_header(version=0), 0),
        (_qcow2_header(version=4), 4),
        # The version is a 32 bit field: its last byte alone would say 3
        (_qcow2_header(version=0x103), 0x103),
        (_qcow2_header(version=0xFFFFFFFF), 0xFFFFFFFF),
        # A file of the magic alone, or with part of the version: libvirt's
        # probe finds no version in it, also where the bytes there would
        # read as 2 or 3
        (b"QFI\xfb", 0),
        (b"QFI\xfb\0\0\0", 0),
        (b"QFI\xfb\x03", 0),
        (b"QFI\xfb\x00\x03", 0),
        (b"QFI\xfb\x00\x00\x03", 0),
        (b"QFI\xfb\x01", 0),
        (b"QFI\xfb\x00\x00\x01", 0),
    ],
    ids=[
        "version-0",
        "version-4",
        "version-0x103",
        "version-max",
        "magic-only",
        "short-version",
        "short-version-3",
        "short-version-0-3",
        "short-version-0-0-3",
        "short-version-1",
        "short-version-0-0-1",
    ],
)
def test_bluevm_profile_storage_volume_qcow2_version(tmp_path, header, version):
    """
    libvirt's probe and QEMU know qcow2 versions 2 and 3 only. libvirt
    reports a file with a qcow2 header of another version as raw after
    any refresh of the pool, so the refusal names the version and gives
    no refresh advice. A file too short to hold the whole version field
    counts as version 0: libvirt's probe reports it as raw too. Version 1
    is QCOW, refused by its format
    (test_bluevm_profile_storage_volume_refused). As a read-only ISO the
    volume stays raw.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.img", header)
        msg = (
            "libvirt reports the storage volume '%s' as a raw image, but the file has a "
            "header of qcow2 version %d, which libvirt and QEMU do not support, so "
            "refreshing the storage pool does not help. Check where the image comes from: "
            "the guest of a raw disk can write such a header. Use another image."
        ) % (path, version)
        with pytest.raises(ValueError) as error:
            build_guest(conn, _default_options(disk_path=path))
        assert str(error.value) == msg

        guest = build_guest(conn, _default_options(install_iso=path))
        assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]
    finally:
        pool.destroy()


def _check_refresh_advice(conn, pool, command):
    """
    Both refusals with a refresh advice end with ``command`` on ``conn``:
    a raw volume with a qcow2 header (as the VM disk), and a qcow2 volume
    without one (for every role)
    """
    raw = _pool_volume(pool, "win11.img", _QCOW2_HEADER)
    qcow2 = _pool_volume(pool, "win11.qcow2", _GPT_HEADER, "<format type='qcow2'/>")
    with pytest.raises(ValueError) as error:
        build_guest(conn, _default_options(disk_path=raw))
    assert str(error.value) == _raw_qcow2_message(raw, pool.name(), command)
    # No sentence punctuation after the command
    assert str(error.value).endswith(" command: " + command)
    for key in _ROLES:
        with pytest.raises(ValueError) as error:
            build_guest(conn, _default_options(**{key: qcow2}))
        assert str(error.value) == _qcow2_volume_message(qcow2, pool.name(), command)
        assert str(error.value).endswith(" command: " + command)


@pytest.mark.parametrize(
    ("pool_name", "command"),
    [
        ("bluevm-images", "virsh -c qemu:///system pool-refresh --pool=bluevm-images"),
        ("my images;x", "virsh -c qemu:///system pool-refresh '--pool=my images;x'"),
        ("it's", "virsh -c qemu:///system pool-refresh '--pool=it'\"'\"'s'"),
        ("$(id)", "virsh -c qemu:///system pool-refresh '--pool=$(id)'"),
        # shlex.quote() leaves a name that starts with "-" bare: after
        # --pool= virsh takes it for the name, not for an option
        ("-x", "virsh -c qemu:///system pool-refresh --pool=-x"),
        ("--help", "virsh -c qemu:///system pool-refresh --pool=--help"),
        # The final "." belongs to the name: the command ends the message
        ("images.", "virsh -c qemu:///system pool-refresh --pool=images."),
    ],
    ids=["plain", "space-semicolon", "quote", "dollar", "dash", "double-dash", "final-dot"],
)
def test_bluevm_profile_storage_volume_refresh_command(tmp_path, pool_name, command):
    """
    The refresh advice ends with the virsh command after a colon, so no
    sentence punctuation touches it. The command passes the pool as one
    --pool= word quoted for the shell: libvirt allows spaces, quotes,
    ";", "$", a leading "-" and a final "." in pool names, and the pasted
    command must refresh that pool and run nothing else. The name in the
    text stays as it is.
    """
    assert shlex.split(command) == [
        "virsh",
        "-c",
        "qemu:///system",
        "pool-refresh",
        "--pool=" + pool_name,
    ]
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images", pool_name)
    try:
        assert pool.name() == pool_name
        _check_refresh_advice(conn, pool, command)
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    ("uri", "command"),
    [
        ("qemu:///system", "virsh -c qemu:///system pool-refresh --pool=bluevm-images"),
        ("qemu:///session", "virsh -c qemu:///session pool-refresh --pool=bluevm-images"),
        # A URI with a query is quoted for the shell
        (
            "qemu:///system?socket=/run/libvirt/virtqemud-sock",
            "virsh -c 'qemu:///system?socket=/run/libvirt/virtqemud-sock' "
            "pool-refresh --pool=bluevm-images",
        ),
    ],
    ids=["system", "session", "query"],
)
def test_bluevm_profile_storage_volume_refresh_uri(tmp_path, uri, command):
    """
    The refresh command names the URI of the connection: virsh run by a
    user without -c usually connects to qemu:///session, while blueVM
    usually works on qemu:///system, so a command without it would
    refresh another pool of the same name, or none.
    """
    assert shlex.split(command) == ["virsh", "-c", uri, "pool-refresh", "--pool=bluevm-images"]
    conn = utils.URIs.openconn(
        _uri("testdriver.xml", ",fakeuri=%s,caps=%s,domcaps=%s" % (uri, KVM_CAPS, KVM_DOMCAPS))
    )
    assert (conn.getURI(), conn.is_remote()) == (uri, False)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        _check_refresh_advice(conn, pool, command)
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    ("header", "message"),
    [pytest.param(header, None, id=name) for name, header, _type in _QCOW2_DISK_HEADERS]
    + [pytest.param(header, message, id=name) for name, header, message in _QCOW2_REFUSED_HEADERS],
)
def test_bluevm_profile_storage_volume_qcow2(tmp_path, header, message):
    """
    libvirt's volume XML shows the encryption and the backing file that a
    qcow2 header held at the last refresh of the pool, and no external
    data file at all, and after a refresh it reports a header that the
    guest of a raw disk wrote as qcow2 too. So the file of a local file
    volume that libvirt reports as qcow2 gets the checks of a qcow2 image
    outside the pools, for every role, and keeps libvirt's format.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.qcow2", header, "<format type='qcow2'/>")
        for key in _ROLES:
            options = _default_options(**{key: path})
            if message:
                msg = "The qcow2 image '%s' %s" % (path, message)
                with pytest.raises(ValueError, match=re.escape(msg)):
                    build_guest(conn, options)
                continue
            guest = build_guest(conn, options)
            [disk] = guest.devices.disk
            assert (disk.type, disk.get_source_path(), disk.driver_type) == ("file", path, "qcow2")
            assert disk.get_vol_object()
            _define(conn, guest.get_xml())
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    "header",
    [pytest.param(header, id=name) for name, header in _NOT_QCOW2_HEADERS],
)
def test_bluevm_profile_storage_volume_qcow2_not_qcow2(tmp_path, header):
    """
    A local file volume that libvirt reports as qcow2 must have a header
    of qcow2 version 2 or 3 with QEMU's QCOW_MAGIC when blueVM can read
    it. When the VM starts, libvirt parses the file as qcow2 whatever it
    holds now: it resolves the backing file named in a QCOW header, in a
    "QFI" header (which its probe takes for qcow2 too) and in a header of
    any version, and the data file of every version except 2, before QEMU
    refuses an image that is no qcow2 of version 2 or 3. So the volume is
    refused for every role, with the advice to check where the image
    comes from and to refresh the pool, after which libvirt reports these
    files in another format, or to use another image.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.qcow2", header, "<format type='qcow2'/>")
        msg = _qcow2_volume_message(path, "bluevm-images")
        for key in _ROLES:
            with pytest.raises(ValueError) as error:
                build_guest(conn, _default_options(**{key: path}))
            assert str(error.value) == msg
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    "header",
    [pytest.param(header, id=name) for name, header in _QFI_QCOW2_HEADERS],
)
def test_bluevm_profile_storage_volume_qcow2_qfi(tmp_path, header):
    """
    libvirt's probe compares only "QFI" of QEMU's QCOW_MAGIC and the
    version, so it reports a file that starts with "QFI" and has qcow2
    version 2 or 3 as qcow2 after any refresh of the pool, unless an ISO
    9660 descriptor or a VDI signature with its version, which the probe
    checks first, matches (test_bluevm_profile_storage_volume_qcow2_not_qcow2).
    QEMU does not open such a file, and libvirt resolves the files its
    header names when the VM starts. So such a qcow2 volume is refused for
    every role, without the refresh advice, which would only lead to the
    same refusal again.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.qcow2", header, "<format type='qcow2'/>")
        msg = (
            "libvirt reports the storage volume '%s' as a qcow2 image, but the file is not a "
            "qcow2 image that QEMU opens: its header starts with 'QFI' and qcow2 version 2 or "
            "3, which libvirt takes for qcow2, but not with QEMU's qcow2 magic, so refreshing "
            "the storage pool does not help. Check where the image comes from: the guest of a "
            "raw disk can write such a header. Use another image."
        ) % path
        for key in _ROLES:
            with pytest.raises(ValueError) as error:
                build_guest(conn, _default_options(**{key: path}))
            assert str(error.value) == msg
    finally:
        pool.destroy()


def test_bluevm_profile_storage_volume_other_formats(tmp_path, monkeypatch):
    """
    blueVM reads the file of a volume only when libvirt reports it as
    qcow2, raw or without a format. A volume of another format that
    libvirt reports, such as qcow, vmdk or qed, keeps that format for
    every role, and its file is not read, whatever it holds: here a
    qcow2 header with an external data file.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    data_file = _qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT)
    opened = []

    def _open(path, *args, **kwargs):
        opened.append(str(path))
        return open(path, *args, **kwargs)  # pylint: disable=unspecified-encoding

    try:
        volumes = [
            (_pool_volume(pool, "win11." + fmt, data_file, "<format type='%s'/>" % fmt), fmt)
            for fmt in ("qcow", "vmdk", "qed")
        ]
        monkeypatch.setattr("virtinst.bluevm.profile.open", _open, raising=False)
        for path, fmt in volumes:
            for key in _ROLES:
                guest = build_guest(conn, _default_options(**{key: path}))
                [disk] = guest.devices.disk
                assert (disk.get_source_path(), disk.driver_type) == (path, fmt)
        assert not opened
    finally:
        pool.destroy()


def test_bluevm_profile_storage_volume_symlink(tmp_path):
    """
    libvirt lists a symlink in a dir pool as a file volume, and its probe
    reports raw for a VHDX: blueVM checks the file that the link names,
    also for a qcow2 header in a raw volume and for a qcow2 volume
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    vhdx = downloads / "WinDevEval.vhdx"
    vhdx.write_bytes(_VHDX_HEADER)
    gpt = downloads / "disk.img"
    gpt.write_bytes(_GPT_HEADER)
    qcow2 = downloads / "win11.qcow2"
    qcow2.write_bytes(_QCOW2_HEADER)
    data_file = downloads / "data-file.qcow2"
    data_file.write_bytes(_qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT))
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        os.symlink(vhdx, os.path.join(_pool_target(pool), "win11.img"))
        path = _add_volume(pool, "win11.img")
        msg = "The disk image '%s' is in VHDX format." % path
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

        os.symlink(gpt, os.path.join(_pool_target(pool), "data.img"))
        path = _add_volume(pool, "data.img")
        guest = build_guest(conn, _default_options(disk_path=path))
        assert [(disk.get_source_path(), disk.driver_type) for disk in guest.devices.disk] == [
            (path, "raw")
        ]

        # A raw volume whose link names a qcow2 image
        os.symlink(qcow2, os.path.join(_pool_target(pool), "linked.img"))
        path = _add_volume(pool, "linked.img")
        msg = _raw_qcow2_message(path, "bluevm-images")
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

        # A qcow2 volume whose link names an image with a data file
        os.symlink(data_file, os.path.join(_pool_target(pool), "linked.qcow2"))
        path = _add_volume(pool, "linked.qcow2", "<format type='qcow2'/>")
        msg = "The qcow2 image '%s' %s" % (path, _QCOW2_DATA_FILE)
        for key in _ROLES:
            with pytest.raises(ValueError, match=re.escape(msg)):
                build_guest(conn, _default_options(**{key: path}))
    finally:
        pool.destroy()


@pytest.mark.parametrize(
    ("header", "message"),
    [pytest.param(header, message, id=name) for name, header, message in _REFUSED_DISKS],
)
def test_bluevm_profile_storage_volume_refused(tmp_path, header, message):
    """
    A file volume of format raw whose data blueVM refuses as the VM disk
    outside the pools is refused too. As a read-only ISO it keeps
    libvirt's format.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.img", header)
        msg = "The disk image '%s' %s" % (path, message)
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

        guest = build_guest(conn, _default_options(install_iso=path))
        assert [disk.driver_type for disk in guest.devices.disk] == ["raw"]
    finally:
        pool.destroy()


@pytest.mark.parametrize("fmt", ["unknown", "none", None], ids=["unknown", "none", "absent"])
def test_bluevm_profile_storage_volume_no_format(tmp_path, monkeypatch, fmt):
    """
    A volume format that names no format: a network volume is raw, as
    upstream makes it, and a file volume as the VM disk gets the checks
    of an image outside the pools, and the refusal of a qcow2 header that
    libvirt did not report. The test driver drops the "unknown" of the
    iscsi-direct LUN in testdriver.xml and refuses "none" and "unknown" in
    a dir pool, so the volume XML is edited.
    """
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    _edit_volume_xml(monkeypatch, conn, functools.partial(_with_format, fmt))
    guest = build_guest(conn, _default_options(disk_path=ISCSI_DIRECT_VOLUME))
    [disk] = guest.devices.disk
    assert (disk.type, disk.driver_type) == ("network", "raw")
    assert StorageVolume(conn, parsexml=disk.get_vol_object().XMLDesc(0)).format == fmt
    _define(conn, guest.get_xml())

    pool = _dir_pool(conn, tmp_path / "images")
    try:
        path = _pool_volume(pool, "win11.img", _GPT_HEADER)
        guest = build_guest(conn, _default_options(disk_path=path))
        [disk] = guest.devices.disk
        assert disk.driver_type == "raw"
        assert StorageVolume(conn, parsexml=disk.get_vol_object().XMLDesc(0)).format == fmt
        _define(conn, guest.get_xml())

        path = _pool_volume(pool, "win11.qcow2", _QCOW2_HEADER)
        msg = _raw_qcow2_message(path, "bluevm-images")
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))

        path = _pool_volume(pool, "win11.vhdx", _VHDX_HEADER)
        msg = "The disk image '%s' is in VHDX format." % path
        with pytest.raises(ValueError, match=re.escape(msg)):
            build_guest(conn, _default_options(disk_path=path))
    finally:
        pool.destroy()


def test_bluevm_profile_storage_volume_trusted(tmp_path, monkeypatch):
    """
    A file volume keeps the format libvirt reports when blueVM cannot
    read its file, such as an image of qemu:///system in
    /var/lib/libvirt/images, and on a remote connection, whose files are
    on the other host: also a qcow2 volume whose header names an external
    data file. Only a regular file is read, and no block volume. The file
    of a raw volume is read for the VM disk only, the file of a qcow2
    volume for every role.
    """
    opened = []

    def _no_permission(path, *_args, **_kwargs):
        opened.append(str(path))
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("virtinst.bluevm.profile.open", _no_permission, raising=False)
    qcow2 = "<format type='qcow2'/>"
    data_file = _qcow2_header(incompatible=_QCOW2_DATA_FILE_BIT)
    for uri in (utils.URIs.kvm_x86, utils.URIs.kvm_x86_remote):
        conn = utils.URIs.openconn(uri)
        pool = _dir_pool(conn, tmp_path / ("remote" if conn.is_remote() else "local"))
        try:
            vhdx = _pool_volume(pool, "win11.vhdx", _VHDX_HEADER)
            os.mkfifo(os.path.join(_pool_target(pool), "fifo.img"))
            fifo = _add_volume(pool, "fifo.img")
            image = _pool_volume(pool, "win11.qcow2", data_file, qcow2)
            os.mkfifo(os.path.join(_pool_target(pool), "fifo.qcow2"))
            qcow2_fifo = _add_volume(pool, "fifo.qcow2", qcow2)
            # Volume, driver type, the roles in which its file is read
            volumes = [
                (vhdx, "raw", ("disk_path",)),
                (fifo, "raw", ()),
                (image, "qcow2", _ROLES),
                (qcow2_fifo, "qcow2", ()),
            ]
            for path, driver_type, read_roles in volumes:
                for key in _ROLES:
                    opened.clear()
                    guest = build_guest(conn, _default_options(**{key: path}))
                    [disk] = guest.devices.disk
                    assert (disk.type, disk.get_source_path(), disk.driver_type) == (
                        "file",
                        path,
                        driver_type,
                    )
                    # Only a regular file of the local connection is opened
                    read = key in read_roles and not conn.is_remote()
                    assert opened == ([path] if read else [])
                    _define(conn, guest.get_xml())
        finally:
            pool.destroy()

    # A block volume, such as an LVM volume or a disk partition, is used
    # as raw without being read, whatever format libvirt reports
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    pool = _dir_pool(conn, tmp_path / "block")
    try:
        paths = [
            _pool_volume(pool, "lv-win11", _VHDX_HEADER),
            _pool_volume(pool, "lv-qcow2", data_file, qcow2),
        ]
        _edit_volume_xml(
            monkeypatch,
            conn,
            lambda xml: xml.replace("<volume type='file'>", "<volume type='block'>"),
        )
        opened.clear()
        for path in paths:
            for key in _ROLES:
                guest = build_guest(conn, _default_options(**{key: path}))
                [disk] = guest.devices.disk
                assert (disk.type, disk.get_source_path(), disk.driver_type) == (
                    "block",
                    path,
                    "raw",
                )
                _define(conn, guest.get_xml())
        assert not opened
    finally:
        pool.destroy()


def test_bluevm_profile_storage_volume_encrypted(tmp_path, monkeypatch):
    """
    An encrypted volume needs a libvirt secret, which blueVM does not set
    up: it is refused as the VM disk and as an ISO, also on a remote
    connection and whatever its format. libvirt reports a LUKS image as
    raw with <encryption>, and a qcow2 image by its crypt_method: 'qcow'
    for AES, 'luks' for LUKS. The encryption is named first, also for a
    volume with a backing file.
    """
    # Name, header, target, and whether libvirt reports a backing store
    encrypted = (
        ("luks.img", _LUKS_HEADER, "<format type='raw'/><encryption format='luks'/>", False),
        (
            "win11.qcow2",
            _qcow2_header(crypt_method=2),
            "<format type='qcow2'/><encryption format='luks'>"
            "<secret type='passphrase' uuid='0a81f5b2-8403-7b23-c8d6-21ccc2f80d6f'/>"
            "</encryption>",
            False,
        ),
        (
            "aes.qcow2",
            _qcow2_header(crypt_method=1),
            "<format type='qcow2'/><encryption format='qcow'/>",
            False,
        ),
        # A LUKS overlay of base.qcow2: the encryption message, not the one
        # for the backing file
        (
            "overlay.qcow2",
            _qcow2_header(crypt_method=2, backing_offset=0x150, backing_size=10),
            "<format type='qcow2'/><encryption format='luks'/>",
            True,
        ),
    )
    for uri in (utils.URIs.kvm_x86, utils.URIs.kvm_x86_remote):
        conn = utils.URIs.openconn(uri)
        pool = _dir_pool(conn, tmp_path / ("remote" if conn.is_remote() else "local"))
        try:
            base = _pool_volume(pool, "base.qcow2", _QCOW2_HEADER, "<format type='qcow2'/>")
            backing = "<backingStore><path>%s</path><format type='qcow2'/></backingStore>" % base
            for name, header, target, backed in encrypted:
                path = _pool_volume(pool, name, header, target, backing if backed else "")
                volxml = pool.storageVolLookupByName(name).XMLDesc(0)
                assert bool(StorageVolume(conn, parsexml=volxml).backing_store) == backed
                msg = (
                    "The storage volume '%s' is encrypted. blueVM does not set up the "
                    "secret that QEMU needs to open it"
                ) % path
                for key in ("disk_path", "install_iso", "virtio_win_iso"):
                    with pytest.raises(ValueError, match=re.escape(msg)):
                        build_guest(conn, _default_options(**{key: path}))
        finally:
            pool.destroy()

    # A network volume too
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    _edit_volume_xml(
        monkeypatch,
        conn,
        lambda xml: xml.replace("</target>", "<encryption format='luks'/></target>", 1),
    )
    msg = "The storage volume '%s' is encrypted." % RBD_VOLUME
    with pytest.raises(ValueError, match=re.escape(msg)):
        build_guest(conn, _default_options(disk_path=RBD_VOLUME))


def _backing_message(path):
    """The refusal of a volume that libvirt reports with a backing file"""
    return (
        "The storage volume '%s' has a backing file. blueVM uses standalone images only, "
        "because a backing file named inside an image decides which host file QEMU opens. "
        "If you trust the volume, flatten it into a new volume first, for example with "
        "qemu-img convert -O qcow2."
    ) % path


def test_bluevm_profile_storage_volume_backing(tmp_path, monkeypatch):
    """
    blueVM uses standalone images only: a volume that libvirt reports with
    a backing file is refused for every role, also on a remote connection
    and whatever its format. A block volume is refused too, of a dir, zfs
    or mpath pool, unless it is a snapshot LV of a logical pool
    (test_bluevm_profile_storage_volume_lvm_snapshot); the other pool
    types are in test_bluevm_profile_storage_volume_block_backing.
    """
    # The qcow2 overlays of testdriver.xml, whose chain ends in the raw
    # backingl3.img (which test_bluevm_profile_storage_volume_format uses)
    backed = ("/pool-dir/overlay.img", "/pool-dir/backingl1.img", "/pool-dir/backingl2.img")
    for uri in (utils.URIs.kvm_x86, utils.URIs.kvm_x86_remote):
        conn = utils.URIs.openconn(uri)
        for path in backed:
            for key in ("disk_path", "install_iso", "virtio_win_iso"):
                with pytest.raises(ValueError, match=re.escape(_backing_message(path))):
                    build_guest(conn, _default_options(**{key: path}))

        # A volume of a new pool that libvirt reports as raw with a backing
        # store, whatever raw data its file holds
        pool = _dir_pool(conn, tmp_path / ("remote" if conn.is_remote() else "local"))
        try:
            base = _pool_volume(pool, "base.img", _GPT_HEADER)
            backing = "<backingStore><path>%s</path><format type='raw'/></backingStore>" % base
            path = _pool_volume(pool, "win11.img", _GPT_HEADER, extra=backing)
            with pytest.raises(ValueError, match=re.escape(_backing_message(path))):
                build_guest(conn, _default_options(disk_path=path))

            # A block volume of a dir pool with a backing store
            path = pool.createXML(
                "<volume type='block'><name>blk-win11</name><capacity>1048576</capacity>"
                "<target/>%s</volume>" % backing,
                0,
            ).path()
            for key in _ROLES:
                with pytest.raises(ValueError, match=re.escape(_backing_message(path))):
                    build_guest(conn, _default_options(**{key: path}))
        finally:
            pool.destroy()

        # Block volumes with a backing store under /dev, of pools that are
        # not logical: only the origin of a snapshot LV is exempt
        # (test_bluevm_profile_storage_volume_lvm_snapshot). The test
        # driver keeps the XML without touching /dev.
        for pool_name, target, backing_path in (
            ("pool-zfs", "/dev/zvol/testzfspool", "/dev/zvol/testzfspool/zfsvol"),
            ("pool-mpath", "/dev/mapper", "/dev/mapper/mpatha"),
        ):
            vol = conn.storagePoolLookupByName(pool_name).createXML(
                "<volume type='block'><name>win11-backed</name><capacity>1048576</capacity>"
                "<target/><backingStore><path>%s</path></backingStore></volume>" % backing_path,
                0,
            )
            try:
                path = vol.path()
                assert path == target + "/win11-backed"
                assert StorageVolume(conn, parsexml=vol.XMLDesc(0)).type == "block"
                for key in _ROLES:
                    with pytest.raises(ValueError, match=re.escape(_backing_message(path))):
                        build_guest(conn, _default_options(**{key: path}))
            finally:
                vol.delete(0)

    # A network volume, with a backing store without a format
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    _edit_volume_xml(
        monkeypatch,
        conn,
        lambda xml: xml.replace(
            "</volume>", "<backingStore><path>rbd-sourcename/base</path></backingStore></volume>"
        ),
    )
    with pytest.raises(ValueError, match=re.escape(_backing_message(RBD_VOLUME))):
        build_guest(conn, _default_options(disk_path=RBD_VOLUME))


# The pool types besides dir and logical whose volumes can be block
# devices: type, the <source> of a new pool, or None for the pool of that
# type in testdriver.xml (the test driver allows one mpath pool only)
_BLOCK_POOLS = [
    ("disk", "<source><device path='/dev/sdy'/></source>"),
    ("fs", "<source><device path='/dev/sdz1'/></source>"),
    ("iscsi", "<source><host name='san.example.com'/><device path='target1'/></source>"),
    ("mpath", None),
    ("netfs", "<source><host name='nfs.example.com'/><dir path='/export'/></source>"),
    ("scsi", "<source><adapter type='scsi_host' name='host9'/></source>"),
    ("vstorage", "<source><name>cluster</name></source>"),
    ("zfs", "<source><name>tank</name></source>"),
]


@pytest.mark.parametrize(
    ("pool_type", "source"), _BLOCK_POOLS, ids=[pool_type for pool_type, _source in _BLOCK_POOLS]
)
def test_bluevm_profile_storage_volume_block_backing(pool_type, source):
    """
    Only libvirt's logical backend reports the origin LV of a snapshot LV
    as the <backingStore> of a block volume, so only a block volume of a
    logical pool is exempt (test_bluevm_profile_storage_volume_lvm_snapshot).
    A block volume with a backing store in a pool of any other type is
    refused for every role, on a local and on a remote connection. The
    test driver keeps the XML without touching /dev.
    """
    base = "/dev/bluevm-base/win11"
    for uri in (utils.URIs.kvm_x86, utils.URIs.kvm_x86_remote):
        conn = utils.URIs.openconn(uri)
        if source is None:
            pool = conn.storagePoolLookupByName("pool-" + pool_type)
        else:
            pool = conn.storagePoolCreateXML(
                "<pool type='%s'><name>bluevm-%s</name>%s<target><path>/dev/bluevm-%s</path>"
                "</target></pool>" % (pool_type, pool_type, source, pool_type),
                0,
            )
        vol = pool.createXML(
            "<volume type='block'><name>win11-backed</name><capacity>1048576</capacity>"
            "<target/><backingStore><path>%s</path></backingStore></volume>" % base,
            0,
        )
        try:
            assert StoragePool(conn, parsexml=pool.XMLDesc(0)).type == pool_type
            volxml = StorageVolume(conn, parsexml=vol.XMLDesc(0))
            assert (volxml.type, volxml.backing_store) == ("block", base)
            path = vol.path()
            for key in _ROLES:
                with pytest.raises(ValueError) as error:
                    build_guest(conn, _default_options(**{key: path}))
                assert str(error.value) == _backing_message(path)
        finally:
            vol.delete(0)
            if source is not None:
                pool.destroy()


def test_bluevm_profile_storage_volume_lvm_snapshot(monkeypatch):
    """
    libvirt's logical backend reports the origin LV of a snapshot LV as
    the <backingStore> of a block volume. Every block disk is attached as
    raw, so QEMU opens only the device-mapper node of the snapshot: the
    snapshot is accepted for every role, on a remote connection too. Only
    a block volume of a logical pool is: a file volume of a logical pool
    with a backing store is refused, and so is a block volume of a pool
    of another type (test_bluevm_profile_storage_volume_backing and
    test_bluevm_profile_storage_volume_block_backing). An
    encrypted snapshot LV is refused as every encrypted volume is. The
    volumes of a logical pool are under /dev, so no file may be opened.
    """
    opened = []

    def _no_open(path, *_args, **_kwargs):
        opened.append(str(path))
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("virtinst.bluevm.profile.open", _no_open, raising=False)
    origin = "/dev/pool-logical/diskvol1"
    backing = "<backingStore><path>%s</path></backingStore>" % origin
    for uri in (utils.URIs.kvm_x86, utils.URIs.kvm_x86_remote):
        conn = utils.URIs.openconn(uri)
        pool = conn.storagePoolLookupByName("pool-logical")
        snapshot = pool.createXML(
            "<volume type='block'><name>win11-snap</name><capacity>1048576</capacity>"
            "<target/>%s</volume>" % backing,
            0,
        )
        encrypted = pool.createXML(
            "<volume type='block'><name>win11-luks</name><capacity>1048576</capacity>"
            "<target><encryption format='luks'/></target>%s</volume>" % backing,
            0,
        )
        # No volume type of a real logical pool, but the same backing store
        file_volume = pool.createXML(
            "<volume type='file'><name>win11-file</name><capacity>1048576</capacity>"
            "<target/>%s</volume>" % backing,
            0,
        )
        try:
            path = snapshot.path()
            assert path == "/dev/pool-logical/win11-snap"
            assert StorageVolume(conn, parsexml=snapshot.XMLDesc(0)).backing_store == origin
            for key in _ROLES:
                guest = build_guest(conn, _default_options(**{key: path}))
                [disk] = guest.devices.disk
                assert (disk.type, disk.get_source_path(), disk.driver_type) == (
                    "block",
                    path,
                    "raw",
                )
                _define(conn, guest.get_xml())

            path = encrypted.path()
            msg = (
                "The storage volume '%s' is encrypted. blueVM does not set up the secret "
                "that QEMU needs to open it"
            ) % path
            for key in _ROLES:
                with pytest.raises(ValueError, match=re.escape(msg)):
                    build_guest(conn, _default_options(**{key: path}))

            # The ISO roles first: they read no file of a raw volume, so a
            # file volume accepted by mistake is not looked up under /dev
            path = file_volume.path()
            for key in reversed(_ROLES):
                with pytest.raises(ValueError, match=re.escape(_backing_message(path))):
                    build_guest(conn, _default_options(**{key: path}))
        finally:
            snapshot.delete(0)
            encrypted.delete(0)
            file_volume.delete(0)
    assert not opened


def test_bluevm_profile_storage_remote(tmp_path):
    # Paths of a remote connection are on the remote host: only storage
    # volumes can be checked there
    conn = utils.URIs.openconn(utils.URIs.kvm_x86_remote)
    assert conn.is_remote()
    windows_iso = tmp_path / "Win11.iso"
    windows_iso.write_bytes(bytes(64))
    msg = "The Windows ISO '%s' was not found. On a remote connection" % windows_iso
    with pytest.raises(ValueError, match=re.escape(msg)):
        build_guest(conn, _default_options(install_iso=str(windows_iso)))

    guest = build_guest(conn, _default_options(install_iso=WINDOWS_ISO))
    assert [disk.get_source_path() for disk in guest.devices.disk] == [WINDOWS_ISO]


############
# Warnings #
############


def test_bluevm_profile_windows_minimums():
    conn = utils.URIs.open_kvm()
    assert (WIN11_MIN_MEMORY_GIB, WIN11_MIN_VCPUS) == (4, 2)

    # 2 cores without SMT: the host keeps one, the VM gets one vCPU. Below
    # the minimums the VM is built anyway, with warnings.
    cpus = [HostCPU(cpu, socket_id=0, core_id=cpu, siblings=(cpu,)) for cpu in (0, 1)]
    small_cpu = plan_cpus(HostTopology(cpus))
    guest = build_guest(conn, ProfileOptions(GPU_ADDRESSES, plan_memory(vm_gib=3), small_cpu))
    assert (guest.memory, guest.vcpus) == (3 * _GIB_KIB, 1)
    memory_warning, cpu_warning = guest.warnings
    assert "gets 3 GiB of memory" in memory_warning
    assert "at least 4 GiB" in memory_warning
    assert "gets 1 vCPU." in cpu_warning
    assert "at least 2," in cpu_warning
    _define(conn, guest.get_xml())

    # Exactly the minimums: 4 GiB, and one core with 2 threads
    dual = plan_cpus(_topo("dualcore.xml"))
    guest = build_guest(conn, ProfileOptions(GPU_ADDRESSES, plan_memory(vm_gib=4), dual))
    assert (guest.memory, guest.vcpus) == (4 * _GIB_KIB, 2)
    assert not guest.warnings


@pytest.mark.parametrize(
    ("changes", "warns"),
    [
        ({"disk_path": DISK_PATH, "install_iso": WINDOWS_ISO}, True),
        (
            {"disk_path": DISK_PATH, "install_iso": WINDOWS_ISO, "virtio_win_iso": VIRTIO_WIN_ISO},
            False,
        ),
        ({"disk_path": DISK_PATH}, False),
        ({"install_iso": WINDOWS_ISO}, False),
        ({"install_iso": WINDOWS_ISO, "virtio_win_iso": VIRTIO_WIN_ISO}, False),
    ],
)
def test_bluevm_profile_virtio_win_warning(changes, warns):
    # Windows Setup has no virtio disk driver: installing to the virtio
    # disk needs the virtio-win ISO
    conn = utils.URIs.open_kvm()
    guest = build_guest(conn, _default_options(**changes))
    if warns:
        [warning] = guest.warnings
        assert "virtio-win ISO" in warning
    else:
        assert not guest.warnings


##########
# Errors #
##########


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"gpu_addresses": []}, "at least one GPU PCI address"),
        ({"gpu_addresses": None}, "at least one GPU PCI address"),
        ({"gpu_addresses": ["01:00"]}, "Invalid PCI address '01:00'"),
        ({"gpu_addresses": [(0, 1, 0, 0)]}, r"Invalid PCI address '\(0, 1, 0, 0\)'"),
        ({"lg_width": 0}, "Invalid Looking Glass resolution '0 x 1080'"),
        ({"lg_height": "1080"}, "Invalid Looking Glass resolution"),
        ({"name": "win/11"}, "can not contain '/' character"),
        ({"name": ""}, "A name must be specified"),
        ({"name": "test"}, "Guest name 'test' is already in use"),
        # Missing paths inside a storage pool name the option
        (
            {"disk_path": MISSING_PATH},
            re.escape("The disk image '%s' was not found." % MISSING_PATH),
        ),
        (
            {"install_iso": MISSING_PATH},
            re.escape("The Windows ISO '%s' was not found." % MISSING_PATH),
        ),
        (
            {"virtio_win_iso": MISSING_PATH},
            re.escape("The virtio-win ISO '%s' was not found." % MISSING_PATH),
        ),
    ],
)
def test_bluevm_profile_errors(changes, match):
    conn = utils.URIs.open_kvm()
    options = _default_options()
    for key, value in changes.items():
        setattr(options, key, value)
    with pytest.raises(ValueError, match=match):
        build_guest(conn, options)


def test_bluevm_profile_needs_kvm():
    # The plain test driver offers no KVM x86_64 guests
    conn = utils.URIs.openconn(_uri("bluevm-gpu.xml"))
    assert not conn.is_qemu()
    with pytest.raises(ValueError, match="Host does not support"):
        build_guest(conn, _default_options())


@pytest.mark.parametrize(
    "removed",
    [
        ["<value>spice</value>"],
        ["<value>spicevmc</value>"],
        ["<value>spice</value>", "<value>spicevmc</value>"],
    ],
    ids=["graphics", "channel", "both"],
)
def test_bluevm_profile_needs_spice(tmp_path, removed):
    # A QEMU built without SPICE (the RHEL 9 family): libvirt would reject
    # the SPICE devices the profile needs, so the build fails first
    with open(KVM_DOMCAPS, encoding="utf-8") as f:
        domcaps = f.read()
    for value in removed:
        assert value in domcaps
        domcaps = domcaps.replace(value, "")
    domcaps_path = tmp_path / "domcaps-nospice.xml"
    domcaps_path.write_text(domcaps, encoding="utf-8")
    opts = ",fakeuri=qemu:///system,caps=%s,domcaps=%s" % (KVM_CAPS, domcaps_path)
    conn = utils.URIs.openconn(_uri("testdriver.xml", opts))
    with pytest.raises(ValueError, match="does not support SPICE graphics or the spicevmc"):
        build_guest(conn, _default_options())


#########################
# Phase 1-3 scope rules #
#########################


@pytest.mark.parametrize("which", ["default", "install"])
def test_bluevm_profile_no_disguise(which):
    """
    Hard rule 1: the profile hides nothing about the virtualization and
    does not pose as other hardware.
    """
    conn = utils.URIs.open_kvm()
    options = _default_options() if which == "default" else _install_options()
    guest = build_guest(conn, options)
    xml = guest.get_xml()
    root = ET.fromstring(xml)
    forbidden = [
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
    ]
    for xpath in forbidden:
        assert root.find(xpath) is None, xpath
    for text in ("hidden", "vendor_id", "smbios", "sysinfo", "hypervisor", "qemu:"):
        assert text not in xml, text

    # The MAC address is upstream's generated one, not a chosen vendor
    for iface in guest.devices.interface:
        assert iface.macaddr == DeviceInterface.generate_mac(conn)
