"""CLI entry point for rh850-e2-mcp (stdio / streamable-http / --doctor)."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import logging
import signal
import sys

from .discovery import discover_renesas_environment
from .server import create_mcp_server


def _configure_logging(level: str, log_file: str | None) -> None:
    """Configure logging strictly to stderr (and optional file) so stdout stays clean for MCP stdio."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.WARNING),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="rh850-e2-mcp",
        description="MCP Server for complete Renesas RH850 FSP + E2 Emulator debugging.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (for streamable-http).")
    parser.add_argument("--port", type=int, default=8765, help="HTTP bind port (for streamable-http).")
    parser.add_argument("--config", default=None, help="Path to startup rh850_debug.json configuration.")
    parser.add_argument("--project-dir", default=None, help="Optional project dir for --doctor scan.")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Inspect local Renesas RH850 environment, print JSON report, and exit.",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="WARNING",
        help="Logging level (written to stderr).",
    )
    parser.add_argument("--log-file", default=None, help="Optional log file path.")
    args = parser.parse_args(argv)

    if args.doctor:
        report = discover_renesas_environment(args.project_dir)
        print(report.model_dump_json(indent=2))
        sys.exit(0)

    _configure_logging(args.log_level, args.log_file)
    mcp, session = create_mcp_server(config_path=args.config)

    cleaned_up = False

    def _cleanup() -> None:
        nonlocal cleaned_up
        if cleaned_up:
            return
        cleaned_up = True
        try:
            asyncio.run(session.shutdown())
        except Exception:
            pass

    atexit.register(_cleanup)

    def _handle_signal(_signum: int, _frame: object) -> None:
        _cleanup()
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    try:
        if args.transport == "streamable-http":
            mcp.run(transport="streamable-http", host=args.host, port=args.port)
        else:
            mcp.run(transport="stdio")
    finally:
        _cleanup()


if __name__ == "__main__":
    main()
