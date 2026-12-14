"""Tests de regresión del core: ciclo captive/down/grant, guard de radio,
redacción y escalamiento. Sin tocar la red real: probe/grant/nmcli mockeados.

Correr: .venv/bin/python -m pytest tests/ -v
"""
from __future__ import annotations

from subprocess import CompletedProcess, TimeoutExpired

import pytest

from club_autotalplay import core


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

CAPTIVE_LOC = (
    "https://clubwifi.totalplay.com.mx/ClubMovil/inicio.jsp"
    "?wlanuserip=10.149.222.166&wlanacname="
    "&wlanparameter=50-2e-91-a1-f8-e4&accname=NEZA-TEST"
)
PORTAL_PARAMS = {
    "ip": "10.149.222.166",
    "mac": "50-2e-91-a1-f8-e4",
    "nombreAcc": "NEZA-TEST",
    "tipo": "DESKTOP",
}


def _fresh_state(**kw):
    st = {
        "fail_streak": 0,
        "last_grant_attempt": "",
        "last_bounce": "",
        "last_grant_ok": "",
    }
    st.update(kw)
    return st


# ---------------------------------------------------------------------------
# probe / parse
# ---------------------------------------------------------------------------

def test_parse_portal_params_ok():
    p = core.parse_portal_params(CAPTIVE_LOC)
    assert p == PORTAL_PARAMS


def test_parse_portal_params_incompleta():
    assert core.parse_portal_params("https://x/?solo=1") is None
    assert core.parse_portal_params(None) is None


def test_probe_online(monkeypatch):
    class R:
        def getcode(self):
            return 204
        def read(self):
            return b""
        headers = {}

    monkeypatch.setattr(core._opener, "open", lambda req, timeout: R())
    st, loc = core.probe()
    assert st == "online" and loc is None


def test_probe_captive(monkeypatch):
    def fake_open(req, timeout):
        raise core.urllib.error.HTTPError(
            "http://x", 302, "Found", {"Location": CAPTIVE_LOC}, None
        )
    monkeypatch.setattr(core._opener, "open", fake_open)
    st, loc = core.probe()
    assert st == "captive" and loc == CAPTIVE_LOC


def test_probe_down(monkeypatch):
    def fake_open(req, timeout):
        raise core.socket.timeout("timed out")
    monkeypatch.setattr(core._opener, "open", fake_open)
    st, loc = core.probe()
    assert st == "down" and loc is None


# ---------------------------------------------------------------------------
# redacción
# ---------------------------------------------------------------------------

def test_redact_params():
    out = core._redact_params(PORTAL_PARAMS)
    assert out["ip"] == "10.149.222.x"
    assert out["mac"] == "50-2e-91-xx-xx-xx"
    assert out["nombreAcc"] == "<ACC>"  # identificador de zona/AP
    # el original no se toca
    assert PORTAL_PARAMS["ip"] == "10.149.222.166"


def test_redact_location():
    out = core._redact_location(CAPTIVE_LOC)
    assert "10.149.222.x" in out
    assert "50-2e-91-xx-xx-xx" in out
    assert "NEZA-TEST" not in out  # accname tambien se enmascara


def test_redact_mac_solo_tres_octetos():
    assert core._redact_mac("aa:bb:cc:dd:ee:ff") == "aa:bb:cc:xx:xx:xx"


# ---------------------------------------------------------------------------
# ciclo: online
# ---------------------------------------------------------------------------

def test_ciclo_online_reseta_streak(monkeypatch):
    monkeypatch.setattr(core, "probe", lambda: ("online", None))
    state = _fresh_state(fail_streak=3)
    action = core.cycle(state)
    assert action == "online"
    assert state["fail_streak"] == 0


# ---------------------------------------------------------------------------
# ciclo: captive -> grant OK
# ---------------------------------------------------------------------------

def test_ciclo_captive_grant_ok(monkeypatch):
    calls = {"probe": 0}

    def fake_probe():
        calls["probe"] += 1
        # 1ª llamada del ciclo: captive; verify_online ve online
        return ("captive", CAPTIVE_LOC) if calls["probe"] == 1 else ("online", None)

    monkeypatch.setattr(core, "probe", fake_probe)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "grant_session", lambda p: True)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0: True)
    monkeypatch.setattr(core, "maybe_autocapture", lambda tag="captive": None)
    monkeypatch.setattr(core, "save_state", lambda s: None)

    state = _fresh_state()
    action = core.cycle(state)
    assert action == "granted"
    assert state["fail_streak"] == 0
    assert state["last_grant_ok"]


# ---------------------------------------------------------------------------
# ciclo: distinguir un portal pendiente de una desconexion WiFi
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("initial,streak", [("captive", 0), ("captive", 6), ("down", 0)])
def test_portal_pendiente_conserva_wifi(monkeypatch, initial, streak):
    probes = iter([(initial, CAPTIVE_LOC if initial == "captive" else None),
                   ("captive", CAPTIVE_LOC), ("captive", CAPTIVE_LOC), ("online", None)])
    monkeypatch.setattr(core, "probe", lambda: next(probes))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "handle_captive", lambda *_: False)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: pytest.fail("corte de WiFi innecesario"))

    state = _fresh_state(fail_streak=streak)
    assert core.cycle(state) == "portal-backoff"
    assert state["probe"] == "captive"
    assert not state["last_bounce"] and not state["fail_streak"]
    assert core._portal_backoff_active(state)
    monkeypatch.setattr(core, "handle_captive", lambda *_: pytest.fail("en espera"))
    assert core.cycle(state) == "portal-backoff"
    assert core.cycle(state) == "online"
    assert "portal_down_until" not in state


def test_caida_wifi_durante_pausa_del_portal(monkeypatch):
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: "")
    monkeypatch.setattr(core, "wifi_connected", lambda: False)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    state = _fresh_state()
    core._pause_portal(state, 60)
    assert core.cycle(state) == "portal-backoff"
    assert state["last_bounce"]


def test_portal_pendiente_con_perdida_de_enlace(monkeypatch):
    monkeypatch.setattr(core, "probe", lambda: ("captive", CAPTIVE_LOC))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "handle_captive", lambda *_: False)
    monkeypatch.setattr(core, "wifi_connected", lambda: False)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core, "_try_grant_from_probe", lambda s: True)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    state = _fresh_state()
    assert core.cycle(state) == "bounced"
    assert state["last_bounce"]


# ---------------------------------------------------------------------------
# ciclo: down -> bounce
# ---------------------------------------------------------------------------

def test_ciclo_down_bounce(monkeypatch):
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "wifi_connected", lambda: False)
    monkeypatch.setattr(core, "current_ssid", lambda: "")
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core, "_try_grant_from_probe", lambda s: True)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    state = _fresh_state()
    action = core.cycle(state)
    assert action == "bounced"
    # bounce exitoso => streak se resetea (el log lo vio como 1 durante el ciclo)
    assert state["fail_streak"] == 0


# ---------------------------------------------------------------------------
# escalamiento: fail_streak >= FAIL_STREAK_ESCALATE ignora cooldowns
# ---------------------------------------------------------------------------

