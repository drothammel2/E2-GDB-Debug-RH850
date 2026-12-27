"""Multi-core RH850 DebugSessionManager orchestrating e2-server-gdb, GDB/MI, SFR DB, Live-Watch, and UART."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..build.builder import convert_ccrh_abs_to_x
from ..config import CoreConfig, E2ServerConfig, ProjectConfig
from ..discovery import discover_renesas_environment, resolve_executable
from ..exceptions import DebugError, E2ServerError, GdbMiError, SessionNotConnectedError
from ..parsers.elf_map_parser import lookup_address_in_elf
from ..parsers.register_db import RegisterDatabase
from ..serial.monitor import SerialMonitorManager
from .e2_server import E2ServerProcess, patch_raw_server_args
from .live_watch import LiveWatchManager
from .mi_client import GdbMiClient, escape_mi_string
from .mi_parser import extract_list, normalize_gdb_int, unwrap_mi_items
from .rh850_arch import (
    ALL_SYSTEM_REGISTERS,
    GPR_NAMES,
    SYSTEM_REGISTER_GROUPS,
    build_fault_analysis,
)


def _get_reg_ci(regs: dict[str, str], name: str) -> str | None:
    """Case-insensitive lookup of a register value from a GDB register dict."""
    if name in regs:
        return regs[name]
    low = name.lower()
    for k, v in regs.items():
        if k.lower() == low:
            return v
    return None


@dataclass
class CoreSession:
    """Represents a single RH850 core attached through either a shared or dedicated GDB client."""

    core_name: str
    gdb: GdbMiClient
    port: int
    thread_id: str | None = None
    elf_path: str | None = None
    shared_gdb: bool = False


class DebugSessionManager:
    """Central coordinator for RH850 FSP + E2 Emulator debugging sessions."""

    def __init__(self, project_config: ProjectConfig | None = None) -> None:
        self.project_config: ProjectConfig | None = project_config
        self.e2_server: E2ServerProcess | None = None
        self.cores: dict[str, CoreSession] = {}
        self.active_core: str = "SINGLE_CORE"
        self.register_db: RegisterDatabase = RegisterDatabase()
        self.live_watch: LiveWatchManager = LiveWatchManager()
        self.serial_manager: SerialMonitorManager = SerialMonitorManager()
        self._last_connect_info: dict[str, Any] = {}

        if project_config and project_config.register_files:
            for rf in project_config.register_files:
                with contextlib.suppress(Exception):
                    self.register_db.load_file(rf)

    @property
    def is_connected(self) -> bool:
        return bool(self.cores) and any(cs.gdb.is_running_process for cs in self.cores.values())

    async def resolve_core(self, core_name: str | None = None, select_thread: bool = True) -> CoreSession:
        """Return the CoreSession for core_name (or active core) and select its GDB thread if shared."""
        if not self.cores:
            raise SessionNotConnectedError("No active RH850 debug session. Call connect_target first.")

        target_name = core_name or self.active_core
        cs: CoreSession | None = self.cores.get(target_name)
        if cs is None:
            low = target_name.lower()
            for k, v in self.cores.items():
                if k.lower() == low:
                    cs = v
                    break
        if cs is None:
            raise DebugError(
                f"Core '{target_name}' not found. Available cores: {list(self.cores.keys())}"
            )
        if not cs.gdb.is_running_process:
            raise SessionNotConnectedError(f"GDB client for core '{cs.core_name}' is no longer running.")

        if select_thread and cs.shared_gdb and cs.thread_id:
            await cs.gdb.send_mi(f"-thread-select {cs.thread_id}", check=False)
        return cs

    def _prepare_elf(self, elf_path: str | None) -> str | None:
        if not elf_path:
            return None
        p = Path(elf_path).expanduser().resolve()
        if not p.exists():
            raise DebugError(f"Binary file not found: {p}")
        if p.suffix.lower() == ".abs":
            # Try auto-converting CC-RH .abs -> .x if converter is available
            x_path = p.with_suffix(".x")
            if x_path.exists() and x_path.stat().st_mtime >= p.stat().st_mtime:
                return str(x_path)
            conv_path = (
                self.project_config.build.converter_path if self.project_config else None
            )
            env = discover_renesas_environment()
            if conv_path or env.renesas_cc_converter:
                res = convert_ccrh_abs_to_x(p, output_path=x_path, converter_path=conv_path)
                if res.success and res.output_path:
                    return res.output_path
        return str(p)

    async def _init_gdb_connection(
        self,
        gdb: GdbMiClient,
        host: str,
        port: int,
        elf_path: str | None,
        e2_cfg: E2ServerConfig,
    ) -> dict[str, Any]:
        """Connect a GdbMiClient to e2-server-gdb following Renesas RH850 sequence."""
        await gdb.start()
        notes: list[str] = []

        # Base non-interactive settings
        await gdb.send_mi("-gdb-set pagination off", check=False)
        await gdb.send_mi("-gdb-set confirm off", check=False)
        await gdb.send_mi("-gdb-set print pretty on", check=False)
        await gdb.send_mi("-gdb-set print elements 200", check=False)

        # Async mode (mi-async on GDB>=7.8, fallback target-async)
        async_res = await gdb.send_mi("-gdb-set mi-async on", check=False)
        if not async_res.ok:
            await gdb.send_mi("-gdb-set target-async on", check=False)

        if e2_cfg.non_stop:
            ns_res = await gdb.send_mi("-gdb-set non-stop on", check=False)
            if not ns_res.ok:
                notes.append(f"non-stop mode not supported by server/GDB: {ns_res.error_message}")

        # Load symbols before connect
        if elf_path:
            escaped_elf = escape_mi_string(elf_path)
            await gdb.send_mi(f'-file-exec-and-symbols "{escaped_elf}"', check=True)

        # Connect remote target
        await gdb.send_mi(f"-target-select extended-remote {host}:{port}", timeout=float(e2_cfg.connection_timeout), check=True)

        # Renesas monitor handshake (best-effort so both real e2-server-gdb and standard stubs work)
        if e2_cfg.renesas_handshake:
            for mon_cmd in (
                "is_target_connected",
                "configuration_complete",
                "enable_stopped_notify_on_connect",
                "enable_execute_on_connect",
            ):
                out = await gdb.send_monitor(mon_cmd, check=False)
                if out and not out.upper().startswith("ERROR:"):
                    notes.append(f"{mon_cmd}: {out}")

        return {"notes": notes}

    async def connect(
        self,
        *,
        config: ProjectConfig | None = None,
        e2_overrides: dict[str, Any] | None = None,
        elf_path: str | None = None,
        flash: bool = False,
        reset: bool = False,
        attach_existing_server: bool | None = None,
        server_host: str | None = None,
        server_port: int | None = None,
        startup_timeout: float = 25.0,
    ) -> dict[str, Any]:
        """Start/attach e2-server-gdb and connect GDB client(s) for single- or multi-core RH850."""
        if self.is_connected:
            await self.disconnect()

        if config is not None:
            self.project_config = config
        elif self.project_config is None:
            self.project_config = ProjectConfig()

        cfg = self.project_config
        e2_data = cfg.e2.model_dump()
        clean_overrides = {k: v for k, v in (e2_overrides or {}).items() if v is not None}
        if clean_overrides:
            e2_data.update(clean_overrides)
            if e2_data.get("raw_server_args") and "raw_server_args" not in clean_overrides:
                e2_data["raw_server_args"] = patch_raw_server_args(
                    list(e2_data["raw_server_args"]), clean_overrides
                )
        if attach_existing_server is not None:
            e2_data["attach_existing_server"] = attach_existing_server
        if server_host is not None:
            e2_data["host"] = server_host
        if server_port is not None:
            e2_data["port"] = server_port
        e2_cfg = E2ServerConfig.model_validate(e2_data)

        env = discover_renesas_environment(cfg.project_dir)
        gdb_exe = resolve_executable(e2_cfg.gdb_executable, env.rh850_gdb, env.rh850_gdb_candidates)
        if not gdb_exe:
            raise DebugError(
                "RH850 GDB executable not found. Set e2.gdb_executable, RH850_GDB env var, or install Renesas RH850 Debug Tools."
            )

        resolved_elf = self._prepare_elf(elf_path or cfg.elf_path)
        host = e2_cfg.host
        server_info_dict: dict[str, Any] | None = None

        if e2_cfg.attach_existing_server:
            if e2_cfg.port <= 0:
                raise DebugError("attach_existing_server=True requires an explicit server port > 0.")
            main_port = e2_cfg.port
            core_port_map: dict[str, int] = {}
        else:
            server_exe = resolve_executable(
                e2_cfg.server_executable, env.e2_server_gdb, env.e2_server_gdb_candidates
            )
            if not server_exe:
                raise E2ServerError(
                    "e2-server-gdb executable not found. Set e2.server_executable, RH850_E2_SERVER_GDB env var, or install Renesas e2 studio."
                )
            self.e2_server = E2ServerProcess(server_exe, e2_cfg)
            srv_info = await self.e2_server.start(timeout=startup_timeout)
            main_port = srv_info.main_port
            core_port_map = dict(srv_info.core_ports)
            server_info_dict = {
                "executable": srv_info.executable,
                "args": srv_info.args,
                "host": srv_info.host,
                "main_port": srv_info.main_port,
                "core_ports": srv_info.core_ports,
                "pid": srv_info.pid,
            }

        enabled_cores = [c for c in e2_cfg.cores if c.is_enabled]
        if not enabled_cores:
            enabled_cores = [CoreConfig(name="SINGLE_CORE", state="enabled", core_id=1, gdb_target="main")]

        # Determine whether cores use dedicated TCP ports or share the main GDB server port
        dedicated_ports: dict[str, int] = {}
        for core in enabled_cores:
            if core.gdb_target.isdigit():
                dedicated_ports[core.name] = int(core.gdb_target)
            elif core.name in core_port_map and core_port_map[core.name] != main_port:
                dedicated_ports[core.name] = core_port_map[core.name]

        notes: list[str] = []
        try:
            if dedicated_ports:
                # Multi-port mode: one GDB process per core
                for core in enabled_cores:
                    c_port = dedicated_ports.get(core.name, main_port)
                    c_elf = self._prepare_elf(core.elf_path) or resolved_elf
                    gdb = GdbMiClient(gdb_exe, extra_args=e2_cfg.extra_gdb_args)
                    init_res = await self._init_gdb_connection(gdb, host, c_port, c_elf, e2_cfg)
                    notes.extend([f"[{core.name}] {n}" for n in init_res["notes"]])
                    th_res = await gdb.send_mi("-thread-info", check=False)
                    threads = th_res.payload.get("threads", []) if th_res.ok else []
                    if not isinstance(threads, list):
                        threads = [threads]
                    gdb.sync_thread_states(threads)
                    self.cores[core.name] = CoreSession(
                        core_name=core.name,
                        gdb=gdb,
                        port=c_port,
                        thread_id=None,
                        elf_path=c_elf,
                        shared_gdb=False,
                    )
                self.active_core = enabled_cores[0].name
            else:
                # Single-port mode (single core or shared multi-core threads on one GDB instance)
                gdb = GdbMiClient(gdb_exe, extra_args=e2_cfg.extra_gdb_args)
                init_res = await self._init_gdb_connection(gdb, host, main_port, resolved_elf, e2_cfg)
                notes.extend(init_res["notes"])

                # Map GDB threads to RH850 cores
                th_res = await gdb.send_mi("-thread-info", check=False)
                threads = th_res.payload.get("threads", []) if th_res.ok else []
                if not isinstance(threads, list):
                    threads = [threads]
                gdb.sync_thread_states(threads)

                if len(enabled_cores) == 1 and not threads:
                    c = enabled_cores[0]
                    self.cores[c.name] = CoreSession(
                        core_name=c.name,
                        gdb=gdb,
                        port=main_port,
                        thread_id=None,
                        elf_path=resolved_elf,
                        shared_gdb=False,
                    )
                else:
                    is_shared = len(enabled_cores) > 1
                    used_ids: set[str] = set()
                    for idx, core in enumerate(enabled_cores):
                        matched_tid: str | None = None
                        for th in threads:
                            if not isinstance(th, dict):
                                continue
                            tid = str(th.get("id", ""))
                            tname = str(th.get("name", "") or th.get("target-id", ""))
                            if core.name.lower() in tname.lower() and tid not in used_ids:
                                matched_tid = tid
                                break
                        if matched_tid is None and idx < len(threads) and isinstance(threads[idx], dict):
                            cand = str(threads[idx].get("id", ""))
                            if cand and cand not in used_ids:
                                matched_tid = cand
                        if matched_tid:
                            used_ids.add(matched_tid)
                        self.cores[core.name] = CoreSession(
                            core_name=core.name,
                            gdb=gdb,
                            port=main_port,
                            thread_id=matched_tid,
                            elf_path=self._prepare_elf(core.elf_path) or resolved_elf,
                            shared_gdb=is_shared,
                        )
                self.active_core = enabled_cores[0].name

            # Auto-load configured register files (if not already loaded)
            for rf in cfg.register_files:
                if str(Path(rf).expanduser().resolve()) not in self.register_db.loaded_files:
                    with contextlib.suppress(Exception):
                        self.register_db.load_file(rf)

            flash_result = None
            if flash:
                flash_result = await self.flash_program(elf_path=resolved_elf)

            reset_result = None
            if reset:
                reset_result = await self.reset_target()

            self._last_connect_info = {
                "connected": True,
                "active_core": self.active_core,
                "cores": {
                    k: {"port": v.port, "thread_id": v.thread_id, "elf_path": v.elf_path, "shared_gdb": v.shared_gdb}
                    for k, v in self.cores.items()
                },
                "e2_server": server_info_dict,
                "gdb_executable": gdb_exe,
                "elf_path": resolved_elf,
                "notes": notes,
                "flash": flash_result,
                "reset": reset_result,
            }
            return dict(self._last_connect_info)
        except Exception:
            await self.disconnect()
            raise

    async def disconnect(self) -> dict[str, Any]:
        """Disconnect all GDB clients and stop managed e2-server-gdb."""
        closed_gdbs: set[int] = set()
        for cs in list(self.cores.values()):
            if id(cs.gdb) not in closed_gdbs:
                closed_gdbs.add(id(cs.gdb))
                with contextlib.suppress(Exception):
                    await cs.gdb.close()
        self.cores.clear()

        stopped_server = False
        if self.e2_server is not None:
            with contextlib.suppress(Exception):
                await self.e2_server.stop()
            stopped_server = True
            self.e2_server = None

        self._last_connect_info = {}
        return {"disconnected": True, "stopped_e2_server": stopped_server}

    async def shutdown(self) -> None:
        """Full cleanup on MCP server exit (disconnect target + close serial ports)."""
        await self.disconnect()
        self.serial_manager.close_all()

    def status(self) -> dict[str, Any]:
        """Return current connection, cores, register DB, live-watch, and serial status."""
        core_states = {}
        for k, cs in self.cores.items():
            core_states[k] = {
                "state": cs.gdb.state,
                "port": cs.port,
                "thread_id": cs.thread_id,
                "elf_path": cs.elf_path,
                "shared_gdb": cs.shared_gdb,
                "last_stop_event": cs.gdb.last_stop_event,
            }
        return {
            "connected": self.is_connected,
            "active_core": self.active_core if self.cores else None,
            "cores": core_states,
            "e2_server_alive": self.e2_server.is_alive() if self.e2_server else False,
            "e2_server_info": (
                {
                    "host": self.e2_server.info.host,
                    "main_port": self.e2_server.info.main_port,
                    "core_ports": self.e2_server.info.core_ports,
                    "pid": self.e2_server.info.pid,
                }
                if self.e2_server and self.e2_server.info
                else None
            ),
            "register_db_peripherals": len(self.register_db.peripherals),
            "register_db_files": self.register_db.loaded_files,
            "live_watch_count": len(self.live_watch.items),
            "serial_channels": self.serial_manager.list_open_channels(),
            "project_name": self.project_config.name if self.project_config else None,
        }

    def get_server_logs(self, lines: int = 100, stream: str = "both") -> dict[str, Any]:
        """Return recent e2-server-gdb and GDB/MI logs."""
        srv_logs = self.e2_server.get_logs(lines=lines, stream=stream) if self.e2_server else ""
        gdb_logs: dict[str, list[str]] = {}
        seen: set[int] = set()
        for k, cs in self.cores.items():
            if id(cs.gdb) not in seen:
                seen.add(id(cs.gdb))
                gdb_logs[k] = list(cs.gdb.log_buffer)[-lines:]
        return {"e2_server": srv_logs, "gdb_mi": gdb_logs}

    # --- Flash, Reset, Multi-Core ---

    async def flash_program(
        self,
        *,
        elf_path: str | None = None,
        verify: bool = False,
        reset_after: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Download firmware binary (.x/.elf/.abs) into RH850 Flash/RAM."""
        cs = await self.resolve_core(core)
        target_elf = self._prepare_elf(elf_path or cs.elf_path or (self.project_config.elf_path if self.project_config else None))
        if not target_elf:
            raise DebugError("No ELF/.x binary specified for flashing.")

        use_hs = bool(self.project_config and self.project_config.e2.renesas_handshake)
        if cs.gdb.state == "running":
            await cs.gdb.interrupt(
                timeout=5.0,
                thread_id=(cs.thread_id if cs.shared_gdb else None),
            )
        out_notes: list[str] = []
        await cs.gdb.send_cli("set remotetimeout 300", check=False)
        try:
            if use_hs:
                s = await cs.gdb.send_monitor("prg_download_start_on_connect", check=False)
                if s:
                    out_notes.append(s)
            escaped = escape_mi_string(target_elf)
            await cs.gdb.send_mi(f'-file-exec-and-symbols "{escaped}"', check=True)
            load_res = await cs.gdb.send_mi("-target-download", timeout=180.0, check=True)
            if use_hs:
                e = await cs.gdb.send_monitor("prg_download_end", check=False)
                if e:
                    out_notes.append(e)
            cs.elf_path = target_elf
        finally:
            await cs.gdb.send_cli("set remotetimeout 10", check=False)

        verify_output = None
        if verify:
            vres = await cs.gdb.send_cli("compare-sections", timeout=60.0, check=False)
            verify_output = vres.console_output.strip()

        reset_res = None
        if reset_after:
            reset_res = await self.reset_target(core=cs.core_name)

        return {
            "flashed": target_elf,
            "core": cs.core_name,
            "download_payload": load_res.payload,
            "console_output": load_res.console_output.strip(),
            "monitor_notes": out_notes,
            "verify_output": verify_output,
            "reset": reset_res,
        }

    async def reset_target(
        self,
        *,
        mode: str = "reset",
        halt_at_main: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Reset the RH850 target ('reset', 'halt', or 'force_reset')."""
        cs = await self.resolve_core(core)
        mon_cmd = "force_reset" if mode == "force_reset" else "reset halt" if mode == "halt" else "reset"
        out = await cs.gdb.send_monitor(mon_cmd, check=False)
        if "ERROR" in out.upper() or "undefined monitor" in out.lower():
            # Fallback to plain 'monitor reset'
            out = await cs.gdb.send_monitor("reset", check=False)

        stop_info = None
        if halt_at_main:
            bp_res = await cs.gdb.send_mi("-break-insert -t -h main", check=False)
            if not bp_res.ok:
                await cs.gdb.send_mi("-break-insert -t main", check=False)
            seq = cs.gdb.stop_seq
            await cs.gdb.send_mi("-exec-continue", check=False)
            stop_info = await cs.gdb.wait_for_stop(
                timeout=10.0,
                after_seq=seq,
                thread_id=(cs.thread_id if cs.shared_gdb else None),
            )
        return {"core": cs.core_name, "mode": mode, "monitor_output": out, "stop": stop_info}

    async def list_cores_and_threads(self) -> dict[str, Any]:
        """List configured RH850 cores and GDB threads across all connected clients."""
        if not self.cores:
            raise SessionNotConnectedError("No active RH850 debug session.")
        result_cores: list[dict[str, Any]] = []
        seen_gdbs: set[int] = set()
        threads_by_gdb: dict[int, list[dict[str, Any]]] = {}

        for name, cs in self.cores.items():
            gid = id(cs.gdb)
            if gid not in seen_gdbs:
                seen_gdbs.add(gid)
                tres = await cs.gdb.send_mi("-thread-info", check=False)
                tlist = tres.payload.get("threads", []) if tres.ok else []
                if not isinstance(tlist, list):
                    tlist = [tlist]
                cs.gdb.sync_thread_states(tlist)
                threads_by_gdb[gid] = tlist
            result_cores.append(
                {
                    "core": name,
                    "active": name == self.active_core,
                    "state": cs.gdb.state,
                    "port": cs.port,
                    "thread_id": cs.thread_id,
                    "shared_gdb": cs.shared_gdb,
                    "elf_path": cs.elf_path,
                    "threads": threads_by_gdb.get(gid, []),
                }
            )
        return {"active_core": self.active_core, "cores": result_cores}

    async def select_core(self, core_name: str, thread_id: str | None = None) -> dict[str, Any]:
        """Select active RH850 core (and optional GDB thread ID)."""
        cs = await self.resolve_core(core_name, select_thread=False)
        self.active_core = cs.core_name
        if thread_id is not None:
            cs.thread_id = str(thread_id)
        if cs.thread_id:
            await cs.gdb.send_mi(f"-thread-select {cs.thread_id}", check=False)
        return {
            "active_core": self.active_core,
            "port": cs.port,
            "thread_id": cs.thread_id,
            "state": cs.gdb.state,
        }

    # --- Execution Control ---

    async def resume(self, *, wait: bool = False, timeout: float = 10.0, all_cores: bool = False, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        seq = cs.gdb.stop_seq
        cmd = "-exec-continue --all" if all_cores else "-exec-continue"
        res = await cs.gdb.send_mi(cmd, check=False)
        if not res.ok and all_cores:
            res = await cs.gdb.send_mi("-exec-continue", check=True)
        elif not res.ok:
            raise GdbMiError(f"Continue failed: {res.error_message}")
        stop_event = None
        if wait:
            stop_event = await cs.gdb.wait_for_stop(
                timeout=timeout,
                after_seq=seq,
                thread_id=(cs.thread_id if cs.shared_gdb and not all_cores else None),
            )
        return {"core": cs.core_name, "state": cs.gdb.state, "stop": stop_event}

    async def halt(self, *, timeout: float = 5.0, all_cores: bool = False, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        stop = await cs.gdb.interrupt(
            timeout=timeout,
            thread_id=(cs.thread_id if cs.shared_gdb and not all_cores else None),
            all_threads=all_cores,
        )
        return {"core": cs.core_name, "state": cs.gdb.state, "stop": stop}

    async def wait_for_stop(self, *, timeout: float = 10.0, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        stop = await cs.gdb.wait_for_stop(
            timeout=timeout,
            thread_id=(cs.thread_id if cs.shared_gdb else None),
        )
        return {"core": cs.core_name, "state": cs.gdb.state, "stop": stop}

    async def step(self, kind: str, *, instruction: bool = False, count: int = 1, timeout: float = 10.0, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        cmd_map = {
            "into": "-exec-step-instruction" if instruction else "-exec-step",
            "over": "-exec-next-instruction" if instruction else "-exec-next",
            "out": "-exec-finish",
        }
        cmd = cmd_map[kind]
        last_stop: dict[str, Any] | None = None
        iters = 1 if kind == "out" else max(1, count)
        wait_tid = cs.thread_id if cs.shared_gdb else None
        for _ in range(iters):
            seq = cs.gdb.stop_seq
            await cs.gdb.send_mi(cmd, timeout=timeout, check=True)
            last_stop = await cs.gdb.wait_for_stop(
                timeout=timeout,
                after_seq=seq,
                thread_id=wait_tid,
            )
        return {"core": cs.core_name, "kind": kind, "instruction": instruction, "stop": last_stop}

    async def run_until(self, location: str, *, timeout: float = 15.0, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        seq = cs.gdb.stop_seq
        await cs.gdb.send_mi(f"-exec-until {location}", timeout=timeout, check=True)
        stop = await cs.gdb.wait_for_stop(
            timeout=timeout,
            after_seq=seq,
            thread_id=(cs.thread_id if cs.shared_gdb else None),
        )
        return {"core": cs.core_name, "location": location, "stop": stop}

    async def jump_to(self, location: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        res = await cs.gdb.send_cli(f"tbreak {location}", check=False)
        jres = await cs.gdb.send_cli(f"jump {location}", check=True)
        return {
            "core": cs.core_name,
            "location": location,
            "output": (res.console_output + jres.console_output).strip(),
        }

    async def run_to_function(self, function: str, *, hardware: bool = True, timeout: float = 15.0, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        flags = "-t -h" if hardware else "-t"
        bp = await cs.gdb.send_mi(f"-break-insert {flags} {function}", check=True)
        seq = cs.gdb.stop_seq
        await cs.gdb.send_mi("-exec-continue", check=True)
        stop = await cs.gdb.wait_for_stop(
            timeout=timeout,
            after_seq=seq,
            thread_id=(cs.thread_id if cs.shared_gdb else None),
        )
        return {"core": cs.core_name, "function": function, "breakpoint": bp.payload.get("bkpt"), "stop": stop}

    # --- Breakpoints & Watchpoints ---

    async def set_breakpoint(
        self,
        location: str,
        *,
        hardware: bool = True,
        temporary: bool = False,
        condition: str | None = None,
        ignore_count: int | None = None,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        base_flags: list[str] = []
        if hardware:
            base_flags.append("-h")
        if temporary:
            base_flags.append("-t")
        if condition:
            base_flags.append(f'-c "{escape_mi_string(condition)}"')
        if ignore_count is not None and ignore_count > 0:
            base_flags.append(f"-i {ignore_count}")

        loc_arg = f'"{escape_mi_string(location)}"' if (" " in location or "\\" in location) else location
        flags = list(base_flags)
        use_thread_flag = bool(cs.shared_gdb and cs.thread_id)
        if use_thread_flag:
            flags.append(f"-p {cs.thread_id}")
        cmd = f"-break-insert {' '.join(flags)} {loc_arg}".replace("  ", " ")
        res = await cs.gdb.send_mi(cmd, check=False)
        if not res.ok and use_thread_flag:
            fallback_cmd = f"-break-insert {' '.join(base_flags)} {loc_arg}".replace("  ", " ")
            res = await cs.gdb.send_mi(fallback_cmd, check=True)
        elif not res.ok:
            raise GdbMiError(f"GDB command failed ({cmd}): {res.error_message}")
        return {"core": cs.core_name, "breakpoint": res.payload.get("bkpt", res.payload)}

    async def set_watchpoint(
        self,
        expression: str,
        *,
        mode: str = "write",
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        flag = "-r" if mode == "read" else "-a" if mode in ("access", "both", "rw") else ""
        cmd = f"-break-watch {flag} {expression}".replace("  ", " ")
        res = await cs.gdb.send_mi(cmd, check=True)
        return {"core": cs.core_name, "mode": mode, "watchpoint": res.payload}

    async def list_breakpoints(self, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        res = await cs.gdb.send_mi("-break-list", check=True)
        table = res.payload.get("BreakpointTable", {})
        body = table.get("body", []) if isinstance(table, dict) else []
        bkpts = unwrap_mi_items(body, "bkpt") if isinstance(body, list) else []
        return {"core": cs.core_name, "count": len(bkpts), "breakpoints": bkpts}

    async def delete_breakpoint(self, number: int | str | None = None, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        if number is None or str(number) == "*":
            await cs.gdb.send_mi("-break-delete", check=True)
            return {"deleted": "all"}
        await cs.gdb.send_mi(f"-break-delete {number}", check=True)
        return {"deleted": str(number)}

    async def toggle_breakpoint(self, number: int, enabled: bool, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        cmd = f"-break-enable {number}" if enabled else f"-break-disable {number}"
        await cs.gdb.send_mi(cmd, check=True)
        return {"number": number, "enabled": enabled}

    async def set_breakpoint_condition(self, number: int, condition: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        await cs.gdb.send_mi(f'-break-condition {number} {condition}', check=True)
        return {"number": number, "condition": condition}

    # --- Inspection & Disassembly ---

    async def get_backtrace(self, *, max_frames: int = 30, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        res = await cs.gdb.send_mi(f"-stack-list-frames 0 {max(0, max_frames - 1)}", check=True)
        frames = unwrap_mi_items(extract_list(res.payload, "stack"), "frame")
        return {"core": cs.core_name, "count": len(frames), "frames": frames}

    async def select_frame(self, level: int, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        await cs.gdb.send_mi(f"-stack-select-frame {level}", check=True)
        info = await cs.gdb.send_mi("-stack-info-frame", check=False)
        return {"core": cs.core_name, "level": level, "frame": info.payload.get("frame")}

    async def get_locals(self, *, include_args: bool = True, frame: int | None = None, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        lvl = frame
        if lvl is not None:
            await cs.gdb.send_mi(f"-stack-select-frame {lvl}", check=True)
        res = await cs.gdb.send_mi("-stack-list-locals --simple-values", check=True)
        locals_list = extract_list(res.payload, "locals")
        args_list: list[Any] = []
        if include_args:
            if lvl is None:
                info = await cs.gdb.send_mi("-stack-info-frame", check=False)
                f_info = info.payload.get("frame") if info.ok else None
                parsed_lvl = normalize_gdb_int(f_info.get("level")) if isinstance(f_info, dict) else None
                lvl = parsed_lvl if parsed_lvl is not None else 0
            ares = await cs.gdb.send_mi(f"-stack-list-arguments --simple-values {lvl} {lvl}", check=False)
            if ares.ok:
                stack_args = unwrap_mi_items(extract_list(ares.payload, "stack-args"), "frame")
                if stack_args:
                    args_list = extract_list(stack_args[0], "args")
        return {"core": cs.core_name, "locals": locals_list, "arguments": args_list}

    async def evaluate_expression(self, expression: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        escaped = escape_mi_string(expression)
        res = await cs.gdb.send_mi(f'-data-evaluate-expression "{escaped}"', check=True)
        return {"core": cs.core_name, "expression": expression, "value": res.payload.get("value")}

    async def set_variable(self, expression: str, value: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        await cs.gdb.send_cli(f"set var {expression} = {value}", check=True)
        verify = await cs.gdb.send_mi(f'-data-evaluate-expression "{escape_mi_string(expression)}"', check=False)
        return {
            "core": cs.core_name,
            "expression": expression,
            "new_value": verify.payload.get("value") if verify.ok else value,
        }

    async def get_source_context(
        self,
        *,
        file_path: str | None = None,
        line: int | None = None,
        context_lines: int = 10,
        core: str | None = None,
    ) -> dict[str, Any]:
        if file_path is None or line is None:
            bt = await self.get_backtrace(max_frames=1, core=core)
            if not bt["frames"]:
                raise DebugError("No stack frame available to determine source location.")
            f0 = bt["frames"][0]
            file_path = file_path or f0.get("fullname") or f0.get("file")
            if line is None and f0.get("line"):
                line = int(f0["line"])
        if not file_path or line is None:
            raise DebugError("Source file/line information unavailable (missing DWARF debug info?).")

        p = Path(file_path)
        if not p.exists():
            return {"file": file_path, "line": line, "error": "Source file not found on local disk."}
        all_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, line - context_lines)
        end = min(len(all_lines), line + context_lines)
        excerpt = [
            f"{'>' if ln == line else ' '} {ln:5d} | {all_lines[ln - 1]}"
            for ln in range(start, end + 1)
        ]
        return {"file": str(p), "line": line, "start_line": start, "end_line": end, "source": "\n".join(excerpt)}

    async def disassemble(
        self,
        *,
        start_addr: str | None = None,
        end_addr: str | None = None,
        count: int = 20,
        mixed: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        mode = 1 if mixed else 0
        if start_addr is None:
            pc_res = await cs.gdb.read_registers_by_names(["pc"])
            pc_val = normalize_gdb_int(_get_reg_ci(pc_res, "pc"))
            if pc_val is None:
                raise DebugError("Cannot determine current PC for disassembly.")
            start_int = pc_val
        else:
            start_int = normalize_gdb_int(start_addr)
            if start_int is None:
                escaped = escape_mi_string(start_addr)
                ev = await cs.gdb.send_mi(f'-data-evaluate-expression "{escaped}"', check=True)
                start_int = normalize_gdb_int(ev.payload.get("value"))
                if start_int is None:
                    raise DebugError(f"Cannot resolve address expression: {start_addr}")

        end_int = normalize_gdb_int(end_addr) if end_addr else start_int + max(count, 1) * 4
        res = await cs.gdb.send_mi(
            f"-data-disassemble -s 0x{start_int:x} -e 0x{end_int:x} -- {mode}",
            check=True,
        )
        return {
            "core": cs.core_name,
            "start": hex(start_int),
            "end": hex(end_int),
            "asm_insns": extract_list(res.payload, "asm_insns"),
        }

    async def resolve_symbol(self, query: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        addr = normalize_gdb_int(query)
        cli_cmd = f"info symbol 0x{addr:x}" if addr is not None else f"info address {query}"
        res = await cs.gdb.send_cli(cli_cmd, check=False)
        elf_lookup = None
        if addr is not None and cs.elf_path and Path(cs.elf_path).exists():
            with contextlib.suppress(Exception):
                elf_lookup = lookup_address_in_elf(cs.elf_path, addr)
        return {
            "core": cs.core_name,
            "query": query,
            "gdb_output": res.console_output.strip(),
            "elf_lookup": elf_lookup,
        }

    # --- Registers & RH850 Fault Analysis ---

    async def read_registers(
        self,
        *,
        names: list[str] | None = None,
        fmt: str = "x",
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        vals = await cs.gdb.read_registers_by_names(names=names, fmt=fmt)
        return {"core": cs.core_name, "count": len(vals), "registers": vals}

    async def write_register(self, name: str, value: str, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        await cs.gdb.send_cli(f"set ${name} = {value}", check=True)
        updated = await cs.gdb.read_registers_by_names([name])
        val_out = _get_reg_ci(updated, name)
        return {"core": cs.core_name, "register": name, "value": val_out if val_out is not None else value}

    async def read_rh850_system_registers(
        self,
        *,
        group: str = "basic",
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        if group == "all":
            target_names = ALL_SYSTEM_REGISTERS
        elif group in SYSTEM_REGISTER_GROUPS:
            target_names = SYSTEM_REGISTER_GROUPS[group]
        else:
            raise DebugError(
                f"Unknown RH850 system register group '{group}'. Valid: {list(SYSTEM_REGISTER_GROUPS.keys()) + ['all']}"
            )
        vals = await cs.gdb.read_registers_by_names(target_names, fmt="x")
        return {"core": cs.core_name, "group": group, "count": len(vals), "registers": vals}

    async def analyze_rh850_fault(self, *, core: str | None = None) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        key_regs = [
            *SYSTEM_REGISTER_GROUPS["basic"],
            "mea",
            "mei",
            "mpm",
            "peid",
            "ispr",
            "pmr",
            "r3",
            "r31",
            "pc",
        ]
        raw_vals = await cs.gdb.read_registers_by_names(key_regs, fmt="x")
        int_regs: dict[str, int] = {}
        for k, v in raw_vals.items():
            iv = normalize_gdb_int(v)
            if iv is not None:
                int_regs[k.lower()] = iv

        # Resolve symbols for PC, faulting PC, and MEA
        async def _sym(addr: int | None) -> dict[str, Any] | None:
            if addr is None:
                return None
            out: dict[str, Any] = {"address": hex(addr)}
            if cs.elf_path and Path(cs.elf_path).exists():
                with contextlib.suppress(Exception):
                    out["elf"] = lookup_address_in_elf(cs.elf_path, addr)
            sres = await cs.gdb.send_cli(f"info symbol 0x{addr:x}", check=False)
            if sres.ok and sres.console_output.strip():
                out["gdb"] = sres.console_output.strip()
            return out

        pc_sym = await _sym(int_regs.get("pc"))
        fault_addr = int_regs.get("fepc") if int_regs.get("feic") else int_regs.get("eipc")
        fault_sym = await _sym(fault_addr)
        mea_sym = await _sym(int_regs.get("mea"))

        analysis = build_fault_analysis(
            int_regs,
            pc_symbol=pc_sym,
            fault_pc_symbol=fault_sym,
            mea_symbol=mea_sym,
        )
        analysis["core"] = cs.core_name
        analysis["raw_registers"] = raw_vals
        return analysis

    async def get_debug_snapshot(self, *, core: str | None = None) -> dict[str, Any]:
        """Single-call rich debug context snapshot: stop reason, fault check, backtrace, locals, key regs, source, disassembly."""
        cs = await self.resolve_core(core)
        snapshot: dict[str, Any] = {
            "core": cs.core_name,
            "state": cs.gdb.state,
            "last_stop_event": cs.gdb.last_stop_event,
        }
        if cs.gdb.state != "halted":
            snapshot["note"] = "Target is running. Call halt() first or use live_watch_read() for non-halting inspection."
            return snapshot

        with contextlib.suppress(Exception):
            snapshot["backtrace"] = (await self.get_backtrace(max_frames=10, core=cs.core_name))["frames"]
        with contextlib.suppress(Exception):
            snapshot["locals"] = await self.get_locals(core=cs.core_name)
        with contextlib.suppress(Exception):
            snapshot["source"] = await self.get_source_context(context_lines=6, core=cs.core_name)
        with contextlib.suppress(Exception):
            snapshot["disassembly"] = (await self.disassemble(count=10, mixed=False, core=cs.core_name))["asm_insns"]
        with contextlib.suppress(Exception):
            snapshot["registers"] = (
                await self.read_registers(
                    names=[*GPR_NAMES[:4], "r31", "pc", "psw", "eipc", "eiic", "fepc", "feic", "mea"],
                    core=cs.core_name,
                )
            )["registers"]
        with contextlib.suppress(Exception):
            fa = await self.analyze_rh850_fault(core=cs.core_name)
            snapshot["fault_summary"] = fa["summary"]
            if fa["active_exception_level"] != "NORMAL":
                snapshot["fault_analysis"] = fa
        return snapshot

    # --- Memory ---

    @staticmethod
    def _format_hexdump(base_addr: int, data: bytes, word_size: int = 1) -> str:
        lines: list[str] = []
        for off in range(0, len(data), 16):
            row = data[off : off + 16]
            if word_size == 4:
                words = [
                    f"{int.from_bytes(row[i : i + 4], 'little'):08x}"
                    for i in range(0, len(row) - (len(row) % 4), 4)
                ]
                hex_part = " ".join(words)
            elif word_size == 2:
                words = [
                    f"{int.from_bytes(row[i : i + 2], 'little'):04x}"
                    for i in range(0, len(row) - (len(row) % 2), 2)
                ]
                hex_part = " ".join(words)
            else:
                hex_part = " ".join(f"{b:02x}" for b in row)
            ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
            lines.append(f"0x{base_addr + off:08X}  {hex_part:<47}  |{ascii_part}|")
        return "\n".join(lines)

    async def read_memory(
        self,
        address: str | int,
        length: int = 64,
        *,
        word_size: int = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        addr = address if isinstance(address, int) else normalize_gdb_int(address)
        if addr is None:
            escaped = escape_mi_string(address)
            ev = await cs.gdb.send_mi(f'-data-evaluate-expression "{escaped}"', check=True)
            addr = normalize_gdb_int(ev.payload.get("value"))
        if addr is None:
            raise DebugError(f"Invalid memory address: {address}")
        data = await cs.gdb.read_memory_bytes(addr, length)
        return {
            "core": cs.core_name,
            "address": hex(addr),
            "length": len(data),
            "hex": data.hex(),
            "hexdump": self._format_hexdump(addr, data, word_size=word_size),
        }

    async def write_memory(
        self,
        address: str | int,
        hex_data: str,
        *,
        word_size: int = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        addr = address if isinstance(address, int) else normalize_gdb_int(address)
        if addr is None:
            raise DebugError(f"Invalid memory address: {address}")
        clean = hex_data.replace(" ", "").replace("0x", "").replace(",", "")
        data = bytes.fromhex(clean)
        await cs.gdb.write_memory_bytes(addr, data, word_size=word_size)
        return {
            "core": cs.core_name,
            "address": hex(addr),
            "bytes_written": len(data),
            "word_size": word_size,
        }

    async def fill_memory(
        self,
        address: str | int,
        length: int,
        pattern_hex: str,
        *,
        word_size: int = 4,
        core: str | None = None,
    ) -> dict[str, Any]:
        clean = pattern_hex.replace(" ", "").replace("0x", "")
        pat = bytes.fromhex(clean)
        if not pat:
            raise DebugError("fill pattern_hex must not be empty.")
        repeats = (length + len(pat) - 1) // len(pat)
        payload = (pat * repeats)[:length]
        return await self.write_memory(address, payload.hex(), word_size=word_size, core=core)

    async def search_memory(
        self,
        start_address: str | int,
        length: int,
        pattern_hex: str,
        *,
        max_hits: int = 32,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        addr = start_address if isinstance(start_address, int) else normalize_gdb_int(start_address)
        if addr is None:
            raise DebugError(f"Invalid start_address: {start_address}")
        needle = bytes.fromhex(pattern_hex.replace(" ", "").replace("0x", ""))
        if not needle:
            raise DebugError("pattern_hex must not be empty.")
        haystack = await cs.gdb.read_memory_bytes(addr, length)
        hits: list[str] = []
        idx = 0
        while len(hits) < max_hits:
            pos = haystack.find(needle, idx)
            if pos == -1:
                break
            hits.append(hex(addr + pos))
            idx = pos + 1
        return {"core": cs.core_name, "pattern_hex": needle.hex(), "hit_count": len(hits), "hits": hits}

    async def dump_memory_to_file(
        self,
        address: str | int,
        length: int,
        output_path: str,
        *,
        core: str | None = None,
    ) -> dict[str, Any]:
        cs = await self.resolve_core(core)
        addr = address if isinstance(address, int) else normalize_gdb_int(address)
        if addr is None:
            raise DebugError(f"Invalid address: {address}")
        data = await cs.gdb.read_memory_bytes(addr, length)
        out_p = Path(output_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(data)
        return {"core": cs.core_name, "address": hex(addr), "bytes_written": len(data), "file": str(out_p)}

    async def load_binary_to_memory(
        self,
        address: str | int,
        input_path: str,
        *,
        word_size: int = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        in_p = Path(input_path).expanduser().resolve()
        if not in_p.exists():
            raise DebugError(f"Binary input file not found: {in_p}")
        data = in_p.read_bytes()
        res = await self.write_memory(address, data.hex(), word_size=word_size, core=core)
        res["source_file"] = str(in_p)
        return res

    # --- Peripheral SFR / SVD ---

    async def read_peripheral_register(
        self,
        peripheral: str,
        register: str,
        *,
        core: str | None = None,
    ) -> dict[str, Any]:
        reg_def = self.register_db.get_register(peripheral, register)
        cs = await self.resolve_core(core)
        byte_len = max(1, reg_def.size_bits // 8)
        raw_bytes = await cs.gdb.read_memory_bytes(reg_def.address, byte_len)
        raw_val = int.from_bytes(raw_bytes, byteorder="little", signed=False)
        decoded = self.register_db.decode_value(reg_def, raw_val)
        decoded["core"] = cs.core_name
        return decoded

    async def write_peripheral_register(
        self,
        peripheral: str,
        register: str,
        *,
        raw_value: int | str | None = None,
        bitfields: dict[str, int | str] | None = None,
        read_back: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        reg_def = self.register_db.get_register(peripheral, register)
        cs = await self.resolve_core(core)
        byte_len = max(1, reg_def.size_bits // 8)

        if bitfields:
            cur_bytes = await cs.gdb.read_memory_bytes(reg_def.address, byte_len)
            base_val = int.from_bytes(cur_bytes, byteorder="little", signed=False)
            new_val = self.register_db.encode_bitfields(reg_def, base_val, bitfields)
        elif raw_value is not None:
            parsed = raw_value if isinstance(raw_value, int) else normalize_gdb_int(raw_value)
            if parsed is None:
                raise DebugError(f"Invalid raw_value: {raw_value}")
            new_val = parsed & ((1 << max(reg_def.size_bits, 8)) - 1)
        else:
            raise DebugError("Provide either raw_value or bitfields to write a peripheral register.")

        data = new_val.to_bytes(byte_len, byteorder="little", signed=False)
        await cs.gdb.write_memory_bytes(reg_def.address, data, word_size=byte_len if byte_len in (1, 2, 4) else 1)

        result: dict[str, Any] = {
            "core": cs.core_name,
            "peripheral": reg_def.peripheral,
            "register": reg_def.name,
            "address": hex(reg_def.address),
            "written_value": f"0x{new_val:0{byte_len * 2}X}",
            "bus_width_bytes": byte_len,
        }
        if read_back:
            rb_bytes = await cs.gdb.read_memory_bytes(reg_def.address, byte_len)
            rb_val = int.from_bytes(rb_bytes, byteorder="little", signed=False)
            result["read_back"] = self.register_db.decode_value(reg_def, rb_val)
        return result

    # --- Stack Watermark, PTimer, Trace, Raw GDB ---

    async def check_stack_usage(
        self,
        stack_start: str | int,
        stack_size: int,
        *,
        fill_pattern: str = "A5A5A5A5",
        grows_down: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Analyze stack high-watermark usage and current SP (r3) headroom."""
        cs = await self.resolve_core(core)
        start = stack_start if isinstance(stack_start, int) else normalize_gdb_int(stack_start)
        if start is None:
            raise DebugError(f"Invalid stack_start address: {stack_start}")
        pat = bytes.fromhex(fill_pattern.replace(" ", "").replace("0x", ""))
        if not pat:
            raise DebugError("fill_pattern must not be empty.")
        data = await cs.gdb.read_memory_bytes(start, stack_size)

        pat_len = len(pat)
        unused_bytes = 0
        if grows_down:
            for i in range(0, len(data) - pat_len + 1, pat_len):
                if data[i : i + pat_len] == pat:
                    unused_bytes += pat_len
                else:
                    break
        else:
            for i in range(len(data) - pat_len, -1, -pat_len):
                if data[i : i + pat_len] == pat:
                    unused_bytes += pat_len
                else:
                    break

        used_bytes = stack_size - unused_bytes
        sp_regs = await cs.gdb.read_registers_by_names(["r3"])
        sp_val = normalize_gdb_int(_get_reg_ci(sp_regs, "r3"))
        sp_in_bounds = (start <= sp_val <= start + stack_size) if sp_val is not None else None
        pct = round((used_bytes / stack_size) * 100.0, 2) if stack_size > 0 else 0.0
        return {
            "core": cs.core_name,
            "stack_start": hex(start),
            "stack_end": hex(start + stack_size),
            "stack_size_bytes": stack_size,
            "used_watermark_bytes": used_bytes,
            "unused_bytes": unused_bytes,
            "usage_percent": pct,
            "current_sp_r3": hex(sp_val) if sp_val is not None else None,
            "sp_in_bounds": sp_in_bounds,
            "overflow_warning": bool(pct >= 90.0 or sp_in_bounds is False),
        }

    async def performance_timer(self, action: str = "read", *, channel: int = 0, core: str | None = None) -> dict[str, Any]:
        """Control/read RH850 E2 Performance Timer via Renesas monitor command."""
        cs = await self.resolve_core(core)
        cmd_map = {
            "start": f"ptimer start {channel}",
            "stop": f"ptimer stop {channel}",
            "read": f"ptimer read {channel}",
            "reset": f"ptimer reset {channel}",
        }
        mon = cmd_map.get(action.lower())
        if not mon:
            raise DebugError(f"Unsupported ptimer action '{action}'. Valid: {list(cmd_map.keys())}")
        out = await cs.gdb.send_monitor(mon, check=False)
        return {"core": cs.core_name, "action": action, "channel": channel, "output": out}

    async def trace_control(self, action: str = "status", *, args: str = "", core: str | None = None) -> dict[str, Any]:
        """Control/read RH850 E2 hardware trace via Renesas monitor command."""
        cs = await self.resolve_core(core)
        valid = ("start", "stop", "dump", "clear", "status", "config")
        if action.lower() not in valid:
            raise DebugError(f"Unsupported trace action '{action}'. Valid: {valid}")
        mon = f"trace {action.lower()} {args}".strip()
        out = await cs.gdb.send_monitor(mon, check=False)
        return {"core": cs.core_name, "action": action, "output": out}

    async def raw_command(self, command: str, *, mode: str = "cli", core: str | None = None) -> dict[str, Any]:
        """Execute an arbitrary GDB CLI, GDB/MI, or Renesas monitor command."""
        cs = await self.resolve_core(core)
        if mode == "mi":
            res = await cs.gdb.send_mi(command, check=False)
            return {
                "core": cs.core_name,
                "mode": mode,
                "status": res.status,
                "payload": res.payload,
                "console_output": res.console_output,
                "target_output": res.target_output,
                "log_output": res.log_output,
            }
        if mode == "monitor":
            out = await cs.gdb.send_monitor(command, check=False)
            return {"core": cs.core_name, "mode": mode, "output": out}
        res = await cs.gdb.send_cli(command, check=False)
        return {
            "core": cs.core_name,
            "mode": "cli",
            "status": res.status,
            "console_output": res.console_output,
            "target_output": res.target_output,
            "log_output": res.log_output,
        }
