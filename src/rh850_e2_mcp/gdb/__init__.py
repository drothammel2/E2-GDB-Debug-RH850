"""GDB/MI client, E2 server lifecycle, RH850 fault decoding, Live-Watch, and session management."""

from .e2_server import E2ServerInfo, E2ServerProcess, allocate_free_port, build_command_args
from .live_watch import LiveWatchItem, LiveWatchManager
from .mi_client import GdbMiClient, escape_mi_string
from .mi_parser import (
    MiCommandResult,
    MiRecord,
    extract_list,
    normalize_gdb_int,
    parse_mi_line,
    unwrap_mi_items,
)
from .rh850_arch import (
    ALL_SYSTEM_REGISTERS,
    GPR_ALIASES,
    GPR_NAMES,
    SYSTEM_REGISTER_GROUPS,
    build_fault_analysis,
    decode_exception_code,
    decode_mei,
    decode_mpm,
    decode_psw,
)
from .session_manager import CoreSession, DebugSessionManager

__all__ = [
    "ALL_SYSTEM_REGISTERS",
    "CoreSession",
    "DebugSessionManager",
    "E2ServerInfo",
    "E2ServerProcess",
    "GPR_ALIASES",
    "GPR_NAMES",
    "GdbMiClient",
    "LiveWatchItem",
    "LiveWatchManager",
    "MiCommandResult",
    "MiRecord",
    "SYSTEM_REGISTER_GROUPS",
    "allocate_free_port",
    "build_command_args",
    "build_fault_analysis",
    "decode_exception_code",
    "decode_mei",
    "decode_mpm",
    "decode_psw",
    "escape_mi_string",
    "extract_list",
    "normalize_gdb_int",
    "parse_mi_line",
    "unwrap_mi_items",
]
