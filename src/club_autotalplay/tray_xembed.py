"""Backend XEmbed endurecido (alternativa para escritorios X11 sin SNI) y
backend de plataforma para Windows/macOS.

Corrige las condiciones de carrera entre `pystray._xorg` y Mutter/GNOME:
  1. Retirada ICCCM §4.1.4 real (`XWithdrawWindow`): limpia `_XEMBED_MAPPED`,
     desmapea la ventana y envia `UnmapNotify` sintetico a root con
     `SubstructureRedirectMask | SubstructureNotifyMask` + `flush()`.
  2. Cero round-trips X11 antes de retirar: `_on_destroy_notify` retira
     inmediatamente sin llamar `_dock_window()` ni `get_selection_owner()`.
  3. Cero `grab_server()`: `_get_systray_manager` nunca bloquea el servidor X.
  4. Callbacks blindados (`_on_expose`, `_draw`, `_update_title`,
     `_update_icon`, `_stop`): no operan sobre ventanas retiradas o destruidas.
  5. Deteccion de anomalias `MapNotify` y `ReparentNotify`: si Mutter o X11
     remapean o reparentan una ventana retirada, se re-retira de forma
     idempotente sin bloquear el hilo principal.
  6. Despacho entre hilos acotado: el cierre nunca cuelga esperando `_queue`.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any, Callable, Optional, Sequence

from .tray_lifecycle import (
    MenuEntry,
    TrayBackend,
    TrayBackendError,
    TraySnapshot,
    TrayState,
)

log = logging.getLogger("club_autotalplay.tray.xembed")

_XEMBED_VERSION = 0
_XEMBED_MAPPED = 1
_REWITHDRAW_LOG_INTERVAL = 5.0


def _xlib_errors() -> tuple[type[BaseException], ...]:
    """Tupla de excepciones de red/protocolo Xlib a capturar sin tumbar la app."""
    base: list[type[BaseException]] = [OSError, AttributeError, RuntimeError]
    try:
        import Xlib.error as xerr

        for name in (
            "XError",
            "BadDrawable",
            "BadWindow",
            "BadMatch",
            "BadAtom",
            "ConnectionClosedError",
            "DisplayError",
        ):
            cls = getattr(xerr, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                base.append(cls)
    except Exception:
        pass
    try:
        import pystray._xorg as xorg

        xerr_cls = getattr(xorg, "XError", None)
        if isinstance(xerr_cls, type) and issubclass(xerr_cls, BaseException):
            base.append(xerr_cls)
    except Exception:
        pass
    return tuple(dict.fromkeys(base))


def icccm_withdraw_window(
    display: Any,
    window: Any,
    xembed_info_atom: Any = None,
) -> bool:
    """Retira una ventana X11 conforme a ICCCM §4.1.4 (`XWithdrawWindow`).

    Pasos (cero round-trips sincronos):
      1. Si hay `_XEMBED_INFO`, limpia el bit `_XEMBED_MAPPED` (`[0, 0]`).
      2. Desmapea la ventana (`window.unmap()`).
      3. Envia evento sintetico `UnmapNotify` a la ventana raiz con
         `SubstructureRedirectMask | SubstructureNotifyMask` y
         `from_configure=0`.
      4. `display.flush()` (no bloqueante).

    Tolera objetos parciales/mock en pruebas unitarias sin fallar.
    """
    if display is None or window is None:
        return False

    errs = _xlib_errors()
    ok = False

    # 1. Limpiar _XEMBED_MAPPED para que ningun embedder/WM intente mapearla
    if xembed_info_atom is not None and hasattr(window, "change_property"):
        try:
            window.change_property(
                xembed_info_atom, xembed_info_atom, 32, [_XEMBED_VERSION, 0]
            )
        except errs as exc:
            log.debug("xembed: error limpiando _XEMBED_INFO: %s", exc)

    # 2. Unmap local
    try:
        window.unmap()
        ok = True
    except errs as exc:
        log.debug("xembed: error en window.unmap(): %s", exc)

    # 3. Evento sintetico UnmapNotify a root (ICCCM §4.1.4 XWithdrawWindow)
    if hasattr(display, "screen") and hasattr(display, "send_event"):
        try:
            import Xlib.X
            import Xlib.protocol.event as xevent

            root = display.screen().root
            if root is not None:
                root_id = getattr(root, "id", root)
                win_id = getattr(window, "id", window)
                ev = xevent.UnmapNotify(
                    event=root_id,
                    window=win_id,
                    from_configure=0,
                )
                mask = (
                    Xlib.X.SubstructureRedirectMask
                    | Xlib.X.SubstructureNotifyMask
                )
                display.send_event(root, ev, propagate=False, event_mask=mask)
        except errs as exc:
            log.debug("xembed: error enviando UnmapNotify sintetico: %s", exc)
        except Exception as exc:
            log.debug("xembed: no pude construir UnmapNotify sintetico: %s", exc)

    # 4. Flush asincrono (nunca sync())
    if hasattr(display, "flush"):
        try:
            display.flush()
        except errs as exc:
            log.debug("xembed: error en display.flush(): %s", exc)

    return ok


def _set_xembed_mapped(window: Any, xembed_info_atom: Any, mapped: bool) -> None:
    if window is None or xembed_info_atom is None or not hasattr(window, "change_property"):
        return
    try:
        window.change_property(
            xembed_info_atom,
            xembed_info_atom,
            32,
            [_XEMBED_VERSION, _XEMBED_MAPPED if mapped else 0],
        )
    except _xlib_errors() as exc:
        log.debug("xembed: error actualizando _XEMBED_INFO: %s", exc)


def _icon_root_id(icon: Any) -> Optional[int]:
    display = getattr(icon, "_display", None)
    if display is None or not hasattr(display, "screen"):
        return None
    try:
        root = display.screen().root
        return getattr(root, "id", None)
    except Exception:
        return None


def _x11_safe_title(title: str) -> str:
    """Convierte un titulo UTF-8 a una cadena valida para XA_STRING (latin-1).

    `python-xlib` codifica `set_wm_name` con latin-1; un em-dash (`—`, U+2014)
    lanzaba `UnicodeEncodeError` en cada actualizacion de titulo en Xorg,
    impidiendo que el watcher marcara el estado como aplicado.
    """
    text = (title or "").replace("\u2014", "-").replace("\u2013", "-")
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _icon_is_destroyed(icon: Any) -> bool:
    return bool(
        getattr(icon, "_xembed_destroyed", False)
        or getattr(icon, "_xembed_stopping", False)
        or getattr(icon, "_window", None) is None
        or getattr(icon, "_display", None) is None
    )


def _icon_is_drawable(icon: Any) -> bool:
    if _icon_is_destroyed(icon):
        return False
    if getattr(icon, "_xembed_withdrawn", False):
        return False
    if getattr(icon, "_systray_manager", None) is None:
        return False
    lifecycle = getattr(icon, "_xembed_lifecycle", None)
    if lifecycle is not None and not lifecycle.allows_callbacks:
        return False
    return True


def _notify_lifecycle(icon: Any, action: str, reason: str = "") -> None:
    cb = getattr(icon, "_xembed_on_state_event", None)
    if callable(cb):
        try:
            cb(action, reason)
        except Exception as exc:
            log.debug("xembed: callback de ciclo de vida fallo: %s", exc)


def patch_pystray_xorg() -> bool:
    """Parchea `pystray._xorg.Icon` con blindaje completo G2.

    Devuelve True si `pystray._xorg.Icon` existe con el contrato esperado y fue
    parcheado (es idempotente). Devuelve False en plataformas sin Xlib o si
    pystray cambio su estructura interna.
    """
    try:
        import pystray._xorg as xorg
        import Xlib.X
    except Exception:
        return False

    cls = getattr(xorg, "Icon", None)
    if cls is None or not hasattr(cls, "_get_systray_manager"):
        return False

    # Si ya parcheamos exactamente esta clase, mantener idempotencia.
    if getattr(cls, "_club_xembed_hardened", False):
        return True

    orig_init = getattr(cls, "__init__", None)
    orig_update = getattr(cls, "_update_icon", None)
    orig_update_title = getattr(cls, "_update_title", None)
    orig_draw = getattr(cls, "_draw", None)
    orig_stop = getattr(cls, "_stop", None)
    orig_mainloop = getattr(cls, "_mainloop", None)
    orig_rewrite = getattr(cls, "_rewrite_implementation", None)
    orig_dock = getattr(cls, "_dock_window", None)
    orig_destroy_handler = getattr(cls, "_on_destroy_notify", None)

    def _get_systray_manager(self: Any) -> Any:
        if (
            getattr(self, "_xembed_destroyed", False)
            or getattr(self, "_xembed_stopping", False)
            or getattr(self, "_display", None) is None
        ):
            return None
        try:
            owner = self._display.get_selection_owner(self._net_system_tray_sx)
            if owner != Xlib.X.NONE:
                return self._display.create_resource_object("window", owner.id)
        except _xlib_errors() as exc:
            log.debug("xembed: error consultando _NET_SYSTEM_TRAY_S*: %s", exc)
        return None

    cls._get_systray_manager = _get_systray_manager

    def _withdraw_icccm(self: Any, reason: str = "withdraw") -> bool:
        self._xembed_withdrawn = True
        self._xembed_mapped = False
        if _icon_is_destroyed(self):
            return False
        ok = icccm_withdraw_window(
            self._display,
            self._window,
            getattr(self, "_xembed_info", None),
        )
        _notify_lifecycle(self, "withdrawn", reason)
        return ok

    cls._withdraw_icccm = _withdraw_icccm

    def _on_destroy_notify(self: Any, event: Any) -> None:
        if _icon_is_destroyed(self):
            return
        win = getattr(self, "_window", None)
        ev_win = getattr(event, "window", None)
        if win is not None and ev_win is not None and getattr(ev_win, "id", None) == getattr(win, "id", None):
            self._xembed_destroyed = True
            self._xembed_withdrawn = True
            self._systray_manager = None
            _notify_lifecycle(self, "destroyed", "ventana propia destruida")
            return

        manager = getattr(self, "_systray_manager", None)
        if manager is None or ev_win is None or ev_win.id != manager.id:
            return

        # G2: CERO round-trips X11 antes de retirar la ventana (sin _dock_window).
        self._systray_manager = None
        self._withdraw_icccm(reason="bandeja Xorg destruida")
        log.info("tray xorg: bandeja desaparecio; icono retirado (ICCCM)")

    def _on_reparent_notify(self: Any, event: Any) -> None:
        if _icon_is_destroyed(self):
            return
        win = getattr(self, "_window", None)
        ev_win = getattr(event, "window", None)
        if win is None or ev_win is None or getattr(ev_win, "id", None) != getattr(win, "id", None):
            return

        parent = getattr(event, "parent", None)
        parent_id = getattr(parent, "id", None)
        root_id = _icon_root_id(self)
        manager = getattr(self, "_systray_manager", None)
        manager_id = getattr(manager, "id", None) if manager is not None else None

        # Si nos devolvieron a root o a un frame ajeno estando retirados/huerfanos,
        # retirar de inmediato conforme a ICCCM para impedir adopcion de Mutter.
        if (
            parent_id is not None
            and (
                (root_id is not None and parent_id == root_id)
                or manager_id is None
                or getattr(self, "_xembed_withdrawn", False)
            )
            and parent_id != manager_id
        ):
            self._systray_manager = None
            self._withdraw_icccm(reason=f"ReparentNotify anomalo (parent={parent_id})")
            log.info(
                "tray xorg: ReparentNotify hacia parent=%s fuera de bandeja; icono retirado",
                parent_id,
            )

    def _on_unmap_notify(self: Any, event: Any) -> None:
        win = getattr(self, "_window", None)
        ev_win = getattr(event, "window", None)
        if win is not None and ev_win is not None and getattr(ev_win, "id", None) == getattr(win, "id", None):
            self._xembed_mapped = False

    def _on_map_notify(self: Any, event: Any) -> None:
        if _icon_is_destroyed(self):
            return
        win = getattr(self, "_window", None)
        ev_win = getattr(event, "window", None)
        if win is None or ev_win is None or getattr(ev_win, "id", None) != getattr(win, "id", None):
            return

        if getattr(self, "_xembed_withdrawn", False) or getattr(self, "_systray_manager", None) is None:
            # Anomalia: una ventana retirada volvio a mapearse (p. ej. Mutter).
            now = time.monotonic()
            last_log = getattr(self, "_xembed_last_remap_log", 0.0)
            if now - last_log >= _REWITHDRAW_LOG_INTERVAL:
                self._xembed_last_remap_log = now
                log.warning(
                    "tray xorg: MapNotify inesperado sobre ventana retirada; re-retirando (ICCCM)"
                )
            self._withdraw_icccm(reason="MapNotify anomalo tras retirada")
            return
        self._xembed_mapped = True

    def _on_expose(self: Any, event: Any) -> None:
        if not _icon_is_drawable(self):
            return
        win = getattr(self, "_window", None)
        ev_win = getattr(event, "window", None)
        if win is None or ev_win is None or getattr(ev_win, "id", None) != getattr(win, "id", None):
            return
        self._draw()

    def _draw(self: Any) -> None:
        if not _icon_is_drawable(self):
            return
        if orig_draw is None:
            return
        try:
            orig_draw(self)
        except _xlib_errors() as exc:
            log.debug("xembed: _draw abortado por recurso X11 invalido: %s", exc)
            err_name = type(exc).__name__
            if err_name in ("BadWindow", "BadDrawable", "ConnectionClosedError"):
                self._xembed_destroyed = True
                self._xembed_withdrawn = True
                self._systray_manager = None
                _notify_lifecycle(self, "destroyed", f"_draw:{err_name}")

    def _update_title(self: Any) -> None:
        if not _icon_is_drawable(self):
            return
        win = getattr(self, "_window", None)
        if win is not None and hasattr(win, "set_wm_name"):
            try:
                win.set_wm_name(_x11_safe_title(getattr(self, "title", "")))
                return
            except _xlib_errors() as exc:
                log.debug("xembed: _update_title ignorado: %s", exc)
                return
        if orig_update_title is None:
            return
        try:
            orig_update_title(self)
        except _xlib_errors() as exc:
            log.debug("xembed: _update_title ignorado: %s", exc)

    def _update_icon(self: Any) -> None:
        if _icon_is_destroyed(self):
            return
        if getattr(self, "_systray_manager", None) is None:
            mgr = self._get_systray_manager()
            if mgr is None:
                return
            # La bandeja volvio: rehabilitar _XEMBED_MAPPED antes de re-dockear.
            self._xembed_withdrawn = False
            _set_xembed_mapped(
                getattr(self, "_window", None),
                getattr(self, "_xembed_info", None),
                True,
            )
            _notify_lifecycle(self, "recovered", "bandeja Xorg detectada")
        if orig_update is None:
            return
        try:
            orig_update(self)
        except _xlib_errors() as exc:
            log.debug("xembed: _update_icon ignorado: %s", exc)

    def _dock_window(self: Any) -> None:
        if _icon_is_destroyed(self):
            return
        _set_xembed_mapped(
            getattr(self, "_window", None),
            getattr(self, "_xembed_info", None),
            True,
        )
        self._xembed_withdrawn = False
        if orig_dock is not None:
            try:
                orig_dock(self)
            except _xlib_errors() as exc:
                log.debug("xembed: _dock_window fallo: %s", exc)
                self._systray_manager = None

    def _stop(self: Any) -> None:
        if getattr(self, "_xembed_stopping", False) and getattr(self, "_xembed_destroyed", False):
            return
        self._xembed_stopping = True
        self._xembed_withdrawn = True
        self._systray_manager = None
        win = getattr(self, "_window", None)
        disp = getattr(self, "_display", None)
        if win is not None and disp is not None:
            icccm_withdraw_window(disp, win, getattr(self, "_xembed_info", None))
            try:
                win.destroy()
            except _xlib_errors() as exc:
                log.debug("xembed: error en window.destroy(): %s", exc)
            try:
                disp.flush()
            except _xlib_errors():
                pass
        self._xembed_destroyed = True
        _notify_lifecycle(self, "stopped", "_stop")

    if orig_destroy_handler is not None or orig_update is not None:
        cls._on_destroy_notify = _on_destroy_notify
        cls._update_icon = _update_icon
        cls._on_reparent_notify = _on_reparent_notify
        cls._on_map_notify = _on_map_notify
        cls._on_unmap_notify = _on_unmap_notify
        cls._on_expose = _on_expose
        if orig_draw is not None:
            cls._draw = _draw
        if orig_update_title is not None:
            cls._update_title = _update_title
        if orig_stop is not None:
            cls._stop = _stop
        if orig_dock is not None:
            cls._dock_window = _dock_window

    if orig_init is not None and orig_mainloop is not None and orig_rewrite is not None:
        def _safe_rewrite(self: Any, *args: Any) -> None:
            import functools
            import types

            orig_rewrite(self, *args)

            # Envolver cada metodo reescrito para evitar bloqueos eternos en
            # _queue.get() si el mainloop ya salio o la ventana fue destruida.
            for original in args:
                name = original.__name__
                dispatched = getattr(self, name)

                @functools.wraps(original)
                def _guarded(
                    self_obj: Any,
                    _orig: Any = original,
                    _disp: Any = dispatched,
                    _name: str = name,
                ) -> None:
                    if _name != "_stop" and _icon_is_destroyed(self_obj):
                        return
                    if not getattr(self_obj, "_xembed_loop_alive", True):
                        if _name == "_stop":
                            _stop(self_obj)
                        return
                    thread = getattr(self_obj, "_thread", None)
                    if thread is None or threading.current_thread().ident == thread.ident:
                        _orig()
                        return
                    try:
                        _disp()
                    except _xlib_errors() as exc:
                        log.debug("xembed: llamada %s omitida (%s)", _name, exc)

                setattr(self, name, types.MethodType(_guarded, self))

        def _safe_init(self: Any, *args: Any, **kwargs: Any) -> None:
            self._xembed_withdrawn = False
            self._xembed_mapped = False
            self._xembed_stopping = False
            self._xembed_destroyed = False
            self._xembed_loop_alive = True
            self._xembed_last_remap_log = 0.0
            self._xembed_lifecycle = None
            self._xembed_on_state_event = None
            # Sanitizar titulo antes de _create_window() -> set_wm_name (latin-1)
            args_list = list(args)
            if len(args_list) >= 3 and isinstance(args_list[2], str):
                args_list[2] = _x11_safe_title(args_list[2])
            if isinstance(kwargs.get("title"), str):
                kwargs["title"] = _x11_safe_title(kwargs["title"])
            orig_init(self, *args_list, **kwargs)
            handlers = getattr(self, "_message_handlers", None)
            if isinstance(handlers, dict):
                handlers[Xlib.X.Expose] = self._on_expose
                handlers[Xlib.X.ConfigureNotify] = self._on_expose
                handlers[Xlib.X.DestroyNotify] = self._on_destroy_notify
                handlers[Xlib.X.MapNotify] = self._on_map_notify
                handlers[Xlib.X.ReparentNotify] = self._on_reparent_notify
                handlers[Xlib.X.UnmapNotify] = self._on_unmap_notify

        def _safe_del(self: Any) -> None:
            try:
                if getattr(self, "_running", False) and not getattr(self, "_xembed_destroyed", False):
                    self._stop()
            except Exception:
                pass
            disp = getattr(self, "_display", None)
            if disp is not None:
                try:
                    disp.close()
                except Exception:
                    pass

        def _safe_mainloop(self: Any) -> None:
            self._xembed_loop_alive = True
            try:
                orig_mainloop(self)
            finally:
                self._xembed_loop_alive = False
                self._xembed_destroyed = True
                # Desbloquear cualquier hilo esperando en _queue.get()
                q = getattr(self, "_queue", None)
                if q is not None:
                    try:
                        q.put_nowait(True)
                    except Exception:
                        pass

        cls._rewrite_implementation = _safe_rewrite
        cls.__init__ = _safe_init
        cls.__del__ = _safe_del
        cls._mainloop = _safe_mainloop

    cls._club_xembed_hardened = True
    return True


def _build_pystray_menu(menu_entries: Sequence[MenuEntry]) -> Any:
    from pystray import Menu, MenuItem

    items = []
    for entry in menu_entries:
        if entry.separator:
            items.append(Menu.SEPARATOR)
            continue

        def _make_cb(cb: Optional[Callable[[], None]]) -> Callable[..., None]:
            def _invoke(_icon: Any = None, _item: Any = None) -> None:
                if cb is not None:
                    cb()

            return _invoke

        items.append(
            MenuItem(
                entry.label,
                _make_cb(entry.callback),
                default=entry.default,
                enabled=entry.enabled,
            )
        )
    return Menu(*items)


class XEmbedBackend(TrayBackend):
    """Backend XEmbed endurecido sobre `pystray._xorg` con FSM explicita."""

    name = "xembed"
    supports_menu = False

    def __init__(
        self,
        *,
        app_id: str = "club-autotalplay",
        icon_factory: Optional[Callable[..., Any]] = None,
        image_loader: Optional[Callable[[str], Any]] = None,
    ) -> None:
        super().__init__()
        self._app_id = app_id
        self._icon_factory = icon_factory
        self._image_loader = image_loader
        self._icon: Any = None
        self._loop_started = False

    @property
    def raw_icon(self) -> Any:
        return self._icon

    def start(self, initial: TraySnapshot, menu: Sequence[MenuEntry]) -> None:
        with self._state_lock:
            if self.state is not TrayState.UNINITIALIZED:
                raise TrayBackendError(
                    f"XEmbedBackend ya iniciado (estado={self.state.value})"
                )
            self._lifecycle.transition(TrayState.STARTING, reason="start")
            self._latest_snapshot = initial
            self._menu = tuple(menu)

        try:
            patched = patch_pystray_xorg()
            if patched:
                log.info("tray xorg: blindaje ICCCM/callbacks/sin-grab activo")
            image = self._load_image(initial.icon_path)
            if self._icon_factory is not None:
                self._icon = self._icon_factory(
                    self._app_id, image, initial.title, menu
                )
            else:
                import pystray._xorg as xorg

                pystray_menu = _build_pystray_menu(menu)
                self._icon = xorg.Icon(
                    self._app_id, image, initial.title, pystray_menu
                )

            self._icon._xembed_lifecycle = self._lifecycle
            self._icon._xembed_on_state_event = self._on_icon_state_event

            # Si no hay bandeja al arrancar (p. ej. sesion bloqueada), quedar
            # retirado en SUSPENDED sin intentar mapear en root.
            if hasattr(self._icon, "_get_systray_manager"):
                mgr = self._icon._get_systray_manager()
                if mgr is None:
                    if hasattr(self._icon, "_withdraw_icccm"):
                        self._icon._withdraw_icccm(reason="sin bandeja al iniciar")
                    self._lifecycle.transition(
                        TrayState.SUSPENDED, reason="sin bandeja Xorg al iniciar"
                    )
                    return

            self._lifecycle.transition(TrayState.ACTIVE, reason="xembed iniciado")
        except Exception as exc:
            self._lifecycle.mark_failed(reason=f"fallo iniciando XEmbed: {exc}")
            self._cleanup_icon()
            raise TrayBackendError(f"no pude iniciar XEmbedBackend: {exc}") from exc

    def run_loop(self) -> None:
        if self._lifecycle.is_terminal:
            return
        icon = self._icon
        if icon is None:
            raise TrayBackendError("XEmbedBackend.run_loop llamado sin start()")
        self._loop_started = True
        try:
            icon.run()
        except Exception as exc:
            if not self._lifecycle.is_terminal:
                self._lifecycle.mark_failed(reason=f"error en loop XEmbed: {exc}")
                raise
        finally:
            self._cleanup_icon()
            if not self._lifecycle.is_terminal and self.state is not TrayState.FAILED:
                self._lifecycle.mark_stopped(reason="loop XEmbed finalizado")

    def update(self, snapshot: TraySnapshot) -> bool:
        with self._state_lock:
            self._latest_snapshot = snapshot
            icon = self._icon
            if icon is None or not self._lifecycle.allows_updates:
                return False
            if getattr(icon, "_xembed_withdrawn", False) or getattr(icon, "_xembed_destroyed", False):
                return False
            if getattr(icon, "_systray_manager", True) is None:
                return False
        try:
            icon.icon = self._load_image(snapshot.icon_path)
            icon.title = snapshot.title
            return True
        except Exception as exc:
            log.debug("xembed: error actualizando icono: %s", exc)
            return False

    def suspend(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal or self.state is TrayState.SUSPENDED:
                return
            if self.state in (TrayState.ACTIVE, TrayState.STARTING, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "suspend")
            icon = self._icon
            if icon is not None:
                icon._systray_manager = None
                if hasattr(icon, "_withdraw_icccm"):
                    icon._withdraw_icccm(reason=reason or "suspend")
            self._lifecycle.transition(TrayState.SUSPENDED, reason=reason or "suspend")

    def recover(self, reason: str = "") -> bool:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return False
            icon = self._icon
            if icon is None or getattr(icon, "_xembed_destroyed", False):
                return False
            if self.state is TrayState.ACTIVE and getattr(icon, "_systray_manager", None) is not None:
                return True
            if hasattr(icon, "_get_systray_manager") and icon._get_systray_manager() is None:
                return False
            self._lifecycle.transition(TrayState.RECOVERING, reason=reason or "recover")
            snap = self._latest_snapshot

        try:
            icon._xembed_withdrawn = False
            if snap is not None:
                icon.icon = self._load_image(snap.icon_path)
                icon.title = snap.title
            if getattr(icon, "_systray_manager", None) is None and hasattr(
                icon, "_update_icon"
            ):
                icon._update_icon()
            if getattr(icon, "_systray_manager", None) is not None or not hasattr(icon, "_get_systray_manager"):
                self._lifecycle.transition(TrayState.ACTIVE, reason=reason or "xembed recuperado")
                return True
            self._lifecycle.transition(TrayState.SUSPENDED, reason="bandeja desaparecio durante recover")
            return False
        except Exception as exc:
            log.debug("xembed: fallo recuperacion: %s", exc)
            self._lifecycle.transition(TrayState.SUSPENDED, reason=f"recover fallo: {exc}")
            return False

    def stop(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return
            if self.state in (TrayState.ACTIVE, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "stop")
            self._lifecycle.mark_stopped(reason=reason or "stop")
            icon = self._icon
        self._stop_icon_safely(icon)

    def _on_icon_state_event(self, action: str, reason: str) -> None:
        if self._lifecycle.is_terminal:
            return
        if action == "withdrawn":
            if self.state in (TrayState.ACTIVE, TrayState.STARTING, TrayState.RECOVERING):
                self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason)
            self._lifecycle.transition(TrayState.SUSPENDED, reason=reason)
        elif action == "recovered":
            if self.state in (TrayState.SUSPENDED, TrayState.FAILED):
                self._lifecycle.transition(TrayState.RECOVERING, reason=reason)
            self._lifecycle.transition(TrayState.ACTIVE, reason=reason)
        elif action == "destroyed":
            if not self._lifecycle.is_terminal:
                self._lifecycle.mark_failed(reason=reason)
        elif action == "stopped":
            self._lifecycle.mark_stopped(reason=reason)

    def _load_image(self, icon_path: str) -> Any:
        if self._image_loader is not None:
            return self._image_loader(icon_path)
        from PIL import Image

        return Image.open(icon_path)

    def _stop_icon_safely(self, icon: Any) -> None:
        if icon is None:
            return
        try:
            icon._xembed_stopping = True
            icon._xembed_withdrawn = True
            if hasattr(icon, "stop"):
                icon.stop()
            elif hasattr(icon, "_stop"):
                icon._stop()
        except Exception as exc:
            log.debug("xembed: error deteniendo icono: %s", exc)
        finally:
            self._cleanup_icon()

    def _cleanup_icon(self) -> None:
        with self._state_lock:
            icon = self._icon
            self._icon = None
        if icon is not None:
            try:
                icon._xembed_stopping = True
                icon._xembed_destroyed = True
                icon._xembed_on_state_event = None
            except Exception:
                pass


class PlatformTrayBackend(TrayBackend):
    """Backend delegando a `pystray.Icon` nativo en plataformas no Linux (Windows/macOS)."""

    name = "platform"
    supports_menu = True

    def __init__(self, *, app_id: str = "club-autotalplay") -> None:
        super().__init__()
        self._app_id = app_id
        self._icon: Any = None

    def start(self, initial: TraySnapshot, menu: Sequence[MenuEntry]) -> None:
        with self._state_lock:
            if self.state is not TrayState.UNINITIALIZED:
                raise TrayBackendError(
                    f"PlatformTrayBackend ya iniciado (estado={self.state.value})"
                )
            self._lifecycle.transition(TrayState.STARTING, reason="start")
            self._latest_snapshot = initial
            self._menu = tuple(menu)

        try:
            import pystray
            from PIL import Image

            image = Image.open(initial.icon_path)
            self._icon = pystray.Icon(
                self._app_id,
                image,
                initial.title,
                _build_pystray_menu(menu),
            )
            self._lifecycle.transition(
                TrayState.ACTIVE, reason=f"pystray nativo ({sys.platform})"
            )
        except Exception as exc:
            self._lifecycle.mark_failed(reason=f"fallo iniciando backend plataforma: {exc}")
            self._icon = None
            raise TrayBackendError(str(exc)) from exc

    def run_loop(self) -> None:
        if self._lifecycle.is_terminal:
            return
        if self._icon is None:
            raise TrayBackendError("PlatformTrayBackend.run_loop llamado sin start()")
        try:
            self._icon.run()
        finally:
            self._icon = None
            if not self._lifecycle.is_terminal and self.state is not TrayState.FAILED:
                self._lifecycle.mark_stopped(reason="loop plataforma terminado")

    def update(self, snapshot: TraySnapshot) -> bool:
        with self._state_lock:
            self._latest_snapshot = snapshot
            icon = self._icon
            if icon is None or not self._lifecycle.allows_updates:
                return False
        try:
            from PIL import Image

            icon.icon = Image.open(snapshot.icon_path)
            icon.title = snapshot.title
            return True
        except Exception as exc:
            log.debug("platform-tray: error actualizando: %s", exc)
            return False

    def suspend(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal or self.state is TrayState.SUSPENDED:
                return
            self._lifecycle.transition(TrayState.WITHDRAWING, reason=reason or "suspend")
            self._lifecycle.transition(TrayState.SUSPENDED, reason=reason or "suspend")

    def recover(self, reason: str = "") -> bool:
        with self._state_lock:
            if self._lifecycle.is_terminal or self._icon is None:
                return False
            self._lifecycle.transition(TrayState.RECOVERING, reason=reason or "recover")
            self._lifecycle.transition(TrayState.ACTIVE, reason=reason or "recover")
            return True

    def stop(self, reason: str = "") -> None:
        with self._state_lock:
            if self._lifecycle.is_terminal:
                return
            self._lifecycle.mark_stopped(reason=reason or "stop")
            icon = self._icon
            self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
