# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import builtins
import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET

import libvirt
import pytest

from virtinst import cli
from virtinst.bluevm import detect
from virtinst.bluevm import hostcheck
from virtinst.bluevm import hostfs as hostfsmod
from virtinst.bluevm.detect import PCIAddress
from virtinst.bluevm.hostfs import HostFS
from virtinst.domcapabilities import DomainCapabilities

from tests import utils
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import

OK = hostcheck.STATUS_OK
WARNING = hostcheck.STATUS_WARNING
ERROR = hostcheck.STATUS_ERROR
INFO = hostcheck.STATUS_INFO

_CAPSDIR = os.path.join(utils.DATADIR, "capabilities")
_DEVDIR = "/sys/bus/pci/devices/"
_RELEASE = "6.17.0-200.bluevm.x86_64"

_BASE_IDS = [
    "kvm",
    "nested",
    "iommu",
    "vfio",
    "hugepages",
    "firmware",
    "tpm",
    "spice",
    "igpu",
    "nvidia",
]
_GPU_READY = "gpu-iommu:0000:01:00.0"
_GPU_PROBLEM = "gpu-iommu:0000:04:00.0"
_REMOTE = "qemu+tls://fakeuri.example.com/system"

# sysfs of the PCI devices in bluevm-gpu.xml: address -> (driver, boot_vga)
_GPU_HOST_DEVICES = {
    "0000:00:00.0": (None, None),
    "0000:00:01.0": ("pcieport", None),
    "0000:00:02.0": ("i915", "1"),
    "0000:00:1c.0": ("pcieport", None),
    "0000:00:1c.4": ("pcieport", None),
    "0000:01:00.0": ("nvidia", "0"),
    "0000:01:00.1": ("snd_hda_intel", None),
    "0000:04:00.0": ("nvidia", "0"),
    "0000:04:00.1": ("snd_hda_intel", None),
    "0000:05:00.0": ("xhci_hcd", None),
}

# The same for bluevm-amd.xml: the host bridges have no driver
_AMD_HOST_DEVICES = {
    "0000:00:00.0": (None, None),
    "0000:00:01.0": (None, None),
    "0000:00:01.1": ("pcieport", None),
    "0000:00:08.1": ("pcieport", None),
    "0000:01:00.0": ("nvidia", "0"),
    "0000:01:00.1": ("snd_hda_intel", None),
    "0000:0a:00.0": ("amdgpu", "1"),
}


def _meminfo(total=0, free=0, size_kib=2048):
    """/proc/meminfo text; size_kib=None leaves out the Hugepagesize line"""
    lines = [
        "MemTotal:       32554496 kB",
        "MemFree:        28013520 kB",
        "HugePages_Total:   %5d" % total,
        "HugePages_Free:    %5d" % free,
        "HugePages_Rsvd:        0",
        "HugePages_Surp:        0",
    ]
    if size_kib is not None:
        lines.append("Hugepagesize:    %6d kB" % size_kib)
    lines.append("Hugetlb:               0 kB")
    return "\n".join(lines) + "\n"


_MODULES_BUILTIN = """kernel/drivers/pci/pcie/portdrv.ko
kernel/drivers/iommu/intel/intel-iommu.ko
"""

_MODULES_DEP = """kernel/drivers/vfio/vfio.ko.zst: kernel/drivers/iommu/iommufd/iommufd.ko.zst
kernel/drivers/vfio/vfio_iommu_type1.ko.zst:
kernel/drivers/vfio/pci/vfio-pci-core.ko.zst: kernel/drivers/vfio/vfio.ko.zst
kernel/drivers/vfio/pci/vfio-pci.ko.zst: kernel/drivers/vfio/pci/vfio-pci-core.ko.zst
kernel/drivers/gpu/drm/i915/i915.ko.zst: kernel/drivers/gpu/drm/drm_buddy.ko.zst
"""

# _MODULES_DEP without vfio-pci itself (vfio-pci-core must not count)
_MODULES_DEP_NO_VFIO_PCI = "\n".join(
    line
    for line in _MODULES_DEP.splitlines()
    if not line.startswith("kernel/drivers/vfio/pci/vfio-pci.")
)


class _FakeHost:
    """
    Fake host tree under tmp_path, read through HostFS(tmp_path). The
    constructor writes a good blueVM host that matches the bluevm-gpu.xml
    fixture, or the PCI devices of ``devices`` (see _GPU_HOST_DEVICES);
    tests change it with write/mkdir/remove/pci_device.
    """

    def __init__(self, root, devices=None):
        self.root = str(root)
        self.hostfs = HostFS(self.root)
        self.write("/dev/kvm")
        self.write("/sys/module/kvm_intel/parameters/nested", "Y\n")
        for group in (0, 1, 2, 5):
            self.mkdir("/sys/kernel/iommu_groups/%d/devices" % group)
        self.mkdir("/sys/module/vfio_pci/parameters")
        self.write("/proc/sys/kernel/osrelease", _RELEASE + "\n")
        self.write("/lib/modules/%s/modules.builtin" % _RELEASE, _MODULES_BUILTIN)
        self.write("/lib/modules/%s/modules.dep" % _RELEASE, _MODULES_DEP)
        self.write("/proc/meminfo", _meminfo())
        self.mkdir("/sys/kernel/mm/hugepages/hugepages-2048kB")
        self.mkdir("/sys/kernel/mm/hugepages/hugepages-1048576kB")
        if devices is None:
            devices = _GPU_HOST_DEVICES
            # bluevm-noiommu.xml has no <class> for this GPU: sysfs supplies it
            self.write(_DEVDIR + "0000:04:00.0/class", "0x030000\n")
        for address, (driver, boot_vga) in sorted(devices.items()):
            self.pci_device(address, driver, boot_vga)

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

    def pci_device(self, address, driver=None, boot_vga=None):
        """
        Create the sysfs directory of a PCI device if needed, and set its
        driver link and boot_vga file; None removes them.
        """
        self.mkdir(_DEVDIR + address)
        link = self.path(_DEVDIR + address + "/driver")
        if os.path.lexists(link):
            os.unlink(link)
        if driver:
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink("../../../bus/pci/drivers/" + driver, link)
        boot_vga_path = _DEVDIR + address + "/boot_vga"
        if os.path.exists(self.path(boot_vga_path)):
            self.remove(boot_vga_path)
        if boot_vga is not None:
            self.write(boot_vga_path, boot_vga + "\n")


def _uri(driverxml, fakeuri=None, caps=None, domcaps=None, libver=None):
    """
    Magic test-driver URI for tests/data/testdriver/<driverxml>. driverxml,
    caps and domcaps are file names in tests/data or absolute paths.
    libver fakes the libvirt version, for example 7001000 for 7.1.0.
    """
    path = os.path.join(utils.DATADIR, "testdriver", driverxml)
    uri = "__virtinst_test__test://%s,predictable" % path
    if fakeuri:
        uri += ",fakeuri=%s" % fakeuri
    if caps:
        uri += ",caps=%s" % os.path.join(_CAPSDIR, caps)
    if domcaps:
        uri += ",domcaps=%s" % os.path.join(_CAPSDIR, domcaps)
    if libver:
        uri += ",libver=%d" % libver
    return uri


def _kvm_uri(
    driverxml="bluevm-gpu.xml",
    caps="kvm-x86_64.xml",
    domcaps="kvm-x86_64-domcaps-latest.xml",
    fakeuri="qemu:///system",
    libver=None,
):
    """URI of the fixture as a KVM host, like utils.URIs.kvm_x86"""
    return _uri(driverxml, fakeuri, caps, domcaps, libver)


def _kvm_conn(*args, **kwargs):
    """The fixture as a KVM host: the arguments of _kvm_uri()"""
    return utils.URIs.openconn(_kvm_uri(*args, **kwargs))


def _plain_conn(driverxml="bluevm-gpu.xml"):
    """The fixture on the plain test driver: not a QEMU connection"""
    return utils.URIs.openconn(_uri(driverxml))


def _run(conn, hostfs=None):
    """run_host_checks() as an ordered {check_id: CheckResult} dict"""
    results = hostcheck.run_host_checks(conn, hostfs)
    ret = {result.check_id: result for result in results}
    assert len(ret) == len(results)
    return ret


def _statuses(results):
    return {check_id: result.status for check_id, result in results.items()}


