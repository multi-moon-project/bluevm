# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The core setup checks of "bluevm-host check".

Every check_<name>(env, conn) is a provider of hostcli.CHECK_PROVIDERS and
returns a list of hostcheck.CheckResult with one check id: one result, or
one per finding when the findings have different advice. The checks read
the host through hostinspect only and never use ``conn``.

A check that could not see everything says so as INFO, "Needs root to
check: ...". No advice weakens the host: SELinux, Secure Boot and lockdown
are reported, never questioned.

docs/rancangan/FASE4-BLUEVM-HOST.md, section 4.2, has the design.
"""

import shlex

from . import hostinspect
from . import hostrun
from .hostcheck import STATUS_ERROR, STATUS_INFO, STATUS_OK, STATUS_WARNING, CheckResult
from .hostrun import printable

# Check ids, in the order of section 4.2; other slices own the ids between
CHECK_CONTAINER = "container"
CHECK_BOOT_BACKEND = "boot-backend"
CHECK_IOMMU_PARAMS = "iommu-params"
CHECK_SELINUX = "selinux"
CHECK_SECURE_BOOT = "secure-boot"
CHECK_LIBVIRT_SERVICE = "libvirt-service"
CHECK_TOOLS = "tools"

# The bluevm-host command that fixes the kernel parameters
_ACTION_SETUP_IOMMU = "setup-iommu"

# libvirt runs the hook scripts in /etc/libvirt/hooks/qemu.d since 6.5.0
_MIN_LIBVIRT = (6, 5, 0)
_LIBVIRT_SOCKET = "virtqemud.socket"

# Tool -> (its Fedora package, the bluevm-host commands that need it).
# Every command that changes the host labels what it writes, so restorecon
# is needed by all of them.
_TOOL_USES = {
    "grubby": ("grubby", ("setup-iommu", "setup-vfio")),
    "dracut": ("dracut", ("setup-vfio", "remove-vfio")),
    "lsinitrd": ("dracut", ("setup-vfio", "remove-vfio")),
    "modprobe": ("kmod", ("setup-vfio",)),
    "restorecon": (
        "policycoreutils",
        ("setup-iommu", "setup-vfio", "remove-vfio", "install-hooks", "remove-hooks"),
    ),
    "systemctl": ("systemd", ("install-hooks", "remove-hooks")),
    "rpm": ("rpm", ("setup-iommu", "setup-vfio")),
}


def check_container(env, _conn):
    """ERROR inside a container, whose /etc, /boot and services are not the host's"""
    state = hostinspect.container_state(env)
    title = _("Container")
    if state.inside:
        evidence = ", ".join(printable(item) for item in state.evidence)
        detail = _(
            "bluevm-host is running inside a container (%(evidence)s); run it on the host."
        ) % {"evidence": evidence}
        return [CheckResult(CHECK_CONTAINER, STATUS_ERROR, title, detail)]
    detail = _("No sign of a container was found.")
    return [CheckResult(CHECK_CONTAINER, STATUS_OK, title, detail)]


######################
# Boot configuration #
######################


def _backend_reason_text(code):
    """What a BACKEND_REASONS code means"""
    return {
        hostinspect.REASON_OSTREE: _(
            "this is an ostree or bootc system, whose kernel parameters rpm-ostree changes"
        ),
        hostinspect.REASON_SDUBBY: _(
            "the kernels are installed for systemd-boot or another boot loader, not for GRUB"
        ),
        hostinspect.REASON_UKI: _(
            "the host uses unified kernel images, which contain the parameters and the initramfs"
        ),
        hostinspect.REASON_KERNELOPTS: _(
            "a boot entry takes its parameters from the variable $kernelopts, and grubby skips "
            "such an entry"
        ),
        hostinspect.REASON_NO_BLS: _(
            "/etc/default/grub does not set GRUB_ENABLE_BLSCFG=true, so GRUB may not use the BLS "
            "entries"
        ),
        hostinspect.REASON_NO_GRUBBY: _("grubby is missing or not trusted"),
        hostinspect.REASON_NOT_RPM: _("rpm does not confirm that grubby is the Fedora package"),
    }[code]


