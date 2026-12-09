"""Backend nativo StatusNotifierItem + DBusMenu en Python puro (sin X11 ni GI).

Habla directamente con `org.kde.StatusNotifierWatcher` (en GNOME provisto por
`ubuntu-appindicators@ubuntu.com`) usando el transporte D-Bus stdlib de
`tray_dbus.py`.

Ventajas arquitectonicas:
  - CERO ventanas X11 / XEmbed: nunca compite con Mutter ni `mutter-x11-frames`
    durante bloqueo, suspension o reanudacion.
  - CERO dependencias de PyGObject / GTK3: funciona igual en `.venv`, Python
    del sistema y AppImage empaquetado sin acoplar librerias nativas del host.
  - Menu contextual nativo completo via `com.canonical.dbusmenu`.
  - Recuperacion automatica e idempotente ante desactivacion/reactivacion de
    `ubuntu-appindicators@ubuntu.com`, bloqueo de pantalla, suspension/resume
    y reinicio de GNOME Shell sin duplicar iconos.
"""
from __future__ import annotations

import logging
import os
import queue
import selectors
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .tray_dbus import (
    DBusConnection,
    DBusError,
    DBusMessage,
    MSG_ERROR,
    MSG_METHOD_CALL,
    MSG_METHOD_RETURN,
    MSG_SIGNAL,
    Variant,
    resolve_session_bus_address,
    resolve_system_bus_address,
)
from .tray_lifecycle import (
    MenuEntry,
    TrayBackend,
    TrayBackendError,
    TraySnapshot,
    TrayState,
)

log = logging.getLogger("club_autotalplay.tray.sni")

SNI_WATCHER_BUS = "org.kde.StatusNotifierWatcher"
SNI_WATCHER_PATH = "/StatusNotifierWatcher"
SNI_ITEM_IFACE = "org.kde.StatusNotifierItem"
SNI_ITEM_PATH = "/StatusNotifierItem"
DBUSMENU_IFACE = "com.canonical.dbusmenu"
DBUSMENU_PATH = "/MenuBar"

_INTROSPECT_ROOT = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
"http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <node name="StatusNotifierItem"/>
  <node name="MenuBar"/>
</node>
"""

_INTROSPECT_ITEM = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
"http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get">
      <arg name="interface" type="s" direction="in"/>
      <arg name="property" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="GetAll">
      <arg name="interface" type="s" direction="in"/>
      <arg name="properties" type="a{sv}" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml" type="s" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/>
    <method name="GetMachineId">
      <arg name="machine_uuid" type="s" direction="out"/>
    </method>
  </interface>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="XAyatanaSecondaryActivate">
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg name="token" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

_INTROSPECT_MENU = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
"http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get">
      <arg name="interface" type="s" direction="in"/>
      <arg name="property" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="GetAll">
      <arg name="interface" type="s" direction="in"/>
      <arg name="properties" type="a{sv}" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml" type="s" direction="out"/>
    </method>
  </interface>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
  </interface>
</node>
"""


