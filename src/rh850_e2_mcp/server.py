"""MCP Server definition exposing complete Renesas RH850 FSP + E2 Emulator debugging tools."""

from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .build.builder import build_rh850_project, convert_ccrh_abs_to_x
from .config import (
    BuildConfig,
    CoreConfig,
    ProjectConfig,
    get_starter_kit_preset,
    load_project_config,
    save_project_config,
)
from .discovery import discover_renesas_environment
from .exceptions import DebugError
from .gdb.e2_server import patch_raw_server_args
from .gdb.rh850_arch import GPR_ALIASES, GPR_NAMES, SYSTEM_REGISTER_GROUPS
from .gdb.session_manager import DebugSessionManager
from .parsers.elf_map_parser import inspect_elf_binary, lookup_address_in_elf, parse_ccrh_map_file
from .parsers.fsp_parser import parse_fsp_configuration_xml
from .parsers.launch_parser import (
    parse_e2studio_launch_xml,
    parse_raw_server_options,
    parse_vscode_launch_json,
)
from .smoke_test import run_smoke_test

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])

SERVER_INSTRUCTIONS = """
You are controlling a complete Renesas RH850 FSP + E2 Emulator debugging MCP server (rh850-e2-debug).
Recommended workflows:
1. Discovery first: call `doctor_environment(project_dir)` and `discover_project_configs(project_dir)` to find e2-server-gdb, RH850 GDB, CC-RH, launch.json/.launch files, configuration.xml, binaries (.x/.elf/.abs), .map, and SVD/SFRX files.
2. Import settings via `import_launch_config` (supports VS Code launch.json, e2 studio .launch XML, and raw '[Raw options]' lines).
3. Connect with `connect_target(...)` — manages e2-server-gdb automatically (single-core or multi-core PE0/PE1, single-port shared or dual-port dedicated GDB).
4. After any stop/crash, call `get_debug_snapshot()` for full context, and `analyze_rh850_fault()` whenever an RH850 exception (MDP, MIP, RIE, MAE, SYSERR, UCPOP, PIE, FENMI, EIINT) occurs.
5. Prefer hardware breakpoints (`hardware=True`) on RH850 internal Flash (software breakpoints only work in RAM unless Flash BP is configured).
6. While the target runs, use `live_watch_add` / `live_watch_read` / `live_watch_sample` / `live_watch_wait_until` instead of halting unnecessarily.
7. For peripheral debugging, load SVD/SFRX/JSON definitions via `load_register_definitions` and use `read_peripheral_register` / `write_peripheral_register` (handles RH850 8/16/32-bit bus-width writes and masked bitfield RMW automatically).
8. For edit-build-test loops, use `build_and_flash` (auto-converts CC-RH .abs -> .x via renesas_cc_converter) and `serial_wait_for` to verify UART output in parallel.
""".strip()


