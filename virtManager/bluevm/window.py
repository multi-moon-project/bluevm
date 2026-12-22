# Copyright (C) 2026 blueVM contributors
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

"""
The blueVM window (ui/bluevm-window.ui): one window per connection, with a
notebook of blueVM pages. Phase 2 adds the Host Check page.
"""

from virtinst import log

from ..baseclass import vmmGObjectUI
from ..engine import vmmEngine
from .hostcheck import vmmBlueVMHostCheck


class vmmBlueVM(vmmGObjectUI):
    @classmethod
    def show_instance(cls, parentobj, conn):
        """Show the blueVM window of ``conn`` (a vmmConnection)."""
        try:
            # One window per connection, like vmmHost
            uri = conn.get_uri()
            if cls._instances is None:
                cls._instances = {}
            if uri not in cls._instances:
                cls._instances[uri] = vmmBlueVM(conn)
            cls._instances[uri].show()
        except Exception as e:  # pragma: no cover
            if not parentobj:
                raise
            parentobj.err.show_err(_("Error launching the blueVM window: %s") % str(e))

    def __init__(self, conn):
        vmmGObjectUI.__init__(self, "bluevm-window.ui", "vmm-bluevm")
        self.conn = conn

        self._hostcheck = vmmBlueVMHostCheck(self.conn, self.topwin)
        self.widget("hostcheck-align").pack_start(self._hostcheck.top_box, True, True, 0)

        self.builder.connect_signals(
            {
                "on_vmm_bluevm_delete_event": self.close,
                "on_bluevm_menu_view_manager_activate": self._view_manager_cb,
                "on_bluevm_menu_close_activate": self.close,
                "on_bluevm_menu_quit_activate": self._exit_app_cb,
                "on_bluevm_close_clicked": self.close,
            }
        )
        self.bind_escape_key_close()

        self.conn.connect("state-changed", self._conn_state_changed_cb)
        self._refresh_title()
        self._cleanup_on_conn_removed()

    #######################
    # Standard UI methods #
    #######################

    def show(self):
        log.debug("Showing blueVM window for %s", self.conn)
        vis = self.is_visible()
        self.topwin.present()
        if vis:
            return

        vmmEngine.get_instance().increment_window_counter()
        self._hostcheck.run_checks()

    def close(self, ignore1=None, ignore2=None):
        log.debug("Closing blueVM window for %s", self.conn)
        # close() is also the delete-event handler: GTK destroys the window
        # when it returns a false value, so say "handled" when it is hidden
        # already, for example on a second close request
        if not self.is_visible():
            return 1

        self.topwin.hide()
        vmmEngine.get_instance().decrement_window_counter()
        return 1

    def _cleanup(self):
        self._hostcheck.cleanup()
        self._hostcheck = None
        self.conn.disconnect_by_obj(self)
        self.conn = None

    ###########
    # Helpers #
    ###########

    def _refresh_title(self):
        self.topwin.set_title(
            _("%(connection)s - blueVM") % {"connection": self.conn.get_pretty_desc()}
        )

    ################
    # UI listeners #
    ################

    def _view_manager_cb(self, src_ignore):
        # This window keeps the app running when the manager is closed, like
        # the Connection Details window: offer the way back to the manager
        from ..manager import vmmManager

        vmmManager.get_instance(self).show()

    def _exit_app_cb(self, src_ignore):
        vmmEngine.get_instance().exit_app()

    def _conn_state_changed_cb(self, conn_ignore):
        self._refresh_title()
