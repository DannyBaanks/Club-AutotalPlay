"""Pruebas de integracion reales con `dbus-daemon` y `Xvfb` (G5).

Se ejecutan contra procesos reales del sistema (un `dbus-daemon --session`
aislado y un servidor `Xvfb` sin cabeza) para validar de extremo a extremo:
  1. `StatusNotifierBackend` sobre un `dbus-daemon` real con un host/watcher
     SNI + ScreenSaver reales:
       - Inicio y registro unico.
       - Multiples ciclos bloqueo -> desbloqueo (5x) sin bloquear ni duplicar.
       - Arranque con sesion bloqueada (watcher ausente) -> espera en SUSPENDED
         y registra automaticamente al desbloquear.
       - Reinicio de GNOME Shell / StatusNotifierWatcher -> sin iconos duplicados.
       - Menu DBusMenu + Activate + actualizacion de iconos PNG reales.
  2. `XEmbedBackend` endurecido sobre un servidor X11 `Xvfb` real:
       - Creacion de ventana XEmbed, dock en `_NET_SYSTEM_TRAY_S0`.
       - Destruccion de la bandeja -> retirada ICCCM (`UnmapNotify` sintetico a
         root, `_XEMBED_MAPPED=0`, ventana unmapped).
       - Anomalia `MapNotify` sobre ventana retirada -> re-retirada inmediata
         sin congelarse ni repintar.
       - Recuperacion limpia al reaparecer `_NET_SYSTEM_TRAY_S0` (3 ciclos).
       - Cierre limpio sin hilos ni ventanas huerfanas.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from club_autotalplay.assets import icon_path
from club_autotalplay.tray_dbus import (
    DBusConnection,
    DBusMessage,
    MSG_METHOD_CALL,
    MSG_METHOD_RETURN,
    MSG_SIGNAL,
    Variant,
)
from club_autotalplay.tray_lifecycle import MenuEntry, TraySnapshot, TrayState
from club_autotalplay.tray_sni import (
    DBUSMENU_IFACE,
    DBUSMENU_PATH,
    SNI_ITEM_IFACE,
    SNI_ITEM_PATH,
    SNI_WATCHER_BUS,
    SNI_WATCHER_PATH,
    StatusNotifierBackend,
)
from club_autotalplay.tray_xembed import XEmbedBackend


def _wait_until(pred, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ---------------------------------------------------------------------------
# Integracion 1: StatusNotifierBackend sobre un `dbus-daemon` REAL aislado
# ---------------------------------------------------------------------------


class _RealBusWatcherHost:
    """Host SNI minimo conectado a un `dbus-daemon` real (simula GNOME Shell)."""

    def __init__(self, bus_address: str, *, initially_owned: bool = True, locked: bool = False):
        self.bus_address = bus_address
        self.conn = DBusConnection(address=bus_address, timeout=2.0)
        self.conn.connect()
        self.locked = locked
        self.items: dict[str, str] = {}  # uniqueId -> busName
        self.register_events: list[str] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._cmds: list[tuple] = []

        # Tomar org.gnome.ScreenSaver para simular lock/unlock real en el bus
        self._request_name("org.gnome.ScreenSaver")
        if initially_owned:
            self._request_name(SNI_WATCHER_BUS)

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _request_name(self, name: str) -> None:
        self.conn.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="RequestName",
            signature="su",
            body=(name, 0x4),  # DBUS_NAME_FLAG_DO_NOT_QUEUE
            timeout=2.0,
        )

    def _release_name(self, name: str) -> None:
        self.conn.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="ReleaseName",
            signature="s",
            body=(name,),
            timeout=2.0,
        )

    def set_locked(self, locked: bool) -> None:
        with self._lock:
            self._cmds.append(("lock", locked))

    def disable_watcher(self) -> None:
        with self._lock:
            self._cmds.append(("release_watcher",))

    def enable_watcher(self) -> None:
        with self._lock:
            self._cmds.append(("acquire_watcher",))

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                pending = list(self._cmds)
                self._cmds.clear()
            for cmd in pending:
                if cmd[0] == "lock":
                    self.locked = cmd[1]
                    self.conn.send_signal(
                        path="/org/gnome/ScreenSaver",
                        interface="org.gnome.ScreenSaver",
                        member="ActiveChanged",
                        signature="b",
                        body=(self.locked,),
                    )
                elif cmd[0] == "release_watcher":
                    self.items.clear()
                    self._release_name(SNI_WATCHER_BUS)
                elif cmd[0] == "acquire_watcher":
                    self._request_name(SNI_WATCHER_BUS)

            msgs = self.conn.read_available()
            if msgs is None:
                break
            for msg in msgs:
                if msg.msg_type != MSG_METHOD_CALL:
                    continue
                if msg.interface == "org.gnome.ScreenSaver" and msg.member == "GetActive":
                    self.conn.send_return(msg, "b", (self.locked,))
                elif msg.interface == SNI_WATCHER_BUS and msg.member == "RegisterStatusNotifierItem":
                    obj_path = str(msg.body[0]) if msg.body else SNI_ITEM_PATH
                    uid = f"{msg.sender}@{obj_path}"
                    self.items[uid] = msg.sender or ""
                    self.register_events.append(uid)
                    self.conn.send_return(msg)
                elif msg.interface == "org.freedesktop.DBus.Properties":
                    if msg.member == "Get" and len(msg.body) >= 2 and msg.body[1] == "IsStatusNotifierHostRegistered":
                        self.conn.send_return(msg, "v", (Variant("b", True),))
                    else:
                        self.conn.send_return(msg, "a{sv}", ({},))
            time.sleep(0.01)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self.conn.close()


@pytest.fixture()
def isolated_dbus_session():
    if not sys.platform.startswith("linux") or shutil.which("dbus-daemon") is None:
        pytest.skip("requiere Linux con dbus-daemon")
    with subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            addr = proc.stdout.readline().strip()
            assert addr.startswith("unix:")
            yield addr
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)


def test_integracion_dbus_real_sni_lock_unlock_arranque_bloqueado_y_reinicio(
    isolated_dbus_session,
):
    bus_addr = isolated_dbus_session
    host = _RealBusWatcherHost(bus_addr, initially_owned=True, locked=False)
    clicked = []
    menu = [
        MenuEntry(id="open-gui", label="Abrir panel", callback=lambda: clicked.append("open"), default=True),
        MenuEntry(id="reconnect", label="Reconectar ahora", callback=lambda: clicked.append("reconnect")),
        MenuEntry(id="sep", separator=True),
        MenuEntry(id="quit", label="Salir", callback=lambda: None),
    ]
    backend = StatusNotifierBackend(
        session_bus_address=bus_addr,
        enable_system_bus=False,
    )
    backend.start(
        TraySnapshot("online", "Club-AutotalPlay — en línea", icon_path("online")),
        menu,
    )
    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        # 1. Registro inicial real sobre dbus-daemon
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE and len(host.items) == 1)

        # Verificar Menu y Activate desde otro cliente real en el mismo bus
        probe = DBusConnection(address=bus_addr, timeout=2.0)
        probe.connect()
        try:
            target_bus = backend._session_conn.unique_name
            layout_msg = probe.call(
                destination=target_bus,
                path=DBUSMENU_PATH,
                interface=DBUSMENU_IFACE,
                member="GetLayout",
                signature="iias",
                body=(0, -1, []),
            )
            assert layout_msg.body[0] == 1
            assert len(layout_msg.body[1][2]) == 4
            probe.call(
                destination=target_bus,
                path=SNI_ITEM_PATH,
                interface=SNI_ITEM_IFACE,
                member="Activate",
                signature="ii",
                body=(0, 0),
            )
            probe.call(
                destination=target_bus,
                path=DBUSMENU_PATH,
                interface=DBUSMENU_IFACE,
                member="Event",
                signature="isvu",
                body=(2, "clicked", Variant("i", 0), 0),
            )
            assert _wait_until(lambda: set(clicked) == {"open", "reconnect"})
        finally:
            probe.close()

        # 2. 5 ciclos bloqueo/desbloqueo (extension deshabilitada y rehabilitada)
        for cycle_idx in range(5):
            host.set_locked(True)
            host.disable_watcher()
            assert _wait_until(lambda: backend.state is TrayState.SUSPENDED), f"ciclo {cycle_idx} no suspendio"

            host.set_locked(False)
            host.enable_watcher()
            assert _wait_until(lambda: backend.state is TrayState.ACTIVE), f"ciclo {cycle_idx} no recupero"
            # Exactamente 1 icono registrado, cero duplicados
            assert len(host.items) == 1

        # 3. Reinicio de GNOME Shell (watcher cae y vuelve sin bloqueo previo)
        host.disable_watcher()
        assert _wait_until(lambda: backend.state is TrayState.SUSPENDED)
        host.enable_watcher()
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE)
        assert len(host.items) == 1
    finally:
        backend.stop("fin")
        t.join(timeout=3.0)
        host.close()

    assert backend.state is TrayState.STOPPED
    assert not t.is_alive()


def test_integracion_dbus_real_arranque_con_sesion_bloqueada(isolated_dbus_session):
    """Escenario G5 #9: iniciar mientras la sesion esta bloqueada y recuperar al desbloquear."""
    bus_addr = isolated_dbus_session
    host = _RealBusWatcherHost(bus_addr, initially_owned=False, locked=True)
    backend = StatusNotifierBackend(
        session_bus_address=bus_addr,
        enable_system_bus=False,
    )
    backend.start(
        TraySnapshot("offline", "Club-AutotalPlay — sin conexión", icon_path("offline")),
        [],
    )
    assert backend.state is TrayState.SUSPENDED
    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        time.sleep(0.15)
        assert backend.state is TrayState.SUSPENDED
        assert len(host.items) == 0

        host.set_locked(False)
        host.enable_watcher()
        assert _wait_until(lambda: backend.state is TrayState.ACTIVE and len(host.items) == 1)
    finally:
        backend.stop("fin")
        t.join(timeout=3.0)
        host.close()

    assert backend.state is TrayState.STOPPED
    assert not t.is_alive()


