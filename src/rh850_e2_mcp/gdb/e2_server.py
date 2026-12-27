"""Managed lifecycle controller for Renesas e2-server-gdb (RH850 E2 Emulator)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import CoreConfig, E2ServerConfig
from ..exceptions import E2ServerError

_RE_GDB_COLON_PORT = re.compile(r"^\s*GDB\s*:\s*(\d{2,5})\s*$", re.IGNORECASE)
_RE_CORE_COLON_PORT = re.compile(
    r"^\s*(?:GDB\s*\(\s*)?(PE\d+|CPU\d+|SINGLE_CORE)\s*\)?\s*[:=]\s*(\d{2,5})\s*$",
    re.IGNORECASE,
)
_RE_PORT_LINE = re.compile(
    r"(?:listening|waiting|server|gdb).*?(?:port|tcp)[:\s]+(\d{2,5})|port\s*[:=]\s*(\d{2,5})",
    re.IGNORECASE,
)
_RE_CORE_PORT = re.compile(r"\b(PE\d+|CPU\d+|SINGLE_CORE)\b.*?port[:\s=]+(\d{2,5})", re.IGNORECASE)

_FATAL_ERROR_PATTERNS = [
    ("has failed with error report", "e2-server-gdb reported a target connection error."),
    (
        "has failed with error code",
        "e2-server-gdb reported a target connection error code. Check emulator USB, target power, clock (-umFreq=), and LPD/JTAG mode.",
    ),
    (
        "can not communicate with emulator",
        "Cannot communicate with E2 emulator. Check USB cable, drivers, and ensure e2 studio is closed.",
    ),
    (
        "cannot communicate with emulator",
        "Cannot communicate with E2 emulator. Check USB cable, drivers, and ensure e2 studio is closed.",
    ),
    (
        "failed in connecting",
        "Failed connecting to RH850 target. Check LPD/JTAG wiring, target power, main clock (-umFreq=), and security ID.",
    ),
    (
        "error code 0x80080008",
        "Renesas error 0x80080008: Target communication/connection failure. Verify emulator firmware, target power (3.3V/5V), LPD mode, and clock settings.",
    ),
    ("security id", "Security/OCD ID authentication failed. Verify -usecurityID= / -uocdID= matches the MCU."),
    (
        "target device not supported",
        "Target device code (-t) is not supported by this e2-server-gdb installation. Verify device name (e.g. R7F702300 for U2A16).",
    ),
    (
        "undefined symbol:",
        "e2-server-gdb failed to load a required shared library symbol (check Renesas installation / OS compatibility).",
    ),
    (
        "disconnected from the target debugger",
        "e2-server-gdb disconnected from the target debugger before becoming ready.",
    ),
]


@dataclass
class E2ServerInfo:
    """Running e2-server-gdb connection details."""

    executable: str
    args: list[str]
    host: str
    main_port: int
    core_ports: dict[str, int] = field(default_factory=dict)
    pid: int | None = None


def allocate_free_port(host: str = "127.0.0.1") -> int:
    """Allocate an available ephemeral TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _replace_port_arg(args: list[str], port: int) -> list[str]:
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(args):
        tok = args[i]
        if tok == "-p" and i + 1 < len(args):
            out.extend(["-p", str(port)])
            i += 2
            replaced = True
            continue
        if tok.startswith("-p=") or (tok.startswith("-p") and tok[2:].isdigit()):
            out.extend(["-p", str(port)])
            i += 1
            replaced = True
            continue
        out.append(tok)
        i += 1
    if not replaced:
        out.extend(["-p", str(port)])
    return out


