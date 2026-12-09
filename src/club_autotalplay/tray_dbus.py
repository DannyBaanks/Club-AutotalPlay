"""Cliente/servidor D-Bus minimo en Python puro (solo stdlib).

Implementa el protocolo binario D-Bus v1 sobre sockets Unix (`AF_UNIX`) con
autenticacion SASL `EXTERNAL` para hablar nativamente con
`org.kde.StatusNotifierWatcher` y exportar `org.kde.StatusNotifierItem` +
`com.canonical.dbusmenu` sin depender de PyGObject, GTK ni X11.

Esto resuelve la portabilidad del AppImage y del `.venv`: el mismo codigo
funciona identico en desarrollo, en tests y dentro del AppImage empaquetado.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import socket
import struct
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("club_autotalplay.tray.dbus")

# Tipos de mensaje D-Bus (spec section "Message Format")
MSG_INVALID = 0
MSG_METHOD_CALL = 1
MSG_METHOD_RETURN = 2
MSG_ERROR = 3
MSG_SIGNAL = 4

# Flags de mensaje
FLAG_NO_REPLY_EXPECTED = 0x01
FLAG_NO_AUTO_START = 0x02

# Codigos de header field
HDR_PATH = 1
HDR_INTERFACE = 2
HDR_MEMBER = 3
HDR_ERROR_NAME = 4
HDR_REPLY_SERIAL = 5
HDR_DESTINATION = 6
HDR_SENDER = 7
HDR_SIGNATURE = 8

_HDR_SIGNATURES: Dict[int, str] = {
    HDR_PATH: "o",
    HDR_INTERFACE: "s",
    HDR_MEMBER: "s",
    HDR_ERROR_NAME: "s",
    HDR_REPLY_SERIAL: "u",
    HDR_DESTINATION: "s",
    HDR_SENDER: "s",
    HDR_SIGNATURE: "g",
}

_BASIC_ALIGN: Dict[str, int] = {
    "y": 1,
    "b": 4,
    "n": 2,
    "q": 2,
    "i": 4,
    "u": 4,
    "x": 8,
    "t": 8,
    "d": 8,
    "s": 4,
    "o": 4,
    "g": 1,
    "v": 1,
    "h": 4,
}


class DBusError(RuntimeError):
    """Error del transporte o protocolo D-Bus."""


class DBusRemoteError(DBusError):
    """Respuesta de error remoto D-Bus (`MSG_ERROR`)."""

    def __init__(self, error_name: str, message: str = ""):
        self.error_name = error_name
        self.remote_message = message
        super().__init__(f"{error_name}: {message}" if message else error_name)


@dataclasses.dataclass(frozen=True)
class Variant:
    """Valor tipado para campos D-Bus de firma `v`."""

    signature: str
    value: Any


@dataclasses.dataclass
class DBusMessage:
    """Representacion estructurada de un mensaje D-Bus."""

    msg_type: int
    flags: int = 0
    serial: int = 0
    path: Optional[str] = None
    interface: Optional[str] = None
    member: Optional[str] = None
    error_name: Optional[str] = None
    reply_serial: Optional[int] = None
    destination: Optional[str] = None
    sender: Optional[str] = None
    signature: str = ""
    body: Tuple[Any, ...] = ()


# ---------------------------------------------------------------------------
# Parser de firmas D-Bus
# ---------------------------------------------------------------------------


def split_signature(sig: str) -> List[str]:
    """Divide una firma D-Bus en la lista de tipos completos de primer nivel."""
    result: List[str] = []
    i = 0
    n = len(sig)
    while i < n:
        start = i
        ch = sig[i]
        if ch == "a":
            i += 1
            if i >= n:
                raise DBusError(f"firma incompleta tras 'a': {sig!r}")
            elem = _consume_complete_type(sig, i)
            i = elem
            result.append(sig[start:i])
        elif ch in ("(", "{"):
            i = _consume_complete_type(sig, i)
            result.append(sig[start:i])
        else:
            i += 1
            result.append(ch)
    return result


def _consume_complete_type(sig: str, pos: int) -> int:
    n = len(sig)
    if pos >= n:
        raise DBusError(f"firma truncada en {pos}: {sig!r}")
    ch = sig[pos]
    if ch == "a":
        return _consume_complete_type(sig, pos + 1)
    if ch in ("(", "{"):
        close = ")" if ch == "(" else "}"
        depth = 1
        i = pos + 1
        while i < n and depth > 0:
            if sig[i] == ch:
                depth += 1
            elif sig[i] == close:
                depth -= 1
            i += 1
        if depth != 0:
            raise DBusError(f"firma desbalanceada: {sig!r}")
        return i
    return pos + 1


def _alignment_of(dtype: str) -> int:
    if not dtype:
        return 1
    first = dtype[0]
    if first == "a":
        return 4
    if first in ("(", "{"):
        return 8
    return _BASIC_ALIGN.get(first, 1)


# ---------------------------------------------------------------------------
# Marshalling (siempre little-endian 'l')
# ---------------------------------------------------------------------------


def _pad(buf: bytearray, align: int) -> None:
    rem = len(buf) % align
    if rem:
        buf.extend(b"\x00" * (align - rem))


def _marshal_one(buf: bytearray, dtype: str, value: Any) -> None:
    if dtype == "y":
        buf.append(int(value) & 0xFF)
    elif dtype == "b":
        _pad(buf, 4)
        buf.extend(struct.pack("<I", 1 if value else 0))
    elif dtype == "n":
        _pad(buf, 2)
        buf.extend(struct.pack("<h", int(value)))
    elif dtype == "q":
        _pad(buf, 2)
        buf.extend(struct.pack("<H", int(value)))
    elif dtype == "i":
        _pad(buf, 4)
        buf.extend(struct.pack("<i", int(value)))
    elif dtype in ("u", "h"):
        _pad(buf, 4)
        buf.extend(struct.pack("<I", int(value)))
    elif dtype == "x":
        _pad(buf, 8)
        buf.extend(struct.pack("<q", int(value)))
    elif dtype == "t":
        _pad(buf, 8)
        buf.extend(struct.pack("<Q", int(value)))
    elif dtype == "d":
        _pad(buf, 8)
        buf.extend(struct.pack("<d", float(value)))
    elif dtype in ("s", "o"):
        _pad(buf, 4)
        raw = str(value).encode("utf-8")
        buf.extend(struct.pack("<I", len(raw)))
        buf.extend(raw)
        buf.append(0)
    elif dtype == "g":
        raw = str(value).encode("ascii")
        if len(raw) > 255:
            raise DBusError(f"firma demasiado larga: {value!r}")
        buf.append(len(raw))
        buf.extend(raw)
        buf.append(0)
    elif dtype == "v":
        if not isinstance(value, Variant):
            raise DBusError(f"se esperaba Variant para 'v', llego {type(value).__name__}")
        _marshal_one(buf, "g", value.signature)
        _marshal_one(buf, value.signature, value.value)
    elif dtype.startswith("a"):
        elem_type = dtype[1:]
        _pad(buf, 4)
        len_pos = len(buf)
        buf.extend(b"\x00\x00\x00\x00")
        elem_align = _alignment_of(elem_type)
        # Regla D-Bus: alinear al elemento incluso si el array esta vacio.
        _pad(buf, elem_align)
        data_start = len(buf)
        if elem_type == "y" and isinstance(value, (bytes, bytearray, memoryview)):
            buf.extend(value)
        elif elem_type.startswith("{") and isinstance(value, dict):
            for k, v in value.items():
                _marshal_one(buf, elem_type, (k, v))
        else:
            for item in value:
                _marshal_one(buf, elem_type, item)
        array_len = len(buf) - data_start
        struct.pack_into("<I", buf, len_pos, array_len)
    elif dtype.startswith("(") and dtype.endswith(")"):
        _pad(buf, 8)
        fields = split_signature(dtype[1:-1])
        if len(fields) != len(value):
            raise DBusError(
                f"struct {dtype} esperaba {len(fields)} campos, recibio {len(value)}"
            )
        for ft, fv in zip(fields, value):
            _marshal_one(buf, ft, fv)
    elif dtype.startswith("{") and dtype.endswith("}"):
        _pad(buf, 8)
        fields = split_signature(dtype[1:-1])
        if len(fields) != 2:
            raise DBusError(f"dict entry invalido: {dtype}")
        _marshal_one(buf, fields[0], value[0])
        _marshal_one(buf, fields[1], value[1])
    else:
        raise DBusError(f"tipo D-Bus no soportado: {dtype!r}")


def marshal_body(signature: str, values: Sequence[Any]) -> bytes:
    if not signature:
        return b""
    types = split_signature(signature)
    if len(types) != len(values):
        raise DBusError(
            f"firma {signature!r} esperaba {len(types)} valores, recibio {len(values)}"
        )
    buf = bytearray()
    for dtype, val in zip(types, values):
        _marshal_one(buf, dtype, val)
    return bytes(buf)


def marshal_message(msg: DBusMessage) -> bytes:
    """Serializa un `DBusMessage` completo en formato binario D-Bus v1."""
    body_bytes = marshal_body(msg.signature, msg.body) if msg.signature else b""

    fields: List[Tuple[int, Variant]] = []
    field_map = (
        (HDR_PATH, msg.path),
        (HDR_INTERFACE, msg.interface),
        (HDR_MEMBER, msg.member),
        (HDR_ERROR_NAME, msg.error_name),
        (HDR_REPLY_SERIAL, msg.reply_serial),
        (HDR_DESTINATION, msg.destination),
        (HDR_SENDER, msg.sender),
        (HDR_SIGNATURE, msg.signature or None),
    )
    for code, val in field_map:
        if val is not None:
            fields.append((code, Variant(_HDR_SIGNATURES[code], val)))

    header = bytearray(
        struct.pack(
            "<BBBBII",
            ord("l"),
            msg.msg_type,
            msg.flags,
            1,
            len(body_bytes),
            msg.serial,
        )
    )
    _marshal_one(header, "a(yv)", fields)
    _pad(header, 8)
    header.extend(body_bytes)
    return bytes(header)


# ---------------------------------------------------------------------------
# Unmarshalling (little-endian 'l' y big-endian 'B')
# ---------------------------------------------------------------------------


class _Reader:
    __slots__ = ("data", "pos", "endian")

    def __init__(self, data: bytes, pos: int = 0, endian: str = "<"):
        self.data = data
        self.pos = pos
        self.endian = endian

    def align(self, n: int) -> None:
        rem = self.pos % n
        if rem:
            self.pos += n - rem

    def read_struct(self, fmt: str) -> Tuple[Any, ...]:
        full = self.endian + fmt
        size = struct.calcsize(full)
        if self.pos + size > len(self.data):
            raise DBusError("mensaje D-Bus truncado")
        vals = struct.unpack_from(full, self.data, self.pos)
        self.pos += size
        return vals

    def read_one(self, dtype: str) -> Any:
        if dtype == "y":
            if self.pos >= len(self.data):
                raise DBusError("mensaje D-Bus truncado en byte")
            val = self.data[self.pos]
            self.pos += 1
            return val
        if dtype == "b":
            self.align(4)
            return bool(self.read_struct("I")[0])
        if dtype == "n":
            self.align(2)
            return self.read_struct("h")[0]
        if dtype == "q":
            self.align(2)
            return self.read_struct("H")[0]
        if dtype == "i":
            self.align(4)
            return self.read_struct("i")[0]
        if dtype in ("u", "h"):
            self.align(4)
            return self.read_struct("I")[0]
        if dtype == "x":
            self.align(8)
            return self.read_struct("q")[0]
        if dtype == "t":
            self.align(8)
            return self.read_struct("Q")[0]
        if dtype == "d":
            self.align(8)
            return self.read_struct("d")[0]
        if dtype in ("s", "o"):
            self.align(4)
            slen = self.read_struct("I")[0]
            end = self.pos + slen
            if end >= len(self.data):
                raise DBusError("string D-Bus truncada")
            val = self.data[self.pos:end].decode("utf-8", errors="replace")
            self.pos = end + 1  # NUL terminator
            return val
        if dtype == "g":
            if self.pos >= len(self.data):
                raise DBusError("firma D-Bus truncada")
            slen = self.data[self.pos]
            self.pos += 1
            end = self.pos + slen
            if end >= len(self.data):
                raise DBusError("firma D-Bus truncada")
            val = self.data[self.pos:end].decode("ascii")
            self.pos = end + 1
            return val
        if dtype == "v":
            vsig = self.read_one("g")
            vval = self.read_one(vsig)
            return Variant(vsig, vval)
        if dtype.startswith("a"):
            elem_type = dtype[1:]
            self.align(4)
            alen = self.read_struct("I")[0]
            self.align(_alignment_of(elem_type))
            end = self.pos + alen
            if end > len(self.data):
                raise DBusError("array D-Bus truncado")
            if elem_type == "y":
                raw = self.data[self.pos:end]
                self.pos = end
                return raw
            if elem_type.startswith("{"):
                out_dict: Dict[Any, Any] = {}
                while self.pos < end:
                    k, v = self.read_one(elem_type)
                    out_dict[k] = v
                return out_dict
            items: List[Any] = []
            while self.pos < end:
                items.append(self.read_one(elem_type))
            return items
        if dtype.startswith("(") and dtype.endswith(")"):
            self.align(8)
            return tuple(self.read_one(ft) for ft in split_signature(dtype[1:-1]))
        if dtype.startswith("{") and dtype.endswith("}"):
            self.align(8)
            ft = split_signature(dtype[1:-1])
            return (self.read_one(ft[0]), self.read_one(ft[1]))
        raise DBusError(f"tipo D-Bus desconocido: {dtype!r}")


def unmarshal_message(raw: bytes) -> DBusMessage:
    """Deserializa un frame completo de mensaje D-Bus."""
    if len(raw) < 16:
        raise DBusError("frame D-Bus demasiado corto")
    endian_byte = chr(raw[0])
    if endian_byte == "l":
        endian = "<"
    elif endian_byte == "B":
        endian = ">"
    else:
        raise DBusError(f"endianness D-Bus invalido: {endian_byte!r}")

    msg_type, flags, version, body_len, serial = struct.unpack_from(
        endian + "BBBII", raw, 1
    )
    if version != 1:
        raise DBusError(f"version D-Bus no soportada: {version}")

    reader = _Reader(raw, pos=12, endian=endian)
    header_fields = reader.read_one("a(yv)")
    reader.align(8)

    msg = DBusMessage(msg_type=msg_type, flags=flags, serial=serial)
    for code, var in header_fields:
        val = var.value if isinstance(var, Variant) else var
        if code == HDR_PATH:
            msg.path = val
        elif code == HDR_INTERFACE:
            msg.interface = val
        elif code == HDR_MEMBER:
            msg.member = val
        elif code == HDR_ERROR_NAME:
            msg.error_name = val
        elif code == HDR_REPLY_SERIAL:
            msg.reply_serial = val
        elif code == HDR_DESTINATION:
            msg.destination = val
        elif code == HDR_SENDER:
            msg.sender = val
        elif code == HDR_SIGNATURE:
            msg.signature = val

    if body_len and msg.signature:
        body_reader = _Reader(raw[reader.pos:reader.pos + body_len], pos=0, endian=endian)
        msg.body = tuple(
            body_reader.read_one(ft) for ft in split_signature(msg.signature)
        )
    return msg


def frame_length(buf: bytes) -> Optional[int]:
    """Devuelve la longitud total del primer mensaje en `buf`, o None si falta."""
    if len(buf) < 16:
        return None
    endian = "<" if buf[0] == ord("l") else ">" if buf[0] == ord("B") else None
    if endian is None:
        raise DBusError(f"byte endian invalido en stream D-Bus: {buf[0]!r}")
    body_len, = struct.unpack_from(endian + "I", buf, 4)
    fields_len, = struct.unpack_from(endian + "I", buf, 12)
    header_unpadded = 16 + fields_len
    pad = (8 - (header_unpadded % 8)) % 8
    total = header_unpadded + pad + body_len
    if len(buf) < total:
        return None
    return total


# ---------------------------------------------------------------------------
# Resolucion de direcciones Unix D-Bus
# ---------------------------------------------------------------------------


def parse_unix_bus_address(address: str) -> Optional[str]:
    """Convierte `unix:path=...` o `unix:abstract=...` en target de `socket.connect`."""
    if not address:
        return None
    for entry in address.split(";"):
        entry = entry.strip()
        if not entry.startswith("unix:"):
            continue
        params = entry[5:].split(",")
        kv: Dict[str, str] = {}
        for part in params:
            if "=" in part:
                k, v = part.split("=", 1)
                kv[k.strip()] = urllib.parse.unquote(v.strip())
        if "path" in kv:
            return kv["path"]
        if "abstract" in kv:
            return "\x00" + kv["abstract"]
    return None


def resolve_session_bus_address(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Resuelve la direccion del session bus sin inventar rutas si hay env explicita."""
    mapping = os.environ if env is None else env
    explicit = mapping.get("DBUS_SESSION_BUS_ADDRESS")
    if explicit:
        return explicit
    if not hasattr(os, "getuid"):
        return None
    runtime_dir = mapping.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    candidate = os.path.join(runtime_dir, "bus")
    if os.path.exists(candidate):
        return f"unix:path={candidate}"
    return None