def load_argb32_pixmap(icon_path: str) -> List[Tuple[int, int, bytes]]:
    """Convierte un PNG a lista `[(width, height, argb32_be_bytes)]` para SNI."""
    if not icon_path or not os.path.exists(icon_path):
        return []
    try:
        from PIL import Image

        with Image.open(icon_path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            raw = rgba.tobytes()
            argb = bytearray(len(raw))
            argb[0::4] = raw[3::4]
            argb[1::4] = raw[0::4]
            argb[2::4] = raw[1::4]
            argb[3::4] = raw[2::4]
            return [(w, h, bytes(argb))]
    except Exception as exc:
        log.debug("sni: no pude cargar pixmap %s: %s", icon_path, exc)
        return []


class StatusNotifierBackend(TrayBackend):
    """Backend de bandeja nativo StatusNotifierItem + DBusMenu sobre D-Bus."""

    name = "sni-dbus"
    supports_menu = True

    def __init__(
        self,
        *,
        app_id: str = "club-autotalplay",
        session_bus_address: Optional[str] = None,
        system_bus_address: Optional[str] = None,
        session_conn_factory: Optional[Callable[[], DBusConnection]] = None,
        system_conn_factory: Optional[Callable[[], Optional[DBusConnection]]] = None,
        pixmap_loader: Optional[Callable[[str], List[Tuple[int, int, bytes]]]] = None,
        enable_system_bus: bool = True,
    ) -> None:
        super().__init__()
        self._app_id = app_id
        self._session_addr = session_bus_address
        self._system_addr = system_bus_address
        self._session_conn_factory = session_conn_factory
        self._system_conn_factory = system_conn_factory
        self._pixmap_loader = pixmap_loader or load_argb32_pixmap
        self._enable_system_bus = enable_system_bus

        self._session_conn: Optional[DBusConnection] = None
        self._system_conn: Optional[DBusConnection] = None
        self._wakeup_r: Optional[int] = None
        self._wakeup_w: Optional[int] = None
        self._cmd_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._loop_exited = threading.Event()

        self._menu_items_by_id: Dict[int, MenuEntry] = {}
        self._default_entry: Optional[MenuEntry] = None
        self._menu_revision = 1
        self._pixmap_cache: Dict[str, List[Tuple[int, int, bytes]]] = {}

        self._watcher_present = False
        self._screen_locked = False
        self._system_sleeping = False
        self._registered = False
        self._pending_register_serials: Dict[int, int] = {}
        self._pending_owner_serials: set[int] = set()
        self._last_emitted: Optional[TraySnapshot] = None
        self._status_value = "Passive"
        self._registration_count = 0

    @property
    def registration_count(self) -> int:
        return self._registration_count

    @property
    def is_registered(self) -> bool:
        return self._registered

    # --- ciclo de vida publico ---------------------------------------------

    def start(self, initial: TraySnapshot, menu: Sequence[MenuEntry]) -> None:
        with self._state_lock:
            if self.state is not TrayState.UNINITIALIZED:
                raise TrayBackendError(
                    f"StatusNotifierBackend ya iniciado (estado={self.state.value})"
                )
            self._lifecycle.transition(TrayState.STARTING, reason="start")
            self._latest_snapshot = initial
            self._set_menu_locked(menu)

        try:
            self._wakeup_r, self._wakeup_w = os.pipe()
            os.set_blocking(self._wakeup_r, False)
            os.set_blocking(self._wakeup_w, False)

            if self._session_conn_factory is not None:
                self._session_conn = self._session_conn_factory()
            else:
                addr = self._session_addr or resolve_session_bus_address()
                self._session_conn = DBusConnection(address=addr, timeout=2.0)
                self._session_conn.connect()

            # Suscripciones en session bus: Watcher y ScreenSaver
            self._session_conn.add_match(
                "type='signal',sender='org.freedesktop.DBus',"
                "interface='org.freedesktop.DBus',member='NameOwnerChanged',"
                f"arg0='{SNI_WATCHER_BUS}'"
            )
            self._session_conn.add_match(
                "type='signal',interface='org.gnome.ScreenSaver',"
                "member='ActiveChanged'"
            )

            # Estado inicial del watcher y bloqueo (sin bloquear indefinidamente)
            self._watcher_present = self._query_watcher_owner()
            self._screen_locked = self._query_screensaver_active()

            # Suscripcion opcional al bus del sistema para PrepareForSleep
            if self._enable_system_bus:
                self._connect_system_bus_best_effort()

            # Pre-carga del pixmap inicial
            self._get_pixmap(initial.icon_path)

            if self._watcher_present and not self._screen_locked:
                self._status_value = "Active"
                self._send_register_async()
            else:
                reason = (
                    "sesion bloqueada al iniciar"
                    if self._screen_locked
                    else "StatusNotifierWatcher ausente al iniciar"
                )
                self._status_value = "Passive"
                self._lifecycle.transition(TrayState.SUSPENDED, reason=reason)
        except Exception as exc:
            self._lifecycle.mark_failed(reason=f"fallo al iniciar SNI: {exc}")
            self._close_resources()
            raise TrayBackendError(f"no pude iniciar StatusNotifierBackend: {exc}") from exc

    def run_loop(self) -> None:
        if self.state is TrayState.STOPPED:
            self._loop_exited.set()
            return
        if self._session_conn is None or self._wakeup_r is None:
            raise TrayBackendError("StatusNotifierBackend.run_loop llamado sin start()")

        sel = selectors.DefaultSelector()
        try:
            sel.register(self._wakeup_r, selectors.EVENT_READ, data="wakeup")
            sel.register(self._session_conn.fileno(), selectors.EVENT_READ, data="session")
            if self._system_conn is not None and not self._system_conn.closed:
                sel.register(self._system_conn.fileno(), selectors.EVENT_READ, data="system")

            # Procesar cualquier mensaje recibido durante la fase de start()
            self._drain_session_messages()

            while not self._stop_event.is_set() and not self._lifecycle.is_terminal:
                self._process_commands()
                if self._stop_event.is_set() or self._lifecycle.is_terminal:
                    break
                try:
                    events = sel.select(timeout=1.0)
                except OSError:
                    break
                for key, _ in events:
                    if key.data == "wakeup":
                        self._drain_wakeup()
                        self._process_commands()
                    elif key.data == "session":
                        if not self._drain_session_messages():
                            if not self._stop_event.is_set():
                                self._lifecycle.mark_failed(
                                    reason="conexion D-Bus de sesion cerrada"
                                )
                            self._stop_event.set()
                            break
                    elif key.data == "system":
                        if not self._drain_system_messages():
                            # Perdida del bus del sistema no debe tumbar la bandeja
                            try:
                                sel.unregister(key.fileobj)
                            except Exception:
                                pass
                            if self._system_conn is not None:
                                self._system_conn.close()
                                self._system_conn = None
        finally:
            try:
                sel.close()
            except Exception:
                pass
            self._close_resources()
            if not self._lifecycle.is_terminal and self.state is not TrayState.FAILED:
                self._lifecycle.mark_stopped(reason="loop terminado")
            self._loop_exited.set()

    def update(self, snapshot: TraySnapshot) -> bool:
        with self._state_lock:
            self._latest_snapshot = snapshot
            if not self._lifecycle.allows_updates:
                return False
            gen = self._lifecycle.generation
        self._enqueue(("update", (gen, snapshot)))
        return True

    def suspend(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal or self.state is TrayState.SUSPENDED:
                return
            if self.state in (TrayState.ACTIVE, TrayState.STARTING, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "suspend")
            self._registered = False
            self._status_value = "Passive"
            self._lifecycle.transition(TrayState.SUSPENDED, reason=reason or "suspend")
        self._enqueue(("suspend", reason))

    def recover(self, reason: str = "") -> bool:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return False
            if self.state is TrayState.ACTIVE and self._registered:
                return True
            if self._screen_locked or self._system_sleeping:
                return False
            self._lifecycle.transition(TrayState.RECOVERING, reason=reason or "recover")
        self._enqueue(("recover", reason))
        return True

    def stop(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return
            if self.state in (TrayState.ACTIVE, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "stop")
            self._registered = False
            self._status_value = "Passive"
            self._lifecycle.mark_stopped(reason=reason or "stop")
        self._stop_event.set()
        self._enqueue(("stop", reason))

    # --- inicializacion interna --------------------------------------------

    def _set_menu_locked(self, menu: Sequence[MenuEntry]) -> None:
        self._menu = tuple(menu)
        self._menu_items_by_id.clear()
        self._default_entry = None
        for idx, entry in enumerate(self._menu, start=1):
            self._menu_items_by_id[idx] = entry
            if entry.default and not entry.separator and self._default_entry is None:
                self._default_entry = entry

    def _connect_system_bus_best_effort(self) -> None:
        try:
            if self._system_conn_factory is not None:
                self._system_conn = self._system_conn_factory()
            else:
                addr = self._system_addr or resolve_system_bus_address()
                if not addr:
                    return
                conn = DBusConnection(address=addr, timeout=1.0)
                conn.connect()
                self._system_conn = conn
            if self._system_conn is not None:
                self._system_conn.add_match(
                    "type='signal',interface='org.freedesktop.login1.Manager',"
                    "member='PrepareForSleep'"
                )
        except Exception as exc:
            log.debug("sni: monitor PrepareForSleep no disponible (%s)", exc)
            if self._system_conn is not None:
                self._system_conn.close()
                self._system_conn = None

    def _query_watcher_owner(self) -> bool:
        assert self._session_conn is not None
        try:
            reply = self._session_conn.call(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="NameHasOwner",
                signature="s",
                body=(SNI_WATCHER_BUS,),
                timeout=1.0,
            )
            return bool(reply.body and reply.body[0])
        except DBusError:
            return False

    def _query_screensaver_active(self) -> bool:
        assert self._session_conn is not None
        try:
            reply = self._session_conn.call(
                destination="org.gnome.ScreenSaver",
                path="/org/gnome/ScreenSaver",
                interface="org.gnome.ScreenSaver",
                member="GetActive",
                timeout=0.5,
            )
            return bool(reply.body and reply.body[0])
        except DBusError:
            return False

    # --- cola de comandos y wakeup -----------------------------------------

    def _enqueue(self, item: Tuple[str, Any]) -> None:
        self._cmd_queue.put(item)
        fd = self._wakeup_w
        if fd is not None:
            try:
                os.write(fd, b"x")
            except OSError:
                pass

    def _drain_wakeup(self) -> None:
        fd = self._wakeup_r
        if fd is None:
            return
        try:
            while os.read(fd, 1024):
                pass
        except BlockingIOError:
            pass
        except OSError:
            pass

    def _process_commands(self) -> None:
        while True:
            try:
                cmd, payload = self._cmd_queue.get_nowait()
            except queue.Empty:
                break
            if cmd == "stop":
                self._emit_passive_best_effort()
                return
            if cmd == "suspend":
                self._emit_passive_best_effort()
            elif cmd == "recover":
                self._handle_recover_command(str(payload or "recover"))
            elif cmd == "update":
                gen, snap = payload
                self._handle_update_command(gen, snap)

    def _emit_passive_best_effort(self) -> None:
        if self._session_conn is None or self._session_conn.closed:
            return
        try:
            self._session_conn.send_signal(
                path=SNI_ITEM_PATH,
                interface=SNI_ITEM_IFACE,
                member="NewStatus",
                signature="s",
                body=("Passive",),
            )
        except DBusError:
            pass

    def _handle_update_command(self, expected_gen: int, snap: TraySnapshot) -> None:
        if not self._lifecycle.is_generation_current(expected_gen):
            return
        if not self._lifecycle.allows_updates or not self._registered:
            return
        if self._session_conn is None or self._session_conn.closed:
            return
        prev = self._last_emitted
        icon_changed = prev is None or prev.icon_path != snap.icon_path or prev.state_name != snap.state_name
        title_changed = prev is None or prev.title != snap.title
        if icon_changed:
            self._get_pixmap(snap.icon_path)
            try:
                self._session_conn.send_signal(
                    path=SNI_ITEM_PATH,
                    interface=SNI_ITEM_IFACE,
                    member="NewIcon",
                )
            except DBusError as exc:
                log.debug("sni: error enviando NewIcon: %s", exc)
        if title_changed:
            try:
                self._session_conn.send_signal(
                    path=SNI_ITEM_PATH,
                    interface=SNI_ITEM_IFACE,
                    member="NewTitle",
                )
            except DBusError as exc:
                log.debug("sni: error enviando NewTitle: %s", exc)
        self._last_emitted = snap

    def _handle_recover_command(self, reason: str) -> None:
        if self._lifecycle.is_terminal or self._session_conn is None or self._session_conn.closed:
            return
        if self._screen_locked or self._system_sleeping:
            self._lifecycle.transition(TrayState.SUSPENDED, reason="aun bloqueado/suspendido")
            return
        if not self._watcher_present:
            # Consultar de forma asincrona si ya volvio el watcher (sin bloquear el loop)
            try:
                serial = self._session_conn.call_async(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="NameHasOwner",
                    signature="s",
                    body=(SNI_WATCHER_BUS,),
                )
                self._pending_owner_serials.add(serial)
            except DBusError:
                self._lifecycle.transition(TrayState.SUSPENDED, reason="watcher no disponible")
            return
        self._status_value = "Active"
        self._send_register_async()

    def _send_register_async(self) -> None:
        if self._session_conn is None or self._session_conn.closed:
            return
        if self._lifecycle.is_terminal:
            return
        # Evitar registros simultaneos en vuelo
        if self._pending_register_serials:
            return
        try:
            serial = self._session_conn.call_async(
                destination=SNI_WATCHER_BUS,
                path=SNI_WATCHER_PATH,
                interface=SNI_WATCHER_BUS,
                member="RegisterStatusNotifierItem",
                signature="s",
                body=(SNI_ITEM_PATH,),
            )
            self._pending_register_serials[serial] = self._lifecycle.generation
        except DBusError as exc:
            log.debug("sni: fallo enviando RegisterStatusNotifierItem: %s", exc)
            self._lifecycle.transition(TrayState.SUSPENDED, reason="error de registro")

    # --- despacho de mensajes D-Bus ----------------------------------------

    def _drain_session_messages(self) -> bool:
        if self._session_conn is None:
            return False
        msgs = self._session_conn.read_available()
        if msgs is None:
            return False
        for msg in msgs:
            if self._lifecycle.is_terminal:
                break
            self._handle_session_message(msg)
        return True

    def _drain_system_messages(self) -> bool:
        if self._system_conn is None:
            return False
        msgs = self._system_conn.read_available()
        if msgs is None:
            return False
        for msg in msgs:
            if self._lifecycle.is_terminal:
                break
            if (
                msg.msg_type == MSG_SIGNAL
                and msg.interface == "org.freedesktop.login1.Manager"
                and msg.member == "PrepareForSleep"
                and msg.body
            ):
                starting = bool(msg.body[0])
                self._on_prepare_for_sleep(starting)
        return True

    def _handle_session_message(self, msg: DBusMessage) -> None:
        if msg.msg_type in (MSG_METHOD_RETURN, MSG_ERROR):
            self._handle_reply(msg)
        elif msg.msg_type == MSG_SIGNAL:
            self._handle_signal(msg)
        elif msg.msg_type == MSG_METHOD_CALL:
            self._handle_method_call(msg)

    def _handle_reply(self, msg: DBusMessage) -> None:
        rserial = msg.reply_serial
        if rserial in self._pending_register_serials:
            expected_gen = self._pending_register_serials.pop(rserial)
            if not self._lifecycle.is_generation_current(expected_gen):
                return
            if msg.msg_type == MSG_METHOD_RETURN:
                self._registered = True
                self._registration_count += 1
                self._status_value = "Active"
                self._lifecycle.transition(TrayState.ACTIVE, reason="registrado en StatusNotifierWatcher")
                self._emit_full_refresh()
            else:
                log.info(
                    "sni: RegisterStatusNotifierItem respondio error (%s); esperando watcher",
                    msg.error_name,
                )
                self._registered = False
                self._status_value = "Passive"
                self._lifecycle.transition(TrayState.SUSPENDED, reason=f"registro diferido ({msg.error_name})")
        elif rserial in self._pending_owner_serials:
            self._pending_owner_serials.discard(rserial)
            if msg.msg_type == MSG_METHOD_RETURN and msg.body and bool(msg.body[0]):
                self._watcher_present = True
                if not self._screen_locked and not self._system_sleeping and not self._lifecycle.is_terminal:
                    self._status_value = "Active"
                    self._send_register_async()
            else:
                self._watcher_present = False
                self._lifecycle.transition(TrayState.SUSPENDED, reason="watcher sigue ausente")

    def _handle_signal(self, msg: DBusMessage) -> None:
        if (
            msg.interface == "org.freedesktop.DBus"
            and msg.member == "NameOwnerChanged"
            and len(msg.body) >= 3
        ):
            name, _old_owner, new_owner = msg.body[0], msg.body[1], msg.body[2]
            if name == SNI_WATCHER_BUS:
                self._on_watcher_owner_changed(str(new_owner or ""))
        elif (
            msg.interface == "org.gnome.ScreenSaver"
            and msg.member == "ActiveChanged"
            and msg.body
        ):
            self._on_screensaver_changed(bool(msg.body[0]))

    def _on_watcher_owner_changed(self, new_owner: str) -> None:
        if not new_owner:
            self._watcher_present = False
            self._pending_register_serials.clear()
            self.suspend(reason="StatusNotifierWatcher desaparecio")
        else:
            self._watcher_present = True
            self._registered = False
            self._pending_register_serials.clear()
            if not self._screen_locked and not self._system_sleeping:
                self.recover(reason="StatusNotifierWatcher disponible")

    def _on_screensaver_changed(self, active: bool) -> None:
        self._screen_locked = active
        if active:
            self.suspend(reason="pantalla bloqueada")
        elif self._watcher_present and not self._system_sleeping:
            self.recover(reason="pantalla desbloqueada")

    def _on_prepare_for_sleep(self, starting: bool) -> None:
        self._system_sleeping = starting
        if starting:
            self.suspend(reason="PrepareForSleep(True)")
        elif not self._screen_locked:
            self.recover(reason="PrepareForSleep(False)")

    def _emit_full_refresh(self) -> None:
        if self._session_conn is None or self._session_conn.closed:
            return
        snap = self.latest_snapshot
        try:
            self._session_conn.send_signal(
                path=SNI_ITEM_PATH,
                interface=SNI_ITEM_IFACE,
                member="NewStatus",
                signature="s",
                body=(self._status_value,),
            )
            self._session_conn.send_signal(
                path=SNI_ITEM_PATH,
                interface=SNI_ITEM_IFACE,
                member="NewIcon",
            )
            self._session_conn.send_signal(
                path=SNI_ITEM_PATH,
                interface=SNI_ITEM_IFACE,
                member="NewTitle",
            )
            self._last_emitted = snap
        except DBusError:
            pass

    # --- servicio de objetos D-Bus (/StatusNotifierItem y /MenuBar) --------

    def _handle_method_call(self, msg: DBusMessage) -> None:
        assert self._session_conn is not None
        iface = msg.interface or ""
        member = msg.member or ""
        path = msg.path or ""

        try:
            if iface == "org.freedesktop.DBus.Peer":
                if member == "Ping":
                    self._session_conn.send_return(msg)
                elif member == "GetMachineId":
                    self._session_conn.send_return(msg, "s", ("club-autotalplay",))
                else:
                    self._session_conn.send_error(
                        msg, "org.freedesktop.DBus.Error.UnknownMethod", member
                    )
                return

            if iface == "org.freedesktop.DBus.Introspectable" and member == "Introspect":
                xml = (
                    _INTROSPECT_ITEM
                    if path == SNI_ITEM_PATH
                    else _INTROSPECT_MENU
                    if path == DBUSMENU_PATH
                    else _INTROSPECT_ROOT
                )
                self._session_conn.send_return(msg, "s", (xml,))
                return

            if iface == "org.freedesktop.DBus.Properties":
                self._handle_properties_call(msg)
                return

            if path == SNI_ITEM_PATH and (iface == SNI_ITEM_IFACE or not iface):
                self._handle_sni_call(msg)
                return

            if path == DBUSMENU_PATH and (iface == DBUSMENU_IFACE or not iface):
                self._handle_dbusmenu_call(msg)
                return

            self._session_conn.send_error(
                msg,
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"{path}:{iface}.{member}",
            )
        except Exception as exc:
            log.debug("sni: excepcion atendiendo %s.%s: %s", iface, member, exc)
            try:
                self._session_conn.send_error(
                    msg, "org.freedesktop.DBus.Error.Failed", str(exc)
                )
            except DBusError:
                pass

    def _sni_properties(self) -> Dict[str, Variant]:
        snap = self.latest_snapshot
        title = snap.title if snap else "Club-AutotalPlay"
        pixmap = self._get_pixmap(snap.icon_path) if snap else []
        return {
            "Category": Variant("s", "ApplicationStatus"),
            "Id": Variant("s", self._app_id),
            "Title": Variant("s", title),
            "Status": Variant("s", self._status_value),
            "WindowId": Variant("i", 0),
            # IconName vacio fuerza el uso de IconPixmap (ARGB32 directo, inmune
            # a rutas temporales del AppImage y caches de temas de iconos).
            "IconName": Variant("s", ""),
            "IconThemePath": Variant("s", ""),
            "IconPixmap": Variant("a(iiay)", pixmap),
            "IconAccessibleDesc": Variant("s", title),
            "OverlayIconName": Variant("s", ""),
            "OverlayIconPixmap": Variant("a(iiay)", []),
            "AttentionIconName": Variant("s", ""),
            "AttentionIconPixmap": Variant("a(iiay)", []),
            "AttentionMovieName": Variant("s", ""),
            "ToolTip": Variant("(sa(iiay)ss)", ("", [], title, "")),
            "Menu": Variant("o", DBUSMENU_PATH),
            "ItemIsMenu": Variant("b", False),
        }

    def _dbusmenu_properties(self) -> Dict[str, Variant]:
        return {
            "Version": Variant("u", 3),
            "TextDirection": Variant("s", "ltr"),
            "Status": Variant("s", "normal"),
            "IconThemePath": Variant("as", []),
        }

    def _handle_properties_call(self, msg: DBusMessage) -> None:
        assert self._session_conn is not None
        member = msg.member
        if member == "Get" and len(msg.body) >= 2:
            req_iface, prop_name = str(msg.body[0]), str(msg.body[1])
            props = (
                self._sni_properties()
                if req_iface == SNI_ITEM_IFACE
                else self._dbusmenu_properties()
                if req_iface == DBUSMENU_IFACE
                else {}
            )
            if prop_name in props:
                self._session_conn.send_return(msg, "v", (props[prop_name],))
            else:
                self._session_conn.send_error(
                    msg,
                    "org.freedesktop.DBus.Error.InvalidArgs",
                    f"Propiedad desconocida: {req_iface}.{prop_name}",
                )
            return

        if member == "GetAll" and len(msg.body) >= 1:
            req_iface = str(msg.body[0])
            props = (
                self._sni_properties()
                if req_iface == SNI_ITEM_IFACE
                else self._dbusmenu_properties()
                if req_iface == DBUSMENU_IFACE
                else {}
            )
            self._session_conn.send_return(msg, "a{sv}", (props,))
            return

        self._session_conn.send_error(
            msg, "org.freedesktop.DBus.Error.UnknownMethod", str(member)
        )

    def _handle_sni_call(self, msg: DBusMessage) -> None:
        assert self._session_conn is not None
        member = msg.member
        if member in ("Activate", "SecondaryActivate", "XAyatanaSecondaryActivate"):
            self._session_conn.send_return(msg)
            if self._default_entry is not None:
                self._invoke_callback_safely(self._default_entry)
        elif member in ("ContextMenu", "Scroll", "ProvideXdgActivationToken"):
            self._session_conn.send_return(msg)
        else:
            self._session_conn.send_error(
                msg, "org.freedesktop.DBus.Error.UnknownMethod", str(member)
            )

    def _menu_item_props(self, entry: MenuEntry) -> Dict[str, Variant]:
        if entry.separator:
            return {
                "type": Variant("s", "separator"),
                "visible": Variant("b", True),
            }
        return {
            "type": Variant("s", "standard"),
            "label": Variant("s", entry.label),
            "enabled": Variant("b", bool(entry.enabled)),
            "visible": Variant("b", True),
        }

    def _build_layout_node(
        self, parent_id: int, recursion_depth: int
    ) -> Tuple[int, Dict[str, Variant], List[Variant]]:
        if parent_id == 0:
            root_props = {"children-display": Variant("s", "submenu")}
            children: List[Variant] = []
            if recursion_depth != 0:
                for item_id, entry in self._menu_items_by_id.items():
                    children.append(
                        Variant(
                            "(ia{sv}av)",
                            (item_id, self._menu_item_props(entry), []),
                        )
                    )
            return (0, root_props, children)
        entry = self._menu_items_by_id.get(parent_id)
        if entry is None:
            return (parent_id, {}, [])
        return (parent_id, self._menu_item_props(entry), [])

    def _handle_dbusmenu_call(self, msg: DBusMessage) -> None:
        assert self._session_conn is not None
        member = msg.member
        if member == "GetLayout":
            parent_id = int(msg.body[0]) if len(msg.body) > 0 else 0
            depth = int(msg.body[1]) if len(msg.body) > 1 else -1
            layout = self._build_layout_node(parent_id, depth)
            self._session_conn.send_return(
                msg, "u(ia{sv}av)", (self._menu_revision, layout)
            )
            return
        if member == "GetGroupProperties":
            ids = list(msg.body[0]) if msg.body else []
            if not ids:
                ids = [0, *self._menu_items_by_id.keys()]
            out: List[Tuple[int, Dict[str, Variant]]] = []
            for item_id in ids:
                if item_id == 0:
                    out.append((0, {"children-display": Variant("s", "submenu")}))
                elif item_id in self._menu_items_by_id:
                    out.append((item_id, self._menu_item_props(self._menu_items_by_id[item_id])))
            self._session_conn.send_return(msg, "a(ia{sv})", (out,))
            return
        if member == "GetProperty" and len(msg.body) >= 2:
            item_id, prop_name = int(msg.body[0]), str(msg.body[1])
            props = (
                {"children-display": Variant("s", "submenu")}
                if item_id == 0
                else self._menu_item_props(self._menu_items_by_id[item_id])
                if item_id in self._menu_items_by_id
                else {}
            )
            val = props.get(prop_name, Variant("s", ""))
            self._session_conn.send_return(msg, "v", (val,))
            return
        if member == "AboutToShow":
            self._session_conn.send_return(msg, "b", (False,))
            return
        if member == "AboutToShowGroup":
            self._session_conn.send_return(msg, "aiai", ([], []))
            return
        if member == "Event" and len(msg.body) >= 2:
            item_id = int(msg.body[0])
            event_id = str(msg.body[1])
            self._session_conn.send_return(msg)
            if event_id == "clicked":
                entry = self._menu_items_by_id.get(item_id)
                if entry is not None:
                    self._invoke_callback_safely(entry)
            return
        if member == "EventGroup" and msg.body:
            events = msg.body[0]
            self._session_conn.send_return(msg, "ai", ([],))
            for ev in events:
                if len(ev) >= 2 and str(ev[1]) == "clicked":
                    entry = self._menu_items_by_id.get(int(ev[0]))
                    if entry is not None:
                        self._invoke_callback_safely(entry)
            return
        self._session_conn.send_error(
            msg, "org.freedesktop.DBus.Error.UnknownMethod", str(member)
        )

    def _invoke_callback_safely(self, entry: MenuEntry) -> None:
        if not self._lifecycle.allows_callbacks:
            log.debug("sni: callback ignorado fuera de estado activo (%s)", entry.id)
            return
        cb = entry.callback
        if cb is None or not entry.enabled or entry.separator:
            return
        expected_gen = self._lifecycle.generation

        def _runner() -> None:
            if not self._lifecycle.is_generation_current(expected_gen):
                return
            try:
                cb()
            except Exception as exc:
                log.error("sni: error en accion de menu '%s': %s", entry.id, exc)

        threading.Thread(
            target=_runner, daemon=True, name=f"tray-action-{entry.id}"
        ).start()

    def _get_pixmap(self, icon_path: str) -> List[Tuple[int, int, bytes]]:
        if not icon_path:
            return []
        cached = self._pixmap_cache.get(icon_path)
        if cached is not None:
            return cached
        loaded = self._pixmap_loader(icon_path)
        self._pixmap_cache[icon_path] = loaded
        return loaded

    def _close_resources(self) -> None:
        if self._session_conn is not None:
            self._session_conn.close()
            self._session_conn = None
        if self._system_conn is not None:
            self._system_conn.close()
            self._system_conn = None
        for attr in ("_wakeup_r", "_wakeup_w"):
            fd = getattr(self, attr)
            if fd is not None:
                setattr(self, attr, None)
                try:
                    os.close(fd)
                except OSError:
                    pass
