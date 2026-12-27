"""Pydantic v2 configuration models for RH850 FSP + Renesas E2 Emulator debugging."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class CoreConfig(BaseModel):
    """Configuration for a single RH850 core (e.g. PE0, PE1, SINGLE_CORE)."""

    name: str = Field(..., description="Core name, e.g. 'PE0', 'PE1', 'SINGLE_CORE'")
    state: Literal["enable", "enabled", "disable", "disabled", "freerunning"] = "enabled"
    core_id: int = Field(256, description="Renesas GDB server core thread/index ID (e.g. 256, 257)")
    gdb_target: str = Field(
        "main",
        description="'main' for shared single-port multi-thread GDB server, or TCP port string (e.g. '61235') for per-core GDB port",
    )
    elf_path: str | None = Field(
        None, description="Optional core-specific ELF/.x binary path for multi-project setups"
    )
    reset_vector: str | None = Field(None, description="Optional reset vector hex address")

    @property
    def is_enabled(self) -> bool:
        return self.state in ("enable", "enabled")

    @property
    def cli_state(self) -> str:
        if self.is_enabled:
            return "enabled"
        if self.state in ("disable", "disabled"):
            return "disabled"
        return "freerunning"


class E2ServerConfig(BaseModel):
    """Complete typed Renesas RH850 e2-server-gdb launch options (Section 21.7 RH850 FSP docs)."""

    server_executable: str | None = None
    gdb_executable: str | None = None
    emulator: str = Field("E2", description="Emulator type: E2, E2LITE, E1, IE850A")
    device: str = Field("", description="Target RH850 device code, e.g. R7F702300, R7F70254x_Fusa")
    serial_number: str | None = Field(None, description="Emulator serial number (-sn=)")
    host: str = "127.0.0.1"
    port: int = Field(0, description="TCP port for e2-server-gdb (0 = auto-pick free port)")
    attach_existing_server: bool = False
    connection_timeout: int = Field(30, description="-uConnectionTimeout=")

    # Clock
    main_clock_mhz: float | None = Field(None, description="-umFreq= (0.0001..99.9999 MHz)")

    # Connection / Interface
    lpd_type: int | None = Field(4, description="-ulpdType=: 0=LPD 1-pin, 4=LPD 4-pin, 15=JTAG")
    lpd_freq_khz: str | int | None = Field("Default", description="-ulpdFreq=")
    lpd_baud_kbps: str | int | None = Field(None, description="-ulpdBaud=")
    jtag_freq_khz: str | int | None = Field(None, description="-uJTagClockFreq=")
    set_opt_jtag_lpd: bool | None = Field(None, description="-setOptJtagLpd=")
    set_opt_jtag_jtag: bool | None = Field(None, description="-setOptJtagJtag=")
    hot_plug: bool = Field(False, description="-uHotPlug=")
    release_reset: bool = Field(False, description="-releaseReset=")
    initial_stop: bool = Field(False, description="-uInitialStop=")

    # Power supply from emulator (max 200mA)
    power_target: bool = Field(False, description="-w (0 or 1)")
    supply_voltage: Literal["3.3V", "5.5V"] = Field("3.3V", description="-usupplyVoltage= 0|1")

    # Security / Flash IDs
    security_id: str | None = Field(None, description="-usecurityID= (32 or 64 hex digits)")
    ocd_id: str | None = Field(None, description="-uocdID= (32 or 64 hex digits)")
    code_flash_id: str | None = Field(None, description="-ucodeFlashID= (64 hex digits)")
    data_flash_id: str | None = Field(None, description="-udataFlashID= (64 hex digits)")
    need_authentication: bool = Field(False, description="-uneedAuthentication=")
    authentication_dll: str | None = Field(None, description="-uauthenticationDll=")

    # SW-OPBT
    sw_opbt_rv: list[str] = Field(default_factory=list, description="-uswOpbtRv= values per core")
    sw_opbt: list[str] = Field(default_factory=list, description="-uswOpbt= values")
    sw_opbt_icum: list[str] = Field(default_factory=list, description="-uswOpbtIcum= values")

    # General debug & break
    reset_on_reload: bool = Field(True, description="-uresetOnReload=")
    stop_peri_emu: bool = Field(False, description="-ustopPeriEmu=")

    # Signal masks
    mask_reset: bool = Field(False, description="-umaskReset=")
    mask_hldrq: bool = Field(False, description="-umaskHldrq=")
    mask_stop: bool = Field(False, description="-umaskStop=")
    mask_wait: bool = Field(False, description="-umaskWait=")

    # Memory
    map_mode: int | None = Field(None, description="-uMapMode= 0=Single, 1=Double")
    verify_on_write: bool = Field(False, description="-uverifyOnWritingMemory=")
    work_ram_address: str | None = Field(None, description="-uWorkRamAddress=")
    debug_code_sram: bool = Field(False, description="-uDebugCodeSRAM=")
    initialise_ram: bool | None = Field(None, description="-uInitialiseRAM=")

    # Performance timer & reset
    ptimer_clock_mhz: float | None = Field(None, description="-uPTimerClock= (MHz)")
    force_reset: bool = Field(False, description="-uForceReset=")

    # Multi-core
    cores: list[CoreConfig] = Field(default_factory=list)
    sync_mode: Literal["async", "sync"] = Field("async", description="-uSyncMode=")
    first_gdb: str = Field("main", description="-uFirstGDB=")

    # Trace
    trace_core: str | None = Field(None, description="-uTraceCore=")
    trace_enable: list[str] = Field(default_factory=list, description="-uTraceEnable=PE0|PE1")
    trace_clock: dict[str, float] = Field(
        default_factory=dict, description="-uTraceClock=PE0|400.0|PE1|400.0"
    )
    use_sync_trace: bool = Field(False, description="-uUseSyncTrace=")
    sync_trace_standard: int | None = Field(None, description="-uSyncTraceStandard=")
    use_eram_trace: bool = Field(False, description="-uUseEramTrace=")
    eram_address: str | None = Field(None, description="-uEramAddress=")

    # Server behavior / misc
    endian: Literal["little", "big"] = Field("little", description="-n 0 (little) or 1 (big)")
    listen_flag: bool = Field(
        True, description="Include Renesas -l flag before -uCore= options"
    )
    probe_tcp: bool = Field(
        False,
        description="Opt-in TCP connect probe (keep False for real e2-server-gdb, which exits on client disconnect)",
    )
    gdb_version: str | None = Field(None, description="--gdbVersion=")
    english: bool = Field(True, description="--english")
    raw_server_args: list[str] = Field(
        default_factory=list,
        description="Verbatim arguments imported from e2 studio [Raw options]; overrides structured flags",
    )
    extra_server_args: list[str] = Field(default_factory=list)
    extra_gdb_args: list[str] = Field(default_factory=list)
    renesas_handshake: bool = Field(
        True, description="Send Renesas monitor connect/download handshake commands"
    )
    non_stop: bool = Field(
        True, description="Enable GDB non-stop + mi-async for Live-Watch & multi-core"
    )


class BuildConfig(BaseModel):
    """Build configuration for RH850 FSP / CC-RH projects."""

    project_dir: str | None = None
    build_system: Literal["auto", "cmake", "e2studio", "make", "custom"] = "auto"
    preset_or_config: str | None = Field(
        None, description="CMake preset/target or e2 studio build configuration (e.g. HardwareDebug)"
    )
    build_dir: str | None = None
    workspace_dir: str | None = Field(None, description="e2 studio workspace dir (-data)")
    project_name: str | None = Field(None, description="e2 studio project name (-build name/cfg)")
    custom_command: str | None = None
    ccrh_path: str | None = None
    converter_path: str | None = None
    e2studioc_path: str | None = None
    auto_convert_abs: bool = Field(
        True, description="Auto-run renesas_cc_converter when .abs is newer than .x"
    )


class SerialChannelConfig(BaseModel):
    """Configuration for a parallel UART / COM-port monitor channel."""

    name: str = "default"
    port: str
    baudrate: int = 115200
    databits: int = 8
    parity: Literal["N", "E", "O", "M", "S"] = "N"
    stopbits: float = 1
    rtscts: bool = False
    encoding: str = "utf-8"


class ProjectConfig(BaseModel):
    """Top-level RH850 E2 MCP project configuration."""

    name: str = "rh850-project"
    project_dir: str | None = None
    elf_path: str | None = None
    map_path: str | None = None
    fsp_config_xml: str | None = None
    register_files: list[str] = Field(default_factory=list)
    e2: E2ServerConfig = Field(default_factory=E2ServerConfig)
    build: BuildConfig = Field(default_factory=BuildConfig)
    serial_channels: list[SerialChannelConfig] = Field(default_factory=list)


def load_project_config(path: str | Path) -> ProjectConfig:
    """Load a ProjectConfig from a JSON file."""
    cfg_path = Path(path).expanduser().resolve()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    return ProjectConfig.model_validate(data)


def save_project_config(config: ProjectConfig, path: str | Path) -> Path:
    """Save a ProjectConfig to a JSON file."""
    cfg_path = Path(path).expanduser().resolve()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(config.model_dump_json(indent=2), encoding="utf-8")
    return cfg_path


def _u2a_preset(name: str, device: str, num_cores: int) -> ProjectConfig:
    cores = [
        CoreConfig(name=f"PE{i}", state="enabled", core_id=256 + i, gdb_target="main")
        for i in range(num_cores)
    ]
    return ProjectConfig(
        name=name,
        e2=E2ServerConfig(
            emulator="E2",
            device=device,
            main_clock_mhz=20.0,
            lpd_type=4,
            lpd_freq_khz="Default",
            power_target=False,
            supply_voltage="3.3V",
            security_id="FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF",
            ptimer_clock_mhz=20.0,
            cores=cores,
            sync_mode="async",
            first_gdb="main",
        ),
    )


STARTER_KIT_PRESETS: dict[str, ProjectConfig] = {
    "u2a16": _u2a_preset("Y-ASK-RH850U2A16", "R7F702300", 4),
    "u2a16-single": _u2a_preset("Y-ASK-RH850U2A16-SingleCore", "R7F702300", 1),
    "u2a8": _u2a_preset("Y-ASK-RH850U2A8", "R7F702301", 2),
    "u2a6": _u2a_preset("Y-ASK-RH850U2A6", "R7F702302", 2),
}


def get_starter_kit_preset(name: str) -> ProjectConfig:
    """Return a deep copy of a built-in RH850/U2A Starter Kit ProjectConfig preset."""
    key = name.strip().lower()
    if key not in STARTER_KIT_PRESETS:
        valid = ", ".join(STARTER_KIT_PRESETS.keys())
        raise ValueError(f"Unknown starter kit preset '{name}'. Valid presets: {valid}")
    return STARTER_KIT_PRESETS[key].model_copy(deep=True)
