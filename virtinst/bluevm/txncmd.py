# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The commands "history" and "rollback" of bluevm-host, and the setup check
"setup-transactions". Root reads the transaction records; everybody else
reads the journal, which can lag behind them after a crash.

docs/rancangan/FASE4-BLUEVM-HOST.md, sections 4.2 (check 1), 5.5 and 6.5,
has the design.
"""

import shlex

from . import hostcheck
from . import hostcli
from . import txn
from .hostrun import printable

_KEPT_DIRS = ("backup", "initramfs", "logs")


def boot_time(env):
    """The start of this boot in seconds since the epoch, or None when it is not known"""
    for line in (env.hostfs.read_text("/proc/stat") or "").splitlines():
        name, _sep, value = line.partition(" ")
        if name == "btime" and value.strip().isdigit():
            return int(value)
    return None


def _entries(env, store):
    """Every transaction, oldest first: the records for root, else the journal"""
    return store.entries() if env.privileged else store.journal()


###########
# history #
###########


def history_operation():
    """The Operation of "history" (section 6.5)"""
    return hostcli.Operation(
        "history",
        _("List the changes that bluevm-host made to this host"),
        run=run_history,
        add_arguments=_history_arguments,
        json_output=True,
        examples=((), ("20261221T101500Z-setup-vfio-0001",)),
    )


def _history_arguments(parser):
    parser.add_argument(
        "txid",
        nargs="?",
        type=hostcli.txid_arg,
        metavar="TXID",
        help=_("Show the steps, backups and logs of this transaction (needs root)"),
    )


def run_history(env, args, out):
    """bluevm-host history: read-only"""
    obj = hostcli.json_base(env, "history", args)
    obj["complete_view"] = env.privileged

    def finish(code, error=None, message=None):
        if error is not None:
            obj["error"] = {"code": error, "message": message}
            out.error(printable(message))
        obj["exit"] = code
        if args.json:
            out.emit(obj)
        return code

    store = txn.TxStore(env)
    try:
        entries = _entries(env, store)
    except txn.JournalUnreadable as e:
        message = _("Needs root to list the transactions: %(error)s") % {"error": e}
        return finish(hostcli.EXIT_NEEDS_ROOT, "needs-root", message)
    pending = {entry["txid"] for entry in txn.restart_pending(entries, boot_time(env))}
    if args.txid is None:
        obj["transactions"] = [_entry_json(entry, pending) for entry in reversed(entries)]
        for line in _list_lines(entries, pending):
            out.line(line)
        return finish(hostcli.EXIT_OK)

    entry = {item["txid"]: item for item in entries}.get(args.txid)
    if entry is None:
        message = _("The record of %(txid)s is missing.") % {"txid": args.txid}
        return finish(hostcli.EXIT_REFUSED, "record-missing", message)
    obj["transaction"] = _entry_json(entry, pending)
    if not env.privileged:
        for line in _head_lines(entry, pending):
            out.line(line)
        message = _("Needs root to show the steps: run 'sudo bluevm-host history %(txid)s'.") % {
            "txid": args.txid
        }
        return finish(hostcli.EXIT_NEEDS_ROOT, "needs-root", message)
    files = _kept_files(env, store, args.txid)
    obj["files"] = [{"path": path, "size": size} for path, size in files]
    if entry["state"] in txn.RECORD_STATES:
        obj["record"] = entry
    if out.shows_text:
        # A step may look into a boot image for its lines
        for line in _head_lines(entry, pending) + _detail_lines(store, entry, files):
            out.line(line)
    return finish(hostcli.EXIT_OK)


def _entry_json(entry, pending):
    """One transaction as in the journal, and whether it waits for a restart"""
    if entry["state"] in txn.RECORD_STATES:
        obj = txn.journal_entry(entry)
    else:
        obj = {name: entry.get(name) for name in ("txid", "operation", "state", "created")}
        if entry.get("error"):
            obj["error"] = entry["error"]
    obj["restart_pending"] = entry["txid"] in pending
    return obj


def _no_change_text():
    # Somebody may have deleted the records, and huge pages never have one
    return _("No change is recorded.")


def _list_lines(entries, pending):
    """The table of "history", newest transaction first"""
    if not entries:
        pages = _("Reserved huge pages are shown by 'bluevm-host hugepages status'.")
        return ["%s %s" % (_no_change_text(), pages)]
    rows = [(_("TXID"), _("OPERATION"), _("STATE"), _("CREATED"), _("REBOOT"))]
    for entry in reversed(entries):
        restart = _("pending") if entry["txid"] in pending else ""
        rows.append(
            (entry["txid"], entry["operation"], entry["state"], entry["created"] or "", restart)
        )
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "  ".join(text.ljust(width) for text, width in zip(row, widths)).rstrip() for row in rows
    ]


def _head_lines(entry, pending):
    """What the journal knows about one transaction"""
    lines = [
        _("Transaction: %s") % entry["txid"],
        _("Operation: %s") % entry["operation"],
        _("State: %s") % entry["state"],
        _("Created: %s") % entry["created"],
    ]
    changed = txn.last_change(entry)
    if changed:
        lines.append(_("Last change: %s") % changed)
    if entry["txid"] in pending:
        lines.append(_("Restart: pending"))
    if entry.get("error"):
        lines.append(_("Problem: %s") % printable(entry["error"]))
    return lines


def _kept_files(env, store, txid):
    """(host path, size) of the backups and logs of a transaction, and of a replaced record"""
    top = store.txdir(txid)
    paths = [top + "/" + txn.INVALID_NAME]
    for name in _KEPT_DIRS:
        try:
            names = env.hostfs.listdir_strict(top + "/" + name)
        except OSError:
            continue
        paths += ["%s/%s/%s" % (top, name, each) for each in names]
    files = []
    for path in paths:
        try:
            files.append((path, env.hostfs.lstat(path).st_size))
        except OSError:
            continue
    return files


def _detail_lines(store, entry, files):
    """The steps, the messages and the files of a record, for root"""
    lines = []
    if entry["state"] in txn.RECORD_STATES:
        if entry.get("argv"):
            command = shlex.join(["bluevm-host"] + [str(arg) for arg in entry["argv"]])
            lines.append(_("Command: %s") % printable(command))
        if entry.get("requested_by_uid") is not None:
            lines.append(_("Requested by user: %s") % printable(entry["requested_by_uid"]))
        if isinstance(entry.get("failure"), dict):
            lines.append(_("Failure: %s") % printable(entry["failure"].get("error")))
        tx = txn.Transaction.load(store, entry)
        for step in tx.steps:
            lines += _step_lines(step, tx.txdir)
        if entry["state"] == "applied":
            for step in tx.steps:
                lines += [printable(line) for line in step.restart_lines(store.env)]
    if files:
        lines.append(_("Files:"))
        lines += ["  %s (%d B)" % (printable(path), size) for path, size in files]
    return lines


def _step_lines(step, txdir):
    """One step as the record has it"""
    data = step.to_json()
    head = "%d. %s" % (step.index, step.kind)
    if step.target != step.kind:
        head += " " + step.target
    lines = [printable("%s: %s" % (head, step.status))]
    lines += ["   " + line for line in _state_lines(data, txdir)]
    for kernel in data.get("kernels") or ():
        lines.append("   " + printable("%s: %s" % (kernel.get("kver"), kernel.get("status"))))
        lines += ["     " + line for line in _state_lines(kernel, txdir)]
    recovery = data.get("recovery") or {}
    if recovery.get("text"):
        lines.append("   " + _("Recovery: %s") % printable(recovery["text"]))
    if recovery.get("inverse"):
        inverse = recovery["inverse"]
        command = inverse if isinstance(inverse, str) else shlex.join(inverse)
        # Always from /, for bootargs.typed_command() looks at the arguments
        # of now, and a record does not have them
        lines.append("   " + _("Undo by hand: %s") % printable("cd / && sudo " + command))
    return lines + ["   " + printable(line) for line in step.history_lines()]


def _state_lines(data, txdir):
    """What a step, or one kernel of it, recorded: the states around the change, the backup"""
    lines = []
    for name, title in (("before", _("Before: %s")), ("after", _("After: %s"))):
        state = data.get(name)
        if isinstance(state, dict) and ("exists" in state or "sha256" in state):
            lines.append(title % txn.state_text(state))
    if data.get("pruned"):
        lines.append(_("Backup: pruned; a rollback builds the image again"))
    elif data.get("backup"):
        lines.append(_("Backup: %s") % (txdir + "/" + data["backup"]))
    return lines


############
# rollback #
############

# Exit codes that a changing command also explains in the "error" field
_ERROR_CODES = {
    hostcli.EXIT_NOT_CONFIRMED: "not-confirmed",
    hostcli.EXIT_NEEDS_ROOT: "needs-root",
    hostcli.EXIT_PLAN_CHANGED: "plan-changed",
}


def rollback_operation():
    """The Operation of "rollback" (sections 5.5 and 6.5)"""
    return hostcli.Operation(
        "rollback",
        _("Undo a change that bluevm-host made"),
        run=run_rollback,
        add_arguments=_rollback_arguments,
        json_output=True,
        examples=(
            ("--last",),
            ("20261221T101500Z-setup-vfio-0001", "--dry-run"),
            ("20261221T101500Z-setup-vfio-0001", "--abandon"),
        ),
    )


def _rollback_arguments(parser):
    # The transaction decides the plan, so this is no plan() operation and
    # adds the common options of a changing command itself
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "txid",
        nargs="?",
        type=hostcli.txid_arg,
        metavar="TXID",
        help=_("The transaction, as 'bluevm-host history' lists it"),
    )
    which.add_argument(
        "--last",
        action="store_true",
        help=_("The newest unfinished transaction, or without one the newest applied one"),
    )
    parser.add_argument(
        "--abandon",
        action="store_true",
        help=_("Only mark the transaction as closed, after a repair by hand"),
    )
    parser.add_argument(
        "--dry-run", action="store_true", help=_("Show the changes without making them")
    )
    parser.add_argument(
        "-y", "--yes", action="store_true", help=_("Do not ask before changing the host")
    )
    parser.add_argument(
        "--expect-plan",
        type=hostcli.digest_arg,
        metavar="DIGEST",
        help=_("Change the host only if the plan still has this digest"),
    )


def _newest_txid(entries):
    """
    The transaction of --last, or None. An unfinished one comes first: as
    long as there is one, no applied one can be undone.
    """
    for states in (txn.OPEN_STATES, ("applied",)):
        found = [entry["txid"] for entry in entries if entry["state"] in states]
        if found:
            return max(found)
    return None


def _nothing_to_undo(entries):
    """What --last says without such a transaction; an invalid one still blocks"""
    messages = [_("Nothing to do: no transaction is applied or unfinished.")]
    for entry in entries:
        if entry["state"] == "invalid":
            message = _(
                "The record of %(txid)s cannot be read and blocks every other change: run "
                "'sudo bluevm-host rollback %(txid)s --abandon'."
            )
            messages.append(message % {"txid": entry["txid"]})
    return messages


def _title_lines(entry):
    """The line above the plan of a rollback: which change it undoes, and when that was made"""
    names = {"txid": entry["txid"], "operation": entry["operation"]}
    if entry["state"] in txn.OPEN_STATES:
        text = _("Roll back %(txid)s (%(operation)s, started %(time)s, not finished):")
        names["time"] = txn.local_time(entry["created"])
    elif entry["state"] == "applied":
        text = _("Roll back %(txid)s (%(operation)s, applied %(time)s):")
        names["time"] = txn.local_time(txn.last_change(entry) or entry["created"])
    else:
        # The refusal of an invalid record names it, and nobody knows more
        return []
    return [text % names]


def run_rollback(env, args, out):
    """
    bluevm-host rollback: the preview, the confirmation and the result of
    txn.rollback() or txn.abandon()
    """
    obj = hostcli.json_base(env, "rollback", args)
    obj["transaction"] = None
    obj["plan"] = None
    obj["result"] = None
    refusal = []

    def show(plan, silent=False):
        obj["plan"] = hostcli.plan_json(plan)
        lines = hostcli.plan_lines(plan)
        if plan.entry is not None:
            pending = txn.restart_pending([plan.entry], boot_time(env))
            obj["transaction"] = _entry_json(plan.entry, {entry["txid"] for entry in pending})
            if not args.abandon:
                lines = _title_lines(plan.entry) + lines
        for line in [] if silent else lines:
            out.line(line)

    def confirm(plan):
        show(plan)
        if args.yes:
            out.changing = True
            return True
        if args.json:
            message = _("Refusing to change the host without --yes when --json is given.")
        elif not env.isatty():
            message = _(
                "Refusing to change the host without confirmation: run it in a terminal, "
                "or pass --yes."
            )
        elif hostcli.confirm(env, _("Apply these changes?")):
            out.changing = True
            return True
        else:
            message = _("Nothing was changed.")
        refusal.append(message)
        return False

    result = _rollback_result(env, args, confirm)
    if result.plan is not None:
        show(result.plan, silent=result.finished_meanwhile)
    shown = not (args.json or args.expect_plan or result.finished_meanwhile)
    if shown and result.exit_code == hostcli.EXIT_PLAN_CHANGED:
        # The engine does not know what the terminal shows
        result.messages = [txn.plan_changed_text(result.plan, shown)]
    obj["result"] = hostcli.result_json(result)
    obj["exit"] = result.exit_code
    messages = refusal or result.messages
    if result.exit_code in _ERROR_CODES:
        obj["error"] = {"code": _ERROR_CODES[result.exit_code], "message": " ".join(messages)}
    for message in messages:
        if result.exit_code in _ERROR_CODES:
            out.error(printable(message))
        else:
            out.line(printable(message))
    for step in result.manual_steps:
        out.line("  " + printable(step))
    if args.json:
        out.emit(obj)
    return result.exit_code


def _rollback_result(env, args, confirm):
    if not env.privileged:
        option = " --abandon" if args.abandon else ""
        message = _("Needs root: run 'sudo bluevm-host %(command)s' or use blueVM.") % {
            "command": "rollback %s%s" % (args.txid or "--last", option)
        }
        return txn.TxResult(None, args.txid, hostcli.EXIT_NEEDS_ROOT, [message])
    store = txn.TxStore(env)
    txid = args.txid
    if args.last:
        entries = store.entries()
        txid = _newest_txid(entries)
        if txid is None:
            return txn.TxResult(None, None, hostcli.EXIT_OK, _nothing_to_undo(entries))
    run = txn.abandon if args.abandon else txn.rollback
    return run(env, store, txid, dry_run=args.dry_run, expect=args.expect_plan, confirm=confirm)


######################
# setup-transactions #
######################


def check_transactions(env, _conn):
    """The setup check "setup-transactions" (section 4.2, check 1)"""
    title = _("Changes made by bluevm-host")
    try:
        entries = _entries(env, txn.TxStore(env))
    except txn.JournalUnreadable as e:
        detail = _("Needs root to check: %(error)s") % {"error": e}
        return [_result(hostcheck.STATUS_INFO, title, detail)]
    if not entries:
        return [_result(hostcheck.STATUS_INFO, title, _no_change_text(), note=True)]
    results = [_problem(entry, entries) for entry in reversed(entries)]
    if not any(entry["state"] in txn.OPEN_STATES for entry in entries):
        # Until the unfinished change is undone, the computer would start
        # with one half of it
        results += [_restart(entry) for entry in txn.restart_pending(entries, boot_time(env))]
    results += [_closed(entry) for entry in reversed(entries)]
    results = [result for result in results if result is not None]
    if not results:
        detail = ngettext(
            "%(count)d transaction, finished", "%(count)d transactions, all finished", len(entries)
        ) % {"count": len(entries)}
        results = [_result(hostcheck.STATUS_OK, title, detail)]
    if not env.privileged:
        note = _(
            "This comes from the journal. After a crash it can be one state behind, or list as "
            "applying a transaction that stopped before it changed anything, until the next "
            "command that changes the host."
        )
        for result in results:
            result.detail += "\n" + note
    return results


def _result(status, title, detail, advice=None, action=None, note=False):
    return hostcheck.CheckResult(
        "setup-transactions", status, title, detail, advice, action, note=note
    )


def _still_works_text(entries):
    """What an unfinished change does not block"""
    commands = ", ".join(txn.usable_exits(entries))
    if not commands:
        return _("Only the hugepages commands work until this change is undone.")
    return _("Only %(commands)s and the hugepages commands work until this change is undone.") % {
        "commands": commands
    }


def _problem(entry, entries):
    """An ERROR for a transaction that blocks other changes, or None"""
    names = {name: entry[name] for name in ("txid", "operation", "state")}
    if entry["state"] in txn.OPEN_STATES:
        running = _("If bluevm-host is still running, wait until it has finished.")
        return _result(
            hostcheck.STATUS_ERROR,
            _("Unfinished change %(txid)s (%(operation)s, %(state)s)") % names,
            _still_works_text(entries) + " " + running,
            _(
                "Run 'sudo bluevm-host rollback %(txid)s', or after a repair by hand "
                "'sudo bluevm-host rollback %(txid)s --abandon'."
            )
            % names,
            action="rollback",
        )
    if entry["state"] == "invalid":
        return _result(
            hostcheck.STATUS_ERROR,
            _("Unreadable record %(txid)s") % names,
            entry.get("error") or _("bluevm-host cannot tell what this transaction changed."),
            _("Run 'sudo bluevm-host rollback %(txid)s --abandon'.") % names,
        )
    return None


def _restart(entry):
    """The WARNING for a change or a rollback that waits for a restart"""
    names = {name: entry[name] for name in ("txid", "operation")}
    if entry["state"] == "applied":
        title = _("Restart to apply %(operation)s") % names
    else:
        title = _("Restart to apply the rollback of %(txid)s (%(operation)s)") % names
    detail = _("%(txid)s changed the host at %(time)s, after the last start of the computer.") % {
        "txid": entry["txid"],
        "time": txn.last_change(entry),
    }
    return _result(hostcheck.STATUS_WARNING, title, detail, _("Restart the computer."))


def _closed(entry):
    """An INFO for a transaction without a record, or None"""
    names = {"txid": entry["txid"]}
    if entry["state"] == "interrupted":
        title = _("%(txid)s stopped before it changed anything") % names
        return _result(hostcheck.STATUS_INFO, title, _("There is nothing to undo."), note=True)
    if entry["state"] == "lost":
        title = _("The record of %(txid)s is missing") % names
        return _result(hostcheck.STATUS_INFO, title, txn.removal_guide_text())
    return None