def test_escalada_ignora_cooldowns(monkeypatch):
    """Con streak >= 5 y cooldowns activos, igual hace bounce+grant."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "wifi_connected", lambda: False)
    monkeypatch.setattr(core, "current_ssid", lambda: "")

    bounced = {"n": 0}

    def fake_bring():
        bounced["n"] += 1
        return True

    monkeypatch.setattr(core, "bring_up_wifi", fake_bring)
    monkeypatch.setattr(core, "_try_grant_from_probe", lambda s: True)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    # cooldowns "recientes": sin escalada NO deberia rebotear
    state = _fresh_state(
        fail_streak=core.FAIL_STREAK_ESCALATE,  # ya en el umbral
        last_bounce=core.now_iso(),            # cooldown activo
    )
    action = core.cycle(state)
    assert action == "bounced"
    assert bounced["n"] == 1  # escalada forzó el bounce pese al cooldown


def test_sin_escalada_respeta_cooldown_bounce(monkeypatch):
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    state = _fresh_state(fail_streak=1, last_bounce=core.now_iso())
    action = core.cycle(state)
    assert action == "bounce-cooldown"


# ---------------------------------------------------------------------------
# guard de radio: otra red => no tocar
# ---------------------------------------------------------------------------

def test_bring_up_wifi_no_toca_otra_red(monkeypatch):
    monkeypatch.setattr(core, "current_ssid", lambda: "OtraRed")
    monkeypatch.setattr(core, "IS_WINDOWS", False)

    def fail_radio(*a, **k):
        raise AssertionError("no debe ejecutar nmcli radio con otra red")

    monkeypatch.setattr(core, "_run", fail_radio)
    assert core.bring_up_wifi() is False


def test_bring_up_wifi_si_red_propia_prefiere_connection_up(monkeypatch):
    """Con nuestra red, activa el perfil sin apagar todo el radio."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    runs = []

    def fake_run(cmd, timeout=15):
        runs.append(cmd)
        class R: returncode, stdout, stderr = 0, "ok", ""
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core.bring_up_wifi() is True
    assert ["nmcli", "--wait", str(core.NMCLI_UP_WAIT), "connection", "up", core.SSID] in runs
    assert ["nmcli", "radio", "wifi", "off"] not in runs


def test_bring_up_wifi_sin_red(monkeypatch):
    """Sin WiFi conectado, activa Club y exige que ese sea el SSID final."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    ssids = iter(["", core.SSID])
    monkeypatch.setattr(core, "current_ssid", lambda: next(ssids, core.SSID))
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    runs = []

    def fake_run(cmd, timeout=15):
        runs.append(cmd)
        class R: returncode, stdout, stderr = 0, "ok", ""
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core.bring_up_wifi() is True
    assert ["nmcli", "--wait", str(core.NMCLI_UP_WAIT), "connection", "up", core.SSID] in runs
    assert ["nmcli", "radio", "wifi", "off"] not in runs


# ---------------------------------------------------------------------------
# interlock con wifihost: con hotspot activo el radio no se apaga primero
# ---------------------------------------------------------------------------

def _run_ok_factory(runs):
    def fake_run(cmd, timeout=15):
        runs.append(cmd)
        class R:
            returncode, stdout, stderr = 0, "ok", ""
        return R()
    return fake_run


def _hotspot_state(tmp_path, monkeypatch, content="SCENARIO=B\nAP_IF=ap0\nUP=wlo1\nCH=5\n"):
    st = tmp_path / "wifihost" / "state"
    st.parent.mkdir(parents=True)
    st.write_text(content)
    monkeypatch.setattr(core, "HOTSPOT_STATE_PATH", str(st))
    return st


def test_hotspot_active_lee_state(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "HOTSPOT_STATE_PATH", str(tmp_path / "state"))
    assert core.hotspot_active() is False
    (tmp_path / "state").write_text("SCENARIO=B\nAP_IF=ap0\n")
    assert core.hotspot_active() is True
    (tmp_path / "state").write_text("SCENARIO=A\n")   # sin AP propio
    assert core.hotspot_active() is False


@pytest.mark.parametrize("rc", [0, 3, 4, None])
def test_interlock_activo_no_apaga_radio(monkeypatch, tmp_path, rc):
    """Canal 5 aunque el 36 sea mas fuerte; ni fallo ni timeout apagan el AP."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    _hotspot_state(tmp_path, monkeypatch)
    calls = []

    def run(cmd, timeout=15):
        if "list" in cmd:
            assert cmd[-4:] == ["ifname", "wlo1", "--rescan", "no"]
            return CompletedProcess(cmd, 0, (
                f"36:95:48:4C:29:11:22:33:{core.SSID}\n"
                f"5:90:48:4C:29:11:22:34:{core.SSID}:otro\n"
                f"5:31:48:4C:29:11:22:35:{core.SSID}\n"
                f"5:58:48:4C:29:11:22:36:{core.SSID}\n"
            ))
        if "GENERAL.STATE" in cmd:
            return CompletedProcess(cmd, 0, "100 (conectado)\n")
        assert "connection.uuid" in cmd
        return CompletedProcess(cmd, 0, "original", "")

    def activate(uid, ssid, dev, channel, mac, still_safe, timeout):
        assert still_safe()
        calls.append((uid, ssid, dev, channel, mac))
        if rc is None:
            raise TimeoutExpired("dbus", timeout)
        return rc == 0

    from club_autotalplay import nm_channel
    monkeypatch.setattr(nm_channel, "activate", activate)
    monkeypatch.setattr(core, "current_bssid", lambda: "48:4c:29:11:22:36")
    monkeypatch.setattr(core, "_run", run)
    assert core.bring_up_wifi() is (rc == 0)
    assert calls == [("original", core.SSID, "wlo1", "5", "48:4C:29:11:22:36")]


def test_interlock_kill_switch_usa_radio(monkeypatch, tmp_path):
    """CLUB_AUTOTALPLAY_INTERLOCK=0 restaura el comportamiento historico."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    _hotspot_state(tmp_path, monkeypatch)
    monkeypatch.setenv(core.INTERLOCK_ENV, "0")
    runs = []
    monkeypatch.setattr(core, "_run", _run_ok_factory(runs))
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    assert core.bring_up_wifi() is True
    assert ["nmcli", "radio", "wifi", "off"] in runs


def test_sin_hotspot_tambien_prefiere_connection_up(monkeypatch, tmp_path):
    """Sin hotspot tambien se evita el rfkill y sus auto-conexiones ajenas."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "HOTSPOT_STATE_PATH", str(tmp_path / "no-existe"))
    monkeypatch.delenv(core.INTERLOCK_ENV, raising=False)
    runs = []
    monkeypatch.setattr(core, "_run", _run_ok_factory(runs))
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    assert core.bring_up_wifi() is True
    assert ["nmcli", "--wait", str(core.NMCLI_UP_WAIT), "connection", "up", core.SSID] in runs
    assert ["nmcli", "radio", "wifi", "off"] not in runs


@pytest.mark.parametrize("nm_state", [40, 50, 70, 90, None])
def test_interlock_no_interrumpe_activacion(monkeypatch, tmp_path, nm_state):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    _hotspot_state(tmp_path, monkeypatch)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "_same_channel_ap", lambda *_: "48:4C:29:11:22:33")
    monkeypatch.setattr(core, "_nm_device_state", lambda dev: nm_state)
    monkeypatch.setattr(core, "_unassociated_club", lambda dev: None)
    monkeypatch.setattr(core, "_run", lambda *_a, **_kw: pytest.fail("no tocar NM"))
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    state = _fresh_state()
    assert core.cycle(state) == "hotspot-wait"
    assert not state["last_bounce"]
    assert core.bring_up_wifi() is False


def test_interlock_cambio_de_canal(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    _hotspot_state(tmp_path, monkeypatch)
    monkeypatch.setattr(core, "current_ssid", lambda: "")
    def run(cmd, timeout=15):
        assert "list" in cmd
        return CompletedProcess(cmd, 0, f"6:80:48:4C:29:11:22:33:{core.SSID}\n")
    monkeypatch.setattr(core, "_run", run)
    assert not core.bring_up_wifi()


def test_interlock_ap_aparece_durante_up(monkeypatch):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "current_ssid", lambda: "")
    def run(cmd, timeout=15):
        assert "up" in cmd
        from pathlib import Path
        Path(core.HOTSPOT_AP_PATH).mkdir()
        return CompletedProcess(cmd, 4, "", "")
    monkeypatch.setattr(core, "_run", run)
    assert not core.bring_up_wifi()


@pytest.mark.parametrize("st,streak", [("down", 0), ("captive", 6), ("down", 6)])
def test_interlock_evita_reactivacion_innecesaria(monkeypatch, tmp_path, st, streak):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    _hotspot_state(tmp_path, monkeypatch)
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "_unassociated_club", lambda dev: None)
    monkeypatch.setattr(core, "_nm_device_state", lambda dev: 100)
    monkeypatch.setattr(core, "probe", lambda: (st, CAPTIVE_LOC if st == "captive" else None))
    monkeypatch.setattr(core, "bring_up_wifi", lambda: pytest.fail("no reactivar"))
    monkeypatch.setattr(core, "grant_session", lambda *_: pytest.fail("en cooldown"))
    state = _fresh_state(fail_streak=streak, last_grant_attempt=core.now_iso(),
                         last_bounce=core.now_iso(), last_portal_params=dict(PORTAL_PARAMS))
    assert core.cycle(state) == ("bounce-cooldown" if st == "down" and streak else "hotspot-wait")


