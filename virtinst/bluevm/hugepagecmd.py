# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The command "hugepages" of bluevm-host with its actions status, alloc and
free, and the setup checks "hugetlbfs" and "hugepages-capacity".

alloc and free change only the kernel's pools, which a restart resets, so
they are no transactions. Their record is the ledger of the libvirt hook in
/run/bluevm/hugepages, and the functions of qemuhook.py do the work.

libvirt holds the lock of a VM while the hook of that VM waits for the
ledger lock. So nothing here may call libvirt, ask or print while the ledger
lock is held (the hook-lock rule). Only _run_engine() runs code that takes
it. Everything else reads the ledgers without the lock, which is safe
because they are replaced by rename, and asks libvirt only after that.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 4.2 (checks 10 and 11) and
6.4, has the design.
"""

import contextlib
import functools
import logging
import logging.handlers
import sys

import libvirt

from ..logger import log
from . import hostcli
from . import hostrun
from . import qemuhook
from . import txn
from .hostcheck import STATUS_ERROR, STATUS_INFO, STATUS_OK, STATUS_WARNING, CheckResult
from .hostrun import printable
from .plan import HUGEPAGE_1G_KIB, HUGEPAGE_2M_KIB, PROFILE_BALANCED, PROFILE_DEFAULT
from .plan import PROFILE_VM_GIB

CHECK_HUGETLBFS = "hugetlbfs"
CHECK_CAPACITY = "hugepages-capacity"

# The operations of the plans; their digests cover the name
OPERATION_ALLOC = "hugepages-alloc"
OPERATION_FREE = "hugepages-free"
OPERATION_STALE = "hugepages-free-stale"

# --page-size -> KiB
PAGE_SIZES = {"2M": HUGEPAGE_2M_KIB, "1G": HUGEPAGE_1G_KIB}

_GIB_KIB = 1024 * 1024
# The states of a ledger whose operation is at work now or was interrupted
_UNFINISHED = ("allocating", "releasing")
# The codes of alloc_manual() when the kernel gave too few pages
_SHORTAGES = ("manual-alloc-failed", "manual-alloc-no-memory")
_FREE_COMMAND = "sudo bluevm-host hugepages free"
_STALE_COMMAND = _FREE_COMMAND + " --stale"


#########
# Texts #
#########

# The text of each code in qemuhook.MESSAGES, what is wrong and what to do in
# one; functions, because it is translated when it is shown. For _SHORTAGES the
# command does not use it: _shortage_lines() says more.
HOOK_CODE_TEXT = {
    "bad-xml": lambda: _("The domain XML from libvirt cannot be checked: %(error)s"),
    "unsupported-memory": lambda: _(
        "VM '%(name)s' uses %(feature)s, which blueVM does not support: a blueVM VM has a fixed "
        "memory size and one huge page size for all of it."
    ),
    "no-huge-pages": lambda: _(
        "VM '%(name)s' needs huge pages, but the kernel that runs now does not support them. Start "
        "a kernel with huge page support (CONFIG_HUGETLBFS), such as one of Fedora."
    ),
    "page-size-unsupported": lambda: _(
        "This host has no huge pages of %(size)s KiB; it has the sizes %(sizes)s (KiB)."
    ),
    "no-hugetlbfs-mount": lambda: _(
        "No hugetlbfs for huge pages of %(size)s KiB is mounted. Use the default page size, or "
        "mount one with the option pagesize=%(size)sK and then, when no VM is starting, restart "
        "virtqemud or the computer."
    ),
    "host-too-small": lambda: _(
        "VM '%(name)s' is too big for this computer: it needs %(need)s of memory and about "
        "%(overhead)s for QEMU, and the host must keep %(floor)s of its %(total)s. Lower the "
        "memory of the VM in its details (both values)."
    ),
    "low-memory": lambda: _(
        "VM '%(name)s' needs %(need)s of free memory to start; %(available)s are free. Close "
        "applications, or reserve the memory right after the computer started: run '%(command)s'."
    ),
    "lock-timeout": lambda: _(
        "Another huge page operation of blueVM did not finish within %(seconds)s s. Try again."
    ),
    "alloc-failed": lambda: _(
        "The free memory is too fragmented to start VM '%(name)s'. Close applications, or reserve "
        "the memory right after the computer started: run '%(command)s'."
    ),
    "alloc-no-memory": lambda: _(
        "The memory ran out while VM '%(name)s' was starting. Close applications, or reserve the "
        "memory right after the computer started: run '%(command)s'."
    ),
    "manual-alloc-failed": lambda: _(
        "Could only reserve %(got)s of %(wanted)s huge pages of %(size)s KiB after compaction and "
        "one retry; they were given back. The free memory is too fragmented. Close applications, "
        "or try again right after the computer started."
    ),
    "manual-alloc-no-memory": lambda: _(
        "Could only reserve %(got)s of %(wanted)s huge pages of %(size)s KiB after compaction and "
        "one retry; they were given back. The memory ran out. Close applications, or reserve fewer "
        "pages."
    ),
    "manual-exists": lambda: _(
        "%(pages)s huge pages of %(size)s KiB are already reserved by 'sudo bluevm-host hugepages "
        "alloc'. Give them back with 'sudo bluevm-host hugepages free' first."
    ),
    "vm-starting": lambda: _(
        "A VM that uses huge pages of %(size)s KiB is starting and may need the reserved pages. "
        "Try again when it runs."
    ),
    "pool-write-failed": lambda: _(
        "Cannot change the number of huge pages of %(size)s KiB: %(error)s. If SELinux denied it, "
        "'sudo ausearch -m avc -ts recent' shows the denial."
    ),
    "restore-incomplete": lambda: _(
        "%(left)s huge pages of %(size)s KiB could not be given back after a failed reservation "
        "(%(error)s). A restart of the computer frees them."
    ),
    "boot-vga": lambda: _(
        "PCI device %(bdf)s is the boot display of the host and must stay with the host. Make the "
        "integrated graphics the primary display in the firmware settings, and give the VM only an "
        "NVIDIA card."
    ),
    "gpu-in-use-by-host": lambda: _(
        "The graphics card is in use by the host: PCI device %(bdf)s is driven by the host driver "
        "%(driver)s (%(nodes)s). Run 'sudo bluevm-host check' to see what is missing, such as "
        "'sudo bluevm-host setup-vfio' or a restart."
    ),
    "gpu-in-use-other-maker": lambda: _(
        "The graphics card is in use by the host: PCI device %(bdf)s is driven by the host driver "
        "%(driver)s (%(nodes)s). Take it out of the VM: blueVM can prepare only NVIDIA cards, and "
        "the VM starts only with a card on vfio-pci."
    ),
    "host-storage": lambda: _(
        "%(source)s holds host storage (%(what)s) and must stay with the host. Use a disk image "
        "or a separate disk."
    ),
    "host-boot-share": lambda: _(
        "The writable share %(source)s lets the VM change what the host boots from. Share it "
        "read-only, or share another directory."
    ),
    "host-input": lambda: _(
        "%(source)s carries a keyboard of the host (%(what)s) and must stay with the host. Use a "
        "device or controller without a keyboard."
    ),
    "guard-unverified": lambda: _(
        "Cannot rule out that %(source)s takes storage or input from the host: %(reason)s. Take it "
        "out of the VM."
    ),
    "internal": lambda: _("Internal error: %(error)s"),
}


def hook_error_text(error):
    """The translated text of a qemuhook.HookError"""
    return HOOK_CODE_TEXT[error.code]() % error.fields


def _size_text(kib, up=False):
    """
    A size of memory or of a page. Rounded down, so that the text never shows
    more memory than there is, or ``up`` for memory that is needed; a number
    without a fraction of GiB is exact.
    """
    if kib < 1024:
        return "%d KiB" % kib
    if kib < _GIB_KIB:
        return "%d MiB" % (-(-kib // 1024) if up else kib // 1024)
    if kib % _GIB_KIB:
        return "%d.%d GiB" % divmod(-(-kib * 10 // _GIB_KIB) if up else kib * 10 // _GIB_KIB, 10)
    return "%d GiB" % (kib // _GIB_KIB)


def _pages_text(pages, page_kib):
    """ "12288 pages of 2 MiB" """
    return ngettext("%(pages)d page of %(size)s", "%(pages)d pages of %(size)s", pages) % {
        "pages": pages,
        "size": _size_text(page_kib),
    }


def _age_text(seconds):
    if seconds < 60:
        return _("%d s") % seconds
    if seconds < 3600:
        return _("%d min") % (seconds // 60)
    return _("%(hours)d h %(minutes)d min") % {
        "hours": seconds // 3600,
        "minutes": seconds % 3600 // 60,
    }


def _needs_root_text(what):
    return _("Needs root to check: %(what)s.") % {"what": what}


def _no_huge_pages_text():
    return _("The kernel that runs now does not support huge pages.")


def _no_huge_pages_advice():
    return _("Start a kernel with huge page support (CONFIG_HUGETLBFS), such as one of Fedora.")


def _restart_libvirt_text():
    """What else a new hugetlbfs mount needs; a reload of virtqemud is not enough"""
    return _(
        "libvirt looks for mounted hugetlbfs file systems only when it starts: when no VM is "
        "starting, run 'sudo systemctl restart virtqemud.service', or restart the computer."
    )


def _libvirt_error_text(error):
    return printable(str(error)) or type(error).__name__


####################
# What a VM needs  #
####################


class _Fit:
    """
    Is there memory for ``needed`` huge pages and for QEMU? The answer of
    qemuhook.capacity(), with the texts that the plan of "alloc" and the
    check "hugepages-capacity" show.
    """

    def __init__(self, meminfo, pool, needed, page_kib, overhead_kib, pending):
        numbers = qemuhook.capacity(meminfo, pool, needed, page_kib, overhead_kib, pending)
        self.shortfall = numbers["shortfall"]
        self.refusal = numbers["refusal"]
        self.below_recommended = numbers["below_recommended"]
        # What the size of the host allows at most, whatever is in use now
        host_kib = meminfo["MemTotal"] - qemuhook.HOST_MIN_KIB - overhead_kib
        self.most_gib = max(0, host_kib // _GIB_KIB)
        after = max(0, numbers["available_after_kib"])
        self._texts = {
            "need": _size_text(needed * page_kib, up=True),
            "more": _size_text(self.shortfall * page_kib, up=True),
            "pages": _pages_text(self.shortfall, page_kib),
            "overhead": _size_text(overhead_kib, up=True),
            "total": _size_text(meminfo["MemTotal"]),
            "left": _size_text(max(0, numbers["host_left_kib"])),
            "available": _size_text(meminfo["MemAvailable"]),
            "after": _size_text(after),
            "minimum": _size_text(qemuhook.HOST_MIN_KIB),
            "recommended": _size_text(qemuhook.HOST_RECOMMENDED_KIB),
            "floor": _size_text(qemuhook.MIN_AVAILABLE_AFTER_KIB),
        }

    def text(self, template):
        """``template`` with the numbers"""
        return template % self._texts

    def refusal_text(self):
        """Why the hook refuses"""
        if self.refusal == "host-too-small":
            return self.text(
                _(
                    "%(need)s of huge pages plus about %(overhead)s for QEMU are needed; the host "
                    "has %(total)s of memory and must keep %(minimum)s."
                )
            )
        return self.text(
            _(
                "%(more)s of free memory for %(pages)s plus about %(overhead)s for QEMU are "
                "needed; the host has %(available)s available and must keep %(floor)s."
            )
        )

    def recommended_text(self):
        """The warning below the recommended reserve of the host"""
        return self.text(
            _(
                "the host would keep only %(left)s of its %(total)s of memory; at least "
                "%(recommended)s are recommended for the desktop, QEMU and Looking Glass."
            )
        )


def _size_refusal(io, page_kib):
    """The Refusal when the hook takes no huge pages of ``page_kib`` on this host, or None"""
    default, sizes = io.default_page_kib(), io.page_sizes()
    if page_kib is None or not sizes:
        return txn.Refusal("no-huge-pages", _no_huge_pages_text(), _no_huge_pages_advice())
    if page_kib not in sizes:
        fields = {"size": page_kib, "sizes": ", ".join(str(size) for size in sizes)}
        text = HOOK_CODE_TEXT["page-size-unsupported"]() % fields
        return txn.Refusal("page-size-unsupported", text)
    if page_kib != default and not io.hugetlbfs_mounted(page_kib):
        message = _("No hugetlbfs for huge pages of %s is mounted.") % _size_text(page_kib)
        advice = _("Use the default page size, or mount a hugetlbfs with the option pagesize=%dK.")
        advice = "%s %s" % (advice % page_kib, _restart_libvirt_text())
        return txn.Refusal("no-hugetlbfs-mount", message, advice)
    return None


################
# The ledgers  #
################


def _ledger_path(key):
    return "%s/%s.json" % (qemuhook.LEDGER_DIR, key)


def _valid_entries(files):
    return [item.entry for item in files if item.status == "valid"]


def _asked(entry):
    """
    The pages that "alloc" was to reserve. Its ledger ``entry`` counts more
    after surplus pages, which a VM still had, turned persistent first.
    """
    return min(entry["needed"], entry["added"])


def _starting(env, files):
    """
    The ledger entries of VMs that start right now. They count on the free
    pages that their "prepare" saw, whoever added those. An "allocating" one
    is not among them: whoever gets the lock either waited for that
    operation or finishes it, because it was interrupted.
    """
    entries = _valid_entries(files)
    return [e for e in entries if e["state"] == "starting" and env.ledger.is_starting(e)]


def _owner_text(entry, names):
    """Whose pages a ledger entry counts; ``names`` are VM names by UUID"""
    if entry["kind"] == "manual":
        return "'bluevm-host hugepages alloc'"
    name = names.get(entry["uuid"])
    if name is None:
        return _("VM %s") % entry["uuid"]
    return _("VM '%(name)s' (%(uuid)s)") % {"name": printable(name), "uuid": entry["uuid"]}


def _invalid_text(item):
    """What blueVM does with a ledger file that it does not understand: nothing"""
    fields = {"path": printable(_ledger_path(item.key)), "reason": printable(item.reason)}
    if item.status == "foreign":
        text = _("%(path)s is foreign, made by a newer blueVM (%(reason)s): ignored, not removed")
    else:
        text = _("%(path)s is corrupt (%(reason)s): ignored, not removed")
    return text % fields


def _restart_clears_text():
    return _("A restart of the computer clears the huge pages and their ledgers together.")


def _unfinished_text():
    return _(
        "'allocating' and 'releasing' mean that the operation is in progress right now or was "
        "interrupted; the next huge page operation finishes an interrupted one."
    )


def _ask_libvirt(env, question):
    """
    question(conn) with a connection to qemu:///system. Raises whatever
    libvirt raises, or LibvirtTimeout; the caller then asks nothing more.
    ``question`` returns plain values, because the connection ends here.
    """
    deadline = hostrun.LIBVIRT_DEADLINE_SECONDS
    conn = env.call_with_deadline(env.connect, deadline)
    return env.call_with_deadline(lambda: question(conn), deadline)


def _vm_names(conn):
    """{UUID: name} of every VM"""
    return {dom.UUIDString(): dom.name() for dom in conn.listAllDomains(0)}


def _running_uuids(conn):
    active = conn.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE)
    return {dom.UUIDString() for dom in active}


##############
# The engine #
##############


class _EngineLog:
    """The log of the qemuhook functions; they write to it after they let the lock go"""

    @staticmethod
    def info(text):
        log.info("%s", text)

    @staticmethod
    def error(text):
        # Never the reason why the command fails, which comes as a HookError
        log.warning("%s", text)


@contextlib.contextmanager
def _stderr_waits(env):
    """
    Log records for stderr are kept until the end. The signal guard logs a
    signal when it arrives, and a terminal or pipe that takes no output just
    then would keep the ledger lock held, and every VM that starts waiting.
    """
    handlers = log.handlers[:]
    for index, handler in enumerate(handlers):
        if getattr(handler, "stream", None) is env.stderr:
            kept = logging.handlers.MemoryHandler(sys.maxsize, sys.maxsize, handler)
            kept.setLevel(handler.level)
            log.handlers[index] = kept
    try:
        yield
    finally:
        waiting = [handler for handler in log.handlers if handler not in handlers]
        log.handlers[:] = handlers
        for handler in waiting:
            handler.close()


def _run_engine(env, function, *args):
    """
    Run a function of qemuhook that takes the ledger lock, or one that calls
    it. Signals only set env.cancel meanwhile, which ends the wait for the
    lock with Cancelled. Under the lock the work goes on to its end: the pool
    and the ledger always end consistent.
    """
    # Before the guard: a signal it catches must not be lost
    env.cancel = None
    with _stderr_waits(env), env.signal_guard():
        return function(env.pool_io, env.ledger, *args, check_cancel=env.check_cancel)


def _too_late_lines(env):
    """What to say when a signal came under the lock and the work went on to its end"""
    if not env.cancel:
        return []
    return [_("%s came too late to stop this.") % hostrun.signal_name(env.cancel)]


class _Ended(Exception):
    """The run is over before anything changed, with the TxResult ``result``"""

    def __init__(self, result):
        super().__init__(result)
        self.result = result


def _ended(plan, fresh, shown):
    """
    The TxResult when ``fresh``, made after the user confirmed ``plan``, is
    not to be applied, or None; ``shown`` is that of txn.plan_changed_text()
    """
    if not fresh.refusals and fresh.satisfied:
        return txn.TxResult(None, None, hostcli.EXIT_OK, [_("Nothing to do.")])
    if fresh.digest() != plan.digest():
        message = txn.plan_changed_text(fresh, shown)
        return txn.TxResult(None, None, hostcli.EXIT_PLAN_CHANGED, [message], plan=fresh)
    if fresh.refusals:
        return txn.TxResult(None, None, hostcli.EXIT_REFUSED, plan=fresh)
    return None


def _failed(plan, error, messages=(), rest=None):
    """
    The TxResult for a HookError of the engine, after what ``messages`` say
    was done. When that returned some pages, ``rest`` is the command that
    returns the others. An "internal" error before that is raised again:
    main() reports it.
    """
    text = hook_error_text(error)
    if rest is not None:
        return _half_done(messages, text, rest)
    messages = list(messages) + [text]
    if error.code in ("manual-exists", "vm-starting"):
        # It was not so yet when the plan was made
        refused = txn.Plan(plan.operation, plan.changes, refusals=[txn.Refusal(error.code, text)])
        return txn.TxResult(None, None, hostcli.EXIT_REFUSED, messages[:-1], plan=refused)
    if error.code == "lock-timeout":
        return txn.TxResult(None, None, hostcli.EXIT_BUSY, messages)
    if error.code in _SHORTAGES + ("pool-write-failed",):
        code = hostcli.EXIT_FAILED_RESTORED
        return txn.TxResult("failed-restored", None, code, messages)
    if error.code == "restore-incomplete":
        code = hostcli.EXIT_RESTORE_INCOMPLETE
        return txn.TxResult("restore-failed", None, code, messages, [_FREE_COMMAND])
    raise error


def _half_done(messages, text, rest):
    """
    The TxResult of a run that returned what ``messages`` say and then ended
    for the reason ``text``. No other exit status is true then, whatever the
    reason is: they say that nothing changed or that everything is back.
    """
    messages = list(messages) + [text, _("Finish with these commands:")]
    code = hostcli.EXIT_RESTORE_INCOMPLETE
    return txn.TxResult("restore-failed", None, code, messages, [rest])


def _cancelled(error, messages=(), rest=None):
    """The TxResult when a signal ended the wait for the lock; see _failed()"""
    if rest is not None:
        text = _("Cancelled by %(signal)s before the other pages were returned.")
        return _half_done(messages, text % {"signal": error}, rest)
    message = _("Cancelled by %(signal)s; nothing was changed.") % {"signal": error}
    return txn.TxResult(None, None, hostcli.EXIT_FAILED_RESTORED, [message])


def _returned_text(pages, page_kib):
    return _("Returned %s.") % _pages_text(pages, page_kib)


def _in_use_lines(env, page_kib, returned, others=0):
    """
    What to say when a VM still has some of the ``returned`` pages: these are
    among the surplus pages now, with ``others`` that were there before
    """
    count = min(returned, env.pool_io.read_pool(page_kib).surplus - others)
    if count <= 0:
        return []
    text = ngettext(
        "%(count)d of the returned pages of %(size)s is still in use; the kernel frees it when "
        "its VM stops.",
        "%(count)d of the returned pages of %(size)s are still in use; the kernel frees them when "
        "their VM stops.",
        count,
    )
    return [text % {"count": count, "size": _size_text(page_kib)}]


###############
# The command #
###############


def hugepages_operation():
    """The Operation of "hugepages" (section 6.4)"""
    return hostcli.Operation(
        "hugepages",
        _("Show, reserve or return the huge pages of this host"),
        run=run_hugepages,
        add_arguments=_hugepages_arguments,
        examples=(
            ("status",),
            ("alloc", "--profile", "default"),
            ("alloc", "--gib", "8", "--page-size", "1G"),
            ("free",),
            ("free", "--stale"),
        ),
    )


def _hugepages_arguments(parser):
    actions = parser.add_subparsers(dest="action", metavar="ACTION", required=True)

    def add_action(name, text):
        action = actions.add_parser(name, allow_abbrev=False, help=text, description=text)
        action.add_argument("--json", action="store_true", help=_("Print one JSON object"))
        return action

    add_action("status", _("Show the huge pages, and as root who added them"))
    alloc = add_action("alloc", _("Reserve huge pages for a VM until a restart"))
    size = alloc.add_mutually_exclusive_group(required=True)
    size.add_argument(
        "--profile",
        choices=(PROFILE_DEFAULT, PROFILE_BALANCED),
        help=_("Reserve what a VM with this profile needs"),
    )
    size.add_argument(
        "--gib", type=hostcli.gib_arg, metavar="N", help=_("Reserve N GiB of huge pages")
    )
    alloc.add_argument(
        "--page-size",
        choices=tuple(PAGE_SIZES),
        help=_("Size of the pages instead of the default size of the kernel"),
    )
    free = add_action("free", _("Return the huge pages that 'alloc' reserved"))
    free.add_argument(
        "--stale",
        action="store_true",
        help=_("Return the pages of VMs that do not run any more instead"),
    )
    # The actions differ, so "hugepages" is no plan() operation and adds the
    # common options of a changing command itself
    for action in (alloc, free):
        action.add_argument(
            "--dry-run", action="store_true", help=_("Show the changes without making them")
        )
        action.add_argument(
            "-y", "--yes", action="store_true", help=_("Do not ask before changing the host")
        )
        action.add_argument(
            "--expect-plan",
            type=hostcli.digest_arg,
            metavar="DIGEST",
            help=_("Change the host only if the plan still has this digest"),
        )


def run_hugepages(env, args, out):
    """bluevm-host hugepages: "status" only reads, the rest is hostcli.run_operation()"""
    if args.action == "status":
        return _run_status(env, args, out)
    argv = ["hugepages", args.action]
    if args.action == "alloc":
        view, plan, apply = _AllocView, _plan_alloc, _apply_alloc
        argv += ["--profile", args.profile] if args.profile else ["--gib", str(args.gib)]
        argv += ["--page-size", args.page_size] if args.page_size else []
    elif args.stale:
        view, plan, apply = _StaleView, _plan_stale, _apply_stale
        argv.append("--stale")
    else:
        view, plan, apply = _FreeView, _plan_free, _apply_free
    apply = functools.partial(apply, shown=not (args.json or args.expect_plan))
    op = hostcli.Operation("hugepages", "", inspect=view, plan=plan, apply=apply)
    return hostcli.run_operation(env, args, op, out, argv)


##########
# status #
##########


def _run_status(env, args, out):
    """bluevm-host hugepages status: read-only; the ledgers only as root"""
    io = env.pool_io
    meminfo, default = io.meminfo(), io.default_page_kib()
    pools = qemuhook.read_pools(io)
    mounts = [(path, size or default) for path, size in qemuhook.hugetlbfs_mounts(io)]
    files, names, notes = None, {}, []
    if env.privileged:
        files, now = env.ledger.files(), env.boottime()
        if any(entry["kind"] == "vm" for entry in _valid_entries(files)):
            try:
                names = _ask_libvirt(env, _vm_names)
            except Exception as e:
                log.debug("libvirt does not tell the VM names", exc_info=True)
                error = _libvirt_error_text(e)
                notes.append(_("libvirt does not tell the names of the VMs: %s") % error)
        states = {entry["state"] for entry in _valid_entries(files)}
        if states.intersection(_UNFINISHED):
            notes.append(_unfinished_text())
        if "running" in states:
            notes.append(
                _(
                    "'running' is what the hook recorded at the start. If the VM does not run any "
                    "more, 'sudo bluevm-host hugepages free --stale' returns its pages."
                )
            )
    else:
        notes.append(_needs_root_text(_("which pages blueVM added")))

    if args.json:
        obj = hostcli.json_base(env, "hugepages", args)
        obj.update(
            memory={"total_kib": meminfo["MemTotal"], "available_kib": meminfo["MemAvailable"]},
            default_page_kib=default,
            pools=[_pool_json(size, pool) for size, pool in sorted(pools.items())],
            mounts=[{"path": path, "page_kib": size} for path, size in mounts],
            ledgers=None if files is None else [_ledger_json(item, names, now) for item in files],
            notes=notes,
            complete_view=env.privileged,
            exit=hostcli.EXIT_OK,
        )
        out.emit(obj)
        return hostcli.EXIT_OK
    lines = [
        _("Memory: %(total)s, %(available)s available")
        % {
            "total": _size_text(meminfo["MemTotal"]),
            "available": _size_text(meminfo["MemAvailable"]),
        },
        "",
    ]
    lines += _pool_lines(pools, default) + [""] + _mount_lines(mounts)
    if files is not None:
        lines += [""] + _ledger_lines(files, names, now)
    if notes:
        lines += [""] + notes
    for line in lines:
        out.line(line)
    return hostcli.EXIT_OK


def _pool_json(page_kib, pool):
    numbers = {name: getattr(pool, name) for name in pool.__slots__}
    return dict(numbers, page_kib=page_kib, persistent=pool.persistent)


def _ledger_json(item, names, now):
    if item.status != "valid":
        return {"key": item.key, "status": item.status, "reason": item.reason}
    entry = item.entry
    fields = {name: entry[name] for name in ("kind", "page_kib", "needed", "added", "state")}
    uuid = entry.get("uuid")
    age = _age(entry, now)
    return dict(
        fields, key=item.key, status="valid", uuid=uuid, name=names.get(uuid), age_seconds=age
    )


def _age(entry, now):
    """The seconds since the pages were asked for"""
    return int(now - entry["created"])


def _table(rows):
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "  ".join(text.ljust(width) for text, width in zip(row, widths)).rstrip() for row in rows
    ]


def _pool_lines(pools, default):
    if not pools:
        return [_no_huge_pages_text()]
    titles = (
        _("PAGE SIZE"),
        _("PAGES"),
        _("FREE"),
        _("RESERVED"),
        _("SURPLUS"),
        _("PERSISTENT"),
        _("OVERCOMMIT"),
    )
    rows = [titles]
    for page_kib, pool in sorted(pools.items()):
        size = _size_text(page_kib)
        if page_kib == default:
            size = _("%s (default)") % size
        numbers = (pool.nr, pool.free, pool.resv, pool.surplus, pool.persistent, pool.overcommit)
        rows.append((size,) + tuple(str(number) for number in numbers))
    return _table(rows)


def _mount_text(mount):
    path, size = mount
    fields = {"path": printable(path), "size": _("default size")}
    if size is not None:
        fields["size"] = _size_text(size)
    return _("%(path)s (%(size)s)") % fields


def _mount_lines(mounts):
    if not mounts:
        return [_("No hugetlbfs is mounted.")]
    return [_("hugetlbfs: %s") % ", ".join(_mount_text(mount) for mount in mounts)]


def _ledger_lines(files, names, now):
    """The table of "status" with the ledgers, for root"""
    entries = _valid_entries(files)
    rows = [(_("ADDED BY"), _("PAGE SIZE"), _("NEEDED"), _("ADDED"), _("STATE"), _("AGE"))]
    for entry in entries:
        rows.append(
            (
                _owner_text(entry, names),
                _size_text(entry["page_kib"]),
                str(entry["needed"]),
                str(entry["added"]),
                entry["state"],
                _age_text(_age(entry, now)),
            )
        )
    lines = _table(rows) if entries else [_("blueVM has added no huge pages.")]
    return lines + [_invalid_text(item) for item in files if item.status != "valid"]


#########
# alloc #
#########


class _AllocView:
    """
    What "alloc" has to know of the host. ``pool`` is None without such
    pages. Only root sees ``manual``, the LedgerFile of an earlier "alloc",
    and ``pending``, the free pages that VMs wait for that start right now.
    """

    def __init__(self, env, args):
        io, ledger = env.pool_io, env.ledger
        self.page_kib = PAGE_SIZES[args.page_size] if args.page_size else io.default_page_kib()
        refusals = (txn.container_refusal(env), _size_refusal(io, self.page_kib))
        self.refusals = [refusal for refusal in refusals if refusal is not None]
        self.privileged = env.privileged
        self.meminfo = io.meminfo()
        self.pool = self.manual = None
        self.pending = 0
        if self.page_kib not in io.page_sizes():
            return
        self.pool = io.read_pool(self.page_kib)
        self.mounted = io.hugetlbfs_mounted(self.page_kib)
        if env.privileged:
            self.manual = ledger.read(qemuhook.manual_key(self.page_kib))
            # What such a VM has taken already is no free page any more
            self.pending = min(ledger.pending_need(self.page_kib), self.pool.available)


def _plan_alloc(view, args):
    """
    The Plan of "alloc". Its digest covers the pages that were asked for;
    ``steps`` has the page size and the pages that the pool lacks for them.
    """
    plan = txn.Plan(OPERATION_ALLOC, refusals=view.refusals, complete_view=view.privileged)
    if view.pool is None:
        return plan
    gib = args.gib or PROFILE_VM_GIB[args.profile]
    needed = qemuhook.pages_needed(gib * _GIB_KIB, view.page_kib)
    overhead = qemuhook.QEMU_OVERHEAD_KIB
    fit = _Fit(view.meminfo, view.pool, needed, view.page_kib, overhead, view.pending)
    summary = _(
        "Reserve %(pages)s (%(gib)d GiB) now; the host keeps about %(left)s available (minimum "
        "%(floor)s)"
    ) % {
        "pages": _pages_text(needed, view.page_kib),
        "gib": gib,
        "left": fit.text("%(after)s"),
        "floor": fit.text("%(floor)s"),
    }
    key = qemuhook.manual_key(view.page_kib)
    params = {"page_kib": view.page_kib, "pages": needed}
    plan.changes.append(
        txn.Change("hugepages:" + key, "hugepages", "reserve", key, params, summary)
    )
    plan.steps.append((view.page_kib, fit.shortfall))
    plan.satisfied = not fit.shortfall
    if view.manual is not None:
        plan.refusals.append(_manual_refusal(view.manual))
    if fit.refusal is not None:
        plan.refusals.append(_memory_refusal(fit))
    if fit.below_recommended:
        plan.warnings.append(fit.recommended_text())
    if not view.mounted:
        plan.warnings.append(
            _("No hugetlbfs is mounted for them, so libvirt cannot give them to a VM: see %s.")
            % "'bluevm-host check'"
        )
    if fit.shortfall < needed:
        free = _pages_text(needed - fit.shortfall, view.page_kib)
        plan.notes.append(_("The pool has %s for this already.") % free)
    if not view.privileged:
        plan.notes.append(_needs_root_text(_("whether pages are reserved already")))
    if fit.shortfall:
        plan.notes.append(_("Undo: '%s', or a restart of the computer.") % _FREE_COMMAND)
    return plan


def _manual_refusal(item):
    """The Refusal for the ledger of an earlier "alloc" """
    if item.status == "valid":
        text = HOOK_CODE_TEXT["manual-exists"]()
        fields = {"pages": _asked(item.entry), "size": item.entry["page_kib"]}
        return txn.Refusal("manual-exists", text % fields)
    return txn.Refusal("ledger-invalid", _invalid_text(item), _restart_clears_text())


def _memory_refusal(fit):
    if fit.refusal == "host-too-small":
        if fit.most_gib >= PROFILE_VM_GIB["balanced"]:
            advice = _("Reserve less, for example with --profile balanced.")
        elif fit.most_gib:
            advice = _("Reserve at most %d GiB on this computer.") % fit.most_gib
        else:
            advice = _("This computer has too little memory to reserve huge pages for a VM.")
    else:
        advice = _(
            "Close applications, reserve less, or run the command right after a restart of the "
            "computer."
        )
    return txn.Refusal(fit.refusal, fit.refusal_text(), advice)


def _make_run_dir(env):
    """
    /run/bluevm, when the tmpfiles entry did not make it at boot. The engine
    would do it too, but without the SELinux label of the policy.
    """
    if env.writer.make_dir(qemuhook.RUN_DIR, 0o755) and env.labeler.enabled():
        env.labeler.restore(qemuhook.RUN_DIR)


def _apply_alloc(env, _op, _argv, plan, replan, shown):
    _make_run_dir(env)
    page_kib, pages = plan.steps[0]

    def recount():
        # Under the ledger lock: only files are read here
        nonlocal pages
        env.check_cancel()
        fresh = replan()
        ended = _ended(plan, fresh, shown)
        if ended is not None:
            raise _Ended(ended)
        pages = fresh.steps[0][1]
        return pages

    try:
        _run_engine(env, qemuhook.alloc_manual, page_kib, pages, _EngineLog, recount)
    except _Ended as e:
        return e.result
    except hostrun.Cancelled as e:
        message = _("Cancelled by %(signal)s before anything was reserved.") % {"signal": e}
        return txn.TxResult(None, None, hostcli.EXIT_FAILED_RESTORED, [message])
    except qemuhook.HookError as e:
        result = _failed(plan, e)
        if e.code in _SHORTAGES:
            result.messages = _shortage_lines(env, e)
        return result
    messages = [
        _("Reserved %(pages)s. '%(command)s' or a restart of the computer returns them.")
        % {"pages": _pages_text(pages, page_kib), "command": _FREE_COMMAND}
    ]
    # A signal cuts one write short, but the second one can get the rest
    return txn.TxResult("applied", None, hostcli.EXIT_OK, messages + _too_late_lines(env))


def _shortage_lines(env, error):
    """Why the kernel gave fewer pages than ``error`` wanted; they are back in the free memory"""
    if env.cancel:
        # The kernel stops adding pages when a signal is there
        signal = hostrun.signal_name(env.cancel)
        text = _("Cancelled by %(signal)s; the previous state was restored.")
        return [text % {"signal": signal}]
    wanted, page_kib = error.fields["wanted"], error.fields["size"]
    available = env.pool_io.meminfo()["MemAvailable"]
    if error.code == "manual-alloc-no-memory" or available < wanted * page_kib:
        reason = _(
            "The memory ran out: %s are available now. Close applications or reserve less."
        ) % _size_text(available)
    else:
        reason = _(
            "The free memory is too fragmented: close applications, or try again right after a "
            "restart of the computer."
        )
    text = _("Could only reserve %(got)s of %(wanted)s; they were given back.")
    fields = {"got": error.fields["got"], "wanted": _pages_text(wanted, page_kib)}
    return [text % fields, reason]


########
# free #
########


class _FreeView:
    """
    What "free" has to know: ``files``, the LedgerFiles, or None without
    root, and ``starting``, the entries of VMs that start right now
    """

    def __init__(self, env, _args):
        self.container = txn.container_refusal(env)
        self.files = env.ledger.files() if env.privileged else None
        self.starting = _starting(env, self.files or ())


def _release_plan(operation, target, summary, view):
    """
    The Plan with the one change that a run without root can see as well.
    What it means now, only root can tell: that goes into its details.
    """
    change = txn.Change("hugepages:" + target, "hugepages", "release", target, summary=summary)
    refusals = [] if view.container is None else [view.container]
    plan = txn.Plan(operation, [change], refusals=refusals, complete_view=view.files is not None)
    if view.files is None:
        plan.notes.append(_needs_root_text(_("which pages that is now")))
    return plan, change.details


def _plan_free(view, _args):
    """The Plan of "free"; ``steps`` has the ledger entry of each reservation"""
    summary = _("Return the huge pages that 'bluevm-host hugepages alloc' reserved")
    plan, details = _release_plan(OPERATION_FREE, "manual", summary, view)
    for item in view.files or ():
        if not item.key.startswith("manual-"):
            continue
        if item.status != "valid":
            plan.notes += [_invalid_text(item), _restart_clears_text()]
            continue
        entry = item.entry
        size = entry["page_kib"]
        plan.steps.append(entry)
        text = _("Return %s reserved by 'bluevm-host hugepages alloc'")
        if entry["state"] in _UNFINISHED:
            text = _("Return what is there of %s: the operation is in progress or was interrupted")
        details.append(text % _pages_text(_asked(entry), size))
        if size in {other["page_kib"] for other in view.starting}:
            text = HOOK_CODE_TEXT["vm-starting"]() % {"size": size}
            plan.refusals.append(txn.Refusal("vm-starting", text))
    if view.files is not None and not plan.steps:
        plan.satisfied = True
        if not plan.notes:
            plan.notes.append(_("'bluevm-host hugepages alloc' has reserved no pages."))
    return plan


def _apply_free(env, _op, _argv, plan, replan, shown):
    fresh = replan()
    ended = _ended(plan, fresh, shown)
    if ended is not None:
        return ended
    messages = []

    def free(io, ledger, check_cancel):
        for entry in fresh.steps:
            page_kib = entry["page_kib"]
            done = qemuhook.free_manual(io, ledger, page_kib, _EngineLog, check_cancel)
            returned = min(done["freed"], _asked(entry))
            messages.append(_returned_text(returned, page_kib))
            messages.extend(_in_use_lines(env, page_kib, returned, done["freed"] - returned))
            # What an unfinished operation added is only known to be no more
            if entry["state"] == "allocated" and returned < _asked(entry):
                messages.append(_("The other reserved pages were not in the pool any more."))

    try:
        # One guard for all sizes: a signal under one lock ends the wait for the next
        _run_engine(env, free)
    except hostrun.Cancelled as e:
        return _cancelled(e, messages, _FREE_COMMAND if messages else None)
    except qemuhook.HookError as e:
        return _failed(fresh, e, messages, _FREE_COMMAND if messages else None)
    return txn.TxResult("applied", None, hostcli.EXIT_OK, messages + _too_late_lines(env))


################
# free --stale #
################


class _StaleView:
    """
    What "free --stale" has to know. The ledger ``files`` are read first and
    ``now`` is taken next: a VM that starts after libvirt was asked for the
    ``running`` ones has a ledger that changed since, or a younger one.
    ``starting`` are the entries of VMs that start right now, and ``error``
    is the exception when libvirt did not answer.
    """

    def __init__(self, env, _args):
        self.container = txn.container_refusal(env)
        self.files = self.error = None
        self.running, self.names, self.starting = set(), {}, []
        if not env.privileged:
            return
        self.files = env.ledger.files()
        self.now = env.boottime()
        self.starting = _starting(env, self.files)
        if not any(entry["kind"] == "vm" for entry in _valid_entries(self.files)):
            return
        try:
            self.running, self.names = _ask_libvirt(
                env, lambda conn: (_running_uuids(conn), _vm_names(conn))
            )
        except Exception as e:
            log.debug("libvirt does not tell which VMs run", exc_info=True)
            self.error = e


def _needed_text():
    """Why the pages of a VM that does not run stay for now"""
    return _(
        "left alone, because a VM that is starting may need these pages; run the command again "
        "when it runs."
    )


def _plan_stale(view, _args):
    """The Plan of "free --stale"; ``steps`` has the entries to release or finish, with a name"""
    summary = _("Return the huge pages of VMs that do not run any more")
    plan, details = _release_plan(OPERATION_STALE, "stale", summary, view)
    if view.error is not None:
        message = _("libvirt does not tell which VMs run: %s") % _libvirt_error_text(view.error)
        advice = _("Start libvirt, for example with 'sudo systemctl start virtqemud.socket'.")
        if isinstance(view.error, hostrun.LibvirtTimeout):
            # It runs: its lists wait while the start of a VM waits for the hook
            advice = _("libvirt is busy; a VM may be starting. Try again later.")
        plan.refusals.append(txn.Refusal("libvirt-unreachable", message, advice))
        return plan
    for item in view.files or ():
        if item.status != "valid":
            plan.notes.append(_invalid_text(item))
            continue
        entry = item.entry
        owner = _owner_text(entry, view.names)
        pages = _pages_text(entry["added"], entry["page_kib"])
        fields = {"owner": owner, "pages": pages, "state": entry["state"]}
        if entry["state"] in _UNFINISHED:
            # Whoever it belongs to: under the lock its operation is over
            text = _("%(owner)s: finish the operation '%(state)s' if it was interrupted")
        elif entry["kind"] != "vm" or entry["uuid"] in view.running:
            continue
        elif entry in view.starting or entry["created"] >= view.now:
            plan.notes.append(_("%s may still be starting and keeps its huge pages.") % owner)
            continue
        elif entry["page_kib"] in {other["page_kib"] for other in view.starting}:
            plan.notes.append("%s: %s" % (owner, _needed_text()))
            continue
        else:
            text = _("%(owner)s does not run: return %(pages)s")
        details.append(text % fields)
        plan.steps.append((entry, owner))
    if view.files is not None and not plan.steps:
        plan.satisfied = True
    return plan


def _apply_stale(env, _op, _argv, plan, replan, shown):
    # This asks libvirt again, so it has to come before the ledger lock
    fresh = replan()
    ended = _ended(plan, fresh, shown)
    if ended is not None:
        return ended
    entries = [entry for entry, _owner in fresh.steps]
    try:
        results = _run_engine(env, qemuhook.release_stale, entries, _EngineLog)
    except hostrun.Cancelled as e:
        return _cancelled(e)
    except qemuhook.HookError as e:
        messages = _stale_lines(env, fresh.steps, e.results)
        released = any(result["kept"] is None for result in e.results)
        return _failed(fresh, e, messages, _STALE_COMMAND if released else None)
    messages = _stale_lines(env, fresh.steps, results)
    return txn.TxResult("applied", None, hostcli.EXIT_OK, messages + _too_late_lines(env))


def _stale_lines(env, steps, results):
    """What became of the ledgers in ``steps`` that release_stale() has ``results`` for"""
    results = {result["key"]: result for result in results}
    lines, returned = [], {entry["page_kib"]: 0 for entry, _owner in steps}
    for entry, owner in steps:
        done = results.get(qemuhook.entry_key(entry))
        if done is None:
            continue
        if done["kept"] == "starting":
            text = _needed_text()
        elif done["kept"] is not None:
            # Another operation was faster, for example the start of this VM
            text = _("left alone, its ledger changed meanwhile.")
        else:
            text = _returned_text(done["freed"], entry["page_kib"])
            returned[entry["page_kib"]] += done["freed"]
        lines.append("%s: %s" % (owner, text))
    for page_kib, pages in sorted(returned.items()):
        lines += _in_use_lines(env, page_kib, pages)
    return lines


################
# Setup checks #
################


def check_hugetlbfs(env, _conn):
    """
    The setup check "hugetlbfs" (section 4.2, check 10): without a mounted
    hugetlbfs libvirt cannot start a VM with huge pages
    """
    io = env.pool_io
    default = io.default_page_kib()
    title = _("hugetlbfs")
    if default is None:
        advice = _no_huge_pages_advice()
        return [CheckResult(CHECK_HUGETLBFS, STATUS_ERROR, title, _no_huge_pages_text(), advice)]
    mounts = [(path, size or default) for path, size in qemuhook.hugetlbfs_mounts(io)]
    detail = "\n".join(_mount_lines(mounts))
    if io.hugetlbfs_mounted(default):
        return [CheckResult(CHECK_HUGETLBFS, STATUS_OK, title, detail)]
    problem = _("libvirt cannot start a VM with huge pages of %s.") % _size_text(default)
    # The unit has no [Install] section, so "systemctl enable" does nothing:
    # it starts at every boot unless somebody masked it
    advice = _(
        "Mount it with 'sudo systemctl unmask dev-hugepages.mount' and 'sudo systemctl start "
        "dev-hugepages.mount'."
    )
    advice = "%s %s" % (advice, _restart_libvirt_text())
    return [CheckResult(CHECK_HUGETLBFS, STATUS_ERROR, title, detail + "\n" + problem, advice)]


def _bluevm_vms(conn):
    """
    (UUIDs of the VMs that run, {UUID: name} of every VM, [(UUID, name, runs,
    XML)] of those with blueVM's metadata, by name); the XML is that of the
    next start
    """
    running, names, found = _running_uuids(conn), {}, []
    for dom in sorted(conn.listAllDomains(0), key=lambda dom: dom.name()):
        uuid, name = dom.UUIDString(), dom.name()
        names[uuid] = name
        try:
            data = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE).encode("utf-8")
        except libvirt.libvirtError as e:
            if e.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                raise
            # Gone since the list was made
            continue
        if qemuhook.find_marker(data):
            found.append((uuid, name, uuid in running, data))
    return running, names, found


class _CapacityReport:
    """The lines of check "hugepages-capacity", and the advice for its warnings"""

    def __init__(self, env):
        self.env = env
        self.meminfo = env.pool_io.meminfo()
        self.lines = []
        self.warned = False
        self.advice = []
        # The "alloc" for each start that lacks free memory
        self.reserve = []

    def warn(self, text, *advice):
        self.warned = True
        self.lines.append(text)
        for item in advice:
            if item is not None and item not in self.advice:
                self.advice.append(item)

    def advice_text(self):
        """
        What helps against the warnings, or None. Several commands are a
        choice: "alloc" refuses a second reservation of the same page size.
        """
        advice = list(self.advice)
        commands = ", ".join("'%s'" % command for command in self.reserve)
        if len(self.reserve) == 1:
            advice.append(_("Or reserve the pages right after a restart with %s.") % commands)
        elif self.reserve:
            text = _("Or reserve the pages right after a restart with one of these commands: %s.")
            advice.append(text % commands)
        return " ".join(advice) or None

    def add_start(self, what, memory_kib, page_kib, overhead_kib, uuid=None, profile=None):
        """
        Would the hook let ``what`` start now, and what stays with the host?
        It is the VM ``uuid`` or a VM with ``profile``.
        """
        io, ledger = self.env.pool_io, self.env.ledger
        refusal = _size_refusal(io, page_kib)
        if refusal is not None:
            self._warn_refused(what, refusal.code, refusal.message, refusal.advice)
            return
        pool = io.read_pool(page_kib)
        needed = qemuhook.pages_needed(memory_kib, page_kib)
        pending = ledger.pending_need(page_kib, exclude=uuid) if self.env.privileged else 0
        fit = _Fit(self.meminfo, pool, needed, page_kib, overhead_kib, pending)
        if profile is not None:
            close = _("Close applications or other VMs, or choose a profile with less memory.")
            less = _("Choose a profile with less memory.")
        else:
            # Nobody chooses a profile again for a VM that is there
            close = _("Close applications or other VMs.")
            less = _("Lower the memory of the VM in its details (both values).")
        if fit.refusal == "low-memory":
            self._warn_refused(what, fit.refusal, fit.refusal_text(), close)
            command = self._reserve_command(memory_kib, page_kib, profile)
            if command is not None and command not in self.reserve:
                self.reserve.append(command)
            if pool.nr > pool.free:
                used = _pages_text(pool.nr - pool.free, page_kib)
                self.lines.append(_("In use now, for example by a running VM: %s.") % used)
        elif fit.refusal is not None:
            self._warn_refused(what, fit.refusal, fit.refusal_text(), less)
        else:
            text = fit.text(
                _(
                    "fits; the host keeps %(left)s of its %(total)s of memory, and about %(after)s "
                    "stay available right after the start."
                )
            )
            self.lines.append(self._about(what, text))
            if fit.below_recommended:
                self.warn(self._about(what, fit.recommended_text()), less)

    def _reserve_command(self, memory_kib, page_kib, profile):
        """
        The "alloc" for the pages of this start, in whole GiB, and not for
        those of a bigger VM. None when it has no option for their size.
        """
        command = "sudo bluevm-host hugepages alloc"
        if profile is not None:
            command += " --profile %s" % profile
        else:
            command += " --gib %d" % qemuhook.pages_needed(memory_kib, _GIB_KIB)
        if page_kib != self.env.pool_io.default_page_kib():
            option = {kib: option for option, kib in PAGE_SIZES.items()}.get(page_kib)
            if option is None:
                return None
            command += " --page-size %s" % option
        return command

    def _warn_refused(self, what, code, reason, *advice):
        text = _("a start would be refused now (%(code)s). %(reason)s")
        self.warn(self._about(what, text % {"code": code, "reason": reason}), *advice)

    @staticmethod
    def _about(what, text):
        return _("%(what)s: %(text)s") % {"what": what, "text": text}

    def add_vm(self, uuid, name, data, default):
        """add_start() for the VM with the domain XML ``data``"""
        what = _("VM '%s'") % printable(name)
        try:
            domain = qemuhook.parse_domain(data)
        except qemuhook.HookError as e:
            self._warn_refused(what, e.code, hook_error_text(e), None)
            return
        if not domain.uses_hugepages:
            self.lines.append(self._about(what, _("does not use huge pages.")))
            return
        overhead = qemuhook.overhead_kib(domain)
        self.add_start(what, domain.memory_kib, domain.page_kib or default, overhead, uuid)

    def add_profiles(self, default):
        """add_start() for the profiles, when no VM tells what it needs"""
        titles = {
            PROFILE_DEFAULT: _("Default profile (%d GiB)"),
            PROFILE_BALANCED: _("Balanced profile (%d GiB)"),
        }
        for profile, gib in PROFILE_VM_GIB.items():
            what, overhead = titles[profile] % gib, qemuhook.QEMU_OVERHEAD_KIB
            self.add_start(what, gib * _GIB_KIB, default, overhead, profile=profile)


def check_hugepages_capacity(env, conn):
    """
    The setup check "hugepages-capacity" (section 4.2, check 11): would the
    hook let the blueVM VMs start now, and does the host keep enough memory?
    """
    title = _("Memory for huge pages")
    default = env.pool_io.default_page_kib()
    if default is None:
        # Check "hugetlbfs" has the advice
        return [CheckResult(CHECK_CAPACITY, STATUS_WARNING, title, _no_huge_pages_text())]
    # libvirt is asked only after the ledgers were read
    files = env.ledger.files() if env.privileged else None
    starting = _starting(env, files or ())
    running, names, vms, unknown = None, {}, [], []
    if conn is not None:
        deadline = hostrun.LIBVIRT_DEADLINE_SECONDS
        try:
            running, names, vms = env.call_with_deadline(lambda: _bluevm_vms(conn), deadline)
        except Exception as e:
            log.debug("libvirt does not list the VMs", exc_info=True)
            error = _libvirt_error_text(e)
            unknown.append(_("libvirt does not tell which VMs are defined: %s") % error)
    report = _CapacityReport(env)
    for uuid, name, runs, data in vms:
        if runs:
            report.lines.append(_("VM '%s' runs now.") % printable(name))
        else:
            report.add_vm(uuid, name, data, default)
    if not vms:
        report.add_profiles(default)
    if files is None:
        unknown.append(_needs_root_text(_("which pages blueVM added")))
    stale = _stale_entries(files or (), running, starting)
    ledgers = [
        _ledger_text(item, names, running) for item in files or () if item.entry not in stale
    ]
    status = STATUS_INFO if unknown else STATUS_OK
    if report.warned:
        status = STATUS_WARNING
    detail = "\n".join(report.lines + ledgers + unknown)
    results = [CheckResult(CHECK_CAPACITY, status, title, detail, report.advice_text())]
    return results + _stale_results(stale, names) + _overcommit_results(env)


def _stale_entries(files, running, starting):
    """
    The ledger entries with pages that "free --stale" returns now: their VM
    does not run, and no VM that is ``starting`` may need them. ``running``
    has the UUIDs of the VMs that run, or is None when libvirt does not tell.
    """
    if running is None:
        return []
    needed = {entry["page_kib"] for entry in starting}
    return [
        entry
        for entry in _valid_entries(files)
        if entry["kind"] == "vm"
        and entry["state"] not in _UNFINISHED
        and entry["added"] > 0
        and entry["uuid"] not in running
        and entry["page_kib"] not in needed
    ]


def _stale_results(entries, names):
    """The WARNING for the _stale_entries(), or nothing"""
    text = _("%(owner)s does not run, but %(size)s of memory (%(pages)s) is still reserved for it.")
    lines = [
        text
        % {
            "owner": _owner_text(entry, names),
            "size": _size_text(entry["added"] * entry["page_kib"]),
            "pages": _pages_text(entry["added"], entry["page_kib"]),
        }
        for entry in entries
    ]
    if not lines:
        return []
    title = _("Huge pages of a VM that does not run are still reserved")
    advice = _("Run '%(command)s' to return this memory.") % {"command": _STALE_COMMAND}
    return [CheckResult(CHECK_CAPACITY, STATUS_WARNING, title, "\n".join(lines), advice)]


def _ledger_text(item, names, running):
    """One ledger in the detail of the check; ``running`` as for _stale_entries()"""
    if item.status != "valid":
        return _invalid_text(item)
    entry = item.entry
    fields = {
        "owner": _owner_text(entry, names),
        "pages": _pages_text(entry["added"], entry["page_kib"]),
        "state": entry["state"],
    }
    text = _("Added for %(owner)s: %(pages)s, %(state)s") % fields
    if entry["state"] in _UNFINISHED:
        text += " (%s)" % _("in progress right now, or interrupted")
    elif entry["kind"] == "vm" and entry["uuid"] not in (running or ()):
        # The hook wrote the state, and may not have seen how the VM ended
        text = _("Reserved for %(owner)s: %(pages)s") % fields
    return text


def _overcommit_results(env):
    """An INFO for each page size that the kernel may add more pages of by itself"""
    results = []
    for page_kib, pool in sorted(qemuhook.read_pools(env.pool_io).items()):
        if pool.overcommit > 0:
            detail = _(
                "The kernel may add up to %s by itself (nr_overcommit_hugepages). blueVM does not "
                "need them, and its memory checks do not count them."
            ) % _pages_text(pool.overcommit, page_kib)
            title = _("Huge pages beyond the pool")
            results.append(CheckResult(CHECK_CAPACITY, STATUS_INFO, title, detail, note=True))
    return results
