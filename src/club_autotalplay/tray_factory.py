"""Fabrica determinista de backends de bandeja (`TrayBackendFactory`).

Selecciona un unico backend por instancia priorizando StatusNotifierItem /
AppIndicator en GNOME (y cualquier escritorio con StatusNotifierWatcher) y
conservando XEmbed endurecido como alternativa en escritorios X11 sin SNI.
"""
from __future__ import annotations

import dataclasses
import importlib.util
import logging
import os
import sys
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Type

from .tray_appindicator import AppIndicatorBackend, probe_gi_appindicator
from .tray_dbus import (
    probe_status_notifier_watcher,
    query_gnome_screensaver_active,
    resolve_session_bus_address,
)
from .tray_lifecycle import TrayBackend, TrayBackendUnavailableError
from .tray_sni import StatusNotifierBackend
from .tray_xembed import PlatformTrayBackend, XEmbedBackend

log = logging.getLogger("club_autotalplay.tray.factory")

BACKEND_ENV = "CLUB_TRAY_BACKEND"

_GNOME_APPINDICATOR_PATHS = (
    "/usr/share/gnome-shell/extensions/ubuntu-appindicators@ubuntu.com",
    "/usr/share/gnome-shell/extensions/appindicatorsupport@rgcjonas.gmail.com",
)


@dataclasses.dataclass(frozen=True)
class BackendCapabilities:
    """Diagnostico observable del entorno grafico y de bandeja."""

    platform: str
    desktop: str
    session_type: str
    is_gnome: bool
    dbus_session_address: Optional[str]
    dbus_reachable: bool
    sni_watcher_available: bool
    sni_host_registered: bool
    sni_detail: str
    screensaver_active: Optional[bool]
    gnome_appindicator_extension_installed: bool
    gi_available: bool
    gi_namespace: Optional[str]
    gi_reason: str
    x11_available: bool
    x11_reason: str


@dataclasses.dataclass(frozen=True)
class BackendSelection:
    """Resultado determinista de seleccion de backend."""

    backend_cls: Type[TrayBackend]
    backend_name: str
    reason: str
    warnings: Tuple[str, ...]
    capabilities: BackendCapabilities


def _is_gnome_desktop(env: Mapping[str, str]) -> Tuple[str, bool]:
    parts = [
        env.get("XDG_CURRENT_DESKTOP", ""),
        env.get("DESKTOP_SESSION", ""),
        env.get("GDMSESSION", ""),
    ]
    desktop = ":".join(p for p in parts if p)
    lower = desktop.lower()
    is_gnome = any(tok in lower for tok in ("gnome", "ubuntu", "budgie"))
    return (desktop, is_gnome)


def _gnome_appindicator_extension_present(home: Optional[str] = None) -> bool:
    candidates = list(_GNOME_APPINDICATOR_PATHS)
    base_home = home or os.path.expanduser("~")
    candidates.extend(
        (
            os.path.join(
                base_home,
                ".local/share/gnome-shell/extensions/appindicatorsupport@rgcjonas.gmail.com",
            ),
            os.path.join(
                base_home,
                ".local/share/gnome-shell/extensions/ubuntu-appindicators@ubuntu.com",
            ),
        )
    )
    return any(os.path.isdir(p) for p in candidates)


def _probe_x11(env: Mapping[str, str]) -> Tuple[bool, str]:
    display = env.get("DISPLAY")
    if not display:
        return (False, "variable DISPLAY no definida")
    if importlib.util.find_spec("Xlib") is None:
        return (False, "python-xlib no instalado")
    if importlib.util.find_spec("pystray") is None:
        return (False, "pystray no instalado")
    return (True, f"X11 disponible (DISPLAY={display})")


