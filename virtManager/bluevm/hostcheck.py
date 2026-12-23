# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
Host Check page of the blueVM window (ui/bluevm-hostcheck.ui).

virtinst.bluevm.hostcheck does the checking. This page runs it in a worker
thread and lists the results. run_host_checks() follows the local-host
policy: it reads host files only for a local connection that is not a test
driver.

For such a connection "bluevm-host check" adds the setup checks. A normal
user cannot read all that they need, so the page offers one run as root. A
result that names a command of bluevm-host gets a "Fix..." button, which
opens the dialog of hostsetup.py.

The status names and the summary line come from virtinst.bluevm.hostcheck
(status_text(), summarize()). The module-level functions here that do not
use Gtk build the other texts of the page and need no display;
tests/test_bluevm_ui.py tests them.
"""

import collections
import re

from gi.repository import Gtk
from gi.repository import Pango

from virtinst import log
from virtinst import xmlutil
from virtinst.bluevm import hostcheck
from virtinst.bluevm import hostclient
from virtinst.bluevm import hostcli
from virtinst.bluevm import hostfs
from virtinst.bluevm import txn
from virtinst.bluevm.hostcheck import status_text, summarize
from virtinst.bluevm.hostrun import printable

from ..baseclass import vmmGObjectUI

# Icon names for each status, preferred name first. The other names are for
# icon themes that lack the first one: Adwaita 45 and later has no
# emblem-default, for example.
_STATUS_ICONS = {
    hostcheck.STATUS_OK: ("emblem-default", "object-select-symbolic"),
    hostcheck.STATUS_WARNING: ("dialog-warning", "dialog-warning-symbolic"),
    hostcheck.STATUS_ERROR: ("dialog-error", "dialog-error-symbolic"),
    hostcheck.STATUS_INFO: ("dialog-information", "dialog-information-symbolic"),
}

# A command of bluevm-host that a result offers, and its arguments
Fix = collections.namedtuple("Fix", "command args")

# What a run found: the CheckResult list, whether the connection is the local
# host, and whether root would see more
_Found = collections.namedtuple("_Found", "results local needs_root")


def choose_icon_name(status, has_icon):
    """
    Icon name for a hostcheck.STATUS_* value: the first of its names for
    which ``has_icon(name)`` is true, else the preferred name. Unknown
    statuses get the STATUS_INFO icons.
    """
    names = _STATUS_ICONS.get(status, _STATUS_ICONS[hostcheck.STATUS_INFO])
    for name in names:
        if has_icon(name):
            return name
    return names[0]


def status_icon_name(status):
    """choose_icon_name() for the icon theme of the default screen."""
    return choose_icon_name(status, Gtk.IconTheme.get_default().has_icon)


def _advice_text(result):
    """'How to fix: ...' for a result with advice, else None."""
    return hostcheck.advice_text(result)


def result_markup(result):
    """Pango markup for the detail and the advice of a hostcheck.CheckResult."""
    markup = xmlutil.xml_escape(result.detail or "")
    advice = _advice_text(result)
    if advice:
        markup += "\n<i>%s</i>" % xmlutil.xml_escape(advice)
    return markup


def accessible_name(result):
    """Accessible name of the row of a result: its status and title."""
    return _("%(status)s: %(title)s") % {
        "status": status_text(result.status),
        "title": result.title,
    }


def accessible_description(result):
    """Accessible description of the row of a result: its detail and advice."""
    return "\n".join(text for text in (result.detail, _advice_text(result)) if text)


def fix_for(result):
    """
    The Fix that the page offers for a hostcheck.CheckResult, or None:
    hostclient.GUI_ACTIONS has the commands that the GUI may run
    """
    # A note is a complete answer, no problem
    if result.note or not hostclient.GUI_ACTIONS.get(result.action):
        return None
    if result.action == "rollback":
        # Only the texts name the transaction. Without exactly one there is no
        # button: a guess could undo another change.
        words = re.findall(r"[0-9A-Za-z-]+", "%s %s" % (result.title, result.advice))
        txids = {word for word in words if txn.is_txid(word)}
        return Fix("rollback", list(txids)) if len(txids) == 1 else None
    if result.action == "setup-vfio":
        # gpu-binding:<PCI address>
        return Fix("setup-vfio", ["--gpu", result.check_id.partition(":")[2]])
    return Fix(result.action, [])


def inactive_text(connecting):
    """Status line text while the connection is not active."""
    if connecting:
        return _("Connecting... The Host Check runs when the connection is active.")
    return _(
        "The connection is not active. Connect it in the main window to run the Host Check, and "
        "enter the password within 30 seconds when a window asks for it."
    )


def _wrap_label(label):
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)


def _build_fix_button(result):
    """The button for the Fix of a result"""
    button = Gtk.Button.new_with_label(_("Fix..."))
    button.set_valign(Gtk.Align.CENTER)
    # Several rows can have one
    button.get_accessible().set_name(_("Fix: %(title)s") % {"title": result.title})
    return button


def _build_row(result, button=None):
    """A GtkListBoxRow that shows one hostcheck.CheckResult, with ``button`` at its end."""
    status_name = status_text(result.status)
    icon = Gtk.Image.new_from_icon_name(status_icon_name(result.status), Gtk.IconSize.LARGE_TOOLBAR)
    icon.set_valign(Gtk.Align.START)
    icon.set_tooltip_text(status_name)
    icon.get_accessible().set_name(status_name)

    title = Gtk.Label()
    title.set_markup("<b>%s</b>" % xmlutil.xml_escape(result.title))
    _wrap_label(title)

    # Selectable, so that advice such as a modprobe option can be copied
    text = Gtk.Label()
    text.set_markup(result_markup(result))
    text.set_selectable(True)
    _wrap_label(text)

    textbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    textbox.pack_start(title, False, False, 0)
    textbox.pack_start(text, False, False, 0)

    box = Gtk.Box(spacing=12)
    box.set_border_width(6)
    box.pack_start(icon, False, False, 0)
    box.pack_start(textbox, True, True, 0)
    if button is not None:
        box.pack_start(button, False, False, 0)

    row = Gtk.ListBoxRow()
    row.set_name(result.check_id)
    row.set_activatable(False)
    row.set_selectable(False)
    # A screen reader announces the status and title of a focused row and
    # reads the detail and advice as its description
    accessible = row.get_accessible()
    accessible.set_name(accessible_name(result))
    accessible.set_description(accessible_description(result))
    row.add(box)
    row.show_all()
    return row


def _list_header_cb(row, before, *ignore):
    """Separator line between two rows of the result list."""
    if before is None:
        row.set_header(None)
    elif row.get_header() is None:
        separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        separator.show()
        row.set_header(separator)


##############
# The checks #
##############


def _printable_result(result):
    """
    ``result`` with everything escaped that is not printable: bluevm-host
    hands over texts as they are, and a control character breaks the markup
    of a row
    """
    title, detail, advice = (
        "\n".join(printable(line) for line in hostcli.text_lines(text))
        for text in (result.title, result.detail, result.advice)
    )
    return hostcheck.CheckResult(
        result.check_id, result.status, title, detail, advice, result.action, result.note
    )


def _setup_checks(as_root):
    """
    (results, complete) of "bluevm-host check": the setup checks alone, or
    with ``as_root`` every check, also those that need libvirt. ``complete``
    is False when it could not read what only root can read.
    HelperUnavailable, with the reason, when there are no results.
    """
    args = [] if as_root else ["--setup-only"]
    result = hostclient.preview("check", args, privileged=as_root)
    if result.message:
        raise hostclient.HelperUnavailable(result.message)
    results = [_printable_result(each) for each in hostclient.check_results(result.data)]
    return results, result.data["complete_view"]


def _no_setup_checks(error):
    """The result in place of the setup checks that ``error`` prevented"""
    return hostcheck.CheckResult(
        "setup-checks",
        hostcheck.STATUS_INFO,
        _("Setup checks"),
        _("bluevm-host did not check what it can set up on this computer: %s")
        % printable(str(error) or type(error).__name__),
    )


def _check_host(backend, as_root):
    """
    Check the host of ``backend``: the _Found. bluevm-host goes first, so
    that a password window opens at once. Without its results only a run
    ``as_root`` fails, because it was started for them.
    """
    local = hostfs.local_hostfs(backend) is not None
    setup, complete = [], True
    if local:
        try:
            setup, complete = _setup_checks(as_root)
        except Exception as e:
            if as_root:
                raise
            if not isinstance(e, hostclient.HelperUnavailable):
                log.exception("The setup checks failed")
            setup = [_no_setup_checks(e)]
    results = hostcheck.run_host_checks(backend)
    if local:
        # Root made the same host checks once more
        own = {result.check_id for result in results}
        results = results + [result for result in setup if result.check_id not in own]
    return _Found(results, local, not complete)


class vmmBlueVMHostCheck(vmmGObjectUI):
    """
    Host Check page, embedded in the blueVM window ``topwin``: lists the
    results of virtinst.bluevm.hostcheck.run_host_checks() for ``conn`` (a
    vmmConnection), and for the local host those of bluevm-host. The owner
    packs ``top_box`` and calls run_checks().
    """

    def __init__(self, conn, topwin):
        vmmGObjectUI.__init__(self, "bluevm-hostcheck.ui", None, topwin=topwin)
        self.conn = conn
        self.top_box = self.widget("hostcheck-top-box")

        # The CheckResult list on display, or None
        self._results = None
        # Every run gets a new generation. Results of an older one are dropped.
        self._generation = 0
        self._worker_running = False
        # run_checks() was called while a worker was still running
        self._run_pending = False
        self._conn_was_active = self.conn.is_active()
        # The dialog of the Fix buttons, made when first used
        self._hostsetup = None

        self.builder.connect_signals(
            {
                "on_hostcheck_run_clicked": self._run_clicked_cb,
                "on_hostcheck_root_run_clicked": self._root_run_clicked_cb,
            }
        )
        self.widget("hostcheck-list").set_header_func(_list_header_cb, None)
        self.conn.connect("state-changed", self._conn_state_changed_cb)

        if not self._conn_was_active:
            self._show_inactive()

    def _cleanup(self):
        if self._hostsetup is not None:
            self._hostsetup.cleanup()
            self._hostsetup = None
        self.conn.disconnect_by_obj(self)
        self.conn = None
        self.top_box = None
        self._results = None

    ##############
    # Public API #
    ##############

    def run_checks(self):
        """
        Run the Host Check in a worker thread and list the results. When the
        connection is not active, say so instead.
        """
        if not self.conn.is_active():
            self._show_inactive()
            return

        self._clear_results()
        self._set_status(None, _("Checking the host..."))
        self._set_busy(True)
        if self._worker_running:
            # Run again when the running worker returns
            self._run_pending = True
            return
        self._start_worker(as_root=False)

    ###########
    # Helpers #
    ###########

    def _set_busy(self, busy):
        spinner = self.widget("hostcheck-spinner")
        spinner.set_visible(busy)
        if busy:
            spinner.start()
        else:
            spinner.stop()
        self.widget("hostcheck-run").set_sensitive(not busy and self.conn.is_active())
        # No second password window, and no Fix for results that are being
        # replaced
        self.widget("hostcheck-root-run").set_sensitive(not busy)
        self.widget("hostcheck-list").set_sensitive(not busy)

    def _set_status(self, status, text):
        """Status line below the list: an icon for ``status`` (None: no icon) and text."""
        icon = self.widget("hostcheck-status-icon")
        if status:
            icon.set_from_icon_name(status_icon_name(status), Gtk.IconSize.LARGE_TOOLBAR)
        icon.set_visible(bool(status))
        self.widget("hostcheck-status").set_text(text)

    def _clear_results(self):
        self._results = None
        for row in self.widget("hostcheck-list").get_children():
            row.destroy()
        self.widget("hostcheck-root-box").set_visible(False)

    def _show_results(self, results, local=False, needs_root=False):
        self._clear_results()
        self._results = results
        resultlist = self.widget("hostcheck-list")
        for result in results:
            fix = fix_for(result) if local else None
            button = None
            if fix is not None:
                button = _build_fix_button(result)
                button.connect("clicked", self._fix_clicked_cb, fix)
            resultlist.add(_build_row(result, button))
        self.widget("hostcheck-root-box").set_visible(needs_root)
        self._set_status(*summarize(results))

    def _show_inactive(self):
        # Drop the results of a worker that is still running
        self._generation += 1
        self._run_pending = False
        self._clear_results()
        self._set_busy(False)
        self._set_status(hostcheck.STATUS_INFO, inactive_text(self.conn.is_connecting()))

    ##########
    # Worker #
    ##########

    def _start_worker(self, as_root):
        self._generation += 1
        self._worker_running = True
        log.debug("Starting blueVM Host Check for %s, as root: %s", self.conn.get_uri(), as_root)
        self._start_thread(
            target=self._checks_thread,
            name="blueVM Host Check",
            args=[self.conn.get_backend(), self._generation, as_root],
        )

    def _checks_thread(self, backend, generation, as_root):
        found = None
        problem = None
        try:
            found = _check_host(backend, as_root)
        except hostclient.HelperUnavailable as e:
            # Such as a password window that the user cancelled
            problem = printable(e)
        except Exception as e:
            log.exception("blueVM Host Check failed")
            problem = _("The Host Check failed: %s") % e
        self.idle_add(self._checks_done_cb, generation, found, problem)

    def _checks_done_cb(self, generation, found, problem):
        self._worker_running = False
        if self.conn is None:
            # The page was cleaned up while the worker ran
            return False
        if self._run_pending:
            self._run_pending = False
            self.run_checks()
            return False
        if generation != self._generation:
            return False

        self._set_busy(False)
        if found is not None:
            log.debug("blueVM Host Check results: %s", found.results)
            self._show_results(found.results, found.local, found.needs_root)
        elif self._results is None:
            self._set_status(hostcheck.STATUS_ERROR, problem)
        else:
            # A run as root keeps the results of the one before until it has its own
            status, summary = summarize(self._results)
            self._set_status(status, "%s\n%s" % (problem, summary))
        return False

    ################
    # UI listeners #
    ################

    def _run_clicked_cb(self, src_ignore):
        # The connection caches the host capabilities: fetch them again, the
        # host may have changed since the connection was opened
        self.conn.invalidate_caps()
        self.run_checks()

    def _root_run_clicked_cb(self, src_ignore):
        # The results stay: they are still right when the user cancels
        self._set_status(
            None,
            _(
                "Enter the administrator password in the window that opens, or cancel that "
                "window. The check only reads."
            ),
        )
        self._set_busy(True)
        self._start_worker(as_root=True)

    def _fix_clicked_cb(self, src_ignore, fix):
        from .hostsetup import vmmBlueVMHostSetup

        if self._hostsetup is None:
            self._hostsetup = vmmBlueVMHostSetup(self.run_checks)
        self._hostsetup.show(self.topwin, fix)

    def _conn_state_changed_cb(self, conn_ignore):
        active = self.conn.is_active()
        was_active = self._conn_was_active
        self._conn_was_active = active
        if not active:
            # Disconnected or connecting: the status line says which
            self._show_inactive()
        elif not was_active and self.is_visible():
            self.run_checks()
