"""Subsistema de bandeja de Club-AutotalPlay: daemon desacoplado + backends.

Arquitectura desacoplada:
  - El daemon de reconexion WiFi corre independiente (servicio systemd o thread
    propio si no existe otro proceso vivo).
  - La bandeja se gestiona mediante `TrayController` + `TrayBackend` con
    maquina de estados explicita (`TrayState`):
      1. En GNOME (y escritorios con StatusNotifierWatcher): usa
         `StatusNotifierBackend` (D-Bus nativo `org.kde.StatusNotifierItem` +
         `com.canonical.dbusmenu`, sin ventanas X11 y compatible con AppImage)
         o `AppIndicatorBackend` (GI `AyatanaAppIndicator3` / `AppIndicator3`
         con fallback GtkStatusIcon deshabilitado).
      2. En escritorios X11 sin SNI: conserva `XEmbedBackend` endurecido
         (ICCCM `XWithdrawWindow`, sin `grab_server`, callbacks blindados y
         deteccion de `MapNotify`/`ReparentNotify`).
      3. En Windows/macOS: delega a `PlatformTrayBackend` (`pystray`).

Todos los estados visuales (`online`, `reconnecting`, `offline`), el menu
contextual completo, el panel GUI, diagnostico, log y autostart se conservan
intactos.
"""
from __future__ import annotations

import logging
import signal
import subprocess
import threading
import time
from typing import Callable, Optional, Sequence

try:
    from PIL import Image
except Exception:  # pragma: no cover - entornos sin extra [gui]
    Image = None  # type: ignore[assignment]

from . import core, daemon
from .assets import icon_path as _icon_path
from .launch import open_path, repair_autostart, self_command
from .tray_appindicator import AppIndicatorBackend
from .tray_factory import BackendCapabilities, BackendSelection, TrayBackendFactory
from .tray_lifecycle import (
    MenuEntry,
    TrayBackend,
    TrayBackendError,
    TrayBackendUnavailableError,
    TrayLifecycle,
    TraySnapshot,
    TrayState,
)
from .tray_sni import StatusNotifierBackend
from .tray_xembed import PlatformTrayBackend, XEmbedBackend, patch_pystray_xorg

log = logging.getLogger("club_autotalplay.tray")

__all__ = [
    "AppIndicatorBackend",
    "BackendCapabilities",
    "BackendSelection",
    "MenuEntry",
    "PlatformTrayBackend",
    "StatusNotifierBackend",
    "TrayApp",
    "TrayBackend",
    "TrayBackendError",
    "TrayBackendFactory",
    "TrayBackendUnavailableError",
    "TrayController",
    "TrayLifecycle",
    "TraySnapshot",
    "TrayState",
    "XEmbedBackend",
    "run",
]


def _state_name(state):
    """Mapea el state.json a nombre de icono."""
    if not state:
        return "offline"
    if state.get("online"):
        return "online"
    if state.get("probe") == "captive" or state.get("last_action") in (
        "granted",
        "granted-cached",
        "granted-after-bounce",
        "bounced",
        "cooldown",
        "bounce-cooldown",
        "portal-down",
        "portal-backoff",
    ):
        return "reconnecting"
    return "offline"


def _title(state):
    if not state:
        return "Club-AutotalPlay — sin datos"
    ssid = state.get("ssid") or core.SSID
    if state.get("online"):
        return f"Club-AutotalPlay — {ssid} (en línea)"
    if state.get("probe") == "captive":
        return f"Club-AutotalPlay — {ssid} (reconectando)"
    return f"Club-AutotalPlay — {ssid} (sin conexión)"


def _snapshot_from_state(state) -> TraySnapshot:
    sname = _state_name(state)
    return TraySnapshot(
        state_name=sname,
        title=_title(state),
        icon_path=_icon_path(sname),
    )


def _patch_xorg_no_grab():
    """Compatibilidad: aplica el blindaje G2 completo a `pystray._xorg.Icon`."""
    return patch_pystray_xorg()


def _patch_xorg_withdraw_when_orphan(cls):
    """Compatibilidad historica: delega al parche completo de `pystray._xorg`."""
    if cls is None or not (
        hasattr(cls, "_on_destroy_notify") and hasattr(cls, "_update_icon")
    ):
        return False
    return patch_pystray_xorg()


