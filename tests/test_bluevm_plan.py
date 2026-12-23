# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import os
import re
import xml.etree.ElementTree as ET

import pytest

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

from virtinst.bluevm import hostfs as hostfsmod
from virtinst.bluevm import qemuhook
from virtinst.bluevm import topology as topomod
from virtinst.bluevm.cpulist import format_cpulist
from virtinst.bluevm.hostfs import HostFS
from virtinst.bluevm.plan import (
    HOST_MIN_GIB,
    HOST_RECOMMENDED_GIB,
    HUGEPAGE_1G_KIB,
    HUGEPAGE_2M_KIB,
    PROFILE_BALANCED,
    PROFILE_DEFAULT,
    PROFILE_VM_GIB,
    STRATEGY_DEFAULT,
    STRATEGY_HYBRID,
    STRATEGY_L3,
    CPUPlan,
    max_vm_gib,
    plan_cpus,
    plan_memory,
)
from virtinst.bluevm.topology import (
    CacheBank,
    HostCPU,
    HostTopology,
    PhysicalCore,
    read_hybrid_cpus,
)

CAPSDIR = os.path.join(utils.DATADIR, "bluevm", "caps")
UPSTREAM_CAPSDIR = os.path.join(utils.DATADIR, "capabilities")

GIB = 1024 * 1024  # in KiB
# MemTotal of the synthetic 32 GB hosts: about 31 GiB
MEMTOTAL_32G = 32559108


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _topo(name, **kwargs):
    return HostTopology.from_caps_xml(_read(os.path.join(CAPSDIR, name)), **kwargs)


def _upstream_topo(name):
    return HostTopology.from_caps_xml(_read(os.path.join(UPSTREAM_CAPSDIR, name)))


def _caps_uri(name, extra=""):
    # Test driver connection that reports one of our caps files
    return utils.URIs.test_empty + extra + ",caps=" + os.path.join(CAPSDIR, name)


def _caps_xml(cpus, host_cpu="", cache=""):
    """
    Capabilities XML with ``host_cpu`` inside <host><cpu>, the <cpu>
    elements ``cpus`` in one NUMA cell and ``cache`` inside <host><cache>
    """
    cpus = list(cpus)
    return (
        "<capabilities><host><cpu><arch>x86_64</arch>%s</cpu>"
        "<topology><cells num='1'><cell id='0'><cpus num='%d'>%s</cpus></cell></cells>"
        "</topology><cache>%s</cache></host></capabilities>"
        % (host_cpu, len(cpus), "".join(cpus), cache)
    )


def _amd_caps_xml(ncores, l3_cpus, l3_mib, family, model):
    """
    One-socket AMD CPU with SMT siblings N and N+ncores, the CPUID
    ``family`` and ``model``, and one L3 bank of ``l3_mib`` MiB for each
    CPU list in ``l3_cpus``
    """
    cpus = []
    for cpu in range(2 * ncores):
        core = cpu % ncores
        cpus.append(
            "<cpu id='%d' socket_id='0' die_id='0' cluster_id='%d' core_id='%d' siblings='%d,%d'/>"
            % (cpu, core, core, core, core + ncores)
        )
    banks = "".join(
        "<bank id='%d' level='3' type='both' size='%d' unit='MiB' cpus='%s'/>"
        % (bank, l3_mib, text)
        for bank, text in enumerate(l3_cpus)
    )
    host_cpu = "<vendor>AMD</vendor><signature family='%d' model='%d' stepping='0'/>" % (
        family,
        model,
    )
    return _caps_xml(cpus, host_cpu, banks)


def _fake_sysfs(tmp_path, p_text="0-15\n", e_text="16-31\n"):
    """Fake Intel hybrid sysfs tree, matching intel-hybrid-8p16e.xml"""
    for pmu, text in (("cpu_core", p_text), ("cpu_atom", e_text)):
        if text is None:
            continue
        pmudir = tmp_path / "sys" / "devices" / pmu
        pmudir.mkdir(parents=True)
        (pmudir / "cpus").write_text(text)
    return HostFS(str(tmp_path))


def _core_cpus(cores):
    return [core.cpus for core in cores]


def _guest_topology(plan):
    return (plan.sockets, plan.dies, plan.cores, plan.threads)


def _check_plan(plan, topo):
    """Rules every CPU plan must follow (docs/ARSITEKTUR.md, CPU)"""
    vm_cpus = set(plan.vm_cpus)
    host_cpus = set(plan.host_cpus)
    assert not vm_cpus & host_cpus
    assert vm_cpus | host_cpus == set(topo.online_cpus)
    assert plan.vm_cores

    # Whole physical cores on both sides, and the host keeps at least one
    for core in topo.cores:
        assert set(core.cpus) <= vm_cpus or set(core.cpus) <= host_cpus
    assert [core for core in topo.cores if set(core.cpus) <= host_cpus]

    # Consecutive vCPUs, every VM CPU pinned once
    assert [vcpu for vcpu, ignore in plan.pins] == list(range(plan.vcpus))
    assert len(vm_cpus) == plan.vcpus

    # The guest topology matches the pins: each guest core is exactly the
    # SMT siblings of one host core
    assert plan.sockets * plan.dies * plan.cores * plan.threads == plan.vcpus
    core_of = {cpu: core for core in topo.cores for cpu in core.cpus}
    for first in range(0, plan.vcpus, plan.threads):
        cpus = tuple(cpu for ignore, cpu in plan.pins[first : first + plan.threads])
        if plan.threads > 1:
            assert cpus == core_of[cpus[0]].cpus
    assert plan.emulator_cpuset == format_cpulist(plan.host_cpus)


############
# Topology #
############


def test_bluevm_topology_intel_8c16t():
    topo = _topo("intel-8c16t.xml")
    assert [cpu.id for cpu in topo.cpus] == list(range(16))
    cpu = topo.cpus[11]
    assert (cpu.socket_id, cpu.die_id, cpu.cluster_id, cpu.core_id) == (0, 0, 3, 3)
    assert cpu.siblings == (3, 11)
    assert "siblings=3,11" in repr(cpu)

    assert _core_cpus(topo.cores) == [(n, n + 8) for n in range(8)]
    core = topo.cores[2]
    assert (core.threads, core.first_cpu, core.socket_id, core.die_id) == (2, 2, 0, 0)
    assert "cpus=2,10" in repr(core)
    assert topo.online_cpus == list(range(16))
    assert topo.cores_reported
    assert topo.p_cpus is None
    assert topo.e_cpus is None
    assert not topo.is_hybrid
    assert "hybrid=False" in repr(topo)

    assert topo.cache_banks == topo.l3_banks
    bank = topo.l3_banks[0]
    assert (bank.id, bank.level, bank.type, bank.size_kib) == (0, 3, "both", 16 * 1024)
    assert bank.cpus == tuple(range(16))
    assert "size_kib=16384" in repr(bank)


