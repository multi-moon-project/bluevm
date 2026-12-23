# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The dialog behind the "Fix..." buttons of the Host Check page
(ui/bluevm-hostsetup.ui).

It shows what a command of bluevm-host would change on this computer, and
lets bluevm-host make the change as root after Apply. virtinst.bluevm.hostclient
runs bluevm-host, in a worker thread: first the dry run, whose plan the
dialog shows in full, then the change with the digest of that plan. When the
plan is another one by then, nothing changes, and the dialog shows the new
plan and asks again. A rollback is offered for an unfinished change only: when
bluevm-host has finished that change by then, the dialog offers no rollback.

Nothing here can end bluevm-host while it runs as root. Until it has ended,
the dialog stays open and has no Cancel.

The module-level functions do not use Gtk. They run bluevm-host and turn
what it answers into an Answer; tests/test_bluevm_ui.py tests them.

docs/rancangan/FASE4-BLUEVM-HOST.md, section 9.3, has the design.
"""

import dataclasses
import typing

from gi.repository import Gtk

from virtinst import log
from virtinst.bluevm import hostcheck
from virtinst.bluevm import hostclient
from virtinst.bluevm import hostcli
from virtinst.bluevm import txn
from virtinst.bluevm.hostcheck import status_text
from virtinst.bluevm.hostfs import HostFS
from virtinst.bluevm.hostrun import printable

from ..baseclass import vmmGObjectUI
from ..engine import vmmEngine
from .hostcheck import status_icon_name


@dataclasses.dataclass
class Answer:
    """
    What the dialog shows: ``message`` with the icon of ``status`` (a
    hostcheck.STATUS_* value or None), and the long ``text`` below it.
    """

    status: typing.Optional[str]
    message: str
    text: str = ""
    # The plan that Apply makes, the "plan" field of an answer. None: no Apply.
    plan: typing.Optional[dict] = None
    # The change takes effect after a restart of the computer
    restart: bool = False
    # Nothing has started: the user can click the same button again, or
    # without a plan ask for one
    again: bool = False
    # The results of the page are old: Apply has reached bluevm-host, or the
    # answer contradicts them
    ran: bool = False


############################
# What a Fix does, in text #
############################


def needs_root(fix):
    """
    Whether the plan of ``fix`` is read as root. Nobody else can read a
    record, or the boot images that setup-vfio warns about.
    """
    return fix.command in ("rollback", "setup-vfio")


def describe(fix):
    """(title, text) of a Fix of the Host Check page: what it does, and what to know before"""
    target = fix.args[-1] if fix.args else ""
    return {
        "install-hooks": (
            _("Install the hook of blueVM"),
            _(
                "libvirt runs this hook as root whenever a VM starts or stops. For the VMs of "
                "blueVM it checks that the host can spare their devices, and reserves and frees "
                "their huge pages. Do not start a VM until the installation has finished."
            ),
        ),
        "rollback": (
            _("Undo an unfinished change"),
            _(
                "The change %(txid)s was not finished when the Host Check looked. If bluevm-host "
                "is still running, wait until it has finished. If it was interrupted, this undoes "
                "what it has changed. Until then bluevm-host makes no other change."
            )
            % {"txid": target},
        ),
        "setup-iommu": (
            _("Turn on the IOMMU"),
            _(
                "A VM can use a graphics card only while the IOMMU is on. This changes the kernel "
                "arguments of the boot entries, so that it is on after the next restart."
            ),
        ),
        "setup-vfio": (
            _("Keep a graphics card for VMs"),
            _(
                "After the next restart the driver vfio-pci holds the graphics card %(address)s: "
                "VMs can use it, and the host cannot. This builds the images again that the "
                "computer starts from."
            )
            % {"address": target},
        ),
    }[fix.command]


def _clean(text):
    """A text of bluevm-host with everything escaped that is not printable, line by line"""
    return "\n".join(printable(line) for line in hostcli.text_lines(text))


def plan_text(plan):
    """
    The "plan" field of an answer in full, as "bluevm-host --dry-run" prints
    it. The warnings come first here, because the text may need scrolling,
    and the digest is left out: Apply compares it.
    """
    blocks = []
    for refusal in plan["refusals"]:
        text = _("Refused (%(code)s): %(message)s") % {
            "code": refusal["code"],
            "message": printable(refusal["message"]),
        }
        if refusal["advice"]:
            text += "\n  " + _("How to fix: %s") % printable(refusal["advice"])
        blocks.append(text)
    if blocks:
        return "\n\n".join(blocks)

    blocks += [_("Warning: %s") % printable(warning) for warning in plan["warnings"]]
    for change in plan["changes"]:
        lines = [printable(change["summary"])]
        for text in [change["diff"]] + change["details"]:
            lines += ["    " + printable(line) for line in hostcli.text_lines(text)]
        blocks.append("\n".join(lines))
    blocks += [printable(note) for note in plan["notes"]]
    return "\n\n".join(blocks)


def _result_text(outcome):
    """The messages and the manual steps of the "result" field of an answer"""
    messages = [printable(message) for message in outcome["messages"]]
    steps = ["  " + printable(step) for step in outcome["manual_steps"]]
    if any(step.endswith(" --abandon") for step in steps):
        # Before this command closes the record, something has to be repaired
        # by hand, and only a message says so: the order of the terminal
        messages += steps
    elif steps:
        # The last message introduces the commands. What has to be done comes
        # first, then what happened.
        messages = messages[-1:] + steps + [""] + messages[:-1]
    return "\n".join(messages)


###############################
# What bluevm-host has to say #
###############################


def ask_first(fix):
    """The Answer that explains the password windows before the first one opens"""
    reason = {
        "rollback": _("Only root can read what has to be undone."),
        "setup-vfio": _("Only root can read the images that the computer starts from."),
    }[fix.command]
    passwords = _(
        "blueVM asks for the administrator password twice: now to show the changes, which "
        "changes nothing, and again after you click Apply."
    )
    return Answer(hostcheck.STATUS_INFO, reason + " " + passwords, again=True)


def read_plan(fix):
    """Ask bluevm-host what ``fix`` would change, and return the Answer. Nothing changes."""
    try:
        result = hostclient.preview(fix.command, fix.args, privileged=needs_root(fix))
        problem = result.message
        if not problem:
            return _preview_answer(fix, result.data)
    except hostclient.HelperUnavailable as e:
        problem = str(e)
    except Exception as e:
        log.exception("Reading the plan of bluevm-host %s failed", fix.command)
        problem = str(e) or type(e).__name__
    return _nothing_changed(problem, again=needs_root(fix))


def make_change(fix, plan):
    """
    Have bluevm-host make the changes of ``plan``, which the user has seen,
    and return the Answer.
    """
    try:
        result = hostclient.apply(fix.command, fix.args, plan["digest"])
        if result.cancelled or result.not_authorized:
            return _nothing_changed(result.message, plan, again=True)
        return _change_answer(fix, result, plan)
    except hostclient.HelperUnavailable as e:
        return _nothing_changed(str(e), plan, again=True)
    except Exception as e:
        # Also the PermissionError of a lost answer
        log.exception("The answer of bluevm-host %s is lost", fix.command)
        return _unknown(str(e) or type(e).__name__)


def _nothing_changed(problem, plan=None, again=False):
    """bluevm-host did not start, or gave no plan; ``plan`` can be tried again"""
    message = "\n".join([_clean(problem), _("Nothing was changed.")])
    text = plan_text(plan) if plan else ""
    return Answer(hostcheck.STATUS_WARNING, message, text, plan=plan, again=again)


def _unknown(problem):
    """No answer says how the change ended"""
    hint = _(
        "Before you do anything else, run this command in a terminal. It lists the changes and "
        "how each one ended:"
    )
    blocks = [_clean(problem), hint + "\n  sudo bluevm-host history"]
    return Answer(
        hostcheck.STATUS_ERROR,
        _("blueVM does not know whether anything was changed."),
        "\n\n".join(block for block in blocks if block),
        ran=True,
    )


def _plan_answer(plan):
    """The Answer that shows a plan, with Apply unless there is nothing that it could do"""
    text = plan_text(plan)
    if plan["refusals"]:
        message = _("bluevm-host cannot make this change now. Nothing was changed.")
        return Answer(hostcheck.STATUS_ERROR, message, text)
    # A rollback without changes still has a record to close
    if not plan["changes"] and plan["operation"] != "rollback":
        return Answer(hostcheck.STATUS_OK, _("There is nothing to do."), text)
    status = hostcheck.STATUS_WARNING if plan["warnings"] else hostcheck.STATUS_INFO
    message = _("Nothing has changed yet. Read what Apply does to this computer:")
    return Answer(status, message, text, plan=plan)


def _finished_answer(fix, outcome):
    """
    The Answer when the change that ``fix`` would undo is completed by now, or
    None. The Host Check offers to undo only an unfinished change: nobody has
    asked to undo this one.
    """
    if fix.command != "rollback" or not outcome or outcome["state"] != "applied":
        return None
    message = _("bluevm-host has finished this change in the meantime. There is nothing to undo.")
    # With a correct journal the command would offer to undo the change
    text = _correct_list_text(fix) if _listed_as_open(fix.args[-1]) else ""
    return Answer(hostcheck.STATUS_OK, message, text, ran=True)


def _listed_as_open(txid):
    """
    Whether the journal, which the Host Check page reads, still has ``txid``
    as unfinished: the computer went off before bluevm-host wrote it, for
    example, and no dry run corrects it.
    """
    try:
        entries = hostclient.read_history(HostFS())
    except txn.JournalUnreadable as e:
        log.debug("No unfinished change can be seen: %s", e)
        return False
    return any(entry["txid"] == txid and entry["state"] in txn.OPEN_STATES for entry in entries)


def _correct_list_text(fix):
    """What helps when the page still lists a change that no longer has to be undone"""
    hint = _(
        "If the Host Check still lists this change as unfinished, run this command in a "
        "terminal. It corrects the list and changes nothing else:"
    )
    return "%s\n  sudo bluevm-host rollback %s" % (hint, fix.args[-1])


def _preview_answer(fix, data):
    """The Answer for the JSON of a dry run that ended without an error"""
    plan, outcome = data["plan"], data["result"]
    if fix.command != "rollback":
        return _plan_answer(plan)
    answer = _finished_answer(fix, outcome)
    if answer is not None:
        return answer
    if plan is not None:
        answer = _plan_answer(plan)
    else:
        message = _("There is nothing left to undo.")
        answer = Answer(hostcheck.STATUS_OK, message, _result_text(outcome))
    if plan is None or outcome["state"] is None:
        # No record is left to undo, and the journal may not say so yet
        answer.text += "\n\n" + _correct_list_text(fix)
        answer.ran = True
    return answer


def _change_answer(fix, result, shown):
    """The Answer for a HelperResult of Apply. ``shown`` is the plan that the user confirmed."""
    data = result.data or {}
    # An unexpected error has neither
    plan, outcome = data.get("plan"), data.get("result")
    code = result.exit_code
    finished = _finished_answer(fix, outcome)
    if finished is not None:
        return finished
    if plan is not None and code in (hostcli.EXIT_REFUSED, hostcli.EXIT_PLAN_CHANGED):
        # Another plan than the one that the user confirmed
        answer = _plan_answer(plan)
        if answer.plan is not None:
            answer.status = hostcheck.STATUS_WARNING
            answer.message = _(
                "The plan has changed since you read it, so nothing was changed. Read the new "
                "plan before you click Apply again."
            )
        answer.ran = True
        return answer
    if code == hostcli.EXIT_OK and (plan or outcome):
        return _done_answer(plan, outcome, shown)
    if outcome is None:
        return _unknown(result.message)

    text = _result_text(outcome)
    if code == hostcli.EXIT_BUSY:
        # The user can try again when the other one has finished. That one may
        # work on the change that a rollback undoes: its plan is read again.
        answer = Answer(hostcheck.STATUS_WARNING, text, again=True, ran=True)
        if fix.command != "rollback":
            answer.text, answer.plan = plan_text(shown), shown
        return answer
    if code == hostcli.EXIT_FAILED_RESTORED:
        message = _("This did not work. Everything is as it was before you clicked Apply.")
        return Answer(hostcheck.STATUS_WARNING, message, text, ran=True)
    if code == hostcli.EXIT_RESTORE_INCOMPLETE:
        # Something is not as it was, or only the record could not be closed
        message = _("This is not finished. Run the commands below in a terminal, in this order.")
        return Answer(hostcheck.STATUS_ERROR, message, text, ran=True)
    return _unknown(result.message or text)


def _done_answer(plan, outcome, shown):
    """The Answer for exit status 0 of Apply, which alone does not say that anything changed"""
    messages = {
        "applied": _("The change was made."),
        "rolled-back": _("The change is undone."),
    }
    message = messages.get(outcome["state"]) if outcome else None
    if message is None:
        text = _result_text(outcome) if outcome else _clean("\n".join(plan["notes"]))
        return Answer(hostcheck.STATUS_INFO, _("There was nothing to do."), text, ran=True)
    if not plan:
        return Answer(hostcheck.STATUS_OK, message, _result_text(outcome), ran=True)
    # Root can find more than the user whose plan was on display, and the
    # digest covers neither warnings nor notes
    seen = shown["warnings"] + shown["notes"] + outcome["messages"]
    warnings = [printable(each) for each in plan["warnings"] if each not in seen]
    notes = [printable(each) for each in plan["notes"] if each not in seen]
    blocks = [_("Warning: %s") % each for each in warnings] + [_result_text(outcome)] + notes
    return Answer(
        hostcheck.STATUS_WARNING if warnings else hostcheck.STATUS_OK,
        message,
        "\n\n".join(blocks),
        restart=plan["reboot_required"],
        ran=True,
    )


##############
# The dialog #
##############


class vmmBlueVMHostSetup(vmmGObjectUI):
    """
    The dialog that shows what a Fix of the Host Check page changes and has
    bluevm-host make the change. ``on_ran()`` is called when the results of
    the page are old: after each Apply that reached bluevm-host, however it
    ended, and when an answer shows that the host is another one by now.
    """

    def __init__(self, on_ran):
        vmmGObjectUI.__init__(self, "bluevm-hostsetup.ui", "vmm-bluevm-hostsetup")
        self._on_ran = on_ran
        self._fix = None
        # The plan that Apply would make, and the long text on display
        self._plan = None
        self._text = None
        # Every show() starts a new generation. The Answer of a worker of an older
        # one is dropped.
        self._generation = 0
        # bluevm-host runs through pkexec, or pkexec still asks for the password
        self._as_root = False

        self.builder.connect_signals(
            {
                "on_vmm_bluevm_hostsetup_delete_event": self.close,
                "on_hostsetup_cancel_clicked": self.close,
                "on_hostsetup_show_clicked": self._show_clicked_cb,
                "on_hostsetup_apply_clicked": self._apply_clicked_cb,
            }
        )
        self.bind_escape_key_close()

    #######################
    # Standard UI methods #
    #######################

    def show(self, parent, fix):
        """Show what ``fix`` would change, above the window ``parent``"""
        if self._as_root:
            # It still belongs to the change that runs
            self.topwin.present()
            return
        log.debug("Showing the host setup dialog for %s", fix)
        # A worker may still read the plan of the previous Fix: the user closed
        # the dialog, or assistive technology clicked behind the modal window
        self._generation += 1
        self._fix = fix
        title, text = describe(fix)
        self.widget("hostsetup-title").set_text(title)
        self.widget("hostsetup-summary").set_text(text)
        if needs_root(fix):
            self._show_answer(ask_first(fix))
        else:
            self._read_plan()
        self.topwin.set_transient_for(parent)
        self.topwin.present()

    def close(self, ignore1=None, ignore2=None):
        # Also the delete-event handler: GTK destroys the window when it
        # returns a false value
        if self._as_root:
            # A change that runs behind a closed dialog would look cancelled
            return 1
        log.debug("Closing the host setup dialog")
        self.topwin.hide()
        return 1

    def _cleanup(self):
        self._on_ran = None
        self._fix = None
        self._plan = None

    ###########
    # Display #
    ###########

    def _show_answer(self, answer, busy=False):
        """
        Show an Answer. ``busy``: a worker runs, and the buttons wait for its
        Answer; only Cancel can be clicked, and not while root works.
        """
        self._plan = None if busy else answer.plan

        spinner = self.widget("hostsetup-spinner")
        spinner.set_visible(busy)
        if busy:
            spinner.start()
        else:
            spinner.stop()
        icon = self.widget("hostsetup-icon")
        icon.set_visible(bool(answer.status))
        if answer.status:
            icon.set_from_icon_name(status_icon_name(answer.status), Gtk.IconSize.LARGE_TOOLBAR)
            icon.get_accessible().set_name(status_text(answer.status))
        self.widget("hostsetup-status").set_text(answer.message)

        if answer.text != self._text:
            # The same text stays where the user has scrolled it
            self._text = answer.text
            textbuffer = self.widget("hostsetup-buffer")
            textbuffer.set_text(answer.text)
            # The keyboard starts at the first line, not at the end
            textbuffer.place_cursor(textbuffer.get_start_iter())
            self.widget("hostsetup-vadjustment").set_value(0)
        self.widget("hostsetup-scroll").set_visible(bool(answer.text))

        self.widget("hostsetup-apply-note").set_visible(answer.plan is not None)
        self.widget("hostsetup-restart").set_visible(answer.restart)

        show = self.widget("hostsetup-show")
        show.set_visible(answer.again and answer.plan is None)
        show.set_sensitive(not busy)
        apply = self.widget("hostsetup-apply")
        apply.set_visible(answer.plan is not None)
        apply.set_sensitive(not busy)
        cancel = self.widget("hostsetup-cancel")
        # Nothing is left to cancel when there is nothing to click
        ended = not busy and answer.plan is None and not answer.again
        cancel.set_label(_("_Close") if ended else _("_Cancel"))
        cancel.set_sensitive(not self._as_root)
        self.topwin.set_deletable(not self._as_root)
        # Enter does nothing in the text, and changes nothing on Cancel. The
        # user may still press it after the password.
        self.topwin.set_focus(self.widget("hostsetup-text") if answer.text else cancel)

    ##########
    # Worker #
    ##########

    def _read_plan(self):
        as_root = needs_root(self._fix)
        if as_root:
            message = _(
                "Enter the administrator password in the window that opens, or cancel that "
                "window. bluevm-host only reads now."
            )
        else:
            message = _("Reading what has to be changed...")
        self._start_worker(as_root, Answer(None, message, again=as_root), read_plan, self._fix)

    def _start_worker(self, as_root, meanwhile, func, *args):
        """
        Show the Answer ``meanwhile`` while func(*args) runs in a thread, then
        the Answer that it returns
        """
        self._as_root = as_root
        self._show_answer(meanwhile, busy=True)
        if as_root:
            # The app exits when no window is left: not while root works for it
            vmmEngine.get_instance().increment_window_counter()
        self._start_thread(
            target=self._worker_thread,
            name="blueVM Host Setup",
            args=[self._generation, as_root, func, args],
        )

    def _worker_thread(self, generation, as_root, func, args):
        self.idle_add(self._worker_done_cb, generation, as_root, func(*args))

    def _worker_done_cb(self, generation, as_root, answer):
        engine = vmmEngine.get_instance()
        try:
            self._finish_worker(generation, as_root, answer)
        finally:
            if as_root:
                engine.decrement_window_counter()
        return False

    def _finish_worker(self, generation, as_root, answer):
        if self._fix is None:
            # The dialog was cleaned up while the worker ran
            return
        if as_root:
            self._as_root = False
        if generation != self._generation:
            return
        self._show_answer(answer)
        if answer.ran:
            self._on_ran()

    ################
    # UI listeners #
    ################

    def _show_clicked_cb(self, src_ignore):
        self._read_plan()

    def _apply_clicked_cb(self, src_ignore):
        plan = self._plan
        message = _(
            "Enter the administrator password in the window that opens. Cancel that window to "
            "change nothing. Once the change runs, it cannot be cancelled, and it goes on when "
            "blueVM is closed."
        )
        self._start_worker(
            True, Answer(None, message, plan_text(plan), plan=plan), make_change, self._fix, plan
        )
