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

The status names and the summary line come from virtinst.bluevm.hostcheck
(status_text(), summarize()). The module-level functions here that do not
use Gtk build the other texts of the page and need no display;
tests/test_bluevm_ui.py tests them.
"""

from gi.repository import Gtk
from gi.repository import Pango

from virtinst import log
from virtinst import xmlutil
from virtinst.bluevm import hostcheck
from virtinst.bluevm.hostcheck import status_text, summarize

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


def inactive_text(connecting):
    """Status line text while the connection is not active."""
    if connecting:
        return _("Connecting... The Host Check runs when the connection is active.")
    return _("The connection is not active. Connect it in the main window to run the Host Check.")


def _wrap_label(label):
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)


def _build_row(result):
    """A GtkListBoxRow that shows one hostcheck.CheckResult."""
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


class vmmBlueVMHostCheck(vmmGObjectUI):
    """
    Host Check page, embedded in the blueVM window ``topwin``: lists the
    results of virtinst.bluevm.hostcheck.run_host_checks() for ``conn`` (a
    vmmConnection). The owner packs ``top_box`` and calls run_checks().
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

        self.builder.connect_signals({"on_hostcheck_run_clicked": self._run_clicked_cb})
        self.widget("hostcheck-list").set_header_func(_list_header_cb, None)
        self.conn.connect("state-changed", self._conn_state_changed_cb)

        if not self._conn_was_active:
            self._show_inactive()

    def _cleanup(self):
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

        self._generation += 1
        self._worker_running = True
        log.debug("Starting blueVM Host Check for %s", self.conn.get_uri())
        self._start_thread(
            target=self._checks_thread,
            name="blueVM Host Check",
            args=[self.conn.get_backend(), self._generation],
        )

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

    def _show_results(self, results):
        self._clear_results()
        self._results = results
        resultlist = self.widget("hostcheck-list")
        for result in results:
            resultlist.add(_build_row(result))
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

    def _checks_thread(self, backend, generation):
        results = None
        error = None
        try:
            results = hostcheck.run_host_checks(backend)
        except Exception as e:
            log.exception("blueVM Host Check failed")
            error = e
        self.idle_add(self._checks_done_cb, generation, results, error)

    def _checks_done_cb(self, generation, results, error):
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
        if error is not None:
            self._set_status(hostcheck.STATUS_ERROR, _("The Host Check failed: %s") % error)
            return False
        log.debug("blueVM Host Check results: %s", results)
        self._show_results(results)
        return False

    ################
    # UI listeners #
    ################

    def _run_clicked_cb(self, src_ignore):
        # The connection caches the host capabilities: fetch them again, the
        # host may have changed since the connection was opened
        self.conn.invalidate_caps()
        self.run_checks()

    def _conn_state_changed_cb(self, conn_ignore):
        active = self.conn.is_active()
        was_active = self._conn_was_active
        self._conn_was_active = active
        if not active:
            # Disconnected or connecting: the status line says which
            self._show_inactive()
        elif not was_active and self.is_visible():
            self.run_checks()
