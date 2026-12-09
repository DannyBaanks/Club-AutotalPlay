"""Backend AppIndicator via GObject Introspection (AyatanaAppIndicator3 / AppIndicator3).

Se utiliza cuando PyGObject (`gi`), GTK 3 y el typelib de AyatanaAppIndicator3
(preferido) o AppIndicator3 estan genuinamente disponibles en el runtime Python
actual (p. ej. ejecucion con Python del sistema o venv con PyGObject).

Decisiones criticas de estabilidad:
  - Nunca modifica `sys.path` para importar silenciosamente `gi` del sistema
    desde un AppImage o venv aislado.
  - Subclasifica `Indicator` sobrescribiendo `do_fallback` -> `None` para
    impedir que `libayatana-appindicator3` cree silenciosamente un
    `GtkStatusIcon` (XEmbed) cuando `StatusNotifierWatcher` desaparece al
    bloquear la pantalla en GNOME.
  - Todos los callbacks diferidos en `GLib.idle_add` validan estado y epoca
    (`generation`) para no operar sobre recursos destruidos.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import threading
from typing import Any, Callable, Optional, Sequence, Tuple

from .tray_lifecycle import (
    MenuEntry,
    TrayBackend,
    TrayBackendError,
    TraySnapshot,
    TrayState,
)

log = logging.getLogger("club_autotalplay.tray.appindicator")


@dataclasses.dataclass(frozen=True)
class GIProbeResult:
    available: bool
    namespace: Optional[str]
    reason: str


def probe_gi_appindicator() -> GIProbeResult:
    """Inspecciona si GI + GTK 3 + AyatanaAppIndicator3/AppIndicator3 estan disponibles."""
    try:
        import gi  # type: ignore[import-not-found]
    except Exception as exc:
        return GIProbeResult(
            available=False,
            namespace=None,
            reason=f"PyGObject (gi) no disponible en este runtime: {exc}",
        )

    try:
        gi.require_version("Gtk", "3.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib, Gtk  # type: ignore[import-not-found]
    except Exception as exc:
        return GIProbeResult(
            available=False,
            namespace=None,
            reason=f"Gtk 3.0 / GLib 2.0 no disponibles via GI: {exc}",
        )

    namespace: Optional[str] = None
    last_err = ""
    for candidate in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(candidate, "0.1")
            __import__(f"gi.repository.{candidate}", fromlist=[candidate])
            namespace = candidate
            break
        except Exception as exc:
            last_err = str(exc)

    if namespace is None:
        return GIProbeResult(
            available=False,
            namespace=None,
            reason=(
                "Ni AyatanaAppIndicator3-0.1 ni AppIndicator3-0.1 estan "
                f"disponibles en GI ({last_err})"
            ),
        )

    try:
        ok = Gtk.init_check([])
        gtk_ok = ok[0] if isinstance(ok, tuple) else bool(ok)
        if not gtk_ok:
            return GIProbeResult(
                available=False,
                namespace=namespace,
                reason="Gtk.init_check([]) fallo (sin display grafico utilizable)",
            )
    except Exception as exc:
        return GIProbeResult(
            available=False,
            namespace=namespace,
            reason=f"Gtk.init_check fallo: {exc}",
        )

    _ = GLib
    return GIProbeResult(
        available=True,
        namespace=namespace,
        reason=f"GI {namespace}-0.1 + Gtk-3.0 operativos",
    )


def _load_gi_modules() -> Tuple[Any, Any, Any, str]:
    """Carga (GLib, Gtk, IndicatorMod, namespace) tras validar Gtk.init_check."""
    import gi  # type: ignore[import-not-found]

    gi.require_version("Gtk", "3.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import GLib, Gtk  # type: ignore[import-not-found]

    ok = Gtk.init_check([])
    gtk_ok = ok[0] if isinstance(ok, tuple) else bool(ok)
    if not gtk_ok:
        raise TrayBackendError("Gtk.init_check([]) devolvio False")

    last_exc: Optional[Exception] = None
    for candidate in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(candidate, "0.1")
            mod = getattr(
                __import__("gi.repository", fromlist=[candidate]),
                candidate,
            )
            return GLib, Gtk, mod, candidate
        except Exception as exc:
            last_exc = exc
    raise TrayBackendError(
        f"no se encontro AyatanaAppIndicator3 ni AppIndicator3 en GI: {last_exc}"
    )


def _icon_theme_and_name(icon_path: str) -> Tuple[str, str]:
    """Separa una ruta de PNG en `(directorio, nombre_sin_extension)`."""
    if not icon_path:
        return ("", "network-wireless")
    directory = os.path.dirname(os.path.abspath(icon_path))
    stem = os.path.splitext(os.path.basename(icon_path))[0]
    return (directory, stem)


def _create_no_fallback_indicator(indicator_mod: Any, app_id: str, icon_name: str) -> Any:
    """Instancia Indicator con fallback GtkStatusIcon (XEmbed) deshabilitado."""
    base_cls = indicator_mod.Indicator
    try:
        class _NoFallbackIndicator(base_cls):  # type: ignore[valid-type,misc]
            def do_fallback(self) -> Any:
                return None

            def do_unfallback(self, status_icon: Any) -> None:
                return None

        return _NoFallbackIndicator(
            id=app_id,
            icon_name=icon_name,
            category="ApplicationStatus",
        )
    except Exception as exc:
        log.debug("appindicator: fallback a Indicator.new (subclass fallo: %s)", exc)
        return base_cls.new(
            app_id,
            icon_name,
            indicator_mod.IndicatorCategory.APPLICATION_STATUS,
        )


class AppIndicatorBackend(TrayBackend):
    """Backend GI AyatanaAppIndicator3 / AppIndicator3 sin fallback XEmbed."""

    name = "appindicator-gi"
    supports_menu = True

    def __init__(
        self,
        *,
        app_id: str = "club-autotalplay",
        gi_loader: Optional[Callable[[], Tuple[Any, Any, Any, str]]] = None,
    ) -> None:
        super().__init__()
        self._app_id = app_id
        self._gi_loader = gi_loader or _load_gi_modules
        self._glib: Any = None
        self._gtk: Any = None
        self._indicator_mod: Any = None
        self._gi_namespace: Optional[str] = None
        self._indicator: Any = None
        self._gtk_menu: Any = None
        self._loop: Any = None
        self._signal_ids: list[int] = []
        self._destroyed = False

    @property
    def gi_namespace(self) -> Optional[str]:
        return self._gi_namespace

    def start(self, initial: TraySnapshot, menu: Sequence[MenuEntry]) -> None:
        with self._state_lock:
            if self.state is not TrayState.UNINITIALIZED:
                raise TrayBackendError(
                    f"AppIndicatorBackend ya iniciado (estado={self.state.value})"
                )
            self._lifecycle.transition(TrayState.STARTING, reason="start")
            self._latest_snapshot = initial
            self._menu = tuple(menu)

        try:
            self._glib, self._gtk, self._indicator_mod, self._gi_namespace = (
                self._gi_loader()
            )
            icon_dir, icon_name = _icon_theme_and_name(initial.icon_path)
            self._indicator = _create_no_fallback_indicator(
                self._indicator_mod, self._app_id, icon_name
            )
            if icon_dir and hasattr(self._indicator, "set_icon_theme_path"):
                self._indicator.set_icon_theme_path(icon_dir)
            self._apply_snapshot_locked(initial)
            self._build_menu_locked(self._menu)

            if hasattr(self._indicator, "connect"):
                try:
                    sid = self._indicator.connect(
                        "connection-changed", self._on_connection_changed
                    )
                    self._signal_ids.append(sid)
                except Exception as exc:
                    log.debug("appindicator: no pude conectar connection-changed: %s", exc)

            self._indicator.set_status(self._indicator_mod.IndicatorStatus.ACTIVE)
            self._loop = self._glib.MainLoop.new(None, False)
            self._lifecycle.transition(
                TrayState.ACTIVE,
                reason=f"GI {self._gi_namespace} activo",
            )
        except Exception as exc:
            self._lifecycle.mark_failed(reason=f"fallo iniciando GI AppIndicator: {exc}")
            self._teardown_objects()
            raise TrayBackendError(f"no pude iniciar AppIndicatorBackend: {exc}") from exc

    def run_loop(self) -> None:
        if self._lifecycle.is_terminal:
            return
        if self._loop is None:
            raise TrayBackendError("AppIndicatorBackend.run_loop llamado sin start()")
        try:
            self._loop.run()
        except Exception as exc:
            if not self._lifecycle.is_terminal:
                self._lifecycle.mark_failed(reason=f"error en GLib MainLoop: {exc}")
                raise
        finally:
            self._teardown_objects()
            if not self._lifecycle.is_terminal and self.state is not TrayState.FAILED:
                self._lifecycle.mark_stopped(reason="GLib MainLoop finalizado")

    def update(self, snapshot: TraySnapshot) -> bool:
        with self._state_lock:
            self._latest_snapshot = snapshot
            if not self._lifecycle.allows_updates or self._destroyed:
                return False
            expected_gen = self._lifecycle.generation

        def _do_update() -> bool:
            with self._state_lock:
                if (
                    self._destroyed
                    or self._indicator is None
                    or not self._lifecycle.is_generation_current(expected_gen)
                    or not self._lifecycle.allows_updates
                ):
                    return False
                try:
                    self._apply_snapshot_locked(snapshot)
                except Exception as exc:
                    log.debug("appindicator: error aplicando actualizacion: %s", exc)
            return False

        self._schedule_idle(_do_update)
        return True

    def suspend(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal or self.state is TrayState.SUSPENDED:
                return
            if self.state in (TrayState.ACTIVE, TrayState.STARTING, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "suspend")
            self._lifecycle.transition(TrayState.SUSPENDED, reason=reason or "suspend")

        def _do_passive() -> bool:
            with self._state_lock:
                if self._destroyed or self._indicator is None or self._lifecycle.is_terminal:
                    return False
                try:
                    self._indicator.set_status(
                        self._indicator_mod.IndicatorStatus.PASSIVE
                    )
                except Exception as exc:
                    log.debug("appindicator: error pasando a PASSIVE: %s", exc)
            return False

        self._schedule_idle(_do_passive)

    def recover(self, reason: str = "") -> bool:
        with self._state_lock:
            if self._lifecycle.is_terminal or self._destroyed or self._indicator is None:
                return False
            if self.state is TrayState.ACTIVE:
                return True
            self._lifecycle.transition(TrayState.RECOVERING, reason=reason or "recover")
            expected_gen = self._lifecycle.generation
            snap = self._latest_snapshot

        def _do_recover() -> bool:
            with self._state_lock:
                if (
                    self._destroyed
                    or self._indicator is None
                    or not self._lifecycle.is_generation_current(expected_gen)
                ):
                    return False
                try:
                    if snap is not None:
                        self._apply_snapshot_locked(snap)
                    self._indicator.set_status(
                        self._indicator_mod.IndicatorStatus.ACTIVE
                    )
                    self._lifecycle.transition(
                        TrayState.ACTIVE, reason=reason or "recuperado"
                    )
                except Exception as exc:
                    log.debug("appindicator: fallo recuperacion: %s", exc)
                    self._lifecycle.transition(
                        TrayState.SUSPENDED, reason=f"recuperacion diferida: {exc}"
                    )
            return False

        self._schedule_idle(_do_recover)
        return True

    def stop(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return
            if self.state in (TrayState.ACTIVE, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "stop")
            self._lifecycle.mark_stopped(reason=reason or "stop")
            loop = self._loop

        def _do_quit() -> bool:
            self._teardown_objects()
            if loop is not None:
                try:
                    loop.quit()
                except Exception:
                    pass
            return False

        if self._glib is not None and loop is not None:
            self._schedule_idle(_do_quit)
        else:
            self._teardown_objects()

    # --- helpers internos --------------------------------------------------

    def _schedule_idle(self, fn: Callable[[], bool]) -> None:
        glib = self._glib
        if glib is None:
            return
        try:
            glib.idle_add(fn)
        except Exception as exc:
            log.debug("appindicator: idle_add fallo: %s", exc)

    def _apply_snapshot_locked(self, snapshot: TraySnapshot) -> None:
        if self._indicator is None or self._destroyed:
            return
        icon_dir, icon_name = _icon_theme_and_name(snapshot.icon_path)
        if icon_dir and hasattr(self._indicator, "set_icon_theme_path"):
            self._indicator.set_icon_theme_path(icon_dir)
        if hasattr(self._indicator, "set_icon_full"):
            self._indicator.set_icon_full(icon_name, snapshot.title)
        elif hasattr(self._indicator, "set_icon"):
            self._indicator.set_icon(icon_name)
        if hasattr(self._indicator, "set_title"):
            self._indicator.set_title(snapshot.title)

    def _build_menu_locked(self, menu: Sequence[MenuEntry]) -> None:
        gtk = self._gtk
        gtk_menu = gtk.Menu.new()
        default_widget = None

        for entry in menu:
            if entry.separator:
                gtk_menu.append(gtk.SeparatorMenuItem())
                continue
            item = gtk.MenuItem.new_with_label(entry.label)
            item.set_sensitive(bool(entry.enabled))
            item.connect("activate", self._make_menu_handler(entry))
            if entry.default and default_widget is None:
                default_widget = item
            gtk_menu.append(item)

        gtk_menu.show_all()
        self._gtk_menu = gtk_menu
        self._indicator.set_menu(gtk_menu)
        if default_widget is not None and hasattr(
            self._indicator, "set_secondary_activate_target"
        ):
            self._indicator.set_secondary_activate_target(default_widget)

    def _make_menu_handler(self, entry: MenuEntry) -> Callable[..., None]:
        def _handler(*_args: Any) -> None:
            if self._destroyed or not self._lifecycle.allows_callbacks:
                return
            cb = entry.callback
            if cb is None or not entry.enabled:
                return
            expected_gen = self._lifecycle.generation

            def _runner() -> None:
                if self._destroyed or not self._lifecycle.is_generation_current(expected_gen):
                    return
                try:
                    cb()
                except Exception as exc:
                    log.error("appindicator: error en accion '%s': %s", entry.id, exc)

            threading.Thread(
                target=_runner, daemon=True, name=f"tray-gi-{entry.id}"
            ).start()

        return _handler

    def _on_connection_changed(self, _indicator: Any, connected: bool) -> None:
        if self._destroyed or self._lifecycle.is_terminal:
            return
        if connected:
            if self.state in (TrayState.SUSPENDED, TrayState.FAILED):
                self.recover(reason="StatusNotifierWatcher reconectado")
        else:
            if self.state in (TrayState.ACTIVE, TrayState.RECOVERING):
                self.suspend(reason="StatusNotifierWatcher desconectado")

    def _teardown_objects(self) -> None:
        with self._state_lock:
            self._destroyed = True
            ind = self._indicator
            self._indicator = None
            self._gtk_menu = None
            sids = list(self._signal_ids)
            self._signal_ids.clear()
        if ind is not None:
            for sid in sids:
                try:
                    ind.disconnect(sid)
                except Exception:
                    pass
            try:
                if self._indicator_mod is not None:
                    ind.set_status(self._indicator_mod.IndicatorStatus.PASSIVE)
            except Exception:
                pass
            if hasattr(ind, "run_dispose"):
                try:
                    ind.run_dispose()
                except Exception:
                    pass