def probe_environment(
    env: Optional[Mapping[str, str]] = None,
    *,
    platform: Optional[str] = None,
) -> BackendCapabilities:
    """Inspecciona capacidades reales del entorno sin efectos secundarios."""
    mapping = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    desktop, is_gnome = _is_gnome_desktop(mapping)
    session_type = mapping.get("XDG_SESSION_TYPE", "").lower()

    if not plat.startswith("linux"):
        return BackendCapabilities(
            platform=plat,
            desktop=desktop,
            session_type=session_type,
            is_gnome=False,
            dbus_session_address=None,
            dbus_reachable=False,
            sni_watcher_available=False,
            sni_host_registered=False,
            sni_detail="no aplica fuera de Linux",
            screensaver_active=None,
            gnome_appindicator_extension_installed=False,
            gi_available=False,
            gi_namespace=None,
            gi_reason="no aplica fuera de Linux",
            x11_available=False,
            x11_reason="no aplica fuera de Linux",
        )

    dbus_addr = resolve_session_bus_address(dict(mapping))
    dbus_ok, watcher_ok, host_ok, sni_detail = probe_status_notifier_watcher(
        address=dbus_addr, timeout=1.0
    )
    ss_active = (
        query_gnome_screensaver_active(address=dbus_addr, timeout=0.6)
        if dbus_ok and is_gnome
        else None
    )
    ext_present = _gnome_appindicator_extension_present(mapping.get("HOME"))
    gi_probe = probe_gi_appindicator()
    x11_ok, x11_reason = _probe_x11(mapping)

    return BackendCapabilities(
        platform=plat,
        desktop=desktop,
        session_type=session_type,
        is_gnome=is_gnome,
        dbus_session_address=dbus_addr,
        dbus_reachable=dbus_ok,
        sni_watcher_available=watcher_ok,
        sni_host_registered=host_ok,
        sni_detail=sni_detail,
        screensaver_active=ss_active,
        gnome_appindicator_extension_installed=ext_present,
        gi_available=gi_probe.available,
        gi_namespace=gi_probe.namespace,
        gi_reason=gi_probe.reason,
        x11_available=x11_ok,
        x11_reason=x11_reason,
    )