def test_interlock_ignora_interfaz_ap(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "_run", lambda cmd: CompletedProcess(
        cmd, 0, "ap0:wifi:unmanaged\nwlo1:wifi:disconnected\n"))
    assert core.wifi_device() == "wlo1"
    monkeypatch.setattr(core, "DEV", "ap0")
    _hotspot_state(tmp_path, monkeypatch)
    assert core.wifi_device() == "wlo1"


@pytest.mark.parametrize("code,expected", [(30, ""), (50, None), (100, None)])
def test_perfil_vacio_radio_activo(monkeypatch, code, expected):
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "DEV", "wlo1")
    def run(cmd, timeout=15):
        out = {"GENERAL.CONNECTION": "GENERAL.CONNECTION:\n",
               "radio": "enabled\n", "GENERAL.STATE": f"{code} (estado)\n"}
        return CompletedProcess(cmd, 0, next(v for k, v in out.items() if k in cmd))
    monkeypatch.setattr(core, "_run", run)
    assert core.current_ssid() == expected


def test_5xx_tras_reconexion_detiene_el_bucle(monkeypatch):
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: False)
    probes = iter([("down", None), ("captive", CAPTIVE_LOC)])
    monkeypatch.setattr(core, "probe", lambda: next(probes))
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    monkeypatch.setattr(core, "grant_session", lambda p: core.PORTAL_DOWN)
    state = _fresh_state()
    assert core.cycle(state) == "portal-down"
    assert core._portal_backoff_active(state)


def test_bring_up_wifi_respeta_cambio_manual_a_otra_red(monkeypatch):
    """Si NM cae en otra red durante la espera, no rfkill ni segundo up."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    ssids = iter(["", "TP-Link_Extender"])
    monkeypatch.setattr(core, "current_ssid", lambda: next(ssids, "TP-Link_Extender"))
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    runs = []
    monkeypatch.setattr(core, "_run", _run_ok_factory(runs))
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    assert core.bring_up_wifi() is False
    assert runs == [["nmcli", "--wait", str(core.NMCLI_UP_WAIT), "connection", "up", core.SSID]]


@pytest.mark.parametrize("bring_result", [True, False])
def test_ciclo_no_confunde_otra_red_con_bounced(monkeypatch, bring_result):
    """Un 204 de otra red no puede convertirse en recuperacion de Club."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    ssids = iter([core.SSID, "DANNY 9882"])
    monkeypatch.setattr(core, "current_ssid", lambda: next(ssids, "DANNY 9882"))
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: bring_result)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def forbidden(state):
        raise AssertionError("no debe sondear/grantear como Club desde otra red")

    monkeypatch.setattr(core, "_try_grant_from_probe", forbidden)
    state = _fresh_state()
    assert core.cycle(state) == "other-network"
    assert state["fail_streak"] == 0


def test_try_grant_from_probe_exige_ssid_club(monkeypatch):
    monkeypatch.setattr(core, "current_ssid", lambda: "TP-Link_Extender")

    def forbidden():
        raise AssertionError("no debe aceptar el probe de otra red")

    monkeypatch.setattr(core, "probe", forbidden)
    assert core._try_grant_from_probe(_fresh_state()) is False


# ---------------------------------------------------------------------------
# wifi_device: detección dinámica
# ---------------------------------------------------------------------------

def test_wifi_device_detecta(monkeypatch):
    core.DEV = None  # reset cache

    def fake_run(cmd, timeout=15):
        class R: returncode, stderr = 0, ""
        R.stdout = (
            "wlo1:wifi:connected\n"
            "eth0:ethernet:connected\n"
            "wlp2s0:wifi:disconnected\n"
        )
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    assert core.wifi_device() == "wlo1"  # la conectada gana
    core.DEV = None


def test_wifi_device_cachea(monkeypatch):
    core.DEV = None
    calls = {"n": 0}

    def fake_run(cmd, timeout=15):
        calls["n"] += 1
        class R: returncode, stderr = 0, ""
        R.stdout = "wx0:wifi:connected\n"
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    core.wifi_device()
    core.wifi_device()
    assert calls["n"] == 1  # cacheado
    core.DEV = None


def test_current_ssid_radio_desactivado_se_considera_sin_asociacion(monkeypatch):
    """Radio apagado confirma que no hay otra red y permite recuperarlo."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "wifi_device", lambda: "wlo1")

    def fake_run(cmd, timeout=15):
        class R:
            def __init__(self, returncode, stdout="", stderr=""):
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        if cmd == ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", "wlo1"]:
            return R(8, stderr="Device unavailable while Wi-Fi radio is disabled")
        if cmd == ["nmcli", "radio", "wifi"]:
            return R(0, stdout="disabled\n")
        raise AssertionError(f"comando inesperado: {cmd}")

    monkeypatch.setattr(core, "_run", fake_run)
    assert core.current_ssid() == ""


def test_current_ssid_radio_desactivado_aun_si_nmcli_no_da_interfaz(monkeypatch):
    """La radio desactivada puede ocultar temporalmente el dispositivo Wi-Fi."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "wifi_device", lambda: None)

    def fake_run(cmd, timeout=15):
        assert cmd == ["nmcli", "radio", "wifi"]
        class R: returncode, stdout = 0, "disabled\n"
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    assert core.current_ssid() == ""


def test_current_ssid_radio_desactivado_con_perfil_vacio(monkeypatch):
    """Un GENERAL.CONNECTION vacío también queda desambiguado por la radio."""
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    monkeypatch.setattr(core, "wifi_device", lambda: "wlo1")

    def fake_run(cmd, timeout=15):
        class R:
            def __init__(self, returncode, stdout=""):
                self.returncode = returncode
                self.stdout = stdout

        if cmd == ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", "wlo1"]:
            return R(0, "GENERAL.CONNECTION:\n")
        if cmd == ["nmcli", "radio", "wifi"]:
            return R(0, "disabled\n")
        raise AssertionError(f"comando inesperado: {cmd}")

    monkeypatch.setattr(core, "_run", fake_run)
    assert core.current_ssid() == ""


# ---------------------------------------------------------------------------
# autocaptura pasiva y redactada
# ---------------------------------------------------------------------------

def test_maybe_autocapture_pasiva(monkeypatch):
    core._last_capture["t"] = 0.0
    seen = {}

    def fake_dump(perform_grant=True, redact=False):
        seen["perform_grant"] = perform_grant
        seen["redact"] = redact
        return "DUMP"

    monkeypatch.setattr(core, "debug_dump", fake_dump)
    monkeypatch.setattr(core.log, "info", lambda *a, **k: None)
    core.maybe_autocapture("test")
    assert seen["perform_grant"] is False  # pasiva: no hace GET/POST extra
    assert seen["redact"] is True          # enmascara IP/MAC


def test_maybe_autocapture_cooldown(monkeypatch):
    core._last_capture["t"] = core.time.time()  # recién capturada
    calls = {"n": 0}

    def fake_dump(*a, **k):
        calls["n"] += 1
        return "X"

    monkeypatch.setattr(core, "debug_dump", fake_dump)
    core.maybe_autocapture("test")
    assert calls["n"] == 0  # dentro del cooldown: no vuelca de nuevo


# ---------------------------------------------------------------------------
# grant_session: 2xx = True, error = False (con HTTP mockeado)
# ---------------------------------------------------------------------------

def test_grant_session_204(monkeypatch):
    class FakeResp:
        status = 204
        reason = "No Content"
        def read(self):
            return b""

    class FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return FakeResp()
        def close(self): pass

    monkeypatch.setattr(core.http.client, "HTTPSConnection", FakeConn)
    assert core.grant_session(PORTAL_PARAMS) is True


