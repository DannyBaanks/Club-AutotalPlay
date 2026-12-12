"""Pruebas unitarias e integracion del subsistema de bandeja (G1, G2, G3, G5).

Cubre:
  - Maquina de estados explicita (`TrayLifecycle` / `TrayState`) e invariantes.
  - Serializacion/deserializacion D-Bus v1 (`tray_dbus`), little y big endian.
  - `StatusNotifierBackend` (D-Bus nativo): inicio, registro, DBusMenu, clicks,
    retirada repetida, eventos tardios tras STOPPED, bloqueo/suspension/
    reanudacion, arranque con sesion bloqueada, reinicio de GNOME Shell sin
    duplicar iconos, doble inicializacion.
  - `AppIndicatorBackend` (GI): inicio/parada, `_NoFallbackIndicator` sin
    GtkStatusIcon XEmbed, `connection-changed`, callbacks tardios tras STOPPED.
  - `XEmbedBackend` y parche `pystray._xorg`: retirada ICCCM §4.1.4 con
    `UnmapNotify` sintetico a root y `_XEMBED_MAPPED=0`, cero round-trips antes
    de retirar, cero `grab_server`, destruccion durante `EXPOSE`, `MapNotify`
    tras `UnmapNotify`, `ReparentNotify` anomalo a root, recuperacion
    idempotente, eventos tardios tras STOPPED.
  - `TrayBackendFactory`: seleccion determinista en GNOME (con/sin GI, sesion
    bloqueada), escritorios X11 sin SNI, KDE/SNI, overrides y Windows/macOS.
  - `TrayController` y `TrayApp`: un unico backend activo, cambio limpio sin
    ventanas huerfanas, recuperacion acotada tras excepciones y terminacion
    limpia del hilo de vigilancia.
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import threading
import time
import types

import pytest

from club_autotalplay import tray
from club_autotalplay.tray_appindicator import AppIndicatorBackend
from club_autotalplay.tray_dbus import (
    DBusConnection,
    DBusMessage,
    MSG_ERROR,
    MSG_METHOD_CALL,
    MSG_METHOD_RETURN,
    MSG_SIGNAL,
    Variant,
    marshal_message,
    parse_unix_bus_address,
    unmarshal_message,
)
from club_autotalplay.tray_factory import BackendCapabilities, TrayBackendFactory
from club_autotalplay.tray_lifecycle import (
    MenuEntry,
    TrayBackend,
    TrayBackendError,
    TrayBackendUnavailableError,
    TrayLifecycle,
    TraySnapshot,
    TrayState,
)
from club_autotalplay.tray_sni import (
    DBUSMENU_IFACE,
    DBUSMENU_PATH,
    SNI_ITEM_IFACE,
    SNI_ITEM_PATH,
    SNI_WATCHER_BUS,
    SNI_WATCHER_PATH,
    StatusNotifierBackend,
)
from club_autotalplay.tray_xembed import (
    XEmbedBackend,
    icccm_withdraw_window,
    patch_pystray_xorg,
)


def _snap(state="online", title="Club-AutotalPlay — test", icon_path="/tmp/fake.png"):
    return TraySnapshot(state_name=state, title=title, icon_path=icon_path)


def _caps(**overrides) -> BackendCapabilities:
    base = dict(
        platform="linux",
        desktop="ubuntu:GNOME",
        session_type="x11",
        is_gnome=True,
        dbus_session_address="unix:path=/run/user/1000/bus",
        dbus_reachable=True,
        sni_watcher_available=True,
        sni_host_registered=True,
        sni_detail="StatusNotifierWatcher activo",
        screensaver_active=False,
        gnome_appindicator_extension_installed=True,
        gi_available=False,
        gi_namespace=None,
        gi_reason="PyGObject no disponible",
        x11_available=True,
        x11_reason="X11 disponible",
    )
    base.update(overrides)
    return BackendCapabilities(**base)


# ---------------------------------------------------------------------------
# Fake broker D-Bus en memoria sobre socketpair (determinista, sin daemon real)
# ---------------------------------------------------------------------------


class FakeDBusBroker:
    """Simula dbus-daemon + StatusNotifierWatcher + ScreenSaver sobre socketpair."""

    def __init__(
        self,
        *,
        watcher_owner: str = ":1.41",
        screensaver_active: bool = False,
        register_error: str | None = None,
    ) -> None:
        self.client_sock, self.server_sock = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM
        )
        self.watcher_owner = watcher_owner
        self.screensaver_active = screensaver_active
        self.register_error = register_error
        self.registered_items: list[str] = []
        self.matches: list[str] = []
        self.received_signals: list[DBusMessage] = []
        self.replies: dict[int, DBusMessage] = {}
        self._stop = threading.Event()
        self._serial = 100
        self._lock = threading.Lock()
        self._rx = bytearray()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def make_connection(self) -> DBusConnection:
        conn = DBusConnection(sock=self.client_sock, timeout=2.0)
        conn.connect(authenticate=False)
        return conn

    def _next_serial(self) -> int:
        with self._lock:
            self._serial += 1
            return self._serial

    def send_raw(self, msg: DBusMessage) -> None:
        if not msg.serial:
            msg.serial = self._next_serial()
        with self._lock:
            self.server_sock.sendall(marshal_message(msg))

    def emit_watcher_owner_changed(self, old_owner: str, new_owner: str) -> None:
        self.watcher_owner = new_owner
        self.send_raw(
            DBusMessage(
                msg_type=MSG_SIGNAL,
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="NameOwnerChanged",
                signature="sss",
                body=(SNI_WATCHER_BUS, old_owner, new_owner),
            )
        )

    def emit_screensaver(self, active: bool) -> None:
        self.screensaver_active = active
        self.send_raw(
            DBusMessage(
                msg_type=MSG_SIGNAL,
                path="/org/gnome/ScreenSaver",
                interface="org.gnome.ScreenSaver",
                member="ActiveChanged",
                signature="b",
                body=(active,),
            )
        )

    def emit_prepare_for_sleep(self, starting: bool) -> None:
        self.send_raw(
            DBusMessage(
                msg_type=MSG_SIGNAL,
                path="/org/freedesktop/login1",
                interface="org.freedesktop.login1.Manager",
                member="PrepareForSleep",
                signature="b",
                body=(starting,),
            )
        )

    def invoke_client(
        self,
        *,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: tuple = (),
        timeout: float = 2.0,
    ) -> DBusMessage:
        serial = self._next_serial()
        self.send_raw(
            DBusMessage(
                msg_type=MSG_METHOD_CALL,
                serial=serial,
                sender=":1.41",
                destination=":1.200",
                path=path,
                interface=interface,
                member=member,
                signature=signature,
                body=body,
            )
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if serial in self.replies:
                    return self.replies.pop(serial)
            time.sleep(0.01)
        raise TimeoutError(f"sin respuesta del cliente a {interface}.{member}")

    def _serve(self) -> None:
        self.server_sock.settimeout(0.05)
        try:
            while not self._stop.is_set():
                try:
                    chunk = self.server_sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                self._rx.extend(chunk)
                while len(self._rx) >= 16:
                    body_len, = struct.unpack_from("<I", self._rx, 4)
                    fields_len, = struct.unpack_from("<I", self._rx, 12)
                    hdr = 16 + fields_len
                    pad = (8 - (hdr % 8)) % 8
                    total = hdr + pad + body_len
                    if len(self._rx) < total:
                        break
                    raw = bytes(self._rx[:total])
                    del self._rx[:total]
                    msg = unmarshal_message(raw)
                    self._handle(msg)
        finally:
            try:
                self.server_sock.close()
            except OSError:
                pass

    def _reply(self, req: DBusMessage, sig: str = "", body: tuple = ()) -> None:
        self.send_raw(
            DBusMessage(
                msg_type=MSG_METHOD_RETURN,
                reply_serial=req.serial,
                destination=":1.200",
                signature=sig,
                body=body,
            )
        )

    def _error(self, req: DBusMessage, err: str, text: str = "") -> None:
        self.send_raw(
            DBusMessage(
                msg_type=MSG_ERROR,
                reply_serial=req.serial,
                destination=":1.200",
                error_name=err,
                signature="s" if text else "",
                body=(text,) if text else (),
            )
        )

    def _handle(self, msg: DBusMessage) -> None:
        if msg.msg_type == MSG_SIGNAL:
            self.received_signals.append(msg)
            return
        if msg.msg_type in (MSG_METHOD_RETURN, MSG_ERROR):
            if msg.reply_serial is not None:
                with self._lock:
                    self.replies[msg.reply_serial] = msg
            return
        if msg.msg_type != MSG_METHOD_CALL:
            return

        if msg.interface == "org.freedesktop.DBus":
            if msg.member == "Hello":
                self._reply(msg, "s", (":1.200",))
            elif msg.member == "AddMatch":
                self.matches.append(str(msg.body[0]))
                self._reply(msg)
            elif msg.member == "NameHasOwner":
                name = str(msg.body[0]) if msg.body else ""
                has = bool(self.watcher_owner) if name == SNI_WATCHER_BUS else False
                self._reply(msg, "b", (has,))
        elif msg.interface == "org.gnome.ScreenSaver" and msg.member == "GetActive":
            self._reply(msg, "b", (self.screensaver_active,))
        elif msg.interface == SNI_WATCHER_BUS and msg.member == "RegisterStatusNotifierItem":
            if self.register_error or not self.watcher_owner:
                self._error(
                    msg,
                    self.register_error or "org.freedesktop.DBus.Error.ServiceUnknown",
                    "watcher ausente",
                )
            else:
                item = str(msg.body[0]) if msg.body else ""
                self.registered_items.append(item)
                self._reply(msg)

    def close(self) -> None:
        self._stop.set()
        # recv tiene timeout. Dejar terminar la respuesta pendiente antes
        # de cerrar el extremo cliente. _serve cierra el servidor en finally.
        self._thread.join(timeout=2.0)
        self.client_sock.close()
        assert not self._thread.is_alive()



def _wait_until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


# ---------------------------------------------------------------------------
# 1. Maquina de estados (G3)
# ---------------------------------------------------------------------------


def test_lifecycle_transiciones_validas_y_terminal_stopped():
    lc = TrayLifecycle("test")
    assert lc.state is TrayState.UNINITIALIZED
    assert lc.transition(TrayState.STARTING, "boot") is True
    assert lc.transition(TrayState.ACTIVE, "ready") is True
    assert lc.allows_updates is True
    assert lc.allows_callbacks is True

    gen_active = lc.generation
    assert lc.transition(TrayState.WITHDRAWING, "lock") is True
    assert lc.generation > gen_active
    assert lc.allows_updates is False
    assert lc.transition(TrayState.SUSPENDED, "locked") is True
    # Retirada repetida (idempotente)
    assert lc.transition(TrayState.SUSPENDED, "locked-again") is False
    assert lc.transition(TrayState.RECOVERING, "unlock") is True
    assert lc.transition(TrayState.ACTIVE, "back") is True
    assert lc.mark_stopped("quit") is True
    assert lc.is_terminal is True

    # STOPPED es estrictamente terminal: ningun evento tardio lo revive
    for target in (
        TrayState.STARTING,
        TrayState.ACTIVE,
        TrayState.WITHDRAWING,
        TrayState.SUSPENDED,
        TrayState.RECOVERING,
        TrayState.FAILED,
    ):
        assert lc.transition(target, "late") is False
    assert lc.state is TrayState.STOPPED


# ---------------------------------------------------------------------------
# 2. Protocolo binario D-Bus (tray_dbus)
# ---------------------------------------------------------------------------


def test_dbus_roundtrip_estructuras_complejas_y_arrays_vacios():
    msg = DBusMessage(
        msg_type=MSG_METHOD_RETURN,
        serial=7,
        reply_serial=3,
        destination=":1.41",
        signature="u(ia{sv}av)a(iiay)",
        body=(
            1,
            (
                0,
                {"children-display": Variant("s", "submenu")},
                [
                    Variant(
                        "(ia{sv}av)",
                        (
                            1,
                            {
                                "label": Variant("s", "Abrir panel"),
                                "enabled": Variant("b", True),
                            },
                            [],
                        ),
                    )
                ],
            ),
            [(2, 2, b"\xff\x00\xff\x00" * 4)],
        ),
    )
    raw = marshal_message(msg)
    decoded = unmarshal_message(raw)
    assert decoded.serial == 7
    assert decoded.reply_serial == 3
    assert decoded.destination == ":1.41"
    rev, layout, pixmaps = decoded.body
    assert rev == 1
    assert layout[0] == 0
    assert layout[1]["children-display"] == Variant("s", "submenu")
    assert layout[2][0].value[1]["label"] == Variant("s", "Abrir panel")
    assert pixmaps == [(2, 2, b"\xff\x00\xff\x00" * 4)]


def test_dbus_parse_unix_bus_address():
    assert parse_unix_bus_address("unix:path=/run/user/1000/bus") == "/run/user/1000/bus"
    assert parse_unix_bus_address("unix:path=/tmp/a%20b/bus,guid=123") == "/tmp/a b/bus"
    assert parse_unix_bus_address("unix:abstract=/tmp/dbus-abc") == "\x00/tmp/dbus-abc"
    assert parse_unix_bus_address("tcp:host=localhost") is None


# ---------------------------------------------------------------------------
# 3. StatusNotifierBackend (G1 + G3 + G5)
# ---------------------------------------------------------------------------

_LINUX_SNI_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(socket, "AF_UNIX"),
    reason="StatusNotifierBackend / socketpair AF_UNIX es solo Linux",
)


@_LINUX_SNI_ONLY
def test_sni_inicio_menu_acciones_actualizacion_y_parada():
    broker = FakeDBusBroker()
    triggered = []

    def _on_open():
        triggered.append("open")

    def _on_reconnect():
        triggered.append("reconnect")

    menu = [
        MenuEntry(id="open", label="Abrir panel", callback=_on_open, default=True),
        MenuEntry(id="reconnect", label="Reconectar ahora", callback=_on_reconnect),
        MenuEntry(id="sep", separator=True),
        MenuEntry(id="quit", label="Salir", callback=lambda: backend.stop("menu")),
    ]
    backend = StatusNotifierBackend(
        session_conn_factory=broker.make_connection,
        pixmap_loader=lambda p: [(1, 1, b"\xff\x00\xff\x00")],
        enable_system_bus=False,
    )
    backend.start(_snap("online", "Club — en linea", "online.png"), menu)
    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)
        assert broker.registered_items == [SNI_ITEM_PATH]

        # Propiedades SNI
        props_reply = broker.invoke_client(
            path=SNI_ITEM_PATH,
            interface="org.freedesktop.DBus.Properties",
            member="GetAll",
            signature="s",
            body=(SNI_ITEM_IFACE,),
        )
        props = props_reply.body[0]
        assert props["Id"].value == "club-autotalplay"
        assert props["Status"].value == "Active"
        assert props["Menu"].value == DBUSMENU_PATH
        assert props["IconPixmap"].value == [(1, 1, b"\xff\x00\xff\x00")]

        # Layout DBusMenu
        layout_reply = broker.invoke_client(
            path=DBUSMENU_PATH,
            interface=DBUSMENU_IFACE,
            member="GetLayout",
            signature="iias",
            body=(0, -1, []),
        )
        rev, root_node = layout_reply.body
        assert rev == 1
        assert len(root_node[2]) == 4

        # Activate + Event clicked
        broker.invoke_client(
            path=SNI_ITEM_PATH,
            interface=SNI_ITEM_IFACE,
            member="Activate",
            signature="ii",
            body=(0, 0),
        )
        broker.invoke_client(
            path=DBUSMENU_PATH,
            interface=DBUSMENU_IFACE,
            member="Event",
            signature="isvu",
            body=(2, "clicked", Variant("i", 0), 0),
        )
        assert _wait_until(lambda: set(triggered) == {"open", "reconnect"})

        # Actualizacion visual emite NewIcon y NewTitle
        assert backend.update(_snap("offline", "Club — sin conexion", "offline.png")) is True
        assert _wait_until(
            lambda: any(s.member == "NewIcon" for s in broker.received_signals)
            and any(s.member == "NewTitle" for s in broker.received_signals)
        )
    finally:
        backend.stop("fin")
        t.join(timeout=2.0)
        broker.close()

    assert backend.state is TrayState.STOPPED
    assert not t.is_alive()


@_LINUX_SNI_ONLY
def test_sni_doble_inicializacion_rechazada():
    broker = FakeDBusBroker()
    backend = StatusNotifierBackend(
        session_conn_factory=broker.make_connection,
        pixmap_loader=lambda p: [],
        enable_system_bus=False,
    )
    try:
        backend.start(_snap(), [])
        with pytest.raises(TrayBackendError):
            backend.start(_snap(), [])
    finally:
        backend.stop("cleanup")
        broker.close()


@_LINUX_SNI_ONLY
def test_sni_retirada_repetida_suspension_reanudacion_y_reinicio_gnome():
    session_broker = FakeDBusBroker()
    system_broker = FakeDBusBroker()

    backend = StatusNotifierBackend(
        session_conn_factory=session_broker.make_connection,
        system_conn_factory=system_broker.make_connection,
        pixmap_loader=lambda p: [(1, 1, b"\xff\x11\x22\x33")],
        enable_system_bus=True,
    )
    backend.start(_snap("online", "Club — online", "a.png"), [])
    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)
        assert len(session_broker.registered_items) == 1

        # 1. Cierre de tapa / bloqueo: PrepareForSleep + ActiveChanged + Watcher desaparece
        system_broker.emit_prepare_for_sleep(True)
        session_broker.emit_screensaver(True)
        session_broker.emit_watcher_owner_changed(":1.41", "")
        assert _wait_until(lambda: backend.state is TrayState.SUSPENDED)

        # Retiradas repetidas son idempotentes y no aceptan updates
        backend.suspend("repetida-1")
        backend.suspend("repetida-2")
        assert backend.state is TrayState.SUSPENDED
        assert backend.update(_snap("offline", "Club — offline", "b.png")) is False

        # 2. Reanudacion + desbloqueo + Watcher vuelve
        system_broker.emit_prepare_for_sleep(False)
        session_broker.emit_screensaver(False)
        session_broker.emit_watcher_owner_changed("", ":1.88")
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)
        assert len(session_broker.registered_items) == 2

        # 3. Reinicio directo de GNOME Shell (cambio de owner sin vacio intermedio)
        session_broker.emit_watcher_owner_changed(":1.88", ":1.99")
        assert _wait_until(lambda: len(session_broker.registered_items) == 3)
        assert backend.state is TrayState.ACTIVE
        # Mismo objeto /StatusNotifierItem (GNOME deduplica por busName+objPath)
        assert set(session_broker.registered_items) == {SNI_ITEM_PATH}
    finally:
        backend.stop("fin")
        t.join(timeout=2.0)
        session_broker.close()
        system_broker.close()


@_LINUX_SNI_ONLY
def test_sni_arranque_con_sesion_bloqueada_espera_y_recupera():
    broker = FakeDBusBroker(watcher_owner="", screensaver_active=True)
    backend = StatusNotifierBackend(
        session_conn_factory=broker.make_connection,
        pixmap_loader=lambda p: [],
        enable_system_bus=False,
    )
    backend.start(_snap(), [])
    assert backend.state is TrayState.SUSPENDED
    assert broker.registered_items == []

    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        # Al desbloquear, GNOME vuelve a activar ubuntu-appindicators
        broker.emit_screensaver(False)
        broker.emit_watcher_owner_changed("", ":1.55")
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)
        assert broker.registered_items == [SNI_ITEM_PATH]
    finally:
        backend.stop("fin")
        t.join(timeout=2.0)
        broker.close()


@_LINUX_SNI_ONLY
def test_sni_eventos_tardios_despues_de_stopped_no_operan():
    broker = FakeDBusBroker()
    fired = []
    entry = MenuEntry(id="open", label="Abrir", callback=lambda: fired.append("open"), default=True)
    backend = StatusNotifierBackend(
        session_conn_factory=broker.make_connection,
        pixmap_loader=lambda p: [],
        enable_system_bus=False,
    )
    backend.start(_snap(), [entry])
    backend.stop("stop")
    assert backend.state is TrayState.STOPPED

    # Eventos y llamadas tardias tras STOPPED
    assert backend.update(_snap("offline")) is False
    assert backend.recover("late") is False
    backend.suspend("late")
    backend._on_watcher_owner_changed(":1.99")
    backend._on_screensaver_changed(False)
    backend._on_prepare_for_sleep(False)
    backend._invoke_callback_safely(entry)
    time.sleep(0.05)

    assert backend.state is TrayState.STOPPED
    assert fired == []
    broker.close()


# ---------------------------------------------------------------------------
# 4. AppIndicatorBackend GI (G1 + G3 + G5)
# ---------------------------------------------------------------------------


def _make_fake_gi():
    events = []
    idle_queue = []

    class FakeGLib:
        class MainLoop:
            def __init__(self):
                self._quit = threading.Event()

            @classmethod
            def new(cls, _ctx, _running):
                return cls()

            def run(self):
                events.append("loop.run")
                while not self._quit.is_set():
                    while idle_queue:
                        fn = idle_queue.pop(0)
                        fn()
                    self._quit.wait(0.01)
                while idle_queue:
                    fn = idle_queue.pop(0)
                    fn()

            def quit(self):
                events.append("loop.quit")
                self._quit.set()

        @staticmethod
        def idle_add(fn, *args):
            idle_queue.append(lambda: fn(*args))
            return 1

    class FakeMenuItem:
        def __init__(self, label=""):
            self.label = label
            self.sensitive = True
            self.handlers = {}

        @classmethod
        def new_with_label(cls, label):
            return cls(label)

        def set_sensitive(self, val):
            self.sensitive = val

        def connect(self, sig, cb):
            self.handlers[sig] = cb
            return 1

    class FakeMenu:
        def __init__(self):
            self.items = []

        @classmethod
        def new(cls):
            return cls()

        def append(self, item):
            self.items.append(item)

        def show_all(self):
            events.append("menu.show_all")

    class FakeGtk:
        Menu = FakeMenu
        MenuItem = FakeMenuItem
        SeparatorMenuItem = lambda: FakeMenuItem("---")

    class FakeIndicator:
        def __init__(self, id="", icon_name="", category=""):
            self.id = id
            self.icon_name = icon_name
            self.category = category
            self.status = None
            self.title = None
            self.theme_path = None
            self.menu = None
            self.secondary = None
            self.signals = {}
            self.disposed = False

        @classmethod
        def new(cls, app_id, icon_name, category):
            return cls(id=app_id, icon_name=icon_name, category=category)

        def set_icon_theme_path(self, path):
            self.theme_path = path
            events.append(("theme_path", path))

        def set_icon_full(self, name, desc):
            self.icon_name = name
            events.append(("icon", name, desc))

        def set_title(self, title):
            self.title = title
            events.append(("title", title))

        def set_menu(self, menu):
            self.menu = menu
            events.append("set_menu")

        def set_secondary_activate_target(self, item):
            self.secondary = item

        def set_status(self, st):
            self.status = st
            events.append(("status", st))

        def connect(self, sig, cb):
            self.signals[sig] = cb
            return len(self.signals)

        def disconnect(self, sid):
            events.append(("disconnect", sid))

        def run_dispose(self):
            self.disposed = True
            events.append("run_dispose")

    class FakeIndicatorMod:
        Indicator = FakeIndicator

        class IndicatorCategory:
            APPLICATION_STATUS = "ApplicationStatus"

        class IndicatorStatus:
            ACTIVE = "ACTIVE"
            PASSIVE = "PASSIVE"

    return FakeGLib, FakeGtk, FakeIndicatorMod, events, idle_queue


def test_appindicator_gi_ciclo_de_vida_sin_fallback_xembed_y_callbacks_tardios():
    FakeGLib, FakeGtk, FakeIndMod, events, idle_queue = _make_fake_gi()
    clicked = []

    backend = AppIndicatorBackend(
        gi_loader=lambda: (FakeGLib, FakeGtk, FakeIndMod, "AyatanaAppIndicator3")
    )
    menu = [
        MenuEntry(id="open", label="Abrir panel", callback=lambda: clicked.append("open"), default=True),
        MenuEntry(id="sep", separator=True),
        MenuEntry(id="quit", label="Salir", callback=lambda: backend.stop("menu")),
    ]
    backend.start(_snap("online", "Club — online", "/assets/icon_online_48.png"), menu)
    assert backend.state is TrayState.ACTIVE
    assert backend.gi_namespace == "AyatanaAppIndicator3"
    # _NoFallbackIndicator debe impedir fallback a GtkStatusIcon (XEmbed)
    assert backend._indicator.do_fallback() is None

    # Doble inicializacion rechazada
    with pytest.raises(TrayBackendError):
        backend.start(_snap(), menu)

    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        # Actualizacion visual
        assert backend.update(_snap("offline", "Club — offline", "/assets/icon_offline_48.png")) is True
        assert _wait_until(lambda: ("icon", "icon_offline_48", "Club — offline") in events)

        # Desconexion del watcher -> SUSPENDED, retirada repetida idempotente
        backend._on_connection_changed(backend._indicator, False)
        assert backend.state is TrayState.SUSPENDED
        backend.suspend("repetida")
        assert backend.state is TrayState.SUSPENDED
        assert backend.update(_snap("reconnecting")) is False

        # Reconexion -> RECOVERING -> ACTIVE
        backend._on_connection_changed(backend._indicator, True)
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)

        # Clic de menu funciona
        open_item = backend._gtk_menu.items[0]
        open_item.handlers["activate"]()
        assert _wait_until(lambda: clicked == ["open"])

        # Parada limpia
        backend.stop("fin")
        t.join(timeout=2.0)
        assert backend.state is TrayState.STOPPED
        assert not t.is_alive()
        assert "run_dispose" in events

        # Eventos tardios despues de STOPPED no tocan nada ni disparan callbacks
        ev_count = len(events)
        open_item.handlers["activate"]()
        backend._on_connection_changed(None, True)
        assert backend.update(_snap("online")) is False
        assert backend.recover("late") is False
        time.sleep(0.05)
        assert clicked == ["open"]
        assert len(events) == ev_count
    finally:
        backend.stop("cleanup")
        t.join(timeout=1.0)


# ---------------------------------------------------------------------------
# 5. XEmbed endurecido (G2 + G5)
# ---------------------------------------------------------------------------


def _make_full_xembed_env(monkeypatch):
    pytest.importorskip("Xlib")
    import Xlib.X
    import Xlib.error

    calls = []

    class FakeWin:
        def __init__(self, wid):
            self.id = wid
            self.destroyed = False
            self.fail_geometry = None

        def unmap(self):
            calls.append(("unmap", self.id))

        def destroy(self):
            self.destroyed = True
            calls.append(("destroy", self.id))

        def change_property(self, prop, ptype, fmt, data):
            calls.append(("change_property", prop, list(data)))

        def set_wm_name(self, title):
            calls.append(("set_wm_name", title))

        def get_geometry(self):
            calls.append(("get_geometry", self.id))
            if self.fail_geometry is not None:
                raise self.fail_geometry
            return types.SimpleNamespace(width=24, height=24)

    class FakeDisplay:
        def __init__(self):
            self.owner = FakeWin(99)
            self.root = FakeWin(1000)

        def screen(self):
            return types.SimpleNamespace(root=self.root)

        def send_event(self, dest, ev, propagate=False, event_mask=0):
            calls.append(("send_event", dest.id, type(ev).__name__, event_mask, propagate))

        def flush(self):
            calls.append(("flush",))

        def grab_server(self):
            calls.append(("grab_server",))

        def get_selection_owner(self, atom):
            calls.append(("get_selection_owner", atom))
            return self.owner

        def create_resource_object(self, kind, rid):
            return FakeWin(rid)

        def get_resource_class(self, _name):
            return None

    class FakeIcon:
        def __init__(self, *args, **kwargs):
            self._display = FakeDisplay()
            self._window = FakeWin(1)
            self._systray_manager = FakeWin(99)
            self._net_system_tray_sx = 7
            self._xembed_info = 55
            self._message_handlers = {}
            self.title = "Club-AutotalPlay"
            self.icon = None
            self._queue = types.SimpleNamespace(put_nowait=lambda x: calls.append(("q.put", x)))

        def _get_systray_manager(self):
            self._display.grab_server()
            raise AssertionError("original con grab_server no debe usarse")

        def _dock_window(self):
            mgr = self._get_systray_manager()
            if mgr is not None:
                self._systray_manager = mgr
                calls.append(("dock", mgr.id))

        def _on_destroy_notify(self, event):
            raise AssertionError("original no debe usarse")

        def _on_expose(self, event):
            self._draw()

        def _draw(self):
            self._window.get_geometry()
            calls.append(("draw",))

        def _update_icon(self):
            self._dock_window()
            self._draw()

        def _update_title(self):
            self._window.set_wm_name(self.title)

        def _stop(self):
            self._window.destroy()
            self._display.flush()

        def _rewrite_implementation(self, *args):
            pass

        def _mainloop(self):
            pass

        def run(self):
            self._mainloop()

        def stop(self):
            self._stop()

    fake_mod = types.ModuleType("pystray._xorg")
    fake_mod.Icon = FakeIcon
    monkeypatch.setitem(sys.modules, "pystray._xorg", fake_mod)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    sys.modules["pystray"]._xorg = fake_mod
    assert patch_pystray_xorg() is True
    return FakeIcon, FakeWin, calls, Xlib.X, Xlib.error


def test_xembed_retirada_icccm_sin_roundtrip_y_mapnotify_tras_unmapnotify(monkeypatch):
    FakeIcon, FakeWin, calls, X, _xerr = _make_full_xembed_env(monkeypatch)
    icon = FakeIcon()
    icon._display.owner = X.NONE

    # 1. DestroyNotify del systray_manager -> retirada ICCCM INMEDIATA sin get_selection_owner
    icon._on_destroy_notify(types.SimpleNamespace(window=FakeWin(99)))
    assert icon._systray_manager is None
    assert icon._xembed_withdrawn is True
    assert ("get_selection_owner", 7) not in calls
    assert ("change_property", 55, [0, 0]) in calls
    assert ("unmap", 1) in calls
    assert (
        "send_event",
        1000,
        "UnmapNotify",
        X.SubstructureRedirectMask | X.SubstructureNotifyMask,
        False,
    ) in calls
    assert ("flush",) in calls

    # 2. UnmapNotify seguido de MapNotify anomalo (Mutter intenta remapear)
    calls.clear()
    icon._on_unmap_notify(types.SimpleNamespace(window=FakeWin(1)))
    icon._on_map_notify(types.SimpleNamespace(window=FakeWin(1)))
    assert ("unmap", 1) in calls
    assert ("send_event", 1000, "UnmapNotify", X.SubstructureRedirectMask | X.SubstructureNotifyMask, False) in calls
    assert ("get_selection_owner", 7) not in calls
    assert ("draw",) not in calls

    # 3. Callbacks tardios mientras esta retirado: NO dibujan ni tocan WM_NAME
    calls.clear()
    icon._on_expose(types.SimpleNamespace(window=FakeWin(1)))
    icon._draw()
    icon._update_title()
    assert calls == []


def test_xembed_titulo_em_dash_se_sanitiza_a_latin1(monkeypatch):
    """Un em-dash (U+2014) en WM_NAME antes lanzaba UnicodeEncodeError cada 2 s."""
    FakeIcon, _FakeWin, calls, _X, _xerr = _make_full_xembed_env(monkeypatch)
    icon = FakeIcon()
    icon.title = "Club-AutotalPlay — Club_Totalplay_WiFi (en línea)"
    icon._update_title()
    wm_calls = [c for c in calls if c[0] == "set_wm_name"]
    assert len(wm_calls) == 1
    assert "\u2014" not in wm_calls[0][1]
    wm_calls[0][1].encode("latin-1")  # no debe lanzar UnicodeEncodeError


def test_xembed_reparent_anomalo_a_root_retira_inmediatamente(monkeypatch):
    FakeIcon, FakeWin, calls, X, _xerr = _make_full_xembed_env(monkeypatch)
    icon = FakeIcon()

    # X devuelve la ventana a root (parent=1000) antes o en vez de DestroyNotify
    icon._on_reparent_notify(
        types.SimpleNamespace(window=FakeWin(1), parent=FakeWin(1000))
    )
    assert icon._systray_manager is None
    assert icon._xembed_withdrawn is True
    assert ("unmap", 1) in calls
    assert (
        "send_event",
        1000,
        "UnmapNotify",
        X.SubstructureRedirectMask | X.SubstructureNotifyMask,
        False,
    ) in calls


def test_xembed_destruccion_de_ventana_durante_expose(monkeypatch):
    FakeIcon, FakeWin, calls, _X, xerr = _make_full_xembed_env(monkeypatch)
    icon = FakeIcon()
    events = []
    icon._xembed_on_state_event = lambda a, r: events.append((a, r))
    icon._window.fail_geometry = xerr.BadDrawable(icon._display, b"\x00" * 32)

    # EXPOSE con ventana destruida no debe propagar excepcion ni volver a intentar
    icon._on_expose(types.SimpleNamespace(window=FakeWin(1)))
    assert icon._xembed_destroyed is True
    assert icon._xembed_withdrawn is True
    assert icon._systray_manager is None
    assert any(a == "destroyed" for a, _ in events)

    calls.clear()
    icon._on_expose(types.SimpleNamespace(window=FakeWin(1)))
    icon._draw()
    icon._update_title()
    icon._update_icon()
    assert calls == []


def test_xembed_backend_fsm_doble_init_suspension_recuperacion_y_stop(monkeypatch):
    FakeIcon, FakeWin, calls, X, _xerr = _make_full_xembed_env(monkeypatch)
    created = []

    def factory(app_id, img, title, menu):
        ic = FakeIcon(app_id, img, title, menu)
        created.append(ic)
        return ic

    backend = XEmbedBackend(icon_factory=factory, image_loader=lambda p: p)
    backend.start(_snap("online", "Club — online", "a.png"), [])
    assert backend.state is TrayState.ACTIVE
    assert len(created) == 1

    # Doble inicializacion rechazada
    with pytest.raises(TrayBackendError):
        backend.start(_snap(), [])
    assert len(created) == 1

    # Retirada repetida (idempotente)
    icon = created[0]
    icon._display.owner = X.NONE
    backend.suspend("lock-1")
    backend.suspend("lock-2")
    assert backend.state is TrayState.SUSPENDED
    assert backend.update(_snap("offline")) is False
    # Sin bandeja disponible, recover no pasa a ACTIVE
    assert backend.recover("aun-bloqueado") is False
    assert backend.state is TrayState.SUSPENDED

    # Al volver la bandeja, recover() re-dockea sin grab_server
    icon._display.owner = FakeWin(77)
    assert backend.recover("unlock") is True
    assert backend.state is TrayState.ACTIVE
    assert ("grab_server",) not in calls

    # Parada limpia + eventos tardios tras STOPPED
    backend.stop("quit")
    assert backend.state is TrayState.STOPPED
    calls.clear()
    assert backend.update(_snap("online")) is False
    assert backend.recover("late") is False
    icon._on_expose(types.SimpleNamespace(window=FakeWin(1)))
    icon._on_map_notify(types.SimpleNamespace(window=FakeWin(1)))
    icon._update_title()
    assert calls == []


# ---------------------------------------------------------------------------
# 6. TrayBackendFactory (seleccion determinista, G1)
# ---------------------------------------------------------------------------


def test_factory_seleccion_determinista_gnome_y_otros():
    # GNOME sin GI pero con SNI D-Bus (caso AppImage y .venv) -> sni-dbus
    sel = TrayBackendFactory.select(capabilities=_caps(gi_available=False))
    assert sel.backend_name == "sni-dbus"
    assert sel.backend_cls is StatusNotifierBackend

    # GNOME con sesion bloqueada (watcher ausente temporalmente) -> sni-dbus, NO xembed
    sel_locked = TrayBackendFactory.select(
        capabilities=_caps(sni_watcher_available=False, screensaver_active=True)
    )
    assert sel_locked.backend_name == "sni-dbus"
    assert sel_locked.warnings

    # GNOME sin D-Bus pero con GI disponible -> appindicator-gi
    sel_gi = TrayBackendFactory.select(
        capabilities=_caps(
            dbus_reachable=False,
            sni_watcher_available=False,
            gi_available=True,
            gi_namespace="AyatanaAppIndicator3",
        )
    )
    assert sel_gi.backend_name == "appindicator-gi"
    assert sel_gi.backend_cls is AppIndicatorBackend

    # GNOME sin SNI ni GI -> fallback explicito a xembed con aviso
    sel_fb = TrayBackendFactory.select(
        capabilities=_caps(
            dbus_reachable=False,
            sni_watcher_available=False,
            gnome_appindicator_extension_installed=False,
            gi_available=False,
            x11_available=True,
        )
    )
    assert sel_fb.backend_name == "xembed"
    assert sel_fb.warnings

    # GNOME sin fallback permitido y sin SNI/GI -> error explicito
    with pytest.raises(TrayBackendUnavailableError):
        TrayBackendFactory.select(
            capabilities=_caps(
                dbus_reachable=False,
                sni_watcher_available=False,
                gnome_appindicator_extension_installed=False,
                gi_available=False,
                x11_available=True,
            ),
            allow_xembed_fallback_on_gnome=False,
        )

    # Escritorio X11 no-GNOME sin SNI (p.ej. i3/XFCE) -> xembed endurecido
    sel_x11 = TrayBackendFactory.select(
        capabilities=_caps(
            desktop="i3",
            is_gnome=False,
            sni_watcher_available=False,
            gnome_appindicator_extension_installed=False,
            gi_available=False,
            x11_available=True,
        )
    )
    assert sel_x11.backend_name == "xembed"

    # KDE con SNI -> sni-dbus
    sel_kde = TrayBackendFactory.select(
        capabilities=_caps(desktop="KDE", is_gnome=False, sni_watcher_available=True)
    )
    assert sel_kde.backend_name == "sni-dbus"

    # Windows -> platform
    sel_win = TrayBackendFactory.select(capabilities=_caps(platform="win32", is_gnome=False))
    assert sel_win.backend_name == "platform"


# ---------------------------------------------------------------------------
# 7. TrayController y TrayApp (invariantes G3 + recuperacion + watcher)
# ---------------------------------------------------------------------------


class _DummyBackend(TrayBackend):
    name = "dummy"

    def __init__(self, *, fail_in_loop: bool = False, name: str = "dummy"):
        self.name = name
        super().__init__()
        self.fail_in_loop = fail_in_loop
        self.updates: list[TraySnapshot] = []
        self.stopped_called = 0
        self.recover_calls = 0
        self._gate = threading.Event()

    def start(self, initial, menu):
        if self.state is not TrayState.UNINITIALIZED:
            raise TrayBackendError("doble init")
        self._lifecycle.transition(TrayState.STARTING, "start")
        self._latest_snapshot = initial
        self._lifecycle.transition(TrayState.ACTIVE, "active")

    def run_loop(self):
        if self.fail_in_loop:
            raise RuntimeError("boom en loop")
        self._gate.wait(timeout=5.0)

    def update(self, snapshot):
        if not self._lifecycle.allows_updates:
            return False
        self.updates.append(snapshot)
        return True

    def suspend(self, reason=""):
        if self.state is TrayState.ACTIVE:
            self._lifecycle.transition(TrayState.WITHDRAWING, reason)
            self._lifecycle.transition(TrayState.SUSPENDED, reason)

    def recover(self, reason=""):
        self.recover_calls += 1
        if self.state is TrayState.SUSPENDED:
            self._lifecycle.transition(TrayState.RECOVERING, reason)
            self._lifecycle.transition(TrayState.ACTIVE, reason)
            return True
        return False

    def stop(self, reason=""):
        self.stopped_called += 1
        self._lifecycle.mark_stopped(reason)
        self._gate.set()


def test_controller_un_solo_backend_activo_y_switch_limpio():
    b1 = _DummyBackend(name="xembed")
    b2 = _DummyBackend(name="sni-dbus")
    ctrl = tray.TrayController(backend_factory=lambda: b1, menu=[])
    ctrl.start(_snap())
    assert ctrl.backend is b1

    # Doble start en controller rechazado
    with pytest.raises(TrayBackendError):
        ctrl.start(_snap())

    # Cambio de backend detiene el anterior antes de arrancar el nuevo
    ctrl.switch_backend(b2)
    assert b1.state is TrayState.STOPPED
    assert b1.stopped_called == 1
    assert ctrl.backend is b2
    assert b2.state is TrayState.ACTIVE
    ctrl.stop()
    assert b2.state is TrayState.STOPPED


def test_controller_recupera_tras_excepcion_en_loop():
    created: list[_DummyBackend] = []

    def make_backend():
        idx = len(created)
        b = _DummyBackend(fail_in_loop=(idx == 0), name=f"b{idx}")
        created.append(b)
        return b

    ctrl = tray.TrayController(
        backend_factory=make_backend,
        menu=[],
        max_restarts=2,
        restart_delay=0.02,
    )
    t = threading.Thread(target=ctrl.run_forever, args=(_snap(),), daemon=True)
    t.start()
    try:
        assert _wait_until(lambda: len(created) == 2 and created[1].state is TrayState.ACTIVE)
        assert created[0].state is TrayState.STOPPED
    finally:
        ctrl.stop("fin")
        t.join(timeout=2.0)
    assert not t.is_alive()
    assert created[1].state is TrayState.STOPPED


def test_trayapp_watcher_respeta_suspension_y_termina_limpio(monkeypatch):
    states = [
        {"online": True},
        {"online": True},
        {"online": False},
        {"online": True},
    ]
    idx = {"i": 0}

    def fake_load_state():
        i = idx["i"]
        if i < len(states):
            idx["i"] += 1
            return states[i]
        return states[-1]

    monkeypatch.setattr(tray.core, "load_state", fake_load_state)
    monkeypatch.setattr(tray, "repair_autostart", lambda: False)
    monkeypatch.setattr(tray.TrayApp, "_daemon_already_running", staticmethod(lambda: True))

    b = _DummyBackend(name="sni-dbus")
    app = tray.TrayApp(backend=b, poll_interval=0.01)

    t = threading.Thread(target=app.run, daemon=True)
    t.start()
    try:
        assert _wait_until(lambda: b.state is TrayState.ACTIVE and len(b.updates) >= 2)
        # Suspender: el watcher NO debe empujar actualizaciones
        b.suspend("lock")
        before = len(b.updates)
        time.sleep(0.06)
        assert len(b.updates) == before
    finally:
        app.stop("test-done")
        t.join(timeout=2.0)

    assert not t.is_alive()
    assert app._watcher is not None and not app._watcher.is_alive()
    assert b.state is TrayState.STOPPED
