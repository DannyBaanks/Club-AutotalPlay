"""Aisla cada test del estado real del usuario.

Sin esto, un test que llama a `daemon.run()` dispara `setup_logging()` sobre
el LOG_PATH real y, desde ahi, el resto de la suite escribe lineas falsas
(`https://x/?nada=1`, grants mockeados) en ~/.local/state/club-autotalplay/
watchdog.log — el mismo log que se usa como evidencia de cortes reales.
"""
from __future__ import annotations

import logging
import os

import pytest

from club_autotalplay import core


@pytest.fixture(autouse=True)
def _rutas_aisladas(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(core, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(core, "STATE_PATH", os.path.join(state_dir, "state.json"))
    monkeypatch.setattr(core, "LOG_PATH", os.path.join(state_dir, "watchdog.log"))
    # Sin esto, en una maquina CON hotspot activo (wifihost) los tests de
    # bring_up_wifi verian hotspot_active()=True y el interlock cambiaria el
    # camino esperado. Apuntamos a una ruta inexistente: sin hotspot.
    monkeypatch.setattr(core, "HOTSPOT_STATE_PATH", str(tmp_path / "no-hotspot" / "state"))
    monkeypatch.setattr(core, "HOTSPOT_AP_PATH", str(tmp_path / "ap0"))
    monkeypatch.delenv(core.INTERLOCK_ENV, raising=False)
    logger = logging.getLogger("club_autotalplay")
    previos = list(logger.handlers)
    yield
    # setup_logging es idempotente por handlers: quitar los que agrego el
    # test para que el siguiente no herede un handler a otra ruta.
    for h in list(logger.handlers):
        if h not in previos:
            logger.removeHandler(h)
            h.close()


@pytest.fixture(autouse=True)
def _identidad_de_prueba(monkeypatch):
    """Identidad local fija y red neutra para toda la suite.

    El binding del grant se prueba de verdad: estos valores coinciden con
    CAPTIVE_LOC/PORTAL_PARAMS. Los tests de seguridad sobreescriben
    `_local_identity`/`current_bssid` cuando necesitan otro escenario.
    """
    monkeypatch.setattr(core, "DEV", None)
    monkeypatch.setattr(
        core, "_local_identity", lambda: ("10.149.222.166", "50:2e:91:a1:f8:e4")
    )
    monkeypatch.setattr(core, "current_bssid", lambda: None)
    monkeypatch.setattr(core, "_tls_probe", lambda: True)
    for name in (
        core.REQUIRE_KNOWN_OUI_ENV,
        core.ALLOWED_OUIS_ENV,
        core.ALLOWED_SUBNETS_ENV,
        "CLUB_ALLOW_UNKNOWN_BSSID",
    ):
        monkeypatch.delenv(name, raising=False)