def _fixture_variant(tmp_path, name, replacements):
    """Copy tests/data/capabilities/<name> to tmp_path with string replacements."""
    with open(os.path.join(_CAPSDIR, name), encoding="utf-8") as f:
        text = f.read()
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new)
    path = os.path.join(str(tmp_path), "variant-" + name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _testdriver_variant(tmp_path, name, transform):
    """Copy tests/data/testdriver/<name> to tmp_path, changed by transform(text)."""
    with open(os.path.join(utils.DATADIR, "testdriver", name), encoding="utf-8") as f:
        text = f.read()
    changed = transform(text)
    assert changed != text
    path = os.path.join(str(tmp_path), "variant-" + name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(changed)
    return path


def _addr(text):
    return PCIAddress.from_string(text)


def _hostfs_recorder(monkeypatch, hostfs=None):
    """
    Replace HostFS in the local-host policy (hostfs.local_hostfs()) with a
    stub that records its arguments and returns ``hostfs``, or raises when
    ``hostfs`` is None. Return the list of recorded (args, kwargs).
    """
    built = []

    def fake_hostfs(*args, **kwargs):
        built.append((args, kwargs))
        if hostfs is None:
            raise RuntimeError("the test must not build a HostFS for the real host")
        return hostfs

    monkeypatch.setattr(hostfsmod, "HostFS", fake_hostfs)
    return built


###############
# CheckResult #
###############


def test_check_result():
    result = hostcheck.CheckResult("kvm", OK, "KVM", "detail")
    assert result.check_id == "kvm"
    assert result.status == OK
    assert result.title == "KVM"
    assert result.detail == "detail"
    assert result.advice is None
    assert result.action is None
    assert repr(result) == "<CheckResult kvm ok>"
    # The bluevm-host command that fixes it, never translated
    result = hostcheck.CheckResult("iommu", ERROR, "IOMMU", "detail", "advice", "setup-iommu")
    assert (result.advice, result.action) == ("advice", "setup-iommu")
    assert hostcheck.CheckResult("x", OK, "X", "d", action="setup-x").action == "setup-x"
    # Every INFO that does not say otherwise is a check without an answer
    assert result.note is False
    assert hostcheck.CheckResult("x", INFO, "X", "d", note=True).note is True


def test_advice_text(monkeypatch):
    # bluevm-host and the window render advice the same way, with the
    # window's msgid
    result = hostcheck.CheckResult("kvm", ERROR, "KVM", "detail", "Load the kvm module.")
    assert hostcheck.advice_text(result) == "How to fix: Load the kvm module."
    for advice in (None, ""):
        result_ = hostcheck.CheckResult("kvm", OK, "KVM", "detail", advice)
        assert hostcheck.advice_text(result_) is None
    msgids = []

    def translate(msgid):
        msgids.append(msgid)
        return "<%s>" % msgid

    monkeypatch.setattr(builtins, "_", translate)
    assert hostcheck.advice_text(result) == "<How to fix: Load the kvm module.>"
    assert msgids == ["How to fix: %s"]


#####################################
# Status names and the summary line #
#####################################


def _summary_of(*statuses, notes=0):
    results = [
        hostcheck.CheckResult("check", status, "Title %d" % number, "Detail.")
        for number, status in enumerate(statuses, 1)
    ]
    results += [hostcheck.CheckResult("check", INFO, "Note", "A fact.", note=True)] * notes
    return hostcheck.summarize(results)


def test_status_text():
    texts = [hostcheck.status_text(status) for status in (OK, WARNING, ERROR, INFO)]
    assert texts == ["OK", "Warning", "Error", "Information"]
    assert hostcheck.status_text("bogus") == "bogus"


def test_summarize():
    assert _summary_of(OK, OK) == (OK, "No problems found.")
    # Checks that could not be completed are not a pass (HC-UI-1), and the
    # text names them
    assert _summary_of(OK, INFO) == (
        INFO,
        "No problems found, but 1 check could not be completed: Title 2.",
    )
    assert _summary_of(INFO, OK, INFO) == (
        INFO,
        "No problems found, but 2 checks could not be completed: Title 1, Title 3.",
    )
    assert _summary_of(OK, WARNING) == (WARNING, "1 check has a warning.")
    assert _summary_of(WARNING, INFO, WARNING) == (
        WARNING,
        "2 checks have warnings. 1 check could not be completed: Title 2.",
    )
    assert _summary_of(ERROR) == (ERROR, "1 check failed.")
    assert _summary_of(ERROR, WARNING, INFO, OK, INFO, ERROR) == (
        ERROR,
        "2 checks failed. 1 check has a warning. "
        "2 checks could not be completed: Title 3, Title 5.",
    )
    # An unknown status is not a pass either
    assert _summary_of(OK, "bogus") == (
        INFO,
        "No problems found, but 1 check could not be completed: Title 2.",
    )
    assert _summary_of() == (OK, "No problems found.")


def test_summarize_notes():
    # A note is a complete answer: it changes neither the status nor the text
    for statuses in ((), (OK,), (OK, INFO), (INFO, WARNING), (ERROR, INFO, INFO), (OK, "bogus")):
        for notes in (1, 2):
            assert _summary_of(*statuses, notes=notes) == _summary_of(*statuses)
    assert _summary_of(OK, notes=1) == (OK, "No problems found.")


def _without_group_5(text):
    """bluevm-gpu.xml without IOMMU group 5: only the ready GPU 01:00.0 stays"""
    root = ET.fromstring(text)
    for dev in root.findall("device"):
        group = dev.find("./capability/iommuGroup")
        if group is not None and group.get("number") == "5":
            root.remove(dev)
    return ET.tostring(root, encoding="unicode")


def test_summarize_checks_not_run(tmp_path):
    # HC-UI-1 with real results: remote and test connections read no host
    # files, so some checks are not run. The host has one ready GPU, and the
    # summary must still not say that all is well.
    path = _testdriver_variant(tmp_path, "bluevm-gpu.xml", _without_group_5)
    remote = _kvm_conn(path, fakeuri=_REMOTE)
    results = hostcheck.run_host_checks(remote)
    assert [r.check_id for r in results if r.status != OK] == ["nested", "vfio"]
    titles = ", ".join(r.title for r in results if r.status != OK)
    assert hostcheck.summarize(results) == (
        INFO,
        "No problems found, but 2 checks could not be completed: %s." % titles,
    )

    # Not a QEMU connection either: no KVM, firmware, TPM or SPICE checks
    results = hostcheck.run_host_checks(_plain_conn(path))
    not_run = ["kvm", "nested", "vfio", "firmware", "tpm", "spice"]
    assert [r.check_id for r in results if r.status != OK] == not_run
    titles = ", ".join(r.title for r in results if r.status != OK)
    assert hostcheck.summarize(results) == (
        INFO,
        "No problems found, but 6 checks could not be completed: %s." % titles,
    )


#############################
# Full runs on the fixtures #
#############################


def test_good_host(tmp_path):
    host = _FakeHost(tmp_path)
    results = _run(_kvm_conn(), host.hostfs)

    assert list(results) == _BASE_IDS + [_GPU_READY, _GPU_PROBLEM]
    assert [r.check_id for r in results.values()] == list(results)
    assert _statuses(results) == {
        "kvm": OK,
        "nested": OK,
        "iommu": OK,
        "vfio": OK,
        "hugepages": OK,
        "firmware": OK,
        "tpm": OK,
        "spice": OK,
        "igpu": OK,
        "nvidia": OK,
        _GPU_READY: OK,
        _GPU_PROBLEM: ERROR,
    }
    for result in results.values():
        assert result.title
        assert result.detail
        assert (result.advice is None) == (result.status == OK)

    assert "/dev/kvm exists" in results["kvm"].detail
    assert "kvm_intel nested=Y" in results["nested"].detail
    assert "4 IOMMU groups" in results["iommu"].detail
    assert "loaded" in results["vfio"].detail
    hugepages = results["hugepages"].detail
    assert "2 MiB" in hugepages
    assert "Huge pages in the pool: 0, free: 0." in hugepages
    assert "Reserved" not in hugepages
    assert "1 GiB pages are supported" in hugepages
    assert "Secure Boot" in results["firmware"].detail
    assert "TPM 2.0 (tpm-crb, tpm-tis)" in results["tpm"].detail
    assert "SPICE graphics and the SPICE channel" in results["spice"].detail
    igpu = results["igpu"].detail
    assert "UHD Graphics at 0000:00:02.0 uses the i915 driver" in igpu
    assert "UHD Graphics at 0000:00:02.0 is the boot display" in igpu
    assert results["nvidia"].detail.splitlines() == [
        "GeForce RTX Graphics at 0000:01:00.0",
        "GeForce GTX Graphics at 0000:04:00.0",
    ]

    ready = results[_GPU_READY]
    assert "GeForce RTX Graphics at 0000:01:00.0" in ready.title
    assert ready.detail.splitlines() == [
        "The GPU can be passed to the VM (IOMMU group 1).",
        "The VM gets: GeForce RTX Graphics at 0000:01:00.0, "
        "High Definition Audio Controller at 0000:01:00.1.",
        "PCI bridge that stays with the host: 0000:00:01.0.",
    ]

    problem = results[_GPU_PROBLEM]
    assert "GeForce GTX Graphics at 0000:04:00.0" in problem.title
    # One line per problem device; the root ports of group 5 are allowed.
    # The USB controller uses a host driver (sysfs), so the group is blocked.
    assert problem.detail.splitlines() == [
        "USB 3.2 Host Controller at 0000:05:00.0 shares IOMMU group 5 with the "
        "GPU and uses the xhci_hcd driver."
    ]
    assert "wired to the CPU" in problem.advice
    assert "ACS override" in problem.advice


def test_no_files_test_connection():
    # A test connection without a HostFS never reads host files
    results = _run(_kvm_conn())
    assert list(results) == _BASE_IDS + [_GPU_READY, _GPU_PROBLEM]
    reason = "Host files are not read for test connections."
    for check_id in ("nested", "vfio"):
        assert results[check_id].status == INFO
        assert results[check_id].detail.startswith("Not checked")
        assert reason in results[check_id].detail
    assert results["kvm"].status == OK
    assert reason in results["kvm"].detail
    assert results["iommu"].status == OK
    assert "libvirt reports 4 IOMMU groups" in results["iommu"].detail
    # Page sizes from <host><cpu><pages> of kvm-x86_64.xml
    assert results["hugepages"].status == OK
    assert "libvirt reports these huge page sizes: 2 MiB, 1 GiB." in results["hugepages"].detail
    assert "not supported" not in results["hugepages"].detail
    assert results["igpu"].status == OK
    assert "UHD Graphics at 0000:00:02.0" in results["igpu"].detail
    assert "was not checked" in results["igpu"].detail
    assert _statuses(results)[_GPU_READY] == OK
    # libvirt's test driver drops <driver>: the driver of the USB controller
    # is unknown, so it still blocks the group
    assert _statuses(results)[_GPU_PROBLEM] == ERROR
    assert results[_GPU_PROBLEM].detail == (
        "USB 3.2 Host Controller at 0000:05:00.0 shares IOMMU group 5 with the GPU."
    )


def test_plain_test_driver():
    # Not a QEMU connection: no KVM, firmware, TPM or SPICE checks
    results = _run(_plain_conn())
    assert list(results) == _BASE_IDS + [_GPU_READY, _GPU_PROBLEM]
    for check_id in ("kvm", "firmware", "tpm", "spice"):
        assert results[check_id].status == INFO
        assert "not a QEMU/KVM connection" in results[check_id].detail
    for check_id in ("nested", "vfio"):
        assert results[check_id].status == INFO
    assert results["iommu"].status == OK
    # libvirt's own test-driver capabilities list 4, 8, 2048 and 1048576 KiB pages
    assert results["hugepages"].status == OK
    assert "2 MiB" in results["hugepages"].detail
    assert "8 KiB" not in results["hugepages"].detail
    assert results["igpu"].status == OK
    assert results["nvidia"].status == OK
    assert results[_GPU_READY].status == OK
    assert results[_GPU_PROBLEM].status == ERROR


def test_remote_connection():
    results = _run(_kvm_conn(fakeuri=_REMOTE))
    reason = "Host files are not read for remote connections."
    assert results["nested"].status == INFO
    assert reason in results["nested"].detail
    assert reason in results["igpu"].detail
    # libvirt data still works remotely
    assert results["kvm"].status == OK
    assert results["firmware"].status == OK


def test_injected_hostfs_wins(tmp_path):
    # A HostFS passed by the caller is used even for remote connections
    host = _FakeHost(tmp_path)
    host.write("/sys/module/kvm_intel/parameters/nested", "N\n")
    conn = _kvm_conn(fakeuri=_REMOTE)
    assert _run(conn, host.hostfs)["nested"].status == WARNING


class _LocalRealConn:
    """A test connection that claims to be a real local libvirt connection"""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def is_test(self):
        return False

    def is_really_test(self):
        return False


class _DefaultURITestConn(_LocalRealConn):
    """
    A test-driver connection opened through libvirt's default URI: its
    URI is the plain test driver (is_test()), but it was not opened through
    a magic test URI (is_really_test() is False)
    """

    def is_test(self):
        return True


class _VMMConn:
    """
    Stand-in for virt-manager's vmmConnection: get_backend() returns the
    VirtinstConnection. vmmConnection passes on only some methods; it has
    no is_really_test(), fetch_all_nodedevs() or getDomainCapabilities().
    """

    def __init__(self, backend):
        self._backend = backend

    def get_backend(self):
        return self._backend

    def is_remote(self):
        return self._backend.is_remote()

    def is_test(self):
        return self._backend.is_test()

    def is_qemu(self):
        return self._backend.is_qemu()

    @property
    def caps(self):
        return self._backend.caps

    @property
    def support(self):
        return self._backend.support


def _summary(results):
    return [(r.check_id, r.status, r.detail, r.advice) for r in results.values()]


def test_local_host_policy(tmp_path, monkeypatch):
    # A local real connection reads the real root through HostFS() with no
    # arguments. The stub is in place before the first run, so this test
    # never depends on the tripwire of HostFS.
    host = _FakeHost(tmp_path)
    host.write("/sys/module/kvm_intel/parameters/nested", "N\n")
    built = _hostfs_recorder(monkeypatch, host.hostfs)
    conn = _LocalRealConn(_kvm_conn())
    assert not conn.is_remote()

    results = _run(conn)
    assert built == [((), {})]
    assert results["nested"].status == WARNING
    assert results["vfio"].status == OK
    assert "uses the i915 driver" in results["igpu"].detail


def test_local_host_policy_without_testsuite_env(tmp_path, monkeypatch):
    # tests/test_urls.py and tests/test_inject.py remove VIRTINST_TEST_SUITE
    # for the rest of a session: the policy test still never builds a real
    # HostFS, because the stub replaces it
    monkeypatch.delenv("VIRTINST_TEST_SUITE", raising=False)
    host = _FakeHost(tmp_path)
    real_roots = []
    real_init = HostFS.__init__

    def recording_init(self, root="/"):
        real_roots.append(root)
        real_init(self, root)

    monkeypatch.setattr(HostFS, "__init__", recording_init)
    built = _hostfs_recorder(monkeypatch, host.hostfs)

    results = _run(_LocalRealConn(_kvm_conn()))
    assert built == [((), {})]
    assert not real_roots
    assert results["vfio"].status == OK


def test_default_uri_test_connection(monkeypatch):
    # A test-driver connection opened through libvirt's default URI is a
    # test connection too: no host files
    built = _hostfs_recorder(monkeypatch)
    conn = _DefaultURITestConn(_plain_conn())
    assert conn.is_test()
    assert not conn.is_really_test()
    assert not conn.is_remote()

    results = _run(conn)
    assert not built
    reason = "Host files are not read for test connections."
    for check_id in ("nested", "vfio"):
        assert results[check_id].status == INFO
        assert results[check_id].detail.startswith("Not checked")
        assert reason in results[check_id].detail
    assert reason in results["igpu"].detail


def test_vmm_connection(tmp_path, monkeypatch):
    # virt-manager passes its vmmConnection: the checks use its backend and
    # give the same results as for the backend itself
    host = _FakeHost(tmp_path)
    built = _hostfs_recorder(monkeypatch, host.hostfs)
    backends = [
        _kvm_conn(),
        _kvm_conn(fakeuri=_REMOTE),
        _plain_conn(),
        _LocalRealConn(_kvm_conn()),
    ]
    for backend in backends:
        expected = _run(backend)
        results = _run(_VMMConn(backend))
        assert _summary(results) == _summary(expected)
        for result in results.values():
            assert "The check failed" not in result.detail
    # Only the local real connection reads host files, once per run
    assert built == [((), {})] * 2

    # An injected HostFS wins for a vmmConnection too
    remote = _kvm_conn(fakeuri=_REMOTE)
    assert _summary(_run(_VMMConn(remote), host.hostfs)) == _summary(_run(remote, host.hostfs))
    assert len(built) == 2


############
# IOMMU    #
############


def test_no_iommu_files(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/kernel/iommu_groups")
    host.mkdir("/sys/kernel/iommu_groups")
    results = _run(_kvm_conn("bluevm-noiommu.xml"), host.hostfs)

    assert results["iommu"].status == ERROR
    assert "no IOMMU groups" in results["iommu"].detail
    assert "intel_iommu=on" in results["iommu"].advice
    # 04:00.0 has no <class> in the fixture: found through the sysfs class file
    assert "GeForce GTX Graphics at 0000:04:00.0" in results["nvidia"].detail
    assert list(results) == _BASE_IDS + [_GPU_READY, _GPU_PROBLEM]
    for check_id in (_GPU_READY, _GPU_PROBLEM):
        assert results[check_id].status == ERROR
        assert "IOMMU is off" in results[check_id].detail
        assert "VT-d" in results[check_id].advice


# /proc/interrupts of the reference PC, shortened: a chip of the chipset, one
# of the IOMMU itself, two of devices, and a counter that belongs to no chip
_REMAPPED = """\
            CPU0       CPU1
   0:        136          0  IR-IO-APIC                  2-edge      timer
  25:          0          0  IOMMU-MSI                 368-edge      AMD-Vi0-Evt
  28:          0          0  IR-PCI-MSI-0000:00:01.1     0-edge      PCIe PME, PCIe bwctrl
  47:      25260         66  IR-PCI-MSIX-0000:07:00.3    0-edge      xhci_hcd
 NMI:       5095       5560   Non-maskable interrupts
"""
_NOT_REMAPPED = _REMAPPED.replace("IR-", "")


@pytest.mark.parametrize(
    ("text", "remapped"),
    [
        (_REMAPPED, True),
        (_NOT_REMAPPED, False),
        # One is enough: the chips of the IOMMU itself never have the prefix
        (_NOT_REMAPPED + "  48:  1  0  IR-PCI-MSIX-0000:01:00.0  0-edge  nvidia\n", True),
        # Only the beginning of the name of a chip counts, not the driver
        ("   7:  1  0  AIR-GPIO  3-edge  IR-receiver\n", False),
        ("   7:  1  0  IO-APIC  7-edge  IR-IO-APIC\n", False),
        # Nothing that has a chip
        (None, None),
        ("", None),
        ("            CPU0\n NMI:  5  Non-maskable interrupts\n IR-1:  5  IR-IO-APIC\n", None),
        ("   3:  1  0  None  3\n   4:  1  0  -  4\n   5:\n   6:  1  0\n", None),
    ],
)
def test_parse_interrupt_remapping(text, remapped):
    assert hostcheck.parse_interrupt_remapping(text) is remapped


def test_interrupt_remapping(tmp_path):
    # owner-04: the groups are there, and VFIO refuses every device
    host = _FakeHost(tmp_path)
    detail = _run(_kvm_conn(), host.hostfs)["iommu"].detail
    host.write("/proc/interrupts", _REMAPPED)
    result = _run(_kvm_conn(), host.hostfs)["iommu"]
    assert (result.status, result.detail) == (OK, detail)

    host.write("/proc/interrupts", _NOT_REMAPPED)
    result = _run(_kvm_conn(), host.hostfs)["iommu"]
    assert (result.status, result.title) == (ERROR, "IOMMU")
    assert result.detail == "Interrupt remapping is off, so no PCI device can be given to a VM."
    assert result.advice == (
        "Update the firmware (BIOS) of the motherboard. If it worked before a kernel update, "
        "choose the previous kernel in the boot menu."
    )
    # Without groups the IOMMU itself is off, which has another remedy
    host.remove("/sys/kernel/iommu_groups")
    result = _run(_kvm_conn(), host.hostfs)["iommu"]
    assert (result.status, "no IOMMU groups" in result.detail) == (ERROR, True)


def test_iommu_groups_dir_missing(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/kernel/iommu_groups")
    assert _run(_kvm_conn(), host.hostfs)["iommu"].status == ERROR


def test_no_iommu_no_files():
    # Without files and without groups, <host><iommu support=...> decides
    result = _run(_kvm_conn("bluevm-noiommu.xml"))["iommu"]
    assert result.status == OK
    assert "has an IOMMU" in result.detail

    result = _run(_kvm_conn("bluevm-noiommu.xml", caps="qemu-riscv64.xml"))["iommu"]
    assert result.status == ERROR
    assert "IOMMU is off" in result.detail
    assert "VT-d" in result.advice

    # test-qemu-with-kvm.xml has no <iommu> element
    result = _run(_kvm_conn("bluevm-noiommu.xml", caps="test-qemu-with-kvm.xml"))["iommu"]
    assert result.status == WARNING
    assert "Could not confirm" in result.detail
    assert "test connections" in result.detail


@pytest.mark.parametrize(
    ("text", "vendor"),
    [
        ("AuthenticAMD", "amd"),
        ("HygonGenuine", "amd"),
        ("GenuineIntel", "intel"),
        (" GenuineIntel\n", "intel"),
        ("processor\t: 0\nvendor_id\t: AuthenticAMD\ncpu family\t: 25\n", "amd"),
        # The first vendor_id line counts
        ("vendor_id\t: GenuineIntel\n\nvendor_id\t: AuthenticAMD\n", "intel"),
        ("model name\t: x\nvendor_id:HygonGenuine", "amd"),
        ("vendor_id\t: CentaurHauls\n", "other"),
        ("model name\t: AuthenticAMD\n", "other"),
        ("vendor_id AuthenticAMD", "other"),
        ("authenticamd", "other"),
        ("AuthenticAMD2", "other"),
        ("Intel", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_parse_cpu_vendor(text, vendor):
    assert hostcheck.parse_cpu_vendor(text) == vendor


def _assert_intel_advice(advice):
    assert "VT-d" in advice
    assert '"bluevm-host setup-iommu"' in advice
    assert "intel_iommu=on" in advice
    assert "AMD" not in advice


def _assert_amd_advice(advice):
    # amd_iommu=on is not a valid value: AMD needs no kernel parameter
    assert "AMD-Vi" in advice
    assert "no kernel parameter" in advice
    for text in ("amd_iommu", "intel_iommu", "=", "setup-iommu", "VT-d"):
        assert text not in advice


def _assert_generic_advice(advice):
    assert "VT-d (Intel) or AMD-Vi (AMD)" in advice
    assert '"bluevm-host setup-iommu"' in advice
    assert "intel_iommu=on" in advice
    assert "amd_iommu" not in advice


def test_iommu_advice_vendor(tmp_path):
    # The vendor comes from /proc/cpuinfo when host files are read, else, or
    # when cpuinfo names no known vendor, from the capabilities XML
    host = _FakeHost(tmp_path / "host")
    host.remove("/sys/kernel/iommu_groups")
    caps = {}
    for name in ("AMD", "Hygon", "Zhaoxin"):
        caps[name] = _caps_vendor(tmp_path, "kvm-x86_64.xml", name)
    cases = [
        # (cpuinfo, caps, expected)
        (None, "kvm-x86_64.xml", _assert_intel_advice),
        ("vendor_id\t: AuthenticAMD\n", "kvm-x86_64.xml", _assert_amd_advice),
        ("vendor_id\t: HygonGenuine\n", "kvm-x86_64.xml", _assert_amd_advice),
        ("vendor_id\t: GenuineIntel\n", caps["AMD"], _assert_intel_advice),
        ("vendor_id\t: CentaurHauls\n", caps["AMD"], _assert_amd_advice),
        (None, caps["Hygon"], _assert_amd_advice),
        (None, caps["Zhaoxin"], _assert_generic_advice),
    ]
    for cpuinfo, capsfile, check in cases:
        if cpuinfo is None:
            if os.path.exists(host.path("/proc/cpuinfo")):
                host.remove("/proc/cpuinfo")
        else:
            host.write("/proc/cpuinfo", cpuinfo)
        results = _run(_kvm_conn("bluevm-noiommu.xml", caps=capsfile), host.hostfs)
        assert results["iommu"].status == ERROR
        check(results["iommu"].advice)
        # The GPU checks keep the generic text
        for check_id in (_GPU_READY, _GPU_PROBLEM):
            _assert_generic_advice(results[check_id].advice)
        # No result names a fix command yet (the setup checks of S2 do)
        assert {result.action for result in results.values()} == {None}


def test_iommu_advice_vendor_without_files(tmp_path):
    # Without host files the capabilities XML decides, also for the
    # warning when libvirt reports no IOMMU groups
    checks = {"Intel": _assert_intel_advice, "AMD": _assert_amd_advice}
    checks["Zhaoxin"] = _assert_generic_advice
    for name, check in checks.items():
        for capsname, status in [("qemu-riscv64.xml", ERROR), ("test-qemu-with-kvm.xml", WARNING)]:
            capsfile = _caps_vendor(tmp_path, capsname, name)
            result = _run(_kvm_conn("bluevm-noiommu.xml", caps=capsfile))["iommu"]
            assert result.status == status
            check(result.advice)


def _caps_vendor(tmp_path, capsname, vendor):
    """tests/data/capabilities/<capsname> with the host CPU vendor ``vendor``"""
    if vendor == "Intel":
        return os.path.join(_CAPSDIR, capsname)
    directory = tmp_path / ("caps-" + vendor)
    directory.mkdir(exist_ok=True)
    replacement = ("<vendor>Intel</vendor>", "<vendor>%s</vendor>" % vendor)
    return _fixture_variant(directory, capsname, [replacement])


#######
# KVM #
#######


def test_kvm_missing(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/dev/kvm")
    result = _run(_kvm_conn(), host.hostfs)["kvm"]
    assert result.status == ERROR
    assert "/dev/kvm does not exist" in result.detail
    assert "VT-x" in result.advice

    # test-qemu-no-kvm.xml offers only TCG for x86_64
    result = _run(_kvm_conn(caps="test-qemu-no-kvm.xml"), host.hostfs)["kvm"]
    assert result.status == ERROR
    assert "no KVM support" in result.detail
    assert "/dev/kvm does not exist" in result.detail
    assert "VT-x" in result.advice
    assert "kvm_intel" in result.advice

    # The same without host files
    result = _run(_kvm_conn(caps="test-qemu-no-kvm.xml"))["kvm"]
    assert result.status == ERROR
    assert result.detail == "libvirt reports no KVM support for x86_64 guests."
    assert "VT-x" in result.advice


def test_kvm_not_used(tmp_path):
    # /dev/kvm exists, but libvirt offers no KVM: the kernel side is ready
    host = _FakeHost(tmp_path)
    result = _run(_kvm_conn(caps="test-qemu-no-kvm.xml"), host.hostfs)["kvm"]
    assert result.status == ERROR
    assert "no KVM support" in result.detail
    assert "/dev/kvm exists, so the kernel is ready, but libvirt does not use it" in result.detail
    assert "Restart libvirt" in result.advice
    assert "/dev/kvm" in result.advice
    assert "VT-x" not in result.advice


def test_kvm_no_qemu(tmp_path):
    # test-empty.xml lists no guests at all: QEMU is not installed
    host = _FakeHost(tmp_path)
    for hostfs in (None, host.hostfs):
        result = _run(_kvm_conn(caps="test-empty.xml"), hostfs)["kvm"]
        assert result.status == ERROR
        assert result.detail == "libvirt finds no QEMU for x86_64 guests."
        assert "Install QEMU for x86_64 guests" in result.advice
        assert "qemu-system-x86" in result.advice
        assert "VT-x" not in result.advice

    # qemu-riscv64.xml lists guests, but none for x86_64
    result = _run(_kvm_conn(caps="qemu-riscv64.xml"))["kvm"]
    assert result.status == ERROR
    assert "no QEMU for x86_64" in result.detail
    assert "Install QEMU" in result.advice


def test_nested(tmp_path):
    host = _FakeHost(tmp_path)
    conn = _kvm_conn()

    host.write("/sys/module/kvm_intel/parameters/nested", "N\n")
    result = _run(conn, host.hostfs)["nested"]
    assert result.status == WARNING
    assert "kvm_intel nested=N" in result.detail
    assert "HVCI" in result.detail
    assert "options kvm_intel nested=1" in result.advice

    host.remove("/sys/module/kvm_intel")
    host.write("/sys/module/kvm_amd/parameters/nested", "1\n")
    result = _run(conn, host.hostfs)["nested"]
    assert result.status == OK
    assert "kvm_amd nested=1" in result.detail

    host.write("/sys/module/kvm_amd/parameters/nested", "0\n")
    result = _run(conn, host.hostfs)["nested"]
    assert result.status == WARNING
    assert "options kvm_amd nested=1" in result.advice

    host.write("/sys/module/kvm_amd/parameters/nested", "maybe\n")
    result = _run(conn, host.hostfs)["nested"]
    assert result.status == INFO
    assert "unknown nested value: maybe" in result.detail

    host.remove("/sys/module/kvm_amd")
    result = _run(conn, host.hostfs)["nested"]
    assert result.status == INFO
    assert "neither kvm_intel nor kvm_amd" in result.detail


########
# VFIO #
########


def test_vfio_module_zst(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/module/vfio_pci")
    result = _run(_kvm_conn(), host.hostfs)["vfio"]
    assert result.status == OK
    # Nothing about who loads it: the GPU of a blueVM VM is managed='no', so
    # libvirt neither loads vfio-pci nor binds the card to it (D-01)
    assert result.detail == (
        "The vfio-pci module is available for the running kernel %s." % _RELEASE
    )
    assert result.advice is None


def test_vfio_builtin(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/module/vfio_pci")
    builtin = _MODULES_BUILTIN + "kernel/drivers/vfio/pci/vfio_pci.ko\n"
    host.write("/lib/modules/%s/modules.builtin" % _RELEASE, builtin)
    host.write("/lib/modules/%s/modules.dep" % _RELEASE, _MODULES_DEP_NO_VFIO_PCI)
    result = _run(_kvm_conn(), host.hostfs)["vfio"]
    assert result.status == OK
    assert "built into the running kernel" in result.detail


def test_vfio_missing(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/module/vfio_pci")
    # vfio-pci-core.ko.zst and vfio.ko.zst are listed, vfio-pci is not;
    # lines that name no module file are skipped
    dep = _MODULES_DEP_NO_VFIO_PCI + "\n\nkernel/drivers/vfio/pci/vfio-pci.txt:\n"
    host.write("/lib/modules/%s/modules.dep" % _RELEASE, dep)
    result = _run(_kvm_conn(), host.hostfs)["vfio"]
    assert result.status == ERROR
    assert "not available for the running kernel %s" % _RELEASE in result.detail
    assert "CONFIG_VFIO_PCI" in result.advice
    assert "reboot" not in result.advice


def test_vfio_usr_lib_modules(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/module/vfio_pci")
    host.remove("/lib/modules")
    dep = "kernel/drivers/vfio/pci/vfio-pci.ko.xz: kernel/drivers/vfio/vfio.ko.xz\n"
    host.write("/usr/lib/modules/%s/modules.dep" % _RELEASE, dep)
    assert _run(_kvm_conn(), host.hostfs)["vfio"].status == OK

    # No module directory for the running kernel at all
    host.remove("/usr/lib/modules")
    result = _run(_kvm_conn(), host.hostfs)["vfio"]
    assert result.status == ERROR
    assert "no kernel modules for the running kernel %s" % _RELEASE in result.detail
    assert "reboot" in result.advice


def test_vfio_no_release(tmp_path):
    host = _FakeHost(tmp_path)
    host.remove("/sys/module/vfio_pci")
    host.remove("/proc/sys/kernel/osrelease")
    result = _run(_kvm_conn(), host.hostfs)["vfio"]
    assert result.status == WARNING
    assert "could not be read" in result.detail


##############
# Huge pages #
##############


def test_hugepages_files(tmp_path):
    host = _FakeHost(tmp_path)
    conn = _kvm_conn()

    host.remove("/sys/kernel/mm/hugepages/hugepages-1048576kB")
    # Lines that do not parse are skipped
    meminfo = _meminfo(total=12288, free=12000, size_kib=1048576)
    host.write("/proc/meminfo", meminfo + "Bogus line\nEmpty:\nNotANumber: x kB\n")
    result = _run(conn, host.hostfs)["hugepages"]
    assert result.status == OK
    assert "The default huge page size is 1 GiB" in result.detail
    assert "Huge pages in the pool: 12288, free: 12000." in result.detail
    assert "needs enough free pages" in result.detail
    assert "Reserved" not in result.detail
    assert "1 GiB pages are not supported" in result.detail

    # Sizes that are no whole MiB are shown in KiB
    host.write("/proc/meminfo", _meminfo(size_kib=64))
    assert "huge page size is 64 KiB" in _run(conn, host.hostfs)["hugepages"].detail

    host.write("/proc/meminfo", _meminfo(size_kib=None))
    result = _run(conn, host.hostfs)["hugepages"]
    assert result.status == WARNING
    assert "Hugepagesize" in result.detail
    assert "CONFIG_HUGETLBFS" in result.advice

    host.remove("/proc/meminfo")
    assert _run(conn, host.hostfs)["hugepages"].status == WARNING


def test_hugepages_from_caps(tmp_path):
    # test-qemu-with-kvm.xml has no <pages> in <host><cpu>
    result = _run(_kvm_conn(caps="test-qemu-with-kvm.xml"))["hugepages"]
    assert result.status == INFO
    assert "does not report the host page sizes" in result.detail

    only_base = _fixture_variant(
        tmp_path,
        "kvm-x86_64.xml",
        [
            ("<pages unit='KiB' size='2048'/>", ""),
            ("<pages unit='KiB' size='1048576'/>", ""),
        ],
    )
    result = _run(_kvm_conn(caps=only_base))["hugepages"]
    assert result.status == WARNING
    assert "no huge page sizes" in result.detail
    assert "CONFIG_HUGETLBFS" in result.advice

    # Sizes in another unit or with bad values are ignored
    no_gigantic = _fixture_variant(
        tmp_path,
        "kvm-x86_64.xml",
        [
            (
                "<pages unit='KiB' size='1048576'/>",
                "<pages unit='MiB' size='1024'/><pages unit='KiB' size='bad'/><pages/>",
            )
        ],
    )
    result = _run(_kvm_conn(caps=no_gigantic))["hugepages"]
    assert result.status == OK
    # One size: singular (test_no_files_test_connection has the plural)
    assert "libvirt reports this huge page size: 2 MiB." in result.detail
    assert "1 GiB pages are not supported" in result.detail


####################
# Firmware and TPM #
####################


def test_firmware_tpm_insecure():
    # UEFI without Secure Boot, no TPM block
    results = _run(_kvm_conn(domcaps="kvm-x86_64-domcaps-insecure.xml"))
    assert results["firmware"].status == ERROR
    assert "none of it supports Secure Boot" in results["firmware"].detail
    assert "Secure Boot builds" in results["firmware"].advice
    assert results["tpm"].status == ERROR
    assert "cannot emulate a TPM" in results["tpm"].detail
    # Debian and Ubuntu ship swtpm_setup and swtpm_ioctl in swtpm-tools
    assert "swtpm-tools" in results["tpm"].advice
    assert "swtpm_setup" in results["tpm"].advice


def test_firmware_tpm_old_libvirt():
    # No firmware enum: this libvirt lists firmware files (OVMF with Secure
    # Boot among them) but cannot select one itself. TPM without
    # backendVersion.
    results = _run(_kvm_conn(domcaps="kvm-x86_64-domcaps-oldfirmware.xml"))
    assert results["firmware"].status == ERROR
    assert "cannot select UEFI firmware for a VM by itself" in results["firmware"].detail
    assert "Update libvirt to version 7.2 or later" in results["firmware"].advice
    assert "OVMF" not in results["firmware"].advice
    assert results["tpm"].status == WARNING
    assert "does not report which TPM versions" in results["tpm"].detail
    assert "swtpm-tools" in results["tpm"].advice
    # This libvirt reports no <channel>: the spicevmc channel is assumed,
    # as upstream does
    assert results["spice"].status == OK


def test_firmware_no_efi(tmp_path):
    # The firmware enum exists but lists no efi: OVMF is not installed
    no_efi = _fixture_variant(
        tmp_path, "kvm-x86_64-domcaps-latest.xml", [("<value>efi</value>", "")]
    )
    result = _run(_kvm_conn(domcaps=no_efi))["firmware"]
    assert result.status == ERROR
    assert "offers no UEFI firmware" in result.detail
    assert "OVMF" in result.advice
    assert "Update libvirt" not in result.advice


def test_firmware_libvirt_version():
    # libvirt before 7.2 cannot select firmware by its features (Secure
    # Boot, enrolled keys), which the blueVM profile asks for
    result = _run(_kvm_conn(libver=7001000))["firmware"]
    assert result.status == ERROR
    assert "libvirt 7.1.0 cannot select firmware by its features" in result.detail
    assert "Update libvirt to version 7.2 or later" in result.advice
    assert _run(_kvm_conn(libver=7002000))["firmware"].status == OK


def test_firmware_tpm_no_domcaps():
    # The magic URI without domcaps= makes getDomainCapabilities fail
    results = _run(_kvm_conn(domcaps=None))
    for check_id in ("firmware", "tpm", "spice"):
        assert results[check_id].status == WARNING
        assert "no domain capabilities" in results[check_id].detail
        assert "QEMU for x86_64 guests is installed" in results[check_id].advice
        assert "KVM check" in results[check_id].advice
    assert results["kvm"].status == OK


def test_domcaps_log(tmp_path, monkeypatch, caplog):
    # A host check asks again each time. virt-manager.log has room for 6 MB,
    # so the same 80 kB for each check would push everything else out.
    monkeypatch.setattr(DomainCapabilities, "_logged", {})
    caplog.set_level(logging.DEBUG, logger="virtinst")

    def logged(*params):
        """The end of the only line about the capabilities for ``params``"""
        start = "Fetched domain capabilities for (%s): " % ",".join(map(str, params))
        lines = [record.getMessage() for record in caplog.records]
        caplog.clear()
        [line] = [line for line in lines if line.startswith(start)]
        return line.removeprefix(start)

    def checked(conn):
        conn.invalidate_caps()
        assert _run(conn)["kvm"].status == OK
        return logged(None, "x86_64", "q35", "kvm")

    conn = _kvm_conn()
    full, again = "<domainCapabilities>", "the same XML as before"
    assert checked(conn).startswith(full)
    assert checked(conn) == again
    # Another answer is there in full, for example after an update of QEMU
    no_efi = _fixture_variant(
        tmp_path, "kvm-x86_64-domcaps-latest.xml", [("<value>efi</value>", "")]
    )
    changed = _kvm_conn(domcaps=no_efi)
    assert checked(changed).startswith(full)
    assert checked(changed) == again
    # So is the first one when it comes back: only the last one counts
    assert checked(conn).startswith(full)
    assert checked(conn) == again
    # And the first one for each other kind of VM, none of which takes the
    # place of this one
    for params in (
        ("/usr/bin/qemu-kvm", "x86_64", "q35", "kvm"),
        (None, "i686", "q35", "kvm"),
        (None, "x86_64", "pc", "kvm"),
        (None, "x86_64", "q35", "qemu"),
    ):
        for text in (full, again):
            DomainCapabilities.build_from_params(conn, *params)
            assert logged(*params).startswith(text)
        assert checked(conn) == again


def test_tpm_versions(tmp_path):
    no_tpm2 = _fixture_variant(
        tmp_path, "kvm-x86_64-domcaps-latest.xml", [("<value>2.0</value>", "")]
    )
    result = _run(_kvm_conn(domcaps=no_tpm2))["tpm"]
    assert result.status == ERROR
    assert "not TPM 2.0" in result.detail

    tis_only = _fixture_variant(
        tmp_path, "kvm-x86_64-domcaps-latest.xml", [("<value>tpm-crb</value>", "")]
    )
    result = _run(_kvm_conn(domcaps=tis_only))["tpm"]
    assert result.status == OK
    assert "TPM 2.0 (tpm-tis)" in result.detail

    # hvf-x86_64-domcaps.xml: TPM models but an empty backendModel enum
    result = _run(_kvm_conn(domcaps="hvf-x86_64-domcaps.xml"))["tpm"]
    assert result.status == ERROR
    assert "cannot emulate a TPM" in result.detail


def test_spice_missing(tmp_path):
    # A QEMU built without SPICE, or without one of its modules (PROF-3):
    # libvirt would refuse the SPICE graphics and the spicevmc channel of
    # the blueVM profile
    cases = [
        (["<value>spice</value>"], "does not support SPICE graphics."),
        (["<value>spicevmc</value>"], "does not support the SPICE channel (spicevmc)."),
        (
            ["<value>spice</value>", "<value>spicevmc</value>"],
            "supports neither SPICE graphics nor the SPICE channel.",
        ),
    ]
    for index, (removed, expected) in enumerate(cases):
        variant_dir = tmp_path / str(index)
        variant_dir.mkdir()
        domcaps = _fixture_variant(
            variant_dir, "kvm-x86_64-domcaps-latest.xml", [(value, "") for value in removed]
        )
        results = _run(_kvm_conn(domcaps=domcaps))
        result = results["spice"]
        assert result.status == ERROR
        assert expected in result.detail
        assert "qemu-char-spice" in result.advice
        assert "qemu-system-modules-spice" in result.advice
        assert "Looking Glass" in result.advice
        # The other domcaps checks do not depend on SPICE
        assert (results["firmware"].status, results["tpm"].status) == (OK, OK)


########
# GPUs #
########


def test_igpu_without_driver(tmp_path):
    host = _FakeHost(tmp_path)
    host.pci_device("0000:00:02.0", driver=None, boot_vga="1")
    result = _run(_kvm_conn(), host.hostfs)["igpu"]
    assert result.status == WARNING
    assert "UHD Graphics at 0000:00:02.0 has no kernel driver" in result.detail
    assert "i915 or xe" in result.advice
    assert "primary display" not in result.advice


def test_igpu_bound_to_vfio(tmp_path):
    host = _FakeHost(tmp_path)
    host.pci_device("0000:00:02.0", driver="vfio-pci", boot_vga="1")
    result = _run(_kvm_conn(), host.hostfs)["igpu"]
    assert result.status == WARNING
    assert "is bound to vfio-pci" in result.detail


def test_nvidia_boot_vga(tmp_path):
    host = _FakeHost(tmp_path)
    host.pci_device("0000:00:02.0", driver="i915", boot_vga="0")
    host.pci_device("0000:01:00.0", driver="nvidia", boot_vga="1")
    result = _run(_kvm_conn(), host.hostfs)["igpu"]
    assert result.status == WARNING
    assert "uses the i915 driver" in result.detail
    assert "GeForce RTX Graphics at 0000:01:00.0 is the boot display instead" in result.detail
    assert "primary display" in result.advice
    assert "motherboard" in result.advice

    # Both problems at once
    host.pci_device("0000:00:02.0", driver=None)
    result = _run(_kvm_conn(), host.hostfs)["igpu"]
    assert result.status == WARNING
    assert "i915 or xe" in result.advice
    assert "primary display" in result.advice


def test_no_gpus():
    # Upstream testdriver.xml has PCI devices but no PCI <class>: the GPUs
    # cannot be identified, which is not the same as missing hardware
    results = _run(utils.URIs.open_testdriver_cached())
    assert list(results) == _BASE_IDS
    for check_id in ("igpu", "nvidia"):
        result = results[check_id]
        assert result.status == WARNING
        assert "does not report the class of any PCI device" in result.detail
        assert "Host files are not read for test connections." in result.detail
        assert "5.2" in result.advice


def test_gpus_missing(tmp_path):
    # PCI classes are known, but no device is a display device: the GPUs
    # are missing
    no_display = _testdriver_variant(
        tmp_path,
        "bluevm-gpu.xml",
        lambda text: text.replace("<class>0x030000</class>", "<class>0x120000</class>"),
    )
    results = _run(_kvm_conn(no_display))
    assert list(results) == _BASE_IDS
    assert results["igpu"].status == ERROR
    assert "No Intel or AMD display GPU" in results["igpu"].detail
    assert "integrated graphics" in results["igpu"].advice
    assert results["nvidia"].status == ERROR
    assert "No NVIDIA GPU" in results["nvidia"].detail
    assert "PCIe slot" in results["nvidia"].advice


def test_gpus_no_pci_classes(tmp_path):
    # libvirt before 5.2 reports no PCI <class>
    no_class = _testdriver_variant(
        tmp_path, "bluevm-gpu.xml", lambda text: re.sub(r"\s*<class>0x[0-9a-f]+</class>", "", text)
    )
    results = _run(_kvm_conn(no_class, fakeuri=_REMOTE))
    assert list(results) == _BASE_IDS
    for check_id in ("igpu", "nvidia"):
        result = results[check_id]
        assert result.status == WARNING
        assert "does not report the class of any PCI device" in result.detail
        assert "Host files are not read for remote connections." in result.detail
        assert "Update libvirt to version 5.2" in result.advice


def test_gpus_no_nodedevs(monkeypatch):
    # libvirt's node device driver is missing: listing the node devices
    # fails and virtinst returns none. A fresh connection, because
    # utils.URIs.openconn() fills the node device cache in advance.
    conn = cli.getConnection(_kvm_uri())

    def no_nodedev_driver(*args_ignore):
        raise libvirt.libvirtError("this function is not supported by the connection driver")

    monkeypatch.setattr(conn, "listAllDevices", no_nodedev_driver)
    results = _run(conn)
    assert not conn.fetch_all_nodedevs()
    assert list(results) == _BASE_IDS
    for check_id in ("igpu", "nvidia"):
        result = results[check_id]
        assert result.status == WARNING
        assert result.detail == "libvirt reports no PCI devices, so the GPUs could not be checked."
        assert "node device driver" in result.advice
        assert "virtnodedevd.socket" in result.advice
    # The checks that do not need node devices still work
    assert results["kvm"].status == OK
    assert results["firmware"].status == OK


def test_gpu_group_drivers(tmp_path):
    # Kernel VFIO group viability: the other devices in the IOMMU group of
    # the GPU (0000:04:00.0, group 5 with two root ports and a USB
    # controller) must be bridges, driverless or held by vfio-pci/pci-stub
    host = _FakeHost(tmp_path)
    conn = _kvm_conn()
    usb = "USB 3.2 Host Controller at 0000:05:00.0"
    lead = [
        "The GPU can be passed to the VM (IOMMU group 5).",
        "The VM gets: GeForce GTX Graphics at 0000:04:00.0, "
        "High Definition Audio Controller at 0000:04:00.1.",
        "PCI bridges that stay with the host: 0000:00:1c.0, 0000:00:1c.4.",
    ]

    # No driver: the GPU can go to the VM, but no host driver may bind the
    # USB controller while the VM runs
    host.pci_device("0000:05:00.0", driver=None)
    result = _run(conn, host.hostfs)[_GPU_PROBLEM]
    assert result.status == WARNING
    assert result.detail.splitlines() == lead + [
        usb + " shares IOMMU group 5 with the GPU and has no driver. "
        "No host driver may bind it while the VM runs."
    ]
    assert result.advice.startswith("Leave this device without a driver while the VM runs.")
    assert "wired to the CPU" in result.advice

    # Held by vfio-pci or pci-stub: the host does not use it
    for driver in detect.HOLDING_DRIVERS:
        host.pci_device("0000:05:00.0", driver=driver)
        result = _run(conn, host.hostfs)[_GPU_PROBLEM]
        assert result.status == OK
        assert result.detail.splitlines() == lead + [
            usb + " is in the same IOMMU group and is bound to %s, so the host "
            "does not use it." % driver
        ]

    # Not in sysfs: libvirt's test driver does not report the driver, so it
    # is unknown and blocks
    host.remove(_DEVDIR + "0000:05:00.0")
    result = _run(conn, host.hostfs)[_GPU_PROBLEM]
    assert result.status == ERROR
    assert result.detail == usb + " shares IOMMU group 5 with the GPU."


def test_gpu_usb_controller(tmp_path):
    # S7N-02: the wizard refuses a GPU with a USB controller of its own, also
    # when its IOMMU group can go to a VM. Here the audio function of the
    # second GPU is such a controller.
    def transform(text):
        before, name, after = text.partition("<name>pci_0000_04_00_1</name>")
        return before + name + after.replace("0x040300", "0x0c0330", 1)

    host = _FakeHost(tmp_path / "host")
    conn = _kvm_conn(_testdriver_variant(tmp_path, "bluevm-gpu.xml", transform))

    def check(driver, other="vfio-pci"):
        """``other`` is the driver of the device that shares the IOMMU group"""
        host.pci_device("0000:04:00.1", driver)
        host.pci_device("0000:05:00.0", other)
        results = _run(conn, host.hostfs)
        # The first GPU has none
        assert results[_GPU_READY].status == OK
        return results[_GPU_PROBLEM]

    # The next boot gives the controller to the host again, whoever has it
    # now. Another device without a driver is not worth a word then.
    for driver in ("xhci_hcd", "pci-stub", None):
        for other in ("vfio-pci", None):
            result = check(driver, other)
            assert (result.status, result.detail) == (
                WARNING,
                "This GPU has a USB controller of its own, which some cards use for a USB-C port. "
                "The host takes the controller at every boot, so blueVM cannot give this GPU to a "
                "VM yet.",
            )
            assert result.advice == "The VM needs an NVIDIA GPU without a USB controller."
            assert result.action is None
    # What is wrong with the IOMMU group is said first
    result = check("xhci_hcd", "xhci_hcd")
    assert result.status == ERROR
    assert "shares IOMMU group 5 with the GPU and uses the xhci_hcd driver" in result.detail

    ready = "The GPU can be passed to the VM (IOMMU group 5)."
    result = check("vfio-pci")
    assert (result.status, result.advice) == (OK, None)
    assert result.detail.splitlines()[0] == ready
    # libvirt's test driver does not tell the driver
    host.remove(_DEVDIR + "0000:04:00.1")
    result = _run(conn, host.hostfs)[_GPU_PROBLEM]
    assert (result.status, result.detail.splitlines()[0]) == (OK, ready)


def test_amd_host(tmp_path):
    # bluevm-amd.xml: the GPU shares its group with a PCIe GPP bridge and a
    # "PCIe Dummy Host Bridge", which has no driver and stays with the host
    gpu_id = "gpu-iommu:0000:01:00.0"
    bridges = "PCI bridges that stay with the host: 0000:00:01.0, 0000:00:01.1."
    results = _run(_kvm_conn("bluevm-amd.xml"))
    assert list(results) == _BASE_IDS + [gpu_id]
    assert _statuses(results)[gpu_id] == OK
    assert bridges in results[gpu_id].detail.splitlines()
    assert "Radeon Graphics at 0000:0a:00.0" in results["igpu"].detail
    assert results["nvidia"].detail == "GeForce RTX Graphics at 0000:01:00.0"

    host = _FakeHost(tmp_path, _AMD_HOST_DEVICES)
    results = _run(_kvm_conn("bluevm-amd.xml"), host.hostfs)
    assert results["igpu"].status == OK
    assert "Radeon Graphics at 0000:0a:00.0 uses the amdgpu driver." in results["igpu"].detail
    assert "Radeon Graphics at 0000:0a:00.0 is the boot display." in results["igpu"].detail
    assert results[gpu_id].status == OK
    assert bridges in results[gpu_id].detail.splitlines()

    # A host bridge bound to a host driver blocks the group
    host.pci_device("0000:00:01.0", driver="example_driver")
    result = _run(_kvm_conn("bluevm-amd.xml"), host.hostfs)[gpu_id]
    assert result.status == ERROR
    assert result.detail == (
        "PCIe Dummy Host Bridge at 0000:00:01.0 shares IOMMU group 1 with the "
        "GPU and uses the example_driver driver."
    )


def _gpu(
    address,
    kind,
    product="Test GPU",
    status=detect.IOMMU_READY,
    problems=(),
    peers=(),
    **kwargs,
):
    """A GPUInfo whose only function is the GPU itself"""
    device = detect.PCIDeviceInfo(
        "pci_" + address, _addr(address), product_name=product, pci_class=0x030000, **kwargs
    )
    return detect.GPUInfo(device, kind, [device], status, list(problems), peers)


def test_gpu_details(tmp_path, monkeypatch):
    # Hand-built detect results for the branches the fixtures do not reach
    host = _FakeHost(tmp_path)
    # No sysfs driver link for 00:02.0: the driver libvirt reports is used
    host.pci_device("0000:00:02.0")
    igpu = _gpu(
        "0000:00:02.0",
        detect.GPU_IGPU,
        product=None,
        vendor_id=0x1002,
        product_id=0x150E,
        driver="amdgpu",
        iommu_group=2,
        iommu_members=[_addr("00:02.0")],
    )
    vga = detect.PCIDeviceInfo(
        "pci_0000_01_00_0",
        _addr("01:00.0"),
        product_name="Split GPU",
        pci_class=0x030000,
        iommu_group=1,
        iommu_members=[_addr("01:00.0")],
    )
    audio = detect.PCIDeviceInfo(
        "pci_0000_01_00_1",
        _addr("01:00.1"),
        pci_class=0x040300,
        iommu_group=2,
        iommu_members=[_addr("01:00.1")],
    )
    # Peers of the split GPU: two bridges and a device held by vfio-pci
    peers = [
        detect.PCIDeviceInfo(
            "pci_0000_00_01_%d" % func, _addr("00:01.%d" % func), pci_class=0x060400
        )
        for func in (0, 1)
    ]
    peers.append(
        detect.PCIDeviceInfo(
            "pci_0000_07_00_0",
            _addr("07:00.0"),
            product_name="Held",
            pci_class=0x0C0330,
            driver="vfio-pci",
        )
    )
    split = detect.GPUInfo(vga, detect.GPU_NVIDIA, [vga, audio], detect.IOMMU_READY, [], peers)
    usb = detect.PCIDeviceInfo("pci_0000_03_00_0", _addr("03:00.0"), product_name="Mystery")
    problems = [
        detect.IOMMUProblem(_addr("03:00.0"), detect.PROBLEM_UNKNOWN, usb, 7),
        detect.IOMMUProblem(_addr("03:00.1"), detect.PROBLEM_UNKNOWN, None, 7),
        detect.IOMMUProblem(_addr("02:00.1"), detect.PROBLEM_NO_GROUP, None),
        detect.IOMMUProblem(_addr("02:00.0"), detect.PROBLEM_NO_MEMBERS, None, 7),
        detect.IOMMUProblem(_addr("03:00.2"), "something-new", None, 7),
    ]
    broken = _gpu("0000:02:00.0", detect.GPU_NVIDIA, status=detect.IOMMU_PROBLEM, problems=problems)
    other = _gpu("0000:06:00.0", detect.GPU_OTHER, product="Server VGA")
    # Two devices without a driver in the group: problems that do not block
    driverless = [
        detect.PCIDeviceInfo(
            "pci_0000_09_00_0",
            _addr("09:00.0"),
            product_name="SATA Controller",
            pci_class=0x010601,
            driver_known=True,
        ),
        detect.PCIDeviceInfo(
            "pci_0000_09_00_1", _addr("09:00.1"), pci_class=0x020000, driver_known=True
        ),
    ]
    shared = _gpu(
        "0000:08:00.0",
        detect.GPU_NVIDIA,
        product="Shared GPU",
        problems=[
            detect.IOMMUProblem(info.address, detect.PROBLEM_NO_DRIVER, info, 9)
            for info in driverless
        ],
        peers=driverless,
        iommu_group=9,
    )
    devices = {info.address: info for info in [igpu.device, vga, audio]}
    calls = []

    def fake_read_pci_devices(conn, class_lookup=None, driver_lookup=None):
        calls.append((conn, class_lookup, driver_lookup))
        return devices

    def fake_gpus_from_devices(found):
        assert found is devices
        return [igpu, split, broken, other, shared]

    monkeypatch.setattr(detect, "read_pci_devices", fake_read_pci_devices)
    monkeypatch.setattr(detect, "gpus_from_devices", fake_gpus_from_devices)
    conn = _kvm_conn()
    results = _run(conn, host.hostfs)
    # Detection runs once per run, with the sysfs lookups when files are read
    assert len(calls) == 1
    found_conn, class_lookup, driver_lookup = calls[0]
    assert found_conn is conn
    assert class_lookup(_addr("04:00.0")) == 0x030000
    assert driver_lookup(_addr("01:00.0")) == "nvidia"
    assert driver_lookup(_addr("00:02.0")) == ""
    assert driver_lookup(_addr("0c:00.0")) is None
    # One gpu-iommu result per NVIDIA GPU, none for the other kinds
    assert list(results) == _BASE_IDS + [
        "gpu-iommu:0000:01:00.0",
        "gpu-iommu:0000:02:00.0",
        "gpu-iommu:0000:08:00.0",
    ]
    assert results["igpu"].status == OK
    assert "1002:150e at 0000:00:02.0 uses the amdgpu driver" in results["igpu"].detail
    assert "Server VGA" not in results["nvidia"].detail
    assert "Split GPU at 0000:01:00.0" in results["nvidia"].detail

    ready = results["gpu-iommu:0000:01:00.0"]
    assert ready.status == OK
    assert ready.detail.splitlines() == [
        "The GPU can be passed to the VM (IOMMU groups 1, 2).",
        "The VM gets: Split GPU at 0000:01:00.0, Unknown device at 0000:01:00.1.",
        "PCI bridges that stay with the host: 0000:00:01.0, 0000:00:01.1.",
        "Held at 0000:07:00.0 is in the same IOMMU group and is bound to "
        "vfio-pci, so the host does not use it.",
    ]

    lines = results["gpu-iommu:0000:02:00.0"].detail.splitlines()
    expected = [
        ("Mystery at 0000:03:00.0", "IOMMU group 7", "PCI class is unknown"),
        ("0000:03:00.1", "IOMMU group 7", "libvirt does not report"),
        ("Unknown device at 0000:02:00.1", "has no IOMMU group"),
        ("IOMMU group 7 of Unknown device at 0000:02:00.0", "lists no devices"),
        ("Unknown device at 0000:03:00.2", "(something-new)"),
    ]
    assert len(lines) == len(expected)
    for line, fragments in zip(lines, expected):
        for fragment in fragments:
            assert fragment in line

    warning = results["gpu-iommu:0000:08:00.0"]
    assert warning.status == WARNING
    nodriver = (
        " shares IOMMU group 9 with the GPU and has no driver. No host driver "
        "may bind it while the VM runs."
    )
    assert warning.detail.splitlines() == [
        "The GPU can be passed to the VM (IOMMU group 9).",
        "The VM gets: Shared GPU at 0000:08:00.0.",
        "SATA Controller at 0000:09:00.0" + nodriver,
        "Unknown device at 0000:09:00.1" + nodriver,
    ]
    assert warning.advice.startswith("Leave these devices without a driver while the VM runs.")
    assert "If the host needs one of them" in warning.advice

    # Without host files there are no sysfs lookups
    calls.clear()
    _run(conn)
    assert calls == [(conn, None, None)]


def test_failed_check(monkeypatch):
    def broken_read_pci_devices(*args_ignore):
        raise RuntimeError("nodedev listing failed")

    monkeypatch.setattr(detect, "read_pci_devices", broken_read_pci_devices)
    results = _run(_kvm_conn())
    # The checks that need node devices fail on their own; no gpu-iommu
    # results; the rest runs
    assert list(results) == _BASE_IDS
    for check_id in ("iommu", "igpu", "nvidia"):
        assert results[check_id].status == WARNING
        assert "nodedev listing failed" in results[check_id].detail
        assert results[check_id].advice is None
    assert results["kvm"].status == OK
    assert results["tpm"].status == OK
