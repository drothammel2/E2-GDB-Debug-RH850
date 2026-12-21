"""Thread-safe parallel UART / COM-port serial monitor with regex wait_for support."""

from __future__ import annotations

import asyncio
import collections
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import serial
from serial.tools import list_ports

from ..exceptions import SerialError


@dataclass
class SerialLine:
    """Single captured serial line/chunk with monotonic sequence number."""

    seq: int
    timestamp_ms: float
    text: str
    raw_hex: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_ms": self.timestamp_ms,
            "text": self.text,
            "raw_hex": self.raw_hex,
        }


class _SerialChannel:
    def __init__(
        self,
        name: str,
        port_obj: Any,
        port_name: str,
        baudrate: int,
        encoding: str = "utf-8",
        maxlen: int = 5000,
    ) -> None:
        self.name = name
        self.port_obj = port_obj
        self.port_name = port_name
        self.baudrate = baudrate
        self.encoding = encoding
        self.buffer: collections.deque[SerialLine] = collections.deque(maxlen=maxlen)
        self.cond = threading.Condition()
        self.seq = 0
        self.stop_event = threading.Event()
        self._partial = bytearray()
        self.thread = threading.Thread(
            target=self._reader_loop,
            name=f"rh850-serial-{name}",
            daemon=True,
        )
        self.thread.start()

    def _append_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._partial.extend(chunk)
        while b"\n" in self._partial:
            idx = self._partial.index(b"\n")
            raw_line = bytes(self._partial[: idx + 1])
            del self._partial[: idx + 1]
            text = raw_line.decode(self.encoding, errors="replace").rstrip("\r\n")
            with self.cond:
                self.seq += 1
                self.buffer.append(
                    SerialLine(
                        seq=self.seq,
                        timestamp_ms=time.time() * 1000.0,
                        text=text,
                        raw_hex=raw_line.hex(),
                    )
                )
                self.cond.notify_all()

    def _flush_partial(self) -> None:
        if self._partial:
            raw = bytes(self._partial)
            self._partial.clear()
            text = raw.decode(self.encoding, errors="replace").rstrip("\r\n")
            with self.cond:
                self.seq += 1
                self.buffer.append(
                    SerialLine(
                        seq=self.seq,
                        timestamp_ms=time.time() * 1000.0,
                        text=text,
                        raw_hex=raw.hex(),
                    )
                )
                self.cond.notify_all()

    def _reader_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                waiting = getattr(self.port_obj, "in_waiting", 0)
                read_size = max(int(waiting), 1) if isinstance(waiting, int) else 1
                chunk = self.port_obj.read(read_size)
                if chunk:
                    self._append_bytes(chunk)
                else:
                    # Flush partial line after read timeout so prompts without \n are visible
                    self._flush_partial()
            except Exception as exc:
                if not self.stop_event.is_set():
                    with self.cond:
                        self.seq += 1
                        self.buffer.append(
                            SerialLine(
                                seq=self.seq,
                                timestamp_ms=time.time() * 1000.0,
                                text=f"[serial error: {exc}]",
                                raw_hex="",
                            )
                        )
                        self.cond.notify_all()
                break

    def close(self) -> None:
        self.stop_event.set()
        try:
            self.port_obj.close()
        except Exception:
            pass
        self.thread.join(timeout=1.5)


