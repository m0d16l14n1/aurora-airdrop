# SPDX-License-Identifier: GPL-2.0-only
"""The AWDL icon in the panel, next to Wi-Fi and Bluetooth.

A StatusNotifierItem with a com.canonical.dbusmenu menu, both over GDBus, so it needs nothing
beyond what the window already uses. Plasma's system tray and Waybar's tray (Omarchy, Hyprland)
show it natively; GNOME shows it with the AppIndicator extension (Ubuntu and some Fedora spins
ship it on). Click: open the window. Menu: AWDL on/off, Discoverable, the requests waiting for an
answer (Accept / Decline), Open, Quit.

The item lives in the background instance of the app (`aurora-awdl-gtk --background`, the
autostart entry), so it is there whenever the session is.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable, Optional

from gi.repository import Gio, GLib

LOG = logging.getLogger("aurora-awdl.tray")

ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"

ICON_ON = "org.aurora.Awdl-symbolic"
ICON_OFF = "org.aurora.Awdl-off-symbolic"
ICON_ATTENTION = "org.aurora.Awdl-attention-symbolic"

ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/><arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/><arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/><arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/><arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/><arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/><arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/><arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/><arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/><arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/><arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated"><arg name="revision" type="u"/><arg name="parent" type="i"/></signal>
    <signal name="ItemActivationRequested"><arg name="id" type="i"/><arg name="timestamp" type="u"/></signal>
  </interface>
</node>
"""


def plain(text: str) -> str:
    """A menu label from outside text: dbusmenu reads "_" as a mnemonic marker."""
    return text.replace("_", "__")


class MenuItem:
    def __init__(self, label: str = "", action: Optional[Callable[[], None]] = None, *,
                 separator: bool = False, check: Optional[bool] = None, enabled: bool = True,
                 icon: str = "") -> None:
        self.label, self.action, self.separator = label, action, separator
        self.check, self.enabled, self.icon = check, enabled, icon

    def props(self) -> dict:
        if self.separator:
            return {"type": GLib.Variant("s", "separator")}
        p = {"label": GLib.Variant("s", self.label), "enabled": GLib.Variant("b", self.enabled)}
        if self.check is not None:
            p["toggle-type"] = GLib.Variant("s", "checkmark")
            p["toggle-state"] = GLib.Variant("i", 1 if self.check else 0)
        if self.icon:
            p["icon-name"] = GLib.Variant("s", self.icon)
        return p