def patch_raw_server_args(raw_args: list[str], overrides: dict[str, Any]) -> list[str]:
    """Update or append overridden flags inside imported raw_server_args without discarding other flags."""
    if not overrides:
        return list(raw_args)

    flag_updates: dict[str, str] = {}
    if overrides.get("emulator") is not None:
        flag_updates["-g"] = str(overrides["emulator"])
    if overrides.get("device") is not None:
        flag_updates["-t"] = str(overrides["device"])
    if overrides.get("serial_number") is not None:
        flag_updates["-sn="] = str(overrides["serial_number"])
    if overrides.get("main_clock_mhz") is not None:
        flag_updates["-umFreq="] = f"{float(overrides['main_clock_mhz']):.2f}"
    if overrides.get("lpd_type") is not None:
        flag_updates["-ulpdType="] = str(overrides["lpd_type"])
    if overrides.get("power_target") is not None:
        flag_updates["-w"] = "1" if overrides["power_target"] else "0"
    if overrides.get("supply_voltage") is not None:
        flag_updates["-usupplyVoltage="] = "1" if overrides["supply_voltage"] == "5.5V" else "0"
    if overrides.get("security_id") is not None:
        flag_updates["-usecurityID="] = str(overrides["security_id"])
    if overrides.get("endian") is not None:
        flag_updates["-n"] = "1" if overrides["endian"] == "big" else "0"

    replace_cores = "cores" in overrides and overrides["cores"] is not None
    lower_map = {k.lower(): (k, v) for k, v in flag_updates.items()}
    seen: set[str] = set()
    out: list[str] = []
    i = 0
    n = len(raw_args)
    while i < n:
        tok = raw_args[i]
        tlow = tok.lower()
        if replace_cores and (tlow == "-ucore=" or tlow.startswith("-ucore=")):
            if tlow == "-ucore=" and i + 1 < n and not raw_args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue

        matched_key: str | None = None
        if tlow in lower_map:
            matched_key = tlow
            canon_k, new_v = lower_map[matched_key]
            seen.add(matched_key)
            out.extend([canon_k, new_v])
            if i + 1 < n and not raw_args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if "=" in tok and tok.startswith("-"):
            kpart = tok.split("=", 1)[0]
            kl = f"{kpart.lower()}="
            if kl in lower_map:
                canon_k, new_v = lower_map[kl]
                seen.add(kl)
                out.extend([canon_k, new_v])
                i += 1
                continue

        out.append(tok)
        i += 1

    for kl, (canon_k, new_v) in lower_map.items():
        if kl not in seen:
            out.extend([canon_k, new_v])

    if replace_cores:
        core_objs = [
            c if isinstance(c, CoreConfig) else CoreConfig.model_validate(c)
            for c in overrides["cores"]
        ]
        enabled = [c for c in core_objs if c.is_enabled]
        if enabled:
            for c in enabled:
                out.extend(["-uCore=", f"{c.name}|{c.cli_state}|{c.core_id}|{c.gdb_target}"])
        else:
            out.extend(["-uCore=", "SINGLE_CORE|enabled|1|main"])

    return out


