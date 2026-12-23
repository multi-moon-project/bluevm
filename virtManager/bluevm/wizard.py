# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The setup wizard window (ui/bluevm-wizard.ui): one window per connection,
with five pages that end in Create.

virtinst.bluevm.wizard is the model: the host facts, the choices, the
checks of each page, the preview and Create. This window shows them, also a
problem about a field that has no widget here. What reads libvirt or the
host runs in a worker thread. Before Create the wizard changes nothing,
except the permissions of the folders that the user lets it open for QEMU.
It only has libvirt read the storage pools again (wizard.refresh_pools()).

The functions that a worker needs are called as module attributes, such as
wizard.check_page(), so that tests can replace them.
"""

import dataclasses
import os
import threading

from gi.repository import Gdk
from gi.repository import GLib
from gi.repository import Gtk
from gi.repository import Pango

from virtinst import log
from virtinst import xmlutil
from virtinst.bluevm import hostcheck
from virtinst.bluevm import wizard
from virtinst.bluevm.hostcheck import CheckResult, status_text, summarize
from virtinst.bluevm.plan import PROFILE_BALANCED, PROFILE_DEFAULT, PROFILE_VM_GIB
from virtinst.bluevm.profile import WIN11_MIN_MEMORY_GIB, looking_glass_shmem_mib

from ..asyncjob import vmmAsyncJob
from ..baseclass import vmmGObjectUI
from ..engine import vmmEngine
from ..error import vmmErrorDialog
from ..storagebrowse import _BrowseReasonMetadata, vmmStorageBrowser
from .hostcheck import accessible_description, accessible_name, result_markup, status_icon_name

# The largest custom memory size while the size of the host memory is unknown
_UNKNOWN_HOST_GIB = 256
# Where the user gets the ISO files
_WINDOWS_ISO_URL = "https://www.microsoft.com/software-download/windows11"
_VIRTIO_WIN_ISO_URL = (
    "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"
)

_MEMORY_BUTTONS = {
    PROFILE_DEFAULT: "mem-default",
    PROFILE_BALANCED: "mem-balanced",
    wizard.MEMORY_CUSTOM: "mem-custom",
}
# The widget that has the focus on a new page
_PAGE_FOCUS = {
    wizard.PAGE_HOST: "wizard-forward",
    wizard.PAGE_RESOURCES: "vm-name",
    wizard.PAGE_MEDIA: "iso-windows",
    wizard.PAGE_GPU: "wizard-forward",
    wizard.PAGE_SUMMARY: "page-summary",
}
# The widget that has the focus after an error about a WizardChoices field
_FIELD_FOCUS = {
    "name": "vm-name",
    "install_iso": "iso-windows",
    "virtio_win_iso": "iso-virtio",
    "disk_gib": "disk-size",
    "disk_path": "disk-path",
}
_ISO_FIELDS = ("install_iso", "virtio_win_iso")
# The order of the rows of a list
_STATUS_ORDER = (
    hostcheck.STATUS_ERROR,
    hostcheck.STATUS_WARNING,
    hostcheck.STATUS_INFO,
    hostcheck.STATUS_OK,
)
# The labels of a page that can show one of its problems already
_LIVE_LABELS = {
    wizard.PAGE_RESOURCES: ("mem-warnings", "cpu-warnings"),
    wizard.PAGE_MEDIA: ("iso-warnings", "disk-warnings", "disk-erase-note"),
    wizard.PAGE_GPU: ("gpu-readiness",),
}


def _page_title(page):
    return {
        wizard.PAGE_HOST: _("Host check"),
        wizard.PAGE_RESOURCES: _("Name, memory and CPU"),
        wizard.PAGE_MEDIA: _("Windows files and disk"),
        wizard.PAGE_GPU: _("GPU and display"),
        wizard.PAGE_SUMMARY: _("Summary"),
    }[page]


def _page_hint(page):
    """What to do after an error on ``page``"""
    return {
        wizard.PAGE_HOST: _("Fix this on the host, then click Check Again."),
        wizard.PAGE_RESOURCES: _(
            "Change the name, the memory or the CPU cores on this page, then click Forward again."
        ),
        wizard.PAGE_MEDIA: _(
            "Correct the files or the disk on this page, then click Forward again."
        ),
        wizard.PAGE_GPU: _("Change the GPU or the display on this page, then click Forward again."),
    }[page]


def _status_line(status, text):
    """``text`` with its status in words"""
    return _("%(status)s: %(title)s") % {"status": status_text(status), "title": text}


def _bullets(lines):
    return ["- %s" % line for line in lines]


def _errors(problems):
    return [problem for problem in problems if problem.severity == wizard.SEVERITY_ERROR]


def _problem_result(problem, with_page=False):
    """
    A wizard.Problem as a CheckResult for _build_row(). ``with_page`` names
    its page, for the summary.
    """
    error = problem.severity == wizard.SEVERITY_ERROR
    status = hostcheck.STATUS_ERROR if error else hostcheck.STATUS_WARNING
    if with_page:
        return CheckResult(problem.page, status, _page_title(problem.page), problem.message)
    return CheckResult(problem.page, status, problem.message, "")


def _gpu_text(gpu):
    return _("%(name)s at %(address)s") % {"name": gpu.name, "address": str(gpu.address)}


def _function_text(function):
    """One line about a FunctionInfo of a GPU"""
    names = {
        "address": str(function.address),
        "name": function.name,
        "driver": function.driver,
    }
    if function.driver is None:
        return _("%(address)s %(name)s, host driver unknown") % names
    if not function.driver:
        return _("%(address)s %(name)s, no host driver") % names
    return _("%(address)s %(name)s, host driver %(driver)s") % names


def _ignore_scroll_cb(src, event_ignore):
    """
    GTK changes a combo box when the mouse wheel passes over it. Somebody
    who scrolls the page must not change an answer.
    """
    src.stop_emission_by_name("scroll-event")
    return False


def _refresh_pool(conn, name):
    """
    Read the storage pool ``name`` of a vmmConnection again after blueVM made
    or deleted a volume, as upstream does after an installation. Without it
    virt-manager does not know the disk of the new VM, and its Delete dialog
    leaves that file behind. For idle_add().
    """
    try:
        conn.get_pool_by_name(name).refresh()
    except Exception:
        log.debug("Error refreshing the storage pool %s", name, exc_info=True)
    return False


def _wrap_label(label):
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)


def _build_row(result):
    """
    A GtkListBoxRow for a CheckResult or a provisioning.GateItem. A plain
    text is a CheckResult whose title is the text, without a detail.
    """
    icon = Gtk.Image.new_from_icon_name(status_icon_name(result.status), Gtk.IconSize.LARGE_TOOLBAR)
    icon.set_valign(Gtk.Align.START)
    icon.get_accessible().set_name(status_text(result.status))

    markup = xmlutil.xml_escape(accessible_name(result))
    detail = result_markup(result)
    if detail:
        markup = "<b>%s</b>\n%s" % (markup, detail)
    # Selectable, so that a command in the text can be copied
    label = Gtk.Label()
    label.set_markup(markup)
    label.set_selectable(True)
    _wrap_label(label)

    box = Gtk.Box(spacing=12)
    box.set_border_width(6)
    box.pack_start(icon, False, False, 0)
    box.pack_start(label, True, True, 0)

    row = Gtk.ListBoxRow()
    row.set_name(result.check_id)
    row.set_activatable(False)
    row.set_selectable(False)
    accessible = row.get_accessible()
    accessible.set_name(accessible_name(result))
    accessible.set_description(accessible_description(result))
    row.add(box)
    row.show_all()
    return row


def _build_gpu_row(gpu, group):
    """(row, radio button) that offer a GPUChoice, in the group of the button ``group``"""
    button = Gtk.RadioButton.new_with_label_from_widget(group, _gpu_text(gpu))
    lines = [_function_text(function) for function in gpu.functions]
    functions = Gtk.Label(label="\n".join(lines))
    _wrap_label(functions)
    functions.set_margin_start(24)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    box.set_border_width(6)
    box.pack_start(button, False, False, 0)
    box.pack_start(functions, False, False, 0)

    # GtkListBox moves the focus to its rows: one that cannot take it loses it
    row = Gtk.ListBoxRow()
    row.set_name("gpu:%s" % str(gpu.address))
    row.set_selectable(False)
    accessible = row.get_accessible()
    accessible.set_name(_gpu_text(gpu))
    accessible.set_description("\n".join(lines))
    row.add(box)
    row.show_all()
    return row, button


class vmmBlueVMConfirm(vmmErrorDialog):
    """
    The dialog for a provisioning.Confirmation. ok_cancel() and
    warn_chkbox() of vmmErrorDialog cut a text after 512 characters. These
    texts are longer, and their end says how to undo the change.
    """

    def confirm(self, conf):
        """Show ``conf``: [response, checked], like warn_chkbox()"""
        label = Gtk.Label(label="\n\n".join(conf.details))
        _wrap_label(label)
        label.set_max_width_chars(72)
        # The commands in the text can be copied
        label.set_selectable(True)

        viewport = Gtk.Viewport()
        viewport.set_shadow_type(Gtk.ShadowType.NONE)
        viewport.add(label)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        # A scroll bar that always shows, or nobody sees that there is more
        scroll.set_overlay_scrolling(False)
        scroll.set_propagate_natural_width(True)
        scroll.set_propagate_natural_height(True)
        scroll.set_max_content_height(400)
        scroll.add(viewport)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_border_width(12)
        box.pack_start(scroll, True, True, 0)
        check = None
        if conf.checkbox:
            check = Gtk.CheckButton.new_with_label(conf.checkbox)
            box.pack_start(check, False, False, 0)
            box.connect("map", self._focus_cancel_cb)
        box.show_all()

        response = self._simple_dialog(
            Gtk.MessageType.WARNING, Gtk.ButtonsType.OK_CANCEL, conf.text, None, None, widget=box
        )
        return [response, check is not None and check.get_active()]

    @staticmethod
    def _focus_cancel_cb(box):
        # GTK would give the checkbox the first focus, and Enter would tick it
        box.get_toplevel().get_widget_for_response(Gtk.ResponseType.CANCEL).grab_focus()


class vmmBlueVMWizard(vmmGObjectUI):
    @classmethod
    def show_instance(cls, parentobj, conn, on_created=None):
        """
        Show the wizard of ``conn`` (a vmmConnection). After Create the
        window closes and ``on_created(uuid)`` runs. Without it, the Setup
        tab of the blueVM window opens with the new VM.
        """
        try:
            # One window per connection, like vmmBlueVM
            uri = conn.get_uri()
            if cls._instances is None:
                cls._instances = {}
            if uri not in cls._instances:
                cls._instances[uri] = vmmBlueVMWizard(conn)
            cls._instances[uri].show(on_created)
        except Exception as e:  # pragma: no cover
            if not parentobj:
                raise
            parentobj.err.show_err(_("Error launching the blueVM wizard: %s") % str(e))

    def __init__(self, conn):
        vmmGObjectUI.__init__(self, "bluevm-wizard.ui", "vmm-bluevm-wizard")
        self.conn = conn

        self._confirm_dialog = vmmBlueVMConfirm(self.topwin)
        self._storage_browser = None
        self._on_created = None

        # What the workers found: the HostFacts, the CheckResult list and
        # the CreatePreview on display. None until then.
        self._facts = None
        self._results = None
        self._preview = None
        # No error on the host page: the other pages are open
        self._host_ok = False
        # The CPUOption list and (GPUChoice, radio button) of the widgets
        self._cpu_options = []
        self._gpu_buttons = []
        # The WizardChoices that the widgets show before the user changes one
        self._suggested = None
        # The code changes the widgets, not the user
        self._filling = False
        # The wizard.Problem list in the label "iso-warnings"
        self._iso_warnings = []

        # Every worker gets a new generation. Results of an older one are dropped.
        self._generation = 0
        self._busy = False
        # An older worker can still be refreshing the storage pools
        self._refresh_lock = threading.Lock()
        # The arguments of the last _start_worker(), for Try Again
        self._last_worker = None
        self._creating = False
        self._create_result = None
        # The provisioning.AccessFix list for the setup record of the next VM
        self._access_fixes = []
        self._conn_was_active = self.conn.is_active()

        self._init_media_help()
        self._init_resolutions()
        self._show_disk_users([])
        for page in wizard.PAGES:
            # A page scrolls to the widget that gets the focus
            adjustment = self.widget(page + "-vadjustment")
            self.widget(page + "-viewport").set_focus_vadjustment(adjustment)
        self.builder.connect_signals(
            {
                "on_bluevm_wizard_delete_event": self._close_requested_cb,
                "on_bluevm_wizard_key_pressed": self._key_pressed_cb,
                "on_bluevm_wizard_cancel_clicked": self._close_requested_cb,
                "on_bluevm_wizard_back_clicked": self._back_clicked_cb,
                "on_bluevm_wizard_forward_clicked": self._forward_clicked_cb,
                "on_bluevm_wizard_create_clicked": self._create_clicked_cb,
                "on_bluevm_wizard_retry_clicked": self._retry_clicked_cb,
                "on_bluevm_wizard_host_open_clicked": self._host_open_clicked_cb,
                "on_bluevm_wizard_host_recheck_clicked": self._host_recheck_clicked_cb,
                "on_bluevm_wizard_resources_changed": self._resources_changed_cb,
                "on_bluevm_wizard_strategy_changed": self._strategy_changed_cb,
                "on_bluevm_wizard_media_changed": self._media_changed_cb,
                "on_bluevm_wizard_iso_changed": self._iso_changed_cb,
                "on_bluevm_wizard_iso_windows_browse_clicked": self._browse_iso_windows_cb,
                "on_bluevm_wizard_iso_windows_pool_clicked": self._pool_iso_windows_cb,
                "on_bluevm_wizard_iso_virtio_browse_clicked": self._browse_iso_virtio_cb,
                "on_bluevm_wizard_iso_virtio_pool_clicked": self._pool_iso_virtio_cb,
                "on_bluevm_wizard_disk_mode_toggled": self._media_changed_cb,
                "on_bluevm_wizard_pool_changed": self._pool_changed_cb,
                "on_bluevm_wizard_disk_size_changed": self._media_changed_cb,
                "on_bluevm_wizard_disk_path_changed": self._disk_path_changed_cb,
                "on_bluevm_wizard_disk_browse_clicked": self._browse_disk_cb,
                "on_bluevm_wizard_gpu_activated": self._gpu_activated_cb,
                "on_bluevm_wizard_display_changed": self._gpu_changed_cb,
                "on_bluevm_wizard_fix_access_clicked": self._fix_access_clicked_cb,
                "on_bluevm_wizard_scroll": _ignore_scroll_cb,
            }
        )
        self.conn.connect("state-changed", self._conn_state_changed_cb)
        self._refresh_title()
        self._set_page(wizard.PAGE_HOST)
        self._cleanup_on_conn_removed()

    #######################
    # Standard UI methods #
    #######################

    def show(self, on_created=None):
        log.debug("Showing blueVM wizard for %s", self.conn)
        self._on_created = on_created or self._show_created_vm
        vis = self.is_visible()
        self.topwin.present()
        if vis:
            return

        vmmEngine.get_instance().increment_window_counter()
        self._start_host_checks()

    def close(self, ignore1=None, ignore2=None):
        """Hide the window and forget the choices, without a question"""
        log.debug("Closing blueVM wizard for %s", self.conn)
        if not self.is_visible():
            return 1

        self.topwin.hide()
        self._reset()
        vmmEngine.get_instance().decrement_window_counter()
        return 1

    def _cleanup(self):
        if self._storage_browser:
            self._storage_browser.cleanup()
            self._storage_browser = None
        self._confirm_dialog = None
        self._on_created = None
        self._gpu_buttons = []
        self._last_worker = None
        self.conn.disconnect_by_obj(self)
        self.conn = None

    ###########
    # Helpers #
    ###########

    def _refresh_title(self):
        self.topwin.set_title(
            _("%(connection)s - New Windows VM - blueVM")
            % {"connection": self.conn.get_pretty_desc()}
        )

    def _set_text(self, name, text):
        """The text of a label, which shows only with a text"""
        label = self.widget(name)
        label.set_text(text)
        label.set_visible(bool(text))

    def _set_section(self, name, lines):
        """The text of a section of the summary, which shows only with a line"""
        self._set_text(name, "\n".join(lines))
        self.widget(name + "-box").set_visible(bool(lines))

    def _set_rows(self, name, results):
        """The rows of a list, the worst first. The list shows only with a row."""
        listbox = self.widget(name)
        for row in listbox.get_children():
            row.destroy()
        for result in sorted(results, key=lambda item: _STATUS_ORDER.index(item.status)):
            listbox.add(_build_row(result))
        self.widget(name + "-box").set_visible(bool(results))

    def _show_tick(self, name, needed):
        """An acknowledgement counts only while the user can see it"""
        tick = self.widget(name)
        tick.set_visible(needed)
        if not needed:
            tick.set_active(False)

    def _reset(self):
        """Forget the choices and what the workers found. The next show() starts over."""
        self._facts = None
        self._results = None
        self._suggested = None
        self._stop_worker()
        self._clear_host()
        self._set_page(wizard.PAGE_HOST)

    #########
    # Pages #
    #########

    def _page(self):
        return wizard.PAGES[self.widget("wizard-pages").get_current_page()]

    def _set_page(self, page):
        if self._storage_browser:
            # It would change a page that the user has left
            self._storage_browser.close()
        number = wizard.PAGES.index(page)
        self.widget("wizard-pages").set_current_page(number)
        self.widget("wizard-header").set_text(
            _("Step %(number)d of %(total)d: %(title)s")
            % {"number": number + 1, "total": len(wizard.PAGES), "title": _page_title(page)}
        )
        # Enter in a field goes to the next page. It never creates the VM.
        is_summary = page == wizard.PAGE_SUMMARY
        self.topwin.set_default(None if is_summary else self.widget("wizard-forward"))
        self._refresh_buttons()
        self._set_focus(_PAGE_FOCUS[page])

    def _set_focus(self, name):
        self.topwin.set_focus(self.widget(name))

    def _refresh_buttons(self):
        page = self._page()
        ready = not self._busy and self.conn.is_active()
        self.widget("wizard-back").set_sensitive(page != wizard.PAGE_HOST)
        forward = self.widget("wizard-forward")
        forward.set_visible(page != wizard.PAGE_SUMMARY)
        forward.set_sensitive(ready and self._host_ok)
        create = self.widget("wizard-create")
        create.set_visible(page == wizard.PAGE_SUMMARY)
        create.set_sensitive(ready and self._preview is not None and self._preview.can_create)
        self.widget("host-recheck").set_sensitive(ready)
        self.widget("summary-fix-access").set_sensitive(ready)

    def _choices_changed(self):
        """The user changed a choice: what was checked before does not count any more"""
        self._stop_worker()
        self._set_rows(self._page() + "-problems", [])

    ##########
    # Worker #
    ##########

    def _show_line(self, text, status=None, busy=False, retry=False):
        """
        The line above the buttons: what the wizard is doing, or an error
        with an icon for ``status``
        """
        self._busy = busy
        spinner = self.widget("wizard-spinner")
        spinner.set_visible(busy)
        if busy:
            spinner.start()
        else:
            spinner.stop()
        icon = self.widget("wizard-busy-icon")
        if status:
            icon.set_from_icon_name(status_icon_name(status), Gtk.IconSize.LARGE_TOOLBAR)
        icon.set_visible(bool(status))
        self.widget("wizard-busy").set_text(text)
        self.widget("wizard-retry").set_visible(retry)
        self._refresh_buttons()

    def _show_idle_line(self):
        """No worker runs: an empty line, or why the wizard cannot go on"""
        if self.conn.is_active():
            self._show_line("")
        elif self.conn.is_connecting():
            self._show_line(
                _("Connecting... blueVM checks the host when the connection is active."),
                hostcheck.STATUS_INFO,
            )
        else:
            self._show_line(
                _(
                    "The connection is not active. Connect it in the main window, and enter the "
                    "password within 30 seconds when a window asks for it. Then blueVM checks the "
                    "host again."
                ),
                hostcheck.STATUS_ERROR,
            )

    def _start_worker(self, text, func, args, done_cb):
        """
        Run func(backend, *args) in a thread and then done_cb(result) here.
        ``text`` shows meanwhile.
        """
        self._last_worker = (text, func, args, done_cb)
        self._generation += 1
        self._show_line(text, busy=True)
        self._start_thread(
            target=self._worker_thread,
            name="blueVM wizard",
            args=[self.conn.get_backend(), self._generation, func, args, done_cb],
        )

    def _stop_worker(self):
        """Drop the preview, and the result of a worker that is still running"""
        self._generation += 1
        self._preview = None
        self._show_idle_line()

    def _worker_thread(self, backend, generation, func, args, done_cb):
        result = None
        error = None
        try:
            result = func(backend, *args)
        except Exception as e:
            log.exception("A check of the blueVM wizard failed")
            error = e
        self.idle_add(self._worker_done_cb, generation, done_cb, result, error)

    def _worker_done_cb(self, generation, done_cb, result, error):
        if generation != self._generation:
            # The user went on or closed the window, or the connection is gone
            return False
        if error is None:
            self._show_idle_line()
            done_cb(result)
        else:
            text = _(
                "blueVM could not finish this step: %(error)s\n"
                "Click Try Again. If it fails again, ~/.cache/virt-manager/virt-manager.log has "
                "the details."
            ) % {"error": str(error) or type(error).__name__}
            self._show_line(text, hostcheck.STATUS_ERROR, retry=True)
            self._set_focus("wizard-retry")
        return False

    def _retry_clicked_cb(self, src_ignore):
        self._start_worker(*self._last_worker)

    def _read_facts(self, backend):
        """
        New HostFacts, with the free space that the storage pools have now.
        Only for the workers: a refresh can take a while. The workers of this
        window ask libvirt for one at a time.
        """
        with self._refresh_lock:
            wizard.refresh_pools(backend)
        return wizard.gather_host_facts(backend)

    #############
    # Host page #
    #############

    def _start_host_checks(self):
        self._stop_worker()
        if not self.conn.is_active():
            return
        self._clear_host()
        self._start_worker(_("Checking the host..."), self._check_host, [], self._host_checked)

    def _check_host(self, backend):
        return (
            hostcheck.run_host_checks(backend),
            self._read_facts(backend),
            wizard.suggest_vm_name(backend),
        )

    def _clear_host(self):
        """The page says nothing about the host, and the other pages are closed"""
        self._host_ok = False
        self.widget("host-summary-icon").hide()
        self.widget("host-summary").set_text("")
        self.widget("host-ready").hide()
        self._set_text("host-conn-problem", "")
        self._set_rows("host-problems", [])
        self._set_rows("host-list", [])

    def _host_checked(self, found):
        self._results, facts, name = found
        self._load_facts(facts, name)
        errors = _errors(self._check_now(wizard.PAGE_HOST))
        self._host_ok = not errors

        status, text = summarize(self._results)
        icon = self.widget("host-summary-icon")
        icon.set_from_icon_name(status_icon_name(status), Gtk.IconSize.LARGE_TOOLBAR)
        icon.show()
        self.widget("host-summary").set_text(text)
        self.widget("host-ready").set_visible(self._host_ok)
        if facts.conn_problem:
            problem = _status_line(hostcheck.STATUS_ERROR, facts.conn_problem)
            hint = _(
                "In the main window, choose File > Add Connection and connect to QEMU/KVM. Then "
                "open this wizard on that connection."
            )
            self._set_text("host-conn-problem", "%s\n%s" % (problem, hint))

        # The label above has the connection problem
        rows = [
            _problem_result(problem) for problem in errors if problem.message != facts.conn_problem
        ]
        if not facts.ready_gpus:
            # The other pages, which name the reason of each GPU, stay closed
            rows += [
                CheckResult(
                    "gpu:%s" % str(gpu.address),
                    hostcheck.STATUS_ERROR,
                    _gpu_text(gpu),
                    gpu.not_ready_reason,
                )
                for gpu in facts.gpus
            ]
        self._set_rows("host-problems", rows)
        self._set_rows(
            "host-list",
            [result for result in self._results if result.status != hostcheck.STATUS_OK],
        )
        self._refresh_buttons()
        self._set_focus("wizard-forward" if self._host_ok else "host-recheck")

    def _host_open_clicked_cb(self, src_ignore):
        self._open_bluevm_window("hostcheck")

    def _host_recheck_clicked_cb(self, src_ignore):
        # The connection caches the host capabilities: fetch them again
        self.conn.invalidate_caps()
        self._start_host_checks()

    def _open_bluevm_window(self, page, vm_uuid=None):
        from .window import vmmBlueVM

        vmmBlueVM.show_instance(self, self.conn, page=page, vm_uuid=vm_uuid)

    ###########
    # Choices #
    ###########

    def _load_facts(self, facts, name=None):
        """
        Show new HostFacts. The host page gives the suggested VM ``name``:
        then the choices that the user did not change follow the new
        suggestions. Later every choice stays as it is, and a storage pool or
        a GPU that is gone leaves none chosen.
        """
        choices = self._read_choices() if self._suggested is not None else None
        self._facts = facts
        self._cpu_options = wizard.cpu_options(facts.topology)
        if name is not None:
            suggested = self._suggest_choices(name)
            if choices is not None:
                fields = [field.name for field in dataclasses.fields(choices)]
                changed = {
                    field: getattr(choices, field)
                    for field in fields
                    if getattr(choices, field) != getattr(self._suggested, field)
                }
                choices = dataclasses.replace(suggested, **changed)
            else:
                choices = suggested
            self._suggested = suggested

        self._filling = True
        try:
            self._fill_resources(choices)
            self._fill_pools()
            self._fill_gpus()
            self._set_choices(choices)
        finally:
            self._filling = False
        self._update_resources()
        self._update_media()
        self._update_gpu()

    def _suggest_choices(self, name):
        """What _read_choices() returns while the user has not changed a widget"""
        strategies = [option.strategy for option in self._cpu_options if option.recommended]
        pools = self._offered_pools()
        gpus = self._facts.ready_gpus
        return wizard.WizardChoices(
            name=name,
            cpu_strategy=strategies[0] if strategies else None,
            virtio_win_iso=self._facts.virtio_win_hint,
            pool_name=pools[0].name if pools else None,
            pool_uuid=pools[0].uuid if pools else None,
            disk_gib=wizard.suggest_disk_gib(pools[0]) if pools else wizard.DEFAULT_DISK_GIB,
            gpu_address=gpus[0].address if gpus else None,
        )

    def _read_choices(self):
        """The WizardChoices that the widgets show"""
        memory = [
            profile for profile, name in _MEMORY_BUTTONS.items() if self.widget(name).get_active()
        ][0]
        is_custom = memory == wizard.MEMORY_CUSTOM
        cores = self.widget("cpu-cores")
        max_cores = int(cores.get_range()[1])
        pool = self._chosen_pool()
        is_new = self.widget("disk-new").get_active()
        gpus = [gpu for gpu, button in self._gpu_buttons if button.get_active()]
        width, height = self.widget("lg-resolution").get_active_id().split("x")
        return wizard.WizardChoices(
            name=self.widget("vm-name").get_text().strip(),
            memory_profile=memory,
            custom_gib=self.widget("mem-custom-gib").get_value_as_int() if is_custom else None,
            cpu_strategy=self.widget("cpu-strategy").get_active_id(),
            max_vm_cores=cores.get_value_as_int() if cores.get_value() < max_cores else None,
            install_iso=self.widget("iso-windows").get_text() or None,
            virtio_win_iso=self.widget("iso-virtio").get_text() or None,
            disk_mode=wizard.DISK_NEW if is_new else wizard.DISK_EXISTING,
            pool_name=pool.name if pool else None,
            pool_uuid=pool.uuid if pool else None,
            disk_gib=self.widget("disk-size").get_value_as_int(),
            disk_path=self.widget("disk-path").get_text() or None,
            disk_growth_ack=self.widget("disk-growth-ack").get_active(),
            disk_shared_ack=self.widget("disk-shared-ack").get_active(),
            gpu_address=gpus[0].address if gpus else None,
            looking_glass=self.widget("display-lg").get_active(),
            lg_width=int(width),
            lg_height=int(height),
        )

    def _set_choices(self, choices):
        """Let the widgets show ``choices``: the way back of _read_choices()"""
        self.widget("vm-name").set_text(choices.name)
        self.widget(_MEMORY_BUTTONS[choices.memory_profile]).set_active(True)
        custom_gib = choices.custom_gib or PROFILE_VM_GIB[PROFILE_DEFAULT]
        self.widget("mem-custom-gib").set_value(custom_gib)
        self.widget("cpu-strategy").set_active_id(choices.cpu_strategy)
        self._update_max_cores()
        cores = self.widget("cpu-cores")
        cores.set_value(choices.max_vm_cores or cores.get_range()[1])

        self.widget("iso-windows").set_text(choices.install_iso or "")
        self.widget("iso-virtio").set_text(choices.virtio_win_iso or "")
        is_new = choices.disk_mode == wizard.DISK_NEW
        self.widget("disk-new" if is_new else "disk-existing").set_active(True)
        self.widget("disk-pool").set_active_id(choices.pool_uuid)
        self.widget("disk-size").set_value(choices.disk_gib)
        self.widget("disk-path").set_text(choices.disk_path or "")
        self.widget("disk-growth-ack").set_active(choices.disk_growth_ack)
        self.widget("disk-shared-ack").set_active(choices.disk_shared_ack)

        # Stands for no GPU: the user never sees this button
        self.widget("gpu-none").set_active(True)
        for gpu, button in self._gpu_buttons:
            if gpu.address == choices.gpu_address:
                button.set_active(True)
        self.widget("display-lg" if choices.looking_glass else "display-direct").set_active(True)
        self.widget("lg-resolution").set_active_id("%dx%d" % (choices.lg_width, choices.lg_height))

    def _check_now(self, page):
        """The Problems of the host or the GPU page, whose check reads only its arguments"""
        return wizard.check_page(
            self.conn.get_backend(), page, self._read_choices(), self._facts, self._results
        )

    def _forward_clicked_cb(self, src):
        # A number that is typed counts once its field loses the focus, and
        # Alt+F does not take the focus
        self.topwin.set_focus(src)
        page = self._page()
        if page in (wizard.PAGE_HOST, wizard.PAGE_GPU):
            self._finish_page(self._check_now(page))
            return
        self._start_worker(
            _("Checking your choices..."),
            self._check_choices,
            [page, self._read_choices(), self._facts, self._results],
            self._choices_checked,
        )

    def _check_choices(self, backend, page, choices, facts, results):
        """
        (problems, the texts of the errors that "Use this disk anyway" would
        take away, host facts). After an error the facts are new ones, and
        the page is checked with them: the user can have made room for the
        disk or started a storage pool since the last ones.
        """

        def check(**changes):
            changed = dataclasses.replace(choices, **changes)
            return wizard.check_page(backend, page, changed, facts, results)

        def check_all():
            if page != wizard.PAGE_MEDIA or choices.disk_mode != wizard.DISK_EXISTING:
                return check(), []
            asked = check(disk_shared_ack=False)
            ticked = check(disk_shared_ack=True)
            users = [problem.message for problem in _errors(asked) if problem not in ticked]
            return (ticked if choices.disk_shared_ack else asked), users

        problems, users = check_all()
        if _errors(problems):
            facts = self._read_facts(backend)
            problems, users = check_all()
        return problems, users, facts

    def _choices_checked(self, found):
        problems, users, facts = found
        if facts is not self._facts:
            self._load_facts(facts)
        new_warnings = []
        if self._page() == wizard.PAGE_MEDIA:
            self._show_disk_users(users)
            new_warnings = self._show_iso_warnings(problems)
        self._finish_page(problems, new_warnings)

    def _finish_page(self, problems, new_warnings=()):
        """
        Go to the next page, or stay and say what is wrong. Warnings that
        the page shows only since this check keep the user here once.
        """
        page = self._page()
        live = "\n".join(self.widget(name).get_text() for name in _LIVE_LABELS.get(page, ()))
        self._set_rows(
            page + "-problems",
            [_problem_result(problem) for problem in problems if problem.message not in live],
        )
        errors = _errors(problems)
        if errors:
            hint = self._next_step(errors[0])
            others = len(errors) - 1
            if others:
                more = ngettext(
                    "This page shows %(count)d more problem.",
                    "This page shows %(count)d more problems.",
                    others,
                ) % {"count": others}
                hint = "%s %s" % (more, hint)
            self._set_focus(_FIELD_FOCUS.get(errors[0].field, "wizard-forward"))
            self.err.val_err(errors[0].message, hint)
            return
        if new_warnings:
            self._set_focus(_FIELD_FOCUS[new_warnings[0].field])
            text = _(
                "Read the warning below the ISO files. Choose another file, or click Forward "
                "again to continue."
            )
            self._show_line(text, hostcheck.STATUS_WARNING)
            return

        self._set_page(wizard.PAGES[wizard.PAGES.index(page) + 1])
        if self._page() == wizard.PAGE_SUMMARY:
            self._start_preview()

    def _next_step(self, problem):
        """What the user can do about the error ``problem``"""
        if problem.field == "memory_profile":
            max_gib = self._max_memory_gib(self._read_choices())
            if max_gib < WIN11_MIN_MEMORY_GIB:
                return _("No choice on this page can help: the host needs more memory.")
            return _(
                "Choose Custom and at most %(max)d GiB of memory, then click Forward again."
            ) % {"max": max_gib}
        if (problem.field == "cpu_strategy" and self._facts.topology is None) or (
            problem.field == "gpu_address" and not self._facts.ready_gpus
        ):
            # This page has nothing to choose
            return _("Go back to the first page and click Check Again.")
        return _page_hint(self._page())

    def _back_clicked_cb(self, src_ignore):
        self._stop_worker()
        self._set_page(wizard.PAGES[wizard.PAGES.index(self._page()) - 1])

    #################
    # Resource page #
    #################

    def _max_memory_gib(self, choices):
        """The most memory that this host can give to Windows"""
        max_gib = wizard.max_memory_gib(choices, self._facts)
        return _UNKNOWN_HOST_GIB if max_gib is None else max_gib

    def _fill_resources(self, choices):
        """The ranges and the CPU splits of this host"""
        self.widget("mem-custom-gib").set_range(
            WIN11_MIN_MEMORY_GIB, max(WIN11_MIN_MEMORY_GIB, self._max_memory_gib(choices))
        )
        combo = self.widget("cpu-strategy")
        combo.remove_all()
        for option in self._cpu_options:
            label = option.label
            if option.recommended:
                label = _("%(strategy)s (recommended)") % {"strategy": label}
            combo.append(option.strategy, label)
        combo.set_sensitive(bool(self._cpu_options))

    def _update_max_cores(self):
        """The largest number of cores that the chosen CPU split can give to Windows"""
        strategy = self.widget("cpu-strategy").get_active_id()
        cores = [
            len(option.plan.vm_cores) for option in self._cpu_options if option.strategy == strategy
        ]
        spin = self.widget("cpu-cores")
        gives_all = spin.get_value() >= spin.get_range()[1]
        spin.set_range(1, cores[0] if cores else 1)
        if gives_all:
            spin.set_value(spin.get_range()[1])
        spin.set_sensitive(bool(cores))

    def _update_resources(self):
        choices = self._read_choices()
        is_custom = choices.memory_profile == wizard.MEMORY_CUSTOM
        self.widget("mem-custom-gib").set_sensitive(is_custom)
        # What check_page() adds to the warnings of the plan, in its words
        unknown = []
        if self._facts.host_memory_kib is None:
            unknown.append(
                _(
                    "blueVM could not read how much memory the host has, so it cannot check what "
                    "is left for the host."
                )
            )
        for make_plan, make_text, name, warnings, others in (
            (wizard.memory_plan, wizard.memory_text, "mem-host-keeps", "mem-warnings", unknown),
            (wizard.cpu_plan, wizard.cpu_text, "cpu-summary", "cpu-warnings", []),
        ):
            text = ""
            try:
                plan = make_plan(choices, self._facts)
                text = make_text(plan)
                lines = [
                    _status_line(hostcheck.STATUS_WARNING, line) for line in plan.warnings + others
                ]
            except ValueError as e:
                lines = [_status_line(hostcheck.STATUS_ERROR, str(e))]
            self._set_text(name, text)
            self._set_text(warnings, "\n".join(lines))

    def _resources_changed_cb(self, src_ignore):
        if self._filling:
            return
        self._update_resources()
        self._choices_changed()

    def _strategy_changed_cb(self, src_ignore):
        if self._filling:
            return
        self._update_max_cores()
        self._update_resources()
        self._choices_changed()

    ##############
    # Media page #
    ##############

    def _init_media_help(self):
        # Not in the .ui file: xgettext warns about a URL in a translatable text
        self.widget("media-help").set_text(
            _(
                "blueVM downloads nothing. Get the Windows 11 ISO from %(windows)s and the "
                "virtio-win ISO, the drivers that Windows Setup needs, from %(virtio_win)s. Then "
                "choose both files here."
            )
            % {"windows": _WINDOWS_ISO_URL, "virtio_win": _VIRTIO_WIN_ISO_URL}
        )

    def _offered_pools(self):
        return [pool for pool in self._facts.pools if pool.can_create_qcow2]

    def _chosen_pool(self):
        uuid = self.widget("disk-pool").get_active_id()
        pools = [pool for pool in self._offered_pools() if pool.uuid == uuid]
        return pools[0] if pools else None

    def _fill_pools(self):
        combo = self.widget("disk-pool")
        combo.remove_all()
        for pool in self._offered_pools():
            combo.append(pool.uuid, pool.name)
        combo.set_sensitive(bool(self._offered_pools()))
        # For a remote host the other button opens the pools: a file of this
        # computer is no use there
        for name in ("iso-windows-pool", "iso-virtio-pool"):
            self.widget(name).set_visible(not self._facts.is_remote)

    def _update_media(self):
        is_new = self.widget("disk-new").get_active()
        self.widget("disk-new-box").set_visible(is_new)
        self.widget("disk-existing-box").set_visible(not is_new)
        pool = self._chosen_pool()
        text = ""
        if pool:
            text = _("%(free)s free") % {"free": wizard.format_size(pool.available)}
        elif not self._offered_pools():
            text = _(
                "No active storage pool can hold a new disk. In the main window, choose Edit > "
                "Connection Details > Storage and start or add a pool of the type dir. Then click "
                "Forward here to look again."
            )
        self._set_text("disk-pool-free", text)
        size = self.widget("disk-size").get_value_as_int()
        self._show_tick("disk-growth-ack", pool is not None and size > wizard.disk_room_gib(pool))
        warnings = self._disk_warnings(pool, size) if pool else []
        self._set_text(
            "disk-warnings",
            "\n".join(_status_line(hostcheck.STATUS_WARNING, line) for line in warnings),
        )

    def _disk_warnings(self, pool, gib):
        """
        What check_page() warns about for a new disk of ``gib`` GiB in
        ``pool``, in its words. That check asks libvirt, so it does not run
        on every change, and these warnings do not keep the user on the page.
        """
        warnings = []
        if self.widget("disk-growth-ack").get_active():
            warnings.append(
                _(
                    "The pool '%(pool)s' has %(free)s free. A disk of %(size)d GiB can grow until "
                    "less than %(reserve)d GiB is left for the host, and then the host system and "
                    "the VM stop working properly."
                )
                % {
                    "pool": pool.name,
                    "free": wizard.format_size(pool.available),
                    "size": gib,
                    "reserve": wizard.HOST_DISK_RESERVE_GIB,
                }
            )
        if gib < wizard.MIN_DISK_GIB:
            warnings.append(
                _(
                    "Windows 11 needs a disk of at least %(min)d GiB. Windows Setup may refuse a "
                    "disk of %(size)d GiB."
                )
                % {"min": wizard.MIN_DISK_GIB, "size": gib}
            )
        if pool.is_default:
            warnings.append(
                _(
                    "This pool is usually on the same file system as the host system. As Windows "
                    "fills its disk, the host has less space."
                )
            )
        return warnings

    def _show_disk_users(self, texts):
        """The note on the chosen disk image, with ``texts`` about the other VMs that use it"""
        note = _("Windows Setup can erase everything on this disk image.")
        self._set_text("disk-erase-note", "\n".join([note] + texts))
        self._show_tick("disk-shared-ack", bool(texts))

    def _check_isos(self):
        """Warn about an ISO file as soon as the user has chosen it with a button"""
        if self.conn.is_active():
            self._start_worker(
                _("Checking your choices..."),
                wizard.check_page,
                [wizard.PAGE_MEDIA, self._read_choices(), self._facts, self._results],
                self._show_iso_warnings,
            )

    def _show_iso_warnings(self, problems):
        """
        Show the warnings among ``problems`` about the two ISO files, and
        return those that the page did not show before
        """
        warnings = [
            problem
            for problem in problems
            if problem.field in _ISO_FIELDS and problem.severity == wizard.SEVERITY_WARNING
        ]
        new = [problem for problem in warnings if problem not in self._iso_warnings]
        self._iso_warnings = warnings
        lines = [_status_line(hostcheck.STATUS_WARNING, problem.message) for problem in warnings]
        self._set_text("iso-warnings", "\n".join(lines))
        return new

    def _media_changed_cb(self, src_ignore):
        if self._filling:
            return
        self._update_media()
        self._choices_changed()

    def _iso_changed_cb(self, src):
        # A warning about the other file still holds
        self._show_iso_warnings(
            [
                problem
                for problem in self._iso_warnings
                if self.widget(_FIELD_FOCUS[problem.field]) != src
            ]
        )
        self._media_changed_cb(src)

    def _pool_changed_cb(self, src_ignore):
        if self._filling:
            return
        # The tick was for the other pool
        self._show_tick("disk-growth-ack", False)
        pool = self._chosen_pool()
        if pool:
            self.widget("disk-size").set_value(wizard.suggest_disk_gib(pool))
        self._update_media()
        self._choices_changed()

    def _disk_path_changed_cb(self, src_ignore):
        # The tick was for the VMs that use the other image
        self._show_disk_users([])
        self._choices_changed()

    def _browse(self, name, reason):
        """Let the storage browser fill the entry ``name``"""
        if self._storage_browser is None:
            self._storage_browser = vmmStorageBrowser(self.conn)

        def finish_cb(src_ignore, path):
            self.widget(name).set_text(path)
            if reason == vmmStorageBrowser.REASON_ISO_MEDIA:
                self._check_isos()

        self._storage_browser.set_vm_name(self.widget("vm-name").get_text().strip())
        self._storage_browser.set_finish_cb(finish_cb)
        self._storage_browser.set_browse_reason(reason)
        self._storage_browser.show(self.topwin)

    def _browse_iso(self, name):
        """
        Let the file chooser fill the entry ``name``: the user has downloaded
        the file. The storage browser only does that behind another button.
        """
        if self._facts.is_remote:
            self._browse(name, vmmStorageBrowser.REASON_ISO_MEDIA)
            return
        data = _BrowseReasonMetadata(vmmStorageBrowser.REASON_ISO_MEDIA)
        folders = [
            os.path.dirname(self.widget(name).get_text()),
            self.config.get_default_directory(data.gsettings_key),
            # None when the user has no such folder
            GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD),
        ]
        readable = [folder for folder in folders if folder and os.access(folder, os.R_OK)]
        path = self.err.browse_local(
            dialog_type=data.dialog_type,
            dialog_name=data.local_title,
            start_folder=readable[0] if readable else None,
            choose_label=data.choose_label,
        )
        if not path or self.conn is None or self._page() != wizard.PAGE_MEDIA:
            # Cancelled, or the connection went away while the dialog was open
            return
        self.config.set_default_directory(data.gsettings_key, os.path.dirname(path))
        self.widget(name).set_text(path)
        self._check_isos()

    def _browse_iso_windows_cb(self, src_ignore):
        self._browse_iso("iso-windows")

    def _browse_iso_virtio_cb(self, src_ignore):
        self._browse_iso("iso-virtio")

    def _pool_iso_windows_cb(self, src_ignore):
        self._browse("iso-windows", vmmStorageBrowser.REASON_ISO_MEDIA)

    def _pool_iso_virtio_cb(self, src_ignore):
        self._browse("iso-virtio", vmmStorageBrowser.REASON_ISO_MEDIA)

    def _browse_disk_cb(self, src_ignore):
        self._browse("disk-path", vmmStorageBrowser.REASON_IMAGE)

    ########################
    # GPU and display page #
    ########################

    def _init_resolutions(self):
        combo = self.widget("lg-resolution")
        for width, height in wizard.LG_RESOLUTIONS:
            text = _("%(width)d x %(height)d (%(shmem)d MiB of shared memory)") % {
                "width": width,
                "height": height,
                "shmem": looking_glass_shmem_mib(width, height),
            }
            combo.append("%dx%d" % (width, height), text)
        combo.set_active(0)

    def _fill_gpus(self):
        """A radio button for each GPU that is ready, and why the others are not offered"""
        gpulist = self.widget("gpu-list")
        for row in gpulist.get_children():
            row.destroy()
        self._gpu_buttons = []
        for gpu in self._facts.ready_gpus:
            row, button = _build_gpu_row(gpu, self.widget("gpu-none"))
            button.connect("toggled", self._gpu_changed_cb)
            self._gpu_buttons.append((gpu, button))
            gpulist.add(row)
        self._set_text(
            "gpu-not-offered",
            "\n".join(
                _("Not offered: %(gpu)s. %(reason)s")
                % {"gpu": _gpu_text(gpu), "reason": gpu.not_ready_reason}
                for gpu in self._facts.gpus
                if not gpu.ready
            ),
        )

    def _update_gpu(self):
        self.widget("display-lg-box").set_sensitive(self.widget("display-lg").get_active())
        lines = [
            _status_line(_problem_result(problem).status, problem.message)
            for problem in self._check_now(wizard.PAGE_GPU)
        ]
        if not lines:
            lines = [_("Every function of this GPU is bound to vfio-pci: the VM can take it.")]
        gpu = self._facts.gpu(self._read_choices().gpu_address)
        notes = wizard.gpu_vm_texts(gpu) if gpu else []
        lines += [_status_line(hostcheck.STATUS_INFO, note) for note in notes]
        self._set_text("gpu-readiness", "\n".join(lines))

    def _gpu_activated_cb(self, src_ignore, row):
        """A click on a row, or Space on it, chooses its GPU"""
        self._gpu_buttons[row.get_index()][1].set_active(True)

    def _gpu_changed_cb(self, src_ignore):
        if self._filling:
            return
        self._update_gpu()
        self._choices_changed()

    ################
    # Summary page #
    ################

    def _start_preview(self):
        self._stop_worker()
        self.widget("summary-content").hide()
        self._start_worker(
            _("Preparing the summary..."),
            self._make_preview,
            [self._read_choices(), self._results],
            self._preview_made,
        )

    def _make_preview(self, backend, choices, results):
        # A driver or a storage pool can have changed since the first page
        facts = self._read_facts(backend)
        return facts, wizard.build_preview(backend, choices, facts, results)

    def _preview_made(self, found):
        facts, preview = found
        self._load_facts(facts)
        self._preview = preview
        self._set_rows(
            "summary-problems",
            [_problem_result(problem, with_page=True) for problem in preview.problems],
        )
        self._set_section("summary-resources", preview.resources_text)
        self._set_section("summary-disk", preview.disk_text)
        self._show_access()
        self._set_rows("summary-before-start", preview.readiness)
        self._set_text("summary-start-text", preview.before_start_text or "")
        self._set_text("summary-start-warning", preview.start_warning or "")
        self._set_rows(
            "summary-warnings",
            [
                CheckResult("warning", hostcheck.STATUS_WARNING, text, "")
                for text in preview.warnings
            ],
        )
        self._set_rows("summary-host", preview.host_items)
        changes = []
        if preview.install_only_text:
            changes.append(_("Only during the installation:"))
            changes += _bullets(preview.install_only_text)
        if preview.final_change_text:
            changes.append(_("What blueVM changes after the installation:"))
            changes += _bullets(preview.final_change_text)
        self._set_section("summary-changes", changes)
        self._set_section("summary-kept", _bullets(preview.kept_text))
        self.widget("summary-vadjustment").set_value(0)
        self.widget("summary-content").show()
        self._refresh_buttons()

    def _fixable_access(self):
        """The access problems with a folder that the user wants to be asked about"""
        ignored = self.config.get_perms_fix_ignore() or []
        return [
            problem
            for problem in self._preview.access_problems
            if any(folder not in ignored for folder in problem.dirs)
        ]

    def _show_access(self):
        lines = [
            _(
                "QEMU runs as user %(user)s and cannot open %(path)s, because it may not search "
                "these folders: %(dirs)s."
            )
            % {"user": problem.user, "path": problem.path, "dirs": ", ".join(problem.dirs)}
            for problem in self._preview.access_problems
        ]
        fixable = self._fixable_access()
        if fixable:
            lines.append(_("Click Fix Permissions to let QEMU search these folders."))
        elif lines:
            lines.append(
                _(
                    "You chose not to be asked about these folders. Copy the files into the "
                    "folder of a storage pool instead, which needs administrator rights, and "
                    "choose them there."
                )
            )
        self._set_section("summary-access", lines)
        self.widget("summary-fix-access").set_visible(bool(fixable))

    def _fix_access_clicked_cb(self, src_ignore):
        preview = self._preview
        problems = self._fixable_access()
        # Before the tick adds these folders
        ignored = self.config.get_perms_fix_ignore() or []
        conf = wizard.access_fix_confirmation(problems, self._facts.pools)
        response, dont_ask = self._confirm_dialog.confirm(conf)
        if dont_ask:
            self.config.add_perms_fix_ignore(
                [folder for problem in problems for folder in problem.dirs]
            )
        if self._preview is not preview:
            # The connection was lost while the dialog was open
            return
        if response:
            self._start_worker(
                _("Changing the folder permissions..."),
                self._fix_access,
                [problems, ignored],
                self._access_fixed,
            )
        else:
            self._show_access()

    def _fix_access(self, backend_ignore, problems, ignored):
        result = wizard.fix_access(problems, ignored_dirs=ignored)
        # Also when the user goes back meanwhile: the folders are open now
        self.idle_add(self._keep_access_fixes, result.access_fixes)
        return result

    def _keep_access_fixes(self, access_fixes):
        self._access_fixes += [fix for fix in access_fixes if fix not in self._access_fixes]
        return False

    def _access_fixed(self, result):
        if result.errors:
            self.err.show_err(
                _(
                    "blueVM could not open every folder for QEMU. Copy the files into the folder "
                    "of a storage pool instead, which needs administrator rights, and choose them "
                    "there."
                ),
                details="\n".join(
                    "%s: %s" % (folder, error) for folder, error in sorted(result.errors.items())
                ),
            )
        self._start_preview()

    ##########
    # Create #
    ##########

    def _create_clicked_cb(self, src_ignore):
        preview = self._preview
        conf = wizard.create_confirmation(preview)
        if self._fixable_access():
            conf.details.append(_("Click Cancel, then Fix Permissions."))
        response, _checked = self._confirm_dialog.confirm(conf)
        if not response or self._preview is not preview:
            return

        self._creating = True
        self.topwin.set_sensitive(False)
        text = _(
            "blueVM creates the VM '%(name)s'. This can take a moment. The VM is not started."
        ) % {"name": preview.choices.name}
        vmmAsyncJob(
            self._create_job,
            [preview, list(self._access_fixes)],
            self._create_finished_cb,
            [preview],
            _("Creating the VM"),
            text,
            self.topwin,
            show_progress=True,
        ).run()

    def _create_job(self, asyncjob, preview, access_fixes):
        self._create_result = None
        try:
            self._create_result = wizard.create_vm(
                self.conn.get_backend(),
                preview,
                meter=asyncjob.get_meter(),
                access_fixes=access_fixes,
            )
        except wizard.CreateError as e:
            details = "\n\n".join(text for text in [e.details] + e.leftovers if text)
            asyncjob.set_error(e.message, details)

    def _create_finished_cb(self, error, details, preview):
        self._creating = False
        result = self._create_result
        if result is None:
            message = error or _("blueVM could not create the VM.")
            hint = _(
                "Open Details for the reason. Go back to change your choices, or click Create to "
                "try again."
            )
            self.err.show_err("%s\n%s" % (message, hint), details=details)
        if self.conn is None:
            # The connection was removed meanwhile
            return
        if preview.new_volume is not None:
            # Also after an error, which can leave the volume behind
            self.idle_add(_refresh_pool, self.conn, preview.new_volume.pool_name)
        self.topwin.set_sensitive(True)
        if result is None:
            # An insensitive window loses its focus
            self._set_focus(_PAGE_FOCUS[self._page()])
            if self._page() == wizard.PAGE_SUMMARY and self.conn.is_active():
                # Something differs from what the summary says: look again
                self._start_preview()
            return

        for notice in result.notices:
            self.err.show_info(notice)
        # The record of the new VM has them now
        self._access_fixes = []
        self.conn.schedule_priority_tick(pollvm=True)
        # The app exits when no window is left: count one until on_created()
        # has opened the next
        engine = vmmEngine.get_instance()
        engine.increment_window_counter()
        try:
            on_created = self._on_created
            self.close()
            on_created(result.uuid)
        finally:
            engine.decrement_window_counter()

    def _show_created_vm(self, uuid):
        self._open_bluevm_window("setup", uuid)

    ################
    # UI listeners #
    ################

    def _close_requested_cb(self, *ignore):
        """Cancel, Escape and the close button of the window: ask before choices are lost"""
        if self._creating:
            return 1
        if self._suggested is not None and self._read_choices() != self._suggested:
            if not self.err.yes_no(_("Discard the choices for the new VM?")):
                return 1
        self.close()
        return 1

    def _key_pressed_cb(self, src_ignore, event):
        # Not bind_escape_key_close(), which closes without the question
        if Gdk.keyval_name(event.keyval) == "Escape":
            self._close_requested_cb()

    def _conn_state_changed_cb(self, conn_ignore):
        self._refresh_title()
        active = self.conn.is_active()
        was_active = self._conn_was_active
        self._conn_was_active = active
        if not active:
            self._stop_worker()
        elif not was_active and self.is_visible():
            # The host can be another one now
            self._set_page(wizard.PAGE_HOST)
            self._start_host_checks()
