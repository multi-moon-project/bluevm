# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
bluevm-host: the command line of blueVM's host helper.

main() parses the arguments first, so --help, --version and usage errors
return before any HostEnv or logging exists. Then it builds the HostEnv,
sets up logging and runs the subcommand. A command that changes the host
goes through run_operation() (section 3.4 of
docs/rancangan/FASE4-BLUEVM-HOST.md): inspect, plan, preview, the
refusal, root and confirmation gates, then the transaction engine.

There is no URI option: check always connects to qemu:///system through
env.connect(), and no free-form string reaches a command line, a path or
a URI.
"""

import argparse
import errno
import importlib
import json
import os
import re
import select
import sys

from ..logger import log
from . import hostcheck
from . import hostrun
from .hostrun import printable

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NOT_CONFIRMED = 3
EXIT_CHECK_WARNINGS = 4
EXIT_CHECK_ERRORS = 5
EXIT_FAILED_RESTORED = 6
EXIT_RESTORE_INCOMPLETE = 7
EXIT_REFUSED = 8
EXIT_NEEDS_ROOT = 9
EXIT_PLAN_CHANGED = 10
EXIT_BUSY = 11
# pkexec uses 126 and 127 for "dialog dismissed" and "not authorized", so
# bluevm-host never does

# A command that ended like this did not do its job, and Operation.by_hand()
# may tell how to do it
_NOT_DONE = (EXIT_FAILED_RESTORED, EXIT_RESTORE_INCOMPLETE, EXIT_BUSY)
# The refusals of the engine in spite of which by_hand() still helps
_ENGINE_REFUSALS = ("open-transaction", "record-invalid", "no-restorecon")

JSON_FORMAT = 1

# With --json, every line of Output.progress() starts with this and is no
# error. Never translated: hostclient.py goes by it.
PROGRESS_PREFIX = "progress: "

# The subcommands (coordinator-owned registry, one line per slice; section
# 13): name -> (module, function). The module is imported only when the
# parser is built; function() returns the command's Operation.
SUBCOMMANDS = {
    "check": ("virtinst.bluevm.hostcli", "check_operation"),
    "history": ("virtinst.bluevm.txncmd", "history_operation"),
    "hugepages": ("virtinst.bluevm.hugepagecmd", "hugepages_operation"),
    "install-hooks": ("virtinst.bluevm.hooks", "install_hooks_operation"),
    "remove-hooks": ("virtinst.bluevm.hooks", "remove_hooks_operation"),
    "remove-vfio": ("virtinst.bluevm.vfio", "remove_vfio_operation"),
    "rollback": ("virtinst.bluevm.txncmd", "rollback_operation"),
    "setup-iommu": ("virtinst.bluevm.bootargs", "setup_iommu_operation"),
    "setup-looking-glass": ("virtinst.bluevm.lgsetup", "setup_operation"),
    "setup-vfio": ("virtinst.bluevm.vfio", "setup_vfio_operation"),
}

# The setup checks of "check" (coordinator-owned registry, one line per
# slice), in the order of section 4.2: (module, function), where
# function(env, conn) returns a list of hostcheck.CheckResult. conn is None
# with --setup-only or when libvirt cannot be reached.
CHECK_PROVIDERS = [
    ("virtinst.bluevm.txncmd", "check_transactions"),
    ("virtinst.bluevm.setupcheck", "check_container"),
    ("virtinst.bluevm.setupcheck", "check_boot_backend"),
    ("virtinst.bluevm.setupcheck", "check_iommu_params"),
    ("virtinst.bluevm.vfio", "check_gpu_binding"),
    ("virtinst.bluevm.hooks", "check_host_devices"),
    ("virtinst.bluevm.hooks", "check_domain_guard"),
    ("virtinst.bluevm.hooks", "check_hook"),
    ("virtinst.bluevm.hooks", "check_selinux_hooks"),
    ("virtinst.bluevm.hugepagecmd", "check_hugetlbfs"),
    ("virtinst.bluevm.hugepagecmd", "check_hugepages_capacity"),
    ("virtinst.bluevm.setupcheck", "check_selinux"),
    ("virtinst.bluevm.setupcheck", "check_secure_boot"),
    ("virtinst.bluevm.setupcheck", "check_libvirt_service"),
    ("virtinst.bluevm.setupcheck", "check_tools"),
]

# The result for a libvirt that cannot be reached or gives no answer
CHECK_LIBVIRT = "libvirt"

_BDF_RE = re.compile(r"([0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")
_TXID_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z][a-z-]{2,30}-[0-9a-f]{4}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_GIB = 4096


##############
# Validators #
##############


def bdf_arg(text):
    """argparse type of --gpu: a PCI address, normalized to 0000:01:00.0"""
    from . import detect

    address = None
    if _BDF_RE.fullmatch(text):
        try:
            address = detect.PCIAddress.from_string(text)
        except ValueError:
            # The pattern takes any two hex digits as the slot, the
            # parser only 00 to 1f
            pass
    if address is None:
        raise argparse.ArgumentTypeError(
            _("%s is not a PCI address such as 0000:01:00.0") % printable(text)
        )
    return str(address)


def gib_arg(text):
    """argparse type of --gib: a whole number of GiB from 1 to 4096"""
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= _MAX_GIB:
        raise argparse.ArgumentTypeError(
            _("%(value)s is not a whole number of GiB from 1 to %(max)d")
            % {"value": printable(text), "max": _MAX_GIB}
        )
    return int(text)


def txid_arg(text):
    """argparse type of a transaction id"""
    if not _TXID_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(_("%s is not a transaction id") % printable(text))
    return text


def digest_arg(text):
    """argparse type of --expect-plan"""
    if not _DIGEST_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(
            _("%s is not a plan digest (sha256:...)") % printable(text)
        )
    return text


#############
# Operation #
#############


class Operation:
    """
    A subcommand, as its SUBCOMMANDS function returns it.

    A command that changes the host has inspect(env, args) -> snapshot and
    plan(snapshot, args) -> Plan, and gets the common options --dry-run,
    -y/--yes, --json and --expect-plan. Any other command has
    run(env, args, out) -> exit code; ``json`` gives it --json.
    ``add_arguments(parser)`` adds the command's own options. ``examples``
    are argument lists that the help shows, and that the tests run.
    ``apply`` replaces the transaction engine: "hugepages" has one, because
    its changes are no transactions, and so do tests.
    ``by_hand(env, result)`` belongs to a command that has to be a way out
    also when it fails: the translated text and the command that do its job
    without bluevm-host, or that keep it done when the rollback of an earlier
    run would undo it, or None when there is nothing to do. ``result`` is
    the TxResult of a run that did not do the job, or None without one. The
    command comes after its manual steps. It never raises.
    """

    def __init__(
        self,
        name,
        help_text,
        run=None,
        inspect=None,
        plan=None,
        add_arguments=None,
        json_output=False,
        examples=((),),
        apply=None,
        by_hand=None,
    ):
        if (run is None) == (plan is None) or (plan is None) != (inspect is None):
            raise ValueError("An operation has run(), or inspect() and plan()")
        self.name = name
        self.help_text = help_text
        self.run = run
        self.inspect = inspect
        self.plan = plan
        self.add_arguments = add_arguments
        self.json_output = json_output or plan is not None
        self.examples = [list(example) for example in examples]
        self.apply = apply
        self.by_hand = by_hand

    @property
    def changing(self):
        return self.plan is not None


def load_operation(name):
    """The Operation of the SUBCOMMANDS entry ``name``"""
    module, function = SUBCOMMANDS[name]
    return getattr(importlib.import_module(module), function)()


def _version():
    from ..buildconfig import BuildConfig

    return BuildConfig.version


def build_parser():
    """The argparse parser and the Operation of each subcommand"""
    parser = argparse.ArgumentParser(
        prog="bluevm-host",
        allow_abbrev=False,
        description=_("Prepare and check this host for the blueVM virtual machine."),
    )
    parser.add_argument(
        "-d", "--debug", action="store_true", help=_("Print debugging information to stderr")
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + _version())
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    operations = {}
    for name in SUBCOMMANDS:
        op = load_operation(name)
        examples = "\n".join(" ".join(["bluevm-host", name] + example) for example in op.examples)
        sub = subparsers.add_parser(
            name,
            allow_abbrev=False,
            help=op.help_text,
            description=op.help_text,
            epilog=_("Examples:") + "\n" + examples,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        if op.add_arguments is not None:
            op.add_arguments(sub)
        if op.changing:
            sub.add_argument(
                "--dry-run",
                action="store_true",
                help=_("Show the changes without making them"),
            )
            sub.add_argument(
                "-y", "--yes", action="store_true", help=_("Do not ask before changing the host")
            )
            sub.add_argument(
                "--expect-plan",
                type=digest_arg,
                metavar="DIGEST",
                help=_("Change the host only if the plan still has this digest"),
            )
        if op.json_output:
            sub.add_argument("--json", action="store_true", help=_("Print one JSON object"))
        operations[name] = op
    return parser, operations


##########
# Output #
##########


def discard_output(stream):
    """
    Point the file descriptor of ``stream`` at /dev/null, so that what is
    left in its buffer can be flushed. Best effort: a stream without a
    file descriptor (a StringIO) stays as it is, and so does one whose
    descriptor cannot be moved.
    """
    try:
        fd = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
    except (AttributeError, OSError, ValueError):
        return
    try:
        os.dup2(null, fd)
    except OSError as e:
        log.debug("Could not discard the output: %s", e)
    finally:
        os.close(null)


def write_best_effort(stream, text):
    """
    Write and flush ``text``. Output that cannot arrive is only logged: no
    stream at all (Python sets sys.stdout to None when fd 1 was closed at
    exec), or a closed pipe or terminal (EPIPE, EIO). After EPIPE or EIO
    the stream's file descriptor points at /dev/null, so the flush at exit
    cannot fail as well and replace the exit status with 120.
    """
    if stream is None:
        log.debug("Output lost: no stream")
        return
    try:
        stream.write(text)
        stream.flush()
    except OSError as e:
        if e.errno not in (errno.EPIPE, errno.EIO):
            raise
        log.debug("Output lost: %s", e)
        discard_output(stream)


def _takes_output(stream):
    """False when a write would wait, as on a terminal that Ctrl+S has stopped"""
    try:
        return bool(select.select([], [stream], [], 0)[1])
    except (OSError, TypeError, ValueError):
        # No file descriptor, so nothing that could wait
        return True


class Output:
    """
    The output of one run. Writes are best effort: a closed pipe or
    terminal (EPIPE, EIO) is logged and ignored, so it cannot stop a
    restore. With --json, stdout gets exactly one JSON object and human
    text goes to stderr only with --debug, except for progress().

    changing: a change that the user confirmed may have begun.
    """

    def __init__(self, env, json_mode=False, debug=False):
        self.env = env
        self.json_mode = json_mode
        self.debug = debug
        self.emitted = False
        self.changing = False
        self._told = set()

    @property
    def shows_text(self):
        """False when nobody sees line() and error(), so a caller can save itself the work"""
        return self.debug or not self.json_mode

    def line(self, text=""):
        """A line of human text"""
        if not self.json_mode:
            write_best_effort(self.env.stdout, text + "\n")
        elif self.debug:
            write_best_effort(self.env.stderr, text + "\n")

    def error(self, text):
        """A line of human text about a problem: stderr, not with --json"""
        if self.shows_text:
            write_best_effort(self.env.stderr, text + "\n")

    def progress(self, text, once=False, first=False):
        """
        A line on stderr before work that takes long, also with --json.
        ``once``: not again in this run; ``first``: not after another one.
        It comes in the middle of a change or a restore, which goes on
        whatever becomes of the line.
        """
        if (once and text in self._told) or (first and self._told):
            return
        self._told.add(text)
        prefix = PROGRESS_PREFIX if self.json_mode else ""
        if not _takes_output(self.env.stderr):
            return
        try:
            write_best_effort(self.env.stderr, prefix + printable(text) + "\n")
        except (OSError, ValueError, RuntimeError) as e:
            # RuntimeError: a signal came while the same stream was written
            log.debug("Output lost: %s", e)

    def emit(self, obj):
        """The JSON object of a --json run"""
        self.emitted = True
        write_best_effort(self.env.stdout, json.dumps(obj, sort_keys=True) + "\n")


def json_base(env, op_name, args):
    """The fields that every JSON object starts with"""
    return {
        "format": JSON_FORMAT,
        "tool": "bluevm-host",
        "version": _version(),
        "command": op_name,
        "privileged": env.privileged,
        "dry_run": bool(getattr(args, "dry_run", False)),
    }


def confirm(env, question):
    """
    Ask ``question`` on the terminal: True for y or yes (also translated),
    False for anything else, an empty line or end of file
    """
    write_best_effort(env.stdout, _("%(question)s [y/N] ") % {"question": question})
    try:
        answer = env.stdin.readline()
    except (OSError, ValueError):
        return False
    answer = (answer or "").strip().lower()
    return bool(answer) and answer in ("y", "yes", _("y").lower(), _("yes").lower())


#########
# check #
#########


def check_operation():
    """The Operation of "check" (section 4.4)"""
    return Operation(
        "check",
        _("Check that this host can run the blueVM virtual machine"),
        run=run_check,
        add_arguments=_check_arguments,
        json_output=True,
        examples=((), ("--setup-only",)),
    )


def _check_arguments(parser):
    parser.add_argument(
        "--setup-only",
        action="store_true",
        help=_("Skip the libvirt host checks and the checks of defined VMs"),
    )


def _not_authorized(error):
    """True when polkit did not let the user in: libvirt is there and works"""
    import libvirt

    return isinstance(error, libvirt.libvirtError) and error.get_error_code() in (
        libvirt.VIR_ERR_AUTH_CANCELLED,
        libvirt.VIR_ERR_AUTH_FAILED,
        libvirt.VIR_ERR_AUTH_UNAVAILABLE,
        # libvirt waits 30 s for the answer of polkit, also while it asks
        libvirt.VIR_ERR_DBUS_SERVICE,
    )


def _libvirt_error(error, password=False):
    """The result without libvirt, which may have asked a user for a ``password``"""
    detail = printable(str(error)) or _("Could not connect to %s.") % hostrun.SYSTEM_URI
    if isinstance(error, hostrun.LibvirtTimeout) and password:
        advice = _(
            "If the desktop asked for the password of an administrator, enter it within 30 "
            "seconds, or run 'sudo bluevm-host check'. If it did not ask, libvirt is busy; a VM "
            "may be starting. Try again later."
        )
    elif isinstance(error, hostrun.LibvirtTimeout):
        # libvirt is there: it answers no list while a VM start waits for its hook
        advice = _("libvirt is busy; a VM may be starting. Try again later.")
    elif _not_authorized(error):
        advice = _(
            "This check asks libvirt, which asks for the password of an administrator. Enter it "
            "within 30 seconds, or run 'sudo bluevm-host check'."
        )
    else:
        advice = _(
            "Install libvirt and start it: sudo dnf install libvirt-daemon-kvm, "
            "then sudo systemctl enable --now virtqemud.socket"
        )
    return hostcheck.CheckResult(
        CHECK_LIBVIRT, hostcheck.STATUS_ERROR, _("libvirt connection"), detail, advice
    )


def _provider_failed(function, error):
    check_id = function[len("check_") :] if function.startswith("check_") else function
    return hostcheck.CheckResult(
        check_id.replace("_", "-"),
        hostcheck.STATUS_WARNING,
        _("Check %s") % check_id.replace("_", "-"),
        _("The check failed: %s") % printable(str(error)),
    )


def run_providers(env, conn):
    """The results of every CHECK_PROVIDERS entry, in order"""
    results = []
    for module, function in CHECK_PROVIDERS:
        try:
            provider = getattr(importlib.import_module(module), function)
            found = list(provider(env, conn))
        except Exception as e:
            log.debug("Check provider %s.%s failed", module, function, exc_info=True)
            found = [_provider_failed(function, e)]
        results.extend(found)
        if any(result.check_id == CHECK_LIBVIRT for result in found):
            # libvirt gave this provider no answer in time, and it gets no
            # other question in this run
            conn = None
    return results


def check_exit_code(results):
    """5 for any error, 4 for any warning, else 0"""
    statuses = {result.status for result in results}
    if hostcheck.STATUS_ERROR in statuses:
        return EXIT_CHECK_ERRORS
    if hostcheck.STATUS_WARNING in statuses:
        return EXIT_CHECK_WARNINGS
    return EXIT_OK


def collect_check_results(env, setup_only=False):
    """The results of "check": the libvirt host checks, then the providers"""
    conn = None
    results = []
    if not setup_only:
        deadline = hostrun.LIBVIRT_DEADLINE_SECONDS
        try:
            conn = env.call_with_deadline(env.connect, deadline)
            results = list(
                env.call_with_deadline(
                    lambda: hostcheck.run_host_checks(conn, hostfs=env.hostfs), deadline
                )
            )
        except Exception as e:
            # Unreachable, or too slow: no further libvirt call in this run
            log.debug("libvirt is not usable", exc_info=True)
            results = [_libvirt_error(e, password=conn is None and not env.privileged)]
            conn = None
    return results + run_providers(env, conn)


def text_lines(text):
    """
    The lines of ``text`` (None gives none), split at "\\n" only.
    str.splitlines() also splits at \\x0b, \\x0c, \\x1c to \\x1e, \\x85,
    U+2028 and U+2029; here they stay in their line, where printable()
    escapes them, so a value cannot start a line of its own.
    """
    lines = (text or "").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def check_lines(results):
    """The text of check results, as section 3.6 shows it"""
    lines = [_("blueVM host check"), ""]
    for result in results:
        args = {
            "status": hostcheck.status_text(result.status),
            "title": printable(result.title),
        }
        lines.append(_("[%(status)s] %(title)s") % args)
        for text in (result.detail, hostcheck.advice_text(result)):
            for line in text_lines(text):
                lines.append("     " + printable(line))
    lines.append(printable(hostcheck.summarize(results)[1]))
    return lines


def check_json(results):
    """The "results" and "summary" fields of a check's JSON object"""
    status, text = hostcheck.summarize(results)
    return {
        "results": [
            {
                "id": result.check_id,
                "status": result.status,
                "title": result.title,
                "detail": result.detail,
                "advice": result.advice,
                "action": result.action,
                "note": result.note,
            }
            for result in results
        ],
        "summary": {"status": status, "text": text},
    }