def build_command_args(config: E2ServerConfig, resolved_port: int) -> list[str]:
    """Build complete Renesas RH850 e2-server-gdb command-line arguments."""
    if config.raw_server_args:
        args = _replace_port_arg(list(config.raw_server_args), resolved_port)
        args.extend(config.extra_server_args)
        return args

    args: list[str] = [
        "-g",
        config.emulator,
        "-t",
        config.device,
        "-p",
        str(resolved_port),
        "-uConnectionTimeout=",
        str(config.connection_timeout),
    ]

    if config.serial_number:
        args.extend(["-sn=", config.serial_number])
    if config.main_clock_mhz is not None:
        args.extend(["-umFreq=", f"{config.main_clock_mhz:.2f}"])
    if config.lpd_type is not None:
        args.extend(["-ulpdType=", str(config.lpd_type)])
    if config.lpd_freq_khz is not None:
        args.extend(["-ulpdFreq=", str(config.lpd_freq_khz)])
    if config.lpd_baud_kbps is not None:
        args.extend(["-ulpdBaud=", str(config.lpd_baud_kbps)])
    if config.jtag_freq_khz is not None:
        args.extend(["-uJTagClockFreq=", str(config.jtag_freq_khz)])
    if config.set_opt_jtag_lpd is not None:
        args.extend(["-setOptJtagLpd=", "1" if config.set_opt_jtag_lpd else "0"])
    if config.set_opt_jtag_jtag is not None:
        args.extend(["-setOptJtagJtag=", "1" if config.set_opt_jtag_jtag else "0"])
    if config.hot_plug:
        args.extend(["-uHotPlug=", "1"])
    if config.release_reset:
        args.extend(["-releaseReset=", "1"])
    if config.initial_stop:
        args.extend(["-uInitialStop=", "1"])

    if config.power_target:
        args.extend(["-w", "1"])
        args.extend(["-usupplyVoltage=", "1" if config.supply_voltage == "5.5V" else "0"])
    else:
        args.extend(["-w", "0"])

    if config.security_id:
        args.extend(["-usecurityID=", config.security_id])
    if config.ocd_id:
        args.extend(["-uocdID=", config.ocd_id])
    if config.code_flash_id:
        args.extend(["-ucodeFlashID=", config.code_flash_id])
    if config.data_flash_id:
        args.extend(["-udataFlashID=", config.data_flash_id])
    if config.need_authentication:
        args.extend(["-uneedAuthentication=", "1"])
        if config.authentication_dll:
            args.extend(["-uauthenticationDll=", config.authentication_dll])

    for val in config.sw_opbt_rv:
        args.extend(["-uswOpbtRv=", val])
    for val in config.sw_opbt:
        args.extend(["-uswOpbt=", val])
    for val in config.sw_opbt_icum:
        args.extend(["-uswOpbtIcum=", val])

    args.extend(["-uresetOnReload=", "1" if config.reset_on_reload else "0"])
    args.extend(["-ustopPeriEmu=", "1" if config.stop_peri_emu else "0"])

    if config.mask_reset:
        args.extend(["-umaskReset=", "1"])
    if config.mask_hldrq:
        args.extend(["-umaskHldrq=", "1"])
    if config.mask_stop:
        args.extend(["-umaskStop=", "1"])
    if config.mask_wait:
        args.extend(["-umaskWait=", "1"])

    if config.map_mode is not None:
        args.extend(["-uMapMode=", str(config.map_mode)])
    if config.verify_on_write:
        args.extend(["-uverifyOnWritingMemory=", "1"])
    if config.work_ram_address:
        args.extend(["-uWorkRamAddress=", config.work_ram_address])
    if config.debug_code_sram:
        args.extend(["-uDebugCodeSRAM=", "1"])
    if config.initialise_ram is not None:
        args.extend(["-uInitialiseRAM=", "1" if config.initialise_ram else "0"])
    if config.ptimer_clock_mhz is not None:
        args.extend(["-uPTimerClock=", str(config.ptimer_clock_mhz)])
    if config.force_reset:
        args.extend(["-uForceReset=", "1"])

    args.extend(["-n", "1" if config.endian == "big" else "0"])
    if config.listen_flag:
        args.append("-l")

    # Multi-core configuration
    enabled_cores = [core for core in config.cores if core.is_enabled]
    if enabled_cores:
        for core in enabled_cores:
            args.extend(["-uCore=", f"{core.name}|{core.cli_state}|{core.core_id}|{core.gdb_target}"])
    else:
        args.extend(["-uCore=", "SINGLE_CORE|enabled|1|main"])

    args.extend(["-uSyncMode=", config.sync_mode])
    args.extend(["-uFirstGDB=", config.first_gdb])

    if config.trace_core:
        args.extend(["-uTraceCore=", config.trace_core])
    if config.trace_enable:
        args.extend(["-uTraceEnable=", "|".join(config.trace_enable)])
    if config.trace_clock:
        pairs = []
        for cname, mhz in config.trace_clock.items():
            pairs.extend([cname, str(mhz)])
        args.extend(["-uTraceClock=", "|".join(pairs)])
    if config.use_sync_trace:
        args.extend(["-uUseSyncTrace=", "1"])
        if config.sync_trace_standard is not None:
            args.extend(["-uSyncTraceStandard=", str(config.sync_trace_standard)])
    if config.use_eram_trace:
        args.extend(["-uUseEramTrace=", "1"])
        if config.eram_address:
            args.extend(["-uEramAddress=", config.eram_address])

    if config.english:
        args.append("--english")
    if config.gdb_version:
        args.extend(["--gdbVersion=", config.gdb_version])

    args.extend(config.extra_server_args)
    return args