def test_bluevm_topology_hybrid(tmp_path):
    p_cpus, e_cpus = read_hybrid_cpus(_fake_sysfs(tmp_path))
    assert p_cpus == frozenset(range(16))
    assert e_cpus == frozenset(range(16, 32))

    topo = _topo("intel-hybrid-8p16e.xml", p_cpus=p_cpus, e_cpus=e_cpus)
    assert topo.is_hybrid
    assert _core_cpus(topo.cores) == [(2 * n, 2 * n + 1) for n in range(8)] + [
        (cpu,) for cpu in range(16, 32)
    ]
    # E-cores share cluster ids but are separate cores
    assert {cpu.cluster_id for cpu in topo.cpus[16:20]} == {32}

    # Lists are stored as frozensets; one empty list means not hybrid
    topo = _topo("intel-hybrid-8p16e.xml", p_cpus=[0, 1], e_cpus=[])
    assert topo.p_cpus == frozenset([0, 1])
    assert topo.e_cpus == frozenset()
    assert not topo.is_hybrid


@pytest.mark.parametrize(
    ("p_text", "e_text"),
    [
        ("0-15\n", None),
        (None, "16-31\n"),
        (None, None),
        ("0-15\n", "\n"),
        ("0-15\n", "garbage\n"),
    ],
)
def test_bluevm_read_hybrid_cpus_missing(tmp_path, p_text, e_text):
    hostfs = _fake_sysfs(tmp_path, p_text=p_text, e_text=e_text)
    assert read_hybrid_cpus(hostfs) == (None, None)


def test_bluevm_topology_offline_cpu():
    # CPU 7 is offline: libvirt leaves it out, and its sibling CPU 3 is
    # alone in its core
    topo = _topo("offline-cpu.xml")
    assert [cpu.id for cpu in topo.cpus] == list(range(7))
    assert topo.cpus[3].siblings == (3,)
    assert topo.online_cpus == list(range(7))
    assert _core_cpus(topo.cores) == [(0, 4), (1, 5), (2, 6), (3,)]
    assert topo.cores_reported


def test_bluevm_topology_bare_cpu():
    # A bare <cpu id='N'/> (test-driver files, hand-written capabilities)
    # carries no core information: it belongs to no core when the other
    # CPUs report theirs
    cpus = [
        "<cpu id='%d' socket_id='0' die_id='0' core_id='%d' siblings='%d,%d'/>"
        % (n, n % 2, n % 2, n % 2 + 2)
        for n in range(4)
    ]
    topo = HostTopology.from_caps_xml(_caps_xml(cpus + ["<cpu id='7'/>"]))
    assert [cpu.id for cpu in topo.cpus] == [0, 1, 2, 3, 7]
    bare = topo.cpus[-1]
    assert (bare.socket_id, bare.die_id, bare.cluster_id, bare.core_id) == (None,) * 4
    assert bare.siblings == ()
    assert topo.cores_reported
    assert _core_cpus(topo.cores) == [(0, 2), (1, 3)]
    assert topo.online_cpus == [0, 1, 2, 3]
    plan = plan_cpus(topo)
    assert (plan.vm_cpus, plan.host_cpus) == ([1, 3], [0, 2])
    _check_plan(plan, topo)