class TrayController:
    """Coordina un unico `TrayBackend` activo y garantiza invariantes G3.

    Invariantes reforzados:
      - Un unico backend activo a la vez (invariante 1).
      - Cambios o recuperaciones siempre detienen y limpian el backend previo
        antes de crear uno nuevo (cero ventanas XEmbed huerfanas).
      - Los errores de bandeja se encapsulan y recuperan de forma acotada sin
        tumbar ni bloquear el proceso ni el daemon.
    """

    def __init__(
        self,
        *,
        backend_factory: Callable[[], TrayBackend],
        menu: Sequence[MenuEntry],
        max_restarts: int = 3,
        restart_delay: float = 0.5,
    ) -> None:
        self._backend_factory = backend_factory
        self._menu = tuple(menu)
        self._max_restarts = max_restarts
        self._restart_delay = restart_delay
        self._lock = threading.RLock()
        self._backend: Optional[TrayBackend] = None
        self._stop_event = threading.Event()
        self._started = False
        self._last_snapshot: Optional[TraySnapshot] = None

    @property
    def backend(self) -> Optional[TrayBackend]:
        with self._lock:
            return self._backend

    @property
    def state(self) -> TrayState:
        with self._lock:
            if self._backend is None:
                return (
                    TrayState.STOPPED
                    if self._stop_event.is_set()
                    else TrayState.UNINITIALIZED
                )
            return self._backend.state

    def start(self, initial: TraySnapshot) -> TrayBackend:
        """Crea e inicia un unico backend. Rechaza doble inicializacion."""
        with self._lock:
            if self._started and self._backend is not None and not self._backend.lifecycle.is_terminal:
                raise TrayBackendError("TrayController ya tiene un backend activo")
            if self._stop_event.is_set():
                raise TrayBackendError("TrayController ya fue detenido")
            self._last_snapshot = initial
            backend = self._backend_factory()
            backend.start(initial, self._menu)
            self._backend = backend
            self._started = True
            return backend

    def switch_backend(
        self,
        new_backend: TrayBackend,
        snapshot: Optional[TraySnapshot] = None,
        reason: str = "cambio de backend",
    ) -> TrayBackend:
        """Detiene y limpia el backend anterior antes de activar `new_backend`."""
        with self._lock:
            prev = self._backend
            self._backend = None
        if prev is not None:
            try:
                prev.stop(reason=reason)
            except Exception as exc:
                log.debug("controller: error cerrando backend previo %s: %s", prev.name, exc)
        with self._lock:
            if self._stop_event.is_set():
                new_backend.stop(reason="controller detenido")
                raise TrayBackendError("TrayController ya fue detenido")
            snap = snapshot or self._last_snapshot or _snapshot_from_state({})
            self._last_snapshot = snap
            new_backend.start(snap, self._menu)
            self._backend = new_backend
            self._started = True
            return new_backend

    def update(self, snapshot: TraySnapshot) -> bool:
        with self._lock:
            self._last_snapshot = snapshot
            backend = self._backend
        if backend is None or self._stop_event.is_set():
            return False
        try:
            return backend.update(snapshot)
        except Exception as exc:
            log.debug("controller: update fallo en %s: %s", backend.name, exc)
            return False

    def suspend(self, reason: str = "") -> None:
        with self._lock:
            backend = self._backend
        if backend is not None:
            try:
                backend.suspend(reason=reason)
            except Exception as exc:
                log.debug("controller: suspend fallo en %s: %s", backend.name, exc)

    def recover(self, reason: str = "") -> bool:
        with self._lock:
            backend = self._backend
        if backend is None or self._stop_event.is_set():
            return False
        try:
            return backend.recover(reason=reason)
        except Exception as exc:
            log.debug("controller: recover fallo en %s: %s", backend.name, exc)
            return False

    def run_forever(self, initial: TraySnapshot) -> None:
        """Ejecuta el backend con recuperacion acotada ante excepciones."""
        restarts = 0
        snap = initial
        while not self._stop_event.is_set():
            backend = self.backend
            if backend is None:
                try:
                    backend = self.start(snap)
                except Exception as exc:
                    log.error("tray: fallo al iniciar backend: %s", exc)
                    restarts += 1
                    if restarts > self._max_restarts or self._stop_event.is_set():
                        return
                    self._stop_event.wait(self._restart_delay)
                    continue

            try:
                backend.run_loop()
            except Exception as exc:
                log.error("tray: excepcion en backend %s: %s", backend.name, exc)
                try:
                    backend.lifecycle.mark_failed(reason=str(exc))
                except Exception:
                    pass

            if self._stop_event.is_set():
                break

            failed = backend.state is TrayState.FAILED
            # Limpiar siempre el backend que termino antes de reintentar
            try:
                backend.stop(reason="limpieza post-loop")
            except Exception:
                pass
            with self._lock:
                if self._backend is backend:
                    self._backend = None
                    self._started = False
                    if self._last_snapshot is not None:
                        snap = self._last_snapshot

            if not failed:
                # Salida limpia solicitada por el usuario o por stop()
                break

            restarts += 1
            if restarts > self._max_restarts:
                log.error(
                    "tray: se alcanzo el limite de recuperaciones (%d); "
                    "bandeja detenida sin bloquear el daemon",
                    self._max_restarts,
                )
                break
            log.info(
                "tray: recuperando backend tras fallo (intento %d/%d)",
                restarts,
                self._max_restarts,
            )
            self._stop_event.wait(self._restart_delay)

    def stop(self, reason: str = "") -> None:
        self._stop_event.set()
        with self._lock:
            backend = self._backend
        if backend is not None:
            try:
                backend.stop(reason=reason or "controller stop")
            except Exception as exc:
                log.debug("controller: error en stop(%s): %s", backend.name, exc)