# ---------------------------------------------------------------------------
# Integracion 2: XEmbedBackend endurecido sobre un servidor X11 `Xvfb` REAL
# ---------------------------------------------------------------------------


def _find_free_display() -> str:
    for num in range(70, 120):
        if not os.path.exists(f"/tmp/.X11-unix/X{num}") and not os.path.exists(f"/tmp/.X{num}-lock"):
            return f":{num}"
    raise RuntimeError("no se encontro display Xvfb libre")


@pytest.fixture()
def xvfb_display(monkeypatch):
    if not sys.platform.startswith("linux") or shutil.which("Xvfb") is None:
        pytest.skip("requiere Linux con Xvfb")
    pytest.importorskip("Xlib")
    disp_name = _find_free_display()
    proc = subprocess.Popen(
        ["Xvfb", disp_name, "-screen", "0", "320x240x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sock_path = f"/tmp/.X11-unix/X{disp_name[1:]}"
    assert _wait_until(lambda: os.path.exists(sock_path), timeout=4.0), "Xvfb no arranco"
    monkeypatch.setenv("DISPLAY", disp_name)
    try:
        yield disp_name
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)


def test_integracion_xvfb_real_xembed_retirada_icccm_mapnotify_y_recuperacion(xvfb_display):
    import Xlib.X
    import Xlib.display

    mgr_disp = Xlib.display.Display(xvfb_display)
    screen = mgr_disp.screen()
    tray_atom = mgr_disp.intern_atom("_NET_SYSTEM_TRAY_S0")
    xembed_atom = mgr_disp.intern_atom("_XEMBED_INFO")
    # Escuchar SubstructureNotifyMask en root para observar UnmapNotify sintetico ICCCM
    screen.root.change_attributes(event_mask=Xlib.X.SubstructureNotifyMask)

    def create_manager_win():
        w = screen.root.create_window(0, 0, 24, 24, 0, screen.root_depth)
        w.set_selection_owner(tray_atom, Xlib.X.CurrentTime)
        mgr_disp.sync()
        return w

    mgr_win = create_manager_win()
    backend = XEmbedBackend()
    backend.start(
        TraySnapshot("online", "Club-AutotalPlay — Xvfb", icon_path("online")),
        [MenuEntry(id="open", label="Abrir panel", callback=lambda: None, default=True)],
    )
    t = threading.Thread(target=backend.run_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(
            lambda: backend.raw_icon is not None
            and getattr(backend.raw_icon, "_systray_manager", None) is not None
        )
        icon_win_id = backend.raw_icon._window.id

        # 3 ciclos de destruccion de bandeja + anomalia MapNotify + recuperacion
        for _ in range(3):
            # Destruir ventana manager (simula GNOME destruyendo tray al bloquear)
            mgr_win.destroy()
            mgr_disp.sync()

            assert _wait_until(lambda: backend.state is TrayState.SUSPENDED, timeout=3.0)
            # Verificar _XEMBED_MAPPED limpiado a 0
            prop = backend.raw_icon._window.get_full_property(xembed_atom, xembed_atom)
            assert prop is not None and list(prop.value) == [0, 0]

            # Verificar que se emitio UnmapNotify sintetico ICCCM a root
            saw_unmap = False
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and mgr_disp.pending_events():
                ev = mgr_disp.next_event()
                if ev.type == Xlib.X.UnmapNotify and ev.window.id == icon_win_id:
                    saw_unmap = True
                    break
            assert saw_unmap, "no se observo UnmapNotify ICCCM en root"

            # Simular anomalia: alguien (p. ej. Mutter) vuelve a mapear la ventana retirada
            orphan_proxy = mgr_disp.create_resource_object("window", icon_win_id)
            orphan_proxy.map()
            mgr_disp.sync()
            # El backend debe detectarlo por MapNotify y re-retirarla sin bloquearse
            assert _wait_until(
                lambda: orphan_proxy.get_attributes().map_state == Xlib.X.IsUnmapped,
                timeout=2.0,
            )
            assert backend.state is TrayState.SUSPENDED

            # Reaparece la bandeja y recuperamos limpiamente
            mgr_win = create_manager_win()
            assert backend.recover("tray-volvio") is True
            assert backend.state is TrayState.ACTIVE
    finally:
        backend.stop("xvfb-done")
        t.join(timeout=3.0)
        try:
            mgr_win.destroy()
        except Exception:
            pass
        mgr_disp.close()

    assert backend.state is TrayState.STOPPED
    assert not t.is_alive()
