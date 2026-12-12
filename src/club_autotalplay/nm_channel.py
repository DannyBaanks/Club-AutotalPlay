"""Recuperación de Club con AP+STA en una sola frecuencia (Linux)."""
from __future__ import annotations

import time
import uuid

from .tray_dbus import DBusConnection, DBusError, Variant, resolve_system_bus_address

NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
WIFI = "802-11-wireless"


def locked_profile(settings, ssid, dev, channel, bssid):
    """Copia en memoria del perfil abierto. Conserva DNS, MAC y permisos."""
    original = settings["connection"]
    wireless = settings[WIFI]
    if (original["type"].value != WIFI or wireless["ssid"].value != ssid.encode()
            or "802-11-wireless-security" in settings or "802-1x" in settings):
        raise ValueError("perfil diferente de la red abierta esperada")
    if not 1 <= channel <= 177:
        raise ValueError("canal invalido")
    radio = {
        "band": Variant("s", "bg" if channel <= 14 else "a"),
        "channel": Variant("u", channel),
        "bssid": Variant("ay", bytes.fromhex(bssid.replace(":", ""))),
    }
    for key, value in radio.items():
        if wireless.get(key, value) != value:
            raise ValueError("conflicto con restricciones del perfil")
    if original.get("interface-name", Variant("s", dev)).value != dev:
        raise ValueError("interfaz diferente a la del perfil")
    connection = dict(original)
    connection.pop("timestamp", None)
    connection.update({
        "id": Variant("s", f"{ssid} (WiFiHost {channel})"),
        "uuid": Variant("s", str(uuid.uuid4())),
        "interface-name": Variant("s", dev),
        "autoconnect": Variant("b", False),
    })
    wifi = {**wireless, **radio}
    wifi.pop("seen-bssids", None)
    return {**settings, "connection": connection, WIFI: wifi}


def prepare(bus, profile_uuid, ssid, dev, channel, bssid):
    """Solo lectura, incluso si la preparación falla."""
    device, = bus.call(destination=NM, path=ROOT, interface=NM,
                       member="GetDeviceByIpIface", signature="s", body=(dev,)).body
    path, = bus.call(destination=NM, path=ROOT + "/Settings", interface=NM + ".Settings",
                     member="GetConnectionByUuid", signature="s", body=(profile_uuid,)).body
    settings, = bus.call(destination=NM, path=path, interface=NM + ".Settings.Connection",
                         member="GetSettings").body
    profile = locked_profile(settings, ssid, dev, int(channel), bssid)
    return profile, device, "/", {"persist": Variant("s", "volatile")}


def activate(profile_uuid, ssid, dev, channel, bssid, still_safe, timeout):
    """NM retira el perfil al desconectarse. Nunca modifica el perfil guardado."""
    bus = DBusConnection(resolve_system_bus_address(), timeout=4)
    try:
        bus.connect()
        body = prepare(bus, profile_uuid, ssid, dev, channel, bssid)
        if not still_safe():
            return False
        # 'nmcli con up ... ap ...' permite que el supplicant elija otra
        # frecuencia. Aquí las restricciones forman parte del perfil activo.
        _, active, _ = bus.call(
            destination=NM, path=ROOT, interface=NM, member="AddAndActivateConnection2",
            signature="a{sa{sv}}ooa{sv}", body=body,
        ).body
        # El acuse D-Bus solo significa que la activación fue aceptada.
        # Esperar a ESTA conexión, no al estado previo de la interfaz.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state, = bus.call(
                destination=NM, path=active, interface="org.freedesktop.DBus.Properties",
                member="Get", signature="ss", body=(NM + ".Connection.Active", "State"),
            ).body
            if state.value == 2:  # ACTIVATED
                return True
            if state.value in (3, 4):  # DEACTIVATING, DEACTIVATED
                return False
            time.sleep(0.5)
        return False
    finally:
        bus.close()
