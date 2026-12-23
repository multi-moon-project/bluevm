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

import itertools
import logging
import os
import re
import shlex
from types import SimpleNamespace

import pytest

from tests import bluevm_fakes as fakes
from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import
from virtinst.bluevm import bootargs, hostcheck, hostcli, hostinspect, setupcheck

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
TOOLS = ["grubby", "dracut", "lsinitrd", "modprobe", "restorecon", "systemctl"]
TOOLS += ["systemd-tmpfiles", "rpm"]
KVER = fakes.SysfsBuilder.KERNELS[-1]
ENTRY = "/boot/loader/entries/%s-%s.conf" % (fakes.MACHINE_ID, KVER)

NEEDS_ROOT_ENVIRON = "Needs root to check: the environment of process 1 in /proc/1/environ."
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
        # Any INFO that is not a note says what it could not find out
        still_open = re.search("Needs root|Could not|is not known", result.detail)
        assert result.note == (result.status == INFO and not still_open), result.detail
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


def _sdubby(builder):
    """The host as the package sdubby sets it up: its grubby is for systemd-boot"""
    _grubby_owner(builder, "sdubby")
    builder.write("/etc/kernel/install.conf", "BOOT_ROOT=/boot/efi\n")


def _kernelopts(builder):
    options = "title x\nlinux /vmlinuz-%s\ninitrd /initramfs-%s.img\noptions $kernelopts\n"
    builder.write(ENTRY, options % (KVER, KVER))


def _uki(builder):
    builder.mkdir("/boot/efi/EFI/Linux", 0o700)
    builder.write("/boot/efi/EFI/Linux/%s.efi" % KVER, "", mode=0o700)


def _boot_entries(builder, default, others=""):
    """Give the default boot entry and the other ones these extra arguments"""
    text = "title %(title)s\nlinux %(linux)s\ninitrd %(initrd)s\noptions root=UUID=x ro %(args)s\n"
    for entry in fakes.FakeGrubby(builder.env).entries():
        args = default if entry["path"] == ENTRY else others
        builder.write(entry["path"], text % dict(entry, args=args))