def test_bluevm_topology_core_ids():
    # Core ids without siblings (hand-written capabilities: libvirt writes
    # both or neither): CPUs are grouped by socket, die, cluster and core id
    cpus = ["<cpu id='%d' socket_id='0' die_id='0' core_id='%d'/>" % (n, n % 4) for n in range(8)]
    topo = HostTopology.from_caps_xml(_caps_xml(cpus))
    assert all(cpu.siblings == () for cpu in topo.cpus)
    assert topo.cores_reported
    assert _core_cpus(topo.cores) == [(0, 4), (1, 5), (2, 6), (3, 7)]
    plan = plan_cpus(topo)
    assert plan.host_cpus == [0, 4]
    assert plan.pins == [(0, 1), (1, 5), (2, 2), (3, 6), (4, 3), (5, 7)]
    assert _guest_topology(plan) == (1, 1, 3, 2)
    _check_plan(plan, topo)

    # Two sockets with the same core ids: their cores stay apart
    cpus = [
        "<cpu id='%d' socket_id='%d' die_id='0' core_id='%d'/>" % (n, n // 4, n % 4)
        for n in range(8)
    ]
    topo = HostTopology.from_caps_xml(_caps_xml(cpus))
    assert _core_cpus(topo.cores) == [(n,) for n in range(8)]
    assert [core.socket_id for core in topo.cores] == [0, 0, 0, 0, 1, 1, 1, 1]


def test_bluevm_topology_cpu_signature():
    # Vendor and CPUID family of <host><cpu>: AMD family 23 (17h: Zen to
    # Zen 2) has an L3 per core complex, family 25 (19h) one per CCD
    topo = _topo("amd-6c12t-apu.xml")
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == ("AMD", 25, False)
    topo = _topo("amd-8c16t-zen2-apu.xml")
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == ("AMD", 23, True)
    assert HostTopology([], vendor="AMD", family=0x17).l3_per_ccx

    # libvirt writes <signature> for x86 host CPUs; older capabilities lack
    # it, and some lack the vendor too
    topo = _upstream_topo("hvf-x86_64.xml")
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == ("Intel", 6, False)
    topo = _upstream_topo("kvm-x86_64.xml")
    assert (topo.vendor, topo.family) == ("Intel", None)
    topo = _upstream_topo("lxc.xml")
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == (None, None, False)
    # A family without the vendor says nothing about the L3 layout
    topo = HostTopology.from_caps_xml(_caps_xml([], "<signature family='23' model='96'/>"))
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == (None, 23, False)

    with pytest.raises(ValueError, match="Invalid value 'x' for 'family'"):
        HostTopology.from_caps_xml(_caps_xml([], "<signature family='x' model='0'/>"))


def test_bluevm_topology_cache_units():
    xml = """<capabilities><host><cache>
      <bank id='3' level='3' type='both' size='2097152' unit='B' cpus='0'/>
      <bank id='1' level='3' type='both' size='1536' unit='KiB' cpus='1'/>
      <bank id='2' level='3' type='both' size='36' unit='MiB' cpus='2'/>
      <bank id='0' level='3' type='both' size='1' unit='GiB' cpus='3'/>
      <bank id='4' level='3' type='code' size='8192' unit='bytes' cpus='4'/>
      <bank id='5' level='3' type='data' size='3072' cpus='5'/>
      <bank id='0' level='4' type='both' size='128' unit='MiB' cpus='0-5'/>
    </cache></host></capabilities>"""
    topo = HostTopology.from_caps_xml(xml)
    sizes = [(bank.id, bank.level, bank.type, bank.size_kib) for bank in topo.cache_banks]
    assert sizes == [
        (3, 3, "both", 2048),
        (1, 3, "both", 1536),
        (2, 3, "both", 36 * 1024),
        (0, 3, "both", 1024 * 1024),
        (4, 3, "code", 8),
        (5, 3, "data", 3),
        (0, 4, "both", 128 * 1024),
    ]
    assert [bank.id for bank in topo.l3_banks] == [0, 1, 2, 3, 4, 5]
    assert topo.cpus == []
    assert topo.cores == []

    with pytest.raises(ValueError, match="Unknown cache size unit 'MB'"):
        HostTopology.from_caps_xml(xml.replace("'MiB'", "'MB'"))


@pytest.mark.parametrize(
    ("cpu_xml", "match"),
    [
        ("<cpu id='0' socket_id='0' core_id='x' siblings='0'/>", "Invalid value 'x' for 'core_id'"),
        ("<cpu socket_id='0' core_id='0' siblings='0'/>", "Invalid value 'None' for 'id'"),
        ("<cpu id='0' socket_id='0' core_id='0' siblings='0-x'/>", "Invalid CPU list"),
    ],
)
def test_bluevm_topology_invalid(cpu_xml, match):
    xml = "<capabilities><host><topology><cells num='1'><cell id='0'><cpus num='1'>"
    xml += cpu_xml + "</cpus></cell></cells></topology></host></capabilities>"
    with pytest.raises(ValueError, match=match):
        HostTopology.from_caps_xml(xml)


@pytest.mark.parametrize(
    ("filename", "ncpus", "ncores", "reported"),
    [
        # Host topologies of upstream's fixtures
        ("kvm-x86_64.xml", 8, 4, True),
        ("qemu-riscv64.xml", 8, 4, True),
        ("kvm-ppc64le.xml", 96, 12, True),
        ("kvm-aarch64.xml", 160, 160, True),
        ("kvm-s390x.xml", 4, 4, True),
        ("kvm-armv7l.xml", 2, 2, True),
        ("kvm-loongarch64.xml", 4, 4, True),
        ("hvf-x86_64.xml", 4, 4, True),
        ("vz.xml", 4, 4, True),
        ("lxc.xml", 8, 4, True),
        ("test-qemu-with-kvm.xml", 2, 2, False),
        ("test-qemu-no-kvm.xml", 2, 2, False),
        ("test-empty.xml", 2, 2, False),
        ("xen-rhel5.4.xml", 2, 2, False),
        ("bhyve.xml", 0, 0, False),
    ],
)
def test_bluevm_topology_upstream_fixtures(filename, ncpus, ncores, reported):
    topo = _upstream_topo(filename)
    assert len(topo.cpus) == ncpus
    assert len(topo.cores) == ncores
    assert topo.cores_reported == reported
    assert len(topo.online_cpus) == ncpus
    if ncores >= 2:
        _check_plan(plan_cpus(topo), topo)


def test_bluevm_topology_from_conn_kvm():
    # Upstream kvm caps: 4 cores x 2 threads, siblings N and N+4
    conn = utils.URIs.openconn(utils.URIs.kvm_x86)
    topo = HostTopology.from_conn(conn)
    assert _core_cpus(topo.cores) == [(0, 4), (1, 5), (2, 6), (3, 7)]
    assert topo.p_cpus is None
    assert [bank.size_kib for bank in topo.l3_banks] == [8 * 1024]
    # A test connection never reads the hybrid lists of the host
    assert (topo.vendor, topo.hybrid_checked) == ("Intel", False)

    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.pins == [(0, 1), (1, 5), (2, 2), (3, 6), (4, 3), (5, 7)]
    assert _guest_topology(plan) == (1, 1, 3, 2)
    assert plan.emulator_cpuset == "0,4"
    # So the plan says that P-cores and E-cores could not be told apart
    assert len(plan.warnings) == 1
    assert "which are E-cores over this connection" in plan.warnings[0]
    _check_plan(plan, topo)


def test_bluevm_topology_from_conn_hostfs(tmp_path):
    # A HostFS passed by the caller is always used
    conn = utils.URIs.openconn(_caps_uri("intel-hybrid-8p16e.xml"))
    topo = HostTopology.from_conn(conn, hostfs=_fake_sysfs(tmp_path))
    assert topo.is_hybrid
    assert topo.hybrid_checked
    assert plan_cpus(topo).strategy == STRATEGY_HYBRID

    # Without one, test and remote connections never read host files
    assert conn.is_really_test()
    topo = HostTopology.from_conn(conn)
    assert (topo.is_hybrid, topo.hybrid_checked) == (False, False)
    remote = utils.URIs.openconn(
        _caps_uri("intel-hybrid-8p16e.xml", ",fakeuri=qemu+tls://fakeuri.example.com/system")
    )
    assert remote.is_remote()
    topo = HostTopology.from_conn(remote)
    assert (topo.is_hybrid, topo.hybrid_checked) == (False, False)


class _FakeCaps:
    def __init__(self, xml):
        self._xml = xml

    def get_xml(self):
        return self._xml


class _FakeConn:
    """
    A connection that claims to be local and real, or remote. test=True
    makes it a libvirt test driver opened through libvirt's default URI:
    is_test() is True, but is_really_test() is False.
    """

    def __init__(self, xml, remote=False, test=False):
        self.caps = _FakeCaps(xml)
        self._remote = remote
        self._test = test

    def is_remote(self):
        return self._remote

    def is_test(self):
        return self._test

    def is_really_test(self):
        return False


class _FakeVMMConn:
    """Like virt-manager's vmmConnection: no is_really_test(), a backend"""

    def __init__(self, backend):
        self._backend = backend
        self.caps = backend.caps

    def get_backend(self):
        return self._backend

    def is_remote(self):
        return self._backend.is_remote()


class _DefaultURITestConn:
    """
    A real test-driver connection that looks like one opened through
    libvirt's default URI (cli.getConnection(None)): is_test() is True,
    is_really_test() is False and is_remote() is False
    """

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def is_test(self):
        return True

    def is_really_test(self):
        return False


def test_bluevm_topology_from_conn_policy(tmp_path, monkeypatch):
    xml = _read(os.path.join(CAPSDIR, "intel-hybrid-8p16e.xml"))
    fake_tree = _fake_sysfs(tmp_path)

    # A local real connection reads the real host through HostFS() with
    # its default root. topology uses the shared local-host policy
    # (hostfs.local_hostfs()), so record the HostFS calls of that module and
    # hand out the fake tree: nothing here can reach the real host.
    calls = []

    def _recording_hostfs(*args, **kwargs):
        calls.append((args, kwargs))
        return fake_tree

    monkeypatch.setattr(hostfsmod, "HostFS", _recording_hostfs)
    topo = HostTopology.from_conn(_FakeConn(xml))
    assert (topo.is_hybrid, topo.hybrid_checked) == (True, True)
    assert HostTopology.from_conn(_FakeVMMConn(_FakeConn(xml))).is_hybrid
    assert calls == [((), {}), ((), {})]
    # One policy for every blueVM module: topology keeps no copy of its own
    assert not hasattr(topomod, "HostFS")
    assert not hasattr(topomod, "_local_hostfs")

    # Remote connections, and virt-manager connections whose backend is a
    # test driver, never build a HostFS
    topo = HostTopology.from_conn(_FakeConn(xml, remote=True))
    assert (topo.is_hybrid, topo.hybrid_checked) == (False, False)
    testconn = utils.URIs.openconn(_caps_uri("intel-hybrid-8p16e.xml", ",fakeuri=qemu:///system"))
    assert not testconn.is_remote()
    assert not HostTopology.from_conn(testconn).is_hybrid
    topo = HostTopology.from_conn(_FakeVMMConn(testconn))
    assert (topo.is_hybrid, topo.hybrid_checked) == (False, False)
    assert len(calls) == 2


def test_bluevm_topology_from_conn_default_uri(tmp_path, monkeypatch):
    # A test driver opened through libvirt's default URI (HERM-2): its open
    # URI is empty, so is_really_test() is False, but is_test() is True.
    # It must not read the host either.
    calls = []

    def _recording_hostfs(*args, **kwargs):
        calls.append((args, kwargs))
        return _fake_sysfs(tmp_path)

    monkeypatch.setattr(hostfsmod, "HostFS", _recording_hostfs)
    xml = _read(os.path.join(CAPSDIR, "intel-hybrid-8p16e.xml"))
    real = utils.URIs.openconn(_caps_uri("intel-hybrid-8p16e.xml"))
    for conn in (_FakeConn(xml, test=True), _DefaultURITestConn(real)):
        assert (conn.is_test(), conn.is_really_test(), conn.is_remote()) == (True, False, False)
        for wrapped in (conn, _FakeVMMConn(conn)):
            topo = HostTopology.from_conn(wrapped)
            assert (topo.is_hybrid, topo.hybrid_checked) == (False, False)
            assert len(topo.cpus) == 32
    assert not calls


##########
# Memory #
##########


def test_bluevm_plan_memory_profiles():
    assert PROFILE_VM_GIB == {PROFILE_DEFAULT: 24, PROFILE_BALANCED: 16}

    plan = plan_memory()
    assert plan.profile == "default"
    assert plan.vm_kib == 24 * GIB
    assert plan.vm_gib == 24
    assert plan.hugepage_kib == HUGEPAGE_2M_KIB == 2048
    assert plan.hugepage_count == 12288
    assert plan.host_total_kib is None
    assert plan.host_kib is None
    assert isinstance(plan.warnings, list)
    assert not plan.warnings
    assert "pages=12288x2048KiB" in repr(plan)

    plan = plan_memory(PROFILE_DEFAULT, hugepage_kib=HUGEPAGE_1G_KIB)
    assert HUGEPAGE_1G_KIB == 1048576
    assert (plan.vm_gib, plan.hugepage_kib, plan.hugepage_count) == (24, HUGEPAGE_1G_KIB, 24)

    plan = plan_memory(PROFILE_BALANCED)
    assert (plan.profile, plan.vm_kib, plan.hugepage_count) == ("balanced", 16 * GIB, 8192)
    plan = plan_memory(PROFILE_BALANCED, hugepage_kib=HUGEPAGE_1G_KIB)
    assert plan.hugepage_count == 16


def test_bluevm_plan_memory_vm_gib():
    plan = plan_memory(vm_gib=20)
    assert (plan.profile, plan.vm_gib, plan.hugepage_count) == ("default", 20, 10240)
    plan = plan_memory(PROFILE_BALANCED, vm_gib=8, hugepage_kib=HUGEPAGE_1G_KIB)
    assert (plan.profile, plan.vm_kib, plan.hugepage_count) == ("balanced", 8 * GIB, 8)


def test_bluevm_plan_memory_host():
    # 32 GB machine: 24 GiB leaves about 7 GiB, as in the ARSITEKTUR table
    plan = plan_memory(host_total_kib=MEMTOTAL_32G)
    assert plan.host_total_kib == MEMTOTAL_32G
    assert plan.host_kib == MEMTOTAL_32G - 24 * GIB
    assert 7 * GIB < plan.host_kib < 7.1 * GIB
    assert not plan.warnings
    plan = plan_memory(PROFILE_BALANCED, host_total_kib=MEMTOTAL_32G)
    assert 15 * GIB < plan.host_kib < 15.1 * GIB
    assert not plan.warnings

    # Exactly 4 GiB left next to what QEMU needs: allowed with a warning
    assert (HOST_MIN_GIB, HOST_RECOMMENDED_GIB) == (4, 6)
    plan = plan_memory(host_total_kib=28 * GIB + GIB // 2)
    assert plan.host_kib == 4 * GIB + GIB // 2
    assert len(plan.warnings) == 1
    assert "keeps only 4.5 GiB of memory. At least 6 GiB" in plan.warnings[0]
    # Sizes are rounded down: just under 6 GiB must not read as 6.0
    plan = plan_memory(host_total_kib=30 * GIB - 1)
    assert "keeps only 5.9 GiB of memory. At least 6 GiB" in plan.warnings[0]
    plan = plan_memory(host_total_kib=int(29.96 * GIB))
    assert "keeps only 5.9 GiB" in plan.warnings[0]
    plan = plan_memory(PROFILE_BALANCED, host_total_kib=22 * GIB - 1)
    assert "keeps only 5.9 GiB" in plan.warnings[0]
    assert not plan_memory(host_total_kib=30 * GIB).warnings

    # Less than 4 GiB left fails, and the total shown is rounded down too
    with pytest.raises(ValueError) as error:
        plan_memory(host_total_kib=28 * GIB + GIB // 2 - 1)
    assert str(error.value) == (
        "The host has 28.4 GiB of memory. 24 GiB for the VM and about 512 MiB for QEMU would "
        "leave it less than the 4 GiB it needs. Choose 23 GiB or less."
    )
    with pytest.raises(ValueError, match="The host has 27.9 GiB of memory"):
        plan_memory(host_total_kib=int(27.96 * GIB))
    with pytest.raises(ValueError, match="The host has 16.0 GiB of memory.* Choose 11 GiB or less"):
        plan_memory(host_total_kib=16 * GIB)
    assert plan_memory(vm_gib=8, host_total_kib=16 * GIB).host_kib == 8 * GIB
    # No size fits: the text names none
    for host_total_kib in (3 * GIB, 5 * GIB):
        with pytest.raises(ValueError, match="less than the 4 GiB it needs.$"):
            plan_memory(vm_gib=1, host_total_kib=host_total_kib)

    # 0 means unknown, like vmmConnection.host_memory_size() before it knows
    plan = plan_memory(host_total_kib=0)
    assert plan.host_total_kib is None
    assert plan.host_kib is None


@pytest.mark.parametrize("overhead_kib", [512 * 1024, 560 * 1024, 656 * 1024 + 1])
@pytest.mark.parametrize("hugepage_kib", [HUGEPAGE_2M_KIB, HUGEPAGE_1G_KIB])
def test_bluevm_plan_memory_start_hook(hugepage_kib, overhead_kib):
    """The plan takes exactly the sizes that the hook of the start does not refuse"""

    def refusal(host_total_kib, vm_gib):
        meminfo = {"MemTotal": host_total_kib, "MemAvailable": host_total_kib}
        needed = qemuhook.pages_needed(vm_gib * GIB, hugepage_kib)
        no_pages = qemuhook.Pool(0, 0, 0, 0, 0)
        numbers = qemuhook.capacity(meminfo, no_pages, needed, hugepage_kib, overhead_kib)
        return numbers["refusal"]

    for host_total_kib in range(8 * GIB, 64 * GIB + 1, 64 * 1024):
        max_gib = max_vm_gib(host_total_kib, overhead_kib)
        assert refusal(host_total_kib, max_gib) is None
        assert refusal(host_total_kib, max_gib + 1) == "host-too-small"
        host = (hugepage_kib, host_total_kib, overhead_kib)
        assert plan_memory(PROFILE_DEFAULT, max_gib, *host).vm_gib == max_gib
        with pytest.raises(ValueError, match="Choose %d GiB or less" % max_gib):
            plan_memory(PROFILE_DEFAULT, max_gib + 1, *host)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"profile": "huge"}, "Unknown memory profile 'huge'"),
        ({"profile": None}, "Unknown memory profile 'None'"),
        ({"vm_gib": 0}, "Invalid VM memory size '0'"),
        ({"vm_gib": -4}, "Invalid VM memory size '-4'"),
        ({"vm_gib": 1.5}, "Invalid VM memory size '1.5'"),
        ({"vm_gib": "24"}, "Invalid VM memory size '24'"),
        ({"vm_gib": True}, "Invalid VM memory size 'True'"),
        ({"hugepage_kib": 4}, "Unsupported hugepage size: 4 KiB"),
        ({"hugepage_kib": 4096}, "Unsupported hugepage size: 4096 KiB"),
    ],
)
def test_bluevm_plan_memory_invalid(kwargs, match):
    with pytest.raises(ValueError, match=match):
        plan_memory(**kwargs)


