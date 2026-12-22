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


def _host_check_cb(src_ignore, manager):
    conn = manager.current_conn()
    if conn is None:
        if vmmConnectionManager.get_instance().conns:
            hint = _("Select a connection in the main window, then try again.")
        else:
            # The list is empty: there is nothing to select
            hint = _("Add a connection with File > Add Connection, then try again.")
        manager.err.val_err(_("No connection is selected."), hint, title=_("Host Check"))
        return

    from .window import vmmBlueVM

    vmmBlueVM.show_instance(manager, conn)


def setup_menu(manager):
    """
    Insert the top-level "blueVM" menu before "Help" in the menubar of the
    manager window (vmmManager). vmmManager.__init__ calls this once.
    """
    host_check = Gtk.MenuItem.new_with_mnemonic(_("_Host Check..."))
    host_check.connect("activate", _host_check_cb, manager)

    menu = Gtk.Menu()
    menu.add(host_check)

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