class E2ServerProcess:
    """Manages a local Renesas e2-server-gdb child process."""

    def __init__(self, executable: str, config: E2ServerConfig, log_capacity: int = 1000) -> None:
        self.executable = executable
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self.stdout_logs: collections.deque[str] = collections.deque(maxlen=log_capacity)
        self.stderr_logs: collections.deque[str] = collections.deque(maxlen=log_capacity)
        self.info: E2ServerInfo | None = None
        self._detected_ports: dict[str, int] = {}
        self._main_port_detected: int | None = None
        self._target_connected_at: float | None = None
        self._fatal_error: str | None = None
        self._ready_event = asyncio.Event()

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _inspect_line(self, line: str) -> None:
        low = line.lower()
        for pat, hint in _FATAL_ERROR_PATTERNS:
            if pat in low:
                self._fatal_error = f"{hint}\nServer line: {line}"
                self._ready_event.set()
                return

        if low.lstrip().startswith(("raw options", "[raw options]")):
            return

        if "finished target connection" in low:
            self._target_connected_at = time.monotonic()

        m_core_colon = _RE_CORE_COLON_PORT.search(line)
        if m_core_colon:
            cname = m_core_colon.group(1)
            port = int(m_core_colon.group(2))
            self._detected_ports[cname] = port
            if self._main_port_detected is None:
                self._main_port_detected = port
            self._ready_event.set()
            return

        m_core = _RE_CORE_PORT.search(line)
        if m_core:
            cname = m_core.group(1)
            port = int(m_core.group(2))
            self._detected_ports[cname] = port
            if self._main_port_detected is None:
                self._main_port_detected = port
            self._ready_event.set()
            return

        m_gdb_colon = _RE_GDB_COLON_PORT.search(line)
        if m_gdb_colon:
            self._main_port_detected = int(m_gdb_colon.group(1))
            self._ready_event.set()
            return

        m_port = _RE_PORT_LINE.search(line)
        if m_port:
            p_str = m_port.group(1) or m_port.group(2)
            if p_str:
                self._main_port_detected = int(p_str)
                self._ready_event.set()

    async def _pump(self, stream: asyncio.StreamReader, buf: collections.deque[str]) -> None:
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    buf.append(line)
                    self._inspect_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            buf.append(f"[stream error] {exc}")

    async def _probe_tcp(self, host: str, port: int, timeout: float = 0.4) -> bool:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            _ = reader
            return True
        except (OSError, TimeoutError):
            return False

    async def start(self, timeout: float = 20.0) -> E2ServerInfo:
        """Launch e2-server-gdb and wait until GDB server reports ready TCP port(s)."""
        if not self.config.raw_server_args and not self.config.device:
            raise E2ServerError("Target device (-t) is required to start e2-server-gdb.")

        resolved_port = self.config.port if self.config.port > 0 else allocate_free_port(self.config.host)
        args = build_command_args(self.config, resolved_port)
        cmd = [self.executable, *args]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0

        exe_path = Path(self.executable)
        if not exe_path.is_file():
            which_path = shutil.which(self.executable)
            exe_path = Path(which_path) if which_path else exe_path
        cwd: str | None = None
        if exe_path.is_file() and exe_path.parent.is_dir():
            cwd = str(exe_path.parent.resolve())

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise E2ServerError(f"Failed to start e2-server-gdb '{self.executable}': {exc}") from exc

        assert self._proc.stdout is not None and self._proc.stderr is not None
        self._stdout_task = asyncio.create_task(self._pump(self._proc.stdout, self.stdout_logs))
        self._stderr_task = asyncio.create_task(self._pump(self._proc.stderr, self.stderr_logs))

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        ready_port: int | None = None

        while loop.time() < deadline:
            if self._fatal_error:
                logs = self.get_logs(lines=30)
                await self.stop()
                raise E2ServerError(f"{self._fatal_error}\n--- Logs ---\n{logs}")
            if not self.is_alive():
                await asyncio.sleep(0.05)
                logs = self.get_logs(lines=30)
                code = self._proc.returncode if self._proc else "?"
                await self.stop()
                raise E2ServerError(
                    f"e2-server-gdb exited prematurely with code {code}.\n--- Logs ---\n{logs}"
                )

            if self._ready_event.is_set():
                # Briefly allow sibling multi-core port lines to flush without probing the socket
                await asyncio.sleep(0.05)
                if self._fatal_error:
                    logs = self.get_logs(lines=30)
                    await self.stop()
                    raise E2ServerError(f"{self._fatal_error}\n--- Logs ---\n{logs}")
                if not self.is_alive():
                    logs = self.get_logs(lines=30)
                    code = self._proc.returncode if self._proc else "?"
                    await self.stop()
                    raise E2ServerError(
                        f"e2-server-gdb exited prematurely with code {code}.\n--- Logs ---\n{logs}"
                    )
                ready_port = self._main_port_detected or resolved_port
                break

            if (
                self._target_connected_at is not None
                and (time.monotonic() - self._target_connected_at) >= 0.5
            ):
                ready_port = self._main_port_detected or resolved_port
                break

            if self.config.probe_tcp and await self._probe_tcp(self.config.host, resolved_port, timeout=0.2):
                ready_port = resolved_port
                break

            await asyncio.sleep(0.05)

        if ready_port is None:
            logs = self.get_logs(lines=30)
            await self.stop()
            raise E2ServerError(
                f"Timed out after {timeout}s waiting for e2-server-gdb on port {resolved_port}.\n--- Logs ---\n{logs}"
            )

        self.info = E2ServerInfo(
            executable=self.executable,
            args=args,
            host=self.config.host,
            main_port=ready_port,
            core_ports=dict(self._detected_ports),
            pid=self._proc.pid if self._proc else None,
        )
        return self.info

    def get_logs(self, lines: int = 100, stream: str = "both") -> str:
        """Return recent server stdout/stderr lines."""
        parts: list[str] = []
        if stream in ("stdout", "both") and self.stdout_logs:
            out_lines = list(self.stdout_logs)[-lines:]
            parts.extend(out_lines)
        if stream in ("stderr", "both") and self.stderr_logs:
            err_lines = [f"[stderr] {ln}" for ln in list(self.stderr_logs)[-lines:]]
            parts.extend(err_lines)
        return "\n".join(parts)

    async def stop(self) -> None:
        """Terminate e2-server-gdb and clean up stream reader tasks."""
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(OSError):
                self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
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