#######
# CPU #
#######


def test_bluevm_plan_reference_cpu():
    # The project's reference CPU, an AMD Ryzen 5 5500GT: 6 cores / 12
    # threads (siblings N and N+6), one L3, 32 GiB of RAM
    xml = _read(os.path.join(CAPSDIR, "amd-6c12t-apu.xml"))
    topo = HostTopology.from_caps_xml(xml)
    assert (topo.vendor, topo.family, topo.is_hybrid) == ("AMD", 25, False)
    assert _core_cpus(topo.cores) == [(n, n + 6) for n in range(6)]
    assert [(bank.size_kib, bank.cpus) for bank in topo.l3_banks] == [(16 * 1024, tuple(range(12)))]

    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    # The VM gets cores 1-5 with both of their threads: 5 cores / 10 threads
    assert _core_cpus(plan.vm_cores) == [(n, n + 6) for n in range(1, 6)]
    assert plan.vm_cpus == [1, 2, 3, 4, 5, 7, 8, 9, 10, 11]
    assert (plan.vcpus, _guest_topology(plan)) == (10, (1, 1, 5, 2))
    # Each vCPU is pinned to one host CPU, the two threads of a host core
    # to the two threads of one guest core
    assert plan.pins == [
        (0, 1),
        (1, 7),
        (2, 2),
        (3, 8),
        (4, 3),
        (5, 9),
        (6, 4),
        (7, 10),
        (8, 5),
        (9, 11),
    ]
    # The host and QEMU's emulator threads keep core 0: CPUs 0 and 6
    assert plan.host_cpus == [0, 6]
    assert plan.emulator_cpuset == "0,6"
    assert not plan.warnings
    _check_plan(plan, topo)

    # The same plan over a test-driver connection with these capabilities,
    # without the hybrid warning that Intel CPUs get there
    conn = utils.URIs.openconn(_caps_uri("amd-6c12t-apu.xml"))
    topo = HostTopology.from_conn(conn)
    assert not topo.hybrid_checked
    conn_plan = plan_cpus(topo)
    assert (conn_plan.pins, conn_plan.warnings) == (plan.pins, [])

    # The cell reports the MemTotal of the 32 GiB machine: the default
    # profile gives the VM 24 GiB in 2 MiB hugepages and leaves about 7 GiB
    memtotal = int(ET.fromstring(xml).findtext("./host/topology/cells/cell/memory"))
    assert memtotal == MEMTOTAL_32G
    memory = plan_memory(host_total_kib=memtotal)
    assert (memory.profile, memory.vm_gib, memory.vm_kib) == (PROFILE_DEFAULT, 24, 24 * GIB)
    assert (memory.hugepage_kib, memory.hugepage_count) == (HUGEPAGE_2M_KIB, 12288)
    assert 7 * GIB < memory.host_kib < 7.1 * GIB
    assert not memory.warnings


