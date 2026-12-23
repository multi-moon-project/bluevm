# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
RAM and CPU plan of the blueVM Windows VM, following the "Pembagian
resource" rules of docs/ARSITEKTUR.md.

With GPU passthrough all VM memory stays locked in host RAM, so the split
is fixed: the VM gets hugepages, the host keeps the rest. CPUs are split by
whole physical cores: the VM gets whole cores (SMT siblings together), the
host and QEMU's emulator threads keep at least one whole core.
"""

from . import qemuhook
from .cpulist import format_cpulist

PROFILE_DEFAULT = "default"
PROFILE_BALANCED = "balanced"
PROFILE_VM_GIB = {
    PROFILE_DEFAULT: 24,
    PROFILE_BALANCED: 16,
}

HUGEPAGE_2M_KIB = 2048
HUGEPAGE_1G_KIB = 1048576

_GIB_KIB = 1024 * 1024

# Memory the host keeps, from the hook that can refuse each start: below the
# minimum the plan fails, below the recommended size it gets a warning
HOST_MIN_GIB = qemuhook.HOST_MIN_KIB // _GIB_KIB
HOST_RECOMMENDED_GIB = qemuhook.HOST_RECOMMENDED_KIB // _GIB_KIB

STRATEGY_HYBRID = "hybrid"
STRATEGY_L3 = "l3"
STRATEGY_DEFAULT = "default"
_STRATEGIES = (STRATEGY_HYBRID, STRATEGY_L3, STRATEGY_DEFAULT)


def _is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _gib_text(kib):
    # Rounded down to a tenth, so the text never shows more memory than
    # there is: 5.99 GiB must not read as the recommended 6 GiB
    return "%d.%d" % divmod(kib * 10 // _GIB_KIB, 10)


class MemoryPlan:
    """
    Memory split between the VM and the host, all sizes in KiB.
    ``host_total_kib`` and ``host_kib`` are None when the host memory size
    is unknown. ``warnings`` holds translated messages.
    """

    def __init__(self, profile, vm_kib, hugepage_kib, host_total_kib=None):
        self.profile = profile
        self.vm_kib = vm_kib
        self.hugepage_kib = hugepage_kib
        self.hugepage_count = vm_kib // hugepage_kib
        self.host_total_kib = host_total_kib
        self.host_kib = None if host_total_kib is None else host_total_kib - vm_kib
        self.warnings = []

    def __repr__(self):
        return "<MemoryPlan profile=%s vm_kib=%s pages=%sx%sKiB host_kib=%s>" % (
            self.profile,
            self.vm_kib,
            self.hugepage_count,
            self.hugepage_kib,
            self.host_kib,
        )

    @property
    def vm_gib(self):
        """VM memory in whole GiB"""
        return self.vm_kib // _GIB_KIB


def max_vm_gib(host_total_kib, overhead_kib=qemuhook.QEMU_OVERHEAD_KIB):
    """
    The most memory, in whole GiB, that a VM can have on a host with
    ``host_total_kib``: qemuhook.capacity() refuses to start a larger one.
    ``overhead_kib`` is what QEMU needs on top, see qemuhook.overhead_kib().
    """
    return max(0, host_total_kib - qemuhook.HOST_MIN_KIB - overhead_kib) // _GIB_KIB


def plan_memory(
    profile=PROFILE_DEFAULT,
    vm_gib=None,
    hugepage_kib=HUGEPAGE_2M_KIB,
    host_total_kib=None,
    overhead_kib=qemuhook.QEMU_OVERHEAD_KIB,
):
    """
    Plan the VM memory for ``profile`` (24 GiB default, 16 GiB balanced),
    or ``vm_gib`` GiB when given. ``hugepage_kib`` picks 2 MiB or 1 GiB
    pages. ``host_total_kib`` is the host memory size in KiB; None or 0
    means unknown. Raises ValueError for bad arguments and for more than
    max_vm_gib(), which gets ``overhead_kib``.
    """
    if profile not in PROFILE_VM_GIB:
        raise ValueError(_("Unknown memory profile '%s'") % profile)
    if vm_gib is None:
        vm_gib = PROFILE_VM_GIB[profile]
    elif not _is_positive_int(vm_gib):
        raise ValueError(
            _("Invalid VM memory size '%s': use a whole number of GiB greater than zero") % vm_gib
        )
    if hugepage_kib not in (HUGEPAGE_2M_KIB, HUGEPAGE_1G_KIB):
        raise ValueError(_("Unsupported hugepage size: %s KiB") % hugepage_kib)

    plan = MemoryPlan(profile, vm_gib * _GIB_KIB, hugepage_kib, host_total_kib or None)
    if plan.host_kib is None:
        return plan

    max_gib = max_vm_gib(plan.host_total_kib, overhead_kib)
    if vm_gib > max_gib:
        msg = _(
            "The host has %(total)s GiB of memory. %(vm)d GiB for the VM and about %(qemu)d MiB "
            "for QEMU would leave it less than the %(min)d GiB it needs."
        ) % {
            "total": _gib_text(plan.host_total_kib),
            "vm": vm_gib,
            "qemu": overhead_kib // 1024,
            "min": HOST_MIN_GIB,
        }
        if max_gib:
            msg += " " + _("Choose %(max)d GiB or less.") % {"max": max_gib}
        raise ValueError(msg)
    if plan.host_kib < HOST_RECOMMENDED_GIB * _GIB_KIB:
        plan.warnings.append(
            _(
                "The host keeps only %(host)s GiB of memory. At least %(recommended)d GiB "
                "is recommended for the desktop, QEMU and Looking Glass."
            )
            % {"host": _gib_text(plan.host_kib), "recommended": HOST_RECOMMENDED_GIB}
        )
    return plan


class CPUPlan:
    """
    CPU split between the VM and the host.

    ``vm_cores`` are the PhysicalCore objects given to the VM, sorted by
    their first CPU, and ``host_cpus`` the sorted CPU ids the host keeps
    (also used for QEMU's emulator threads). The pins and the guest
    topology are derived from ``vm_cores``: ``pins`` maps consecutive vCPUs
    to the CPUs of each core in ascending order, so the SMT siblings of a
    host core become the threads of one guest core. ``warnings`` holds
    translated messages.
    """

    def __init__(self, strategy, vm_cores, host_cpus):
        self.strategy = strategy
        self.vm_cores = sorted(vm_cores, key=lambda core: core.first_cpu)
        self.host_cpus = sorted(host_cpus)
        self.warnings = []

        self.pins = []
        for core in self.vm_cores:
            for cpu in core.cpus:
                self.pins.append((len(self.pins), cpu))

        self.sockets = 1
        self.dies = 1
        thread_counts = {core.threads for core in self.vm_cores}
        if len(thread_counts) > 1:
            # The guest topology needs equal cores: give up on SMT threads
            self.cores = len(self.pins)
            self.threads = 1
            self.warnings.append(
                _(
                    "The VM cores have different numbers of threads, so the guest "
                    "sees each vCPU as a separate core."
                )
            )
        else:
            self.cores = len(self.vm_cores)
            self.threads = thread_counts.pop() if thread_counts else 1

        if len({core.socket_id for core in self.vm_cores}) > 1:
            self.warnings.append(
                _(
                    "The VM cores are on more than one CPU socket. The guest sees a single "
                    "socket, and memory access across sockets is slower."
                )
            )

    def __repr__(self):
        return "<CPUPlan strategy=%s vm=%s host=%s topology=%s/%s/%s/%s>" % (
            self.strategy,
            format_cpulist(self.vm_cpus),
            self.emulator_cpuset,
            self.sockets,
            self.dies,
            self.cores,
            self.threads,
        )

    @property
    def vcpus(self):
        """Number of vCPUs"""
        return len(self.pins)

    @property
    def vm_cpus(self):
        """Sorted host CPU ids pinned to the VM"""
        return sorted(cpu for ignore, cpu in self.pins)

    @property
    def emulator_cpuset(self):
        """CPU list for <emulatorpin cpuset>: the CPUs the host keeps"""
        return format_cpulist(self.host_cpus)


def _cores_within(cores, cpus):
    cpus = set(cpus)
    return [core for core in cores if cpus.issuperset(core.cpus)]


def _auto_strategy(topology):
    """The strategy docs/ARSITEKTUR.md gives ``topology``"""
    if topology.is_hybrid:
        return STRATEGY_HYBRID
    # Several L3 domains: the CCDs of AMD Zen 3 and later, or the sockets
    # of a multi-socket host. On AMD Zen to Zen 2 every L3 belongs to a
    # core complex (CCX) and one die holds two of them: no split there.
    if len(topology.l3_banks) >= 2 and not topology.l3_per_ccx:
        return STRATEGY_L3
    return STRATEGY_DEFAULT


def _check_strategy(topology, strategy):
    if strategy not in _STRATEGIES:
        raise ValueError(_("Unknown CPU strategy '%s'") % strategy)
    if strategy == STRATEGY_HYBRID and not topology.is_hybrid:
        raise ValueError(_("The host CPU has no known P-cores and E-cores."))
    if strategy == STRATEGY_L3 and len(topology.l3_banks) < 2:
        raise ValueError(
            _(
                "The host CPU does not have two or more L3 caches to split between "
                "the VM and the host."
            )
        )


def _vm_candidates(topology, strategy):
    """Return the cores the VM may use with ``strategy``"""
    cores = topology.cores
    if strategy == STRATEGY_HYBRID:
        # Intel hybrid: VM on the P-cores, host on the E-cores
        return _cores_within(cores, topology.p_cpus)

    if strategy == STRATEGY_L3:
        # VM on the largest L3 (3D V-Cache). On a tie prefer the bank
        # without CPU 0, then the lowest bank id.
        banks = topology.l3_banks
        largest = max(bank.size_kib for bank in banks)
        bank = min(
            (bank for bank in banks if bank.size_kib == largest),
            key=lambda bank: (0 in bank.cpus, bank.id),
        )
        return _cores_within(cores, bank.cpus)

    # The host keeps the core of CPU 0: cores are sorted by first CPU, so
    # that is the first core (the lowest-numbered one if CPU 0 is offline)
    return cores[1:]


def plan_cpus(topology, max_vm_cores=None, strategy=None):
    """
    Split the physical cores of ``topology`` (a HostTopology) between the
    VM and the host, following docs/ARSITEKTUR.md. The strategy is:

    - STRATEGY_HYBRID on an Intel hybrid CPU: the VM gets the P-cores, the
      host the E-cores.
    - STRATEGY_L3 with two or more L3 domains (the CCDs of AMD Zen 3 and
      later, or the sockets of a multi-socket host): the VM gets the cores
      of the largest L3 (3D V-Cache), on a tie the one without CPU 0, then
      the lowest bank id; the host keeps the other L3 domains. On AMD Zen,
      Zen+ and Zen 2 every L3 belongs to a core complex (CCX) of one die,
      so the default applies there. When the capabilities do not report
      the CPU family (no <signature>), every L3 bank counts as a domain.
    - STRATEGY_DEFAULT otherwise: the host keeps the core of CPU 0 and the
      VM gets the other cores.

    ``strategy`` forces one of them instead, for example STRATEGY_DEFAULT
    to give the VM every core but one on a host with several L3 caches.
    ``max_vm_cores`` limits the VM to that many cores: it keeps the
    candidate cores with the highest CPU numbers and the rest goes back to
    the host. Raises ValueError when the topology is unknown or has fewer
    than 2 physical cores, for an invalid ``max_vm_cores`` or a
    ``strategy`` the host does not support, and when the VM or the host
    would get no whole core.
    """
    cores = topology.cores
    if not topology.cpus:
        raise ValueError(
            _(
                "The connection does not report the host CPU topology, so blueVM cannot "
                "plan the CPU split."
            )
        )
    if len(cores) < 2:
        msg = ngettext(
            "The host has %(cores)d physical CPU core. blueVM needs at least 2: "
            "one for the host and one for the VM.",
            "The host has %(cores)d physical CPU cores. blueVM needs at least 2: "
            "one for the host and one for the VM.",
            len(cores),
        ) % {"cores": len(cores)}
        raise ValueError(msg)
    if max_vm_cores is not None and not _is_positive_int(max_vm_cores):
        raise ValueError(_("Invalid number of VM cores '%s'") % max_vm_cores)
    if strategy is None:
        strategy = _auto_strategy(topology)
    else:
        _check_strategy(topology, strategy)

    vm_cores = _vm_candidates(topology, strategy)
    if max_vm_cores is not None:
        vm_cores = vm_cores[-max_vm_cores:]
    if not vm_cores:
        raise ValueError(_("No physical CPU core is left for the VM."))

    host_cores = [core for core in cores if core not in vm_cores]
    if not host_cores:
        raise ValueError(
            _("The host must keep at least one whole physical CPU core. Give the VM fewer cores.")
        )

    plan = CPUPlan(strategy, vm_cores, [cpu for core in host_cores for cpu in core.cpus])
    if not topology.cores_reported:
        plan.warnings.append(
            _(
                "The host does not report which CPUs share a physical core, so each CPU "
                "is treated as a separate core."
            )
        )
    if not topology.hybrid_checked and topology.vendor == "Intel" and not topology.is_hybrid:
        # Without SMT a hybrid CPU's cores all look alike in the capabilities
        plan.warnings.append(
            _(
                "blueVM cannot read which CPUs are P-cores and which are E-cores over this "
                "connection, so on a hybrid Intel CPU the VM may get both kinds of cores."
            )
        )
    return plan