def resolve_system_bus_address(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    mapping = os.environ if env is None else env
    explicit = mapping.get("DBUS_SYSTEM_BUS_ADDRESS")
    if explicit:
        return explicit
    default_sock = "/run/dbus/system_bus_socket"
    if os.path.exists(default_sock):
        return f"unix:path={default_sock}"
    return None


# ---------------------------------------------------------------------------
# Conexion D-Bus sobre Unix socket (o socket inyectado para tests)
# ---------------------------------------------------------------------------


class DBusConnection:
    """Conexion D-Bus v1 con framing no bloqueante y llamadas con timeout."""

    def __init__(
        self,
        address: Optional[str] = None,
        sock: Optional[socket.socket] = None,
        timeout: float = 2.0,
    ) -> None:
        self._address = address
        self._sock = sock
        self._timeout = timeout
        self._serial = 0
        self._rx_buf = bytearray()
        self._pending_incoming: List[DBusMessage] = []
        self._unique_name: Optional[str] = None
        self._closed = False
        self._eof = False

    @property
    def unique_name(self) -> Optional[str]:
        return self._unique_name

    @property
    def closed(self) -> bool:
        return self._closed or self._sock is None

    def fileno(self) -> int:
        if self._sock is None:
            raise DBusError("conexion D-Bus no inicializada")
        return self._sock.fileno()

    def next_serial(self) -> int:
        self._serial += 1
        return self._serial

    def connect(self, authenticate: bool = True) -> str:
        """Abre la conexion (si no se inyecto socket), autentica SASL y envia Hello."""
        if self._sock is None:
            target = parse_unix_bus_address(self._address or "")
            if not target:
                raise DBusError(f"direccion D-Bus no soportada: {self._address!r}")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self._timeout)
            try:
                sock.connect(target)
            except OSError as exc:
                sock.close()
                raise DBusError(f"no pude conectar a D-Bus ({target}): {exc}") from exc
            self._sock = sock
        else:
            self._sock.settimeout(self._timeout)

        if authenticate:
            self._sasl_external_auth()

        reply = self.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="Hello",
            timeout=self._timeout,
        )
        if not reply.body or not isinstance(reply.body[0], str):
            raise DBusError("Hello no devolvio nombre unico de bus")
        self._unique_name = reply.body[0]
        return self._unique_name

    def _sasl_external_auth(self) -> None:
        assert self._sock is not None
        uid_hex = str(os.getuid()).encode("ascii").hex()
        self._sock.sendall(b"\x00" + f"AUTH EXTERNAL {uid_hex}\r\n".encode("ascii"))
        line = self._read_sasl_line()
        if not line.startswith(b"OK "):
            raise DBusError(f"autenticacion SASL EXTERNAL rechazada: {line!r}")
        self._sock.sendall(b"BEGIN\r\n")

    def _read_sasl_line(self) -> bytes:
        assert self._sock is not None
        while True:
            idx = self._rx_buf.find(b"\r\n")
            if idx != -1:
                line = bytes(self._rx_buf[:idx])
                del self._rx_buf[: idx + 2]
                return line
            chunk = self._sock.recv(4096)
            if not chunk:
                raise DBusError("EOF durante autenticacion SASL D-Bus")
            self._rx_buf.extend(chunk)

    def send_message(self, msg: DBusMessage) -> int:
        if self._closed or self._sock is None:
            raise DBusError("conexion D-Bus cerrada")
        if not msg.serial:
            msg.serial = self.next_serial()
        raw = marshal_message(msg)
        try:
            self._sock.sendall(raw)
        except OSError as exc:
            raise DBusError(f"error enviando mensaje D-Bus: {exc}") from exc
        return msg.serial

    def call_async(
        self,
        *,
        destination: str,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: Sequence[Any] = (),
        no_reply: bool = False,
    ) -> int:
        flags = FLAG_NO_REPLY_EXPECTED if no_reply else 0
        msg = DBusMessage(
            msg_type=MSG_METHOD_CALL,
            flags=flags,
            serial=self.next_serial(),
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=tuple(body),
        )
        return self.send_message(msg)

    def call(
        self,
        *,
        destination: str,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: Sequence[Any] = (),
        timeout: Optional[float] = None,
    ) -> DBusMessage:
        """Invoca un metodo D-Bus y espera su respuesta con timeout estricto."""
        serial = self.call_async(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body,
            no_reply=False,
        )
        wait_timeout = self._timeout if timeout is None else timeout
        assert self._sock is not None
        prev_timeout = self._sock.gettimeout()
        self._sock.settimeout(wait_timeout)
        try:
            while True:
                msg = self._recv_next_from_socket()
                if msg is None:
                    raise DBusError("conexion D-Bus cerrada esperando respuesta")
                if msg.reply_serial == serial and msg.msg_type in (
                    MSG_METHOD_RETURN,
                    MSG_ERROR,
                ):
                    if msg.msg_type == MSG_ERROR:
                        err_text = str(msg.body[0]) if msg.body else ""
                        raise DBusRemoteError(
                            msg.error_name or "org.freedesktop.DBus.Error.Failed",
                            err_text,
                        )
                    return msg
                self._pending_incoming.append(msg)
        except socket.timeout as exc:
            raise DBusError(f"timeout esperando respuesta a {interface}.{member}") from exc
        finally:
            if not self._closed and self._sock is not None:
                try:
                    self._sock.settimeout(prev_timeout)
                except OSError:
                    pass

    def send_return(
        self,
        reply_to: DBusMessage,
        signature: str = "",
        body: Sequence[Any] = (),
    ) -> None:
        if reply_to.flags & FLAG_NO_REPLY_EXPECTED:
            return
        msg = DBusMessage(
            msg_type=MSG_METHOD_RETURN,
            serial=self.next_serial(),
            reply_serial=reply_to.serial,
            destination=reply_to.sender,
            signature=signature,
            body=tuple(body),
        )
        self.send_message(msg)

    def send_error(
        self,
        reply_to: DBusMessage,
        error_name: str,
        error_message: str = "",
    ) -> None:
        if reply_to.flags & FLAG_NO_REPLY_EXPECTED:
            return
        msg = DBusMessage(
            msg_type=MSG_ERROR,
            serial=self.next_serial(),
            reply_serial=reply_to.serial,
            destination=reply_to.sender,
            error_name=error_name,
            signature="s" if error_message else "",
            body=(error_message,) if error_message else (),
        )
        self.send_message(msg)

    def send_signal(
        self,
        *,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: Sequence[Any] = (),
    ) -> int:
        msg = DBusMessage(
            msg_type=MSG_SIGNAL,
            serial=self.next_serial(),
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=tuple(body),
        )
        return self.send_message(msg)

    def add_match(self, rule: str, timeout: Optional[float] = None) -> None:
        self.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="AddMatch",
            signature="s",
            body=(rule,),
            timeout=timeout,
        )

    def drain_queued(self) -> List[DBusMessage]:
        """Devuelve mensajes recibidos durante llamadas sincronas previas."""
        if not self._pending_incoming:
            return []
        items = list(self._pending_incoming)
        self._pending_incoming.clear()
        return items

    def read_available(self) -> Optional[List[DBusMessage]]:
        """Lee del socket lo disponible ahora mismo y devuelve mensajes completos.

        Retorna None si el peer cerro la conexion (EOF) y ya no quedan frames.
        """
        if self._closed or self._sock is None:
            return None
        messages = self.drain_queued()
        if self._eof:
            return messages or None
        prev_timeout = self._sock.gettimeout()
        self._sock.settimeout(0.0)
        try:
            while True:
                try:
                    chunk = self._sock.recv(65536)
                except BlockingIOError:
                    break
                except OSError:
                    self._eof = True
                    break
                if not chunk:
                    self._eof = True
                    break
                self._rx_buf.extend(chunk)
        finally:
            if not self._closed and self._sock is not None:
                try:
                    self._sock.settimeout(prev_timeout)
                except OSError:
                    pass
        messages.extend(self._extract_frames())
        if self._eof and not messages:
            return None
        return messages

    def _recv_next_from_socket(self) -> Optional[DBusMessage]:
        assert self._sock is not None
        while True:
            frames = self._extract_frames(max_count=1)
            if frames:
                return frames[0]
            chunk = self._sock.recv(65536)
            if not chunk:
                return None
            self._rx_buf.extend(chunk)

    def _extract_frames(self, max_count: Optional[int] = None) -> List[DBusMessage]:
        out: List[DBusMessage] = []
        while max_count is None or len(out) < max_count:
            flen = frame_length(bytes(self._rx_buf))
            if flen is None:
                break
            raw = bytes(self._rx_buf[:flen])
            del self._rx_buf[:flen]
            out.append(unmarshal_message(raw))
        return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def probe_status_notifier_watcher(
    address: Optional[str] = None,
    timeout: float = 1.0,
) -> Tuple[bool, bool, bool, str]:
    """Sondea el session bus para verificar StatusNotifierWatcher y ScreenSaver.

    Devuelve `(bus_reachable, watcher_has_owner, host_registered, detail)`.
    Nunca bloquea indefinidamente ni crea ventanas X11.
    """
    addr = address or resolve_session_bus_address()
    if not addr:
        return (False, False, False, "sin direccion de D-Bus de sesion")
    conn = DBusConnection(address=addr, timeout=timeout)
    try:
        conn.connect()
        has_owner_msg = conn.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="NameHasOwner",
            signature="s",
            body=("org.kde.StatusNotifierWatcher",),
            timeout=timeout,
        )
        has_owner = bool(has_owner_msg.body and has_owner_msg.body[0])
        host_registered = False
        if has_owner:
            try:
                prop_msg = conn.call(
                    destination="org.kde.StatusNotifierWatcher",
                    path="/StatusNotifierWatcher",
                    interface="org.freedesktop.DBus.Properties",
                    member="Get",
                    signature="ss",
                    body=(
                        "org.kde.StatusNotifierWatcher",
                        "IsStatusNotifierHostRegistered",
                    ),
                    timeout=timeout,
                )
                if prop_msg.body:
                    v = prop_msg.body[0]
                    host_registered = bool(v.value if isinstance(v, Variant) else v)
            except DBusError:
                host_registered = False
        detail = (
            "StatusNotifierWatcher activo"
            if has_owner
            else "bus de sesion accesible, StatusNotifierWatcher sin propietario"
        )
        return (True, has_owner, host_registered, detail)
    except DBusError as exc:
        return (False, False, False, str(exc))
    finally:
        conn.close()


def query_gnome_screensaver_active(
    address: Optional[str] = None,
    timeout: float = 0.8,
) -> Optional[bool]:
    """Consulta `org.gnome.ScreenSaver.GetActive()` si esta disponible."""
    addr = address or resolve_session_bus_address()
    if not addr:
        return None
    conn = DBusConnection(address=addr, timeout=timeout)
    try:
        conn.connect()
        reply = conn.call(
            destination="org.gnome.ScreenSaver",
            path="/org/gnome/ScreenSaver",
            interface="org.gnome.ScreenSaver",
            member="GetActive",
            timeout=timeout,
        )
        if reply.body:
            return bool(reply.body[0])
        return None
    except DBusError:
        return None
    finally:
        conn.close()