def test_bluevm_plan_cpus_intel_8c16t():
    topo = _topo("intel-8c16t.xml")
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    # The host keeps core 0 (CPUs 0 and 8), the VM gets the other 7 cores
    assert _core_cpus(plan.vm_cores) == [(n, n + 8) for n in range(1, 8)]
    assert plan.host_cpus == [0, 8]
    assert plan.emulator_cpuset == "0,8"
    assert plan.vm_cpus == list(range(1, 8)) + list(range(9, 16))
    assert plan.vcpus == 14
    assert plan.pins == [
        (0, 1),
        (1, 9),
        (2, 2),
        (3, 10),
        (4, 3),
        (5, 11),
        (6, 4),
        (7, 12),
        (8, 5),
        (9, 13),
        (10, 6),
        (11, 14),
        (12, 7),
        (13, 15),
    ]
    assert _guest_topology(plan) == (1, 1, 7, 2)
    assert not plan.warnings
    assert "topology=1/1/7/2" in repr(plan)
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_max_vm_cores():
    topo = _topo("intel-8c16t.xml")
    # The VM keeps the cores with the highest CPU numbers
    plan = plan_cpus(topo, max_vm_cores=1)
    assert _core_cpus(plan.vm_cores) == [(7, 15)]
    assert plan.pins == [(0, 7), (1, 15)]
    assert _guest_topology(plan) == (1, 1, 1, 2)
    assert plan.emulator_cpuset == "0-6,8-14"
    _check_plan(plan, topo)

    plan = plan_cpus(topo, max_vm_cores=3)
    assert plan.vm_cpus == [5, 6, 7, 13, 14, 15]
    assert plan.emulator_cpuset == "0-4,8-12"
    _check_plan(plan, topo)

    # More than the candidates changes nothing
    assert plan_cpus(topo, max_vm_cores=7).pins == plan_cpus(topo).pins
    assert plan_cpus(topo, max_vm_cores=100).pins == plan_cpus(topo).pins