def run_check(env, args, out):
    """bluevm-host check: read-only; exit 0, 4 or 5"""
    results = collect_check_results(env, setup_only=args.setup_only)
    code = check_exit_code(results)
    if args.json:
        obj = json_base(env, "check", args)
        obj.update(check_json(results))
        # Root-only inputs of the setup checks stay unread without root
        obj["complete_view"] = env.privileged
        obj["exit"] = code
        out.emit(obj)
    else:
        for line in check_lines(results):
            out.line(line)
    return code


####################
# Changing command #
####################


def plan_json(plan):
    """The "plan" field of a changing command's JSON object"""
    return {
        "operation": plan.operation,
        "digest": plan.digest(),
        "changes": [
            {
                "id": change.change_id,
                "kind": change.kind,
                "action": change.action,
                "target": change.target,
                "params": change.params,
                "summary": change.summary,
                "diff": change.diff,
                "details": list(change.details or ()),
            }
            for change in plan.changes
        ],
        "notes": list(plan.notes),
        "warnings": list(plan.warnings),
        "refusals": [
            {"code": refusal.code, "message": refusal.message, "advice": refusal.advice}
            for refusal in plan.refusals
        ],
        "reboot_required": bool(plan.reboot_required),
        "complete_view": bool(plan.complete_view),
        "backup_bytes": plan.backup_bytes,
    }