def test_grant_session_error(monkeypatch):
    class FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): raise ConnectionError("boom")
        def close(self): pass

    monkeypatch.setattr(core.http.client, "HTTPSConnection", FakeConn)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0, interval=0: False)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core.grant_session(PORTAL_PARAMS) is False


def test_grant_sin_respuesta_pero_online_cuenta_como_otorgado(monkeypatch):
    """IncompleteRead con el probe ya en 204 = sesion otorgada, sin reintento ni bounce."""
    calls = {"post": 0}

    class FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k):
            calls["post"] += 1
            raise core.http.client.IncompleteRead(b"")
        def close(self): pass

    monkeypatch.setattr(core.http.client, "HTTPSConnection", FakeConn)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0, interval=0: True)
    assert core.grant_session(PORTAL_PARAMS) is True
    assert calls["post"] == 1


# ---------------------------------------------------------------------------
# next_poll_seconds: sondeo rapido solo alrededor de la expiracion (~900 s)
# ---------------------------------------------------------------------------

def _state_started_ago(seconds):
    from datetime import datetime, timedelta
    t = datetime.now().astimezone() - timedelta(seconds=seconds)
    return {"session_started": t.isoformat(timespec="seconds")}


def test_next_poll_red_caida_es_rapido():
    assert core.next_poll_seconds({}, online=False) == core.POLL_DOWN_SECONDS


def test_next_poll_sin_ancla_es_largo():
    assert core.next_poll_seconds({}, online=True) == core.POLL_SECONDS


def test_next_poll_sesion_joven_es_largo():
    assert core.next_poll_seconds(_state_started_ago(60), online=True) == core.POLL_SECONDS


def test_next_poll_despierta_justo_al_abrir_ventana():
    # faltan ~10 s para abrir la ventana: no dormir los 20 s completos
    age = core.SESSION_SECONDS - core.EXPIRY_LEAD_SECONDS - 10
    assert 8 <= core.next_poll_seconds(_state_started_ago(age), online=True) <= 11


def test_next_poll_en_ventana_de_expiracion_es_1s():
    assert core.next_poll_seconds(_state_started_ago(core.SESSION_SECONDS), online=True) \
        == core.POLL_EXPIRY_SECONDS


def test_next_poll_pasada_la_ventana_vuelve_a_largo():
    age = core.SESSION_SECONDS + core.EXPIRY_TAIL_SECONDS + 5
    assert core.next_poll_seconds(_state_started_ago(age), online=True) == core.POLL_SECONDS


# ---------------------------------------------------------------------------
# guard de red ajena: el ciclo ENTERO se abstiene, no solo bring_up_wifi
# ---------------------------------------------------------------------------

def test_ciclo_otra_red_no_recupera(monkeypatch):
    """En otra red: ni grant ni bounce; devuelve other-network y resetea streak."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: "WifiOficina")

    def forbidden(*a, **k):
        raise AssertionError("no debe ejecutarse recuperacion en red ajena")

    monkeypatch.setattr(core, "grant_session", forbidden)
    monkeypatch.setattr(core, "bring_up_wifi", forbidden)
    monkeypatch.setattr(core, "wifi_connected", forbidden)

    state = _fresh_state(fail_streak=4)
    action = core.cycle(state)
    assert action == "other-network"
    assert state["fail_streak"] == 0  # estar en otra red no es un fallo nuestro


def test_ciclo_captive_otra_red_no_grant(monkeypatch):
    """Captive de OTRO portal (otra red): no se hace grant con params ajenos."""
    monkeypatch.setattr(core, "probe", lambda: ("captive", "https://otro-portal.mx/login"))
    monkeypatch.setattr(core, "current_ssid", lambda: "WifiOficina")

    def forbidden(*a, **k):
        raise AssertionError("no debe grantear el portal de otra red")

    monkeypatch.setattr(core, "grant_session", forbidden)
    state = _fresh_state()
    assert core.cycle(state) == "other-network"


# ---------------------------------------------------------------------------
# current_ssid: SSID REAL (propiedad del perfil), no el nombre del perfil
# ---------------------------------------------------------------------------

def test_current_ssid_perfil_renombrado(monkeypatch):
    """GENERAL.CONNECTION da el nombre del perfil; el SSID real vive en
    802-11-wireless.ssid. Un perfil renombrado no debe confundir al guard."""
    core.DEV = None
    calls = []

    def fake_run(cmd, timeout=15):
        calls.append(cmd)
        class R:
            returncode, stderr = 0, ""
        if "GENERAL.CONNECTION" in cmd:
            R.stdout = "GENERAL.CONNECTION:Mi Club Renombrado\n"
        elif "802-11-wireless.ssid" in cmd:
            R.stdout = core.SSID + "\n"
        else:
            R.stdout = "wlo1:wifi:connected\n"
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    assert core.current_ssid() == core.SSID
    core.DEV = None


def test_current_ssid_sin_conexion(monkeypatch):
    core.DEV = None

    def fake_run(cmd, timeout=15):
        class R:
            returncode, stderr = 0, ""
        if "GENERAL.CONNECTION" in cmd:
            R.stdout = "GENERAL.CONNECTION:--\n"
        else:
            R.stdout = "wlo1:wifi:disconnected\n"
        return R()

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    assert core.current_ssid() == ""
    core.DEV = None


# ---------------------------------------------------------------------------
# exclusión mutua: el lock del ciclo (daemon vs manual)
# ---------------------------------------------------------------------------

def test_cycle_lock_exclusion_mutua(tmp_path, monkeypatch):
    """Si un ciclo sostiene el lock, otro no entra hasta que se suelte."""
    import threading
    import time as _t
    from club_autotalplay import daemon

    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    got = threading.Event()
    results = {}

    def holder():
        with daemon._cycle_lock():
            got.set()  # ya tengo el lock
            _t.sleep(0.6)

    t1 = threading.Thread(target=holder)
    t1.start()
    assert got.wait(timeout=2), "el holder no tomo el lock"

    # el segundo intento con timeout corto debe fallar (TimeoutError)
    try:
        with daemon._cycle_lock(timeout=0.3):
            results["second"] = "entro"
    except TimeoutError:
        results["second"] = "rechazado"

    t1.join()
    assert results["second"] == "rechazado"

    # tras soltar, el lock debe estar libre de nuevo
    with daemon._cycle_lock(timeout=1):
        pass


def test_run_once_ocupado_devuelve_busy(tmp_path, monkeypatch):
    """run_once con el lock tomado espera y devuelve 'busy' sin tocar nada."""
    import threading
    import time as _t
    from club_autotalplay import daemon

    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    got = threading.Event()

    def holder():
        with daemon._cycle_lock():
            got.set()
            _t.sleep(0.8)

    t1 = threading.Thread(target=holder)
    t1.start()
    assert got.wait(timeout=2)
    monkeypatch.setattr(daemon, "LOCK_TIMEOUT", 0.4)

    # cycle NO debe llamarse: el lock esta tomado
    def forbidden(state):
        raise AssertionError("cycle no debe correr sin el lock")

    monkeypatch.setattr(daemon.core, "cycle", forbidden)
    action = daemon.run_once()
    assert action == "busy"
    t1.join()

    # sanity: con el lock libre, run_once si corre cycle
    monkeypatch.setattr(daemon.core, "cycle", lambda s: "online")
    monkeypatch.setattr(daemon, "_refresh_state", lambda s, a: s)
    monkeypatch.setattr(daemon.core, "save_state", lambda s: None)
    assert daemon.run_once() == "online"


# ---------------------------------------------------------------------------
# lock de VIDA del daemon: un solo daemon por maquina, reboot-proof
# ---------------------------------------------------------------------------

def test_daemon_lock_vida(tmp_path, monkeypatch):
    """El lock de vida vive mientras el proceso lo retiene; suelto = libre."""
    from club_autotalplay import daemon

    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    assert daemon.daemon_alive() is False  # nadie lo tiene

    fh = daemon.acquire_daemon_lock()
    assert fh is not None
    assert daemon.daemon_alive() is True   # tomado

    fh2 = daemon.acquire_daemon_lock()
    assert fh2 is None                     # un segundo daemon NO entra

    fh.close()                             # el proceso "muere"
    assert daemon.daemon_alive() is False  # el kernel soltó el lock


def test_run_sale_limpio_si_otro_daemon_vive(tmp_path, monkeypatch):
    """daemon.run() con el lock de vida tomado sale 0 sin ciclar."""
    from club_autotalplay import daemon

    monkeypatch.setattr(core, "STATE_DIR", str(tmp_path))
    fh = daemon.acquire_daemon_lock()
    assert fh is not None
    try:
        def forbidden():
            raise AssertionError("run no debe ciclar si otro daemon vive")

        monkeypatch.setattr(daemon, "run_once", forbidden)
        assert daemon.run(poll=1) == 0
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# ciclo: down con WiFi ASOCIADO -> grant con params cacheados (sin bounce)
# (evidencia 2026-10-13 04:02-04:36: sesiones de 20-40s, todas con el link
#  arriba; el bounce era innecesario y alimentaba el flapping del AP)
# ---------------------------------------------------------------------------

def test_ciclo_down_wifi_ok_grant_cacheado(monkeypatch):
    """down + WiFi conectado + params cacheados -> grant directo, radio intacto."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: True)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def forbidden():
        raise AssertionError("no debe re-botear el radio si el grant funciona")

    monkeypatch.setattr(core, "bring_up_wifi", forbidden)

    state = _fresh_state(last_portal_params=dict(PORTAL_PARAMS))
    action = core.cycle(state)
    assert action == "granted-cached"
    assert state["fail_streak"] == 0
    assert state["last_grant_ok"]
    assert state["last_portal_params"] == dict(PORTAL_PARAMS)  # se re-cachea