class SerialMonitorManager:
    """Manages one or more parallel UART/COM-port monitor channels."""

    def __init__(self) -> None:
        self._channels: dict[str, _SerialChannel] = {}

    def list_ports(self) -> list[dict[str, Any]]:
        """List available serial/COM ports on the host."""
        ports = []
        for p in list_ports.comports():
            ports.append(
                {
                    "device": p.device,
                    "description": p.description,
                    "hwid": p.hwid,
                    "manufacturer": getattr(p, "manufacturer", None),
                }
            )
        return ports

    def open_port(
        self,
        port: str,
        *,
        baudrate: int = 115200,
        name: str = "default",
        databits: int = 8,
        parity: str = "N",
        stopbits: float = 1,
        rtscts: bool = False,
        encoding: str = "utf-8",
        serial_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Open a serial port channel in a background reader thread."""
        if name in self._channels:
            self.close(name)

        factory = serial_factory or serial.Serial
        try:
            ser = factory(
                port=port,
                baudrate=baudrate,
                bytesize=databits,
                parity=parity,
                stopbits=stopbits,
                rtscts=rtscts,
                timeout=0.1,
            )
        except Exception as exc:
            raise SerialError(f"Failed to open serial port '{port}' at {baudrate} baud: {exc}") from exc

        chan = _SerialChannel(
            name=name,
            port_obj=ser,
            port_name=port,
            baudrate=baudrate,
            encoding=encoding,
        )
        self._channels[name] = chan
        return {
            "name": name,
            "port": port,
            "baudrate": baudrate,
            "status": "open",
        }

    def _get_channel(self, name: str) -> _SerialChannel:
        if name not in self._channels:
            raise SerialError(
                f"Serial channel '{name}' is not open. Open channels: {list(self._channels.keys())}"
            )
        return self._channels[name]

    def read(
        self,
        name: str = "default",
        *,
        lines: int = 100,
        since_seq: int | None = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        """Read buffered lines incrementally using since_seq cursor or tail count."""
        ch = self._get_channel(name)
        with ch.cond:
            snapshot = list(ch.buffer)
            latest_seq = ch.seq
            if clear:
                ch.buffer.clear()

        if since_seq is not None:
            filtered = [ln for ln in snapshot if ln.seq > since_seq]
        else:
            filtered = snapshot[-lines:] if lines > 0 else []

        return {
            "channel": name,
            "port": ch.port_name,
            "latest_seq": latest_seq,
            "count": len(filtered),
            "lines": [ln.to_dict() for ln in filtered],
        }

    def write(
        self,
        name: str = "default",
        data: str = "",
        *,
        append_newline: bool = True,
        hex_mode: bool = False,
    ) -> dict[str, Any]:
        """Write text or raw hex bytes to an open serial channel."""
        ch = self._get_channel(name)
        try:
            if hex_mode:
                clean = data.replace(" ", "").replace("0x", "").replace(",", "")
                payload = bytes.fromhex(clean)
            else:
                text = data + ("\r\n" if append_newline and not data.endswith("\n") else "")
                payload = text.encode(ch.encoding)
            written = ch.port_obj.write(payload)
            if hasattr(ch.port_obj, "flush"):
                ch.port_obj.flush()
        except Exception as exc:
            raise SerialError(f"Failed writing to serial channel '{name}': {exc}") from exc
        return {
            "channel": name,
            "bytes_written": written if isinstance(written, int) else len(payload),
            "raw_hex": payload.hex(),
        }

    async def wait_for(
        self,
        name: str = "default",
        pattern: str = "",
        *,
        timeout_sec: float = 10.0,
        regex: bool = True,
        since_seq: int | None = None,
    ) -> dict[str, Any]:
        """Asynchronously wait until a line matches pattern (regex or substring)."""
        ch = self._get_channel(name)
        compiled = re.compile(pattern) if regex else None
        cursor = since_seq if since_seq is not None else ch.seq
        captured: list[SerialLine] = []

        def _check_new() -> SerialLine | None:
            nonlocal cursor
            with ch.cond:
                new_lines = [ln for ln in ch.buffer if ln.seq > cursor]
            for ln in new_lines:
                cursor = ln.seq
                captured.append(ln)
                if (compiled.search(ln.text) if compiled else pattern in ln.text):
                    return ln
            return None

        deadline = time.monotonic() + max(timeout_sec, 0.05)
        while True:
            hit = _check_new()
            if hit is not None:
                return {
                    "matched": True,
                    "channel": name,
                    "pattern": pattern,
                    "match_line": hit.to_dict(),
                    "latest_seq": cursor,
                    "lines": [ln.to_dict() for ln in captured],
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "matched": False,
                    "channel": name,
                    "pattern": pattern,
                    "latest_seq": cursor,
                    "lines": [ln.to_dict() for ln in captured],
                }
            await asyncio.sleep(min(0.05, remaining))

    def list_open_channels(self) -> list[dict[str, Any]]:
        return [
            {
                "name": ch.name,
                "port": ch.port_name,
                "baudrate": ch.baudrate,
                "buffered_lines": len(ch.buffer),
                "latest_seq": ch.seq,
            }
            for ch in self._channels.values()
        ]

    def close(self, name: str = "default") -> dict[str, Any]:
        ch = self._channels.pop(name, None)
        if ch is None:
            return {"closed": False, "channel": name, "note": "Channel was not open."}
        ch.close()
        return {"closed": True, "channel": name, "port": ch.port_name}

    def close_all(self) -> None:
        for name in list(self._channels.keys()):
            self.close(name)