def _wrap_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Convert domain/runtime exceptions into MCP ToolError so the model sees actionable details."""
    import inspect

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except ToolError:
                raise
            except (DebugError, FileNotFoundError, ValueError, TimeoutError, OSError) as exc:
                raise ToolError(str(exc)) from exc

        return async_wrapper

    @functools.wraps(fn)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except (DebugError, FileNotFoundError, ValueError, TimeoutError, OSError) as exc:
            raise ToolError(str(exc)) from exc

    return sync_wrapper


def create_mcp_server(
    session: DebugSessionManager | None = None,
    config_path: str | None = None,
) -> tuple[MCPServer, DebugSessionManager]:
    """Create and configure the MCPServer instance and its backing DebugSessionManager."""
    if session is None:
        initial_cfg = load_project_config(config_path) if config_path else None
        session = DebugSessionManager(project_config=initial_cfg)

    mcp = MCPServer(
        name="rh850-e2-debug",
        title="RH850 FSP + E2 Emulator Debugger",
        description="Complete debugging, inspection, SFR/SVD, Live-Watch, CC-RH build/flash, and UART MCP server for Renesas RH850 FSP projects with the E2 Emulator.",
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
    )

    # =========================================================================
    # 1. Environment & Project Discovery
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    def doctor_environment(project_dir: str | None = None) -> dict[str, Any]:
        """Detect installed Renesas RH850 tools (e2-server-gdb, RH850 GDB, CC-RH, rlink, converter, e2studioc, IoFiles) and optional project artifacts."""
        return discover_renesas_environment(project_dir).model_dump()

    @mcp.tool()
    @_wrap_errors
    def discover_project_configs(project_dir: str) -> dict[str, Any]:
        """Scan an RH850 FSP project directory for launch.json, .launch, configuration.xml, CMake files, .x/.elf/.abs binaries, .map, and .svd/.sfrx files."""
        env = discover_renesas_environment(project_dir)
        if env.project is None:
            raise FileNotFoundError(f"Project directory not found: {project_dir}")
        return env.project.model_dump()

    @mcp.tool()
    @_wrap_errors
    def import_launch_config(
        source: str,
        source_type: Literal["auto", "vscode", "e2studio", "raw"] = "auto",
        config_name: str | None = None,
        workspace_dir: str | None = None,
        apply_to_session: bool = True,
    ) -> dict[str, Any]:
        """Import debug settings from VS Code launch.json, e2 studio .launch XML, or a pasted '[Raw options]' e2-server-gdb command line."""
        stype = source_type
        if stype == "auto":
            low = source.strip().lower()
            if "e2-server-gdb" in low or low.startswith("[raw options]") or "-umfreq=" in low or "-ucore=" in low:
                stype = "raw"
            elif low.endswith(".launch"):
                stype = "e2studio"
            else:
                stype = "vscode"

        if stype == "raw":
            e2_cfg = parse_raw_server_options(source)
            base_cfg = session.project_config.model_copy(deep=True) if session.project_config else ProjectConfig()
            base_cfg.e2 = e2_cfg
            imported_list = [base_cfg]
        elif stype == "e2studio":
            imported_list = [parse_e2studio_launch_xml(source, workspace_dir=workspace_dir)]
        else:
            imported_list = parse_vscode_launch_json(
                source, config_name=config_name, workspace_dir=workspace_dir
            )
            if not imported_list:
                raise ValueError(f"No matching RH850 launch configurations found in '{source}'.")

        chosen = imported_list[0]
        if apply_to_session:
            if session.project_config:
                merged = session.project_config.model_copy(deep=True)
                merged.name = chosen.name
                if chosen.project_dir:
                    merged.project_dir = chosen.project_dir
                if chosen.elf_path:
                    merged.elf_path = chosen.elf_path
                merged.e2 = chosen.e2
                session.project_config = merged
            else:
                session.project_config = chosen

        return {
            "source_type": stype,
            "applied": apply_to_session,
            "config_count": len(imported_list),
            "selected": chosen.model_dump(),
            "all_configs": [c.name for c in imported_list],
        }

    @mcp.tool()
    @_wrap_errors
    def inspect_fsp_project(config_xml_path: str | None = None) -> dict[str, Any]:
        """Parse an RH850 FSP configuration.xml (device, board, toolchain, cores, clocks, pins, FSP modules/stacks, interrupts)."""
        path = config_xml_path or (session.project_config.fsp_config_xml if session.project_config else None)
        if not path:
            raise ValueError("Provide config_xml_path or configure fsp_config_xml first.")
        return parse_fsp_configuration_xml(path).model_dump()

    @mcp.tool()
    @_wrap_errors
    def inspect_binary(
        path: str | None = None,
        symbol_filter: str | None = None,
        lookup_address: str | None = None,
        limit: int = 100,
        sort_by: Literal["address", "size", "name"] = "address",
    ) -> dict[str, Any]:
        """Inspect an ELF/.x/.abs binary (sections, ROM/RAM totals, symbols, DWARF units) or a CC-RH OptLinker .map file."""
        target = path or (session.project_config.elf_path if session.project_config else None)
        if not target:
            raise ValueError("Provide binary/map path or configure elf_path first.")
        p = Path(target).expanduser().resolve()
        if p.suffix.lower() == ".map":
            return parse_ccrh_map_file(p).model_dump()
        if lookup_address is not None:
            addr = int(lookup_address, 0)
            return lookup_address_in_elf(p, addr)
        return inspect_elf_binary(p, symbol_filter=symbol_filter, limit=limit, sort_by=sort_by).model_dump()

    @mcp.tool()
    @_wrap_errors
    def save_or_get_config(
        action: Literal["get", "save", "load", "update"] = "get",
        file_path: str | None = None,
        config_json: str | None = None,
    ) -> dict[str, Any]:
        """Get, update, load, or save the active RH850 ProjectConfig JSON."""
        if action == "get":
            return (session.project_config or ProjectConfig()).model_dump()
        if action == "load":
            if not file_path:
                raise ValueError("file_path is required when action='load'.")
            session.project_config = load_project_config(file_path)
            for rf in session.project_config.register_files:
                session.register_db.load_file(rf)
            return session.project_config.model_dump()
        if action == "update":
            if not config_json:
                raise ValueError("config_json is required when action='update'.")
            patch = json.loads(config_json)
            current = (session.project_config or ProjectConfig()).model_dump()
            for k, v in patch.items():
                if isinstance(v, dict) and isinstance(current.get(k), dict):
                    current[k].update(v)
                else:
                    current[k] = v
            session.project_config = ProjectConfig.model_validate(current)
            return session.project_config.model_dump()
        if not file_path:
            raise ValueError("file_path is required when action='save'.")
        saved = save_project_config(session.project_config or ProjectConfig(), file_path)
        return {"saved": str(saved)}

    # =========================================================================
    # 2. Session & E2 Server Lifecycle
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def connect_target(
        device: str | None = None,
        emulator: str | None = None,
        elf_path: str | None = None,
        main_clock_mhz: float | None = None,
        lpd_type: int | None = None,
        power_target: bool | None = None,
        supply_voltage: Literal["3.3V", "5.5V"] | None = None,
        security_id: str | None = None,
        cores: list[dict[str, Any]] | None = None,
        attach_existing_server: bool | None = None,
        host: str | None = None,
        port: int | None = None,
        flash: bool = False,
        reset: bool = False,
        startup_timeout: float = 25.0,
    ) -> dict[str, Any]:
        """Start (or attach to) e2-server-gdb and connect RH850 GDB client(s) for single- or multi-core debugging."""
        overrides: dict[str, Any] = {}
        if device is not None:
            overrides["device"] = device
        if emulator is not None:
            overrides["emulator"] = emulator
        if main_clock_mhz is not None:
            overrides["main_clock_mhz"] = main_clock_mhz
        if lpd_type is not None:
            overrides["lpd_type"] = lpd_type
        if power_target is not None:
            overrides["power_target"] = power_target
        if supply_voltage is not None:
            overrides["supply_voltage"] = supply_voltage
        if security_id is not None:
            overrides["security_id"] = security_id
        if cores is not None:
            overrides["cores"] = [CoreConfig.model_validate(c) for c in cores]
        return await session.connect(
            e2_overrides=overrides,
            elf_path=elf_path,
            flash=flash,
            reset=reset,
            attach_existing_server=attach_existing_server,
            server_host=host,
            server_port=port,
            startup_timeout=startup_timeout,
        )

    @mcp.tool()
    @_wrap_errors
    async def disconnect_target() -> dict[str, Any]:
        """Disconnect GDB client(s) and stop the managed e2-server-gdb process."""
        return await session.disconnect()

    @mcp.tool()
    @_wrap_errors
    async def smoke_test_target(
        preset: Literal["u2a16", "u2a16-single", "u2a8", "u2a6"] | None = None,
        device: str | None = None,
        emulator: str | None = None,
        main_clock_mhz: float | None = None,
        lpd_type: int | None = None,
        power_target: bool | None = None,
        supply_voltage: Literal["3.3V", "5.5V"] | None = None,
        elf_path: str | None = None,
        flash: bool = False,
        verify: bool = False,
        read_addr: str | None = None,
        startup_timeout: float = 25.0,
        keep_connected: bool = False,
    ) -> dict[str, Any]:
        """Run an end-to-end E2 Emulator + RH850 target verification smoke test (supports U2A Starter Kit presets)."""
        if preset is not None:
            cfg = get_starter_kit_preset(preset)
            if session.project_config is not None:
                if session.project_config.e2.server_executable:
                    cfg.e2.server_executable = session.project_config.e2.server_executable
                if session.project_config.e2.gdb_executable:
                    cfg.e2.gdb_executable = session.project_config.e2.gdb_executable
                if session.project_config.project_dir:
                    cfg.project_dir = session.project_config.project_dir
        elif session.project_config is not None:
            cfg = session.project_config.model_copy(deep=True)
        else:
            cfg = ProjectConfig()

        overrides: dict[str, Any] = {}
        if device is not None:
            cfg.e2.device = device
            overrides["device"] = device
        if emulator is not None:
            cfg.e2.emulator = emulator
            overrides["emulator"] = emulator
        if main_clock_mhz is not None:
            cfg.e2.main_clock_mhz = main_clock_mhz
            overrides["main_clock_mhz"] = main_clock_mhz
        if lpd_type is not None:
            cfg.e2.lpd_type = lpd_type
            overrides["lpd_type"] = lpd_type
        if power_target is not None:
            cfg.e2.power_target = power_target
            overrides["power_target"] = power_target
        if supply_voltage is not None:
            cfg.e2.supply_voltage = supply_voltage
            overrides["supply_voltage"] = supply_voltage
        if elf_path is not None:
            cfg.elf_path = elf_path
        if overrides and cfg.e2.raw_server_args:
            cfg.e2.raw_server_args = patch_raw_server_args(cfg.e2.raw_server_args, overrides)

        return await run_smoke_test(
            cfg,
            session=session,
            flash=flash,
            verify=verify,
            read_addr=read_addr,
            startup_timeout=startup_timeout,
            keep_connected=keep_connected,
        )

    @mcp.tool()
    @_wrap_errors
    def session_status() -> dict[str, Any]:
        """Return live connection status, active core, per-core states, E2 server info, register DB, Live-Watch, and UART channels."""
        return session.status()

    @mcp.tool()
    @_wrap_errors
    def get_server_logs(lines: int = 100, stream: Literal["stdout", "stderr", "both"] = "both") -> dict[str, Any]:
        """Retrieve recent logs from e2-server-gdb and GDB/MI."""
        return session.get_server_logs(lines=lines, stream=stream)

    @mcp.tool()
    @_wrap_errors
    async def flash_program(
        elf_path: str | None = None,
        verify: bool = False,
        reset_after: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Flash/download an RH850 firmware binary (.x/.elf/.abs) to the target via E2 Emulator."""
        return await session.flash_program(elf_path=elf_path, verify=verify, reset_after=reset_after, core=core)

    @mcp.tool()
    @_wrap_errors
    async def reset_target(
        mode: Literal["reset", "halt", "force_reset"] = "reset",
        halt_at_main: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Reset the RH850 target ('reset', 'halt', or 'force_reset') and optionally stop at main()."""
        return await session.reset_target(mode=mode, halt_at_main=halt_at_main, core=core)

    @mcp.tool()
    @_wrap_errors
    async def list_cores_and_threads() -> dict[str, Any]:
        """List all connected RH850 cores (e.g. PE0, PE1) and their GDB threads."""
        return await session.list_cores_and_threads()

    @mcp.tool()
    @_wrap_errors
    async def select_core(core_name: str, thread_id: str | None = None) -> dict[str, Any]:
        """Switch the active RH850 core (and optionally its GDB thread ID)."""
        return await session.select_core(core_name, thread_id=thread_id)

    # =========================================================================
    # 3. Execution Control
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def resume(
        wait: bool = False,
        timeout: float = 10.0,
        all_cores: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Continue target execution (optionally across all cores or waiting until next stop)."""
        return await session.resume(wait=wait, timeout=timeout, all_cores=all_cores, core=core)

    @mcp.tool()
    @_wrap_errors
    async def halt(timeout: float = 5.0, all_cores: bool = False, core: str | None = None) -> dict[str, Any]:
        """Interrupt/halt the running RH850 target."""
        return await session.halt(timeout=timeout, all_cores=all_cores, core=core)

    @mcp.tool()
    @_wrap_errors
    async def wait_for_stop(timeout: float = 10.0, core: str | None = None) -> dict[str, Any]:
        """Wait until the target stops (breakpoint, watchpoint, exception, or interrupt)."""
        return await session.wait_for_stop(timeout=timeout, core=core)

    @mcp.tool()
    @_wrap_errors
    async def step_into(
        instruction: bool = False,
        count: int = 1,
        timeout: float = 10.0,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Step into the next C line (or single RH850 instruction when instruction=True)."""
        return await session.step("into", instruction=instruction, count=count, timeout=timeout, core=core)

    @mcp.tool()
    @_wrap_errors
    async def step_over(
        instruction: bool = False,
        count: int = 1,
        timeout: float = 10.0,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Step over the next C line (or single instruction when instruction=True)."""
        return await session.step("over", instruction=instruction, count=count, timeout=timeout, core=core)

    @mcp.tool()
    @_wrap_errors
    async def step_out(timeout: float = 10.0, core: str | None = None) -> dict[str, Any]:
        """Execute until the current function returns."""
        return await session.step("out", timeout=timeout, core=core)

    @mcp.tool()
    @_wrap_errors
    async def run_until(location: str, timeout: float = 15.0, core: str | None = None) -> dict[str, Any]:
        """Run execution until reaching the specified location (file:line, function, or *0xaddr)."""
        return await session.run_until(location, timeout=timeout, core=core)

    @mcp.tool()
    @_wrap_errors
    async def jump_to(location: str, core: str | None = None) -> dict[str, Any]:
        """Move PC and resume at location (use carefully on embedded hardware)."""
        return await session.jump_to(location, core=core)

    @mcp.tool()
    @_wrap_errors
    async def run_to_function(
        function: str,
        hardware: bool = True,
        timeout: float = 15.0,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Place a temporary (hardware by default) breakpoint at function and continue until hit."""
        return await session.run_to_function(function, hardware=hardware, timeout=timeout, core=core)

    # =========================================================================
    # 4. Breakpoints & Watchpoints
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def set_breakpoint(
        location: str,
        hardware: bool = True,
        temporary: bool = False,
        condition: str | None = None,
        ignore_count: int | None = None,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Set a breakpoint (hardware=True recommended for RH850 Flash)."""
        return await session.set_breakpoint(
            location,
            hardware=hardware,
            temporary=temporary,
            condition=condition,
            ignore_count=ignore_count,
            core=core,
        )

    @mcp.tool()
    @_wrap_errors
    async def set_watchpoint(
        expression: str,
        mode: Literal["write", "read", "access"] = "write",
        core: str | None = None,
    ) -> dict[str, Any]:
        """Set a hardware data watchpoint (write, read, or read/write access)."""
        return await session.set_watchpoint(expression, mode=mode, core=core)

    @mcp.tool()
    @_wrap_errors
    async def list_breakpoints(core: str | None = None) -> dict[str, Any]:
        """List all active breakpoints and watchpoints."""
        return await session.list_breakpoints(core=core)

    @mcp.tool()
    @_wrap_errors
    async def delete_breakpoint(number: str | None = None, core: str | None = None) -> dict[str, Any]:
        """Delete a breakpoint/watchpoint by number, or omit/'*' to delete all."""
        return await session.delete_breakpoint(number, core=core)

    @mcp.tool()
    @_wrap_errors
    async def toggle_breakpoint(number: int, enabled: bool, core: str | None = None) -> dict[str, Any]:
        """Enable or disable a breakpoint/watchpoint."""
        return await session.toggle_breakpoint(number, enabled, core=core)

    @mcp.tool()
    @_wrap_errors
    async def set_breakpoint_condition(number: int, condition: str, core: str | None = None) -> dict[str, Any]:
        """Attach or update a conditional C expression on a breakpoint."""
        return await session.set_breakpoint_condition(number, condition, core=core)

    # =========================================================================
    # 5. Inspection & Disassembly
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def get_backtrace(max_frames: int = 30, core: str | None = None) -> dict[str, Any]:
        """Get the call stack backtrace for the active or specified core."""
        return await session.get_backtrace(max_frames=max_frames, core=core)

    @mcp.tool()
    @_wrap_errors
    async def select_frame(level: int, core: str | None = None) -> dict[str, Any]:
        """Select a stack frame level for inspecting locals/expressions."""
        return await session.select_frame(level, core=core)

    @mcp.tool()
    @_wrap_errors
    async def get_locals(
        include_args: bool = True,
        frame: int | None = None,
        core: str | None = None,
    ) -> dict[str, Any]:
        """List local variables and function arguments in the current/specified frame."""
        return await session.get_locals(include_args=include_args, frame=frame, core=core)

    @mcp.tool()
    @_wrap_errors
    async def evaluate_expression(expression: str, core: str | None = None) -> dict[str, Any]:
        """Evaluate a C expression or symbol in target context."""
        return await session.evaluate_expression(expression, core=core)

    @mcp.tool()
    @_wrap_errors
    async def set_variable(expression: str, value: str, core: str | None = None) -> dict[str, Any]:
        """Modify a target variable or memory-typed expression."""
        return await session.set_variable(expression, value, core=core)

    @mcp.tool()
    @_wrap_errors
    async def get_source_context(
        file_path: str | None = None,
        line: int | None = None,
        context_lines: int = 10,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Return annotated source lines around the current PC or a given file:line."""
        return await session.get_source_context(
            file_path=file_path, line=line, context_lines=context_lines, core=core
        )

    @mcp.tool()
    @_wrap_errors
    async def disassemble(
        start_addr: str | None = None,
        end_addr: str | None = None,
        count: int = 20,
        mixed: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Disassemble RH850 machine instructions around PC or an address/symbol."""
        return await session.disassemble(
            start_addr=start_addr, end_addr=end_addr, count=count, mixed=mixed, core=core
        )

    @mcp.tool()
    @_wrap_errors
    async def resolve_symbol(query: str, core: str | None = None) -> dict[str, Any]:
        """Resolve an address (0x...) to a symbol name or a symbol name to its address."""
        return await session.resolve_symbol(query, core=core)

    # =========================================================================
    # 6. Registers & RH850 Fault Analysis
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def read_registers(
        names: list[str] | None = None,
        fmt: str = "x",
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read CPU registers (all if names omitted, or specific list like ['r1', 'r3', 'r31', 'pc', 'psw'])."""
        return await session.read_registers(names=names, fmt=fmt, core=core)

    @mcp.tool()
    @_wrap_errors
    async def write_register(name: str, value: str, core: str | None = None) -> dict[str, Any]:
        """Write a CPU or system register value."""
        return await session.write_register(name, value, core=core)

    @mcp.tool()
    @_wrap_errors
    async def read_rh850_system_registers(
        group: Literal["basic", "config", "interrupt_error", "mpu", "hypervisor", "pmu", "all"] = "basic",
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read grouped RH850 system registers (EIPC/FEPC/PSW/EIIC/FEIC, config, MEA/MEI/ISPR, MPU, G4MH hypervisor, PMU)."""
        return await session.read_rh850_system_registers(group=group, core=core)

    @mcp.tool()
    @_wrap_errors
    async def analyze_rh850_fault(core: str | None = None) -> dict[str, Any]:
        """Automatically decode RH850 exceptions (EIIC/FEIC, PSW, EIPC/FEPC, MEA, MEI, MPM) with root cause and next debugging steps."""
        return await session.analyze_rh850_fault(core=core)

    @mcp.tool()
    @_wrap_errors
    async def get_debug_snapshot(core: str | None = None) -> dict[str, Any]:
        """Collect a complete single-call snapshot (state, stop event, backtrace, locals, source, disassembly, key regs, fault analysis)."""
        return await session.get_debug_snapshot(core=core)

    # =========================================================================
    # 7. Memory Operations
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def read_memory(
        address: str,
        length: int = 64,
        word_size: Literal[1, 2, 4] = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read raw bytes and formatted hexdump from target memory or peripheral space."""
        return await session.read_memory(address, length=length, word_size=word_size, core=core)

    @mcp.tool()
    @_wrap_errors
    async def write_memory(
        address: str,
        hex_data: str,
        word_size: Literal[1, 2, 4] = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Write hex bytes to memory honoring explicit RH850 bus access width (1, 2, or 4 bytes)."""
        return await session.write_memory(address, hex_data, word_size=word_size, core=core)

    @mcp.tool()
    @_wrap_errors
    async def fill_memory(
        address: str,
        length: int,
        pattern_hex: str,
        word_size: Literal[1, 2, 4] = 4,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Fill a memory region with a repeating hex pattern (e.g. 'A5A5A5A5' for stack watermarking)."""
        return await session.fill_memory(address, length, pattern_hex, word_size=word_size, core=core)

    @mcp.tool()
    @_wrap_errors
    async def search_memory(
        start_address: str,
        length: int,
        pattern_hex: str,
        max_hits: int = 32,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Search a memory range for a hex byte pattern."""
        return await session.search_memory(start_address, length, pattern_hex, max_hits=max_hits, core=core)

    @mcp.tool()
    @_wrap_errors
    async def dump_memory_to_file(
        address: str,
        length: int,
        output_path: str,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Dump target memory range to a binary file on disk."""
        return await session.dump_memory_to_file(address, length, output_path, core=core)

    @mcp.tool()
    @_wrap_errors
    async def load_binary_to_memory(
        address: str,
        input_path: str,
        word_size: Literal[1, 2, 4] = 1,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Write contents of a local binary file into target memory."""
        return await session.load_binary_to_memory(address, input_path, word_size=word_size, core=core)

    # =========================================================================
    # 8. Peripheral SFR / SVD Registers
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    def load_register_definitions(
        file_path: str,
        fmt: Literal["auto", "svd", "sfrx", "ioreg", "json"] = "auto",
    ) -> dict[str, Any]:
        """Load peripheral/SFR bitfield definitions from CMSIS-SVD, Renesas .sfrx/IOReg XML, or JSON."""
        return session.register_db.load_file(file_path, fmt=fmt)

    @mcp.tool()
    @_wrap_errors
    def list_peripherals(filter_str: str | None = None) -> list[dict[str, Any]]:
        """List loaded RH850 peripherals (optionally filtered by name/description)."""
        return session.register_db.list_peripherals(filter_str=filter_str)

    @mcp.tool()
    @_wrap_errors
    def describe_peripheral_register(peripheral: str, register: str | None = None) -> dict[str, Any]:
        """Show register list of a peripheral, or full address/bitfields/enums of one register."""
        if register is None:
            p = session.register_db.get_peripheral(peripheral)
            return {
                "name": p.name,
                "base_address": hex(p.base_address),
                "description": p.description,
                "registers": {
                    rname: {
                        "address": hex(r.address),
                        "size_bits": r.size_bits,
                        "access": r.access,
                        "fields": [f.name for f in r.fields],
                    }
                    for rname, r in p.registers.items()
                },
            }
        r = session.register_db.get_register(peripheral, register)
        return r.model_dump() | {"address_hex": hex(r.address)}

    @mcp.tool()
    @_wrap_errors
    async def read_peripheral_register(
        peripheral: str,
        register: str,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read an RH850 peripheral SFR honoring its exact bus width and decode all bitfields & enums."""
        return await session.read_peripheral_register(peripheral, register, core=core)

    @mcp.tool()
    @_wrap_errors
    async def write_peripheral_register(
        peripheral: str,
        register: str,
        raw_value: str | int | None = None,
        bitfields: dict[str, int | str] | None = None,
        read_back: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Write an RH850 peripheral SFR via raw value or masked bitfield RMW (supports enum names), with optional read-back."""
        return await session.write_peripheral_register(
            peripheral,
            register,
            raw_value=raw_value,
            bitfields=bitfields,
            read_back=read_back,
            core=core,
        )

    # =========================================================================
    # 9. Live-Watch, Performance Timer, Trace & Raw GDB
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    async def live_watch_add(
        expression: str,
        name: str | None = None,
        type_hint: str | None = None,
        address: str | None = None,
        size: int | None = None,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Register a global variable or absolute address for non-halting Live-Watch reads."""
        addr_int = int(address, 0) if address is not None else None
        return await session.live_watch.add(
            session,
            expression,
            name=name,
            type_hint=type_hint,
            address=addr_int,
            size=size,
            core=core,
        )

    @mcp.tool()
    @_wrap_errors
    def live_watch_remove(name: str | None = None) -> dict[str, Any]:
        """Remove one Live-Watch item (or all when name omitted/'*')."""
        return session.live_watch.remove(name)

    @mcp.tool()
    @_wrap_errors
    async def live_watch_read(
        names: list[str] | None = None,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read Live-Watch variables WITHOUT stopping the RH850 CPU (optional brief_halt fallback)."""
        return await session.live_watch.read(
            session, names=names, allow_brief_halt=allow_brief_halt, core=core
        )

    @mcp.tool()
    @_wrap_errors
    async def live_watch_sample(
        names: list[str] | None = None,
        duration_ms: int = 1000,
        interval_ms: int = 100,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Sample Live-Watch variables over time and return series + min/max/mean/change stats."""
        return await session.live_watch.sample(
            session,
            names=names,
            duration_ms=duration_ms,
            interval_ms=interval_ms,
            allow_brief_halt=allow_brief_halt,
            core=core,
        )

    @mcp.tool()
    @_wrap_errors
    async def live_watch_wait_until(
        name: str,
        operator: Literal["==", "!=", ">", ">=", "<", "<=", "bit_set", "bit_clear", "changed"],
        target_value: float | int | str | None = None,
        timeout_ms: int = 5000,
        interval_ms: int = 50,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Wait until a Live-Watch variable satisfies a condition while the target keeps running."""
        return await session.live_watch.wait_until(
            session,
            name=name,
            operator=operator,
            target_value=target_value,
            timeout_ms=timeout_ms,
            interval_ms=interval_ms,
            allow_brief_halt=allow_brief_halt,
            core=core,
        )

    @mcp.tool()
    @_wrap_errors
    async def performance_timer(
        action: Literal["start", "stop", "read", "reset"] = "read",
        channel: int = 0,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Control/read the E2 Emulator Performance Timer via Renesas monitor command."""
        return await session.performance_timer(action=action, channel=channel, core=core)

    @mcp.tool()
    @_wrap_errors
    async def trace_control(
        action: Literal["start", "stop", "dump", "clear", "status", "config"] = "status",
        args: str = "",
        core: str | None = None,
    ) -> dict[str, Any]:
        """Control/query RH850 E2 hardware trace via Renesas monitor command."""
        return await session.trace_control(action=action, args=args, core=core)

    @mcp.tool()
    @_wrap_errors
    async def gdb_raw_command(
        command: str,
        mode: Literal["cli", "mi", "monitor"] = "cli",
        core: str | None = None,
    ) -> dict[str, Any]:
        """Escape hatch: send any GDB CLI, GDB/MI, or Renesas 'monitor' command directly."""
        return await session.raw_command(command, mode=mode, core=core)

    # =========================================================================
    # 10. Build, CC-RH Conversion & Stack Analysis
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    def build_project(
        project_dir: str | None = None,
        build_system: Literal["auto", "cmake", "e2studio", "make", "custom"] | None = None,
        preset_or_config: str | None = None,
        build_dir: str | None = None,
        custom_command: str | None = None,
        clean: bool = False,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Build the RH850 FSP / CC-RH project (parses CC-RH/rlink diagnostics and auto-converts .abs -> .x)."""
        base = (session.project_config.build if session.project_config else BuildConfig()).model_copy(deep=True)
        if project_dir is not None:
            base.project_dir = project_dir
        elif base.project_dir is None and session.project_config:
            base.project_dir = session.project_config.project_dir
        if build_system is not None:
            base.build_system = build_system
        if preset_or_config is not None:
            base.preset_or_config = preset_or_config
        if build_dir is not None:
            base.build_dir = build_dir
        if custom_command is not None:
            base.custom_command = custom_command
        res = build_rh850_project(base, clean=clean, target=target)
        if res.success and res.artifact_path and session.project_config:
            session.project_config.elf_path = res.artifact_path
        return res.model_dump()

    @mcp.tool()
    @_wrap_errors
    def convert_ccrh_binary(
        abs_path: str,
        output_path: str | None = None,
        converter_path: str | None = None,
    ) -> dict[str, Any]:
        """Convert a CC-RH .abs load module to a GDB-compatible .x ELF file via renesas_cc_converter."""
        conv = converter_path or (session.project_config.build.converter_path if session.project_config else None)
        return convert_ccrh_abs_to_x(abs_path, output_path=output_path, converter_path=conv).model_dump()

    @mcp.tool()
    @_wrap_errors
    async def build_and_flash(
        project_dir: str | None = None,
        clean: bool = False,
        verify: bool = False,
        reset_after: bool = True,
        halt_at_main: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """One-shot build, convert (.abs -> .x), flash to RH850 target, optionally verify and reset/stop at main()."""
        base = (session.project_config.build if session.project_config else BuildConfig()).model_copy(deep=True)
        if project_dir is not None:
            base.project_dir = project_dir
        elif base.project_dir is None and session.project_config:
            base.project_dir = session.project_config.project_dir
        build_res = build_rh850_project(base, clean=clean)
        if not build_res.success:
            return {"success": False, "stage": "build", "build": build_res.model_dump()}
        if not build_res.artifact_path:
            raise DebugError("Build succeeded, but no .x/.elf/.abs output binary was found.")
        if session.project_config:
            session.project_config.elf_path = build_res.artifact_path

        flash_res = await session.flash_program(
            elf_path=build_res.artifact_path,
            verify=verify,
            reset_after=False,
            core=core,
        )
        reset_res = None
        if reset_after:
            reset_res = await session.reset_target(halt_at_main=halt_at_main, core=core)
        return {
            "success": True,
            "stage": "complete",
            "build": build_res.model_dump(),
            "flash": flash_res,
            "reset": reset_res,
        }

    @mcp.tool()
    @_wrap_errors
    async def check_stack_usage(
        stack_start: str,
        stack_size: int,
        fill_pattern: str = "A5A5A5A5",
        grows_down: bool = True,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Measure stack high-watermark usage and verify SP (r3) is inside stack bounds."""
        return await session.check_stack_usage(
            stack_start, stack_size, fill_pattern=fill_pattern, grows_down=grows_down, core=core
        )

    # =========================================================================
    # 11. Parallel UART / COM-Port Serial Monitor
    # =========================================================================

    @mcp.tool()
    @_wrap_errors
    def serial_list_ports() -> list[dict[str, Any]]:
        """List available host UART / USB-Serial COM ports."""
        return session.serial_manager.list_ports()

    @mcp.tool()
    @_wrap_errors
    def serial_open(
        port: str,
        baudrate: int = 115200,
        name: str = "default",
        databits: int = 8,
        parity: Literal["N", "E", "O", "M", "S"] = "N",
        stopbits: float = 1,
        rtscts: bool = False,
        encoding: str = "utf-8",
    ) -> dict[str, Any]:
        """Open a parallel UART/COM-port monitor channel."""
        return session.serial_manager.open_port(
            port,
            baudrate=baudrate,
            name=name,
            databits=databits,
            parity=parity,
            stopbits=stopbits,
            rtscts=rtscts,
            encoding=encoding,
        )

    @mcp.tool()
    @_wrap_errors
    def serial_close(name: str = "default") -> dict[str, Any]:
        """Close an open UART monitor channel."""
        return session.serial_manager.close(name)

    @mcp.tool()
    @_wrap_errors
    def serial_read(
        name: str = "default",
        lines: int = 100,
        since_seq: int | None = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        """Read buffered UART lines incrementally using since_seq cursor or tail count."""
        return session.serial_manager.read(name, lines=lines, since_seq=since_seq, clear=clear)

    @mcp.tool()
    @_wrap_errors
    def serial_write(
        data: str,
        name: str = "default",
        append_newline: bool = True,
        hex_mode: bool = False,
    ) -> dict[str, Any]:
        """Send text or hex bytes over an open UART monitor channel."""
        return session.serial_manager.write(name, data, append_newline=append_newline, hex_mode=hex_mode)

    @mcp.tool()
    @_wrap_errors
    async def serial_wait_for(
        pattern: str,
        name: str = "default",
        timeout_sec: float = 10.0,
        regex: bool = True,
        since_seq: int | None = None,
    ) -> dict[str, Any]:
        """Asynchronously wait for a UART line matching a regex or substring."""
        return await session.serial_manager.wait_for(
            name, pattern, timeout_sec=timeout_sec, regex=regex, since_seq=since_seq
        )

    # =========================================================================
    # MCP Resources
    # =========================================================================

    @mcp.resource("rh850://session/status")
    def res_session_status() -> str:
        return json.dumps(session.status(), indent=2)

    @mcp.resource("rh850://server/logs")
    def res_server_logs() -> str:
        return json.dumps(session.get_server_logs(lines=150), indent=2)

    @mcp.resource("rh850://rh850/system-registers")
    def res_system_registers() -> str:
        return json.dumps(
            {
                "gpr": GPR_NAMES,
                "aliases": GPR_ALIASES,
                "system_register_groups": SYSTEM_REGISTER_GROUPS,
            },
            indent=2,
        )

    @mcp.resource("rh850://peripherals/summary")
    def res_peripherals_summary() -> str:
        return json.dumps(
            {
                "loaded_files": session.register_db.loaded_files,
                "peripherals": session.register_db.list_peripherals(),
            },
            indent=2,
        )

    # =========================================================================
    # MCP Prompts
    # =========================================================================

    @mcp.prompt()
    def debug_crash_triage(core: str = "PE0") -> str:
        """Guided workflow to diagnose an RH850 crash/exception."""
        return (
            f"Diagnose the current crash on RH850 core {core}:\n"
            "1. Call `get_debug_snapshot(core)` to capture stop state, backtrace, locals, source, and disassembly.\n"
            "2. Call `analyze_rh850_fault(core)` to decode EIIC/FEIC, PSW, EIPC/FEPC, MEA, MEI, and MPM.\n"
            "3. Inspect `read_rh850_system_registers(group='mpu')` if MDP/MIP occurred.\n"
            "4. Check stack integrity with `check_stack_usage` if SP (r3) looks suspicious.\n"
            "5. Summarize root cause, exact offending instruction/address, and concrete fix."
        )

    @mcp.prompt()
    def build_flash_verify(expected_uart_regex: str = "READY|INIT OK") -> str:
        """Guided edit-build-flash-verify loop with UART confirmation."""
        return (
            "Run a complete RH850 build-flash-verify loop:\n"
            "1. Call `build_and_flash(verify=True, reset_after=True, halt_at_main=False)`.\n"
            f"2. If a serial channel is open, call `serial_wait_for(pattern='{expected_uart_regex}', timeout_sec=10)`.\n"
            "3. Check key runtime counters via `live_watch_sample(duration_ms=500)` without halting the MCU.\n"
            "4. Report build warnings/errors, flash result, UART output, and live counter behavior."
        )

    @mcp.prompt()
    def multicore_bringup_check() -> str:
        """Guided check for multi-core RH850 (PE0/PE1/...) bring-up."""
        return (
            "Verify multi-core RH850 bring-up:\n"
            "1. Call `list_cores_and_threads()` to confirm all enabled PEs are attached.\n"
            "2. For each core, call `select_core(core)` and `read_registers(['pc', 'r3', 'psw', 'peid'])`.\n"
            "3. Call `analyze_rh850_fault()` on each core to ensure no PE is stuck in SYSERR/MDP/RIE.\n"
            "4. Report each core's PC, symbol, privilege mode, interrupt mask (ID), and PEID."
        )

    return mcp, session
