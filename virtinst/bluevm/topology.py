# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Host CPU topology for blueVM CPU planning.

The layout comes from the libvirt host capabilities XML (<host><topology>
and <host><cache>), which upstream's Capabilities class does not model.
On Intel hybrid CPUs the split between performance (P) and efficiency (E)
cores is not in the capabilities, so it is read from sysfs.
"""

import xml.etree.ElementTree as ET

from ..logger import log
from .cpulist import format_cpulist, parse_cpulist
from .hostfs import local_hostfs

_P_CPUS_PATH = "/sys/devices/cpu_core/cpus"
_E_CPUS_PATH = "/sys/devices/cpu_atom/cpus"

# (vendor, CPUID family) of the CPUs whose L3 cache belongs to a core
# complex (CCX) of at most 4 cores, so that one die holds two L3 caches:
# AMD Zen, Zen+ and Zen 2 (family 17h). From Zen 3 (family 19h) on, a CCD
# has a single L3.
_CCX_L3_FAMILIES = frozenset([("AMD", 0x17)])

# Units of <bank size='...' unit='...'>, in bytes. No unit means bytes.
_UNIT_BYTES = {
    "B": 1,
    "bytes": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
}


class HostCPU:
    """
    One logical CPU of <host><topology>. The ids are ints or None when
    libvirt does not report them. ``siblings`` is a sorted tuple with the
    SMT threads of the CPU's physical core (the CPU itself included), or
    () when it is not reported.
    """

    def __init__(
        self, cpu_id, socket_id=None, die_id=None, cluster_id=None, core_id=None, siblings=()
    ):
        self.id = cpu_id
        self.socket_id = socket_id
        self.die_id = die_id
        self.cluster_id = cluster_id
        self.core_id = core_id
        self.siblings = tuple(sorted(set(siblings)))

    def __repr__(self):
        return "<HostCPU id=%s socket=%s core=%s siblings=%s>" % (
            self.id,
            self.socket_id,
            self.core_id,
            format_cpulist(self.siblings),
        )


class PhysicalCore:
    """
    One physical CPU core: its logical CPUs (SMT threads) as a sorted
    tuple, plus the socket and die it belongs to.
    """

    def __init__(self, cpus, socket_id=None, die_id=None):
        self.cpus = tuple(sorted(set(cpus)))
        self.socket_id = socket_id
        self.die_id = die_id

    def __repr__(self):
        return "<PhysicalCore cpus=%s socket=%s>" % (format_cpulist(self.cpus), self.socket_id)

    @property
    def threads(self):
        """Number of logical CPUs (SMT threads) of the core"""
        return len(self.cpus)

    @property
    def first_cpu(self):
        """Lowest logical CPU id of the core"""
        return self.cpus[0]


class CacheBank:
    """
    One <host><cache><bank>: ``size_kib`` is the size converted to KiB and
    ``cpus`` the sorted tuple of the logical CPUs that share the cache.
    """

    def __init__(self, bank_id, level, cache_type, size_kib, cpus):
        self.id = bank_id
        self.level = level
        self.type = cache_type
        self.size_kib = size_kib
        self.cpus = tuple(sorted(set(cpus)))

    def __repr__(self):
        return "<CacheBank id=%s level=%s size_kib=%s cpus=%s>" % (
            self.id,
            self.level,
            self.size_kib,
            format_cpulist(self.cpus),
        )


def _has_core_info(cpu):
    return bool(cpu.siblings) or cpu.core_id is not None


def _core_key(cpu):
    if cpu.siblings:
        return ("siblings", frozenset(cpu.siblings))
    return ("core", cpu.socket_id, cpu.die_id, cpu.cluster_id, cpu.core_id)


def _group_cores(cpus):
    groups = {}
    for cpu in cpus:
        if _has_core_info(cpu):
            groups.setdefault(_core_key(cpu), []).append(cpu)
    cores = [
        PhysicalCore([cpu.id for cpu in group], group[0].socket_id, group[0].die_id)
        for group in groups.values()
    ]
    return sorted(cores, key=lambda core: core.first_cpu)


class HostTopology:
    """
    Logical CPUs, physical cores and cache banks of the host.

    ``cpus`` lists every CPU of the capabilities sorted by id. ``cores``
    holds the physical cores sorted by their first CPU: CPUs are grouped by
    their SMT siblings, else by socket, die, cluster and core id. libvirt
    on Linux lists only the online CPUs, each with its siblings and core.
    A bare <cpu id='N'/> (test-driver files, hand-written capabilities or a
    very old libvirt) carries no core information: such a CPU belongs to no
    core when other CPUs report theirs. When no CPU reports its core, every
    CPU is a core of its own and ``cores_reported`` is False.

    ``vendor`` is the host CPU vendor as libvirt names it ("Intel", "AMD")
    and ``family`` the CPUID family of its <signature>, or None when the
    capabilities do not report them. ``p_cpus`` and ``e_cpus`` are
    frozensets with the P-core and E-core CPUs of an Intel hybrid host, or
    None. ``hybrid_checked`` is False when those lists could not be read
    (a remote or test connection), so a hybrid CPU may look uniform.
    """

    def __init__(
        self,
        cpus,
        cache_banks=(),
        p_cpus=None,
        e_cpus=None,
        vendor=None,
        family=None,
        hybrid_checked=True,
    ):
        self.cpus = sorted(cpus, key=lambda cpu: cpu.id)
        self.cache_banks = list(cache_banks)
        self.p_cpus = None if p_cpus is None else frozenset(p_cpus)
        self.e_cpus = None if e_cpus is None else frozenset(e_cpus)
        self.vendor = vendor
        self.family = family
        self.hybrid_checked = hybrid_checked
        self.cores_reported = any(_has_core_info(cpu) for cpu in self.cpus)
        if self.cores_reported:
            self.cores = _group_cores(self.cpus)
        else:
            self.cores = [PhysicalCore([cpu.id], cpu.socket_id, cpu.die_id) for cpu in self.cpus]

    def __repr__(self):
        return "<HostTopology cpus=%s cores=%d hybrid=%s>" % (
            format_cpulist(self.online_cpus),
            len(self.cores),
            self.is_hybrid,
        )

    @property
    def l3_banks(self):
        """Level 3 cache banks sorted by id"""
        return sorted((bank for bank in self.cache_banks if bank.level == 3), key=lambda b: b.id)

    @property
    def l3_per_ccx(self):
        """
        True when each L3 bank belongs to one core complex (CCX) rather
        than to a whole die or socket: AMD Zen, Zen+ and Zen 2 (family
        17h), where one die holds two L3 banks. False when the CPU family
        is not reported.
        """
        return (self.vendor, self.family) in _CCX_L3_FAMILIES

    @property
    def is_hybrid(self):
        """True when both P-core and E-core CPUs are known"""
        return bool(self.p_cpus) and bool(self.e_cpus)

    @property
    def online_cpus(self):
        """Sorted ids of the CPUs that belong to a physical core"""
        return sorted(cpu for core in self.cores for cpu in core.cpus)

    @classmethod
    def from_caps_xml(cls, xml, p_cpus=None, e_cpus=None, hybrid_checked=True):
        """
        Build the topology from a libvirt capabilities XML string, with the
        Intel hybrid lists ``p_cpus`` and ``e_cpus`` when known; pass
        ``hybrid_checked=False`` when they could not be read. Raises
        ValueError for malformed numbers or CPU lists.
        """
        root = ET.fromstring(xml)
        cpus = []
        for node in root.findall("./host/topology/cells/cell/cpus/cpu"):
            cpus.append(
                HostCPU(
                    _int_attr(node, "id", required=True),
                    socket_id=_int_attr(node, "socket_id"),
                    die_id=_int_attr(node, "die_id"),
                    cluster_id=_int_attr(node, "cluster_id"),
                    core_id=_int_attr(node, "core_id"),
                    siblings=parse_cpulist(node.get("siblings")),
                )
            )
        banks = []
        for node in root.findall("./host/cache/bank"):
            banks.append(
                CacheBank(
                    _int_attr(node, "id", required=True),
                    _int_attr(node, "level", required=True),
                    node.get("type"),
                    _size_kib(node),
                    parse_cpulist(node.get("cpus")),
                )
            )
        signature = root.find("./host/cpu/signature")
        return cls(
            cpus,
            banks,
            p_cpus=p_cpus,
            e_cpus=e_cpus,
            vendor=(root.findtext("./host/cpu/vendor") or "").strip() or None,
            family=None if signature is None else _int_attr(signature, "family"),
            hybrid_checked=hybrid_checked,
        )

    @classmethod
    def from_conn(cls, conn, hostfs=None):
        """
        Build the topology of the host behind ``conn`` (a virtinst
        connection or a virt-manager vmmConnection) from its cached
        capabilities. The Intel hybrid lists are read from ``hostfs`` when
        given, else as blueVM's local-host policy (hostfs.local_hostfs())
        allows: from the real host only for a local connection that is not
        a libvirt test driver. Otherwise ``hybrid_checked`` is False.
        """
        hostfs = local_hostfs(conn, hostfs)
        p_cpus = e_cpus = None
        if hostfs is not None:
            p_cpus, e_cpus = read_hybrid_cpus(hostfs)
        return cls.from_caps_xml(
            conn.caps.get_xml(), p_cpus=p_cpus, e_cpus=e_cpus, hybrid_checked=hostfs is not None
        )


def _int_attr(node, name, required=False):
    value = node.get(name)
    if value is None and not required:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        msg = _("Invalid value '%(value)s' for '%(name)s' in the host capabilities") % {
            "value": value,
            "name": name,
        }
        raise ValueError(msg) from None


def _size_kib(node):
    size = _int_attr(node, "size", required=True)
    unit = node.get("unit", "B")
    if unit not in _UNIT_BYTES:
        raise ValueError(_("Unknown cache size unit '%s' in the host capabilities") % unit)
    return size * _UNIT_BYTES[unit] // 1024


def read_hybrid_cpus(hostfs):
    """
    Return (p_cpus, e_cpus) of an Intel hybrid host as frozensets, read from
    /sys/devices/cpu_core/cpus and /sys/devices/cpu_atom/cpus through
    ``hostfs``. Returns (None, None) when either list is missing, empty or
    unreadable, which is the case on every non-hybrid CPU.
    """
    lists = []
    for path in (_P_CPUS_PATH, _E_CPUS_PATH):
        text = hostfs.read_text(path)
        try:
            cpus = frozenset(parse_cpulist(text))
        except ValueError:
            log.debug("Ignoring invalid CPU list %r in %s", text, path)
            cpus = frozenset()
        if not cpus:
            return None, None
        lists.append(cpus)
    return lists[0], lists[1]