def _iommu(builder, vendor, table=True, booted="", etc=None, grub="", entry="", groups=False):
    """
    The facts that check "iommu-params" reads. booted, etc, grub and entry
    are the extra arguments of this boot, of the two files and of the
    default boot entry. etc=None: there is no /etc/kernel/cmdline.
    grub=None: GRUB_CMDLINE_LINUX is empty.
    """
    names = {"amd": "AuthenticAMD", "intel": "GenuineIntel", "other": "CentaurHauls"}
    builder.cpu(names[vendor])
    builder.remove("/sys/firmware/acpi/tables/IVRS")
    if table:
        builder.acpi_table("DMAR" if vendor == "intel" else "IVRS")
    if not groups:
        builder.remove("/sys/kernel/iommu_groups")
    builder.cmdline("BOOT_IMAGE=(hd0,gpt2)/vmlinuz-%s ro %s" % (KVER, booted))
    if etc is None:
        builder.remove("/etc/kernel/cmdline")
    else:
        builder.write("/etc/kernel/cmdline", "root=UUID=x ro %s\n" % etc)
    grub = "" if grub is None else "rhgb " + grub
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"%s"' % grub)
    _boot_entries(builder, entry)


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
    "sdubby": (_sdubby, {"boot-backend": [WARNING]}, None),
    "systemd-boot-layout": (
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
        lambda builder: builder.grub_defaults(GRUB_ENABLE_BLSCFG="false"),
        {"boot-backend": [WARNING]},
        None,
    ),
    "savedefault": (
        lambda builder: builder.grub_defaults(GRUB_SAVEDEFAULT="true"),
        {"boot-backend": [INFO]},
        {},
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
    "amd-stale-entry": (
        _iommu_fixture("amd", booted="iommu=off", entry="iommu=off"),
        {"iommu-params": [ERROR]},
        {"iommu-params": [WARNING]},
    ),
    "amd-not-everywhere": (
        _iommu_fixture("amd", etc="iommu=off iommu=off"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "amd-off-ostree": (
        lambda builder: (
            _iommu(builder, "amd", booted="amd_iommu=off", grub="amd_iommu=off"),
            builder.write("/run/ostree-booted", ""),
        ),
        {"boot-backend": [WARNING], "iommu-params": [ERROR]},
        None,
    ),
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
    # Only the Host Check says something about it
    "not-remapped": (lambda builder: builder.interrupts(remapped=False), {}, None),
    "intel": (_iommu_fixture("intel", groups=True), {}, None),
    "intel-no-table": (_iommu_fixture("intel", table=False), {"iommu-params": [ERROR]}, None),
    "intel-off": (_iommu_fixture("intel"), {"iommu-params": [ERROR]}, None),
    "intel-inactive": (
        _iommu_fixture("intel", booted="intel_iommu=on", grub="intel_iommu=on"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "intel-restart": (
        _iommu_fixture("intel", grub="intel_iommu=on", entry="intel_iommu=on"),
        {"iommu-params": [WARNING]},
        None,
    ),
    # /etc/default/grub was edited by hand, which changes no boot entry
    "intel-stale-entry": (
        _iommu_fixture("intel", grub="intel_iommu=on"),
        {"iommu-params": [ERROR]},
        {"iommu-params": [WARNING]},
    ),
    "intel-igfx-off": (
        _iommu_fixture("intel", booted="intel_iommu=igfx_off"),
        {"iommu-params": [ERROR]},
        None,
    ),
    "intel-empty-grub-restart": (
        _iommu_fixture("intel", etc="intel_iommu=on", grub=None, entry="intel_iommu=on"),
        {"iommu-params": [WARNING]},
        None,
    ),
    "intel-empty-grub-active": (
        _iommu_fixture(
            "intel", booted="intel_iommu=on", grub=None, entry="intel_iommu=on", groups=True
        ),
        {},
        None,
    ),
    # A normal user does not see that the boot entry has no intel_iommu=on
    "intel-only-booted": (
        _iommu_fixture("intel", booted="intel_iommu=on", grub="intel_iommu=on", groups=True),
        {"iommu-params": [WARNING]},
        {},
    ),
    "amd-only-grub-argument": (
        lambda builder: (
            _iommu(builder, "amd", booted="iommu=off", etc="iommu=off"),
            builder.grub_defaults(GRUB_CMDLINE_LINUX="iommu=off"),
        ),
        {"iommu-params": [ERROR]},
        None,
    ),
    "intel-off-uki": (
        lambda builder: (
            _iommu(builder, "intel", booted="iommu=off", grub="iommu=off"),
            builder.write("/etc/kernel/install.conf", "layout=uki\n"),
        ),
        {"boot-backend": [WARNING], "iommu-params": [ERROR]},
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
        expected["container"] += "\n" + NEEDS_ROOT_ENVIRON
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
            # No check offers what another one says is not possible here
            if found.get("boot-backend") == [WARNING]:
                assert result.action is None
                assert "sudo grubby" not in (result.advice or "")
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
            FIXTURES["systemd-boot-layout"][0],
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
            "no-bls: GRUB_ENABLE_BLSCFG in /etc/default/grub is not true, or the file cannot be "
            "read, so GRUB may not use the BLS entries",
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
        builder.grub_defaults(GRUB_ENABLE_BLSCFG="false")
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
    error = "the saved default entry names no boot entry"
    assert hostinspect.boot_snapshot(env).default_error == error
    assert _facts(_one(env, "boot-backend")) == (OK, BACKEND_OK, None, None)
    builder.grub_defaults(GRUB_DEFAULT="0")
    assert "GRUB_DEFAULT is '0'" in hostinspect.boot_snapshot(env).default_error
    assert _facts(_one(env, "boot-backend")) == (OK, BACKEND_OK, None, None)


def test_bluevm_setupcheck_boot_backend_savedefault(tmp_path):
    # As root a complete answer, so a note; without root something is open
    text = (
        "GRUB_SAVEDEFAULT is true in /etc/default/grub: an entry that is started by hand in the "
        "boot menu becomes the default entry."
    )
    env, builder = _host(tmp_path / "root", FIXTURES["savedefault"][0])
    result = _one(env, "boot-backend")
    assert _facts(result) == (INFO, BACKEND_OK + "\n" + text, None, None)
    assert result.note
    # A reason lists the notes too
    builder.write("/run/ostree-booted", "")
    result = _one(env, "boot-backend")
    assert (result.status, result.detail.split("\n")[-1]) == (WARNING, text)
    env, _builder = _host(tmp_path / "user", FIXTURES["savedefault"][0], euid=1000)
    result = _one(env, "boot-backend")
    lines = [BACKEND_OK, NEEDS_ROOT_UKI, NEEDS_ROOT_ENTRIES, text]
    assert _facts(result) == (INFO, "\n".join(lines), None, None)
    assert not result.note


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
AMD_REFUSED = (
    "The IOMMU is off, and bluevm-host does not change the settings for it, because they are not "
    "the same everywhere or one occurs twice:"
)
INACTIVE = "The firmware provides an IOMMU, but the kernel did not turn it on."
INTEL_OFF = "VT-d is off: the kernel turns it on only with the parameter intel_iommu=on."
INTEL_RESTART = (
    "Restart to apply the kernel parameters: intel_iommu=on is configured, but this boot was "
    "started with other parameters."
)
INTEL_REFUSED = "VT-d is off, and bluevm-host does not change the settings that exist for it:"
LOST = (
    "The IOMMU is on, but a restart or a new kernel may turn it off, because other kernel "
    "parameters are configured: %s"
)
RESTART_AND_SETUP = "Restart the computer. Then run 'sudo bluevm-host setup-iommu'."
ENTRY_DIFFERS = (
    "The IOMMU is off, and a restart does not apply the configured kernel parameters, because the "
    "default boot entry has other ones:"
)
NOT_ON_THIS_HOST = "bluevm-host cannot change kernel parameters on this host (%s)."
BY_COMMAND = "Run 'sudo grubby --update-kernel=ALL%s', then restart the computer."
THEN_SETUP_IOMMU = (
    "Run 'sudo grubby --update-kernel=ALL%s', restart the computer, then run 'sudo bluevm-host "
    "setup-iommu'."
)
BY_TOOL = "%s with the tool of the distribution, then restart the computer."
# Without root nobody has looked at what grubby would change
ASK_ROOT = "Run 'sudo bluevm-host check': it can read the boot entries and names the command."
LAST_GRUB_ARGUMENT = (
    "bluevm-host does not change this, because GRUB_CMDLINE_LINUX in /etc/default/grub would have "
    "no argument left, and grubby adds none to an empty value, so the change could not be undone."
)
MKCONFIG = (
    "GRUB_CMDLINE_LINUX in /etc/default/grub is empty or not set, and grubby leaves it that way, "
    "so a later grub2-mkconfig writes the boot entries without %s."
)
IGFX_OFF_STAYS = (
    " igfx_off stays: it keeps VT-d off for the integrated graphics, and some computers show no "
    "picture without it."
)
FIRMWARE = {
    "amd": (
        "The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off.",
        'Enable the IOMMU in the firmware settings; "Auto" may not be enough.',
    ),
    "intel": (
        "The firmware provides no DMAR table, so the IOMMU (VT-d) is off.",
        "Enable VT-d in the firmware settings.",
    ),
}

ON = "intel_iommu=on"
OFF = "intel_iommu=off"
IGFX_OFF = "intel_iommu=igfx_off"
ON_IGFX_OFF = "intel_iommu=on,igfx_off"

# The rules of the check, which are those of setup-iommu (section 6.1).
# name: (the CPU, (the extra arguments of this boot, of /etc/kernel/cmdline
# and of GRUB_CMDLINE_LINUX), the finding, (what grubby has to remove, what
# it has to set)). None: there is no such file, or the variable is empty,
# which is no place then (R-04). The findings:
# active: the kernel made IOMMU groups. lost: the same, but no file has what
# the next start needs for that. firmware: the ACPI table is missing.
# inactive: no argument explains that there are no groups.
# setup: setup-iommu makes the change. refused: it does not.
# restart: the files are right already.
IOMMU_RULES = {
    "amd-active": ("amd", ("", None, ""), "active", ("", "")),
    "intel-active": ("intel", (ON, None, ON), "active", ("", "")),
    # Only one file has it, but the boot entry may have it too
    "amd-active-one-file": ("amd", ("", "iommu=off", ""), "active", ("", "")),
    "intel-active-one-file": ("intel", (ON, ON, OFF), "active", ("", "")),
    # The kernel turned VT-d on by itself
    "intel-active-default": ("intel", ("", None, ""), "active", ("", "")),
    # GRUB_CMDLINE_LINUX and GRUB_CMDLINE_LINUX_DEFAULT have it
    "intel-active-twice": ("intel", (ON + " " + ON, ON + " " + ON, ON), "active", ("", "")),
    "amd-lost": ("amd", ("", None, "iommu=off"), "lost", ("iommu=off", "")),
    "amd-lost-etc": (
        "amd",
        ("iommu=pt", "amd_iommu=off", "iommu=off"),
        "lost",
        ("amd_iommu=off iommu=off", ""),
    ),
    "intel-lost": ("intel", (ON, None, ""), "lost", ("", ON)),
    "intel-lost-etc": ("intel", (ON, OFF, "iommu=off " + ON), "lost", ("iommu=off", ON)),
    "intel-lost-default": ("intel", ("", None, OFF), "lost", ("", ON)),
    "intel-lost-twice": ("intel", (ON + " " + ON, None, ""), "lost", ("", ON)),
    # The arguments do not matter
    "amd-firmware": ("amd", ("iommu=off", None, "iommu=off"), "firmware", ("", "")),
    "intel-firmware": ("intel", ("", None, ON), "firmware", ("", "")),
    "other-cpu": ("other", ("iommu=off", None, ""), "other", ("", "")),
    # AMD: nothing turns it off
    "amd-none": ("amd", ("", None, ""), "inactive", ("", "")),
    "amd-none-etc": ("amd", ("", "", ""), "inactive", ("", "")),
    "amd-other-values": (
        "amd",
        ("amd_iommu=fullflush iommu=pt iommu=pt", "iommu=soft", "amd_iommu=force_enable"),
        "inactive",
        ("", ""),
    ),
    # AMD: every place has the same, once; another key does not matter
    "amd-off": ("amd", ("iommu=off", None, "iommu=off"), "setup", ("iommu=off", "")),
    "amd-off-etc": (
        "amd",
        ("amd_iommu=off", "amd_iommu=off", "amd_iommu=off"),
        "setup",
        ("amd_iommu=off", ""),
    ),
    "amd-off-both": (
        "amd",
        ("iommu=off amd_iommu=off", None, "amd_iommu=off iommu=off"),
        "setup",
        ("amd_iommu=off iommu=off", ""),
    ),
    "amd-off-other-key": (
        "amd",
        ("amd_iommu=off iommu=pt iommu=pt", None, "amd_iommu=off iommu=soft"),
        "setup",
        ("amd_iommu=off", ""),
    ),
    # AMD: gone from the files, but this boot had it
    "amd-restart": ("amd", ("amd_iommu=off", None, ""), "restart", ("amd_iommu=off", "")),
    "amd-restart-both": (
        "amd",
        ("amd_iommu=off iommu=off", "", "iommu=pt"),
        "restart",
        ("amd_iommu=off iommu=off", ""),
    ),
    "amd-restart-twice": (
        "amd",
        ("iommu=off iommu=off", "", ""),
        "restart",
        ("iommu=off iommu=off", ""),
    ),
    # AMD: not in every place. What only a file has did not turn this boot's
    # IOMMU off.
    "amd-not-in-etc": ("amd", ("iommu=off", "", "iommu=off"), "refused", ("iommu=off", "")),
    "amd-not-in-grub": ("amd", ("iommu=off", "iommu=off", ""), "refused", ("iommu=off", "")),
    "amd-not-booted": ("amd", ("", "iommu=off", "iommu=off"), "refused", ("iommu=off", "")),
    "amd-only-etc": ("amd", ("", "amd_iommu=off", ""), "refused", ("amd_iommu=off", "")),
    "amd-only-grub": ("amd", ("", None, "iommu=off"), "refused", ("iommu=off", "")),
    "amd-one-of-two": (
        "amd",
        ("amd_iommu=off iommu=off", None, "amd_iommu=off"),
        "refused",
        ("amd_iommu=off iommu=off", ""),
    ),
    # AMD: twice in one place, or next to another value of its key
    "amd-twice": (
        "amd",
        ("iommu=off iommu=off", None, "iommu=off iommu=off"),
        "refused",
        ("iommu=off iommu=off", ""),
    ),
    "amd-twice-in-grub": (
        "amd",
        ("iommu=off", "iommu=off", "iommu=off iommu=off iommu=off"),
        "refused",
        ("iommu=off iommu=off iommu=off", ""),
    ),
    "amd-two-values": (
        "amd",
        ("iommu=off iommu=pt", None, "iommu=off iommu=pt"),
        "refused",
        ("iommu=off", ""),
    ),
    # Intel: this boot asked for it
    "intel-booted": ("intel", (ON, None, ON), "inactive", ("", "")),
    "intel-booted-only": ("intel", ("intel_iommu=sm_on,on", "", OFF), "inactive", ("", "")),
    # Intel: every place has the same, once; another key does not matter
    "intel-none": ("intel", ("", None, ""), "setup", ("", ON)),
    "intel-none-etc": ("intel", ("", "", ""), "setup", ("", ON)),
    "intel-off": ("intel", (OFF, None, OFF), "setup", ("", ON)),
    "intel-igfx-off": ("intel", (IGFX_OFF, IGFX_OFF, IGFX_OFF), "setup", ("", ON_IGFX_OFF)),
    "intel-iommu-off": ("intel", ("iommu=off", None, "iommu=off"), "setup", ("iommu=off", ON)),
    "intel-igfx-off-iommu-off": (
        "intel",
        (IGFX_OFF + " iommu=off", None, "iommu=off " + IGFX_OFF),
        "setup",
        ("iommu=off", ON_IGFX_OFF),
    ),
    "intel-other-key": ("intel", ("iommu=pt iommu=pt", None, "iommu=soft"), "setup", ("", ON)),
    # Intel: every file has it, but this boot did not
    "intel-restart": ("intel", ("", None, ON), "restart", ("", ON)),
    "intel-restart-etc": ("intel", (OFF, "intel_iommu=on,sm_on", ON), "restart", ("", ON)),
    "intel-restart-twice": ("intel", (ON + " " + OFF, None, ON), "restart", ("", ON)),
    "intel-restart-iommu-off": (
        "intel",
        (ON + " iommu=off", None, ON),
        "restart",
        ("iommu=off", ON),
    ),
    "intel-restart-igfx-off": (
        "intel",
        (IGFX_OFF, ON_IGFX_OFF, "intel_iommu=igfx_off,on"),
        "restart",
        ("", ON_IGFX_OFF),
    ),
    # Intel: only one of the files has it
    "intel-only-etc": ("intel", ("", ON, ""), "refused", ("intel_iommu", ON)),
    "intel-not-in-etc": ("intel", ("", "", ON), "refused", ("intel_iommu", ON)),
    # Intel: a value that setup-iommu does not replace, or not everywhere
    "intel-other-value": (
        "intel",
        ("intel_iommu=sm_on", None, "intel_iommu=sm_on"),
        "refused",
        ("intel_iommu", ON),
    ),
    "intel-whole-word": (
        "intel",
        ("intel_iommu=once", None, "intel_iommu=once"),
        "refused",
        ("intel_iommu", ON),
    ),
    "intel-bare-key": (
        "intel",
        ("intel_iommu", None, "intel_iommu"),
        "refused",
        ("intel_iommu", ON),
    ),
    "intel-off-booted": ("intel", (OFF, None, ""), "refused", ("intel_iommu", ON)),
    "intel-off-configured": ("intel", ("", OFF, OFF), "refused", ("intel_iommu", ON)),
    # Intel: twice in one place, also when one of the two is "on"
    "intel-off-twice": (
        "intel",
        (OFF + " " + OFF, None, OFF + " " + OFF),
        "refused",
        ("intel_iommu", ON),
    ),
    "intel-on-and-off": ("intel", ("", None, ON + " " + OFF), "refused", ("intel_iommu", ON)),
    # Intel: iommu=off beats intel_iommu=on, and has the rules of AMD
    "intel-on-iommu-off": (
        "intel",
        (ON + " iommu=off", None, ON + " iommu=off"),
        "refused",
        ("intel_iommu iommu=off", ON),
    ),
    "intel-iommu-off-booted": ("intel", ("iommu=off", None, ""), "refused", ("iommu=off", ON)),
    "intel-iommu-off-not-in-etc": (
        "intel",
        ("iommu=off", "", "iommu=off"),
        "refused",
        ("iommu=off", ON),
    ),
    "intel-iommu-off-twice": (
        "intel",
        ("iommu=off iommu=off", None, "iommu=off iommu=off"),
        "refused",
        ("iommu=off iommu=off", ON),
    ),
    "intel-iommu-two-values": (
        "intel",
        ("iommu=off iommu=pt", None, "iommu=off iommu=pt"),
        "refused",
        ("iommu=off", ON),
    ),
    # Intel: igfx_off is never dropped, whatever place has it
    "intel-igfx-off-booted": ("intel", (IGFX_OFF, None, ""), "refused", ("", ON_IGFX_OFF)),
    "intel-igfx-off-dropped": ("intel", (IGFX_OFF, None, ON), "refused", ("", ON_IGFX_OFF)),
    "intel-igfx-off-one-file": ("intel", ("", ON, ON_IGFX_OFF), "refused", ("", ON_IGFX_OFF)),
    "intel-igfx-off-other-flag": (
        "intel",
        ("intel_iommu=igfx_off,sm_on", None, "intel_iommu=igfx_off,sm_on"),
        "refused",
        ("", ON_IGFX_OFF),
    ),
    "intel-igfx-off-iommu-off-twice": (
        "intel",
        (IGFX_OFF + " iommu=off", None, IGFX_OFF + " iommu=off iommu=off"),
        "refused",
        ("iommu=off iommu=off", ON_IGFX_OFF),
    ),
    # Without a place GRUB_CMDLINE_LINUX the other two decide
    "amd-no-grub": ("amd", ("iommu=off", "iommu=off", None), "setup", ("iommu=off", "")),
    "amd-no-grub-restart": ("amd", ("iommu=off", "", None), "restart", ("iommu=off", "")),
    "amd-no-grub-restart-pt": (
        "amd",
        ("amd_iommu=off", "iommu=pt", None),
        "restart",
        ("amd_iommu=off", ""),
    ),
    "amd-no-grub-active": ("amd", ("iommu=pt", "", None), "active", ("", "")),
    # intel_iommu= means nothing there, so nobody added it
    "amd-no-grub-active-other": ("amd", (ON, ON, None), "active", ("", "")),
    "intel-no-grub": ("intel", ("", "", None), "setup", ("", ON)),
    "intel-no-grub-off": ("intel", (OFF, OFF, None), "setup", ("", ON)),
    "intel-no-grub-restart": ("intel", ("", ON, None), "restart", ("", ON)),
    "intel-no-grub-igfx-off": (
        "intel",
        (IGFX_OFF, "iommu=pt " + ON_IGFX_OFF, None),
        "restart",
        ("", ON_IGFX_OFF),
    ),
    "intel-no-grub-active": ("intel", (ON, None, None), "active", ("", "")),
    "intel-no-grub-active-other": (
        "intel",
        ("intel_iommu=on,sm_on", "intel_iommu=on,sm_on", None),
        "active",
        ("", ""),
    ),
    "intel-no-grub-inactive": ("intel", (ON, ON, None), "inactive", ("", "")),
    "intel-no-grub-refused": ("intel", (OFF, ON + " " + OFF, None), "refused", ("intel_iommu", ON)),
    "other-no-grub": ("other", ("iommu=pt", None, None), "other", ("", "")),
    # No file is a place then, so no file can have the change already (R-01)
    "amd-no-files": ("amd", ("iommu=off", None, None), "setup", ("iommu=off", "")),
    "intel-no-files": ("intel", ("", None, None), "setup", ("", ON)),
}

# The arguments that a later grub2-mkconfig drops, for the rows of
# IOMMU_RULES where setup-iommu can have added them. No other row says it.
MKCONFIG_DROPS = {
    "amd-no-grub-restart-pt": "iommu=pt",
    "amd-no-grub-active": "iommu=pt",
    "intel-no-grub-restart": ON,
    "intel-no-grub-igfx-off": ON_IGFX_OFF + " iommu=pt",
    "intel-no-grub-active": ON,
    "intel-no-grub-inactive": ON,
    "intel-no-grub-refused": ON,
}

# What only root knows. name: (the CPU, the places, (the extra arguments of
# the default boot entry, of the other entries), the finding as root, the
# change, what of the change only the other entries have), as in
# IOMMU_RULES, with one more finding:
# stale: the files are right, but the default boot entry is not
ENTRY_RULES = {
    "amd-other-argument": (
        "amd",
        ("iommu=off", None, ""),
        ("amd_iommu=off", ""),
        "stale",
        ("amd_iommu=off iommu=off", ""),
        "",
    ),
    "amd-stale-older-entries": (
        "amd",
        ("iommu=off", None, ""),
        ("iommu=off", "iommu=pt amd_iommu=off iommu=off"),
        "stale",
        ("amd_iommu=off iommu=off", ""),
        "amd_iommu=off",
    ),
    "amd-more-copies": (
        "amd",
        ("iommu=off", None, ""),
        ("iommu=off iommu=off", ""),
        "stale",
        ("iommu=off iommu=off", ""),
        "",
    ),
    "amd-older-entries": (
        "amd",
        ("iommu=off", None, "iommu=off iommu=off"),
        ("iommu=off", "amd_iommu=off"),
        "refused",
        ("amd_iommu=off iommu=off iommu=off", ""),
        "amd_iommu=off",
    ),
    "amd-default-entry-right": (
        "amd",
        ("iommu=off", None, ""),
        ("", "iommu=off iommu=off"),
        "restart",
        ("iommu=off iommu=off", ""),
        "",
    ),
    "intel-iommu-off": (
        "intel",
        ("", None, ON),
        (ON + " iommu=off", ""),
        "stale",
        ("iommu=off", ON),
        "",
    ),
    # A restart would turn VT-d on, but without the igfx_off of this boot
    "intel-igfx-off-dropped": (
        "intel",
        (IGFX_OFF, None, ON_IGFX_OFF),
        (ON, ""),
        "stale",
        ("", ON_IGFX_OFF),
        "",
    ),
    "intel-igfx-off": ("intel", ("", None, ON), (IGFX_OFF, ""), "stale", ("", ON_IGFX_OFF), ""),
    "intel-stale-older-entries": (
        "intel",
        ("", ON, ON),
        ("", "quiet iommu=off iommu.strict=1 " + IGFX_OFF),
        "stale",
        ("iommu=off", ON_IGFX_OFF),
        "iommu=off " + IGFX_OFF,
    ),
    "intel-igfx-off-older-entries": (
        "intel",
        (OFF, None, ""),
        (OFF, IGFX_OFF),
        "refused",
        ("", ON_IGFX_OFF),
        IGFX_OFF,
    ),
    "intel-other-value-older-entries": (
        "intel",
        ("iommu=off", None, ""),
        ("", "intel_iommu=sm_on"),
        "refused",
        ("intel_iommu iommu=off", ON),
        "intel_iommu=sm_on",
    ),
    "intel-default-entry-right": (
        "intel",
        ("", None, ON),
        (ON, IGFX_OFF + " iommu=off"),
        "restart",
        ("iommu=off", ON_IGFX_OFF),
        "",
    ),
}


def _iommu_answers(vendor, places, finding, change, entry=None, others=""):
    """
    What the check says about a row of IOMMU_RULES or ENTRY_RULES, as
    _facts(): on a host that bluevm-host can change, without root ("user"),
    as "root" and as root that does not know which entry is the default one
    ("no-default"), and on an "ostree" host. ``entry``: the extra arguments
    of the default boot entry, for the finding "stale". ``others``: what
    only other boot entries have.
    """
    remove, add = change
    tokens = " ".join(dict.fromkeys(arg for arg in remove.split() if "=" in arg))
    keys = {arg.partition("=")[0] for arg in (remove + " " + add).split()}
    kept = IGFX_OFF_STAYS if "igfx_off" in add else ""
    # Without igfx_off, setup-iommu sets the argument from a clean state
    then_setup = vendor == "intel" and finding == "refused" and not kept
    options = ' --remove-args="%s"' % remove if remove else ""
    options += ' --args="%s"' % add if add and not then_setup else ""
    by_command = (THEN_SETUP_IOMMU if then_setup else BY_COMMAND) % options + kept
    what = ["Set " + add] if add else []
    what += ["remove " + tokens if add else "Remove " + tokens] if tokens else []
    by_tool = BY_TOOL % " and ".join(what) + kept

    def settings(header, default_entry=None, only_others=""):
        names = ("/proc/cmdline", "/etc/kernel/cmdline", "GRUB_CMDLINE_LINUX")
        lines = [header]
        for name, args in (*zip(names, places), ("default boot entry", default_entry)):
            if args is not None:
                found = [arg for arg in args.split() if arg.partition("=")[0] in keys]
                lines.append("%s: %s" % (name, " ".join(found) or "none"))
        if only_others:
            lines.append("boot entries: " + only_others)
        return "\n".join(lines)

    ostree = "\n" + NOT_ON_THIS_HOST % "ostree"
    if finding == "setup":
        detail = AMD_OFF % tokens if vendor == "amd" else INTEL_OFF
        answer = (ERROR, detail, RUN_SETUP_IOMMU, "setup-iommu")
        other = (ERROR, detail + ostree, by_tool, None)
        return {"user": answer, "root": answer, "no-default": answer, "ostree": other}
    if finding == "refused":
        header = AMD_REFUSED if vendor == "amd" else INTEL_REFUSED
        root = (ERROR, settings(header, only_others=others), by_command, None)
        return {
            "user": (ERROR, settings(header), ASK_ROOT, None),
            "root": root,
            "no-default": root,
            "ostree": (ERROR, settings(header) + ostree, by_tool, None),
        }
    if finding in ("restart", "stale"):
        detail = AMD_RESTART % tokens if vendor == "amd" else INTEL_RESTART
        restart = "Restart the computer."
        answers = {
            who: (WARNING, detail, "%s If the IOMMU stays off: %s" % (restart, advice), None)
            for who, advice in (
                ("user", ASK_ROOT),
                ("no-default", by_command),
                ("ostree", by_tool),
            )
        }
        answers["root"] = (WARNING, detail, restart, None)
        if finding == "stale":
            answers["root"] = (ERROR, settings(ENTRY_DIFFERS, entry, others), by_command, None)
        return answers
    if finding == "inactive":
        advice = "Read the kernel messages about it: sudo journalctl -k -b | grep '%s'"
        advice = advice % {"amd": "AMD-Vi", "intel": "DMAR"}[vendor]
        answer = (ERROR, INACTIVE, advice, None)
    elif finding == "firmware":
        answer = (ERROR, *FIRMWARE[vendor], None)
    elif finding == "other":
        detail = "The IOMMU is off, and this CPU is neither from AMD nor from Intel."
        answer = (ERROR, detail, None, None)
    else:
        assert finding in ("active", "lost")
        needs = {
            "amd": "No kernel parameter is needed.",
            "intel": "The kernel parameters need no change.",
        }
        types = "Default domain type of the IOMMU groups: DMA-FQ (translated) for 11 groups."
        answer = (OK, "The IOMMU is on. %s\n%s" % (needs[vendor], types), None, None)
    answers = dict.fromkeys(("user", "root", "no-default", "ostree"), answer)
    if finding == "lost":
        detail = LOST % "; ".join(settings("").split("\n")[1:]) + "\n" + types
        answers["user"] = answers["no-default"] = (WARNING, detail, RESTART_AND_SETUP, None)
        # Root sees that a restart changes nothing: the boot entries have the
        # arguments of this boot
        answers["root"] = (WARNING, detail, by_command, None)
    return answers


def _with_mkconfig(answers, dropped):
    """
    ``answers`` when a later grub2-mkconfig drops the arguments
    ``dropped``, which nothing says on an ostree host
    """
    answers = dict(answers)
    if dropped:
        for who in ("user", "root", "no-default"):
            status, detail, *rest = answers[who]
            answers[who] = (status, detail + "\n" + MKCONFIG % dropped, *rest)
    return answers


def _iommu_host(tmp_path, vendor, places, finding):
    """The host of a row, as root and without root: (root, user, builder)"""
    facts = dict(zip(("booted", "etc", "grub"), places))
    facts.update(table=finding not in ("firmware", "other"), groups=finding in ("active", "lost"))
    root, builder = _host(tmp_path, _iommu_fixture(vendor, **facts))
    return root, fakes.make_env(tmp_path, euid=1000), builder


@pytest.mark.parametrize("name", sorted(IOMMU_RULES))
def test_bluevm_setupcheck_iommu_rules(tmp_path, name):
    vendor, places, finding, change = IOMMU_RULES[name]
    dropped = MKCONFIG_DROPS.get(name)
    answers = _with_mkconfig(_iommu_answers(vendor, places, finding, change), dropped)
    root, user, builder = _iommu_host(tmp_path, vendor, places, finding)
    # The arguments of this boot are still those of its boot entry
    _boot_entries(builder, places[0], places[0])
    assert _facts(_one(user, "iommu-params")) == answers["user"]
    if finding == "restart":
        stale = _iommu_answers(vendor, places, "stale", change, places[0])
        stale = _with_mkconfig(stale, dropped)
        assert _facts(_one(root, "iommu-params")) == stale["root"]
        # Then those of the default entry are changed too
        _boot_entries(builder, places[1] if places[2] is None else places[2], places[0])
    assert _facts(_one(root, "iommu-params")) == answers["root"]
    # Root that does not know the default entry still names the command, but
    # without the entries no command may change them
    fakes.FakeGrubby(root).script(fail=["default-index"])
    assert _facts(_one(root, "iommu-params")) == answers["no-default"]
    fakes.FakeGrubby(root).script(fail=["info"])
    facts = _facts(_one(root, "iommu-params"))
    if finding in ("setup", "refused", "restart"):
        assert (facts[0], facts[3]) == (answers["user"][0], None)
        assert "Find out why 'sudo grubby --info=ALL' fails." in facts[2]
        assert "--update-kernel" not in facts[2]
    else:
        assert facts == answers["user"]
    builder.write("/run/ostree-booted", "")
    for env in (root, user):
        assert _facts(_one(env, "iommu-params")) == answers["ostree"]


@pytest.mark.parametrize("name", sorted(ENTRY_RULES))
def test_bluevm_setupcheck_iommu_entries(tmp_path, name):
    vendor, places, entries, finding, change, others = ENTRY_RULES[name]
    answers = _iommu_answers(vendor, places, finding, change, entries[0], others)
    root, _user, builder = _iommu_host(tmp_path, vendor, places, finding)
    _boot_entries(builder, *entries)
    assert _facts(_one(root, "iommu-params")) == answers["root"]
    # The default entry is not always the first one
    if finding == "restart":
        builder.default_entry(fakes.SysfsBuilder.KERNELS[0])
        stale = _iommu_answers(vendor, places, "stale", change, entries[1])
        assert _facts(_one(root, "iommu-params")) == stale["root"]
    # GRUB may not use the entries of a host with unified kernel images
    _uki(builder)
    result = _one(root, "iommu-params")
    assert "boot entry" not in result.detail
    assert "boot entries" not in result.detail
    assert "grubby" not in result.advice


@pytest.mark.parametrize(
    ("prepare", "reasons", "user_too"),
    [
        (lambda b: b.write("/etc/kernel/install.conf", "layout=bls\n"), "sdubby", True),
        (lambda b: b.write("/etc/kernel/install.conf", "layout=uki\n"), "uki", True),
        (
            lambda b: b.grub_defaults(
                GRUB_CMDLINE_LINUX='"rhgb iommu=off"', GRUB_ENABLE_BLSCFG="false"
            ),
            "no-bls",
            True,
        ),
        (lambda b: _remove_tools(b, "grubby"), "no-grubby", True),
        (lambda b: _grubby_owner(b, None), "not-rpm", True),
        # Without root nothing shows these two, and setup-iommu refuses
        (_uki, "uki", False),
        (_kernelopts, "kernelopts", False),
    ],
)
def test_bluevm_setupcheck_iommu_backend(tmp_path, prepare, reasons, user_too):
    places = ("iommu=off", None, "iommu=off")
    for vendor, detail, change in (
        ("amd", AMD_OFF % "iommu=off", "Remove iommu=off"),
        ("intel", INTEL_OFF, "Set intel_iommu=on and remove iommu=off"),
    ):
        root, user, builder = _iommu_host(tmp_path / vendor, vendor, places, "setup")
        prepare(builder)
        refused = (ERROR, detail + "\n" + NOT_ON_THIS_HOST % reasons, BY_TOOL % change, None)
        assert _facts(_one(root, "iommu-params")) == refused
        if not user_too:
            refused = (ERROR, detail, RUN_SETUP_IOMMU, "setup-iommu")
        assert _facts(_one(user, "iommu-params")) == refused


# For the loops over many hosts: the argument lists that a place can have
IOMMU_ARGUMENTS = {
    "amd": (
        "",
        "iommu=off",
        "amd_iommu=off iommu=pt",
        "iommu=off amd_iommu=off",
        "iommu=off iommu=pt",
        "amd_iommu=off amd_iommu=off",
    ),
    "intel": (
        "iommu=pt",
        ON,
        OFF,
        IGFX_OFF,
        ON_IGFX_OFF,
        "iommu=off " + ON,
        "iommu=off iommu=off " + OFF,
        "iommu=pt intel_iommu=sm_on",
        ON + " " + OFF,
    ),
}


def _grubby(args, remove, add):
    """The arguments ``args`` after "grubby --remove-args --args", as F2.2 describes it"""
    args = fakes.FakeGrubby.update_args(args, remove, [])
    for item in add:
        args = fakes.FakeGrubby.update_args(args, [], [item])
    return args


def _grubby_defaults(args, remove, add):
    """The same for GRUB_CMDLINE_LINUX, which grubby leaves alone when it is empty"""
    return _grubby(args, remove, add) if args else args


def _setup_iommu_plan(vendor, booted, etc, grub, entries=()):
    """
    What setup-iommu changes on a host whose IOMMU is off, (remove, add),
    or None. This is section 6.1 seen from its undo: the plan holds only
    arguments of the fixed sets, and the inverse grubby call must give every
    place what it had.
    """
    others = [args for args in (booted, etc, *entries) if args is not None]
    present = list(dict.fromkeys(arg for args in (*others, grub) for arg in args))
    remove = [arg for arg in present if arg in ("iommu=off", vendor + "_iommu=off")]
    add = []
    if vendor == "intel":
        remove = [arg for arg in present if arg in (OFF, IGFX_OFF, "iommu=off")]
        add = [ON_IGFX_OFF if IGFX_OFF in present else ON]
        if any(arg.startswith("intel_iommu=") for arg in set(present) - set(remove)):
            return None
    calls = [(_grubby, args) for args in others] + [(_grubby_defaults, grub)]
    for call, args in calls:
        if sorted(call(call(args, remove, add), add, remove)) != sorted(args):
            return None
    return (remove, add) if remove or add else None


def _iommu_in_memory(monkeypatch, vendor):
    """
    A function(booted, etc, grub, entries=None, reasons=()) that runs the
    check over lists of arguments, on a host without IOMMU groups. The
    first one of ``entries`` is the default boot entry.
    """
    facts = {}
    state = hostinspect.IOMMUState(vendor, None, True, 0, {}, [])
    monkeypatch.setattr(hostinspect, "iommu_state", lambda _hostfs: state)
    monkeypatch.setattr(hostinspect, "kernel_cmdline", lambda _hostfs: facts["booted"])
    monkeypatch.setattr(hostinspect, "etc_cmdline", lambda _hostfs: facts["etc"])
    monkeypatch.setattr(hostinspect, "grub_cmdline", lambda _hostfs: facts["grub"])
    monkeypatch.setattr(hostinspect, "mkconfig_cmdline", lambda _hostfs: facts["grub"])
    monkeypatch.setattr(hostinspect, "boot_snapshot", lambda _env: facts["boot"])
    monkeypatch.setattr(bootargs, "boot_problems", lambda _env, _boot: [])
    monkeypatch.setattr(bootargs, "general_refusals", lambda _env: [])
    monkeypatch.setattr(bootargs, "setup_refusals", lambda _env: [])
    env = SimpleNamespace(hostfs=None)

    def check(booted, etc, grub, entries=None, reasons=()):
        index = None
        if entries is not None:
            index = 0
            entries = [
                hostinspect.BootEntry(number, None, args, None, None, None)
                for number, args in enumerate(entries)
            ]
        boot = SimpleNamespace(reasons=reasons, entries=entries, default_index=index)
        facts.update(booted=booted, etc=etc, grub=grub, boot=boot)
        return setupcheck.check_iommu_params(env, None)[0]

    return check


@pytest.mark.parametrize("vendor", ["amd", "intel"])
def test_bluevm_setupcheck_iommu_action(monkeypatch, vendor):
    # The check offers setup-iommu exactly when that has something to change
    check = _iommu_in_memory(monkeypatch, vendor)
    lists = [text.split() for text in IOMMU_ARGUMENTS[vendor]]
    added = {"iommu=pt"} if vendor == "amd" else {"iommu=pt", ON, ON_IGFX_OFF}
    offered = 0
    for places in itertools.product(lists, [None, *lists], [[], *filter(None, lists)]):
        booted, etc, grub = places
        action = "setup-iommu" if _setup_iommu_plan(vendor, *places) else None
        offered += action is not None
        # A grub2-mkconfig drops what grubby could not write into its file
        dropped = not grub and added & {*booted, *(etc or [])}
        # What only root can see changes no plan (SEC-10)
        for entries in (None, [booted], lists):
            result = check(booted, etc, grub, entries)
            assert result.action == action, places
            assert (result.advice == RUN_SETUP_IOMMU) == bool(action), places
            # Nothing is said about this boot that is not true for it
            claim = re.search("(?:turn the IOMMU off: |boot still uses )([^.,]*)", result.detail)
            assert claim is None or set(claim.group(1).split()) <= set(booted), places
            assert ("grub2-mkconfig" in result.detail) == bool(dropped), places
        # Elsewhere the status is the same, and no command of grubby helps
        other = check(booted, etc, grub, None, ["ostree"])
        assert (other.status, other.action) == (check(booted, etc, grub).status, None), places
        assert "grubby" not in other.advice + other.detail, places
    assert offered


def _turned_on(vendor, booted):
    """Whether the kernel turns the IOMMU on with these arguments"""
    if vendor == "amd":
        return not {"amd_iommu=off", "iommu=off"} & set(booted)
    values = [arg for arg in booted if arg.startswith("intel_iommu=")]
    return values[-1:] in ([ON], [ON_IGFX_OFF]) and "iommu=off" not in booted


def _follow_advice(result, vendor, host, check):
    """
    Do what ``result`` of ``check`` advises to the arguments of ``host``, and
    restart from its first boot entry. False when setup-iommu refuses
    because of a boot entry, which then changes nothing.
    """
    if result.advice.startswith("Restart the computer."):
        host["booted"] = host["entries"][0]
        if _turned_on(vendor, host["booted"]):
            return True
    if result.advice.endswith(ASK_ROOT):
        as_root = check(host["booted"], host["etc"], host["grub"], host["entries"])
        return _follow_advice(as_root, vendor, host, check)
    remove = add = ()
    command = re.search(r"Run '(sudo grubby [^']*)'", result.advice)
    if result.action:
        plan = _setup_iommu_plan(vendor, **host)
        if plan is None:
            return False
        remove, add = plan
    elif command:
        options = dict(word.split("=", 1) for word in shlex.split(command.group(1))[3:])
        remove = options.pop("--remove-args", "").split()
        add = options.pop("--args", "").split()
        assert not options
    # An update of ALL entries creates a missing /etc/kernel/cmdline from
    # the last one (F2.1)
    host["etc"] = _grubby(host["entries"][-1] if host["etc"] is None else host["etc"], remove, add)
    host["grub"] = _grubby_defaults(host["grub"], remove, add)
    host["entries"] = [_grubby(args, remove, add) for args in host["entries"]]
    host["booted"] = host["entries"][0]
    return True


@pytest.mark.parametrize("euid", [0, 1000])
@pytest.mark.parametrize("vendor", ["amd", "intel"])
def test_bluevm_setupcheck_iommu_advice_ends(monkeypatch, vendor, euid):
    # Whoever does what the check says, and restarts, soon has an IOMMU, and
    # still has the igfx_off and the other arguments of before. Root sees
    # every entry, so one command is enough; on Intel setup-iommu may follow.
    rounds = 3 if euid else {"amd": 1, "intel": 2}[vendor]
    check = _iommu_in_memory(monkeypatch, vendor)
    lists = [text.split() for text in IOMMU_ARGUMENTS[vendor]]
    grub_lists = [[], *filter(None, lists)]
    for booted, entry, etc, grub in itertools.product(lists, lists, [None, *lists], grub_lists):
        if _turned_on(vendor, booted):
            continue
        host = {"booted": booted, "entries": [entry, booted], "etc": etc, "grub": grub}
        before = dict(host)
        for _round in range(rounds):
            entries = None if euid else host["entries"]
            result = check(host["booted"], host["etc"], host["grub"], entries)
            assert "grubby" not in result.advice or entries, before
            followed = _follow_advice(result, vendor, host, check)
            if not followed or _turned_on(vendor, host["booted"]):
                break
        else:
            raise AssertionError("no end: %s" % before)
        if not followed:
            continue
        readable = " ".join([*booted, *(etc or []), *grub])
        for place in ("etc", "grub"):
            # An empty GRUB_CMDLINE_LINUX stays empty
            if before[place] is not None and (place == "etc" or before[place]):
                assert host[place].count("iommu=pt") == before[place].count("iommu=pt"), before
                assert "igfx_off" not in readable or ON_IGFX_OFF in host[place], before
        assert bool(host["grub"]) <= bool(grub), before
        # Without root nobody sees that the default entry has no igfx_off
        if euid == 0 and "igfx_off" in readable + " ".join(entry):
            assert ON_IGFX_OFF in host["booted"], before


def _update_all(env, *options):
    """Change every boot entry with the simulator of grubby"""
    argv = ["/usr/bin/grubby", "--update-kernel=ALL", *options]
    assert fakes.FakeGrubby(env)(argv, None).returncode == 0


def _iommu_starts(env, builder):
    """Start the default boot entry, and with it the IOMMU"""
    grubby = fakes.FakeGrubby(env)
    entries = grubby.entries()
    builder.cmdline(entries[grubby.default_index(entries)]["options"])
    builder.iommu_group(0, [])


@pytest.mark.parametrize("form", ["empty", "blank", "no-line", "no-file"])
@pytest.mark.parametrize("vendor", ["amd", "intel"])
def test_bluevm_setupcheck_iommu_no_grub_arguments(tmp_path, vendor, form):
    # grubby changes no GRUB_CMDLINE_LINUX without an argument, so the check
    # must not wait for a change there (R-04)
    old, change, added = {
        "amd": ("iommu=off", "--remove-args=iommu=off", None),
        "intel": ("", "--args=" + ON, ON),
    }[vendor]
    root, builder = _host(tmp_path, _iommu_fixture(vendor, booted=old, etc=old))
    user = fakes.make_env(tmp_path, euid=1000)
    _boot_entries(builder, old, old)
    if form == "no-file":
        builder.remove("/etc/default/grub")
    else:
        value = {"empty": '""', "blank": '"  "', "no-line": None}[form]
        builder.grub_defaults(GRUB_CMDLINE_LINUX=value)
    grub_defaults = root.hostfs.read_text("/etc/default/grub")
    detail = AMD_OFF % old if vendor == "amd" else INTEL_OFF
    for env in (root, user):
        expected = (ERROR, detail, RUN_SETUP_IOMMU, "setup-iommu")
        assert _facts(_one(env, "iommu-params")) == expected

    # setup-iommu makes the change, and the restart is still to come
    _update_all(root, change)
    assert root.hostfs.read_text("/etc/default/grub") == grub_defaults
    line = "\n" + MKCONFIG % added if added else ""
    detail = AMD_RESTART % old if vendor == "amd" else INTEL_RESTART
    for env in (root, user):
        result = _one(env, "iommu-params")
        assert (result.status, result.detail, result.action) == (WARNING, detail + line, None)
        # Without the file GRUB starts the first entry, not the saved one
        known = env is root and form != "no-file"
        assert (result.advice == "Restart the computer.") == known

    _iommu_starts(root, builder)
    needs = {
        "amd": "No kernel parameter is needed.",
        "intel": "The kernel parameters need no change.",
    }[vendor]
    types = "Default domain type of the IOMMU groups: DMA-FQ (translated) for 1 group."
    detail = "The IOMMU is on. %s\n%s" % (needs, types)
    for env in (root, user):
        assert _facts(_one(env, "iommu-params")) == (OK, detail + line, None, None)
    if form == "no-file":
        return
    # grub2-mkconfig also writes the arguments of a variable that grubby
    # does not know
    for value in ("quiet", "quiet " + (added or "iommu=pt")):
        builder.grub_defaults(GRUB_CMDLINE_LINUX=None, GRUB_CMDLINE_LINUX_DEFAULT='"%s"' % value)
        for env in (root, user):
            expected = detail + (line if value == "quiet" else "")
            assert _one(env, "iommu-params").detail == expected, value


@pytest.mark.parametrize("args", ["iommu=off", "amd_iommu=off", "amd_iommu=off iommu=off"])
def test_bluevm_setupcheck_iommu_last_grub_argument(tmp_path, args):
    # grubby takes the last argument out of GRUB_CMDLINE_LINUX but adds none
    # to an empty value, so setup-iommu could not undo this change
    root, builder = _host(tmp_path, _iommu_fixture("amd", booted=args, etc=args))
    user = fakes.make_env(tmp_path, euid=1000)
    _boot_entries(builder, args, args)
    detail = AMD_OFF % args
    # One argument more, and the change can be undone
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"%s quiet"' % args)
    for env in (root, user):
        expected = (ERROR, detail, RUN_SETUP_IOMMU, "setup-iommu")
        assert _facts(_one(env, "iommu-params")) == expected
    builder.grub_defaults(GRUB_CMDLINE_LINUX='"%s"' % args)
    command = BY_COMMAND % (' --remove-args="%s"' % args)
    for env, advice in ((root, command), (user, ASK_ROOT)):
        expected = (ERROR, detail + "\n" + LAST_GRUB_ARGUMENT, advice, None)
        assert _facts(_one(env, "iommu-params")) == expected
    # Where bluevm-host changes nothing at all, only that is said
    builder.write("/run/ostree-booted", "")
    assert _one(root, "iommu-params").detail == detail + "\n" + NOT_ON_THIS_HOST % "ostree"
    builder.remove("/run/ostree-booted")

    _update_all(root, "--remove-args=" + args)
    emptied = root.hostfs.read_text("/etc/default/grub")
    assert 'GRUB_CMDLINE_LINUX=""\n' in emptied
    for env in (root, user):
        result = _one(env, "iommu-params")
        assert (result.status, result.detail) == (WARNING, AMD_RESTART % args)
    # The inverse call reaches the boot entries, but not this file
    _update_all(root, "--args=" + args)
    assert args in fakes.FakeGrubby(root).entries()[0]["options"]
    assert root.hostfs.read_text("/etc/default/grub") == emptied


@pytest.mark.parametrize("groups", [True, False])
@pytest.mark.parametrize("booted", ["", "iommu=pt"])
def test_bluevm_setupcheck_iommu_broken_grub_file(tmp_path, caplog, booted, groups):
    # Every read of such a file prints a warning on stderr, so the check
    # reads it once, and once more only when it needs the boot backend. That
    # is not known then, so nothing is said about grub2-mkconfig.
    env, builder = _host(tmp_path, _iommu_fixture("amd", booted=booted, groups=groups))
    builder.write("/etc/default/grub", 'GRUB_CMDLINE_LINUX="rhgb\n')
    with caplog.at_level(logging.WARNING, logger="virtinst"):
        detail = _one(env, "iommu-params").detail
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    reads = 1 if groups and not booted else 2
    assert warnings == ["Could not parse /etc/default/grub: No closing quotation"] * reads
    assert "grub2-mkconfig" not in detail


def test_bluevm_setupcheck_iommu_firmware(tmp_path):
    # Only the table of its own vendor is an IOMMU for a CPU
    env, builder = _host(tmp_path, _iommu_fixture("intel", table=False))
    builder.acpi_table("IVRS")
    assert _facts(_one(env, "iommu-params")) == (ERROR, *FIRMWARE["intel"], None)
    _iommu(builder, "other")
    assert "neither from AMD nor from Intel" in _one(env, "iommu-params").detail


def test_bluevm_setupcheck_iommu_intel_settings(tmp_path):
    # Each place with its own values, as they are, but printable, and only
    # those that have to change
    facts = {
        "booted": "intel_iommu=off\x1b[2J iommu=off",
        "etc": "iommu.strict=1 amd_iommu=off",
        "grub": "intel_iommu=on iommu=pt",
    }
    env, builder = _host(tmp_path, _iommu_fixture("intel", **facts))
    result = _one(env, "iommu-params")
    assert result.detail.split("\n") == [
        INTEL_REFUSED,
        "/proc/cmdline: intel_iommu=off\\x1b[2J iommu=off",
        "/etc/kernel/cmdline: none",
        "GRUB_CMDLINE_LINUX: intel_iommu=on iommu=pt",
    ]
    # A command holds nothing but the arguments that blueVM knows
    options = ' --remove-args="intel_iommu iommu=off"'
    assert result.advice == THEN_SETUP_IOMMU % options
    facts["booted"] = "intel_iommu=off\x1b[2J"
    _iommu(builder, "intel", **facts)
    assert _one(env, "iommu-params").detail.split("\n")[1:] == [
        "/proc/cmdline: intel_iommu=off\\x1b[2J",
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
    # systemd refuses that command for a masked unit. Why somebody masked it
    # is not known, so no button does it.
    for active in ("inactive", "active"):
        _socket(builder, "masked", active)
        assert _facts(_one(env, "libvirt-service")) == (
            WARNING,
            "virtqemud.socket is masked: somebody has switched it off for good.",
            "Run 'sudo systemctl unmask virtqemud.socket', then '%s'." % advice,
            None,
        )
        # A mask that is only in /run ends by itself
        _socket(builder, "masked-runtime", active)
        assert _facts(_one(env, "libvirt-service")) == (
            WARNING,
            "virtqemud.socket is masked: somebody has switched it off until the next restart.",
            "Restart the computer.",
            None,
        )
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
    "Without it, virt-manager asks for the administrator password when it connects. This is the "
    "safer setting; nothing has to be changed."
)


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
    # guide-6: no command. Whoever follows an advice would make the computer less safe.
    assert _facts(results[1]) == (INFO, GROUP_TEXT % name, None, None)
    assert results[1].note is True


def test_bluevm_setupcheck_libvirt_group_names(tmp_path):
    # A uid without a name, and a name that a terminal must not see as it is
    env, _builder = _host(tmp_path / "uid", environ={"PKEXEC_UID": "4242"})
    result = _check(env, "libvirt-service")[1]
    assert _facts(result) == (INFO, GROUP_TEXT % "4242", None, None)
    env, _builder = _host(tmp_path / "name", euid=1000, nss=_nss(user="DOMAIN\\a b\x1b"))
    result = _check(env, "libvirt-service")[1]
    assert _facts(result) == (INFO, GROUP_TEXT % "DOMAIN\\a b\\x1b", None, None)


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
    every = "setup-iommu, setup-vfio, remove-vfio, install-hooks, remove-hooks, setup-looking-glass"
    lines = {
        "grubby": ("grubby", "setup-iommu, setup-vfio"),
        "dracut": ("dracut", "setup-vfio, remove-vfio"),
        "lsinitrd": ("dracut", "setup-vfio, remove-vfio"),
        "modprobe": ("kmod", "setup-vfio"),
        "restorecon": ("policycoreutils", every),
        "systemctl": ("systemd", "install-hooks"),
        "systemd-tmpfiles": ("systemd", "setup-looking-glass"),
        # Every command with a KernelArgsStep or an InitramfsStep locks the
        # rpm database (section 5.1)
        "rpm": ("rpm", "setup-iommu, setup-vfio, remove-vfio"),
    }
    assert list(lines) == TOOLS
    # restorecon and modprobe are links, as on Fedora, and fine that way
    links = {name for name in TOOLS if os.path.islink(builder.local("/usr/bin/" + name))}
    assert links == {"restorecon", "modprobe"}
    assert _facts(_one(env, "tools")) == (
        OK,
        "Every tool that bluevm-host runs is installed and trusted.",
        None,
        None,
    )
    for tool, (package, commands) in lines.items():
        # The name of the tool, and the program that a link leads to:
        # missing, then a file that others can change
        for program in sorted({tool, fakes.TOOL_LINKS.get(tool, tool)}):
            path = "/usr/bin/" + program
            builder.remove(path)
            for step in ("missing", "untrusted"):
                if step == "untrusted":
                    builder.write(path, "", mode=0o777)
                detail = "%s\n%s, needed by: %s" % (intro, tool, commands)
                expected = (WARNING, detail, advice % package, None)
                assert _facts(_one(env, "tools")) == expected, (program, step)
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
    r"permissive|setenforce|setsebool|virt_hooks_unconfined|amd_iommu=on|unsafe_interrupts"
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
        ("Never set allow_unsafe_interrupts.", None, ["unsafe_interrupts"]),
        ("Secure Boot is off.", "sudo bluevm-host setup-iommu", []),
    ],
)
def test_bluevm_setupcheck_scan_finds(detail, advice, found):
    assert _bad_words(detail, advice) == found


@pytest.mark.parametrize("selinux", ["enforcing", "permissive", "disabled"])
def test_bluevm_setupcheck_summary(tmp_path, monkeypatch, selinux):
    # A fact that needs nothing is no check without an answer: SELinux in
    # any mode, a user who is not in the libvirt group, an ignored parameter
    providers = [item for item in hostcli.CHECK_PROVIDERS if item[0] == setupcheck.__name__]
    monkeypatch.setattr(hostcli, "CHECK_PROVIDERS", providers)
    env, builder = _host(tmp_path, environ={"SUDO_UID": "1000"})
    builder.selinux(selinux)
    _iommu(builder, "amd", grub="amd_iommu=on", groups=True)
    code, out, err = fakes.assert_read_only(env, ["check", "--setup-only"])
    assert (code, err) == (0, "")
    assert GROUP_TEXT % "user" in out
    assert out.splitlines()[-1] == "No problems found."
    code, out, _err = fakes.assert_read_only(env, ["check", "--setup-only", "--json"])
    assert (code, fakes.json_objects(out)[0]["summary"]["status"]) == (0, "ok")
    # Without root the boot entries stay unchecked, which is no fact
    env = fakes.make_env(tmp_path, euid=1000)
    code, out, err = fakes.assert_read_only(env, ["check", "--setup-only"])
    assert (code, err) == (0, "")
    last = "No problems found, but 1 check could not be completed: Boot configuration."
    assert out.splitlines()[-1] == last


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
    # Only root can look into the images, and only with lsinitrd: into the one
    # of the rescue entry also on a host without early binding (drills-13)
    reads = euid == 0 and name not in ("no-tools", "untrusted-tools")
    line = "Reading the boot images; this can take a minute.\n"
    assert err == (hostcli.PROGRESS_PREFIX + line if reads else "")
    obj = fakes.json_objects(out)[0]
    assert code == obj["exit"]
    for result in obj["results"]:
        assert not _bad_words(result["detail"], result["advice"]), result
        # Which one? A check follows no command that failed.
        assert "command again" not in "%(detail)s %(advice)s" % result, result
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
    assert (code, err) == (obj["exit"], line if reads else "")
    # Whatever the host holds, the terminal gets printable lines
    assert all(line.isprintable() for line in out.split("\n"))
