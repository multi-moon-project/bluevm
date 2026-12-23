# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The blueVM menu of the manager window, added at runtime so that
ui/manager.ui stays as upstream has it.
"""

from gi.repository import Gtk

from virtinst import log

from ..connmanager import vmmConnectionManager


def _selected_conn(manager, title):
    """
    The connection that is selected in the manager window, or the only one
    there is: right after the start nothing is selected. None, after a
    message with ``title``, without one or while it is not active.
    """
    conn = manager.current_conn()
    conns = list(vmmConnectionManager.get_instance().conns.values())
    if conn is None and len(conns) == 1:
        conn = conns[0]
    if conn is None:
        if conns:
            hint = _("Select a connection in the main window, then try again.")
        else:
            # The list is empty: there is nothing to select
            hint = _("Add a connection with File > Add Connection, then try again.")
        manager.err.val_err(_("No connection is selected."), hint, title=title)
        return None
    if not conn.is_active():
        if conn.is_connecting():
            hint = _("Wait until the main window shows it as connected, then try again.")
        else:
            hint = _(
                "Double-click it in the main window to connect it, and enter the password within "
                "30 seconds when a window asks for it. Then try again."
            )
        manager.err.val_err(_("The connection is not active."), hint, title=title)
        return None
    return conn


def _host_check_cb(src_ignore, manager):
    conn = _selected_conn(manager, _("Host Check"))
    if conn is None:
        return

    from .window import vmmBlueVM

    vmmBlueVM.show_instance(manager, conn, page="hostcheck")


def _new_vm_cb(src_ignore, manager):
    conn = _selected_conn(manager, _("New Windows VM"))
    if conn is None:
        return

    from .wizard import vmmBlueVMWizard

    vmmBlueVMWizard.show_instance(manager, conn)


def _continue_setup_cb(src_ignore, manager):
    conn = _selected_conn(manager, _("Continue Setup"))
    if conn is None:
        return

    from .window import vmmBlueVM

    # The Setup tab passes over a VM that is not one of blueVM
    vm = manager.current_vm()
    vmmBlueVM.show_instance(manager, conn, page="setup", vm_uuid=vm.get_uuid() if vm else None)


def setup_menu(manager):
    """
    Insert the top-level "blueVM" menu before "Help" in the menubar of the
    manager window (vmmManager). vmmManager.__init__ calls this once.
    """
    menu = Gtk.Menu()
    for label, callback in (
        (_("_Host Check..."), _host_check_cb),
        (_("_New Windows VM..."), _new_vm_cb),
        (_("Continue _Setup..."), _continue_setup_cb),
    ):
        item = Gtk.MenuItem.new_with_mnemonic(label)
        item.connect("activate", callback, manager)
        menu.add(item)

    item = Gtk.MenuItem.new_with_mnemonic(_("_blueVM"))
    item.set_submenu(menu)
    item.show_all()

    menubar = manager.widget("menubar1")
    items = menubar.get_children()
    # "Help" is menuitem7 in ui/manager.ui. Append if it ever goes away.
    help_item = manager.builder.get_object("menuitem7")
    position = items.index(help_item) if help_item in items else len(items)
    menubar.insert(item, position)
    log.debug("Added the blueVM menu at menubar position %s", position)