@pytest.mark.parametrize("max_vm_cores", [0, -1, 1.5, "2", True])
def test_bluevm_plan_cpus_max_vm_cores_invalid(max_vm_cores):
    with pytest.raises(ValueError, match="Invalid number of VM cores"):
        plan_cpus(_topo("intel-8c16t.xml"), max_vm_cores=max_vm_cores)


def test_bluevm_plan_cpus_hybrid(tmp_path):
    p_cpus, e_cpus = read_hybrid_cpus(_fake_sysfs(tmp_path))
    topo = _topo("intel-hybrid-8p16e.xml", p_cpus=p_cpus, e_cpus=e_cpus)
    plan = plan_cpus(topo)
    # VM on the 8 P-cores, host on the 16 E-cores
    assert plan.strategy == STRATEGY_HYBRID
    assert _core_cpus(plan.vm_cores) == [(2 * n, 2 * n + 1) for n in range(8)]
    assert plan.pins == [(cpu, cpu) for cpu in range(16)]
    assert _guest_topology(plan) == (1, 1, 8, 2)
    assert plan.vcpus == 16
    assert plan.host_cpus == list(range(16, 32))
    assert plan.emulator_cpuset == "16-31"
    assert not plan.warnings
    _check_plan(plan, topo)

    # Fewer VM cores: the lowest P-cores go back to the host
    plan = plan_cpus(topo, max_vm_cores=6)
    assert plan.vm_cpus == list(range(4, 16))
    assert plan.emulator_cpuset == "0-3,16-31"
    assert _guest_topology(plan) == (1, 1, 6, 2)
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_hybrid_unknown():
    # A hybrid host without the sysfs lists (remote connection): default
    # strategy over P-cores with 2 threads and E-cores with 1
    topo = _topo("intel-hybrid-8p16e.xml", hybrid_checked=False)
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.host_cpus == [0, 1]
    assert plan.pins == list(enumerate(range(2, 32)))
    assert _guest_topology(plan) == (1, 1, 30, 1)
    assert len(plan.warnings) == 2
    assert "different numbers of threads" in plan.warnings[0]
    assert "cannot read which CPUs are P-cores" in plan.warnings[1]
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_hybrid_not_read(tmp_path):
    # A hybrid CPU without SMT: every core has one thread, so only the
    # sysfs lists tell the P-cores from the E-cores
    xml = _read(os.path.join(CAPSDIR, "intel-hybrid-8p16e-nosmt.xml"))
    remote = _FakeConn(xml, remote=True)
    topo = HostTopology.from_conn(remote)
    assert (topo.vendor, topo.hybrid_checked, topo.is_hybrid) == ("Intel", False, False)
    plan = plan_cpus(topo)
    # P-cores and E-cores end up together in the VM, and the plan says so
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.host_cpus == [0]
    assert _guest_topology(plan) == (1, 1, 23, 1)
    assert len(plan.warnings) == 1
    assert "cannot read which CPUs are P-cores and which are E-cores" in plan.warnings[0]
    _check_plan(plan, topo)

    # With the lists read through a HostFS: P-cores for the VM, no warning
    topo = HostTopology.from_conn(remote, hostfs=_fake_sysfs(tmp_path, "0-7\n", "8-23\n"))
    assert (topo.hybrid_checked, topo.is_hybrid) == (True, True)
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_HYBRID
    assert plan.vm_cpus == list(range(8))
    assert plan.host_cpus == list(range(8, 24))
    assert _guest_topology(plan) == (1, 1, 8, 1)
    assert not plan.warnings
    _check_plan(plan, topo)

    # An AMD CPU over the same kind of connection: nothing to tell apart
    amd_xml = _read(os.path.join(CAPSDIR, "amd-6c12t-apu.xml"))
    amd = HostTopology.from_conn(_FakeConn(amd_xml, remote=True))
    assert (amd.vendor, amd.hybrid_checked) == ("AMD", False)
    assert not plan_cpus(amd).warnings