def plan_lines(plan):
    """The text preview of a plan (section 3.6)"""
    if plan.refusals:
        lines = [_("bluevm-host cannot make these changes:"), ""]
        for refusal in plan.refusals:
            lines.append(
                "  "
                + _("Refused (%(code)s): %(message)s")
                % {"code": refusal.code, "message": printable(refusal.message)}
            )
            if refusal.advice:
                lines.append("    " + _("How to fix: %s") % printable(refusal.advice))
        if plan.notes:
            # Some of them tell what a change does: nobody may take it for done
            lines.append(_("Nothing was changed. About these changes:"))
            lines += ["  " + printable(note) for note in plan.notes]
        return lines
    lines = [_("bluevm-host will make these changes:"), ""]
    for change in plan.changes:
        lines.append("  " + printable(change.summary))
        for text in (change.diff, "\n".join(change.details or ())):
            for line in text_lines(text):
                lines.append("    " + printable(line))
    for warning in plan.warnings:
        lines.append(_("Warning: %s") % printable(warning))
    for note in plan.notes:
        lines.append(printable(note))
    lines.append(_("Plan: %s") % plan.digest())
    return lines


def result_json(result):
    """The "result" field of a changing command's JSON object"""
    return {
        "state": result.state,
        "txid": result.txid,
        "messages": list(result.messages),
        "manual_steps": list(result.manual_steps),
    }


