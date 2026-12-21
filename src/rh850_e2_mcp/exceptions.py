"""Domain exception hierarchy for rh850-e2-mcp."""


class DebugError(Exception):
    """Base error for all RH850 E2 debugging operations."""


class E2ServerError(DebugError):
    """Raised when e2-server-gdb fails to start, connect, or terminates unexpectedly."""


class GdbMiError(DebugError):
    """Raised when a GDB/MI command fails or times out."""


class SessionNotConnectedError(DebugError):
    """Raised when a debug operation requires an active target connection."""


class RegisterDatabaseError(DebugError):
    """Raised when loading or querying SVD/SFRX/JSON register definitions fails."""


class BuildError(DebugError):
    """Raised when project build or CC-RH conversion fails."""


class SerialError(DebugError):
    """Raised when UART serial monitor operations fail."""