def check_boot_backend(env, _conn):
    """
    WARNING with the reason codes when bluevm-host cannot change the boot
    configuration. BootSnapshot.default_error is not about the backend, so
    this check does not read it.
    """
    boot = hostinspect.boot_snapshot(env)
    title = _("Boot configuration")
    if boot.reasons:
        lines = [_("bluevm-host cannot change kernel parameters or the initramfs on this host:")]
        lines += ["%s: %s" % (code, _backend_reason_text(code)) for code in boot.reasons]
        advice = _("Use the tool of the distribution for kernel parameters and the initramfs.")
        detail = "\n".join(lines + boot.notes)
        return [CheckResult(CHECK_BOOT_BACKEND, STATUS_WARNING, title, detail, advice)]
    detail = "\n".join([_("GRUB with BLS entries managed by grubby.")] + boot.notes)
    status = STATUS_INFO if boot.notes else STATUS_OK
    return [CheckResult(CHECK_BOOT_BACKEND, status, title, detail)]


####################
# IOMMU parameters #
####################


def _domain_type_text(state):
    """The default domain types of the IOMMU groups, or "" when sysfs shows none"""
    meanings = {
        "identity": _("passthrough"),
        "DMA": _("translated"),
        "DMA-FQ": _("translated"),
    }
    parts = []
    for dtype, count in state.domain_types.items():
        name = printable(dtype)
        if dtype in meanings:
            name = "%s (%s)" % (name, meanings[dtype])
        parts.append(
            ngettext("%(type)s for %(count)d group", "%(type)s for %(count)d groups", count)
            % {"type": name, "count": count}
        )
    if not parts:
        return ""
    return _("Default domain type of the IOMMU groups: %(types)s.") % {"types": ", ".join(parts)}


def _values(args, key):
    """The values of the arguments ``key``=... in ``args``, as a tuple"""
    return tuple(arg[len(key) + 1 :] for arg in args if arg.startswith(key + "="))


def _intel_on(args):
    """True when the kernel arguments ``args`` turn VT-d on"""
    values = _values(args, "intel_iommu")
    return len(values) == 1 and "on" in values[0].split(",") and "iommu=off" not in args


def _setup_iommu_advice():
    return _("Run 'sudo bluevm-host setup-iommu', then restart the computer.")


def _iommu_inactive(prefix):
    """
    (status, detail, advice, action) when no setting explains the missing
    IOMMU groups; ``prefix`` starts the kernel messages about the IOMMU
    """
    return (
        STATUS_ERROR,
        _("The firmware provides an IOMMU, but the kernel did not turn it on."),
        _("Read the kernel messages about it: sudo journalctl -k -b | grep '%(prefix)s'")
        % {"prefix": prefix},
        None,
    )


def _amd_iommu_off(state, booted, files):
    """(status, detail, advice, action) for an AMD host without IOMMU groups"""
    if not state.table_present:
        return (
            STATUS_ERROR,
            _("The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off."),
            _('Enable the IOMMU in the firmware settings; "Auto" may not be enough.'),
            None,
        )
    configured = [args for _place, args in files]
    present = [
        token
        for token in ("amd_iommu=off", "iommu=off")
        if any(token in args for args in [booted] + configured)
    ]
    if not present:
        return _iommu_inactive("AMD-Vi")
    parameters = " ".join(present)
    if configured and not any(token in args for token in present for args in configured):
        return (
            STATUS_WARNING,
            _(
                "Restart to apply the kernel parameters: this boot still uses %(parameters)s, "
                "which turns the IOMMU off."
            )
            % {"parameters": parameters},
            _(
                "Restart the computer. If the IOMMU stays off, remove %(parameters)s from the "
                "boot entry."
            )
            % {"parameters": parameters},
            None,
        )
    return (
        STATUS_ERROR,
        _("The kernel parameters turn the IOMMU off: %(parameters)s.") % {"parameters": parameters},
        _setup_iommu_advice(),
        _ACTION_SETUP_IOMMU,
    )


def _intel_settings(args):
    """The arguments that decide about VT-d, as text"""
    found = [arg for arg in args if arg.startswith("intel_iommu=") or arg == "iommu=off"]
    return printable(" ".join(found)) or _("none")


