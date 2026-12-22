# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Tests of virtinst/bluevm/setupcheck.py: the core checks of "bluevm-host
check" (section 4.2 of docs/rancangan/FASE4-BLUEVM-HOST.md).

FIXTURES holds the negative hosts. Each one runs as root and without root,
where the HostFS denies the root-only paths, and the text scan reads what
every registered provider says about it.
"""

import os
import re

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import hostcheck, hostcli, hostinspect, setupcheck

OK = hostcheck.STATUS_OK
WARNING = hostcheck.STATUS_WARNING
ERROR = hostcheck.STATUS_ERROR
INFO = hostcheck.STATUS_INFO

CHECK_IDS = [
    "container",
    "boot-backend",
    "iommu-params",
    "selinux",
    "secure-boot",
    "libvirt-service",
    "tools",
]
TOOLS = ["grubby", "dracut", "lsinitrd", "modprobe", "restorecon", "systemctl", "rpm"]
KVER = fakes.SysfsBuilder.KERNELS[-1]
ENTRY = "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, KVER)

NEEDS_ROOT_UKI = "Needs root to check: unified kernel images in /boot/efi/EFI/Linux."
NEEDS_ROOT_ENTRIES = "Needs root to check: the boot entries in /boot/loader/entries."
BACKEND_OK = "GRUB with BLS entries managed by grubby."
RUN_SETUP_IOMMU = "Run 'sudo bluevm-host setup-iommu', then restart the computer."
DNF_INSTALL = (
    "sudo dnf install libvirt-daemon-kvm libvirt-daemon-config-network edk2-ovmf swtpm-tools"
)


###########
# Helpers #
###########


class _NoConnection:
    """None of these checks uses libvirt"""

    def __getattr__(self, name):
        raise AssertionError("a setup check used the libvirt connection: %s" % name)


def _host(tmp_path, prepare=None, fresh=True, **kwargs):
    """make_env() over reference_host(), changed by prepare(builder): (env, builder)"""
    env = fakes.make_env(tmp_path, **kwargs)
    builder = fakes.SysfsBuilder(env.root, env)
    builder.reference_host(fresh=fresh)
    if prepare is not None:
        prepare(builder)
    return env, builder


def _check(env, check_id):
    """The results of the provider of ``check_id``"""
    provider = getattr(setupcheck, "check_" + check_id.replace("-", "_"))
    results = provider(env, _NoConnection())
    assert results
    for result in results:
        assert result.check_id == check_id
        assert result.title
        assert result.detail
        if result.status == OK:
            assert (result.advice, result.action) == (None, None)
    return results


def _one(env, check_id):
    results = _check(env, check_id)
    assert len(results) == 1, results
    return results[0]


def _facts(result):
    return (result.status, result.detail, result.advice, result.action)


def _packages(builder, *removed):
    """Remove packages from the rpm database of the fake host"""
    rpm = fakes.FakeRpm(builder.env)
    data = rpm.state.load()
    data["packages"] = {k: v for k, v in data["packages"].items() if k not in removed}
    rpm.state.save(data)


def _grubby_owner(builder, name):
    rpm = fakes.FakeRpm(builder.env)
    data = rpm.state.load()
    data["files"] = {} if name is None else {"/usr/bin/grubby": name}
    rpm.state.save(data)


def _socket(builder, enabled, active):
    units = {"virtqemud.socket": {"enabled": enabled, "active": active}}
    fakes.FakeSystemctl(builder.env).state.save({"units": units, "reloads": []})


def _remove_tools(builder, *names):
    for name in names:
        builder.remove("/usr/bin/" + name)


def _kernelopts(builder):
    options = "title x\nlinux /vmlinuz-%s\ninitrd /initramfs-%s.img\noptions $kernelopts\n"
    builder.write(ENTRY, options % (KVER, KVER), mode=0o600)


def _uki(builder):
    builder.mkdir("/boot/efi/EFI/Linux", 0o700)
    builder.write("/boot/efi/EFI/Linux/%s.efi" % KVER, "", mode=0o700)


def _iommu(builder, vendor, table=True, booted="", etc=None, grub="", groups=False):
    """
    The facts that check "iommu-params" reads. booted, etc and grub are the
    extra arguments of this boot and of the two files; None: no such file
    """
    names = {"amd": "AuthenticAMD", "intel": "GenuineIntel", "other": "CentaurHauls"}
    builder.cpu(names[vendor])
    builder.remove("/sys/firmware/acpi/tables/IVRS")
    if table:
        builder.acpi_table("DMAR" if vendor == "intel" else "IVRS")
    if not groups:
        builder.remove("/sys/kernel/iommu_groups")
    builder.cmdline("BOOT_IMAGE=(hd0,gpt2)/vmlinuz-%s ro %s" % (KVER, booted))
    if etc is not None:
        builder.write("/etc/kernel/cmdline", "ro %s\n" % etc)
    if grub is None:
        builder.remove("/etc/default/grub")
    else:
        text = 'GRUB_CMDLINE_LINUX="rhgb %s"\nGRUB_ENABLE_BLSCFG=true\n' % grub
        builder.write("/etc/default/grub", text)


def _iommu_fixture(*args, **kwargs):
    return lambda builder: _iommu(builder, *args, **kwargs)


def _no_secure_boot_variable(builder):
    builder.remove("/sys/firmware/efi/efivars")


#################
# Fixture hosts #
#################


# What the checks say about the reference host
ROOT_STATUSES = {check_id: [OK] for check_id in CHECK_IDS}
USER_STATUSES = dict(
    ROOT_STATUSES,
    **{
        # The boot entries and the ESP cannot be read
        "boot-backend": [INFO],
        # The second one: the user is not in the libvirt group
        "libvirt-service": [OK, INFO],
    },
)

# name: (what changes on the reference host, the statuses that change as
# root, and without root when they differ from those)
FIXTURES = {
    "container": (
        lambda builder: builder.container_marker("/run/.containerenv"),
        {"container": [ERROR]},
        None,
    ),
    "container-environ": (
        lambda builder: builder.write("/proc/1/environ", b"container=podman\0", mode=0o400),
        {"container": [ERROR]},
        {},
    ),
    "ostree": (
        lambda builder: builder.write("/run/ostree-booted", ""),
        {"boot-backend": [WARNING]},
        None,
    ),
    "sdubby": (
        lambda builder: builder.write("/etc/kernel/install.conf", "layout=bls\n"),
        {"boot-backend": [WARNING]},
        None,
    ),
    "uki-layout": (
        lambda builder: builder.write("/etc/kernel/install.conf", "layout=uki\n"),
        {"boot-backend": [WARNING]},
        None,
    ),
    "uki-files": (_uki, {"boot-backend": [WARNING]}, {}),
    "kernelopts": (_kernelopts, {"boot-backend": [WARNING]}, {}),
    "no-bls": (
        lambda builder: builder.write("/etc/default/grub", 'GRUB_CMDLINE_LINUX="quiet"\n'),
        {"boot-backend": [WARNING]},
        None,
    ),
    "no-grubby": (
        lambda builder: _remove_tools(builder, "grubby"),
        {"boot-backend": [WARNING], "tools": [WARNING]},
        None,
    ),
    "not-rpm": (
        lambda builder: _grubby_owner(builder, None),
        {"boot-backend": [WARNING]},
        None,
    ),
    "amd-no-table": (_iommu_fixture("amd", table=False), {"iommu-params": [ERROR]}, None),
    "amd-inactive": (_iommu_fixture("amd"), {"iommu-params": [ERROR]}, None),
    "amd-off": (
        _iommu_fixture("amd", booted="amd_iommu=off", grub="amd_iommu=off"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "amd-restart": (_iommu_fixture("amd", booted="iommu=off"), {"iommu-params": [WARNING]}, None),
    "amd-invalid-value": (
        _iommu_fixture("amd", booted="amd_iommu=on", grub="amd_iommu=on", groups=True),
        {"iommu-params": [OK, INFO]},
        None,
    ),
    "amd-invalid-value-off": (
        _iommu_fixture("amd", etc="amd_iommu=on"),
        {"iommu-params": [ERROR, INFO]},
        None,
    ),
    "intel": (_iommu_fixture("intel", groups=True), {}, None),
    "intel-no-table": (_iommu_fixture("intel", table=False), {"iommu-params": [ERROR]}, None),
    "intel-off": (_iommu_fixture("intel"), {"iommu-params": [ERROR]}, None),
    "intel-inactive": (
        _iommu_fixture("intel", booted="intel_iommu=on", grub="intel_iommu=on"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "intel-restart": (
        _iommu_fixture("intel", grub="intel_iommu=on"),
        {"iommu-params": [WARNING]},
        None,
    ),
    "intel-other-value": (
        _iommu_fixture("intel", booted="intel_iommu=sm_on", grub="intel_iommu=sm_on"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "other-cpu": (_iommu_fixture("other", table=False), {"iommu-params": [ERROR]}, None),
    "selinux-permissive": (
        lambda builder: builder.selinux("permissive"),
        {"selinux": [INFO]},
        None,
    ),
    "selinux-disabled": (lambda builder: builder.selinux("disabled"), {"selinux": [INFO]}, None),
    "secure-boot-off": (lambda builder: builder.secure_boot(False, "none"), {}, None),
    "secure-boot-unknown": (_no_secure_boot_variable, {"secure-boot": [INFO]}, None),
    "no-libvirt-packages": (
        lambda builder: _packages(builder, *hostinspect.LIBVIRT_PACKAGES),
        {"libvirt-service": [ERROR]},
        {"libvirt-service": [ERROR, INFO]},
    ),
    "old-libvirt": (
        lambda builder: fakes.FakeVirtqemud(builder.env).set_version("6.4.0"),
        {"libvirt-service": [ERROR]},
        {"libvirt-service": [ERROR, INFO]},
    ),
    "socket-disabled": (
        lambda builder: _socket(builder, "disabled", "inactive"),
        {"libvirt-service": [WARNING]},
        {"libvirt-service": [WARNING, INFO]},
    ),
    "all-of-libvirt": (
        lambda builder: (
            _packages(builder, "swtpm-tools"),
            fakes.FakeVirtqemud(builder.env).set_version("6.4.0"),
            _socket(builder, "disabled", "inactive"),
        ),
        {"libvirt-service": [ERROR, ERROR, WARNING]},
        {"libvirt-service": [ERROR, ERROR, WARNING, INFO]},
    ),
    "no-tools": (
        lambda builder: builder.remove("/usr/bin"),
        {"boot-backend": [WARNING], "libvirt-service": [INFO] * 3, "tools": [WARNING]},
        {"boot-backend": [WARNING], "libvirt-service": [INFO] * 4, "tools": [WARNING]},
    ),
    "untrusted-tools": (
        lambda builder: os.chmod(builder.local("/usr/bin"), 0o777),
        {"boot-backend": [WARNING], "libvirt-service": [INFO] * 3, "tools": [WARNING]},
        {"boot-backend": [WARNING], "libvirt-service": [INFO] * 4, "tools": [WARNING]},
    ),
}


def test_bluevm_setupcheck_providers():
    # The S2 providers in the order of section 4.2; hostcli builds the id of
    # a failed check from the name of its function
    names = [name for module, name in hostcli.CHECK_PROVIDERS if module == setupcheck.__name__]
    assert names == ["check_" + check_id.replace("-", "_") for check_id in CHECK_IDS]
    assert [
        setupcheck.CHECK_CONTAINER,
        setupcheck.CHECK_BOOT_BACKEND,
        setupcheck.CHECK_IOMMU_PARAMS,
        setupcheck.CHECK_SELINUX,
        setupcheck.CHECK_SECURE_BOOT,
        setupcheck.CHECK_LIBVIRT_SERVICE,
        setupcheck.CHECK_TOOLS,
    ] == CHECK_IDS


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_setupcheck_reference_host(tmp_path, fresh, euid):
    # A fresh and a configured host say the same: these checks are about the
    # host, not about what blueVM set up
    env, _builder = _host(tmp_path, fresh=fresh, euid=euid)
    version = fakes.FakeVirtqemud.test_driver_version()
    expected = {
        "container": "No sign of a container was found.",
        "boot-backend": BACKEND_OK,
        "iommu-params": (
            "The IOMMU is on. No kernel parameter is needed.\n"
            "Default domain type of the IOMMU groups: DMA-FQ (translated) for 11 groups."
        ),
        "selinux": "SELinux is enforcing.",
        "secure-boot": "Secure Boot is on.\nKernel lockdown mode: integrity.",
        "libvirt-service": "libvirt %s is installed, and virtqemud.socket is enabled." % version,
        "tools": "Every tool that bluevm-host runs is installed and trusted.",
    }
    statuses = ROOT_STATUSES
    if euid:
        statuses = USER_STATUSES
        expected["boot-backend"] += "\n%s\n%s" % (NEEDS_ROOT_UKI, NEEDS_ROOT_ENTRIES)
    for check_id in CHECK_IDS:
        results = _check(env, check_id)
        assert [result.status for result in results] == statuses[check_id], check_id
        assert results[0].detail == expected[check_id]
        assert (results[0].advice, results[0].action) == (None, None)


@pytest.mark.parametrize("euid", [0, 1000])
@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_bluevm_setupcheck_statuses(tmp_path, name, euid):
    # The documented status of every check on every negative host, those that
    # the change does not concern included
    prepare, changes, user_changes = FIXTURES[name]
    env, _builder = _host(tmp_path, prepare, euid=euid)
    expected = dict(ROOT_STATUSES, **changes)
    if euid and user_changes is None:
        expected = dict(USER_STATUSES, **changes)
    elif euid:
        expected = dict(USER_STATUSES, **user_changes)
    found = {}
    for check_id in CHECK_IDS:
        results = _check(env, check_id)
        found[check_id] = [result.status for result in results]
        for result in results:
            assert result.action in (None, "setup-iommu")
            assert result.action is None or result.status == ERROR
    assert found == expected


@pytest.mark.parametrize("euid", [0, 1000])
def test_bluevm_setupcheck_empty_root(tmp_path, euid):
    # A host where nothing can be read: every check still has an answer
    env = fakes.make_env(tmp_path, euid=euid)
    found = {
        check_id: [result.status for result in _check(env, check_id)] for check_id in CHECK_IDS
    }
    assert found == {
        "container": [OK],
        "boot-backend": [WARNING],
        "iommu-params": [ERROR],
        "selinux": [INFO],
        "secure-boot": [INFO],
        "libvirt-service": [INFO] * (4 if euid else 3),
        "tools": [WARNING],
    }


#############
# container #
#############


@pytest.mark.parametrize(
    "marker",
    ["/run/.containerenv", "/run/.toolboxenv", "/.dockerenv", "/run/systemd/container"],
)
def test_bluevm_setupcheck_container(tmp_path, marker):
    env, builder = _host(tmp_path, euid=1000)
    builder.container_marker(marker)
    detail = "bluevm-host is running inside a container (%s); run it on the host." % marker
    assert _facts(_one(env, "container")) == (ERROR, detail, None, None)


def test_bluevm_setupcheck_container_evidence(tmp_path):
    env, builder = _host(tmp_path)
    builder.container_marker("/run/.toolboxenv")
    builder.write("/proc/1/environ", b"A=b\0container=x\x1b[2J\0", mode=0o400)
    result = _one(env, "container")
    assert result.status == ERROR
    # Whoever started the container chose that text
    assert result.detail == (
        "bluevm-host is running inside a container (/run/.toolboxenv, container=x\\x1b[2J in "
        "/proc/1/environ); run it on the host."
    )


################
# boot-backend #
################


@pytest.mark.parametrize(
    ("prepare", "line"),
    [
        (
            FIXTURES["ostree"][0],
            "ostree: this is an ostree or bootc system, whose kernel parameters rpm-ostree changes",
        ),
        (
            FIXTURES["sdubby"][0],
            "sdubby: the kernels are installed for systemd-boot or another boot loader, not for "
            "GRUB",
        ),
        (
            lambda builder: _grubby_owner(builder, "sdubby"),
            "sdubby: the kernels are installed for systemd-boot or another boot loader, not for "
            "GRUB",
        ),
        (
            FIXTURES["uki-files"][0],
            "uki: the host uses unified kernel images, which contain the parameters and the "
            "initramfs",
        ),
        (
            FIXTURES["kernelopts"][0],
            "kernelopts: a boot entry takes its parameters from the variable $kernelopts, and "
            "grubby skips such an entry",
        ),
        (
            FIXTURES["no-bls"][0],
            "no-bls: /etc/default/grub does not set GRUB_ENABLE_BLSCFG=true, so GRUB may not use "
            "the BLS entries",
        ),
        (FIXTURES["no-grubby"][0], "no-grubby: grubby is missing or not trusted"),
        (
            FIXTURES["not-rpm"][0],
            "not-rpm: rpm does not confirm that grubby is the Fedora package",
        ),
        (
            lambda builder: _grubby_owner(builder, "my-grubby"),
            "not-rpm: rpm does not confirm that grubby is the Fedora package",
        ),
    ],
)
def test_bluevm_setupcheck_boot_backend(tmp_path, prepare, line):
    env, _builder = _host(tmp_path, prepare)
    detail = "bluevm-host cannot change kernel parameters or the initramfs on this host:\n" + line
    advice = "Use the tool of the distribution for kernel parameters and the initramfs."
    assert _facts(_one(env, "boot-backend")) == (WARNING, detail, advice, None)


def test_bluevm_setupcheck_boot_backend_reasons(tmp_path):
    # Every reason has a line, in the order of BootSnapshot.reasons, and
    # without root also what could not be checked
    def prepare(builder):
        builder.write("/etc/kernel/install.conf", "layout=uki\n")
        builder.write("/run/ostree-booted", "")
        builder.remove("/etc/default/grub")
        _grubby_owner(builder, None)

    env, _builder = _host(tmp_path / "root", prepare)
    lines = _one(env, "boot-backend").detail.split("\n")
    assert [line.partition(":")[0] for line in lines[1:]] == ["ostree", "uki", "no-bls", "not-rpm"]
    env, _builder = _host(tmp_path / "user", prepare, euid=1000)
    result = _one(env, "boot-backend")
    assert result.status == WARNING
    assert result.detail.split("\n") == lines + [NEEDS_ROOT_ENTRIES]

    # No code can reach the user without its text
    for code in hostinspect.BACKEND_REASONS:
        assert getattr(setupcheck, "_backend_reason_text")(code)


@pytest.mark.parametrize("failing", ["info", "default-index"])
def test_bluevm_setupcheck_boot_backend_default_entry(tmp_path, failing):
    # default_error is about the default entry; check "gpu-binding" and
    # setup-vfio report it, and the backend stays what it is
    env, builder = _host(tmp_path)
    fakes.FakeGrubby(env).script(fail=[failing])
    assert hostinspect.boot_snapshot(env).default_error
    assert _facts(_one(env, "boot-backend")) == (OK, BACKEND_OK, None, None)
    fakes.FakeGrubby(env).script(fail=[])
    builder.default_entry("6.1.0-1.fc45.x86_64")
    assert hostinspect.boot_snapshot(env).default_error == "index -1 names no entry"
    assert _facts(_one(env, "boot-backend")) == (OK, BACKEND_OK, None, None)


def test_bluevm_setupcheck_boot_backend_unreadable(tmp_path):
    # As root: a file system error is no "needs root", and no reason either
    env, builder = _host(tmp_path)
    builder.write("/boot/efi/EFI/Linux", "a file\n")
    result = _one(env, "boot-backend")
    assert result.status == INFO
    first, second = result.detail.split("\n")
    assert first == BACKEND_OK
    assert second.startswith("Could not check for unified kernel images: ")
    assert result.advice is None


################
# iommu-params #
################


AMD_OFF = "The kernel parameters turn the IOMMU off: %s."
AMD_RESTART = (
    "Restart to apply the kernel parameters: this boot still uses %s, which turns the IOMMU off."
)
INACTIVE = "The firmware provides an IOMMU, but the kernel did not turn it on."
INTEL_OFF = "VT-d is off: the kernel turns it on only with the parameter intel_iommu=on."
INTEL_RESTART = (
    "Restart to apply the kernel parameters: intel_iommu=on is configured, but this boot does "
    "not use it."
)
INTEL_EXISTING = "VT-d is off, and bluevm-host does not change the settings that exist for it:"


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        # Removed by setup-iommu: whatever is present, in this boot or in a file
        ({"booted": "amd_iommu=off", "grub": "amd_iommu=off"}, AMD_OFF % "amd_iommu=off"),
        ({"booted": "iommu=off", "etc": "iommu=off"}, AMD_OFF % "iommu=off"),
        ({"booted": "", "etc": "iommu=off"}, AMD_OFF % "iommu=off"),
        (
            {"booted": "iommu=off amd_iommu=off", "grub": "amd_iommu=off"},
            AMD_OFF % "amd_iommu=off iommu=off",
        ),
        # Without the files nothing shows that the next boot is different
        ({"booted": "amd_iommu=off", "grub": None}, AMD_OFF % "amd_iommu=off"),
        # Removed already, but not booted
        ({"booted": "amd_iommu=off"}, AMD_RESTART % "amd_iommu=off"),
        ({"booted": "amd_iommu=off", "etc": "", "grub": None}, AMD_RESTART % "amd_iommu=off"),
        (
            {"booted": "amd_iommu=off iommu=off", "etc": ""},
            AMD_RESTART % "amd_iommu=off iommu=off",
        ),
        # Nothing explains it
        ({}, INACTIVE),
        ({"booted": "amd_iommu=fullflush iommu=pt", "grub": "iommu=pt"}, INACTIVE),
    ],
)
def test_bluevm_setupcheck_iommu_amd(tmp_path, facts, expected):
    env, _builder = _host(tmp_path, _iommu_fixture("amd", **facts), euid=1000)
    result = _one(env, "iommu-params")
    assert result.detail == expected
    if expected == INACTIVE:
        advice = "Read the kernel messages about it: sudo journalctl -k -b | grep 'AMD-Vi'"
        assert (result.status, result.advice, result.action) == (ERROR, advice, None)
    elif expected.startswith("Restart"):
        assert (result.status, result.action) == (WARNING, None)
        assert result.advice.startswith("Restart the computer. If the IOMMU stays off, remove ")
    else:
        assert (result.status, result.advice, result.action) == (
            ERROR,
            RUN_SETUP_IOMMU,
            "setup-iommu",
        )


def test_bluevm_setupcheck_iommu_firmware(tmp_path):
    env, builder = _host(tmp_path, _iommu_fixture("amd", table=False, booted="amd_iommu=off"))
    result = _one(env, "iommu-params")
    assert _facts(result) == (
        ERROR,
        "The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off.",
        'Enable the IOMMU in the firmware settings; "Auto" may not be enough.',
        None,
    )
    _iommu(builder, "intel", table=False, grub="intel_iommu=on")
    assert _facts(_one(env, "iommu-params")) == (
        ERROR,
        "The firmware provides no DMAR table, so the IOMMU (VT-d) is off.",
        "Enable VT-d in the firmware settings.",
        None,
    )
    # The table of the other vendor is no IOMMU for this CPU
    builder.acpi_table("IVRS")
    assert "no DMAR table" in _one(env, "iommu-params").detail
    _iommu(builder, "other")
    assert _facts(_one(env, "iommu-params")) == (
        ERROR,
        "The IOMMU is off, and this CPU is neither from AMD nor from Intel.",
        None,
        None,
    )


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        # What setup-iommu changes
        ({}, INTEL_OFF),
        ({"etc": "", "grub": None}, INTEL_OFF),
        # No file at all is not "configured everywhere"
        ({"grub": None}, INTEL_OFF),
        ({"booted": "intel_iommu=off", "grub": "intel_iommu=off"}, INTEL_OFF),
        ({"booted": "intel_iommu=igfx_off", "grub": "intel_iommu=igfx_off"}, INTEL_OFF),
        ({"booted": "iommu=off", "grub": "iommu=off"}, INTEL_OFF),
        # Configured, not booted
        ({"grub": "intel_iommu=on"}, INTEL_RESTART),
        ({"etc": "intel_iommu=on", "grub": "intel_iommu=on,igfx_off"}, INTEL_RESTART),
        ({"booted": "intel_iommu=off", "etc": "intel_iommu=on", "grub": None}, INTEL_RESTART),
        # Booted with it, and still off
        ({"booted": "intel_iommu=on"}, INACTIVE),
        ({"booted": "intel_iommu=on,sm_on", "grub": "intel_iommu=on,sm_on"}, INACTIVE),
        # What setup-iommu refuses: another value, the same key twice, or
        # places that differ
        ({"booted": "intel_iommu=sm_on", "grub": "intel_iommu=sm_on"}, INTEL_EXISTING),
        (
            {"booted": "intel_iommu=off intel_iommu=off", "grub": "intel_iommu=off"},
            INTEL_EXISTING,
        ),
        (
            {"booted": "", "etc": "intel_iommu=on", "grub": ""},
            INTEL_EXISTING,
        ),
        ({"booted": "intel_iommu=off"}, INTEL_EXISTING),
        ({"booted": "intel_iommu=on iommu=off", "grub": "intel_iommu=on"}, INTEL_RESTART),
        ({"grub": "intel_iommu=on iommu=off"}, INTEL_EXISTING),
        # "on" is a whole word of the value
        ({"booted": "intel_iommu=once", "grub": "intel_iommu=once"}, INTEL_EXISTING),
    ],
)
def test_bluevm_setupcheck_iommu_intel(tmp_path, facts, expected):
    env, _builder = _host(tmp_path, _iommu_fixture("intel", **facts), euid=1000)
    result = _one(env, "iommu-params")
    assert result.detail.split("\n")[0] == expected
    rest = (result.status, result.advice, result.action)
    if expected == INTEL_OFF:
        assert rest == (ERROR, RUN_SETUP_IOMMU, "setup-iommu")
    elif expected == INTEL_RESTART:
        assert rest == (WARNING, "Restart the computer.", None)
    elif expected == INACTIVE:
        advice = "Read the kernel messages about it: sudo journalctl -k -b | grep 'DMAR'"
        assert rest == (ERROR, advice, None)
    else:
        assert (result.status, result.action) == (ERROR, None)
        assert result.advice == (
            "Remove them with 'sudo grubby --update-kernel=ALL --remove-args=\"intel_iommu "
            "iommu=off\"', restart the computer, then run 'sudo bluevm-host setup-iommu'."
        )


def test_bluevm_setupcheck_iommu_intel_settings(tmp_path):
    # Each place with its own values, as they are, but printable
    facts = {"booted": "intel_iommu=off\x1b[2J iommu=off", "etc": "", "grub": "intel_iommu=on"}
    env, _builder = _host(tmp_path, _iommu_fixture("intel", **facts))
    assert _one(env, "iommu-params").detail.split("\n") == [
        INTEL_EXISTING,
        "/proc/cmdline: intel_iommu=off\\x1b[2J iommu=off",
        "/etc/kernel/cmdline: none",
        "GRUB_CMDLINE_LINUX: intel_iommu=on",
    ]


@pytest.mark.parametrize("place", ["booted", "etc", "grub"])
@pytest.mark.parametrize("groups", [True, False])
def test_bluevm_setupcheck_iommu_invalid_value(tmp_path, place, groups):
    # amd_iommu=on is no value that the kernel knows; saying so is all
    facts = {"groups": groups, place: "amd_iommu=on"}
    env, _builder = _host(tmp_path / "amd", _iommu_fixture("amd", **facts), euid=1000)
    first, second = _check(env, "iommu-params")
    assert first.status == (OK if groups else ERROR)
    assert first.action is None
    assert _facts(second) == (
        INFO,
        "The kernel parameter amd_iommu=on is present. It is not a valid value, so the kernel "
        "ignores it.",
        None,
        None,
    )
    # It means nothing to another CPU
    env, _builder = _host(tmp_path / "intel", _iommu_fixture("intel", **facts), euid=1000)
    assert "amd_iommu" not in _one(env, "iommu-params").detail


@pytest.mark.parametrize(
    ("types", "line"),
    [
        ({}, "DMA-FQ (translated) for 11 groups."),
        ({0: "identity"}, "DMA-FQ (translated) for 10 groups, identity (passthrough) for 1 group."),
        (
            {0: "DMA", 1: "auto\x1b"},
            "DMA (translated) for 1 group, DMA-FQ (translated) for 9 groups, auto\\x1b for 1 "
            "group.",
        ),
        (dict.fromkeys(range(11)), None),
    ],
)
def test_bluevm_setupcheck_iommu_domain_types(tmp_path, types, line):
    env, builder = _host(tmp_path, euid=1000)
    for number, text in types.items():
        path = "/sys/kernel/iommu_groups/%d/type" % number
        if text is None:
            builder.remove(path)
        else:
            builder.write(path, text + "\n")
    expected = ["The IOMMU is on. No kernel parameter is needed."]
    if line:
        expected.append("Default domain type of the IOMMU groups: " + line)
    result = _one(env, "iommu-params")
    assert (result.status, result.detail.split("\n")) == (OK, expected)
    _iommu(builder, "intel", groups=True)
    result = _one(env, "iommu-params")
    expected[0] = "The IOMMU is on. The kernel parameters need no change."
    assert (result.status, result.detail.split("\n")) == (OK, expected)


###########################
# SELinux and Secure Boot #
###########################


def test_bluevm_setupcheck_selinux(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    no_need = " blueVM does not need SELinux to be permissive or disabled."
    assert _facts(_one(env, "selinux")) == (OK, "SELinux is enforcing.", None, None)
    builder.selinux("permissive")
    assert _facts(_one(env, "selinux")) == (INFO, "SELinux is permissive." + no_need, None, None)
    builder.selinux("disabled")
    assert _facts(_one(env, "selinux")) == (INFO, "SELinux is disabled." + no_need, None, None)
    # A state that cannot be read is no disabled one (R5-S-09)
    builder.mkdir("/sys/fs/selinux/enforce")
    assert _facts(_one(env, "selinux")) == (OK, "SELinux is enforcing.", None, None)


@pytest.mark.parametrize(
    ("enabled", "lockdown", "expected"),
    [
        (True, "integrity", (OK, "Secure Boot is on.\nKernel lockdown mode: integrity.")),
        (False, "none", (OK, "Secure Boot is off.\nKernel lockdown mode: none.")),
        (True, None, (OK, "Secure Boot is on.")),
        (
            None,
            "confidentiality",
            (
                INFO,
                "The Secure Boot state is not known: the firmware variable is missing or cannot "
                "be read.\nKernel lockdown mode: confidentiality.",
            ),
        ),
    ],
)
def test_bluevm_setupcheck_secure_boot(tmp_path, enabled, lockdown, expected):
    env, builder = _host(tmp_path, euid=1000)
    builder.secure_boot(bool(enabled), lockdown or "none")
    if enabled is None:
        _no_secure_boot_variable(builder)
    if lockdown is None:
        builder.remove("/sys/kernel/security/lockdown")
    assert _facts(_one(env, "secure-boot")) == (*expected, None, None)


###################
# libvirt-service #
###################


def test_bluevm_setupcheck_libvirt_packages(tmp_path):
    env, builder = _host(tmp_path)
    _packages(builder, "swtpm-tools", "libvirt-daemon-config-network")
    detail = "These packages are not installed: libvirt-daemon-config-network, swtpm-tools."
    # The advice always has the whole command of the design
    assert _facts(_one(env, "libvirt-service")) == (ERROR, detail, DNF_INSTALL, None)
    # Without libvirt itself its version is no second finding
    _packages(builder, *hostinspect.LIBVIRT_PACKAGES)
    fakes.FakeVirtqemud(env).set_version("missing")
    fakes.FakeVirtqemud(env).set_version("missing", daemon="libvirtd")
    result = _one(env, "libvirt-service")
    assert (result.status, result.advice) == (ERROR, DNF_INSTALL)
    assert result.detail == (
        "These packages are not installed: libvirt-daemon-kvm, libvirt-daemon-config-network, "
        "edk2-ovmf, swtpm-tools."
    )


@pytest.mark.parametrize(
    ("version", "status"),
    [("6.5.0", OK), ("6.10.0", OK), ("10.0.0", OK), ("6.4.9", ERROR), ("5.10.0", ERROR)],
)
def test_bluevm_setupcheck_libvirt_version(tmp_path, version, status):
    env, _builder = _host(tmp_path)
    fakes.FakeVirtqemud(env).set_version(version)
    result = _one(env, "libvirt-service")
    assert result.status == status
    if status == OK:
        assert result.detail == (
            "libvirt %s is installed, and virtqemud.socket is enabled." % version
        )
    else:
        assert result.detail == (
            "libvirt %s is too old: only 6.5.0 and later run the hook scripts in "
            "/etc/libvirt/hooks/qemu.d." % version
        )
        assert result.advice == "Update the host to a release with a newer libvirt."


def test_bluevm_setupcheck_libvirt_socket(tmp_path):
    env, builder = _host(tmp_path)
    advice = "sudo systemctl enable --now virtqemud.socket"
    for enabled, active, detail in (
        ("disabled", "inactive", "virtqemud.socket is not enabled."),
        ("disabled", "active", "virtqemud.socket is not enabled."),
        ("enabled", "inactive", "virtqemud.socket is not started."),
    ):
        _socket(builder, enabled, active)
        assert _facts(_one(env, "libvirt-service")) == (WARNING, detail, advice, None)
    _socket(builder, "enabled", "active")
    assert _one(env, "libvirt-service").status == OK


def test_bluevm_setupcheck_libvirt_no_answer(tmp_path):
    # A tool that gives no answer leaves its question open: INFO, no advice
    env, builder = _host(tmp_path)
    expected = {
        "rpm": "Could not check the packages of libvirt: rpm gave no answer.",
        "virtqemud": "Could not read the version of libvirt.",
        "systemctl": "Could not check virtqemud.socket: systemctl gave no answer.",
    }
    for tool, detail in expected.items():
        _remove_tools(builder, tool)
        assert _facts(_one(env, "libvirt-service")) == (INFO, detail, None, None)
        builder.tool(tool)
    _remove_tools(builder, *expected)
    results = _check(env, "libvirt-service")
    assert [_facts(result) for result in results] == [
        (INFO, detail, None, None) for detail in expected.values()
    ]


GROUP_TEXT = (
    "%s is not in the libvirt group. Members of the libvirt group manage system VMs without a "
    "password, including giving VMs host disks and devices; treat it like administrator rights. "
    "Without it, virt-manager asks for the administrator password when it connects."
)
GROUP_ADVICE = "If you want that, run 'sudo usermod -aG libvirt %s', then log out and in again."


def _nss(gid=1000, members=(), user="user"):
    return fakes.FakeNSS({1000: (user, gid)}, {"libvirt": (980, list(members))})


@pytest.mark.parametrize(
    ("kwargs", "name"),
    [
        # Unprivileged, or root through pkexec or sudo: the user who asked
        ({"euid": 1000}, "user"),
        ({"environ": {"PKEXEC_UID": "1000"}}, "user"),
        ({"environ": {"SUDO_UID": "1000"}}, "user"),
        # Root itself needs no group
        ({}, None),
        ({"environ": {"SUDO_UID": "0"}}, None),
        # A member, by the member list or by the primary group
        ({"euid": 1000, "nss": _nss(members=["other", "user"])}, None),
        ({"euid": 1000, "nss": _nss(gid=980)}, None),
        ({"euid": 1000, "nss": _nss(members=["other"])}, "user"),
        # No such group: libvirt is not installed, which is the finding then
        ({"euid": 1000, "nss": fakes.FakeNSS(groups={"kvm": (36, [])})}, None),
    ],
)
def test_bluevm_setupcheck_libvirt_group(tmp_path, kwargs, name):
    env, _builder = _host(tmp_path, **kwargs)
    results = _check(env, "libvirt-service")
    assert results[0].status == OK
    if name is None:
        assert len(results) == 1
        return
    assert len(results) == 2
    assert results[1].title == "libvirt group"
    assert _facts(results[1]) == (INFO, GROUP_TEXT % name, GROUP_ADVICE % name, None)


def test_bluevm_setupcheck_libvirt_group_names(tmp_path):
    # A uid without a name gets no command; a name is quoted for the shell
    env, _builder = _host(tmp_path / "uid", environ={"PKEXEC_UID": "4242"})
    result = _check(env, "libvirt-service")[1]
    assert _facts(result) == (INFO, GROUP_TEXT % "4242", None, None)
    env, _builder = _host(tmp_path / "name", euid=1000, nss=_nss(user="DOMAIN\\a b\x1b"))
    result = _check(env, "libvirt-service")[1]
    assert result.detail == GROUP_TEXT % "DOMAIN\\a b\\x1b"
    assert result.advice == GROUP_ADVICE % "'DOMAIN\\a b\x1b'"


#########
# tools #
#########


def test_bluevm_setupcheck_tools(tmp_path):
    env, builder = _host(tmp_path, euid=1000)
    intro = (
        "These tools are missing, or they are not files in /usr/bin or /usr/sbin that only root "
        "can change. The bluevm-host commands that need them do not work, and their rollback "
        "does not either:"
    )
    advice = (
        "Install the packages with 'sudo dnf install %s'; for a package that is installed "
        "already, use 'reinstall' instead of 'install'."
    )
    every = "setup-iommu, setup-vfio, remove-vfio, install-hooks, remove-hooks"
    lines = {
        "grubby": ("grubby", "setup-iommu, setup-vfio"),
        "dracut": ("dracut", "setup-vfio, remove-vfio"),
        "lsinitrd": ("dracut", "setup-vfio, remove-vfio"),
        "modprobe": ("kmod", "setup-vfio"),
        "restorecon": ("policycoreutils", every),
        "systemctl": ("systemd", "install-hooks, remove-hooks"),
        "rpm": ("rpm", "setup-iommu, setup-vfio"),
    }
    assert list(lines) == TOOLS
    for tool, (package, commands) in lines.items():
        # Missing, then a file that others can change
        path = "/usr/bin/" + tool
        builder.remove(path)
        for step in ("missing", "untrusted"):
            if step == "untrusted":
                builder.write(path, "", mode=0o777)
            detail = "%s\n%s, needed by: %s" % (intro, tool, commands)
            expected = (WARNING, detail, advice % package, None)
            assert _facts(_one(env, "tools")) == expected, step
        builder.tool(tool)
        assert _one(env, "tools").status == OK
    # All of them: one line per tool, each package once
    _remove_tools(builder, *TOOLS)
    result = _one(env, "tools")
    names = [line.partition(",")[0] for line in result.detail.split("\n")[1:]]
    assert names == TOOLS
    assert "'sudo dnf install grubby dracut kmod policycoreutils systemd rpm'" in result.advice


#########################
# The texts and "check" #
#########################


# What no text may suggest (section 4.2)
FORBIDDEN = re.compile(
    r"permissive|setenforce|setsebool|virt_hooks_unconfined|amd_iommu=on"
    r"|(?:disable[sd]?|disabling) secure ?boot",
    re.IGNORECASE,
)
# The sentences that state a fact and use such a word, as the design has
# them; only a detail may contain them
FACTS = (
    "SELinux is permissive.",
    "blueVM does not need SELinux to be permissive or disabled.",
    "The kernel parameter amd_iommu=on is present.",
)


def _bad_words(detail, advice):
    """The forbidden words in the texts of one result"""
    for sentence in FACTS:
        detail = (detail or "").replace(sentence, "")
    return FORBIDDEN.findall(detail) + FORBIDDEN.findall(advice or "")


@pytest.mark.parametrize(
    ("detail", "advice", "found"),
    [
        ("SELinux is permissive.", None, []),
        ("SELinux should be permissive.", None, ["permissive"]),
        ("", "SELinux is permissive.", ["permissive"]),
        ("", "Run 'setenforce 0'", ["setenforce"]),
        ("setsebool -P virt_hooks_unconfined on", "", ["setsebool", "virt_hooks_unconfined"]),
        ("Try to disable Secure Boot.", None, ["disable Secure Boot"]),
        ("", "Disabling Secure Boot helps.", ["Disabling Secure Boot"]),
        ("", "Add amd_iommu=on.", ["amd_iommu=on"]),
        ("Secure Boot is off.", "sudo bluevm-host setup-iommu", []),
    ],
)
def test_bluevm_setupcheck_scan_finds(detail, advice, found):
    assert _bad_words(detail, advice) == found


@pytest.mark.parametrize("euid", [0, 1000])
@pytest.mark.parametrize("name", ["reference", "configured", *sorted(FIXTURES)])
def test_bluevm_setupcheck_texts(tmp_path, name, euid):
    # Every registered provider, those of other slices included, through the
    # command itself: it changes nothing, and no text weakens the host
    prepare = FIXTURES[name][0] if name in FIXTURES else None
    connect = fakes.reference_connect()
    fresh = name != "configured"
    env, _builder = _host(tmp_path, prepare, fresh=fresh, euid=euid, connect=connect)
    code, out, err = fakes.assert_read_only(env, ["check", "--json"])
    assert err == ""
    obj = fakes.json_objects(out)[0]
    assert code == obj["exit"]
    for result in obj["results"]:
        assert not _bad_words(result["detail"], result["advice"]), result
    # The results of these checks are in the output, none as a failed check
    found = {check_id: [] for check_id in CHECK_IDS}
    for result in obj["results"]:
        if result["id"] in found:
            assert not result["detail"].startswith("The check failed"), result
            found[result["id"]].append(result["status"])
    assert found == {
        check_id: [result.status for result in _check(env, check_id)] for check_id in CHECK_IDS
    }
    code, out, err = fakes.assert_read_only(env, ["check"])
    assert (code, err) == (obj["exit"], "")
    # Whatever the host holds, the terminal gets printable lines
    assert all(line.isprintable() for line in out.split("\n"))