class TrayBackendFactory:
    """Fabrica determinista para seleccionar e instanciar un unico backend."""

    @classmethod
    def select(
        cls,
        *,
        preferred: Optional[str] = None,
        capabilities: Optional[BackendCapabilities] = None,
        env: Optional[Mapping[str, str]] = None,
        allow_xembed_fallback_on_gnome: bool = True,
    ) -> BackendSelection:
        mapping = os.environ if env is None else env
        caps = capabilities if capabilities is not None else probe_environment(mapping)
        pref = (preferred or mapping.get(BACKEND_ENV) or "auto").strip().lower()
        warnings: list[str] = []

        # 1. Plataformas no Linux (Windows / macOS)
        if not caps.platform.startswith("linux"):
            return BackendSelection(
                backend_cls=PlatformTrayBackend,
                backend_name=PlatformTrayBackend.name,
                reason=f"plataforma nativa {caps.platform}",
                warnings=(),
                capabilities=caps,
            )

        # 2. Override explicito por configuracion / env
        if pref in ("sni", "sni-dbus", "statusnotifier"):
            if not caps.dbus_reachable:
                raise TrayBackendUnavailableError(
                    f"backend '{pref}' solicitado pero D-Bus de sesion no responde: {caps.sni_detail}"
                )
            return BackendSelection(
                backend_cls=StatusNotifierBackend,
                backend_name=StatusNotifierBackend.name,
                reason=f"seleccionado explicitamente ({pref})",
                warnings=(),
                capabilities=caps,
            )

        if pref in ("appindicator", "appindicator-gi", "gi"):
            if not caps.gi_available:
                raise TrayBackendUnavailableError(
                    f"backend '{pref}' solicitado pero GI no esta disponible: {caps.gi_reason}"
                )
            return BackendSelection(
                backend_cls=AppIndicatorBackend,
                backend_name=AppIndicatorBackend.name,
                reason=f"seleccionado explicitamente ({caps.gi_namespace})",
                warnings=(),
                capabilities=caps,
            )

        if pref in ("xembed", "xorg"):
            if not caps.x11_available:
                raise TrayBackendUnavailableError(
                    f"backend '{pref}' solicitado pero X11 no esta disponible: {caps.x11_reason}"
                )
            if caps.is_gnome:
                warnings.append(
                    "XEmbed forzado manualmente en GNOME; se recomienda SNI/AppIndicator."
                )
            return BackendSelection(
                backend_cls=XEmbedBackend,
                backend_name=XEmbedBackend.name,
                reason="seleccionado explicitamente (xembed)",
                warnings=tuple(warnings),
                capabilities=caps,
            )

        if pref != "auto":
            raise TrayBackendUnavailableError(
                f"backend desconocido en {BACKEND_ENV}={pref!r} "
                "(valores validos: auto, sni, appindicator, xembed)"
            )

        # 3. Seleccion determinista automatica en Linux
        if caps.is_gnome:
            # En GNOME, priorizar StatusNotifierItem nativo (funciona en AppImage,
            # .venv y Python del sistema sin X11 y sin requerir PyGObject).
            # Tambien se elige si la sesion esta bloqueada ahora mismo o la
            # extension ubuntu-appindicators esta instalada (escenario arranque
            # con sesion bloqueada: espera NameOwnerChanged en SUSPENDED).
            if caps.dbus_reachable and (
                caps.sni_watcher_available
                or caps.screensaver_active is True
                or caps.gnome_appindicator_extension_installed
                or caps.session_type == "wayland"
            ):
                if not caps.sni_watcher_available:
                    warnings.append(
                        "StatusNotifierWatcher no tiene propietario ahora "
                        "(p. ej. sesion bloqueada o extension cargando); "
                        "SNI esperara reactivacion sin abrir ventanas XEmbed."
                    )
                if not caps.gi_available:
                    log.info(
                        "tray factory: GI no disponible (%s); usando SNI D-Bus nativo",
                        caps.gi_reason,
                    )
                return BackendSelection(
                    backend_cls=StatusNotifierBackend,
                    backend_name=StatusNotifierBackend.name,
                    reason=(
                        "GNOME detectado; SNI D-Bus nativo prioritario "
                        f"({caps.sni_detail})"
                    ),
                    warnings=tuple(warnings),
                    capabilities=caps,
                )

            if caps.gi_available:
                warnings.append(
                    f"SNI D-Bus directo no disponible ({caps.sni_detail}); "
                    f"usando GI {caps.gi_namespace}."
                )
                return BackendSelection(
                    backend_cls=AppIndicatorBackend,
                    backend_name=AppIndicatorBackend.name,
                    reason=f"GNOME detectado; GI {caps.gi_namespace}",
                    warnings=tuple(warnings),
                    capabilities=caps,
                )

            # Ni SNI ni GI disponibles en GNOME: reportar explicitamente.
            warnings.append(
                f"GNOME sin SNI/AppIndicator operativo (D-Bus: {caps.sni_detail}; "
                f"GI: {caps.gi_reason})."
            )
            if allow_xembed_fallback_on_gnome and caps.x11_available:
                warnings.append(
                    "Usando XEmbed endurecido como alternativa explicita en GNOME."
                )
                return BackendSelection(
                    backend_cls=XEmbedBackend,
                    backend_name=XEmbedBackend.name,
                    reason="fallback explicito a XEmbed endurecido (SNI/GI no disponibles)",
                    warnings=tuple(warnings),
                    capabilities=caps,
                )
            raise TrayBackendUnavailableError(
                "No hay backend de bandeja disponible en GNOME: "
                + " ".join(warnings)
            )

        # Escritorios Linux no-GNOME (KDE, XFCE, Sway, i3, LXQt, etc.)
        if caps.dbus_reachable and caps.sni_watcher_available:
            return BackendSelection(
                backend_cls=StatusNotifierBackend,
                backend_name=StatusNotifierBackend.name,
                reason=f"StatusNotifierWatcher disponible en {caps.desktop or 'Linux'}",
                warnings=(),
                capabilities=caps,
            )

        if caps.gi_available and caps.sni_watcher_available:
            return BackendSelection(
                backend_cls=AppIndicatorBackend,
                backend_name=AppIndicatorBackend.name,
                reason=f"GI {caps.gi_namespace} con StatusNotifierWatcher",
                warnings=(),
                capabilities=caps,
            )

        if caps.x11_available:
            return BackendSelection(
                backend_cls=XEmbedBackend,
                backend_name=XEmbedBackend.name,
                reason=(
                    f"escritorio sin SNI ({caps.sni_detail}); "
                    "usando XEmbed endurecido"
                ),
                warnings=(),
                capabilities=caps,
            )

        raise TrayBackendUnavailableError(
            f"Sin backend compatible en Linux (D-Bus: {caps.sni_detail}; "
            f"GI: {caps.gi_reason}; X11: {caps.x11_reason})"
        )

    @classmethod
    def create(
        cls,
        *,
        preferred: Optional[str] = None,
        capabilities: Optional[BackendCapabilities] = None,
        env: Optional[Mapping[str, str]] = None,
        allow_xembed_fallback_on_gnome: bool = True,
        **backend_kwargs: Any,
    ) -> Tuple[TrayBackend, BackendSelection]:
        selection = cls.select(
            preferred=preferred,
            capabilities=capabilities,
            env=env,
            allow_xembed_fallback_on_gnome=allow_xembed_fallback_on_gnome,
        )
        for warn in selection.warnings:
            log.warning("tray factory: %s", warn)
        log.info(
            "tray factory: backend=%s (%s)",
            selection.backend_name,
            selection.reason,
        )
        backend = selection.backend_cls(**backend_kwargs)
        return backend, selection