def test_bluevm_plan_cpus_hybrid_errors():
    cpus = _topo("dualcore.xml").cpus
    # Every online core is a P-core: the host would keep nothing
    topo = HostTopology(cpus, p_cpus=[0, 1, 2, 3], e_cpus=[4])
    assert topo.is_hybrid
    with pytest.raises(ValueError, match="host must keep at least one whole physical CPU core"):
        plan_cpus(topo)
    plan = plan_cpus(topo, max_vm_cores=1)
    assert (plan.strategy, plan.vm_cpus, plan.host_cpus) == (STRATEGY_HYBRID, [2, 3], [0, 1])

    # No core is entirely made of P-core CPUs
    topo = HostTopology(cpus, p_cpus=[0], e_cpus=[1, 2, 3])
    with pytest.raises(ValueError, match="No physical CPU core is left for the VM"):
        plan_cpus(topo)


def test_bluevm_plan_cpus_amd_x3d():
    topo = _topo("amd-16c32t-x3d.xml")
    # Zen 4: one L3 per CCD
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == ("AMD", 25, False)
    assert [(bank.id, bank.size_kib) for bank in topo.l3_banks] == [(0, 96 * 1024), (1, 32 * 1024)]
    plan = plan_cpus(topo)
    # VM on the 3D V-Cache CCD (it holds CPU 0), host on the other CCD
    assert plan.strategy == STRATEGY_L3
    assert _core_cpus(plan.vm_cores) == [(n, n + 16) for n in range(8)]
    pins = []
    for n in range(8):
        pins += [(2 * n, n), (2 * n + 1, n + 16)]
    assert plan.pins == pins
    assert _guest_topology(plan) == (1, 1, 8, 2)
    assert plan.host_cpus == list(range(8, 16)) + list(range(24, 32))
    assert plan.emulator_cpuset == "8-15,24-31"
    assert not plan.warnings
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_amd_tie():
    topo = _topo("amd-12c24t.xml")
    assert (topo.family, topo.l3_per_ccx) == (25, False)
    assert [bank.size_kib for bank in topo.l3_banks] == [32 * 1024, 32 * 1024]
    plan = plan_cpus(topo)
    # Equal L3 banks: the VM takes the CCD without CPU 0
    assert plan.strategy == STRATEGY_L3
    assert _core_cpus(plan.vm_cores) == [(n, n + 12) for n in range(6, 12)]
    assert plan.pins[:4] == [(0, 6), (1, 18), (2, 7), (3, 19)]
    assert plan.pins[-2:] == [(10, 11), (11, 23)]
    assert _guest_topology(plan) == (1, 1, 6, 2)
    assert plan.emulator_cpuset == "0-5,12-17"
    _check_plan(plan, topo)

    plan = plan_cpus(topo, max_vm_cores=2)
    assert plan.vm_cpus == [10, 11, 22, 23]
    assert plan.emulator_cpuset == "0-9,12-21"


def test_bluevm_plan_cpus_zen2_apu():
    # Zen 2 APU (4700G-like): the two L3 banks are the core complexes of
    # one die, not two CCDs, so the general rule applies: the host keeps
    # core 0 and the VM gets the other 7 cores
    topo = _topo("amd-8c16t-zen2-apu.xml")
    assert topo.l3_per_ccx
    assert [(bank.id, bank.size_kib) for bank in topo.l3_banks] == [(0, 4096), (1, 4096)]
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    assert _core_cpus(plan.vm_cores) == [(n, n + 8) for n in range(1, 8)]
    assert plan.host_cpus == [0, 8]
    assert (plan.vcpus, _guest_topology(plan)) == (14, (1, 1, 7, 2))
    assert not plan.warnings
    _check_plan(plan, topo)
    # max_vm_cores can go up to all 7 now
    assert plan_cpus(topo, max_vm_cores=7).pins == plan.pins
    assert plan_cpus(topo, max_vm_cores=6).host_cpus == [0, 1, 8, 9]

    # The split by core complex when asked for
    plan = plan_cpus(topo, strategy=STRATEGY_L3)
    assert plan.strategy == STRATEGY_L3
    assert plan.vm_cpus == [4, 5, 6, 7, 12, 13, 14, 15]
    assert plan.emulator_cpuset == "0-3,8-11"
    _check_plan(plan, topo)

    # Without <signature> the family is unknown, and every L3 bank counts
    # as an L3 domain, as on a CPU with two CCDs
    xml = re.sub(r"<signature [^>]*/>", "", _read(os.path.join(CAPSDIR, "amd-8c16t-zen2-apu.xml")))
    topo = HostTopology.from_caps_xml(xml)
    assert (topo.vendor, topo.family, topo.l3_per_ccx) == ("AMD", None, False)
    assert plan_cpus(topo).strategy == STRATEGY_L3

    # 4600G-like: 6 cores in 2 core complexes of 3, the VM gets 5 cores
    topo = HostTopology.from_caps_xml(_amd_caps_xml(6, ["0-2,6-8", "3-5,9-11"], 4, 23, 96))
    plan = plan_cpus(topo)
    assert (plan.strategy, plan.host_cpus) == (STRATEGY_DEFAULT, [0, 6])
    assert _guest_topology(plan) == (1, 1, 5, 2)
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_zen2_two_ccds():
    # 3950X-like Zen 2: 2 CCDs with 2 core complexes each, one L3 per core
    # complex. The banks do not tell which CCD they are on, so the general
    # rule applies; max_vm_cores=8 keeps the VM on the second CCD.
    l3_cpus = ["0-3,16-19", "4-7,20-23", "8-11,24-27", "12-15,28-31"]
    topo = HostTopology.from_caps_xml(_amd_caps_xml(16, l3_cpus, 16, 23, 113))
    assert len(topo.l3_banks) == 4
    assert topo.l3_per_ccx
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.host_cpus == [0, 16]
    assert _guest_topology(plan) == (1, 1, 15, 2)
    _check_plan(plan, topo)

    plan = plan_cpus(topo, max_vm_cores=8)
    assert plan.vm_cpus == list(range(8, 16)) + list(range(24, 32))
    assert plan.emulator_cpuset == "0-7,16-23"
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_strategy(tmp_path):
    # The default split forced on two CCDs: every core but core 0 for the VM
    topo = _topo("amd-16c32t-x3d.xml")
    plan = plan_cpus(topo, strategy=STRATEGY_DEFAULT)
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.host_cpus == [0, 16]
    assert _guest_topology(plan) == (1, 1, 15, 2)
    _check_plan(plan, topo)
    plan = plan_cpus(topo, max_vm_cores=2, strategy=STRATEGY_DEFAULT)
    assert plan.vm_cpus == [14, 15, 30, 31]
    # Forcing the strategy the host gets anyway changes nothing
    assert plan_cpus(topo, strategy=STRATEGY_L3).pins == plan_cpus(topo).pins

    p_cpus, e_cpus = read_hybrid_cpus(_fake_sysfs(tmp_path))
    hybrid = _topo("intel-hybrid-8p16e.xml", p_cpus=p_cpus, e_cpus=e_cpus)
    assert plan_cpus(hybrid, strategy=STRATEGY_HYBRID).pins == plan_cpus(hybrid).pins
    plan = plan_cpus(hybrid, strategy=STRATEGY_DEFAULT)
    assert (plan.strategy, plan.host_cpus) == (STRATEGY_DEFAULT, [0, 1])
    _check_plan(plan, hybrid)

    # Strategies the host cannot follow
    plain = _topo("intel-8c16t.xml")
    with pytest.raises(ValueError, match="no known P-cores and E-cores"):
        plan_cpus(plain, strategy=STRATEGY_HYBRID)
    with pytest.raises(ValueError, match="does not have two or more L3 caches"):
        plan_cpus(plain, strategy=STRATEGY_L3)
    with pytest.raises(ValueError, match="Unknown CPU strategy 'ccd'"):
        plan_cpus(plain, strategy="ccd")


