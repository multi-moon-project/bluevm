# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
bluevm-host setup-iommu: the kernel parameters that the IOMMU needs.

inspect_iommu() reads the host, plan_setup_iommu() decides from that alone,
and KernelArgsStep makes the change through grubby. Only arguments of fixed
sets are added, removed or replaced, and only where the inverse grubby call
gives every place back what it had, because that call is the undo. What
only root can read adds refusals and changes no decision.

setupcheck.check_iommu_params() repeats the rules for what every user can
read, and names the same commands. What keeps a command away it takes from
here: boot_problems(), general_refusals(), and before it offers this
command setup_refusals().

docs/rancangan/FASE4-BLUEVM-HOST.md, section 6.1, has the design.
"""

import errno
import os
import shlex

from ..logger import log
from . import hostcli
from . import hostinspect
from . import hostrun
from . import hostwrite
from . import txn
from .hostrun import printable

OPERATION = "setup-iommu"

# The only arguments that a plan can add, remove or replace. amd_iommu=on is
# not a valid value, so it is in none of these sets.
ADDABLE = frozenset(["intel_iommu=on", "intel_iommu=on,igfx_off", "iommu=pt"])
REMOVABLE = frozenset(["amd_iommu=off", "intel_iommu=off", "iommu=off"])
REPLACEABLE = frozenset(["intel_iommu=off", "intel_iommu=igfx_off"])

# By CPU vendor: the arguments that keep the IOMMU off whatever else is
# there, and those that this command can add
_OFF = {"amd": ("amd_iommu=off", "iommu=off"), "intel": ("iommu=off",)}
_ADDED = {
    "amd": ("iommu=pt",),
    "intel": ("intel_iommu=on", "intel_iommu=on,igfx_off", "iommu=pt"),
}
_PASSTHROUGH = "iommu=pt"
# The settings of its key that --iommu-pt replaces
_NO_PASSTHROUGH = ([], ["iommu=off"])

_GRUB_DEFAULTS = "/etc/default/grub"
_ETC_CMDLINE = "/etc/kernel/cmdline"
_BLS_ENTRIES = "/boot/loader/entries"
_RESCUE_KERNEL = "/boot/vmlinuz-0-rescue-"
# The variable of _GRUB_DEFAULTS that grubby changes
_GRUB_ARGS = "GRUB_CMDLINE_LINUX"
# The code of the problem that root could not read the boot entries
_UNREADABLE = "entries-unreadable"
# The code of the refusal because the default boot entry is the rescue entry
RESCUE_DEFAULT = "rescue-default"


def setup_iommu_operation():
    """The Operation of "setup-iommu" """
    return hostcli.Operation(
        OPERATION,
        _("Set the kernel parameters that the IOMMU needs"),
        inspect=inspect_iommu,
        plan=lambda snapshot, args: plan_setup_iommu(snapshot, args.iommu_pt),
        add_arguments=_arguments,
        examples=((), ("--iommu-pt",)),
    )


def _arguments(parser):
    parser.add_argument(
        "--iommu-pt",
        action="store_true",
        help=_("Also set iommu=pt, which gives the host's own devices direct access to memory"),
    )


####################
# Kernel arguments #
####################


def _key(arg):
    return arg.partition("=")[0]


def _setting(args, key):
    """Every argument in ``args`` with this key, also one without a value"""
    return [arg for arg in args if _key(arg) == key]


def _updated(args, remove, add):
    """
    ``args`` after "grubby --remove-args --args": each key=value in
    ``remove`` takes one match away, and each one in ``add`` replaces every
    argument with its key
    """
    args = list(args)
    for arg in remove:
        if arg in args:
            args.remove(arg)
    for arg in add:
        args = [other for other in args if _key(other) != _key(arg)] + [arg]
    return args


def _has_word(args, word):
    """True when an intel_iommu= in ``args`` has ``word`` in its list of values"""
    return any(word in arg.partition("=")[2].split(",") for arg in _setting(args, "intel_iommu"))


def _starts_iommu(vendor, args, igfx_off=False):
    """
    True when a kernel with ``args`` turns the IOMMU on, on Intel with
    igfx_off when ``igfx_off`` is true
    """
    if any(arg in args for arg in _OFF[vendor]):
        return False
    if vendor == "amd":
        return True
    if len(_setting(args, "intel_iommu")) != 1 or not _has_word(args, "on"):
        return False
    return _has_word(args, "igfx_off") or not igfx_off


def _grubby_options(target, remove, add):
    options = ["--update-kernel=" + target]
    if remove:
        options.append("--remove-args=" + " ".join(remove))
    if add:
        options.append("--args=" + " ".join(add))
    return options


def typed_command(command, lists):
    """
    The grubby ``command`` as the user types it, never translated. ``lists``
    are the arguments that it changes: grubby's shell looks for a pattern
    among them in the directory where the user is, and only the names in /
    are known to match none.
    """
    if any(set(arg) & set("*?[") for args in lists for arg in args):
        return "cd / && sudo " + command
    return "sudo " + command


def _shown_command(remove, add, lists):
    """typed_command() of the call for every boot entry"""
    words = ["grubby"]
    for option in _grubby_options("ALL", remove, add):
        name, value = option.split("=", 1)
        words.append(option if value == "ALL" else '%s="%s"' % (name, value))
    return typed_command(" ".join(words), lists)


def ask_root_advice():
    """
    The advice in place of a grubby command as long as the boot entries are
    not known: nobody can say then whether grubby would damage them
    """
    return _("Run 'sudo bluevm-host check': it can read the boot entries and names the command.")


##############
# Inspection #
##############


class IOMMUSnapshot:
    """
    What setup-iommu has to know about a host.

    vendor, firmware_table_present, group_count: as in IOMMUState.
    booted, etc_kernel_cmdline, grub_cmdline_linux: the arguments of this
    boot, of /etc/kernel/cmdline (None without it) and of
    GRUB_CMDLINE_LINUX.
    mkconfig: the arguments that grub2-mkconfig writes into every boot
    entry, none with any of the reasons, because nobody needs them then.
    problems: boot_problems(). reasons, notes, complete: as in BootSnapshot,
    but complete is also False when root could not read the entries.
    entries: a list of BootEntry, or None when they are not known, as
    without root and with any of the reasons. default_index: as in
    BootSnapshot.
    general: the refusal inside a container. unfinished: those for the
    records of other runs, which the engine adds to every plan itself.
    """

    __slots__ = (
        "vendor",
        "firmware_table_present",
        "group_count",
        "booted",
        "etc_kernel_cmdline",
        "grub_cmdline_linux",
        "mkconfig",
        "problems",
        "reasons",
        "notes",
        "complete",
        "entries",
        "default_index",
        "general",
        "unfinished",
    )

    def __init__(
        self,
        vendor,
        firmware_table_present=True,
        group_count=0,
        booted=(),
        etc_kernel_cmdline=None,
        grub_cmdline_linux=None,
        mkconfig=(),
        problems=(),
        reasons=(),
        notes=(),
        complete=True,
        entries=None,
        default_index=None,
        general=(),
        unfinished=(),
    ):
        self.vendor = vendor
        self.firmware_table_present = firmware_table_present
        self.group_count = group_count
        self.booted = booted
        self.etc_kernel_cmdline = etc_kernel_cmdline
        self.grub_cmdline_linux = grub_cmdline_linux
        self.mkconfig = mkconfig
        self.problems = problems
        self.reasons = reasons
        self.notes = notes
        self.complete = complete
        self.entries = entries
        self.default_index = default_index
        self.general = general
        self.unfinished = unfinished

    @property
    def blocked(self):
        """The refusals that have nothing to do with kernel parameters"""
        return [*self.general, *self.unfinished]


def _entry_path(entry_id):
    return "%s/%s.conf" % (_BLS_ENTRIES, entry_id)


def _entry_problems(hostfs, entries):
    """
    The FileProblems of the ``entries`` that are a link or that grubby would
    damage. It does not see the arguments of an entry with a tab after
    "options", and loses them; it writes the arguments into every line that
    starts with these letters; and not every argument comes back as it was.
    """
    problems = []
    misread = []
    written = {}
    for entry in entries:
        name = entry.entry_id or ""
        link = hostinspect.link_problem(hostfs, "entry-format", _entry_path(name))
        problems += [link] if link else []
        options = []
        try:
            lines = hostfs.read_bytes(_entry_path(name)).split(b"\n")
            options = [line for line in lines if line.lstrip().startswith(b"options")]
        except OSError as e:
            log.info("Could not read the boot entry %s: %s", printable(name), e)
        whole = [line.split()[0] for line in options] == [b"options"]
        if not whole or not _setting(entry.args, "root") or os.path.basename(name) != name:
            misread.append(printable(name))
        else:
            written[name] = options[0].decode("utf-8", errors="replace").partition("options")[2]
    if misread:
        message = _(
            "grubby would damage these boot entries, because it does not read their arguments "
            "right: %(entries)s"
        ) % {"entries": ", ".join(misread)}
        advice = _(
            "Compare 'sudo grubby --info=ALL' with the files in %(path)s. Each needs one line "
            "that starts with 'options', a space and all arguments, root= among them."
        ) % {"path": _BLS_ENTRIES}
        problems.append(hostinspect.FileProblem("entry-format", message, advice))
    # sed writes the new line, and has its own use for these characters
    damaged = hostinspect.damaged_args_problem(
        hostfs, "entry-format", _BLS_ENTRIES, written, lost="\\&"
    )
    return problems + ([damaged] if damaged else [])


def _seed_problem(entries, default_index, ignored=()):
    """
    The FileProblem of a missing /etc/kernel/cmdline, or None. grubby makes
    it from the last entry, which can be old, and the next kernel takes its
    arguments from there. So the default entry must have the same ones, but
    for those with a key in ``ignored``.
    """
    source = entries[-1]
    default = next((entry for entry in entries if entry.index == default_index), entries[0])
    parts = []
    for entry, other in ((source, default), (default, source)):
        only = [arg for arg in entry.args if arg not in other.args and _key(arg) not in ignored]
        # A variable such as $tuned_params is for GRUB, not for the kernel
        only = [arg for arg in only if not arg.startswith("$")]
        if only:
            parts.append("%s: %s" % (printable(entry.entry_id), printable(" ".join(only))))
    if not parts:
        return None
    message = _(
        "%(path)s does not exist, and grubby would create it from the last boot entry. The next "
        "installed kernel would get the parameters of that entry, which differ from those of the "
        "default one: %(settings)s"
    ) % {"path": _ETC_CMDLINE, "settings": "; ".join(parts)}
    advice = hostinspect.write_cmdline_advice()
    return hostinspect.FileProblem("kernel-cmdline-missing", message, advice)


def boot_problems(env, boot):
    """
    The FileProblems because of which no grubby command may run on the host
    of the BootSnapshot ``boot`` before somebody repairs them. With a reason
    there is at most the one that is this reason: grubby is of no use then.
    """
    if boot.reasons:
        problem = hostinspect.unreadable_defaults(boot)
        return [problem] if problem else []
    problems = hostinspect.cmdline_problems(env.hostfs)
    if env.privileged and boot.entries is None:
        message = _("The boot entries cannot be read: %(error)s") % {"error": boot.default_error}
        advice = _("Find out why 'sudo grubby --info=ALL' fails.")
        problems.append(hostinspect.FileProblem(_UNREADABLE, message, advice))
    found = _entry_problems(env.hostfs, boot.entries or [])
    if boot.entries and not found and boot.etc_kernel_cmdline is None:
        # What differs in the keys of the IOMMU has refusals of its own
        seed = _seed_problem(boot.entries, boot.default_index, hostinspect.IOMMU_KEYS)
        found = [seed] if seed else []
    return problems + found


def _in_container(env):
    refusal = txn.container_refusal(env)
    return [refusal] if refusal else []


def _unfinished(env):
    """The refusals that the engine adds to every plan for the records of other runs"""
    return txn.plan_refusals(env, txn.TxStore(env), OPERATION, txn.Plan(OPERATION))


def general_refusals(env):
    """
    The refusals that have nothing to do with kernel parameters: inside a
    container, and because of unfinished transactions
    """
    return _in_container(env) + _unfinished(env)


def inspect_iommu(env, _args=None):
    """The IOMMUSnapshot of the host"""
    hostfs = env.hostfs
    state = hostinspect.iommu_state(hostfs)
    boot = hostinspect.boot_snapshot(env)
    problems = boot_problems(env, boot)
    usable = not boot.reasons
    return IOMMUSnapshot(
        state.vendor,
        firmware_table_present=state.table_present,
        group_count=state.group_count,
        booted=hostinspect.kernel_cmdline(hostfs),
        etc_kernel_cmdline=boot.etc_kernel_cmdline,
        grub_cmdline_linux=boot.grub_cmdline_linux,
        mkconfig=hostinspect.mkconfig_cmdline(hostfs) if usable else [],
        problems=problems,
        reasons=boot.reasons,
        notes=boot.notes,
        complete=boot.complete and _UNREADABLE not in [problem.code for problem in problems],
        # With a reason these may not be the entries that the host boots
        entries=boot.entries if usable else None,
        default_index=boot.default_index,
        general=_in_container(env),
        unfinished=_unfinished(env),
    )


###########
# Planner #
###########


class _Refused(Exception):
    """What every user can read allows no change; ``refusals`` say why"""

    def __init__(self, *refusals):
        super().__init__(", ".join(refusal.code for refusal in refusals))
        self.refusals = list(refusals)


def plan_setup_iommu(snapshot, iommu_pt=False):
    """The Plan for an IOMMUSnapshot; ``iommu_pt``: the user also wants iommu=pt"""
    refusals = list(snapshot.general)
    planner = _Planner(snapshot, iommu_pt)
    try:
        step, notes = planner.decide()
    except _Refused as e:
        refusals += e.refusals
        return txn.Plan(
            OPERATION, notes=snapshot.notes, refusals=refusals, complete_view=snapshot.complete
        )
    refusals += planner.refusals
    notes += planner.dropped_note(step)
    if step is None:
        notes += snapshot.notes
        # With a change this is a refusal
        notes += [each.message for each in snapshot.problems if each.code == _UNREADABLE]
        return txn.Plan(OPERATION, notes=notes, refusals=refusals, complete_view=snapshot.complete)
    warnings = []
    if _PASSTHROUGH in step.add:
        warnings.append(
            _(
                "iommu=pt maps host devices 1:1 and weakens DMA isolation for the host; VFIO "
                "devices are still isolated"
            )
        )
    return txn.Plan(
        OPERATION,
        changes=[step.change(_entry_lines(snapshot.entries or ()))],
        steps=[step],
        notes=[*notes, _("The change takes effect after a restart."), *snapshot.notes],
        warnings=warnings,
        refusals=refusals,
        reboot_required=True,
        complete_view=snapshot.complete,
    )


def setup_refusals(env):
    """
    The refusals of "setup-iommu" for the host as it is, also those of the
    engine: whoever offers the command asks here first
    """
    snapshot = inspect_iommu(env)
    plan = plan_setup_iommu(snapshot)
    engine = txn.plan_refusals(env, txn.TxStore(env), OPERATION, plan)
    return [*snapshot.general, *engine, *plan.refusals[len(snapshot.general) :]]


def lost_at_restart(env):
    """(message, advice) when the IOMMU is on and a restart may turn it off, else None"""
    return _Planner(inspect_iommu(env), iommu_pt=False).lost_at_restart()


def _entry_lines(entries):
    """What the change does to each boot entry, for root"""
    lines = []
    for entry in entries:
        text = _("Not changed: %(title)s") if _is_rescue(entry.kernel) else "%(title)s"
        lines.append(text % {"title": entry.title or entry.entry_id})
    return lines


class _Planner:
    """
    The rules of section 6.1 for one snapshot. places are the argument
    lists that every user can read: this boot, then the files that grubby
    changes together with the boot entries. known are all lists that this
    run can read.

    The places alone decide which change it is, or raise their refusal.
    refusals are the others, which leave the decision as it is: root can
    see more of them, and has to find the plan that the user confirmed.
    """

    def __init__(self, snapshot, iommu_pt):
        self.snapshot = snapshot
        self.vendor = snapshot.vendor
        self.iommu_pt = iommu_pt
        self.places = {"/proc/cmdline": snapshot.booted}
        if snapshot.etc_kernel_cmdline is not None:
            self.places[_ETC_CMDLINE] = snapshot.etc_kernel_cmdline
        if snapshot.grub_cmdline_linux:
            # grubby changes no empty value, so that is no place of an argument
            self.places[_GRUB_ARGS] = snapshot.grub_cmdline_linux
        self.booted, *self.files = self.places.values()
        self.entries = snapshot.entries or []
        self.known = [*self.places.values(), *(entry.args for entry in self.entries)]
        default = [entry for entry in self.entries if entry.index == snapshot.default_index]
        self.default_entry = default[0] if default else None
        # No change may lose it: it keeps VT-d off for the integrated graphics
        self.igfx_off = any(_has_word(args, "igfx_off") for args in self.places.values())
        self.refusals = []
        self.restart_notes = []

    def decide(self):
        """
        (the KernelArgsStep, the notes about it), or (None, the notes that
        say why nothing has to change). Look at refusals afterwards.
        """
        if self.vendor not in _OFF:
            text = _("This CPU is neither from AMD nor from Intel; bluevm-host cannot set it up.")
            raise _Refused(txn.Refusal("cpu-unsupported", text))
        step, note = self._start_iommu()
        self._check_change(step, self._way_out())
        lost = self.lost_at_restart()
        notes = list(lost or [note])
        if self.iommu_pt:
            step, note = self._add_passthrough(step)
            self._check_change(step, _without_passthrough())
            notes.append(note)
        if step is None:
            if self.refusals or self.snapshot.blocked:
                # What they ask for comes first, and a restart may not help
                notes = [note for note in notes if note not in self.restart_notes]
            return None, [note for note in notes if note]
        self._check_new_cmdline()
        self._check_grub_defaults(step)
        return step, list(lost or ())

    def dropped_note(self, step):
        """
        The note that a later grub2-mkconfig drops an added argument, one of
        ``step`` or an earlier one, because grubby cannot write it into
        /etc/default/grub. setup-iommu does not see that the entries lost it:
        /etc/kernel/cmdline can still have it.
        """
        if _GRUB_ARGS in self.places or self.snapshot.reasons or self.lost_at_restart():
            return []
        lists = [*self.places.values(), step.add if step else []]
        dropped = [
            arg
            for arg in _ADDED[self.vendor]
            if any(arg in args for args in lists) and arg not in self.snapshot.mkconfig
        ]
        if not dropped:
            return []
        text = _(
            "GRUB_CMDLINE_LINUX in /etc/default/grub is empty or not set, and grubby leaves "
            "it that way, so a later grub2-mkconfig writes the boot entries without "
            "%(parameters)s."
        ) % {"parameters": " ".join(dropped)}
        if self.refusals or self.snapshot.blocked or self.snapshot.problems:
            return [text]
        if self.snapshot.entries is None:
            # As root it names the command
            return [text + " " + self._then_run()]
        command = self._command([], _updated([], [], dropped))
        return [text + " " + _("Then run '%(command)s'.") % {"command": command}]

    def lost_at_restart(self):
        """
        (message, advice) when the IOMMU is on, but not after a later start,
        else None: the default boot entry, or the files, from which a new
        kernel gets its arguments, have other ones than this boot. Those
        were typed into the boot menu, or a rollback took them out again.
        """
        snapshot = self.snapshot
        if self.vendor not in _OFF or not snapshot.group_count or snapshot.reasons:
            return None
        entry = self.default_entry
        stays = entry is None or self._turns_on(entry.args)
        # Also with GRUB_CMDLINE_LINUX_DEFAULT, which is no place of grubby
        lists = [*self.files, *filter(None, [snapshot.mkconfig])]
        configured = any(self._turns_on(args) for args in lists)
        if stays and (configured or not self.files):
            return None
        text = _(
            "The IOMMU is on, but a restart or a new kernel may turn it off, because other kernel "
            "parameters are configured: %(settings)s"
        ) % {"settings": self._settings(self._covered(), [] if stays else [entry])}
        rescue = not stays and _is_rescue(entry.kernel)
        if entry is None or (stays == configured and not rescue):
            return text, _("Restart the computer.") + " " + self._then_run()
        refusals = [*snapshot.blocked, *self._hindrances()]
        if refusals:
            return text, " ".join(refusal.advice for refusal in refusals)
        if rescue:
            return text, self._other_default() + " " + self._then_run()
        # After a restart they still differ, and setup-iommu changes only
        # what is the same everywhere
        return text, self._way_out(stale=True)

    def _turns_on(self, args):
        """True when the IOMMU is on after a start with ``args``"""
        if self.snapshot.group_count and not _starts_iommu(self.vendor, self.booted):
            # A default of the kernel did it, or an argument that is there twice
            if _has_word(self.booted, "on") and not _has_word(args, "on"):
                return False
            return not REMOVABLE & (set(args) - set(self.booted))
        return _starts_iommu(self.vendor, args)

    # Which arguments change

    def _start_iommu(self):
        """(the step that turns the IOMMU on, None), or (None, why it needs none)"""
        if self.snapshot.group_count:
            if self.vendor == "amd":
                return None, _("The IOMMU is on. No kernel parameter is needed.")
            return None, _("The IOMMU is on. The kernel parameters need no change.")
        if not self.snapshot.firmware_table_present:
            raise _Refused(_firmware_refusal(self.vendor))
        places = self.places.values()
        # On AMD the kernel turns it on without an argument
        asked = places if self.vendor == "amd" else [self.booted]
        if all(_starts_iommu(self.vendor, args) for args in asked):
            raise _Refused(_inactive_refusal(self.vendor))
        if self.files and all(self._is_configured(args) for args in self.files):
            return None, self._restart_note()
        remove = [arg for arg in _OFF[self.vendor] if any(arg in args for args in places)]
        add = []
        replaced = []
        if self.vendor == "intel":
            settings = [_setting(args, "intel_iommu") for args in places]
            replaced = settings[0]
            if any(setting != replaced for setting in settings) or not (
                replaced == [] or (len(replaced) == 1 and replaced[0] in REPLACEABLE)
            ):
                twice = any(len(setting) > 1 for setting in settings)
                self._refuse("duplicate-args" if twice else "existing-value", self._way_out())
            add = [self._wanted(self.igfx_off)]
        step = KernelArgsStep(add, remove, replaced)
        codes = {step.mismatch(args) for args in places}
        if codes != {None}:
            code = "duplicate-args" if "duplicate-args" in codes else "entries-differ"
            self._refuse(code, self._way_out())
        return step, None

    def _add_passthrough(self, step):
        """(``step`` with iommu=pt in addition, None), or (``step``, why it is not added)"""
        settings = [_setting(args, "iommu") for args in self.places.values()]
        booted, *files = settings
        if all(setting == [_PASSTHROUGH] for setting in files or [booted]):
            entry = self.default_entry
            if entry is not None and _setting(entry.args, "iommu") != [_PASSTHROUGH]:
                command = self._command([], [_PASSTHROUGH])
                self._refuse_default(_run_advice(command), ["iommu"])
            if booted == [_PASSTHROUGH]:
                return step, _("iommu=pt is already set.")
            text = _(
                "Restart to apply the kernel parameters: iommu=pt is configured, but this boot "
                "was started without it."
            )
            return step, self._ask_restart(text)
        if any(setting != booted for setting in settings) or booted not in _NO_PASSTHROUGH:
            code = "entries-differ"
            if any(set(setting) - {"iommu=off"} for setting in settings):
                code = "existing-value"
            if any(len(setting) > 1 for setting in settings):
                code = "duplicate-args"
            self._refuse(code, self._passthrough_advice(booted, files), ["iommu"])
        step = step or KernelArgsStep()
        remove = step.remove + [arg for arg in booted if arg not in step.remove]
        return KernelArgsStep(step.add + [_PASSTHROUGH], remove, step.replaced), None

    def _passthrough_advice(self, booted, files):
        """How to come to the same iommu= everywhere; ``booted``, ``files``: the settings of now"""
        lost = self.lost_at_restart()
        if lost:
            return lost[1]
        if booted != [_PASSTHROUGH] or files[1:] != files[:-1] or files[0] not in _NO_PASSTHROUGH:
            return _without_passthrough()
        # Only this boot has it, as after a rollback, or only the entries
        entry = self.default_entry
        if entry is not None and _setting(entry.args, "iommu") == [_PASSTHROUGH]:
            return _run_advice(self._command([], [_PASSTHROUGH]))
        return _("Restart the computer.") + " " + self._then_run()

    def _is_configured(self, args):
        """True when a restart with ``args`` turns the IOMMU on and loses no igfx_off"""
        return _starts_iommu(self.vendor, args, self.igfx_off)

    @staticmethod
    def _wanted(igfx_off):
        return "intel_iommu=on,igfx_off" if igfx_off else "intel_iommu=on"

    def _restart_note(self):
        """
        The note that a restart is all that is missing, unless root sees
        that it does not help: a restart does not run grub2-mkconfig, so the
        default boot entry keeps the arguments that it has
        """
        if hostinspect.REASON_NO_ENTRIES in self.snapshot.reasons:
            self.refusals = self._hindrances()
        entry = self.default_entry
        if entry is not None and not self._is_configured(entry.args):
            self._refuse_default(self._way_out(stale=True))
        if self.vendor == "amd":
            present = [arg for arg in _OFF["amd"] if arg in self.booted]
            text = _(
                "Restart to apply the kernel parameters: this boot still uses %(parameters)s, "
                "which turns the IOMMU off."
            ) % {"parameters": " ".join(present)}
        else:
            text = _(
                "Restart to apply the kernel parameters: intel_iommu=on is configured, but this "
                "boot was started with other parameters."
            )
        return self._ask_restart(text)

    def _ask_restart(self, note):
        """``note``, which asks for a restart and which a refused plan leaves out"""
        self.restart_notes.append(note)
        return note

    # What keeps a change away

    def _check_change(self, step, advice):
        """
        Refuse ``step`` when grubby cannot make the change, or when its undo
        could not give back what a boot entry or a file has now.
        ``advice``: what to do about the arguments of a boot entry.
        """
        if step is None or self.refusals:
            return
        self.refusals = self._hindrances()
        codes = {}
        for entry in self.entries:
            codes.setdefault(step.mismatch(entry.args), []).append(entry)
        for code in ("duplicate-args", "entry-value", "entries-differ"):
            if code in codes:
                self._refuse_entries(code, advice, codes[code], step.keys)
        entry = self.default_entry
        if entry is not None and (
            _is_rescue(entry.kernel) or not self._turns_on(step.changed(entry.args))
        ):
            lost = self.lost_at_restart()
            self._refuse_default(lost[1] if lost else self._way_out())

    def _check_new_cmdline(self):
        """
        Refuse when grubby would create /etc/kernel/cmdline with other
        arguments than the default entry has. boot_problems() leaves out
        those of the IOMMU; without a refusal the keys of the change are the
        same in every entry, but maybe not the others.
        """
        if self.entries and self.snapshot.etc_kernel_cmdline is None:
            seed = _seed_problem(self.entries, self.snapshot.default_index)
            if seed:
                self._add_refusal(self._until(seed.code, seed.message, seed.advice))

    def _check_grub_defaults(self, step):
        """Refuse a ``step`` that takes the last argument out of GRUB_CMDLINE_LINUX"""
        if _GRUB_ARGS in self.places and not step.changed(self.places[_GRUB_ARGS]):
            text = _(
                "GRUB_CMDLINE_LINUX in /etc/default/grub would have no argument left, and grubby "
                "adds none to an empty value, so the change could not be undone."
            )
            refusal = txn.Refusal("grub-default-empty", text, self._way_out())
            raise _Refused(*self._most_urgent(refusal))

    def _hindrances(self):
        """The refusals of a host whose arguments bluevm-host cannot change, whatever they are"""
        reasons = self.snapshot.reasons
        if self.snapshot.problems:
            return [
                self._until(problem.code, problem.message, problem.advice)
                for problem in self.snapshot.problems
            ]
        if reasons == [hostinspect.REASON_NO_ENTRIES]:
            text = _("grubby lists no boot entry, so /boot is empty or not mounted.")
            advice = _("Mount /boot, so that 'sudo grubby --info=ALL' lists the boot entries.")
            return [self._until(hostinspect.REASON_NO_ENTRIES, text, advice)]
        if reasons == [hostinspect.REASON_KERNELOPTS]:
            text = _(
                "A boot entry takes its parameters from the variable $kernelopts, and grubby "
                "skips such an entry."
            )
            advice = _("'%(command)s' shows it.") % {
                "command": "sudo grep -r kernelopts " + _BLS_ENTRIES
            }
            advice = self._by_tool() + " " + advice
            return [txn.Refusal(hostinspect.REASON_KERNELOPTS, text, advice)]
        if reasons:
            text = _("bluevm-host cannot change kernel parameters on this host (%(reasons)s).")
            text %= {"reasons": ", ".join(reasons)}
            return [txn.Refusal("backend", text, self._by_tool())]
        return []

    def _until(self, code, text, advice):
        """The refusal ``code`` of a host on which this command works after a repair"""
        return txn.Refusal(code, text, advice + " " + self._then_run())

    def _then_run(self):
        command = "sudo bluevm-host " + OPERATION + (" --iommu-pt" if self.iommu_pt else "")
        return _("Then run '%(command)s'.") % {"command": command}

    def _other_default(self):
        """How to choose a default boot entry that is not the rescue entry"""
        kernels = [entry.kernel for entry in self.entries if entry.kernel]
        kernel = next((kernel for kernel in kernels if not _is_rescue(kernel)), "...")
        return _("Choose another default boot entry, for example with '%(command)s'.") % {
            "command": "sudo grubby --set-default=" + shlex.quote(printable(kernel))
        }

    def _most_urgent(self, refusal):
        """
        [``refusal``], or else what keeps every change away: the advice of
        ``refusal`` holds a grubby command, which must not run in a container,
        before an unfinished transaction is closed, or on files that it
        would damage
        """
        if self.snapshot.blocked:
            return self._hindrances()
        return self._hindrances() or [refusal]

    def _refuse(self, code, advice, keys=None):
        """Raise the refusal ``code`` with the settings of the places for ``keys``"""
        raise _Refused(*self._most_urgent(self._argument_refusal(code, advice, (), keys)))

    def _add_refusal(self, refusal):
        """
        Add what only root can see, unless there is a refusal already: its
        advice may solve this one too
        """
        if not self.refusals:
            self.refusals = self._most_urgent(refusal)

    def _refuse_entries(self, code, advice, entries, keys=None):
        """_add_refusal() for ``code`` with the settings of ``entries``"""
        advice += " " + _("'sudo grubby --info=ALL' shows the boot entries.")
        self._add_refusal(self._argument_refusal(code, advice, entries, keys))

    def _refuse_default(self, advice, keys=None):
        """
        Add the refusal of a default boot entry that would not have the right
        arguments. The change does not reach the rescue entry, and a command
        for every entry would take its old arguments, the way back, from it.
        """
        entry = self.default_entry
        if not _is_rescue(entry.kernel):
            self._refuse_entries("entries-differ", advice, [entry], keys)
            return
        text = _(
            "The default boot entry is the rescue entry, and setup-iommu leaves the kernel "
            "parameters of that one as they are."
        )
        self._add_refusal(self._until(RESCUE_DEFAULT, text, self._other_default()))

    def _argument_refusal(self, code, advice, entries, keys):
        """The refusal ``code`` with the settings that are in the way"""
        text = {
            "duplicate-args": _("A kernel parameter occurs twice in one place: %(settings)s"),
            "entries-differ": _("The kernel parameters are not the same everywhere: %(settings)s"),
            "existing-value": _(
                "The kernel parameters have a value that bluevm-host does not replace, or not "
                "the same one everywhere: %(settings)s"
            ),
            "entry-value": _(
                "A boot entry has a kernel parameter that the change would drop and a rollback "
                "could not give back: %(settings)s"
            ),
        }[code]
        settings = self._settings(keys or self._covered(), entries)
        return txn.Refusal(code, text % {"settings": settings}, advice)

    def _covered(self):
        """The keys of the arguments that a command of _way_out() changes"""
        keys = [_key(arg) for arg in self._removable()]
        return ["intel_iommu"] + keys if self.vendor == "intel" else keys

    def _settings(self, keys, entries):
        """
        What each place, or each one of ``entries``, has for ``keys``. After
        the places comes what only boot entries have, because a command
        covers that too.
        """
        lists = {entry.entry_id: entry.args for entry in entries} or dict(self.places)
        parts = []
        for name, args in lists.items():
            found = " ".join(arg for arg in args if _key(arg) in keys)
            parts.append("%s: %s" % (printable(name), printable(found) or _("none")))
        if not entries:
            shown = {arg for args in self.places.values() for arg in args}
            others = dict.fromkeys(arg for entry in self.entries for arg in entry.args)
            others = [arg for arg in others if arg not in shown and _key(arg) in keys]
            if others:
                parts.append("%s: %s" % (_("boot entries"), printable(" ".join(others))))
        return "; ".join(parts)

    # The way out

    def _command(self, remove, add):
        """The command for what grubby changes, which is not the list of this boot"""
        lists = [*self.files, *(entry.args for entry in self.entries)]
        return _shown_command(remove, add, lists)

    def _removable(self):
        """The arguments that turn the IOMMU off wherever they are"""
        return [arg for arg in _OFF[self.vendor] if any(arg in args for args in self.known)]

    def _way_out(self, stale=False):
        """
        The advice for arguments that differ: one command made of fixed
        arguments, the same that check "iommu-params" names. After it and a
        restart this command has an answer. ``stale``: only the default boot
        entry differs from the files, so the command gives it what they have.
        """
        if self.snapshot.entries is None:
            return ask_root_advice()
        remove = []
        for arg in self._removable():
            # --remove-args drops one match for each time it names key=value
            remove += [arg] * max(args.count(arg) for args in self.known)
        if self.vendor == "amd":
            return _run_advice(self._command(remove, []))
        if any(_has_word(args, "igfx_off") for args in self.known):
            advice = _run_advice(self._command(remove, [self._wanted(True)]))
            return (
                advice
                + " "
                + _(
                    "igfx_off stays: it keeps VT-d off for the integrated graphics, and some "
                    "computers show no picture without it."
                )
            )
        if stale:
            return _run_advice(self._command(remove, [self._wanted(False)]))
        if any(_setting(args, "intel_iommu") for args in self.known):
            # The bare key drops every value
            remove = ["intel_iommu"] + remove
        return _(
            "Run '%(command)s', restart the computer, then run 'sudo bluevm-host setup-iommu'."
        ) % {"command": self._command(remove, [])}

    def _by_tool(self):
        """What the user has to set and to remove without grubby"""
        remove = [] if self.snapshot.group_count else self._removable()
        add = []
        if self.vendor == "intel" and not self.snapshot.group_count:
            add.append(self._wanted(any(_has_word(args, "igfx_off") for args in self.known)))
        if self.iommu_pt:
            add.append(_PASSTHROUGH)
        if not add:
            text = _(
                "Remove %(remove)s with the tool of the distribution, then restart the computer."
            )
        elif not remove:
            text = _("Set %(add)s with the tool of the distribution, then restart the computer.")
        else:
            text = _(
                "Set %(add)s and remove %(remove)s with the tool of the distribution, then "
                "restart the computer."
            )
        return text % {"add": " ".join(add), "remove": " ".join(remove)}


def _firmware_refusal(vendor):
    if vendor == "amd":
        text = _("The firmware provides no IVRS table, so the IOMMU (AMD-Vi) is off.")
        advice = _('Enable the IOMMU in the firmware settings; "Auto" may not be enough.')
    else:
        text = _("The firmware provides no DMAR table, so the IOMMU (VT-d) is off.")
        advice = _("Enable VT-d in the firmware settings.")
    return txn.Refusal("firmware-iommu-off", text, advice)


def _inactive_refusal(vendor):
    text = _("The firmware provides an IOMMU, but the kernel did not turn it on.")
    advice = _("Read the kernel messages about it: sudo journalctl -k -b | grep '%(prefix)s'")
    advice %= {"prefix": {"amd": "AMD-Vi", "intel": "DMAR"}[vendor]}
    return txn.Refusal("iommu-inactive", text, advice)


def _run_advice(command):
    return _("Run '%(command)s', then restart the computer.") % {"command": command}


def _without_passthrough():
    return _(
        "Run 'sudo bluevm-host setup-iommu' without --iommu-pt. bluevm-host sets iommu=pt only "
        "when no place has another iommu= value than off."
    )


########
# Step #
########

_READ_ERRORS = (txn.StepFailed, hostrun.CommandError, hostrun.ToolMissing, OSError)


def _is_rescue(kernel):
    return (kernel or "").startswith(_RESCUE_KERNEL)


def _command_line(args):
    """``args`` as one line of text that the kernel splits into them again"""
    return " ".join('"%s"' % arg if " " in arg else arg for arg in args)


def _summary(old, new):
    """The text for a change that takes the arguments ``old`` away and adds ``new``"""
    old = {_key(arg): arg for arg in old}
    parts = []
    for arg in new:
        if _key(arg) in old:
            names = {"old": old.pop(_key(arg)), "new": arg}
            parts.append(_("replace %(old)s with %(new)s") % names)
        else:
            parts.append(_("add %(parameter)s") % {"parameter": arg})
    parts += [_("remove %(parameter)s") % {"parameter": arg} for arg in old.values()]
    return _("Change the kernel parameters: %(changes)s") % {"changes": ", ".join(parts)}


def boot_menu_step():
    """The first step of every way back after a start that failed: how to reach the boot menu"""
    return _(
        "1. After a start that did not reach the desktop, the next start shows the boot menu by "
        "itself for a few seconds. If it does not, press F4 (or F8) repeatedly right after the "
        "firmware logo, or Esc once. If you see 'grub>', type 'normal' and press Enter."
    )


class _BootState:
    """
    What the kernel gets at the next starts: entries, the BootEntry objects
    by their ids and in grubby's order, and the arguments in the two files
    that an update of every entry changes too. cmdline is None without
    /etc/kernel/cmdline, and grub for an /etc/default/grub that a shell
    cannot read.
    """

    def __init__(self, env):
        grubby = hostrun.resolve_tool(env, "grubby")
        found = hostinspect.parse_grubby_info(env.runner.run([grubby, "--info=ALL"]).stdout)
        if not found:
            # grubby then changes the two files alone, and says that all is well
            raise txn.StepFailed(_("grubby lists no boot entry, so /boot is empty or not mounted."))
        self.entries = {entry.entry_id: entry for entry in found}
        self.cmdline = hostinspect.etc_cmdline(env.hostfs)
        self.grub = hostinspect.grub_cmdline(env.hostfs)
        if self.grub is None and not env.hostfs.exists(_GRUB_DEFAULTS):
            self.grub = []

    def lists(self):
        """The arguments of every place that has some"""
        places = [entry.args for entry in self.entries.values()]
        return places + [args for args in (self.cmdline, self.grub) if args]


class KernelArgsStep(txn.Step):
    """
    Change kernel arguments with one grubby call for every boot entry,
    which also changes /etc/kernel/cmdline and GRUB_CMDLINE_LINUX, and give
    the rescue entry its arguments back with a second one. ``replaced``
    holds the arguments that one of ``add`` replaces because it has the
    same key. The undo is the inverse call.

    ``before`` holds argument lists: entries, [{"id", "kernel", "args"}];
    cmdline, None without /etc/kernel/cmdline; grub, [] for a
    GRUB_CMDLINE_LINUX that grubby does not change; seed, the arguments
    that grubby makes a missing /etc/kernel/cmdline from. default is the
    answer of "grubby --default-index", None when it is not known.

    Other programs change boot entries too: a new kernel adds an argument
    to the older ones, and grub2-mkconfig writes them all anew. So after
    the change only the arguments with the keys of the step count.
    """

    kind = "kernel-args"
    restart_required = True

    def __init__(self, add=(), remove=(), replaced=()):
        super().__init__()
        self.add = list(add)
        self.remove = list(remove)
        self.replaced = list(replaced)
        # What the inverse call adds
        self.given_back = self.remove + self.replaced
        self.keys = {_key(arg) for arg in self.add + self.given_back}
        for args, allowed in (
            (self.add, ADDABLE),
            (self.remove, REMOVABLE),
            (self.replaced, REPLACEABLE),
        ):
            if not allowed.issuperset(args):
                raise ValueError("setup-iommu does not change %s" % args)
        # {"text", "inverse"} for "history" and for a host without blueVM
        self.recovery = None
        self._recovery_lines = []
        self._grubby_errors = []

    # Arguments

    def _touched(self, args):
        return sorted(arg for arg in args if _key(arg) in self.keys)

    def mismatch(self, args):
        """
        None when the undo gives a place with ``args`` back what the change
        takes from it, so when it has exactly the arguments to remove and to
        replace and no other one with these keys. Else the refusal's code.
        """
        touched = self._touched(args)
        if touched == sorted(self.given_back):
            return None
        if len({_key(arg) for arg in touched}) != len(touched):
            return "duplicate-args"
        return "entry-value" if set(touched) - set(self.given_back) else "entries-differ"

    def changed(self, args):
        """``args`` after the change"""
        return _updated(args, self.remove, self.add)

    def _undone(self, args):
        """``args`` after the inverse call"""
        return _updated(args, self.add, self.given_back)

    def _stage(self, place, args):
        """
        "before" or "after" when ``args``, those of ``place`` now, are what
        it had before or after the change, else None, as for a kernel
        command line without root= and for arguments that are not known.
        Nor can the undo give anything back to an empty GRUB_CMDLINE_LINUX.
        """
        if args is None or (place != _GRUB_ARGS and not _setting(args, "root")):
            return None
        touched = self._touched(args)
        if touched == sorted(self.given_back):
            return "before"
        return "after" if args and touched == sorted(self.add) else None

    # The plan's lines

    def _line(self, action, target, params, summary, details=()):
        # A record of this operation has one change id
        return txn.Change(self.kind, self.kind, action, target, params, summary, details=details)

    def change(self, details=()):
        """The Change of this step; ``details`` are lines about the boot entries"""
        params = {"add": self.add, "remove": self.remove, "replaced": self.replaced}
        summary = _summary(self.given_back, self.add)
        return self._line("update", self.kind, params, summary, details)

    # The host

    @staticmethod
    def _paths(entry_ids):
        """The files that the change writes, in the order of grubby"""
        return [_GRUB_DEFAULTS, *(_entry_path(entry_id) for entry_id in entry_ids), _ETC_CMDLINE]

    @staticmethod
    def _default_index(env):
        """What grubby says, or None when it fails. An empty line is an answer too."""
        try:
            grubby = hostrun.resolve_tool(env, "grubby")
            return env.runner.run([grubby, "--default-index"]).stdout.strip()
        except _READ_ERRORS as e:
            log.info("The default boot entry is not known: %s", e)
            return None

    def _grubby(self, env, target, remove, add):
        """
        Change arguments. grubby exits 0 also when it could not write a
        file; only its stderr says so. So verify_applied() has to look.
        """
        argv = [hostrun.resolve_tool(env, "grubby"), *_grubby_options(target, remove, add)]
        try:
            errors = hostrun.one_line(env.runner.run(argv, mutating=True).stderr)
        finally:
            # GRUB reads the files of the entries, which this replaced. After
            # each call, because the next one can get the blocks that it freed.
            env.writer.settle(_BLS_ENTRIES)
        if errors:
            log.info("grubby: %s", errors)
            self._grubby_errors.append(errors)

    def _flush(self, env, entry_ids):
        """Get the changes to the disk before the record says that they are made: grubby does not"""
        for path in self._paths(entry_ids):
            if env.hostfs.exists(path):
                env.writer.sync(path)

    @staticmethod
    def _wrong_labels(env):
        """Those of the two files in /etc that do not have the SELinux label of the policy"""
        if not env.labeler.enabled():
            return []
        paths = [path for path in (_GRUB_DEFAULTS, _ETC_CMDLINE) if env.hostfs.exists(path)]
        return [path for path in paths if not env.labeler.check(path)]

    def _problems(self, env, text, places):
        """The problem texts for ``places`` whose arguments are wrong, and for wrong labels"""
        problems = [text % {"place": printable(place)} for place in places]
        if places and self._grubby_errors:
            errors = " ".join(self._grubby_errors)
            problems.append(_("grubby reported: %(errors)s") % {"errors": errors})
        problems += [
            _("%(path)s does not have the SELinux label of the policy.") % {"path": path}
            for path in self._wrong_labels(env)
        ]
        return problems

    # The change

    def snapshot(self, env, txdir):
        now = _BootState(env)
        entries = list(now.entries.values())
        if (
            hostinspect.cmdline_problems(env.hostfs)
            or _entry_problems(env.hostfs, entries)
            or any(self.mismatch(args) for args in now.lists())
        ):
            # The planner saw nothing of this, but package managers could
            # still work then
            raise txn.StepFailed(
                _("Another program changed the boot configuration; run the command again.")
            )
        for path in self._paths(now.entries):
            state = env.writer.state(path)
            if state.exists and state.ftype != "file":
                raise txn.StepFailed(_("%(path)s is not a regular file.") % {"path": path})
        if env.labeler.enabled():
            # A missing restorecon has to stop the change before it starts
            env.labeler.tool()
        self.before = {
            "entries": [
                {"id": entry.entry_id, "kernel": entry.kernel or "", "args": entry.args}
                for entry in entries
            ],
            "default": self._default_index(env),
            "cmdline": now.cmdline,
            "grub": now.grub,
            "seed": entries[-1].args if now.cmdline is None else None,
        }
        rescue = [entry.title or entry.entry_id for entry in entries if _is_rescue(entry.kernel)]
        command = _shown_command(self.add, self.given_back, now.lists())
        self._recovery_lines = self._recovery_text(rescue[0] if rescue else None, command)
        self.recovery = {
            "text": " ".join(self._recovery_lines),
            "inverse": ["grubby", *_grubby_options("ALL", self.add, self.given_back)],
        }

    def _recovery_text(self, rescue, command):
        """
        The lines for a computer that does not start after the change.
        ``rescue`` is the title of the rescue entry, None without one, and
        ``command`` the undo without bluevm-host.
        """
        names = {"added": " ".join(self.add), "missing": " ".join(self.given_back)}
        again = _("make the same change there.")
        if not self.given_back:
            again = _("delete the same text there.")
            edit = _('delete "%(added)s" from the line that starts with "linux"')
        elif not self.add:
            edit = _('add "%(missing)s" back to the line that starts with "linux"')
        else:
            edit = _(
                'delete "%(added)s" from the line that starts with "linux" and add "%(missing)s" '
                "back to it"
            )
        names.update(edit=edit % names, title=printable(rescue), again=again)
        second = _(
            "2. No boot entry keeps the old parameters. Select the normal entry, press e, "
            "%(edit)s, and press Ctrl+X."
        )
        if rescue is not None:
            second = _(
                '2. Choose "%(title)s"; it still uses the previous kernel parameters. Or select '
                "the normal entry, press e, %(edit)s, and press Ctrl+X. If the rescue entry does "
                "not start either, press e on it and %(again)s"
            )
        return [
            _("If the computer does not start after the restart:"),
            boot_menu_step(),
            second % names,
            _('3. After logging in, run "sudo bluevm-host rollback %(txid)s".')
            % {"txid": self.transaction.txid},
            _("4. If bluevm-host or /var/lib/bluevm is gone, run instead: %(command)s")
            % {"command": command},
        ]

    def apply(self, env, txdir):
        self._grubby(env, "ALL", self.remove, self.add)
        entries = self.before["entries"]
        for kernel in dict.fromkeys(entry["kernel"] for entry in entries):
            if _is_rescue(kernel):
                self._grubby(env, kernel, self.add, self.given_back)
        if env.labeler.enabled():
            for path in (_GRUB_DEFAULTS, _ETC_CMDLINE):
                if env.hostfs.exists(path):
                    env.labeler.restore(path)
        self._flush(env, [entry["id"] for entry in entries])
        self.messages += self._recovery_lines

    def verify_applied(self, env):
        now = _BootState(env)
        wrong = []
        for entry in self.before["entries"]:
            found = now.entries.get(entry["id"])
            wanted = entry["args"] if _is_rescue(entry["kernel"]) else self.changed(entry["args"])
            if found is None or sorted(found.args) != sorted(wanted):
                wrong.append(entry["id"])
        if self.before["cmdline"] is not None:
            if sorted(now.cmdline or []) != sorted(self.changed(self.before["cmdline"])):
                wrong.append(_ETC_CMDLINE)
        elif now.cmdline is not None and self._stage(_ETC_CMDLINE, now.cmdline) != "after":
            # A new one. Without it the next kernel takes the arguments of
            # the running system.
            wrong.append(_ETC_CMDLINE)
        if self.before["grub"]:
            if sorted(now.grub or []) != sorted(self.changed(self.before["grub"])):
                wrong.append(_GRUB_ARGS)
        text = _("%(place)s does not have the expected kernel parameters.")
        problems = self._problems(env, text, wrong)
        if self.before["default"] not in (None, self._default_index(env)):
            problems.append(_("The default boot entry is not the one from before the change."))
        return problems

    # The undo

    def _parts(self, now):
        """
        {place: arguments} of what the change touched and what still exists
        of it, None for arguments that are not known
        """
        parts = {
            entry["id"]: now.entries[entry["id"]].args
            for entry in self.before["entries"]
            if entry["id"] in now.entries
        }
        if self.before["cmdline"] is not None or not self._is_leftover(now.cmdline):
            parts[_ETC_CMDLINE] = now.cmdline or []
        if self.before["grub"]:
            parts[_GRUB_ARGS] = now.grub
        return parts

    @staticmethod
    def _is_leftover(cmdline):
        """
        For an /etc/kernel/cmdline that did not exist before the change:
        True when there is nothing in it to keep. Without root=, as after a
        write to a full disk, the next kernel would not start.
        """
        return cmdline is None or not _setting(cmdline, "root")

    def _is_seed(self, cmdline):
        """The same for its content after the undo: True when nobody else changed it"""
        return self._is_leftover(cmdline) or sorted(cmdline) == sorted(self.before["seed"])

    def _later_entries(self, now):
        """The ids of the entries that came after the change and have what it added"""
        known = {entry["id"] for entry in self.before["entries"]}
        return [
            entry_id
            for entry_id, entry in now.entries.items()
            if entry_id not in known and set(self.add) & set(entry.args)
        ]

    def _is_undone(self, now):
        """True when the inverse call has nothing left to do"""
        stages = {self._stage(*part) for part in self._parts(now).items()}
        return stages <= {"before"} and not self._later_entries(now)

    def drift(self, env):
        if self.before is None:
            return []
        try:
            now = _BootState(env)
        except _READ_ERRORS as e:
            return [str(e)]
        found = [
            _(
                "The kernel parameters of %(place)s were changed after bluevm-host changed them. "
                "Now: %(now)s. Before the change: %(before)s."
            )
            % self._compared(place, args)
            for place, args in self._parts(now).items()
            if args is not None and self._stage(place, args) is None
        ]
        # The inverse call would damage what somebody wrote into the files
        problems = found or self._file_problems(env, now)
        if problems or self._is_undone(now) or not hostwrite.boot_read_only(env.hostfs):
            return problems
        text = _("/boot is mounted read-only, so the boot entries cannot be changed.")
        return [txn.Refusal("boot-read-only", text, hostwrite.read_only_advice())]

    def _file_problems(self, env, now):
        """
        The FileProblems of what the undo leaves there, as texts; none when
        it has nothing to call grubby for
        """
        if self._is_undone(now):
            return []
        problems = hostinspect.cmdline_problems(env.hostfs)
        if self.before["cmdline"] is None and self._is_leftover(now.cmdline):
            problems = [each for each in problems if each.code != "kernel-cmdline-format"]
        problems += _entry_problems(env.hostfs, now.entries.values())
        return [problem.message + " " + problem.advice for problem in problems]

    def _earlier(self):
        """{place: its arguments before the change}, for every place that was there"""
        earlier = {entry["id"]: entry["args"] for entry in self.before["entries"]}
        earlier[_ETC_CMDLINE] = self.before["cmdline"] or []
        earlier[_GRUB_ARGS] = self.before["grub"]
        return earlier

    def _lost(self, now):
        """
        Texts about the arguments with other keys that are gone. They count
        only right after a failed change: the rpm lock has kept the package
        managers away, so the change took them. Later anybody may have.
        """
        text = _(
            "%(place)s has lost kernel parameters that bluevm-host did not mean to change. Write "
            "them back: %(parameters)s"
        )
        earlier = self._earlier()
        problems = []
        for place, args in self._parts(now).items():
            if args is None:
                continue
            others = [arg for arg in earlier[place] if _key(arg) not in self.keys]
            lost = [arg for arg in others if arg not in args]
            if lost:
                names = {"place": printable(place), "parameters": printable(_command_line(lost))}
                problems.append(text % names)
        return problems

    def _compared(self, place, args):
        """What a message says about ``place``, whose arguments are ``args`` now"""
        now = " ".join(self._touched(args))
        before = " ".join(self.given_back)
        if place != _GRUB_ARGS and not _setting(args, "root"):
            # More than the arguments of the step is lost
            now, before = _command_line(args), _command_line(self._earlier()[place])
        return {
            "place": printable(place),
            "now": printable(now) or _("none"),
            "before": printable(before) or _("none"),
        }

    def preview_undo(self, env):
        done = _("Already undone: %(path)s")
        text = done % {"path": _("the kernel parameters of the boot entries")}
        lines = [self._line("ensure", self.kind, {"undo": "done"}, text)]
        if self.before is None:
            return lines
        now = _BootState(env)
        if not self._is_undone(now):
            params = {"add": self.given_back, "remove": self.add}
            text = _summary(self.add, self.given_back)
            lines = [self._line("update", self.kind, params, text)]
        for entry in self.before["entries"]:
            if entry["id"] not in now.entries:
                text = _("The boot entry %(entry)s is gone") % {"entry": printable(entry["id"])}
                lines.append(self._line("ensure", entry["id"], {"undo": "gone"}, text))
        if self.before["cmdline"] is not None:
            return lines
        names = {"path": _ETC_CMDLINE}
        if now.cmdline is None:
            line = ("ensure", _ETC_CMDLINE, {"undo": "done"}, done % names)
        elif self._is_seed(self._undone(now.cmdline)):
            text = _("Remove %(path)s (created by grubby during the change)") % names
            line = ("remove", _ETC_CMDLINE, {}, text)
        else:
            text = _("Keep %(path)s (changed since grubby created it)") % names
            line = ("ensure", _ETC_CMDLINE, {"undo": "keep"}, text)
        return lines + [self._line(*line)]

    def undo_notes(self, env):
        if self.before is None or self.before["cmdline"] is not None:
            return []
        cmdline = hostinspect.etc_cmdline(env.hostfs)
        if cmdline is not None and not self._is_seed(self._undone(cmdline)):
            return []
        booted = hostinspect.kernel_cmdline(env.hostfs)
        still = " ".join(arg for arg in self.add if arg in booted)
        if not still:
            return []
        text = _(
            "Restart before you install a new kernel: without %(path)s it takes its parameters "
            "from the running system, which still has %(parameters)s."
        )
        return [text % {"path": _ETC_CMDLINE, "parameters": still}]

    def undo(self, env, txdir):
        if self.before is None:
            return
        self._grubby_errors = []
        # A run that was cut short can have left this out after its last call
        env.writer.settle(_BLS_ENTRIES)
        now = _BootState(env)
        if not self._is_undone(now):
            self._grubby(env, "ALL", self.add, self.given_back)
        if self.before["cmdline"] is None:
            # Also grubby's inverse call creates a missing one
            self._remove_seeded(env, made=now.cmdline is None)
        for path in self._wrong_labels(env):
            env.labeler.restore(path)
        self._flush(env, now.entries)

    def _remedy(self):
        """What to do when grubby found a read-only or a full file system, as a list"""
        cause = hostwrite.room_error(" ".join(self._grubby_errors))
        if cause is None:
            return []
        txid = self.transaction.txid
        if cause == errno.EROFS:
            return [hostwrite.read_only_advice(txid)]
        text = _(
            "Free some space in /boot and /etc, then run 'sudo bluevm-host rollback %(txid)s' "
            "again."
        )
        return [text % {"txid": txid}]

    def _remove_seeded(self, env, made):
        """
        Remove the /etc/kernel/cmdline that grubby created, but not one that
        somebody changed since. ``made``: this undo created it.
        """
        state = env.writer.state(_ETC_CMDLINE)
        if not state.exists:
            return
        cmdline = hostinspect.etc_cmdline(env.hostfs)
        if state.ftype == "file" and (made or self._is_seed(cmdline)):
            env.writer.remove(_ETC_CMDLINE, expect=state)
            return
        text = _("%(path)s stays, because it was changed since grubby created it.")
        self.messages.append(text % {"path": _ETC_CMDLINE})

    def verify_undone(self, env):
        if self.before is None:
            return []
        now = _BootState(env)
        parts = self._parts(now)
        wrong = [place for place, args in parts.items() if self._stage(place, args) != "before"]
        wrong += self._later_entries(now)
        text = _("%(place)s does not have its earlier kernel parameters.")
        problems = self._problems(env, text, wrong) + (self._remedy() if wrong else [])
        # The form of a file can be why grubby did not change it, and the
        # command of manual_undo() must not run before it is repaired
        problems += self._file_problems(env, now)
        if self.transaction is not None and self.transaction.record["state"] == "restoring":
            problems += self._lost(now)
        if self.before["cmdline"] is None and now.cmdline is not None:
            if self._is_seed(now.cmdline):
                text = _("%(path)s, which grubby created during the change, is still there.")
                problems.append(text % {"path": _ETC_CMDLINE})
        return problems

    def manual_undo(self, env, txdir):
        if self.before is None:
            return []
        cmdline = hostinspect.etc_cmdline(env.hostfs)
        try:
            now = _BootState(env)
            undone, lists = self._is_undone(now), now.lists()
        except _READ_ERRORS as e:
            log.info("The boot entries are not known: %s", e)
            undone, lists = False, filter(None, self._earlier().values())
        commands = [] if undone else [_shown_command(self.add, self.given_back, lists)]
        paths = [_GRUB_DEFAULTS] if env.hostfs.exists(_GRUB_DEFAULTS) else []
        if self.before["cmdline"] is not None:
            paths.append(_ETC_CMDLINE)
            if not _setting(cmdline or [], "root"):
                line = shlex.quote(_command_line(self.before["cmdline"]))
                commands.append("printf '%%s\\n' %s | sudo tee %s" % (line, _ETC_CMDLINE))
        elif cmdline is not None and not self._is_seed(self._undone(cmdline)):
            paths.append(_ETC_CMDLINE)
        elif cmdline is not None or not undone:
            commands.append("sudo rm -f " + _ETC_CMDLINE)
        if commands and paths and env.labeler.enabled():
            commands.append("sudo restorecon " + " ".join(paths))
        return hostwrite.thaw_commands(env) + commands

    def state_lines(self, env):
        if self.before is None:
            return [_("Nothing was changed.")]
        none = _("none")
        lines = [
            _("Before the change: %s") % (" ".join(self.given_back) or none),
            _("After the change: %s") % (" ".join(self.add) or none),
        ]
        now = _BootState(env)
        for place, args in self._parts(now).items():
            found = _("not known") if args is None else " ".join(self._touched(args)) or none
            lines.append("%s: %s" % (place, found))
        # The commands that follow in the preview would damage these files
        return lines + self._file_problems(env, now)

    def history_lines(self):
        titles = (
            (_("Added: %s"), self.add),
            (_("Removed: %s"), self.remove),
            (_("Replaced: %s"), self.replaced),
        )
        return [title % " ".join(args) for title, args in titles if args]

    # The record

    def to_json(self):
        data = super().to_json()
        data.update(
            add=self.add,
            remove=self.remove,
            replaced=self.replaced,
            before=self.before,
            recovery=self.recovery,
        )
        return data

    @classmethod
    def from_json(cls, data):
        step = cls(data["add"], data["remove"], data["replaced"])
        step.load_status(data)
        step.recovery = data.get("recovery")
        step.before = data.get("before")
        if step.before is None:
            known = step.status not in ("snapshotted", "applying", "applied")
        else:
            known = step.is_complete()
        if not known or not step.keys:
            raise txn.RecordInvalid(_("a step does not say what was there before."))
        return step

    def is_complete(self):
        """True for a ``before`` that has all of its parts, and in the state before the change"""
        before = self.before
        entries = before["entries"]
        names = [entry[name] for entry in entries for name in ("id", "kernel")]
        seeded = before["cmdline"] is None
        lists = [entry["args"] for entry in entries]
        lists.append(before["seed"] if seeded else before["cmdline"])
        if before["grub"]:
            lists.append(before["grub"])
        return (
            bool(entries)
            and seeded == (before["seed"] is not None)
            and all(isinstance(name, str) for name in names)
            and isinstance(before["default"], (str, type(None)))
            and all(isinstance(args, list) and self.mismatch(args) is None for args in lists)
        )