def _intel_iommu_off(state, booted, files):
    """(status, detail, advice, action) for an Intel host without IOMMU groups"""
    if not state.table_present:
        return (
            STATUS_ERROR,
            _("The firmware provides no DMAR table, so the IOMMU (VT-d) is off."),
            _("Enable VT-d in the firmware settings."),
            None,
        )
    if _intel_on(booted):
        return _iommu_inactive("DMAR")
    if files and all(_intel_on(args) for _place, args in files):
        return (
            STATUS_WARNING,
            _(
                "Restart to apply the kernel parameters: intel_iommu=on is configured, but this "
                "boot does not use it."
            ),
            _("Restart the computer."),
            None,
        )
    places = [("/proc/cmdline", booted)] + files
    values = {_values(args, "intel_iommu") for _place, args in places}
    if len(values) == 1 and values <= {(), ("igfx_off",), ("off",)}:
        return (
            STATUS_ERROR,
            _("VT-d is off: the kernel turns it on only with the parameter intel_iommu=on."),
            _setup_iommu_advice(),
            _ACTION_SETUP_IOMMU,
        )
    # setup-iommu refuses these too (existing-value): somebody chose the
    # values, or they differ between this boot and the files
    lines = [_("VT-d is off, and bluevm-host does not change the settings that exist for it:")]
    lines += ["%s: %s" % (place, _intel_settings(args)) for place, args in places]
    return (
        STATUS_ERROR,
        "\n".join(lines),
        _(
            "Remove them with 'sudo grubby --update-kernel=ALL --remove-args=\"intel_iommu "
            "iommu=off\"', restart the computer, then run 'sudo bluevm-host setup-iommu'."
        ),
        None,
    )


def check_iommu_params(env, _conn):
    """
    Whether the IOMMU is on, and what turns it on: the rules of
    setup-iommu's planner (section 6.1), from world-readable files only
    """
    title = _("IOMMU kernel parameters")
    state = hostinspect.iommu_state(env.hostfs)
    booted = hostinspect.kernel_cmdline(env.hostfs)
    # (place, arguments) of what the next kernel gets
    files = [
        ("/etc/kernel/cmdline", hostinspect.etc_cmdline(env.hostfs)),
        ("GRUB_CMDLINE_LINUX", hostinspect.grub_cmdline(env.hostfs)),
    ]
    files = [(place, args) for place, args in files if args is not None]
    advice = action = None
    if state.group_count:
        status = STATUS_OK
        if state.vendor == "amd":
            detail = _("The IOMMU is on. No kernel parameter is needed.")
        else:
            detail = _("The IOMMU is on. The kernel parameters need no change.")
        detail = "\n".join(line for line in (detail, _domain_type_text(state)) if line)
    elif state.vendor == "amd":
        status, detail, advice, action = _amd_iommu_off(state, booted, files)
    elif state.vendor == "intel":
        status, detail, advice, action = _intel_iommu_off(state, booted, files)
    else:
        status = STATUS_ERROR
        detail = _("The IOMMU is off, and this CPU is neither from AMD nor from Intel.")
    results = [CheckResult(CHECK_IOMMU_PARAMS, status, title, detail, advice, action)]
    everywhere = [booted] + [args for _place, args in files]
    if state.vendor == "amd" and any("amd_iommu=on" in args for args in everywhere):
        detail = _(
            "The kernel parameter amd_iommu=on is present. It is not a valid value, so the "
            "kernel ignores it."
        )
        results.append(CheckResult(CHECK_IOMMU_PARAMS, STATUS_INFO, title, detail))
    return results


###########################
# SELinux and Secure Boot #
###########################


def check_selinux(env, _conn):
    """The SELinux state, without advice: blueVM works with SELinux enforcing"""
    state = hostinspect.selinux_state(env.hostfs)
    title = _("SELinux")
    if state == "enforcing":
        return [CheckResult(CHECK_SELINUX, STATUS_OK, title, _("SELinux is enforcing."))]
    if state == "permissive":
        detail = _("SELinux is permissive.")
    else:
        detail = _("SELinux is disabled.")
    detail += " " + _("blueVM does not need SELinux to be permissive or disabled.")
    return [CheckResult(CHECK_SELINUX, STATUS_INFO, title, detail)]


def check_secure_boot(env, _conn):
    """The Secure Boot state and the lockdown mode, without advice: blueVM works with both"""
    state = hostinspect.secure_boot_state(env.hostfs)
    if state.enabled is None:
        status = STATUS_INFO
        detail = _(
            "The Secure Boot state is not known: the firmware variable is missing or cannot be "
            "read."
        )
    else:
        status = STATUS_OK
        detail = _("Secure Boot is on.") if state.enabled else _("Secure Boot is off.")
    if state.lockdown:
        detail += "\n" + _("Kernel lockdown mode: %(mode)s.") % {"mode": state.lockdown}
    return [CheckResult(CHECK_SECURE_BOOT, status, _("Secure Boot"), detail)]


###########
# libvirt #
###########


