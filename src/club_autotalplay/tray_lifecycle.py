"""Maquina de estados y abstracciones base del subsistema de bandeja.

Separa el ciclo de vida de la bandeja (TrayLifecycle / TrayBackend) del
ciclo de vida del daemon de reconexion WiFi para garantizar:
  1. Un unico backend activo por instancia.
  2. Ningun callback opera sobre recursos retirados o destruidos.
  3. Transiciones atomicas, idempotentes y auditables.
  4. Errores en la bandeja nunca bloquean la reconexion ni el cierre.
"""
from __future__ import annotations

import abc
import collections
import dataclasses
import enum
import logging
import threading
import time
from typing import Callable, Deque, Dict, FrozenSet, List, Optional, Sequence, Tuple

log = logging.getLogger("club_autotalplay.tray.lifecycle")


class TrayState(enum.Enum):
    """Estados explicitos del ciclo de vida de la bandeja."""

    UNINITIALIZED = "UNINITIALIZED"
    STARTING = "STARTING"
    ACTIVE = "ACTIVE"
    WITHDRAWING = "WITHDRAWING"
    SUSPENDED = "SUSPENDED"
    RECOVERING = "RECOVERING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


# Transiciones permitidas: STOPPED es terminal para la instancia del backend.
_ALLOWED_TRANSITIONS: Dict[TrayState, FrozenSet[TrayState]] = {
    TrayState.UNINITIALIZED: frozenset({
        TrayState.STARTING,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.STARTING: frozenset({
        TrayState.ACTIVE,
        TrayState.SUSPENDED,
        TrayState.WITHDRAWING,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.ACTIVE: frozenset({
        TrayState.WITHDRAWING,
        TrayState.SUSPENDED,
        TrayState.RECOVERING,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.WITHDRAWING: frozenset({
        TrayState.SUSPENDED,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.SUSPENDED: frozenset({
        TrayState.RECOVERING,
        TrayState.ACTIVE,
        TrayState.WITHDRAWING,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.RECOVERING: frozenset({
        TrayState.ACTIVE,
        TrayState.WITHDRAWING,
        TrayState.SUSPENDED,
        TrayState.STOPPED,
        TrayState.FAILED,
    }),
    TrayState.FAILED: frozenset({
        TrayState.RECOVERING,
        TrayState.STARTING,
        TrayState.STOPPED,
    }),
    TrayState.STOPPED: frozenset(),
}

_GENERATION_BUMP_STATES = frozenset({
    TrayState.STARTING,
    TrayState.WITHDRAWING,
    TrayState.SUSPENDED,
    TrayState.RECOVERING,
    TrayState.STOPPED,
    TrayState.FAILED,
})


@dataclasses.dataclass(frozen=True)
class StateTransition:
    """Registro inmutable de una transicion de estado."""

    timestamp: float
    previous: TrayState
    current: TrayState
    generation: int
    reason: str = ""


class TrayLifecycle:
    """Maquina de estados thread-safe con generacion monotona.

    Cada transicion de retirada/suspension/parada/recuperacion incrementa
    `generation`, permitiendo que callbacks tardios detecten instantaneamente
    que pertenecen a una epoca obsoleta y se descarten sin tocar recursos.
    """

    def __init__(self, backend_name: str = "unknown", history_limit: int = 128):
        self._backend_name = backend_name
        self._lock = threading.RLock()
        self._state = TrayState.UNINITIALIZED
        self._generation = 0
        self._history: Deque[StateTransition] = collections.deque(maxlen=history_limit)

    @property
    def state(self) -> TrayState:
        with self._lock:
            return self._state

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def history(self) -> Tuple[StateTransition, ...]:
        with self._lock:
            return tuple(self._history)

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._state is TrayState.ACTIVE

    @property
    def is_terminal(self) -> bool:
        with self._lock:
            return self._state is TrayState.STOPPED

    @property
    def allows_updates(self) -> bool:
        """Solo se aplican actualizaciones visuales cuando el backend esta ACTIVE."""
        with self._lock:
            return self._state is TrayState.ACTIVE

    @property
    def allows_callbacks(self) -> bool:
        """Los callbacks de usuario/eventos solo son validos en estados operativos."""
        with self._lock:
            return self._state in (
                TrayState.STARTING,
                TrayState.ACTIVE,
                TrayState.RECOVERING,
            )

    def is_generation_current(self, expected_generation: int) -> bool:
        with self._lock:
            return (
                self._generation == expected_generation
                and self._state is not TrayState.STOPPED
            )

    def can_transition(self, target: TrayState) -> bool:
        with self._lock:
            if target is self._state:
                return True
            return target in _ALLOWED_TRANSITIONS[self._state]

    def transition(self, target: TrayState, reason: str = "") -> bool:
        """Intenta transicionar a `target`.

        - Si ya esta en `target`, retorna False sin error (idempotente).
        - Si la transicion es invalida (p. ej. salir de STOPPED), retorna False
          y registra un aviso de depuracion sin lanzar excepciones.
        - Si transiciona, actualiza el estado, incrementa `generation` cuando
          corresponde y registra el evento.
        """
        with self._lock:
            prev = self._state
            if prev is target:
                return False
            if target not in _ALLOWED_TRANSITIONS[prev]:
                log.debug(
                    "tray[%s]: transicion ignorada %s -> %s (%s)",
                    self._backend_name,
                    prev.value,
                    target.value,
                    reason or "-",
                )
                return False
            self._state = target
            if target in _GENERATION_BUMP_STATES:
                self._generation += 1
            entry = StateTransition(
                timestamp=time.monotonic(),
                previous=prev,
                current=target,
                generation=self._generation,
                reason=reason,
            )
            self._history.append(entry)
            log.info(
                "tray[%s]: %s -> %s%s",
                self._backend_name,
                prev.value,
                target.value,
                f" ({reason})" if reason else "",
            )
            return True

    def mark_failed(self, reason: str = "") -> bool:
        return self.transition(TrayState.FAILED, reason=reason)

    def mark_stopped(self, reason: str = "") -> bool:
        return self.transition(TrayState.STOPPED, reason=reason)


@dataclasses.dataclass(frozen=True)
class MenuEntry:
    """Elemento de menu agnostico del backend."""

    id: str
    label: str = ""
    callback: Optional[Callable[[], None]] = None
    default: bool = False
    separator: bool = False
    enabled: bool = True


@dataclasses.dataclass(frozen=True)
class TraySnapshot:
    """Instantanea inmutable del estado visual de la bandeja."""

    state_name: str
    title: str
    icon_path: str


class TrayBackendError(RuntimeError):
    """Error operativo del subsistema de bandeja."""


class TrayBackendUnavailableError(TrayBackendError):
    """Ningun backend compatible esta disponible en este entorno."""


class TrayBackend(abc.ABC):
    """Interfaz comun que implementan todos los backends de bandeja."""

    name: str = "base"
    supports_menu: bool = True

    def __init__(self) -> None:
        self._lifecycle = TrayLifecycle(backend_name=self.name)
        self._state_lock = threading.RLock()
        self._latest_snapshot: Optional[TraySnapshot] = None
        self._menu: Tuple[MenuEntry, ...] = ()

    @property
    def lifecycle(self) -> TrayLifecycle:
        return self._lifecycle

    @property
    def state(self) -> TrayState:
        return self._lifecycle.state

    @property
    def latest_snapshot(self) -> Optional[TraySnapshot]:
        with self._state_lock:
            return self._latest_snapshot

    @abc.abstractmethod
    def start(self, initial: TraySnapshot, menu: Sequence[MenuEntry]) -> None:
        """Inicializa recursos del backend (debe rechazar doble inicializacion)."""

    @abc.abstractmethod
    def run_loop(self) -> None:
        """Ejecuta el bucle de eventos del backend hasta `stop()`."""

    @abc.abstractmethod
    def update(self, snapshot: TraySnapshot) -> bool:
        """Actualiza icono y titulo. Devuelve True si se aplico o encolo."""

    @abc.abstractmethod
    def suspend(self, reason: str = "") -> None:
        """Retira el icono sin bloquear (idempotente)."""

    @abc.abstractmethod
    def recover(self, reason: str = "") -> bool:
        """Intenta recuperar el icono tras suspension o fallo (idempotente)."""

    @abc.abstractmethod
    def stop(self, reason: str = "") -> None:
        """Detiene el backend y libera todos sus recursos (idempotente)."""