class Tray:
    """The panel icon. `app` gives: state (dict), offers (dict id -> offer), show_window(),
    set_enabled(bool), set_discoverable(bool), answer(id, bool), quit()."""

    def __init__(self, app) -> None:
        self.app = app
        self.conn: Optional[Gio.DBusConnection] = None
        self.items: list[MenuItem] = []
        self.revision = 1
        self.registered = False
        self.icon_dir = ""
        src = Path(__file__).resolve().parent.parent / "packaging" / "icons"
        if (src / f"{ICON_ON}.svg").is_file():
            self.icon_dir = str(src)  # running from a checkout
        self._ids: list[int] = []
        self._watch = 0
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # -------------------------------------------------------------- setup

    def start(self) -> bool:
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as err:
            LOG.info("No session bus for the tray icon: %s", err.message)
            return False
        item = Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self._ids.append(self.conn.register_object(ITEM_PATH, item, self._item_call, self._item_prop, None))
        self._ids.append(self.conn.register_object(MENU_PATH, menu, self._menu_call, self._menu_prop, None))
        Gio.bus_own_name_on_connection(self.conn, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
        # Register now and again whenever a tray host (re)starts: a Plasma or Waybar restart
        self._watch = Gio.bus_watch_name_on_connection(self.conn, WATCHER, Gio.BusNameWatcherFlags.NONE,
                                                       self._watcher_up, self._watcher_down)
        self.rebuild()
        return True

    def stop(self) -> None:
        if self.conn is None:
            return
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
        for i in self._ids:
            self.conn.unregister_object(i)
        self._ids, self.conn = [], None

    def _watcher_up(self, conn, _name, _owner) -> None:
        conn.call(WATCHER, WATCHER_PATH, WATCHER, "RegisterStatusNotifierItem",
                  GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, 5000, None,
                  self._registered, None)

    def _registered(self, conn, res, _u) -> None:
        try:
            conn.call_finish(res)
            self.registered = True
            LOG.info("Tray icon registered")
            self.app.tray_registered()
        except GLib.Error as err:
            LOG.info("Tray host refused the icon: %s", err.message)

    def _watcher_down(self, _conn, _name) -> None:
        self.registered = False

    # -------------------------------------------------------------- state

    def _status(self) -> tuple[str, str, str]:
        """(Status, IconName, tooltip line) from the service state."""
        st = self.app.tray_state()
        if self.app.offers:
            n = len(self.app.offers)
            return "NeedsAttention", ICON_ATTENTION, f"{n} request{'s' if n > 1 else ''} waiting"
        if not st.get("available", True) or st.get("status") in ("unavailable", "error"):
            return "Active", ICON_OFF, st.get("detail") or "Not available"
        if not st.get("enabled"):
            return "Active", ICON_OFF, "Off"
        if st.get("discoverable", st.get("receiving")):
            return "Active", ICON_ON, "On · discoverable"
        return "Active", ICON_ON, "On · not discoverable"

    def rebuild(self) -> None:
        """Rebuild the menu and icon from the app's state; call after every change."""
        st = self.app.tray_state()
        on = bool(st.get("enabled"))
        usable = st.get("available", True) and st.get("status") not in ("unavailable",)
        items = [MenuItem("Open AWDL", self.app.show_window),
                 MenuItem(separator=True),
                 MenuItem("AWDL", lambda: self.app.set_enabled(not on), check=on, enabled=bool(usable)),
                 MenuItem("Discoverable", lambda d=bool(st.get("discoverable", st.get("receiving"))):
                          self.app.set_discoverable(not d),
                          check=bool(st.get("discoverable", st.get("receiving"))), enabled=on)]
        offers = list(self.app.offers.values())
        if offers:
            items.append(MenuItem(separator=True))
            for o in offers[:5]:
                sender = o.get("sender") or "Someone nearby"
                files = o.get("files") or []
                what = files[0].get("name", "a file") if len(files) == 1 else f"{len(files)} items"
                items.append(MenuItem(plain(f"{sender}: {what}"), None, enabled=False))
                items.append(MenuItem("Accept", lambda oid=o["id"]: self.app.answer(oid, True)))
                items.append(MenuItem("Decline", lambda oid=o["id"]: self.app.answer(oid, False)))
        peers = self.app.tray_peers() if on else []
        if peers:
            items.append(MenuItem(separator=True))
            names = ", ".join(p.get("name") or "?" for p in peers[:3])
            more = f" and {len(peers) - 3} more" if len(peers) > 3 else ""
            items.append(MenuItem(plain(f"Nearby: {names}{more}"), self.app.show_window))
        items += [MenuItem(separator=True), MenuItem("Quit", self.app.quit_tray)]
        self.items = items
        self.revision += 1
        if self.conn is None:
            return
        self._emit_menu("LayoutUpdated", GLib.Variant("(ui)", (self.revision, 0)))
        status, _icon, _tip = self._status()
        for sig in ("NewIcon", "NewAttentionIcon", "NewToolTip"):
            self._emit_item(sig, None)
        self._emit_item("NewStatus", GLib.Variant("(s)", (status,)))

    def _emit_item(self, name: str, params) -> None:
        try:
            self.conn.emit_signal(None, ITEM_PATH, "org.kde.StatusNotifierItem", name, params)
        except GLib.Error as err:
            LOG.debug("tray signal %s: %s", name, err.message)

    def _emit_menu(self, name: str, params) -> None:
        try:
            self.conn.emit_signal(None, MENU_PATH, "com.canonical.dbusmenu", name, params)
        except GLib.Error as err:
            LOG.debug("menu signal %s: %s", name, err.message)

    # --------------------------------------------------------- the item

    def _item_prop(self, _c, _s, _p, _i, name):
        status, icon, tip = self._status()
        v = {
            "Category": GLib.Variant("s", "Communications"),
            "Id": GLib.Variant("s", "aurora-awdl"),
            "Title": GLib.Variant("s", "AWDL"),
            "Status": GLib.Variant("s", status),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", icon),
            "IconThemePath": GLib.Variant("s", self.icon_dir),
            "AttentionIconName": GLib.Variant("s", ICON_ATTENTION),
            "OverlayIconName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (icon, [], "AWDL", tip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        return v.get(name)

    def _item_call(self, _c, _s, _p, _i, method, params, inv) -> None:
        if method in ("Activate", "SecondaryActivate"):
            GLib.idle_add(lambda: (self.app.show_window(), False)[1])
        inv.return_value(None)

    # --------------------------------------------------------- the menu

    def _layout(self, depth: int):
        children = []
        if depth != 0:
            for i, it in enumerate(self.items, start=1):
                children.append(GLib.Variant("(ia{sv}av)", (i, it.props(), [])))
        root = {"children-display": GLib.Variant("s", "submenu")}
        return (0, root, children)

    def _menu_prop(self, _c, _s, _p, _i, name):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", [self.icon_dir] if self.icon_dir else []),
        }.get(name)

    def _menu_call(self, _c, _s, _p, _i, method, params, inv) -> None:
        if method == "GetLayout":
            parent, depth, _names = params.unpack()
            if parent == 0:
                layout = self._layout(depth)
            elif 1 <= parent <= len(self.items):
                layout = (parent, self.items[parent - 1].props(), [])
            else:
                inv.return_dbus_error("com.canonical.dbusmenu.Error.UnknownId", f"no item {parent}")
                return
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, layout)))
        elif method == "GetGroupProperties":
            ids, _names = params.unpack()
            ids = ids or list(range(1, len(self.items) + 1))
            out = [(i, self.items[i - 1].props()) for i in ids if 1 <= i <= len(self.items)]
            inv.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
        elif method == "GetProperty":
            i, name = params.unpack()
            props = self.items[i - 1].props() if 1 <= i <= len(self.items) else {}
            if name not in props:
                inv.return_dbus_error("com.canonical.dbusmenu.Error.UnknownProperty", name)
                return
            inv.return_value(GLib.Variant("(v)", (props[name],)))
        elif method == "Event":
            i, event, _data, _ts = params.unpack()
            self._event(i, event)
            inv.return_value(None)
        elif method == "EventGroup":
            (events,) = params.unpack()
            bad = []
            for i, event, _data, _ts in events:
                if not self._event(i, event):
                    bad.append(i)
            inv.return_value(GLib.Variant("(ai)", (bad,)))
        elif method == "AboutToShow":
            inv.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            inv.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            inv.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _event(self, i: int, event: str) -> bool:
        if not 1 <= i <= len(self.items):
            return False
        it = self.items[i - 1]
        if event == "clicked" and it.action is not None and it.enabled:
            GLib.idle_add(lambda: (it.action(), False)[1])
        return True