def _libvirt_group_results(env):
    """INFO when the user who asked for this run is not in the libvirt group"""
    uid = env.requested_by_uid()
    group_exists, member = hostinspect.libvirt_group(env)
    if uid == 0 or not group_exists or member:
        return []
    user = env.nss.user_by_uid(uid)
    name = user[0] if user else str(uid)
    detail = _(
        "%(user)s is not in the libvirt group. Members of the libvirt group manage system VMs "
        "without a password, including giving VMs host disks and devices; treat it like "
        "administrator rights. Without it, virt-manager asks for the administrator password "
        "when it connects."
    ) % {"user": printable(name)}
    advice = None
    if user:
        advice = _("If you want that, run '%(command)s', then log out and in again.") % {
            "command": "sudo usermod -aG libvirt " + shlex.quote(name)
        }
    title = _("libvirt group")
    return [CheckResult(CHECK_LIBVIRT_SERVICE, STATUS_INFO, title, detail, advice)]


def check_libvirt_service(env, _conn):
    """The libvirt packages, its version, its socket and the group of the user"""
    packages = hostinspect.libvirt_packages(env)
    missing = [name for name, installed in (packages or {}).items() if not installed]
    version = hostinspect.libvirt_version(env)
    enabled, active = hostinspect.service_state(env, _LIBVIRT_SOCKET)
    found = []
    if packages is None:
        found.append(
            (STATUS_INFO, _("Could not check the packages of libvirt: rpm gave no answer."), None)
        )
    elif missing:
        found.append(
            (
                STATUS_ERROR,
                _("These packages are not installed: %(names)s.") % {"names": ", ".join(missing)},
                "sudo dnf install " + " ".join(hostinspect.LIBVIRT_PACKAGES),
            )
        )
    version_text = ".".join(str(part) for part in version or ())
    if version is None and not missing:
        found.append((STATUS_INFO, _("Could not read the version of libvirt."), None))
    elif version is not None and version < _MIN_LIBVIRT:
        found.append(
            (
                STATUS_ERROR,
                _(
                    "libvirt %(version)s is too old: only 6.5.0 and later run the hook scripts "
                    "in /etc/libvirt/hooks/qemu.d."
                )
                % {"version": version_text},
                _("Update the host to a release with a newer libvirt."),
            )
        )
    if enabled is None or active is None:
        found.append(
            (
                STATUS_INFO,
                _("Could not check %(unit)s: systemctl gave no answer.")
                % {"unit": _LIBVIRT_SOCKET},
                None,
            )
        )
    elif not enabled or not active:
        detail = _("%(unit)s is not enabled.") if not enabled else _("%(unit)s is not started.")
        found.append(
            (
                STATUS_WARNING,
                detail % {"unit": _LIBVIRT_SOCKET},
                "sudo systemctl enable --now " + _LIBVIRT_SOCKET,
            )
        )
    if not found:
        detail = _("libvirt %(version)s is installed, and %(unit)s is enabled.") % {
            "version": version_text,
            "unit": _LIBVIRT_SOCKET,
        }
        found.append((STATUS_OK, detail, None))
    title = _("libvirt service")
    results = [
        CheckResult(CHECK_LIBVIRT_SERVICE, status, title, detail, advice)
        for status, detail, advice in found
    ]
    return results + _libvirt_group_results(env)


#########
# Tools #
#########


def check_tools(env, _conn):
    """WARNING for each command line tool that bluevm-host would refuse to run"""
    lines = []
    packages = []
    for tool, (package, commands) in _TOOL_USES.items():
        try:
            hostrun.resolve_tool(env, tool)
        except hostrun.ToolMissing:
            lines.append(
                _("%(tool)s, needed by: %(commands)s")
                % {"tool": tool, "commands": ", ".join(commands)}
            )
            if package not in packages:
                packages.append(package)
    title = _("Host tools")
    if not lines:
        detail = _("Every tool that bluevm-host runs is installed and trusted.")
        return [CheckResult(CHECK_TOOLS, STATUS_OK, title, detail)]
    lines.insert(
        0,
        _(
            "These tools are missing, or they are not files in /usr/bin or /usr/sbin that only "
            "root can change. The bluevm-host commands that need them do not work, and their "
            "rollback does not either:"
        ),
    )
    advice = _(
        "Install the packages with 'sudo dnf install %(packages)s'; for a package that is "
        "installed already, use 'reinstall' instead of 'install'."
    ) % {"packages": " ".join(packages)}
    return [CheckResult(CHECK_TOOLS, STATUS_WARNING, title, "\n".join(lines), advice)]
