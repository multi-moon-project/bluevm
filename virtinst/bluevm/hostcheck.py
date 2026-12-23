# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Host Check: can this host run the blueVM VM?

run_host_checks() looks at a libvirt connection and, on the local host,
at a few files under /dev, /proc, /sys and /lib/modules. It returns one
CheckResult per check. There is no GTK here: virtManager/bluevm shows the
results. status_text() and summarize() give the status names and the
summary line that every front end shares.

Local-host policy (hostfs.local_hostfs()): host files are read only when
the caller passes a HostFS, or when the connection is local and real (not
remote and not a libvirt test driver), in which case HostFS() reads the
real root. Test and remote connections without a HostFS never read files:
checks that need files say "Not checked" and give the reason.
"""

import xml.etree.ElementTree as ET

from ..domcapabilities import DomainCapabilities
from ..logger import log
from . import detect
from .hostfs import connection_backend, local_hostfs

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_ERROR = "error"
STATUS_INFO = "info"

# Check ids, in the order run_host_checks() returns them
CHECK_KVM = "kvm"
CHECK_NESTED = "nested"
CHECK_IOMMU = "iommu"
CHECK_VFIO = "vfio"
CHECK_HUGEPAGES = "hugepages"
CHECK_FIRMWARE = "firmware"
CHECK_TPM = "tpm"
CHECK_SPICE = "spice"
CHECK_IGPU = "igpu"
CHECK_NVIDIA = "nvidia"
# Followed by the PCI address of the GPU: "gpu-iommu:0000:01:00.0"
CHECK_GPU_IOMMU_PREFIX = "gpu-iommu:"

# The blueVM VM: an x86_64 q35 KVM guest
_ARCH = "x86_64"
_MACHINE = "q35"
_VIRT_TYPE = "kvm"

_KIB_2M = 2048
_KIB_1G = 1048576

# libvirt 7.2.0 added <os><firmware><feature>, which the blueVM profile uses
# to get Secure Boot firmware with enrolled keys
_LIBVIRT_FIRMWARE_FEATURES = 7002000

_NESTED_FILES = (
    ("kvm_intel", "/sys/module/kvm_intel/parameters/nested"),
    ("kvm_amd", "/sys/module/kvm_amd/parameters/nested"),
)
_MODULE_SUFFIXES = (".ko", ".ko.zst", ".ko.xz", ".ko.gz")


class CheckResult:
    """
    Result of one Host Check.

    check_id: one of the CHECK_* ids, or CHECK_GPU_IOMMU_PREFIX + address.
    status: STATUS_OK, STATUS_WARNING, STATUS_ERROR or STATUS_INFO.
    title, detail, advice: translated text; advice is None when there is
    nothing to do. detail can have several lines.
    action: the bluevm-host command that fixes it, such as "setup-iommu",
    or None. Never translated.
    note: True for a STATUS_INFO result that is a complete answer; every
    other one stands for a check that could not be completed.
    """

    def __init__(self, check_id, status, title, detail, advice=None, action=None, note=False):
        self.check_id = check_id
        self.status = status
        self.title = title
        self.detail = detail
        self.advice = advice
        self.action = action
        self.note = note

    def __repr__(self):
        return "<CheckResult %s %s>" % (self.check_id, self.status)


def advice_text(result):
    """'How to fix: ...' for a result with advice, else None."""
    if not result.advice:
        return None
    return _("How to fix: %s") % result.advice


def _sentences(*parts):
    return " ".join(part for part in parts if part)


def _device_name(info):
    """Product name of a PCIDeviceInfo, or its vendor:product ids."""
    if info is None:
        return _("Unknown device")
    if info.product_name:
        return info.product_name
    if info.vendor_id is not None and info.product_id is not None:
        return "%04x:%04x" % (info.vendor_id, info.product_id)
    return _("Unknown device")


def _device_args(info):
    # str(): a PCIAddress is a tuple, so "%s" % address would unpack it
    return {"device": _device_name(info), "address": str(info.address)}


def _device_at(info):
    return _("%(device)s at %(address)s") % _device_args(info)


class _Context:
    """Connection, host files and cached data shared by the checks of one run."""

    def __init__(self, conn, hostfs):
        self.conn = conn
        self.hostfs = local_hostfs(conn, hostfs)
        # Sentence that says why host files are not read, or None
        self.no_files_reason = None
        if self.hostfs is None:
            if conn.is_remote():
                self.no_files_reason = _("Host files are not read for remote connections.")
            else:
                self.no_files_reason = _("Host files are not read for test connections.")
        self._devices = None
        self._gpus = None
        self._domcaps = None
        self._domcaps_read = False

    def not_checked(self):
        """Result of a check that needs host files when none may be read."""
        return STATUS_INFO, _sentences(_("Not checked."), self.no_files_reason), None

    def devices(self):
        """
        detect.read_pci_devices(), with the sysfs class and driver lookups
        when files may be read.
        """
        if self._devices is None:
            class_lookup = None
            driver_lookup = None
            if self.hostfs is not None:
                class_lookup = detect.sysfs_class_lookup(self.hostfs)
                driver_lookup = detect.sysfs_driver_lookup(self.hostfs)
            self._devices = detect.read_pci_devices(self.conn, class_lookup, driver_lookup)
        return self._devices

    def gpus(self):
        """detect.gpus_from_devices() for devices()."""
        if self._gpus is None:
            self._gpus = detect.gpus_from_devices(self.devices())
        return self._gpus

    def detected_gpus(self):
        """The GPUs found by an earlier gpus() call, or [] if it failed."""
        return self._gpus or []

    def domcaps(self):
        """
        DomainCapabilities for x86_64 q35 KVM guests, or None when libvirt
        returns none (for example when KVM is not available).
        """
        if not self._domcaps_read:
            domcaps = DomainCapabilities.build_from_params(
                self.conn, None, _ARCH, _MACHINE, _VIRT_TYPE
            )
            # build_from_params() returns an empty stub when libvirt fails
            self._domcaps = domcaps if domcaps.arch else None
            self._domcaps_read = True
        return self._domcaps


def _not_qemu():
    return STATUS_INFO, _("Not checked: this is not a QEMU/KVM connection."), None


def _no_domcaps():
    return (
        STATUS_WARNING,
        _("Not checked: libvirt returned no domain capabilities for x86_64 q35 KVM guests."),
        _(
            "Make sure that QEMU for x86_64 guests is installed, that KVM is "
            "available (see the KVM check) and that QEMU supports the q35 machine type."
        ),
    )


def _caps_root(conn):
    """The capabilities XML of conn, parsed with ElementTree."""
    return ET.fromstring(conn.caps.get_xml())


#######
# KVM #
#######


def _check_kvm(ctx):
    if not ctx.conn.is_qemu():
        return _not_qemu()
    guests = [
        guest for guest in ctx.conn.caps.guests if guest.os_type == "hvm" and guest.arch == _ARCH
    ]
    if not guests:
        # libvirt lists a guest architecture only when it finds a QEMU for it
        detail = _("libvirt finds no QEMU for x86_64 guests.")
        advice = _(
            "Install QEMU for x86_64 guests, for example qemu-kvm on Fedora, "
            "qemu-system-x86 on Debian and Ubuntu or qemu-desktop on Arch Linux, "
            "then restart libvirt."
        )
        return STATUS_ERROR, detail, advice

    advice = _(
        "Enable VT-x (Intel) or AMD-V (AMD) in the firmware settings and load "
        "the kvm_intel or kvm_amd kernel module."
    )
    if not any(guest.is_kvm_available() for guest in guests):
        detail = _("libvirt reports no KVM support for x86_64 guests.")
        if ctx.hostfs is None:
            return STATUS_ERROR, detail, advice
        if not ctx.hostfs.exists("/dev/kvm"):
            return STATUS_ERROR, _sentences(detail, _("/dev/kvm does not exist.")), advice
        detail = _sentences(
            detail, _("/dev/kvm exists, so the kernel is ready, but libvirt does not use it.")
        )
        advice = _(
            "Restart libvirt, and check that QEMU may open /dev/kvm: its group "
            "(usually kvm) and its permissions."
        )
        return STATUS_ERROR, detail, advice

    detail = _("libvirt reports KVM support for x86_64 guests.")
    if ctx.hostfs is None:
        return STATUS_OK, _sentences(detail, ctx.no_files_reason), None
    if not ctx.hostfs.exists("/dev/kvm"):
        return STATUS_ERROR, _sentences(detail, _("/dev/kvm does not exist.")), advice
    return STATUS_OK, _sentences(detail, _("/dev/kvm exists.")), None


def _check_nested(ctx):
    if ctx.hostfs is None:
        return ctx.not_checked()
    for module, path in _NESTED_FILES:
        value = ctx.hostfs.read_text(path)
        if value is None:
            continue
        args = {"module": module, "value": value}
        if value.upper() in ("Y", "1"):
            detail = _("Nested virtualization is on (%(module)s nested=%(value)s).") % args
            return STATUS_OK, detail, None
        if value.upper() in ("N", "0"):
            detail = (
                _(
                    "Nested virtualization is off (%(module)s nested=%(value)s). Windows "
                    "needs it for virtualization-based security (VBS) and HVCI."
                )
                % args
            )
            advice = (
                _(
                    "Turn it on with the line 'options %(module)s nested=1' in a file in "
                    "/etc/modprobe.d, then reboot."
                )
                % args
            )
            return STATUS_WARNING, detail, advice
        detail = _("%(module)s reports an unknown nested value: %(value)s") % args
        return STATUS_INFO, detail, None
    detail = _("Not checked: neither kvm_intel nor kvm_amd is loaded.")
    return STATUS_INFO, detail, None


#########
# IOMMU #
#########


# The vendor ids of /proc/cpuinfo, and the vendor names of the capabilities
# XML (<host><cpu><vendor>), that parse_cpu_vendor() and _cpu_vendor() know
_CPUINFO_VENDORS = {"AuthenticAMD": "amd", "HygonGenuine": "amd", "GenuineIntel": "intel"}
_CAPS_VENDORS = {"AMD": "amd", "Hygon": "amd", "Intel": "intel"}


def parse_cpu_vendor(text):
    """
    The CPU vendor of /proc/cpuinfo ``text`` (its first vendor_id line), or
    of a bare vendor id: "amd" for AuthenticAMD and HygonGenuine, "intel"
    for GenuineIntel, "other" for anything else, None included.
    """
    vendor = (text or "").strip()
    for line in vendor.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "vendor_id":
            vendor = value.strip()
            break
    return _CPUINFO_VENDORS.get(vendor, "other")


def _cpu_vendor(ctx):
    """
    "amd", "intel" or None: from /proc/cpuinfo when host files are read,
    else, or when it names no known vendor, from the capabilities XML
    """
    if ctx.hostfs is not None:
        vendor = parse_cpu_vendor(ctx.hostfs.read_text("/proc/cpuinfo"))
        if vendor != "other":
            return vendor
    return _CAPS_VENDORS.get((_caps_root(ctx.conn).findtext("./host/cpu/vendor") or "").strip())


def _iommu_advice(vendor=None):
    """
    Advice for an IOMMU that is off. ``vendor`` is "intel", "amd" or None
    for a CPU vendor that is not known. AMD needs no kernel parameter:
    amd_iommu=on is not a valid value, so it is never advised.
    """
    if vendor == "intel":
        return _(
            "Enable VT-d in the firmware settings. If the IOMMU stays off, run "
            '"bluevm-host setup-iommu" to add the kernel parameter intel_iommu=on.'
        )
    if vendor == "amd":
        return _(
            'Enable the IOMMU (AMD-Vi) in the firmware settings; "Auto" may not be '
            "enough. AMD systems need no kernel parameter for the IOMMU."
        )
    return _(
        "Enable VT-d (Intel) or AMD-Vi (AMD) in the firmware settings. On Intel "
        'systems, "bluevm-host setup-iommu" adds the kernel parameter intel_iommu=on.'
    )


def parse_interrupt_remapping(text):
    """
    Whether the IOMMU remaps interrupts, from /proc/interrupts ``text``:
    only then the names of interrupt chips start with "IR-". None when the
    text names no chip.
    """
    chips = []
    for line in (text or "").splitlines():
        label, _sep, rest = line.partition(":")
        if not label.strip().isdigit():
            # The header, or a counter that no chip has, such as NMI
            continue
        # After one number for each CPU; "None" and "-" stand for no chip
        chip = next((word for word in rest.split() if not word.isdigit()), "None")
        if chip not in ("None", "-"):
            chips.append(chip)
    return any(chip.startswith("IR-") for chip in chips) if chips else None


def _check_iommu(ctx):
    if ctx.hostfs is not None:
        count = len(ctx.hostfs.listdir("/sys/kernel/iommu_groups"))
        if count:
            if parse_interrupt_remapping(ctx.hostfs.read_text("/proc/interrupts")) is False:
                detail = _("Interrupt remapping is off, so no PCI device can be given to a VM.")
                advice = _(
                    "Update the firmware (BIOS) of the motherboard. If it worked before a kernel "
                    "update, choose the previous kernel in the boot menu."
                )
                return STATUS_ERROR, detail, advice
            detail = ngettext(
                "The kernel reports %(count)d IOMMU group.",
                "The kernel reports %(count)d IOMMU groups.",
                count,
            ) % {"count": count}
            return STATUS_OK, detail, None
        detail = _("The kernel reports no IOMMU groups, so the IOMMU is off.")
        return STATUS_ERROR, detail, _iommu_advice(_cpu_vendor(ctx))

    groups = {info.iommu_group for info in ctx.devices().values() if info.iommu_group is not None}
    if groups:
        detail = ngettext(
            "libvirt reports %(count)d IOMMU group.",
            "libvirt reports %(count)d IOMMU groups.",
            len(groups),
        ) % {"count": len(groups)}
        return STATUS_OK, _sentences(detail, ctx.no_files_reason), None

    node = _caps_root(ctx.conn).find("./host/iommu")
    support = node.get("support") if node is not None else None
    if support == "yes":
        detail = _("libvirt reports that the host has an IOMMU.")
        return STATUS_OK, _sentences(detail, ctx.no_files_reason), None
    if support == "no":
        detail = _("libvirt reports that the IOMMU is off.")
        advice = _iommu_advice(_cpu_vendor(ctx))
        return STATUS_ERROR, _sentences(detail, ctx.no_files_reason), advice
    detail = _("Could not confirm that the IOMMU is on: libvirt reports no IOMMU groups.")
    advice = _iommu_advice(_cpu_vendor(ctx))
    return STATUS_WARNING, _sentences(detail, ctx.no_files_reason), advice


########
# VFIO #
########


def _module_name(modpath):
    """'kernel/drivers/vfio/pci/vfio-pci.ko.zst' -> 'vfio_pci'; None if no module."""
    base = modpath.strip().rsplit("/", 1)[-1]
    for suffix in _MODULE_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)].replace("-", "_")
    return None


def _module_listed(hostfs, path, module):
    """True if the modules.builtin or modules.dep file at path lists module."""
    for line in (hostfs.read_text(path) or "").splitlines():
        if _module_name(line.split(":", 1)[0]) == module:
            return True
    return False


def _check_vfio(ctx):
    hostfs = ctx.hostfs
    if hostfs is None:
        return ctx.not_checked()
    if hostfs.exists("/sys/module/vfio_pci"):
        return STATUS_OK, _("The vfio-pci module is loaded."), None

    advice = _(
        "Install the kernel modules package of your distribution that contains "
        "vfio-pci, or use a kernel built with VFIO support (CONFIG_VFIO_PCI)."
    )
    release = hostfs.read_text("/proc/sys/kernel/osrelease")
    if not release:
        detail = _("vfio-pci is not loaded, and the kernel version could not be read.")
        return STATUS_WARNING, detail, advice
    moddirs = [path % release for path in ("/lib/modules/%s", "/usr/lib/modules/%s")]
    moddirs = [moddir for moddir in moddirs if hostfs.isdir(moddir)]
    if not moddirs:
        detail = _("There are no kernel modules for the running kernel %s.") % release
        advice = _sentences(advice, _("If the kernel was updated, reboot into the new kernel."))
        return STATUS_ERROR, detail, advice

    for moddir in moddirs:
        if _module_listed(hostfs, moddir + "/modules.builtin", "vfio_pci"):
            detail = _("vfio-pci is built into the running kernel %s.") % release
            return STATUS_OK, detail, None
    for moddir in moddirs:
        if _module_listed(hostfs, moddir + "/modules.dep", "vfio_pci"):
            detail = _("The vfio-pci module is available for the running kernel %s.") % release
            return STATUS_OK, detail, None
    detail = _("The vfio-pci module is not available for the running kernel %s.") % release
    return STATUS_ERROR, detail, advice


##############
# Huge pages #
##############


def _format_kib(kib):
    """2048 -> '2 MiB', 1048576 -> '1 GiB'"""
    if kib % _KIB_1G == 0:
        return "%d GiB" % (kib // _KIB_1G)
    if kib % 1024 == 0:
        return "%d MiB" % (kib // 1024)
    return "%d KiB" % kib


def _parse_meminfo(text):
    """{'Hugepagesize': 2048, 'HugePages_Total': 0, ...} from /proc/meminfo"""
    values = {}
    for line in (text or "").splitlines():
        key, sep, rest = line.partition(":")
        fields = rest.split()
        if not sep or not fields:
            continue
        try:
            values[key.strip()] = int(fields[0])
        except ValueError:
            continue
    return values


def _hugepages_advice():
    return _(
        "Use a kernel built with huge page support (CONFIG_HUGETLBFS). blueVM "
        "backs the VM memory with huge pages."
    )


def _gigantic_sentence(supported):
    if supported:
        return _("1 GiB pages are supported.")
    return _("1 GiB pages are not supported.")


def _caps_page_sizes(conn):
    """Sorted page sizes in KiB from <host><cpu><pages> of the capabilities."""
    sizes = set()
    for page in _caps_root(conn).findall("./host/cpu/pages"):
        try:
            size = int(page.get("size"))
        except (TypeError, ValueError):
            continue
        if page.get("unit", "KiB") != "KiB":
            log.debug("Ignoring host page size %s with unit %s", size, page.get("unit"))
            continue
        sizes.add(size)
    return sorted(sizes)


def _hugepages_from_caps(ctx):
    sizes = _caps_page_sizes(ctx.conn)
    if not sizes:
        detail = _("Not checked: libvirt does not report the host page sizes.")
        return STATUS_INFO, _sentences(detail, ctx.no_files_reason), None
    huge = [size for size in sizes if size >= _KIB_2M]
    if not huge:
        detail = _("libvirt reports no huge page sizes.")
        return STATUS_WARNING, _sentences(detail, ctx.no_files_reason), _hugepages_advice()
    detail = ngettext(
        "libvirt reports this huge page size: %(sizes)s.",
        "libvirt reports these huge page sizes: %(sizes)s.",
        len(huge),
    ) % {"sizes": ", ".join(_format_kib(size) for size in huge)}
    # The list already shows 1 GiB when it is there
    gigantic = None if _KIB_1G in huge else _gigantic_sentence(False)
    return STATUS_OK, _sentences(detail, gigantic, ctx.no_files_reason), None


def _check_hugepages(ctx):
    if ctx.hostfs is None:
        return _hugepages_from_caps(ctx)
    meminfo = _parse_meminfo(ctx.hostfs.read_text("/proc/meminfo"))
    size = meminfo.get("Hugepagesize")
    if not size:
        detail = _("The kernel reports no huge page support (no Hugepagesize in /proc/meminfo).")
        return STATUS_WARNING, detail, _hugepages_advice()

    default = _("The default huge page size is %s.") % _format_kib(size)
    # HugePages_Total is the size of the pool. The kernel's HugePages_Rsvd
    # means something else, so do not call these pages "reserved".
    pages = _(
        "Huge pages in the pool: %(total)d, free: %(free)d. A VM backed by "
        "huge pages needs enough free pages of its page size when it starts."
    ) % {
        "total": meminfo.get("HugePages_Total", 0),
        "free": meminfo.get("HugePages_Free", 0),
    }
    gigantic = _gigantic_sentence(
        ctx.hostfs.isdir("/sys/kernel/mm/hugepages/hugepages-%dkB" % _KIB_1G)
    )
    return STATUS_OK, _sentences(default, pages, gigantic), None


###########################
# Firmware, TPM and SPICE #
###########################


def _check_firmware(ctx):
    if not ctx.conn.is_qemu():
        return _not_qemu()
    domcaps = ctx.domcaps()
    if domcaps is None:
        return _no_domcaps()
    update_advice = _(
        "Update libvirt to version 7.2 or later. blueVM lets libvirt select "
        "UEFI firmware with Secure Boot for the VM."
    )
    if not domcaps.os.has_enum("firmware"):
        # libvirt before 5.2 lists firmware files but cannot select one itself
        detail = _(
            "This libvirt cannot select UEFI firmware for a VM by itself, which blueVM needs."
        )
        return STATUS_ERROR, detail, update_advice
    if not domcaps.supports_firmware_efi():
        detail = _("libvirt offers no UEFI firmware for x86_64 q35 KVM guests.")
        advice = _(
            "Install the OVMF (edk2) firmware package of your distribution, for "
            "example edk2-ovmf on Fedora or ovmf on Debian and Ubuntu. Windows 11 "
            "needs UEFI with Secure Boot."
        )
        return STATUS_ERROR, detail, advice
    if not domcaps.os.loader.get_enum("secure").has_value("yes"):
        detail = _("UEFI firmware is available, but none of it supports Secure Boot.")
        advice = _(
            "Install the OVMF (edk2) firmware package of your distribution with "
            "the Secure Boot builds. Windows 11 needs Secure Boot."
        )
        return STATUS_ERROR, detail, advice
    version = ctx.conn.daemon_version()
    # 0 means that the version could not be read
    if version and version < _LIBVIRT_FIRMWARE_FEATURES:
        detail = _(
            "libvirt %(version)s cannot select firmware by its features, so the VM "
            "could get UEFI firmware without Secure Boot."
        ) % {"version": _format_version(version)}
        return STATUS_ERROR, detail, update_advice
    detail = _("UEFI firmware with Secure Boot is available for x86_64 q35 KVM guests.")
    return STATUS_OK, detail, None


def _format_version(version):
    """libvirt's version number 7001000 -> '7.1.0'"""
    return "%d.%d.%d" % (version // 1000000, version // 1000 % 1000, version % 1000)


def _check_tpm(ctx):
    if not ctx.conn.is_qemu():
        return _not_qemu()
    domcaps = ctx.domcaps()
    if domcaps is None:
        return _no_domcaps()
    tpm = domcaps.devices.tpm
    advice = _(
        "Install swtpm with its tools (the swtpm and swtpm-tools packages on "
        "Fedora, Debian and Ubuntu): libvirt needs the swtpm, swtpm_setup and "
        "swtpm_ioctl programs to emulate a TPM. Windows 11 needs TPM 2.0."
    )
    models = [model for model in ("tpm-crb", "tpm-tis") if tpm.get_enum("model").has_value(model)]
    if not models or not tpm.get_enum("backendModel").has_value("emulator"):
        detail = _("libvirt cannot emulate a TPM for x86_64 q35 KVM guests.")
        return STATUS_ERROR, detail, advice
    if not tpm.has_enum("backendVersion"):
        detail = _("libvirt can emulate a TPM, but does not report which TPM versions it supports.")
        return STATUS_WARNING, detail, advice
    if not tpm.get_enum("backendVersion").has_value("2.0"):
        detail = _("libvirt can emulate a TPM, but not TPM 2.0.")
        return STATUS_ERROR, detail, advice
    detail = _("libvirt can emulate a TPM 2.0 (%s).") % ", ".join(models)
    return STATUS_OK, detail, None


def _check_spice(ctx):
    # The blueVM profile gives the VM SPICE graphics and a spicevmc channel,
    # and libvirt refuses to define a VM with devices that QEMU lacks
    if not ctx.conn.is_qemu():
        return _not_qemu()
    domcaps = ctx.domcaps()
    if domcaps is None:
        return _no_domcaps()
    # Both helpers return True when libvirt does not report this information
    graphics = domcaps.supports_graphics_spice()
    channel = domcaps.supports_channel_spicevmc()
    if graphics and channel:
        detail = _("QEMU supports SPICE graphics and the SPICE channel (spicevmc).")
        return STATUS_OK, detail, None
    if not graphics and not channel:
        detail = _("QEMU on this host supports neither SPICE graphics nor the SPICE channel.")
    elif not graphics:
        detail = _("QEMU on this host does not support SPICE graphics.")
    else:
        detail = _("QEMU on this host does not support the SPICE channel (spicevmc).")
    advice = _(
        "Install the SPICE modules of QEMU, for example qemu-ui-spice-core, "
        "qemu-char-spice and qemu-audio-spice on Fedora or qemu-system-modules-spice "
        "on Debian and Ubuntu, then restart libvirt. Looking Glass sends the "
        "keyboard, mouse, clipboard and audio of the VM through SPICE. Some "
        "distributions, such as RHEL 9, build QEMU without SPICE."
    )
    return STATUS_ERROR, detail, advice


########
# GPUs #
########


def _sysfs_driver(hostfs, info):
    """Kernel driver of a PCI device from sysfs, else the one libvirt reports."""
    path = "/sys/bus/pci/devices/%s/driver" % str(info.address)
    return hostfs.readlink_basename(path) or info.driver


def _is_boot_vga(hostfs, gpu):
    """True if the firmware used this GPU for the boot display."""
    return hostfs.read_text("/sys/bus/pci/devices/%s/boot_vga" % str(gpu.address)) == "1"


def _gpu_data_problem(ctx):
    """
    A STATUS_WARNING result when libvirt's PCI data cannot show GPUs at all,
    else None. The GPU checks ask only when they found no GPU, so that a
    missing GPU is reported only when the data could show it.
    """
    devices = ctx.devices()
    if not devices:
        detail = _("libvirt reports no PCI devices, so the GPUs could not be checked.")
        advice = _(
            "Make sure that the node device driver of libvirt is installed and "
            "running, for example the libvirt-daemon-driver-nodedev package and, "
            "with the modular libvirt daemons, virtnodedevd.socket."
        )
        return STATUS_WARNING, detail, advice
    if all(info.pci_class is None for info in devices.values()):
        detail = _(
            "libvirt does not report the class of any PCI device, so the GPUs "
            "could not be identified."
        )
        advice = _("Update libvirt to version 5.2 or later, which reports PCI device classes.")
        return STATUS_WARNING, _sentences(detail, ctx.no_files_reason), advice
    return None


def _check_igpu(ctx):
    gpus = ctx.gpus()
    igpus = [gpu for gpu in gpus if gpu.kind == detect.GPU_IGPU]
    if not igpus:
        data_problem = _gpu_data_problem(ctx)
        if data_problem:
            return data_problem
        detail = _(
            "No Intel or AMD display GPU was found. The host needs its own GPU, "
            "because the NVIDIA GPU goes to the VM."
        )
        advice = _(
            "Use a CPU with integrated graphics, and enable the integrated GPU in "
            "the firmware settings."
        )
        return STATUS_ERROR, detail, advice

    if ctx.hostfs is None:
        lines = [_device_at(gpu.device) for gpu in igpus]
        lines.append(
            _sentences(
                _("Whether the host uses it for its display was not checked."),
                ctx.no_files_reason,
            )
        )
        return STATUS_OK, "\n".join(lines), None

    lines = []
    advice = []
    usable = []
    for gpu in igpus:
        args = _device_args(gpu.device)
        args["driver"] = _sysfs_driver(ctx.hostfs, gpu.device)
        if not args["driver"]:
            lines.append(_("%(device)s at %(address)s has no kernel driver.") % args)
        elif args["driver"] in detect.HOLDING_DRIVERS:
            lines.append(
                _("%(device)s at %(address)s is bound to %(driver)s, so the host cannot use it.")
                % args
            )
        else:
            lines.append(_("%(device)s at %(address)s uses the %(driver)s driver.") % args)
            usable.append(gpu)
    if not usable:
        advice.append(
            _(
                "Make sure the graphics driver of the iGPU (i915 or xe for Intel, "
                "amdgpu for AMD) is installed and not blacklisted, and that the iGPU "
                "is not bound to vfio-pci."
            )
        )

    boot_igpus = [gpu for gpu in igpus if _is_boot_vga(ctx.hostfs, gpu)]
    boot_nvidia = [
        gpu for gpu in gpus if gpu.kind == detect.GPU_NVIDIA and _is_boot_vga(ctx.hostfs, gpu)
    ]
    for gpu in boot_igpus:
        lines.append(_("%(device)s at %(address)s is the boot display.") % _device_args(gpu.device))
    if boot_nvidia and not boot_igpus:
        for gpu in boot_nvidia:
            lines.append(
                _("%(device)s at %(address)s is the boot display instead of the iGPU.")
                % _device_args(gpu.device)
            )
        advice.append(
            _(
                "Make the iGPU the primary display in the firmware settings, and "
                "plug the monitor into a video output of the motherboard."
            )
        )

    if advice:
        return STATUS_WARNING, "\n".join(lines), " ".join(advice)
    return STATUS_OK, "\n".join(lines), None


def _check_nvidia(ctx):
    nvidia = [gpu for gpu in ctx.gpus() if gpu.kind == detect.GPU_NVIDIA]
    if not nvidia:
        data_problem = _gpu_data_problem(ctx)
        if data_problem:
            return data_problem
        detail = _("No NVIDIA GPU was found.")
        advice = _(
            "blueVM passes an NVIDIA GPU to the VM. Check that the card sits "
            "firmly in its PCIe slot, that its power cables are connected, and "
            "that the slot is enabled in the firmware settings."
        )
        return STATUS_ERROR, detail, advice
    return STATUS_OK, "\n".join(_device_at(gpu.device) for gpu in nvidia), None


def _problem_sentence(problem):
    args = {
        "device": _device_name(problem.device),
        "address": str(problem.address),
        "group": problem.group,
        "code": problem.code,
        "driver": problem.device.driver if problem.device else None,
    }
    if problem.code == detect.PROBLEM_FOREIGN and args["driver"]:
        return (
            _(
                "%(device)s at %(address)s shares IOMMU group %(group)s with the GPU "
                "and uses the %(driver)s driver."
            )
            % args
        )
    if problem.code == detect.PROBLEM_FOREIGN:
        return _("%(device)s at %(address)s shares IOMMU group %(group)s with the GPU.") % args
    if problem.code == detect.PROBLEM_NO_DRIVER:
        return (
            _(
                "%(device)s at %(address)s shares IOMMU group %(group)s with the GPU "
                "and has no driver. No host driver may bind it while the VM runs."
            )
            % args
        )
    if problem.code == detect.PROBLEM_UNKNOWN and problem.device is None:
        return (
            _(
                "%(address)s shares IOMMU group %(group)s with the GPU, but libvirt "
                "does not report this device."
            )
            % args
        )
    if problem.code == detect.PROBLEM_UNKNOWN:
        return (
            _(
                "%(device)s at %(address)s shares IOMMU group %(group)s with the GPU, "
                "and its PCI class is unknown."
            )
            % args
        )
    if problem.code == detect.PROBLEM_NO_GROUP:
        return _("%(device)s at %(address)s belongs to the GPU but has no IOMMU group.") % args
    if problem.code == detect.PROBLEM_NO_MEMBERS:
        return _("IOMMU group %(group)s of %(device)s at %(address)s lists no devices.") % args
    return _("%(device)s at %(address)s cannot be passed to the VM (%(code)s).") % args


def _ready_lines(gpu):
    """Detail lines of a GPU whose IOMMU group(s) can go to the VM."""
    groups = sorted({info.iommu_group for info in gpu.functions})
    lines = [
        ngettext(
            "The GPU can be passed to the VM (IOMMU group %(groups)s).",
            "The GPU can be passed to the VM (IOMMU groups %(groups)s).",
            len(groups),
        )
        % {"groups": ", ".join(str(group) for group in groups)},
        _("The VM gets: %s.") % ", ".join(_device_at(info) for info in gpu.functions),
    ]
    roles = [(info, detect.group_peer_role(info)) for info in gpu.group_peers]
    bridges = [info for info, role in roles if role == detect.PEER_BRIDGE]
    if bridges:
        lines.append(
            ngettext(
                "PCI bridge that stays with the host: %(bridges)s.",
                "PCI bridges that stay with the host: %(bridges)s.",
                len(bridges),
            )
            % {"bridges": ", ".join(str(info.address) for info in bridges)}
        )
    for info in [info for info, role in roles if role == detect.PEER_HELD]:
        args = _device_args(info)
        args["driver"] = info.driver
        lines.append(
            _(
                "%(device)s at %(address)s is in the same IOMMU group and is bound "
                "to %(driver)s, so the host does not use it."
            )
            % args
        )
    return lines


def _check_gpu_iommu(gpu):
    if gpu.iommu_status == detect.IOMMU_READY:
        if gpu.has_host_usb:
            return STATUS_WARNING, detect.usb_gpu_reason(), detect.usb_gpu_advice()
        lines = _ready_lines(gpu)
        if not gpu.problems:
            return STATUS_OK, "\n".join(lines), None
        # Problems that do not block passthrough, such as a group member
        # without a driver
        lines += [_problem_sentence(problem) for problem in gpu.problems]
        advice = ngettext(
            "Leave this device without a driver while the VM runs. If the host "
            "needs it, try another PCIe slot for the GPU, preferably one wired "
            "to the CPU.",
            "Leave these devices without a driver while the VM runs. If the host "
            "needs one of them, try another PCIe slot for the GPU, preferably one "
            "wired to the CPU.",
            len(gpu.problems),
        )
        return STATUS_WARNING, "\n".join(lines), advice

    if gpu.iommu_status == detect.IOMMU_PROBLEM:
        detail = "\n".join(_problem_sentence(problem) for problem in gpu.problems)
        advice = _(
            "Try another PCIe slot, preferably one wired to the CPU, or check the "
            "PCIe options in the firmware settings. blueVM does not support the ACS "
            "override patch, because it breaks the isolation that the IOMMU provides."
        )
        return STATUS_ERROR, detail, advice

    detail = _("The GPU is in no IOMMU group, so the IOMMU is off.")
    return STATUS_ERROR, detail, _iommu_advice()


##############
# Public API #
##############


def _run_check(check_id, title, func, *args):
    """Run one check. An unexpected error becomes a STATUS_WARNING result."""
    try:
        status, detail, advice = func(*args)
    except Exception as e:
        log.debug("Host check %s failed", check_id, exc_info=True)
        status, detail, advice = STATUS_WARNING, _("The check failed: %s") % e, None
    log.debug("Host check %s: %s", check_id, status)
    return CheckResult(check_id, status, title, detail, advice)


def run_host_checks(conn, hostfs=None):
    """
    Run the Host Checks on ``conn`` and return a list of CheckResult in
    this order: kvm, nested, iommu, vfio, hugepages, firmware, tpm, spice,
    igpu, nvidia, then one "gpu-iommu:<address>" result per NVIDIA GPU.

    ``conn`` is a VirtinstConnection, or virt-manager's vmmConnection,
    whose backend is used. ``hostfs`` is the HostFS to read host files
    from; when it is None the local-host policy decides (see the module
    docstring). A check that fails unexpectedly gives a STATUS_WARNING
    result instead of an exception.

    No GTK. It blocks on libvirt calls and file reads, so a UI should call
    it from a worker thread.
    """
    ctx = _Context(connection_backend(conn), hostfs)
    results = [
        _run_check(CHECK_KVM, _("KVM virtualization"), _check_kvm, ctx),
        _run_check(CHECK_NESTED, _("Nested virtualization"), _check_nested, ctx),
        _run_check(CHECK_IOMMU, _("IOMMU"), _check_iommu, ctx),
        _run_check(CHECK_VFIO, _("VFIO driver (vfio-pci)"), _check_vfio, ctx),
        _run_check(CHECK_HUGEPAGES, _("Huge pages"), _check_hugepages, ctx),
        _run_check(CHECK_FIRMWARE, _("UEFI firmware with Secure Boot"), _check_firmware, ctx),
        _run_check(CHECK_TPM, _("TPM 2.0 emulation"), _check_tpm, ctx),
        _run_check(CHECK_SPICE, _("SPICE for Looking Glass"), _check_spice, ctx),
        _run_check(CHECK_IGPU, _("Host GPU (iGPU)"), _check_igpu, ctx),
        _run_check(CHECK_NVIDIA, _("NVIDIA GPU"), _check_nvidia, ctx),
    ]
    for gpu in ctx.detected_gpus():
        if gpu.kind != detect.GPU_NVIDIA:
            continue
        title = _("IOMMU group of %(device)s at %(address)s") % _device_args(gpu.device)
        check_id = CHECK_GPU_IOMMU_PREFIX + str(gpu.address)
        results.append(_run_check(check_id, title, _check_gpu_iommu, gpu))
    return results


def status_text(status):
    """Translated name of a STATUS_* value, for example for screen readers."""
    texts = {
        STATUS_OK: _("OK"),
        STATUS_WARNING: _("Warning"),
        STATUS_ERROR: _("Error"),
        STATUS_INFO: _("Information"),
    }
    return texts.get(status, status)


def summarize(results):
    """
    (status, text) that sums up a list of CheckResult, for example for the
    status line of the Host Check page. The status is the worst one:
    STATUS_ERROR, STATUS_WARNING, then STATUS_INFO when a check could not
    be completed (it was not run, or its value is unknown); the text names
    these checks. STATUS_OK and "No problems found." only when every check
    passed or is a note.
    """
    errors = warnings = 0
    incomplete = []
    for res in results:
        if res.status == STATUS_ERROR:
            errors += 1
        elif res.status == STATUS_WARNING:
            warnings += 1
        elif res.status != STATUS_OK and not res.note:
            incomplete.append(res.title)

    sentences = []
    if errors:
        sentences.append(
            ngettext("%(count)d check failed.", "%(count)d checks failed.", errors)
            % {"count": errors}
        )
    if warnings:
        sentences.append(
            ngettext("%(count)d check has a warning.", "%(count)d checks have warnings.", warnings)
            % {"count": warnings}
        )

    unknown = {"count": len(incomplete), "checks": ", ".join(incomplete)}
    if errors or warnings:
        status = STATUS_ERROR if errors else STATUS_WARNING
        if incomplete:
            sentences.append(
                ngettext(
                    "%(count)d check could not be completed: %(checks)s.",
                    "%(count)d checks could not be completed: %(checks)s.",
                    len(incomplete),
                )
                % unknown
            )
    elif incomplete:
        status = STATUS_INFO
        sentences.append(
            ngettext(
                "No problems found, but %(count)d check could not be completed: %(checks)s.",
                "No problems found, but %(count)d checks could not be completed: %(checks)s.",
                len(incomplete),
            )
            % unknown
        )
    else:
        status = STATUS_OK
        sentences.append(_("No problems found."))
    return status, " ".join(sentences)