def test_ciclo_down_wifi_ok_grant_cacheado_falla_bounce(monkeypatch):
    """El grant cacheado no basta (portal inalcanzable) -> cae al bounce."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: False)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core, "_try_grant_from_probe", lambda s: True)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    state = _fresh_state(last_portal_params=dict(PORTAL_PARAMS))
    action = core.cycle(state)
    assert action == "bounced"


def test_ciclo_down_wifi_ok_sin_cache_bounce(monkeypatch):
    """down + WiFi conectado + sin params cacheados -> bounce (primer arranque)."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: True)
    monkeypatch.setattr(core, "_try_grant_from_probe", lambda s: True)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    state = _fresh_state()  # sin last_portal_params
    action = core.cycle(state)
    assert action == "bounced"


def test_ciclo_down_wifi_ok_grant_respeta_cooldown(monkeypatch):
    """Con cooldown de grant activo y sin escalada, no spammea el portal."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: False)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def forbidden(p):
        raise AssertionError("no debe grantear con cooldown activo")

    monkeypatch.setattr(core, "grant_session", forbidden)

    state = _fresh_state(
        last_portal_params=dict(PORTAL_PARAMS),
        last_grant_attempt=core.now_iso(),  # hace un segundo
    )
    action = core.cycle(state)
    # grant en cooldown -> sin bounce exitoso -> failed
    assert action == "failed"


def test_ciclo_escalada_ignora_cooldown_del_grant_cacheado(monkeypatch):
    """fail_streak >= 5 fuerza el intento de grant aunque haya cooldown."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: True)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    state = _fresh_state(
        fail_streak=core.FAIL_STREAK_ESCALATE - 1,  # este ciclo llega al umbral
        last_portal_params=dict(PORTAL_PARAMS),
        last_grant_attempt=core.now_iso(),  # cooldown activo
    )
    action = core.cycle(state)
    assert action == "granted-cached"


def test_grant_session_reintenta(monkeypatch):
    """El portal falla intermitente: el reintento interno salva el grant."""
    calls = {"n": 0}

    def once(p):
        calls["n"] += 1
        return calls["n"] == 2  # falla la 1a, acierta la 2a

    monkeypatch.setattr(core, "_grant_session_once", once)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0, interval=0: False)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core.grant_session(PORTAL_PARAMS) is True
    assert calls["n"] == 2


def test_ciclo_captive_cachea_params_aunque_grant_en_cooldown(monkeypatch):
    """Captive con cooldown de grant: los params del redirect NO se pierden."""
    monkeypatch.setattr(core, "probe", lambda: ("captive", CAPTIVE_LOC))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "bring_up_wifi", lambda: False)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def forbidden(p):
        raise AssertionError("no debe grantear con cooldown activo")

    monkeypatch.setattr(core, "grant_session", forbidden)

    state = _fresh_state(last_grant_attempt=core.now_iso())  # cooldown activo
    action = core.cycle(state)
    assert action == "portal-backoff"
    assert not state["last_bounce"]
    assert state["last_portal_params"] == PORTAL_PARAMS  # params cacheados igual


# ---------------------------------------------------------------------------
# handle_captive
# ---------------------------------------------------------------------------

def test_handle_captive_ok(monkeypatch):
    monkeypatch.setattr(core, "grant_session", lambda p: True)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0: True)
    monkeypatch.setattr(core, "maybe_autocapture", lambda tag="captive": None)
    state = _fresh_state()
    assert core.handle_captive(CAPTIVE_LOC, state) is True
    assert state["last_grant_ok"]


def test_handle_captive_grant_falla(monkeypatch):
    monkeypatch.setattr(core, "grant_session", lambda p: False)
    monkeypatch.setattr(core, "maybe_autocapture", lambda tag="captive": None)
    state = _fresh_state()
    assert core.handle_captive(CAPTIVE_LOC, state) is False


def test_handle_captive_location_mala(monkeypatch):
    monkeypatch.setattr(core, "maybe_autocapture", lambda tag="captive": None)
    state = _fresh_state()
    assert core.handle_captive("https://x/?nada=1", state) is False


# ---------------------------------------------------------------------------
# red publica: solo se confia en el portal real (el 302 viaja por HTTP plano)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("loc", [
    "http://clubwifi.totalplay.com.mx/ClubMovil/inicio.jsp?wlanuserip=10.0.0.2&wlanparameter=50-2e-91-a1-f8-e4",
    "https://clubwifi.totalplay.com.mx.evil.mx/ClubMovil/inicio.jsp?wlanuserip=10.0.0.2&wlanparameter=50-2e-91-a1-f8-e4",
    "https://evil.mx/?u=https://clubwifi.totalplay.com.mx&wlanuserip=10.0.0.2&wlanparameter=50-2e-91-a1-f8-e4",
    "https://clubwifi.totalplay.com.mx@evil.mx/?wlanuserip=10.0.0.2&wlanparameter=50-2e-91-a1-f8-e4",
])
def test_portal_ajeno_no_da_params(loc):
    assert core.is_trusted_portal(loc) is False
    assert core.parse_portal_params(loc) is None


def test_portal_real_es_confiable():
    assert core.is_trusted_portal(CAPTIVE_LOC) is True


@pytest.mark.parametrize("query", [
    "wlanuserip=8.8.8.8&wlanparameter=50-2e-91-a1-f8-e4",          # IP publica
    "wlanuserip=10.0.0.999&wlanparameter=50-2e-91-a1-f8-e4",       # IP invalida
    "wlanuserip=10.0.0.2&wlanparameter=50-2e-91",                  # MAC corta
    "wlanuserip=10.0.0.2&wlanparameter=50-2e-91-a1-f8-e4&accname=a%0Ab",  # control char
])
def test_params_con_formato_invalido_se_rechazan(query):
    loc = f"https://{core.GRANT_HOST}/ClubMovil/inicio.jsp?{query}"
    assert core.parse_portal_params(loc) is None


def test_ciclo_portal_ajeno_no_grant_ni_bounce(monkeypatch):
    """Un 302 spoofeado en la red publica no debe tocar el portal ni el radio."""
    monkeypatch.setattr(core, "probe", lambda: ("captive", "https://evil.mx/login"))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)

    def forbidden(*a, **k):
        raise AssertionError("no debe recuperar ante un portal ajeno")

    monkeypatch.setattr(core, "grant_session", forbidden)
    monkeypatch.setattr(core, "bring_up_wifi", forbidden)
    monkeypatch.setattr(core, "save_state", forbidden)
    state = _fresh_state(fail_streak=core.FAIL_STREAK_ESCALATE)
    assert core.cycle(state) == "foreign-portal"
    assert state["fail_streak"] == 0
    assert "last_portal_params" not in state