class TrayApp:
    """Aplicacion de bandeja desacoplada del daemon de reconexion."""

    def __init__(
        self,
        *,
        backend: Optional[TrayBackend] = None,
        preferred_backend: Optional[str] = None,
        poll_interval: float = 2.0,
    ) -> None:
        self._stop = threading.Event()
        self._icon = None  # compatibilidad con tests existentes
        self._injected_backend = backend
        self._preferred_backend = preferred_backend
        self._poll_interval = poll_interval
        self._controller: Optional[TrayController] = None
        self._watcher: Optional[threading.Thread] = None
        self._daemon_worker: Optional[threading.Thread] = None
        self._owns_daemon = False
        self._gui_proc = None
        self._diag_proc = None
        self._selection: Optional[BackendSelection] = None

    @property
    def controller(self) -> Optional[TrayController]:
        return self._controller

    @property
    def backend(self) -> Optional[TrayBackend]:
        if self._controller is not None:
            return self._controller.backend
        return self._injected_backend

    @property
    def selection(self) -> Optional[BackendSelection]:
        return self._selection

    # --- daemon existente (ciclo de vida separado de la bandeja) ------------

    @staticmethod
    def _daemon_already_running():
        """¿Hay ya un daemon vivo (p.ej. el servicio systemd)?"""
        return daemon.daemon_alive()

    def _daemon_thread(self):
        # daemon.run es bloqueante; corre en este thread con su propio loop.
        daemon.run(poll=core.POLL_SECONDS)

    def _ensure_daemon(self) -> None:
        if self._daemon_already_running():
            log.info("daemon ya corriendo (servicio); el tray solo lo observa")
            self._owns_daemon = False
            return
        log.info("tray arrancando (daemon en background)")
        self._owns_daemon = True
        self._daemon_worker = threading.Thread(
            target=self._daemon_thread, daemon=True, name="daemon"
        )
        self._daemon_worker.start()

    # --- watcher de estado --------------------------------------------------

    def _watcher_thread(self):
        """Lee state.json cada 2 s y actualiza el icono SOLO si cambio.

        Invariantes:
          - Nunca envia actualizaciones cuando el backend esta retirado,
            suspendido o detenido.
          - Si el backend XEmbed esta en SUSPENDED, solicita `recover()` cada
            ~6 s sin mutar titulo ni icono mientras siga retirado.
          - Mantiene compatibilidad directa cuando `self._icon` fue inyectado
            en pruebas unitarias heredadas.
        """
        shown: Optional[tuple[str, str]] = None
        ticks = 0
        while not self._stop.is_set():
            state = core.load_state()
            snap = _snapshot_from_state(state)
            want = (snap.state_name, snap.title)
            ticks += 1

            controller = self._controller
            if controller is not None:
                backend = controller.backend
                if backend is not None:
                    bstate = backend.state
                    if bstate is TrayState.STOPPED:
                        break
                    if bstate is TrayState.SUSPENDED:
                        # Solo XEmbed necesita sondeo periodico para redock;
                        # SNI/AppIndicator reaccionan por eventos D-Bus.
                        if backend.name == "xembed" and ticks % 3 == 0:
                            if controller.recover(reason="sondeo bandeja Xorg"):
                                shown = None
                    elif bstate is TrayState.ACTIVE and want != shown:
                        if controller.update(snap):
                            shown = want
            elif self._icon is not None:
                # Ruta de compatibilidad para tests heredados que inyectan `_icon`.
                if (
                    shown is not None
                    and ticks % 3 == 0
                    and getattr(self._icon, "_systray_manager", True) is None
                ):
                    shown = None
                if want != shown:
                    try:
                        self._icon.icon = Image.open(snap.icon_path)
                        self._icon.title = snap.title
                        shown = want
                    except Exception as e:
                        log.debug("no pude actualizar icono: %s", e)

            self._stop.wait(self._poll_interval)

    # --- acciones del menu (todas preservadas) ------------------------------

    def _reconnect_now(self, *_args):
        # dispara un ciclo inmediato (el daemon tambien lo hace; el grant es
        # idempotente y hay cooldown en state.json)
        threading.Thread(
            target=daemon.run_once, daemon=True, name="manual-reconnect"
        ).start()

    @staticmethod
    def _spawn(proc, *args):
        """Lanza `args` como proceso aparte salvo que `proc` siga vivo."""
        if proc is not None and proc.poll() is None:
            return proc  # ya abierto
        try:
            return subprocess.Popen(self_command(*args))
        except Exception as e:
            log.error("no pude abrir %s: %s", args, e)
            return proc

    def _open_gui(self, *args):
        """Abre el panel en un PROCESO aparte (una sola instancia)."""
        self._gui_proc = self._spawn(self._gui_proc, "gui")

    def _open_diag(self, *args):
        # proceso propio: con el panel ya abierto, el diagnostico no se pierde
        self._diag_proc = self._spawn(self._diag_proc, "gui", "--diag")

    def _open_log(self, *args):
        open_path(core.LOG_PATH)

    def _quit(self, *_args):
        self.stop(reason="accion Salir del usuario")

    def stop(self, reason: str = "stop") -> None:
        """Detiene bandeja e hilo de vigilancia de forma idempotente y limpia."""
        self._stop.set()
        if self._controller is not None:
            self._controller.stop(reason=reason)
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
        watcher = self._watcher
        if (
            watcher is not None
            and watcher.is_alive()
            and watcher is not threading.current_thread()
        ):
            watcher.join(timeout=3.0)

    def _build_menu_entries(self) -> tuple[MenuEntry, ...]:
        return (
            MenuEntry(
                id="open-gui",
                label="Abrir panel",
                callback=self._open_gui,
                default=True,
            ),
            MenuEntry(
                id="reconnect",
                label="Reconectar ahora",
                callback=self._reconnect_now,
            ),
            MenuEntry(
                id="diag",
                label="Diagnóstico",
                callback=self._open_diag,
            ),
            MenuEntry(
                id="open-log",
                label="Abrir log completo",
                callback=self._open_log,
            ),
            MenuEntry(id="sep-1", separator=True),
            MenuEntry(
                id="quit",
                label="Salir",
                callback=self._quit,
            ),
        )

    def _create_backend(self) -> TrayBackend:
        if self._injected_backend is not None:
            backend = self._injected_backend
            self._injected_backend = None
            return backend
        backend, selection = TrayBackendFactory.create(
            preferred=self._preferred_backend
        )
        self._selection = selection
        return backend

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handle_sig(signum, _frame):
            log.info("tray: recibi senal %s, cerrando limpiamente", signum)
            self.stop(reason=f"senal {signum}")

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_sig)
            except Exception:
                pass

    # --- arranque -----------------------------------------------------------

    def run(self):
        core.setup_logging()
        repair_autostart()
        self._install_signal_handlers()

        # 1. Ciclo de vida del daemon (independiente de la bandeja)
        self._ensure_daemon()

        # 2. Ciclo de vida de la bandeja (seleccion determinista + FSM)
        initial_state = core.load_state()
        initial_snapshot = _snapshot_from_state(initial_state or {})
        menu_entries = self._build_menu_entries()

        self._controller = TrayController(
            backend_factory=self._create_backend,
            menu=menu_entries,
        )

        self._watcher = threading.Thread(
            target=self._watcher_thread, daemon=True, name="watcher"
        )
        self._watcher.start()

        try:
            self._controller.run_forever(initial_snapshot)
        except Exception as exc:
            log.error("tray: error fatal en controlador de bandeja: %s", exc)
        finally:
            self._stop.set()
            self._controller.stop(reason="salida de TrayApp.run")
            if self._watcher is not None and self._watcher.is_alive():
                self._watcher.join(timeout=3.0)


def run():
    TrayApp().run()
