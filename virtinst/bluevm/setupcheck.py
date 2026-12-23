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
check: ..."; only the container check, whose marker files every user can
read, stays OK with such a line. An INFO that is a complete answer is a
note. No advice weakens the host: SELinux, Secure Boot and lockdown are
reported, never questioned.

docs/rancangan/FASE4-BLUEVM-HOST.md, section 4.2, has the design.
"""

from . import bootargs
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

# The kernel arguments that turn the IOMMU off, by CPU vendor. intel_iommu=off
# is not one of them: without any intel_iommu= VT-d is off as well.
_IOMMU_OFF = {"amd": ("amd_iommu=off", "iommu=off"), "intel": ("iommu=off",)}

# The kernel arguments that setup-iommu can add, by CPU vendor
_IOMMU_ADDED = {
    "amd": ("iommu=pt",),
    "intel": ("intel_iommu=on", "intel_iommu=on,igfx_off", "iommu=pt"),
}

_GRUB_DEFAULTS = "/etc/default/grub"
# The variable in it that grubby changes when it has a value
_GRUB_ARGS = "GRUB_CMDLINE_LINUX"

# libvirt runs the hook scripts in /etc/libvirt/hooks/qemu.d since 6.5.0
_MIN_LIBVIRT = (6, 5, 0)
_LIBVIRT_SOCKET = "virtqemud.socket"
_ENABLE_LIBVIRT = "sudo systemctl enable --now " + _LIBVIRT_SOCKET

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
        (
            "setup-iommu",
            "setup-vfio",
            "remove-vfio",
            "install-hooks",
            "remove-hooks",
            "setup-looking-glass",
        ),
    ),
    "systemctl": ("systemd", ("install-hooks",)),
    "systemd-tmpfiles": ("systemd", ("setup-looking-glass",)),
    "rpm": ("rpm", ("setup-iommu", "setup-vfio", "remove-vfio")),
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
    detail = "\n".join([_("No sign of a container was found.")] + state.notes)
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
            "GRUB_ENABLE_BLSCFG in /etc/default/grub is not true, or the file cannot be read, so "
            "GRUB may not use the BLS entries"
        ),
        hostinspect.REASON_NO_GRUBBY: _("grubby is missing or not trusted"),
        hostinspect.REASON_NOT_RPM: _("rpm does not confirm that grubby is the Fedora package"),
        hostinspect.REASON_NO_ENTRIES: _(
            "grubby lists no boot entry, so /boot is empty or not mounted"
        ),
    }[code]


def _mount_boot_advice():
    return _("Mount /boot, so that 'sudo grubby --info=ALL' lists the boot entries.")


def boot_backend_title():
    """The title of the check, by which other texts name it"""
    return _("Boot configuration")


def check_boot_backend(env, _conn):
    """
    WARNING with the reason codes when bluevm-host cannot change the boot
    configuration. BootSnapshot.default_error is not about the backend, so
    this check does not read it.
    """
    boot = hostinspect.boot_snapshot(env)
    title = boot_backend_title()
    if boot.reasons:
        lines = [_("bluevm-host cannot change kernel parameters or the initramfs on this host:")]
        lines += ["%s: %s" % (code, _backend_reason_text(code)) for code in boot.reasons]
        advice = _("Use the tool of the distribution for kernel parameters and the initramfs.")
        unreadable = hostinspect.unreadable_defaults(boot)
        if boot.reasons == [hostinspect.REASON_NO_ENTRIES]:
            advice = _mount_boot_advice()
        elif unreadable:
            lines.append(unreadable.message)
            advice = unreadable.advice
        detail = "\n".join(lines + boot.notes)
        return [CheckResult(CHECK_BOOT_BACKEND, STATUS_WARNING, title, detail, advice)]
    detail = "\n".join([_("GRUB with BLS entries managed by grubby.")] + boot.notes)
    if not boot.notes:
        return [CheckResult(CHECK_BOOT_BACKEND, STATUS_OK, title, detail)]
    return [CheckResult(CHECK_BOOT_BACKEND, STATUS_INFO, title, detail, note=boot.complete)]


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
    """
    The values of the arguments ``key``=... in ``args``, as a tuple. Also a
    ``key`` without a value has one, "": grubby replaces it like the others.
    """
    return tuple(arg[len(key) + 1 :] for arg in args if arg.partition("=")[0] == key)


def _present(arguments, lists):
    """Those of ``arguments`` that one of the argument ``lists`` has"""
    return [arg for arg in arguments if any(arg in args for args in lists)]


def _intel_on(args):
    """True when the kernel arguments ``args`` turn VT-d on"""
    values = _values(args, "intel_iommu")
    return len(values) == 1 and "on" in values[0].split(",") and "iommu=off" not in args


def _igfx_off(args):
    """True when ``args`` keep VT-d off for the integrated graphics"""
    return any("igfx_off" in value.split(",") for value in _values(args, "intel_iommu"))


class _Parameters:
    """
    The kernel arguments of a host whose IOMMU is off.

    places: {name: arguments} of what every user can read: this boot, and
    the files that grubby changes together with the boot entries. booted,
    files: the arguments of these two parts.
    reasons: why bluevm-host cannot change them (BootSnapshot.reasons).
    problems: bootargs.boot_problems(), for which grubby must not run. Then
    there are no reasons: a repair takes the only one away too.
    entries: the arguments of each boot entry, None when they are not known,
    as without root. default_entry: those of the default one, or None.
    known: every list of arguments that this run can read.
    """

    __slots__ = (
        "places",
        "booted",
        "files",
        "reasons",
        "problems",
        "entries",
        "default_entry",
        "known",
    )

    def __init__(self, places, boot, problems):
        self.places = places
        self.booted, *self.files = places.values()
        self.reasons = [] if problems else boot.reasons
        self.problems = problems
        # With a reason these may not be the entries that the host boots
        entries = None if boot.reasons else boot.entries
        default = [entry.args for entry in entries or () if entry.index == boot.default_index]
        self.entries = None if entries is None else [entry.args for entry in entries]
        self.default_entry = default[0] if default else None
        self.known = [*places.values(), *(self.entries or ())]


def _grubby_command(params, remove, add=None):
    """
    The command that removes the arguments ``remove`` from the boot entries
    and the files, and then sets ``add``. grubby drops one match for each
    key=value that --remove-args names, but every value of a bare key, and
    an argument of --args replaces every value of its key.
    """
    names = []
    for arg in remove:
        copies = max(args.count(arg) for args in params.known) if "=" in arg else 1
        names += [arg] * copies
    command = "grubby --update-kernel=ALL"
    if names:
        command += ' --remove-args="%s"' % " ".join(names)
    if add:
        command += ' --args="%s"' % add
    return bootargs.typed_command(command, [*params.files, *(params.entries or ())])


def _change_advice(params, remove, add=None):
    """How the user removes the arguments ``remove`` and sets ``add``"""
    if not params.reasons:
        command = _grubby_command(params, remove, add)
        return _("Run '%(command)s', then restart the computer.") % {"command": command}
    if not add:
        text = _("Remove %(remove)s with the tool of the distribution, then restart the computer.")
    elif not remove:
        text = _("Set %(add)s with the tool of the distribution, then restart the computer.")
    else:
        text = _(
            "Set %(add)s and remove %(remove)s with the tool of the distribution, then restart "
            "the computer."
        )
    return text % {"add": add, "remove": " ".join(remove)}


def _repair_first(params, advice):
    """``advice``, or what has to come before somebody runs its grubby command"""
    if params.reasons == [hostinspect.REASON_NO_ENTRIES]:
        return _mount_boot_advice()
    if params.problems:
        repairs = [problem.advice for problem in params.problems]
        return " ".join([*repairs, _("Then run 'sudo bluevm-host check' again.")])
    if params.entries is None and not params.reasons:
        return bootargs.ask_root_advice()
    return advice


def _settings(params, covered, entry=None):
    """
    The settings that a command changes, as lines of text; ``covered`` holds
    the arguments and bare keys it changes. Each place has a line with what
    it has for these keys, also the default boot ``entry`` when it is given.
    The last line has what of ``covered`` only other boot entries have.
    """
    places = dict(params.places)
    if entry is not None:
        places[_("default boot entry")] = entry
    keys = {arg.partition("=")[0] for arg in covered}
    lines = []
    for place, args in places.items():
        found = " ".join(arg for arg in args if arg.partition("=")[0] in keys)
        lines.append("%s: %s" % (place, printable(found) or _("none")))
    shown = {arg for args in places.values() for arg in args}
    others = dict.fromkeys(arg for args in params.entries or () for arg in args if arg not in shown)
    others = [arg for arg in others if arg in covered or arg.partition("=")[0] in covered]
    if others:
        lines.append("%s: %s" % (_("boot entries"), printable(" ".join(others))))
    return lines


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


def _iommu_change(params, lines, advice, setup=False):
    """
    (status, detail, advice, action) when kernel arguments have to change:
    by setup-iommu when ``setup`` is true and it can change this host, else
    by the user, as ``advice`` says
    """
    if params.reasons:
        lines = lines + [
            _("bluevm-host cannot change kernel parameters on this host (%(reasons)s).")
            % {"reasons": ", ".join(params.reasons)}
        ]
    elif params.problems:
        lines = lines + [problem.message for problem in params.problems]
    elif setup:
        advice = _("Run 'sudo bluevm-host setup-iommu', then restart the computer.")
        return STATUS_ERROR, "\n".join(lines), advice, _ACTION_SETUP_IOMMU
    return STATUS_ERROR, "\n".join(lines), _repair_first(params, advice), None


def _iommu_restart(params, covered, configured, detail, advice):
    """
    (status, detail, advice, action) when the files have the right
    arguments and this boot does not. A restart applies those of the
    default boot entry. When ``configured`` is false for them, only
    ``advice`` helps, whose command changes ``covered``; it is also there
    when they are not known.
    """
    entry = params.default_entry
    if entry is not None and not configured(entry):
        header = _(
            "The IOMMU is off, and a restart does not apply the configured kernel parameters, "
            "because the default boot entry has other ones:"
        )
        return _iommu_change(params, [header] + _settings(params, covered, entry), advice)
    text = _("Restart the computer.")
    if entry is None:
        advice = _repair_first(params, advice)
        text = _("Restart the computer. If the IOMMU stays off: %(advice)s") % {"advice": advice}
    return STATUS_WARNING, detail, text, None


def _removable(arguments, params):
    """True when each of ``arguments`` is in every place the only one with its key"""
    return all(
        _values(args, arg.partition("=")[0]) == ("off",)
        for arg in arguments
        for args in params.places.values()
    )


def _amd_iommu_off(state, params):
    """(status, detail, advice, action) for an AMD host without IOMMU groups"""
    if not state.table_present:
        return (
            STATUS_ERROR,
            _("The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off."),
            _('Enable the IOMMU in the firmware settings; "Auto" may not be enough.'),
            None,
        )
    present = _present(_IOMMU_OFF["amd"], params.places.values())
    if not present:
        return _iommu_inactive("AMD-Vi")
    parameters = {"parameters": " ".join(present)}
    remove = _present(_IOMMU_OFF["amd"], params.known)
    advice = _change_advice(params, remove)

    def configured(args):
        return not _present(_IOMMU_OFF["amd"], [args])

    if params.files and all(configured(args) for args in params.files):
        detail = _(
            "Restart to apply the kernel parameters: this boot still uses %(parameters)s, "
            "which turns the IOMMU off."
        )
        return _iommu_restart(params, remove, configured, detail % parameters, advice)
    if _removable(present, params):
        lines = [_("The kernel parameters turn the IOMMU off: %(parameters)s.") % parameters]
        emptied = _GRUB_ARGS in params.places and set(params.places[_GRUB_ARGS]) <= set(present)
        if emptied and not params.reasons and not params.problems:
            lines.append(
                _(
                    "bluevm-host does not change this, because GRUB_CMDLINE_LINUX in "
                    "/etc/default/grub would have no argument left, and grubby adds none to an "
                    "empty value, so the change could not be undone."
                )
            )
        return _iommu_change(params, lines, advice, setup=not emptied)
    header = _(
        "The IOMMU is off, and bluevm-host does not change the settings for it, because they "
        "are not the same everywhere or one occurs twice:"
    )
    return _iommu_change(params, [header] + _settings(params, remove), advice)


def _intel_iommu_off(state, params):
    """(status, detail, advice, action) for an Intel host without IOMMU groups"""
    if not state.table_present:
        return (
            STATUS_ERROR,
            _("The firmware provides no DMAR table, so the IOMMU (VT-d) is off."),
            _("Enable VT-d in the firmware settings."),
            None,
        )
    if _intel_on(params.booted):
        return _iommu_inactive("DMAR")
    places = params.places.values()
    remove = _present(_IOMMU_OFF["intel"], params.known)
    # Every command replaces or drops all values of intel_iommu
    covered = ["intel_iommu"] + remove
    keep_igfx_off = any(_igfx_off(args) for args in params.known)
    if keep_igfx_off:
        advice = _change_advice(params, remove, "intel_iommu=on,igfx_off")
        advice += " " + _(
            "igfx_off stays: it keeps VT-d off for the integrated graphics, and some computers "
            "show no picture without it."
        )
    else:
        advice = _change_advice(params, remove, "intel_iommu=on")
    has_igfx_off = any(_igfx_off(args) for args in places)

    def configured(args):
        # A restart must not drop an igfx_off that this boot has
        return _intel_on(args) and (_igfx_off(args) or not has_igfx_off)

    if params.files and all(configured(args) for args in params.files):
        detail = _(
            "Restart to apply the kernel parameters: intel_iommu=on is configured, but this "
            "boot was started with other parameters."
        )
        return _iommu_restart(params, covered, configured, detail, advice)
    values = {_values(args, "intel_iommu") for args in places}
    replaceable = len(values) == 1 and values <= {(), ("igfx_off",), ("off",)}
    if replaceable and _removable(_present(_IOMMU_OFF["intel"], places), params):
        detail = _("VT-d is off: the kernel turns it on only with the parameter intel_iommu=on.")
        return _iommu_change(params, [detail], advice, setup=True)
    if not params.reasons and not keep_igfx_off:
        # From a clean state setup-iommu does the rest, and it can undo that
        if any(_values(args, "intel_iommu") for args in params.known):
            remove = ["intel_iommu"] + remove
        advice = _(
            "Run '%(command)s', restart the computer, then run 'sudo bluevm-host setup-iommu'."
        ) % {"command": _grubby_command(params, remove)}
    header = _("VT-d is off, and bluevm-host does not change the settings that exist for it:")
    return _iommu_change(params, [header] + _settings(params, covered), advice)


def check_iommu_params(env, _conn):
    """
    Whether the IOMMU is on, and what turns it on: the rules of
    setup-iommu's planner (section 6.1), from world-readable files. As root,
    the boot entries only decide whether a restart helps and what a command
    has to cover. The planner itself has the last word on setup-iommu.
    """
    title = _("IOMMU kernel parameters")
    state = hostinspect.iommu_state(env.hostfs)
    defaults = hostinspect.grub_cmdline(env.hostfs)
    places = {
        "/proc/cmdline": hostinspect.kernel_cmdline(env.hostfs),
        "/etc/kernel/cmdline": hostinspect.etc_cmdline(env.hostfs),
        # grubby changes no empty value, so that is no place of an argument
        _GRUB_ARGS: defaults or None,
    }
    places = {place: args for place, args in places.items() if args is not None}
    boot = advice = action = lost = None
    if state.group_count:
        status = STATUS_OK
        if state.vendor == "amd":
            detail = _("The IOMMU is on. No kernel parameter is needed.")
        else:
            detail = _("The IOMMU is on. The kernel parameters need no change.")
        # With a file that a shell cannot read nobody knows it, and every
        # other read of that file prints one more warning
        if defaults is not None or not env.hostfs.exists(_GRUB_DEFAULTS):
            lost = bootargs.lost_at_restart(env)
        if lost:
            status = STATUS_WARNING
            detail, advice = lost
        detail = "\n".join(line for line in (detail, _domain_type_text(state)) if line)
    elif state.vendor in ("amd", "intel"):
        rules = _amd_iommu_off if state.vendor == "amd" else _intel_iommu_off
        boot = hostinspect.boot_snapshot(env)
        params = _Parameters(places, boot, bootargs.boot_problems(env, boot))
        status, detail, advice, action = rules(state, params)
        general = bootargs.general_refusals(env)
        refusals = []
        if action or general or params.default_entry is not None:
            refusals = bootargs.setup_refusals(env)
        if not action and not general:
            # The rules have a text of their own for the others
            refusals = [each for each in refusals if each.code == bootargs.RESCUE_DEFAULT]
        if refusals:
            messages = [refusal.message for refusal in refusals]
            lines = [line for line in detail.split("\n") if line not in messages]
            detail = "\n".join(lines + messages)
            advice = " ".join(refusal.advice for refusal in refusals)
            action = None
    else:
        status = STATUS_ERROR
        detail = _("The IOMMU is off, and this CPU is neither from AMD nor from Intel.")
    added = _present(_IOMMU_ADDED.get(state.vendor, ()), places.values())
    if added and _GRUB_ARGS not in places and not lost:
        boot = boot or hostinspect.boot_snapshot(env)
        if not boot.reasons:
            kept = hostinspect.mkconfig_cmdline(env.hostfs)
            added = [arg for arg in added if arg not in kept]
            if added:
                detail += "\n" + _(
                    "GRUB_CMDLINE_LINUX in /etc/default/grub is empty or not set, and grubby "
                    "leaves it that way, so a later grub2-mkconfig writes the boot entries "
                    "without %(parameters)s."
                ) % {"parameters": " ".join(added)}
    results = [CheckResult(CHECK_IOMMU_PARAMS, status, title, detail, advice, action)]
    if state.vendor == "amd" and _present(["amd_iommu=on"], places.values()):
        detail = _(
            "The kernel parameter amd_iommu=on is present. It is not a valid value, so the "
            "kernel ignores it."
        )
        results.append(CheckResult(CHECK_IOMMU_PARAMS, STATUS_INFO, title, detail, note=True))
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
    return [CheckResult(CHECK_SELINUX, STATUS_INFO, title, detail, note=True)]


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
        "when it connects. This is the safer setting; nothing has to be changed."
    ) % {"user": printable(name)}
    title = _("libvirt group")
    return [CheckResult(CHECK_LIBVIRT_SERVICE, STATUS_INFO, title, detail, note=True)]


def check_libvirt_service(env, _conn):
    """The libvirt packages, its version, its socket and the group of the user"""
    packages = hostinspect.libvirt_packages(env)
    missing = [name for name, installed in (packages or {}).items() if not installed]
    version = hostinspect.libvirt_version(env)
    enabled, active, masked = hostinspect.service_state(env, _LIBVIRT_SOCKET)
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
    elif masked == "masked-runtime":
        found.append(
            (
                STATUS_WARNING,
                _("%(unit)s is masked: somebody has switched it off until the next restart.")
                % {"unit": _LIBVIRT_SOCKET},
                _("Restart the computer."),
            )
        )
    elif masked:
        found.append(
            (
                STATUS_WARNING,
                _("%(unit)s is masked: somebody has switched it off for good.")
                % {"unit": _LIBVIRT_SOCKET},
                _("Run '%(unmask)s', then '%(enable)s'.")
                % {
                    "unmask": "sudo systemctl unmask " + _LIBVIRT_SOCKET,
                    "enable": _ENABLE_LIBVIRT,
                },
            )
        )
    elif not enabled or not active:
        detail = _("%(unit)s is not enabled.") if not enabled else _("%(unit)s is not started.")
        found.append((STATUS_WARNING, detail % {"unit": _LIBVIRT_SOCKET}, _ENABLE_LIBVIRT))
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