@pytest.mark.skipif(core.IS_WINDOWS, reason="permisos POSIX")
def test_dir_de_estado_queda_privado(tmp_path, monkeypatch):
    d = tmp_path / "abierto"
    d.mkdir(mode=0o775)
    d.chmod(0o775)
    monkeypatch.setattr(core, "STATE_DIR", str(d))
    monkeypatch.setattr(core, "STATE_PATH", str(d / "state.json"))
    core.save_state({"x": 1})
    assert (d.stat().st_mode & 0o777) == 0o700
    assert ((d / "state.json").stat().st_mode & 0o777) == 0o600


# ---------------------------------------------------------------------------
# 2026-11-04: recuperacion mas rapida (recaida tras grant, DNS, re-probe)
# ---------------------------------------------------------------------------

def test_recaida_tras_grant_ok_regrantea_sin_bounce(monkeypatch):
    """Grant OK hace 20 s y la sesion murio: re-grant inmediato, no bounce."""
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: True)
    monkeypatch.setattr(core, "verify_online", lambda deadline=0: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)

    def forbidden():
        raise AssertionError("no debe re-botear el radio")

    monkeypatch.setattr(core, "bring_up_wifi", forbidden)
    now = core.now_iso()
    state = _fresh_state(
        last_portal_params=dict(PORTAL_PARAMS),
        last_grant_attempt=now, last_grant_ok=now,
    )
    assert core.cycle(state) == "granted-cached"
    assert state["last_relapse_regrant"]


def test_recaida_repetida_vuelve_a_respetar_cooldown(monkeypatch):
    """Una segunda recaida dentro de la ventana no martilla el portal."""
    now = core.now_iso()
    state = _fresh_state(
        last_grant_attempt=now, last_grant_ok=now, last_relapse_regrant=now,
    )
    assert core._grant_in_cooldown(state, escalate=False) is True
    assert core._grant_in_cooldown(state, escalate=True) is False


def test_grant_fallido_sigue_en_cooldown():
    state = _fresh_state(last_grant_attempt=core.now_iso(), last_grant_ok="")
    assert core._grant_in_cooldown(state, escalate=False) is True


def _dns_conn(calls):
    class FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k):
            calls["post"] += 1
            raise core.socket.gaierror(-3, "Temporary failure in name resolution")
        def close(self): pass
    return FakeConn


def test_grant_sin_dns_no_reintenta_a_ciegas(monkeypatch):
    calls = {"post": 0}
    monkeypatch.setattr(core.http.client, "HTTPSConnection", _dns_conn(calls))
    monkeypatch.setattr(core, "_wait_link", lambda d: ("down", None))
    assert core.grant_session(PORTAL_PARAMS) is False
    assert calls["post"] == 1


def test_grant_sin_dns_link_vuelve_online(monkeypatch):
    calls = {"post": 0}
    monkeypatch.setattr(core.http.client, "HTTPSConnection", _dns_conn(calls))
    monkeypatch.setattr(core, "_wait_link", lambda d: ("online", None))
    assert core.grant_session(dict(PORTAL_PARAMS)) == core.RECOVERED


def test_grant_sin_dns_reintenta_con_params_frescos(monkeypatch):
    seen = []

    def once(p):
        seen.append(p)
        return "dns" if len(seen) == 1 else True

    monkeypatch.setattr(core, "_grant_session_once", once)
    monkeypatch.setattr(core, "_wait_link", lambda d: ("captive", CAPTIVE_LOC))
    viejo = dict(PORTAL_PARAMS, nombreAcc="VIEJO")
    assert core.grant_session(viejo) is True
    assert seen[1] == core.parse_portal_params(CAPTIVE_LOC)
    assert seen[1]["nombreAcc"] == "NEZA-TEST"  # el dict del llamador se actualizo


def test_reprobe_online_evita_bounce(monkeypatch):
    """Grant fallo pero al re-probar ya hay 204: no se apaga el radio."""
    seq = iter([("down", None), ("online", None)])
    monkeypatch.setattr(core, "probe", lambda: next(seq))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: False)
    monkeypatch.setattr(core, "save_state", lambda s: None)

    def forbidden():
        raise AssertionError("no debe re-botear el radio")

    monkeypatch.setattr(core, "bring_up_wifi", forbidden)
    state = _fresh_state(last_portal_params=dict(PORTAL_PARAMS))
    assert core.cycle(state) == "granted"


# ---------------------------------------------------------------------------
# tray: el clic abre el panel en un proceso aparte (una sola instancia)
# ---------------------------------------------------------------------------

def test_self_command(monkeypatch, tmp_path):
    from club_autotalplay import launch
    monkeypatch.delenv("APPIMAGE", raising=False)
    cmd = launch.self_command("gui")
    assert cmd[-3:] == ["-m", "club_autotalplay.cli", "gui"]
    app = tmp_path / "App.AppImage"
    app.write_text("")
    monkeypatch.setenv("APPIMAGE", str(app))
    assert launch.self_command("gui", "--diag") == [str(app), "gui", "--diag"]
    # APPIMAGE que ya no existe (montaje viejo) no se usa
    monkeypatch.setenv("APPIMAGE", str(tmp_path / "no-existe"))
    assert launch.self_command("gui")[-1] == "gui"
    assert launch.self_command("gui")[0] != str(tmp_path / "no-existe")


def test_tray_click_abre_panel_una_vez(monkeypatch):
    from club_autotalplay import tray
    spawned = []

    class FakeProc:
        def poll(self):
            return None  # sigue abierto

    def fake_popen(cmd):
        spawned.append(cmd)
        return FakeProc()

    monkeypatch.setattr(tray.subprocess, "Popen", fake_popen)
    app = tray.TrayApp()
    app._open_gui(None, None)  # firma de callback de pystray
    app._open_gui(None, None)
    assert len(spawned) == 1 and spawned[0][-1] == "gui"
    # con el panel abierto, Diagnostico abre su propio proceso (no se pierde)
    app._open_diag(None, None)
    assert len(spawned) == 2 and spawned[1][-2:] == ["gui", "--diag"]


def test_autostart_exec_lleva_subcomando_app(monkeypatch, tmp_path):
    """El AppImage sin subcomando no abre nada: el autostart debe pasar `app`."""
    from club_autotalplay import launch
    fake = tmp_path / "Club-AutotalPlay.AppImage"
    fake.write_text("")
    monkeypatch.setattr(launch, "APPIMAGE_DEFAULT", str(fake))
    assert launch.autostart_exec() == f'"{fake}" app'


def test_repair_autostart_corrige_exec_viejo(monkeypatch, tmp_path):
    """Un .desktop de <=0.1.6 (sin `app`) se repara al arrancar; uno ausente no se crea."""
    from club_autotalplay import launch
    if launch.sys.platform.startswith("win"):
        pytest.skip("autostart .desktop es de Linux")
    fake = tmp_path / "Club-AutotalPlay.AppImage"
    fake.write_text("")
    desktop = tmp_path / "autostart" / "club-autotalplay.desktop"
    monkeypatch.setattr(launch, "APPIMAGE_DEFAULT", str(fake))
    monkeypatch.setattr(launch, "AUTOSTART_DESKTOP", str(desktop))
    assert launch.repair_autostart() is False  # no existe: respeta "desactivado"
    assert not desktop.exists()
    desktop.parent.mkdir()
    desktop.write_text(f"[Desktop Entry]\nExec={fake}\n")
    assert launch.repair_autostart() is True
    assert f'Exec="{fake}" app' in desktop.read_text().splitlines()
    assert launch.repair_autostart() is False  # idempotente


def test_tray_entry_pasa_argumentos_al_cli():
    """El .exe de bandeja se relanza con `gui`: debe ir al CLI, no abrir otro tray."""
    import pathlib
    src = (pathlib.Path(__file__).parent.parent / "packaging" / "tray_entry.py").read_text()
    assert "sys.argv[1:]" in src and "cli import main" in src