def _engine():
    """The transaction engine of section 5.5 (txn.py)"""
    return importlib.import_module(".txn", __package__)


def _gui_offers(name):
    """True when the GUI has a button for the command ``name``"""
    # hostclient imports this module
    hostclient = importlib.import_module(".hostclient", __package__)
    return bool(hostclient.GUI_ACTIONS.get(name))


def _apply_transaction(env, op, argv, plan, replan):
    txn = _engine()
    return txn.apply(env, txn.TxStore(env), op.name, argv, plan, replan=replan)


def _by_hand(env, op, result=None):
    """The text and the command of ``op`` for the user, or []"""
    return list(op.by_hand(env, result) or ()) if op.by_hand is not None else []


def _advise_by_hand(env, op, plan):
    """Add _by_hand() to the last one of _ENGINE_REFUSALS in ``plan``"""
    blocked = [refusal for refusal in plan.refusals if refusal.code in _ENGINE_REFUSALS]
    way = _by_hand(env, op) if blocked else []
    if way:
        blocked[-1].advice = " ".join([blocked[-1].advice] + way)


def _finish_by_hand(env, op, result):
    """Add _by_hand() to the manual steps of ``result`` when the command did not do its job"""
    way = _by_hand(env, op, result) if result.exit_code in _NOT_DONE else []
    if way:
        text, command = way
        # With other steps, the last message is the one that introduces them
        position = -1 if result.manual_steps else len(result.messages)
        result.messages.insert(position, text)
        # Last: the other steps may bring back what it removes
        result.manual_steps.append(command)


