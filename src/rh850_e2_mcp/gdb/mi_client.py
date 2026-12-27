"""Async GDB/MI subprocess client supporting MI-async, non-stop mode, and RH850 SFR widths."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import signal
import subprocess
from typing import Any

from ..exceptions import GdbMiError
from .mi_parser import MiCommandResult, MiRecord, normalize_gdb_int, parse_mi_line

logger = logging.getLogger(__name__)


def escape_mi_string(value: str) -> str:
    """Escape a string for inclusion inside double quotes in a GDB/MI command."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")


class GdbMiClient:
    """Async controller for a single GDB process speaking --interpreter=mi2."""

    def __init__(
        self,
        gdb_executable: str,
        extra_args: list[str] | None = None,
        log_capacity: int = 1000,
    ) -> None:
        self.gdb_executable = gdb_executable
        self.extra_args = list(extra_args or [])
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._token_counter = 1
        self._pending: dict[int, tuple[str, asyncio.Future[MiCommandResult], MiCommandResult]] = {}
        self._lock = asyncio.Lock()

        self.state: str = "disconnected"  # disconnected, connected, halted, running
        self.last_stop_event: dict[str, Any] | None = None
        self._stop_seq: int = 0
        self._thread_stop_seq: dict[str, int] = {}
        self.thread_states: dict[str, str] = {}
        self.thread_stop_events: dict[str, dict[str, Any]] = {}
        self._stop_waiters: list[tuple[str | None, asyncio.Future[dict[str, Any]]]] = []
        self._register_names: list[str] | None = None
        self._register_index_map: dict[str, int] = {}
        self.log_buffer: collections.deque[str] = collections.deque(maxlen=log_capacity)
        self.console_buffer: collections.deque[str] = collections.deque(maxlen=log_capacity)

    @property
    def stop_seq(self) -> int:
        return self._stop_seq

    @property
    def is_running_process(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        """Spawn the GDB MI subprocess and start background reader tasks."""
        if self.is_running_process:
            return
        cmd = [self.gdb_executable, "--interpreter=mi2", "--quiet", "-nx", *self.extra_args]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        self.log_buffer.append(f"Launching GDB: {' '.join(cmd)}")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise GdbMiError(f"Failed to launch GDB executable '{self.gdb_executable}': {exc}") from exc

        self._stdout_task = asyncio.create_task(self._read_stdout(), name="gdb-mi-stdout")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name="gdb-mi-stderr")
        self.state = "connected"

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw_bytes = await self._proc.stdout.readline()
                if not raw_bytes:
                    break
                line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                self.log_buffer.append(f"< {line}")
                rec = parse_mi_line(line)
                self._dispatch_record(rec)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log_buffer.append(f"! stdout reader error: {exc}")
        finally:
            self._fail_pending("GDB process terminated unexpectedly.")

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                raw_bytes = await self._proc.stderr.readline()
                if not raw_bytes:
                    break
                line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    self.log_buffer.append(f"[stderr] {line}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log_buffer.append(f"! stderr reader error: {exc}")

    def _fail_pending(self, msg: str) -> None:
        self.state = "disconnected"
        for _tok, (_cmd, fut, _res) in list(self._pending.items()):
            if not fut.done():
                fut.set_exception(GdbMiError(msg))
        self._pending.clear()
        for _tid, waiter in list(self._stop_waiters):
            if not waiter.done():
                waiter.set_exception(GdbMiError(msg))
        self._stop_waiters.clear()

    def sync_thread_states(self, threads: list[dict[str, Any]]) -> None:
        """Synchronize tracked thread states from a -thread-info response."""
        any_halted = False
        any_running = False
        for th in threads:
            if not isinstance(th, dict):
                continue
            tid = str(th.get("id", "") or "")
            raw_state = str(th.get("state", "") or "").lower()
            if not tid:
                continue
            if raw_state in ("stopped", "halted"):
                self.thread_states[tid] = "halted"
                any_halted = True
            elif raw_state == "running":
                self.thread_states[tid] = "running"
                any_running = True
        if self.state == "connected":
            if any_running:
                self.state = "running"
            elif any_halted:
                self.state = "halted"

    def _dispatch_record(self, rec: MiRecord) -> None:
        if rec.record_type == "console":
            text = str(rec.payload or "")
            self.console_buffer.append(text.rstrip("\r\n"))
            for _tok, (_cmd, _fut, res) in self._pending.items():
                res.console_output += text
                res.raw_records.append(rec.raw)
            return

        if rec.record_type == "target":
            text = str(rec.payload or "")
            for _tok, (_cmd, _fut, res) in self._pending.items():
                res.target_output += text
                res.raw_records.append(rec.raw)
            return

        if rec.record_type == "log":
            text = str(rec.payload or "")
            for _tok, (_cmd, _fut, res) in self._pending.items():
                res.log_output += text
                res.raw_records.append(rec.raw)
            return

        if rec.record_type == "exec":
            payload = rec.payload if isinstance(rec.payload, dict) else {}
            if rec.message == "stopped":
                self._stop_seq += 1
                self.state = "halted"
                event_copy = dict(payload)
                self.last_stop_event = event_copy
                tid = str(payload.get("thread-id", "") or "")
                stopped_threads = payload.get("stopped-threads")
                stopped_set: set[str] = set()
                if stopped_threads == "all":
                    for known_tid in list(self.thread_states.keys()):
                        self.thread_states[known_tid] = "halted"
                        self._thread_stop_seq[known_tid] = self._stop_seq
                        self.thread_stop_events[known_tid] = dict(event_copy)
                        stopped_set.add(known_tid)
                elif isinstance(stopped_threads, list):
                    for st in stopped_threads:
                        st_s = str(st)
                        self.thread_states[st_s] = "halted"
                        self._thread_stop_seq[st_s] = self._stop_seq
                        self.thread_stop_events[st_s] = dict(event_copy)
                        stopped_set.add(st_s)
                if tid:
                    self.thread_states[tid] = "halted"
                    self._thread_stop_seq[tid] = self._stop_seq
                    self.thread_stop_events[tid] = dict(event_copy)
                    stopped_set.add(tid)

                remaining: list[tuple[str | None, asyncio.Future[dict[str, Any]]]] = []
                for w_tid, w in self._stop_waiters:
                    if w.done():
                        continue
                    if w_tid is None or w_tid == tid or stopped_threads == "all" or w_tid in stopped_set:
                        w.set_result(dict(event_copy))
                    else:
                        remaining.append((w_tid, w))
                self._stop_waiters = remaining
            elif rec.message == "running":
                self.state = "running"
                tid = str(payload.get("thread-id", "") or "")
                if tid == "all":
                    for known_tid in list(self.thread_states.keys()):
                        self.thread_states[known_tid] = "running"
                elif tid:
                    self.thread_states[tid] = "running"
            return

        if rec.record_type == "result" and rec.token is not None:
            if rec.message == "running":
                self.state = "running"
            entry = self._pending.pop(rec.token, None)
            if entry is not None:
                _cmd, fut, res = entry
                res.status = rec.message
                if isinstance(rec.payload, dict):
                    res.payload = rec.payload
                res.raw_records.append(rec.raw)
                if not fut.done():
                    fut.set_result(res)

    async def send_mi(self, command: str, timeout: float = 15.0, check: bool = True) -> MiCommandResult:
        """Send a raw GDB/MI command and await its token-correlated result record."""
        if not self.is_running_process or self._proc is None or self._proc.stdin is None:
            raise GdbMiError("GDB process is not running.")

        async with self._lock:
            tok = self._token_counter
            self._token_counter += 1
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[MiCommandResult] = loop.create_future()
            res = MiCommandResult(token=tok, command=command, status="pending")
            self._pending[tok] = (command, fut, res)
            wire = f"{tok}{command}\n"
            self.log_buffer.append(f"> {wire.rstrip()}")
            try:
                self._proc.stdin.write(wire.encode("utf-8"))
                await self._proc.stdin.drain()
            except OSError as exc:
                self._pending.pop(tok, None)
                raise GdbMiError(f"Failed writing to GDB stdin: {exc}") from exc

        try:
            result = await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(tok, None)
            raise GdbMiError(f"GDB command timed out after {timeout}s: {command}") from exc

        if check and not result.ok:
            raise GdbMiError(f"GDB command failed ({command}): {result.error_message}")
        return result

    async def send_cli(self, cli_command: str, timeout: float = 15.0, check: bool = True) -> MiCommandResult:
        """Execute a GDB console CLI command via -interpreter-exec console."""
        escaped = escape_mi_string(cli_command)
        return await self.send_mi(f'-interpreter-exec console "{escaped}"', timeout=timeout, check=check)

    async def send_monitor(self, monitor_command: str, timeout: float = 15.0, check: bool = False) -> str:
        """Send a Renesas/target 'monitor <cmd>' and return combined console/target output."""
        cmd = monitor_command.strip()
        if not cmd.lower().startswith("monitor "):
            cmd = f"monitor {cmd}"
        res = await self.send_cli(cmd, timeout=timeout, check=check)
        parts = [p.strip() for p in (res.console_output, res.target_output) if p.strip()]
        if not res.ok and not parts:
            return f"ERROR: {res.error_message}"
        return "\n".join(parts)

    async def wait_for_stop(
        self,
        timeout: float = 10.0,
        *,
        after_seq: int | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        """Wait for a stop event (returning immediately if already halted when after_seq is None)."""
        if after_seq is not None:
            if thread_id is not None:
                if self._thread_stop_seq.get(thread_id, 0) > after_seq and thread_id in self.thread_stop_events:
                    return dict(self.thread_stop_events[thread_id])
            elif self._stop_seq > after_seq and self.last_stop_event is not None:
                return dict(self.last_stop_event)
        elif self.state == "halted" and self.last_stop_event is not None:
            if thread_id is None:
                return dict(self.last_stop_event)
            if thread_id in self.thread_stop_events:
                return dict(self.thread_stop_events[thread_id])

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        entry = (thread_id, fut)
        self._stop_waiters.append(entry)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            if entry in self._stop_waiters:
                self._stop_waiters.remove(entry)
            raise GdbMiError(f"Timed out waiting {timeout}s for target to stop.") from exc

    async def interrupt(
        self,
        timeout: float = 5.0,
        *,
        thread_id: str | None = None,
        all_threads: bool = False,
    ) -> dict[str, Any]:
        """Halt the target via -exec-interrupt, falling back to OS signal if needed."""
        if not all_threads:
            if thread_id is None and self.state == "halted" and self.last_stop_event is not None:
                return dict(self.last_stop_event)
            if thread_id is not None and self.thread_states.get(thread_id) == "halted" and thread_id in self.thread_stop_events:
                return dict(self.thread_stop_events[thread_id])

        seq = self._stop_seq
        if all_threads:
            cmd = "-exec-interrupt --all"
            wait_tid: str | None = None
        elif thread_id:
            cmd = f"-exec-interrupt --thread {thread_id}"
            wait_tid = thread_id
        else:
            cmd = "-exec-interrupt"
            wait_tid = None

        res = await self.send_mi(cmd, timeout=timeout, check=False)
        if not res.ok and self._proc and self._proc.returncode is None:
            with contextlib.suppress(OSError, ValueError):
                if os.name == "nt":
                    sig = getattr(signal, "CTRL_BREAK_EVENT", None)
                    if sig is not None:
                        self._proc.send_signal(sig)
                else:
                    self._proc.send_signal(signal.SIGINT)
        try:
            return await self.wait_for_stop(timeout=timeout, after_seq=seq, thread_id=wait_tid)
        except GdbMiError:
            # One fallback signal attempt
            if self._proc and self._proc.returncode is None:
                with contextlib.suppress(OSError, ValueError):
                    if os.name == "nt":
                        sig = getattr(signal, "CTRL_BREAK_EVENT", None)
                        if sig is not None:
                            self._proc.send_signal(sig)
                    else:
                        self._proc.send_signal(signal.SIGINT)
            return await self.wait_for_stop(timeout=2.0, after_seq=seq, thread_id=wait_tid)

    async def read_memory_bytes(self, address: int, length: int, timeout: float = 10.0) -> bytes:
        """Read raw bytes via -data-read-memory-bytes (works while running in mi-async/non-stop)."""
        if length <= 0:
            return b""
        res = await self.send_mi(f"-data-read-memory-bytes 0x{address:x} {length}", timeout=timeout)
        blocks = res.payload.get("memory", [])
        if not isinstance(blocks, list):
            blocks = [blocks]
        out = bytearray()
        for blk in blocks:
            if isinstance(blk, dict) and "contents" in blk:
                out.extend(bytes.fromhex(str(blk["contents"])))
        return bytes(out[:length])

    async def write_memory_bytes(
        self,
        address: int,
        data: bytes,
        word_size: int = 1,
        timeout: float = 10.0,
    ) -> None:
        """Write memory honoring explicit RH850 bus access width (1, 2, or 4 bytes)."""
        if not data:
            return
        if word_size in (2, 4) and len(data) % word_size == 0:
            c_type = "unsigned short" if word_size == 2 else "unsigned int"
            for offset in range(0, len(data), word_size):
                chunk = data[offset : offset + word_size]
                val = int.from_bytes(chunk, byteorder="little", signed=False)
                expr = f"*({c_type}*)0x{address + offset:x} = 0x{val:x}"
                await self.send_cli(f"set {expr}", timeout=timeout)
            return
        await self.send_mi(
            f"-data-write-memory-bytes 0x{address:x} {data.hex()}",
            timeout=timeout,
        )

    async def get_register_names(self, force_refresh: bool = False) -> list[str]:
        """Fetch and cache register names from GDB."""
        if self._register_names is not None and not force_refresh:
            return self._register_names
        res = await self.send_mi("-data-list-register-names")
        names = [str(n) for n in res.payload.get("register-names", [])]
        self._register_names = names
        self._register_index_map = {n.lower(): idx for idx, n in enumerate(names) if n}
        return names

    async def read_registers_by_names(
        self,
        names: list[str] | None = None,
        fmt: str = "x",
    ) -> dict[str, str]:
        """Read selected registers (or all named registers) and return {name: value_str}."""
        all_names = await self.get_register_names()
        if names:
            indices: list[int] = []
            for name in names:
                idx = self._register_index_map.get(name.lower())
                if idx is not None:
                    indices.append(idx)
            if not indices:
                return {}
            idx_args = " ".join(str(i) for i in indices)
            res = await self.send_mi(f"-data-list-register-values {fmt} {idx_args}")
        else:
            res = await self.send_mi(f"-data-list-register-values {fmt}")

        values: dict[str, str] = {}
        for item in res.payload.get("register-values", []):
            if not isinstance(item, dict):
                continue
            num = normalize_gdb_int(item.get("number"))
            val = str(item.get("value", ""))
            if num is not None and 0 <= num < len(all_names) and all_names[num]:
                values[all_names[num]] = val
        return values

    async def close(self) -> None:
        """Gracefully exit GDB and clean up subprocess and reader tasks."""
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(Exception):
                await self.send_mi("-gdb-exit", timeout=2.0, check=False)
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(OSError):
                    self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(OSError):
                        self._proc.kill()
                    with contextlib.suppress(Exception):
                        await self._proc.wait()

        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        self._stdout_task = None
        self._stderr_task = None
        self._proc = None
        self.state = "disconnected"
        self._fail_pending("GDB client closed.")