def test_grant_sin_dns_actualiza_params_del_llamador(monkeypatch):
    """Tras roaming, los params frescos llegan al llamador (que los cachea)."""
    n = {"i": 0}

    def once(p):
        n["i"] += 1
        return "dns" if n["i"] == 1 else True

    monkeypatch.setattr(core, "_grant_session_once", once)
    monkeypatch.setattr(core, "_wait_link", lambda d: ("captive", CAPTIVE_LOC))
    params = dict(PORTAL_PARAMS, nombreAcc="VIEJO")
    assert core.grant_session(params) is True
    assert params == core.parse_portal_params(CAPTIVE_LOC)


def test_link_recuperado_sin_grant_es_recovered(monkeypatch):
    """DNS cae y el link vuelve solo: 'recovered', sin last_grant_ok ni sesion nueva."""
    from club_autotalplay import daemon
    monkeypatch.setattr(core, "probe", lambda: ("down", None))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "grant_session", lambda p: core.RECOVERED)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    state = _fresh_state(last_portal_params=dict(PORTAL_PARAMS))
    assert core.cycle(state) == "recovered"
    assert state["last_grant_ok"] == ""
    assert "recovered" in daemon._ONLINE_ACTIONS
    assert "recovered" not in daemon._RESTORED_ACTIONS


def test_reprobe_sin_grant_en_el_ciclo_es_recovered(monkeypatch):
    """Grant en cooldown (no se mando nada) y el link vuelve: no es 'granted'."""
    seq = iter([("down", None), ("online", None)])
    monkeypatch.setattr(core, "probe", lambda: next(seq))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    state = _fresh_state(
        last_portal_params=dict(PORTAL_PARAMS),
        last_grant_attempt=core.now_iso(),  # cooldown activo, grant fallido
    )
    assert core.cycle(state) == "recovered"


# ---------------------------------------------------------------------------
# tray xorg: nada de grab_server (congelaba GNOME al cerrar la tapa, 2026-11-04)
# ---------------------------------------------------------------------------

def test_patch_xorg_quita_grab_server(monkeypatch):
    pytest.importorskip("Xlib")  # backend xorg: solo Linux (en Windows no hay python-xlib)
    import sys
    import types
    from club_autotalplay import tray

    calls = []

    class Owner:
        id = 42

    class FakeDisplay:
        def __init__(self, owner):
            self.owner = owner

        def grab_server(self):
            calls.append("grab")

        def ungrab_server(self):
            calls.append("ungrab")

        def flush(self):
            pass

        def get_selection_owner(self, atom):
            calls.append(("owner", atom))
            return self.owner

        def create_resource_object(self, kind, rid):
            return (kind, rid)

    class Icon:  # la forma de pystray._xorg.Icon que importa
        def _get_systray_manager(self):
            self._display.grab_server()
            raise AssertionError("no debe usarse el original")

    fake = types.ModuleType("pystray._xorg")
    fake.Icon = Icon
    monkeypatch.setitem(sys.modules, "pystray._xorg", fake)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    sys.modules["pystray"]._xorg = fake

    assert tray._patch_xorg_no_grab() is True
    icon = Icon()
    icon._net_system_tray_sx = 7
    icon._display = FakeDisplay(Owner())
    assert icon._get_systray_manager() == ("window", 42)
    import Xlib.X
    icon._display = FakeDisplay(Xlib.X.NONE)
    assert icon._get_systray_manager() is None  # sin bandeja: None, no excepcion
    assert "grab" not in calls and "ungrab" not in calls
    assert calls == [("owner", 7), ("owner", 7)]


def test_patch_xorg_no_adivina_si_pystray_cambio(monkeypatch):
    import sys
    import types
    from club_autotalplay import tray
    fake = types.ModuleType("pystray._xorg")
    fake.Icon = type("Icon", (), {})  # sin _get_systray_manager
    monkeypatch.setitem(sys.modules, "pystray._xorg", fake)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    sys.modules["pystray"]._xorg = fake
    assert tray._patch_xorg_no_grab() is False
    assert not hasattr(fake.Icon, "_get_systray_manager")


def test_patch_xorg_retira_el_icono_sin_bandeja(monkeypatch):
    """Sin bandeja (pantalla bloqueada) la ventana se desmapea y no se pinta.

    Mapeada en la raiz, mutter la enmarcaba/desmapeaba en ciclo (Xorg al
    100 %, GNOME congelado al bloquear; 2026-11-14).
    """
    pytest.importorskip("Xlib")  # backend xorg: solo Linux
    import sys
    import types
    import Xlib.X
    from club_autotalplay import tray

    calls = []

    class Win:
        def __init__(self, wid):
            self.id = wid

        def unmap(self):
            calls.append("unmap")

    class FakeDisplay:
        owner = Xlib.X.NONE

        def flush(self):
            calls.append("flush")

        def get_selection_owner(self, atom):
            return self.owner

        def create_resource_object(self, kind, rid):
            return Win(rid)

    class Icon:
        def _get_systray_manager(self):
            raise AssertionError("no debe usarse el original")

        def _dock_window(self):
            m = self._get_systray_manager()
            if m:
                self._systray_manager = m
                calls.append("dock")

        def _on_destroy_notify(self, event):
            raise AssertionError("no debe usarse el original")

        def _update_icon(self):
            calls.append("draw")

    fake = types.ModuleType("pystray._xorg")
    fake.Icon = Icon
    monkeypatch.setitem(sys.modules, "pystray._xorg", fake)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    sys.modules["pystray"]._xorg = fake
    assert tray._patch_xorg_no_grab() is True

    icon = Icon()
    icon._net_system_tray_sx = 7
    icon._display = FakeDisplay()
    icon._window = Win(1)
    icon._systray_manager = Win(99)
    ev = types.SimpleNamespace(window=Win(5))
    icon._on_destroy_notify(ev)            # otra ventana: nada
    assert calls == [] and icon._systray_manager.id == 99
    ev.window = Win(99)
    icon._on_destroy_notify(ev)            # murio la bandeja: retirar
    assert icon._systray_manager is None
    assert calls == ["unmap", "flush"]
    icon._update_icon()                    # sin bandeja: ni dock ni dibujo
    assert calls == ["unmap", "flush"]
    icon._display.owner = types.SimpleNamespace(id=77)   # volvio la bandeja
    icon._update_icon()
    assert calls == ["unmap", "flush", "draw"]


def test_watcher_solo_actualiza_icono_si_cambia_el_estado(monkeypatch):
    """Antes reasignaba icono+titulo cada 2 s: cada asignacion re-dockaba en X."""
    from club_autotalplay import tray

    states = [{"online": True}] * 3 + [{"online": False}] * 2 + [{"online": True}]
    sets = []

    class FakeIcon:
        def __setattr__(self, k, v):
            sets.append(k)

    app = tray.TrayApp()
    app._icon = FakeIcon()
    it = iter(states)

    def load_state():
        try:
            return next(it)
        except StopIteration:
            app._stop.set()
            return states[-1]

    monkeypatch.setattr(tray.core, "load_state", load_state)
    monkeypatch.setattr(tray.Image, "open", lambda p: p)
    monkeypatch.setattr(app._stop, "wait", lambda t: None)
    app._watcher_thread()
    # 3 cambios reales (online -> offline -> online), 2 asignaciones cada uno
    assert sets == ["icon", "title"] * 3


# ---------------------------------------------------------------------------
# auditoria 2026-12-11: portal 5xx, subred 10.16/16, nmcli up acotado
# ---------------------------------------------------------------------------

def _captive_5xx(monkeypatch, bring):
    monkeypatch.setattr(core, "probe", lambda: ("captive", CAPTIVE_LOC))
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    monkeypatch.setattr(core, "current_bssid", lambda: None)
    monkeypatch.setattr(core, "check_params_binding", lambda p: core.BIND_OK)
    monkeypatch.setattr(core, "grant_session", lambda p: core.PORTAL_DOWN)
    monkeypatch.setattr(core, "maybe_autocapture", lambda tag="captive": None)
    monkeypatch.setattr(core, "save_state", lambda s: None)
    monkeypatch.setattr(core, "wifi_connected", lambda: True)
    monkeypatch.setattr(core, "bring_up_wifi", bring)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)