def run_operation(env, args, op, out, argv):
    """The common flow of a command that changes the host (section 3.4)"""
    obj = json_base(env, op.name, args)
    obj["plan"] = None
    obj["result"] = None

    def finish(code, error=None, message=None):
        if error is not None:
            obj["error"] = {"code": error, "message": message}
            out.error(message)
        obj["exit"] = code
        if args.json:
            out.emit(obj)
        return code

    snapshot = op.inspect(env, args)
    plan = op.plan(snapshot, args)
    if op.apply is None:
        txn = _engine()
        found = txn.plan_refusals(env, txn.TxStore(env), op.name, plan)
        plan.refusals = [*plan.refusals, *found]
        _advise_by_hand(env, op, plan)
    obj["plan"] = plan_json(plan)
    if not plan.refusals and (not plan.changes or plan.satisfied):
        out.line(_("Nothing to do."))
        for note in plan.notes:
            out.line(printable(note))
        return finish(EXIT_OK)
    for line in plan_lines(plan):
        out.line(line)
    if plan.refusals:
        return finish(EXIT_REFUSED)
    if args.dry_run:
        return finish(EXIT_OK)
    if not env.privileged:
        command = printable(" ".join(argv))
        if _gui_offers(op.name):
            message = _("Needs root: run 'sudo bluevm-host %(command)s' or use blueVM.")
        else:
            message = _("Needs root: run 'sudo bluevm-host %(command)s'.")
        return finish(EXIT_NEEDS_ROOT, "needs-root", message % {"command": command})
    if args.expect_plan and args.expect_plan != plan.digest():
        message = _("The plan changed: it is %(new)s now, not %(old)s.") % {
            "new": plan.digest(),
            "old": args.expect_plan,
        }
        return finish(EXIT_PLAN_CHANGED, "plan-changed", message)
    if not args.yes:
        if args.json:
            message = _("Refusing to change the host without --yes when --json is given.")
            return finish(EXIT_NOT_CONFIRMED, "not-confirmed", message)
        if not env.isatty():
            message = _(
                "Refusing to change the host without confirmation: run it in a terminal, "
                "or pass --yes."
            )
            return finish(EXIT_NOT_CONFIRMED, "not-confirmed", message)
        if not confirm(env, _("Apply these changes?")):
            return finish(EXIT_NOT_CONFIRMED, "not-confirmed", _("Nothing was changed."))

    def replan():
        return op.plan(op.inspect(env, args), args)

    apply = op.apply or _apply_transaction
    out.changing = True
    result = apply(env, op, argv, plan, replan)
    _finish_by_hand(env, op, result)
    fresh = getattr(result, "plan", None)
    if fresh is not None:
        # Made under the lock: refused there, or not the confirmed one
        _advise_by_hand(env, op, fresh)
        obj["plan"] = plan_json(fresh)
        for line in plan_lines(fresh):
            out.line(line)
    obj["result"] = result_json(result)
    for message in result.messages:
        out.line(printable(message))
    for step in result.manual_steps:
        out.line("  " + printable(step))
    return finish(result.exit_code)


