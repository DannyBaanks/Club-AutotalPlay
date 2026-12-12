"""Validación del perfil temporal sin modificar la conexión del equipo."""
from types import SimpleNamespace

import pytest

from club_autotalplay import core, nm_channel as nm
from club_autotalplay.tray_dbus import (
    DBusMessage, MSG_METHOD_CALL, Variant, marshal_message, unmarshal_message,
)

MAC = "48:4C:29:11:22:36"


def settings():
    return {
        "connection": {"id": Variant("s", core.SSID), "uuid": Variant("s", "original"),
                       "type": Variant("s", nm.WIFI)},
        nm.WIFI: {"ssid": Variant("ay", core.SSID.encode())},
        "ipv4": {"ignore-auto-dns": Variant("b", True)},
    }


@pytest.mark.parametrize("channel,band", [(6, "bg"), (36, "a")])
def test_perfil_acotado_sin_modificar_original(channel, band):
    original = settings()
    profile = nm.locked_profile(original, core.SSID, "wlo1", channel, MAC)
    assert original == settings()
    assert profile["connection"]["uuid"].value != "original"
    assert not profile["connection"]["autoconnect"].value
    assert profile["ipv4"] == original["ipv4"]
    wifi = profile[nm.WIFI]
    assert wifi["band"].value == band
    assert wifi["channel"].value == channel
    assert wifi["bssid"] == Variant("ay", bytes.fromhex(MAC.replace(":", "")))


@pytest.mark.parametrize("section,key,value", [
    ("connection", "interface-name", "wlan4"),
    (nm.WIFI, "ssid", b"otra"),
    (nm.WIFI, "band", "a"),
    (nm.WIFI, "bssid", bytes(6)),
    ("802-11-wireless-security", "key-mgmt", "wpa-psk"),
])
def test_no_sobrescribe_restricciones(section, key, value):
    original = settings()
    original.setdefault(section, {})[key] = Variant("s", value)
    with pytest.raises(ValueError):
        nm.locked_profile(original, core.SSID, "wlo1", 6, MAC)


@pytest.mark.parametrize("safe,state,ok", [(False, 2, False), (True, 4, False), (True, 2, True)])
def test_activacion_volatil_espera_a_su_propia_conexion(monkeypatch, safe, state, ok):
    calls = []
    states = iter([1, state])

    def call(**kwargs):
        method = kwargs["member"]
        calls.append(method)
        if method == "Get":
            assert kwargs["path"] == "/new"
            return SimpleNamespace(body=(Variant("u", next(states)),))
        if method == "AddAndActivateConnection2":
            msg = DBusMessage(msg_type=MSG_METHOD_CALL, serial=1, **kwargs)
            body = unmarshal_message(marshal_message(msg)).body
            assert body[1:] == ("/device", "/", {"persist": Variant("s", "volatile")})
            assert body[0][nm.WIFI]["channel"].value == 6
            return SimpleNamespace(body=("/temporary", "/new", {}))
        return SimpleNamespace(body=({
            "GetDeviceByIpIface": "/device", "GetConnectionByUuid": "/original",
            "GetSettings": settings(),
        }[method],))

    bus = SimpleNamespace(connect=lambda: None, close=lambda: calls.append("close"), call=call)
    monkeypatch.setattr(nm, "DBusConnection", lambda *a, **kw: bus)
    monkeypatch.setattr(nm.time, "sleep", lambda _: None)
    assert nm.activate("original", core.SSID, "wlo1", "6", MAC, lambda: safe, 5) is ok
    assert calls[-1] == "close"
    assert calls.count("AddAndActivateConnection2") == int(safe)
    assert calls.count("Get") == (2 if safe else 0)