def test_portal_5xx_no_rebotea_y_hace_backoff(monkeypatch):
    def no_bounce():
        raise AssertionError("un 5xx del portal no se arregla re-boteando el WiFi")

    _captive_5xx(monkeypatch, no_bounce)
    state = _fresh_state()
    assert core.cycle(state) == "portal-down"
    assert state["portal_backoff"] == core.PORTAL_BACKOFF_START
    assert state["fail_streak"] == 0
    # el siguiente ciclo, dentro de la espera, no manda POST
    monkeypatch.setattr(core, "grant_session",
                        lambda p: (_ for _ in ()).throw(AssertionError("POST en backoff")))
    assert core.cycle(state) == "portal-backoff"


def test_portal_5xx_backoff_exponencial_con_tope(monkeypatch):
    _captive_5xx(monkeypatch, lambda: True)
    state = _fresh_state()
    esperas = []
    for _ in range(6):
        state.pop("portal_down_until", None)  # simula que vencio la espera
        state["last_grant_attempt"] = ""      # sin cooldown de grant
        assert core.cycle(state) == "portal-down"
        esperas.append(state["portal_backoff"])
    assert esperas == [10, 20, 40, 60, 60, 60]


def test_portal_vuelve_limpia_backoff(monkeypatch):
    _captive_5xx(monkeypatch, lambda: True)
    monkeypatch.setattr(core, "handle_captive", lambda loc, s: True)
    state = _fresh_state(portal_backoff=40, portal_down_until="2000-01-01T00:00:00+00:00")
    assert core.cycle(state) == "granted"
    assert "portal_backoff" not in state and "portal_down_until" not in state


def test_subred_10_16_es_club(monkeypatch):
    """AP Club 28:6e:da:* dio 10.16.185.x (log 2026-12-08 19:37)."""
    monkeypatch.delenv(core.ALLOWED_SUBNETS_ENV, raising=False)
    assert core._ip_allowed("10.16.185.42")
    assert core._ip_allowed("10.149.223.201")
    assert not core._ip_allowed("192.168.0.10")


def test_nmcli_up_timeout_no_lanza(monkeypatch):
    """Antes: TimeoutExpired a los 45 s -> 'ciclo exception' (2026-12-08 19:38)."""
    import subprocess

    def boom(cmd, timeout=15):
        assert "--wait" in cmd
        assert timeout <= core.NMCLI_UP_WAIT + 5
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(core, "_run", boom)
    r = core._nmcli_connection_up()
    assert r.returncode != 0


@pytest.mark.parametrize("code", [50, 100])
def test_club_sin_enlace_recupera_sin_esperar_dns(monkeypatch, tmp_path, code):
    """Reproduce las 00:31. NM conserva perfil de Club pero iw ya no ve enlace."""
    from club_autotalplay import daemon, nm_channel

    monkeypatch.setattr(core, "IS_WINDOWS", False)
    _hotspot_state(tmp_path, monkeypatch)
    clock = [1000000.0]
    monkeypatch.setattr(core.time, "time", lambda: clock[0])
    monkeypatch.setattr(core, "current_ssid", lambda: core.SSID)
    mac = "48:4C:29:11:22:36"
    activated = []

    def read(cmd, timeout=15):
        if cmd == ["iw", "dev", "wlo1", "link"]:
            out = "Not connected.\n"
        elif "GENERAL.STATE,GENERAL.CON-PATH" in cmd:
            out = f"{code} (config)\n/org/freedesktop/NetworkManager/ActiveConnection/9\n"
        elif "GENERAL.STATE" in cmd:
            out = f"{100 if activated else code} (state)\n"
        elif "list" in cmd:
            out = f"36:88:48:4C:29:11:22:33:{core.SSID}\n5:52:{mac}:{core.SSID}\n"
        else:
            assert "connection.uuid" in cmd
            out = "original\n"
        return CompletedProcess(cmd, 0, out, "")

    def activate(uid, ssid, dev, channel, target, still_safe, timeout):
        assert still_safe()
        activated.append((dev, channel, target))
        return True

    monkeypatch.setattr(core, "_run", read)
    monkeypatch.setattr(nm_channel, "activate", activate)
    monkeypatch.setattr(core, "current_bssid", lambda: mac.lower() if activated else None)
    monkeypatch.setattr(core, "probe", lambda: ("online", None) if activated
                        else pytest.fail("no repetir DNS con la STA sin asociar"))
    for _ in range(2):
        assert daemon.run_once() == "hotspot-wait"
        assert core.load_state()["probe"] == "down"
        assert not activated
        clock[0] += 5
    assert daemon.run_once() == "online"
    assert activated == [("wlo1", "5", mac)]
    assert "hotspot_pending" not in core.load_state()


@pytest.mark.parametrize("change", ["otra-red", "dhcp", "asociado", "otro-intento", "sin-iw"])
def test_espera_cancelada_si_cambia_el_enlace(monkeypatch, tmp_path, change):
    from club_autotalplay import nm_channel
    monkeypatch.setattr(core, "IS_WINDOWS", False)
    _hotspot_state(tmp_path, monkeypatch)
    changed = [False]
    monkeypatch.setattr(core, "current_ssid", lambda: "TP-Link" if changed[0] and
                        change == "otra-red" else core.SSID)
    monkeypatch.setattr(core, "_same_channel_ap", lambda *_: "48:4C:29:11:22:36")

    def read(cmd, timeout=15):
        if cmd[0] == "iw":
            if changed[0] and change == "sin-iw":
                raise TimeoutExpired(cmd, timeout)
            return CompletedProcess(cmd, 0, "Connected to AP" if changed[0] and
                                    change == "asociado" else "Not connected.")
        if "connection.uuid" in cmd:
            return CompletedProcess(cmd, 0, "original")
        assert "GENERAL.STATE,GENERAL.CON-PATH" in cmd
        code = 70 if changed[0] and change == "dhcp" else 50
        idx = 10 if changed[0] and change == "otro-intento" else 9
        return CompletedProcess(cmd, 0, f"{code}\n/org/freedesktop/NetworkManager/ActiveConnection/{idx}")

    def activate(uid, ssid, dev, channel, target, still_safe, timeout):
        changed[0] = True
        assert not still_safe()
        return False

    monkeypatch.setattr(core, "_run", read)
    monkeypatch.setattr(nm_channel, "activate", activate)
    state = _fresh_state()
    assert core._shared_link_wait(state)
    state["hotspot_pending"]["since"] -= 11
    assert core._shared_link_wait(state)
    assert changed[0]


@pytest.mark.parametrize("events,carrier,expected", [
    ({}, "1", 20),                       # enlace estable
    ({6: 2}, "1", 10),                   # vuelve durante la espera
    ({6: 2, 8: 3}, "1", 12),             # roaming sucesivo
    ({6: 2}, "0", 20),                   # volvio a perder enlace
    ({6: 2, 7: None}, "1", 20),          # desaparece la interfaz
    ({19: 2}, "1", 20),                  # no retrasar el sondeo normal
])
def test_espera_reasociacion_linux(monkeypatch, events, carrier, expected):
    from io import StringIO
    from club_autotalplay import daemon

    elapsed = 0
    count = 1

    def sleep(step):
        nonlocal elapsed, count
        elapsed += step
        count = events.get(elapsed, count)

    def read_sysfs(path, encoding):
        assert path.startswith("/sys/class/net/wlo1/")
        if count is None:
            raise FileNotFoundError
        return StringIO(carrier if path.endswith("/carrier") else str(count))

    monkeypatch.setattr(daemon, "open", read_sysfs, raising=False)
    monkeypatch.setattr(daemon.time, "sleep", sleep)
    daemon._wait_for_poll(20, {"flag": False}, "wlo1")
    assert elapsed == expected


def test_espera_sin_interfaz_respeta_parada(monkeypatch):
    from club_autotalplay import daemon

    stopping = {"flag": False}
    steps = []

    def stop(step):
        steps.append(step)
        stopping["flag"] = True

    monkeypatch.setattr(daemon.time, "sleep", stop)
    daemon._wait_for_poll(20, stopping)
    assert steps == [0.5]