########
# main #
########


def _exit_status(error):
    """The exit status of an argparse SystemExit"""
    if error.code is None:
        return EXIT_OK
    if isinstance(error.code, int):
        return error.code
    return EXIT_USAGE


def main(argv=None, env=None):
    """
    Run bluevm-host with the arguments ``argv`` (default sys.argv[1:]) and
    return the exit status. ``env`` is the HostEnv to use; the default is
    the real host.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    parser, operations = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return _exit_status(e)
    op = operations[args.command]
    json_mode = bool(getattr(args, "json", False))
    with hostrun.restored_logging():
        if env is None:
            env = hostrun.HostEnv()
        out = Output(env, json_mode=json_mode, debug=args.debug)
        env.progress = out.progress
        try:
            env.process_setup()
            hostrun.setup_logging(env, args.debug, quiet=json_mode)
            log.debug("bluevm-host %s, euid %s", " ".join(argv), env.euid)
            if env.privileged and not hostrun.code_trusted(env, env.code_dir):
                warning = _(
                    "Running as root from %(path)s, which is not owned by root: anyone "
                    "who can write there can run commands as root."
                ) % {"path": printable(env.code_dir)}
                if not args.debug:
                    out.error(warning)
                # Also in the privileged log, where a --json run (the GUI) keeps
                # it too; with --debug, stderr gets it from here
                log.info("%s", warning)
            if op.changing:
                return run_operation(env, args, op, out, argv)
            return op.run(env, args, out)
        except KeyboardInterrupt:
            log.debug("Interrupted", exc_info=True)
            if env.isatty():
                # The terminal shows "^C", at the question behind it
                out.error("")
            message = _("Interrupted; nothing was changed.")
            return _failed(env, op, args, out, _("Interrupted") if out.changing else message)
        except Exception as e:
            log.debug("Unexpected error", exc_info=True)
            message = _("Unexpected error: %(error)s") % {"error": printable(str(e))}
            if env.log_path:
                message += " " + _("Details are in %s.") % env.log_path
            else:
                message += " " + _("Run it again with --debug for details.")
            return _failed(env, op, args, out, " ".join([message] + _by_hand(env, op)))


def _failed(env, op, args, out, message):
    """Exit 1 with ``message``; with --json, the one JSON object if none was printed"""
    if out.json_mode and not out.emitted:
        obj = json_base(env, op.name, args)
        obj["error"] = {"code": "error", "message": message}
        obj["exit"] = EXIT_ERROR
        out.emit(obj)
    out.error(message)
    return EXIT_ERROR


def runcli():
    """The entry point of the bluevm-host script"""
    code = main()
    # Text that did not go through write_best_effort(), such as argparse's
    # --help, may still wait in a buffer whose reader is gone: flush it
    # here the same way, so the exit status stays the one main() returned
    for stream in (sys.stdout, sys.stderr):
        write_best_effort(stream, "")
    sys.exit(code)