def test_bluevm_plan_cpus_l3_tie_bank_id():
    # Three equal L3 banks listed out of order, plus an L2 bank that
    # does not count: bank 0 holds CPU 0, so bank 1 wins over bank 2.
    # Without a CPU family every L3 bank counts as an L3 domain.
    cpus = [HostCPU(n, socket_id=0, die_id=0, core_id=n, siblings=[n]) for n in range(6)]
    banks = [
        CacheBank(2, 3, "both", 8192, [4, 5]),
        CacheBank(1, 3, "both", 8192, [2, 3]),
        CacheBank(0, 3, "both", 8192, [0, 1]),
        CacheBank(7, 2, "both", 65536, [0, 1]),
    ]
    topo = HostTopology(cpus, banks)
    assert [bank.id for bank in topo.l3_banks] == [0, 1, 2]
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_L3
    assert plan.vm_cpus == [2, 3]
    assert plan.host_cpus == [0, 1, 4, 5]
    assert plan.emulator_cpuset == "0-1,4-5"
    assert _guest_topology(plan) == (1, 1, 2, 1)
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_dualcore():
    # The smallest host that works: one core each
    topo = _topo("dualcore.xml")
    assert _core_cpus(topo.cores) == [(0, 1), (2, 3)]
    plan = plan_cpus(topo)
    assert plan.strategy == STRATEGY_DEFAULT
    assert plan.pins == [(0, 2), (1, 3)]
    assert _guest_topology(plan) == (1, 1, 1, 2)
    assert plan.emulator_cpuset == "0-1"
    _check_plan(plan, topo)
    assert plan_cpus(topo, max_vm_cores=1).pins == plan.pins


def test_bluevm_plan_cpus_too_few_cores():
    topo = _topo("singlecore.xml")
    assert _core_cpus(topo.cores) == [(0, 1)]
    with pytest.raises(ValueError, match="has 1 physical CPU core. blueVM needs at least 2"):
        plan_cpus(topo)


def test_bluevm_plan_cpus_no_topology():
    # No CPUs in the capabilities: bhyve's have no <topology>, and the
    # test driver's files report <cells num='0'>. That says nothing about
    # the number of cores of the host.
    msg = "The connection does not report the host CPU topology, so blueVM cannot plan"
    with pytest.raises(ValueError, match=msg):
        plan_cpus(_upstream_topo("bhyve.xml"))
    topo = HostTopology.from_conn(utils.URIs.open_testdriver_cached())
    assert (topo.cpus, topo.cores) == ([], [])
    with pytest.raises(ValueError, match=msg):
        plan_cpus(topo)


def test_bluevm_plan_cpus_offline_cpu():
    topo = _topo("offline-cpu.xml")
    plan = plan_cpus(topo)
    # Core 3 lost a thread: the guest gets single-threaded cores
    assert _core_cpus(plan.vm_cores) == [(1, 5), (2, 6), (3,)]
    assert plan.host_cpus == [0, 4]
    assert plan.pins == [(0, 1), (1, 5), (2, 2), (3, 6), (4, 3)]
    assert _guest_topology(plan) == (1, 1, 5, 1)
    assert len(plan.warnings) == 1
    assert "different numbers of threads" in plan.warnings[0]
    _check_plan(plan, topo)


def test_bluevm_plan_cpus_sockets():
    # 2 sockets x 6 cores x 8 threads: the VM spans both sockets
    topo = _upstream_topo("kvm-ppc64le.xml")
    plan = plan_cpus(topo)
    assert plan.host_cpus == list(range(8))
    assert _guest_topology(plan) == (1, 1, 11, 8)
    assert plan.vcpus == 88
    assert {core.socket_id for core in plan.vm_cores} == {0, 1}
    assert len(plan.warnings) == 1
    assert "more than one CPU socket" in plan.warnings[0]
    _check_plan(plan, topo)

    # Limited to cores of the second socket: no warning
    plan = plan_cpus(topo, max_vm_cores=6)
    assert {core.socket_id for core in plan.vm_cores} == {1}
    assert not plan.warnings


def test_bluevm_plan_cpus_unreported_cores():
    # Bare <cpu id='N'/> everywhere: every CPU is its own core, with a warning
    topo = _upstream_topo("test-qemu-with-kvm.xml")
    plan = plan_cpus(topo)
    assert (plan.vm_cpus, plan.host_cpus) == ([1], [0])
    assert _guest_topology(plan) == (1, 1, 1, 1)
    assert len(plan.warnings) == 1
    assert "does not report which CPUs share a physical core" in plan.warnings[0]


def test_bluevm_cpuplan_direct():
    # CPUPlan derives pins and the guest topology from the cores it gets
    cores = [PhysicalCore([9, 1], socket_id=0, die_id=0), PhysicalCore([0, 8], socket_id=0)]
    plan = CPUPlan("custom", cores, [7, 2, 3])
    assert _core_cpus(plan.vm_cores) == [(0, 8), (1, 9)]
    assert plan.pins == [(0, 0), (1, 8), (2, 1), (3, 9)]
    assert (plan.strategy, plan.host_cpus, plan.emulator_cpuset) == ("custom", [2, 3, 7], "2-3,7")
    assert _guest_topology(plan) == (1, 1, 2, 2)

    empty = CPUPlan(STRATEGY_DEFAULT, [], [0])
    assert (empty.vcpus, empty.cores, empty.threads, empty.warnings) == (0, 0, 1, [])
