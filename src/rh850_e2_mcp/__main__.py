"""CLI entry point for rh850-e2-mcp (stdio / streamable-http / --doctor / --smoke-test)."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import logging
import signal
import sys

from .config import (
    STARTER_KIT_PRESETS,
    ProjectConfig,
    get_starter_kit_preset,
    load_project_config,
)
from .discovery import discover_renesas_environment
from .gdb.e2_server import patch_raw_server_args
from .parsers.launch_parser import (
    parse_e2studio_launch_xml,
    parse_raw_server_options,
    parse_vscode_launch_json,
)
from .server import create_mcp_server
from .smoke_test import format_smoke_test_report, run_smoke_test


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


def _resolve_smoke_test_config(args: argparse.Namespace) -> ProjectConfig:
    """Build a ProjectConfig for --smoke-test from explicit config/launch/raw-options/preset + overrides."""
    if args.config:
        cfg = load_project_config(args.config)
    elif args.launch_file:
        if args.launch_file.strip().lower().endswith(".launch"):
            cfg = parse_e2studio_launch_xml(args.launch_file, workspace_dir=args.project_dir)
        else:
            parsed = parse_vscode_launch_json(args.launch_file, workspace_dir=args.project_dir)
            if not parsed:
                raise ValueError(f"No matching RH850 launch configurations found in '{args.launch_file}'.")
            cfg = parsed[0]
    elif args.raw_options:
        cfg = ProjectConfig(e2=parse_raw_server_options(args.raw_options))
    elif args.preset:
        cfg = get_starter_kit_preset(args.preset)
    else:
        cfg = ProjectConfig()

    overrides: dict[str, object] = {}
    if args.device is not None:
        cfg.e2.device = args.device
        overrides["device"] = args.device
    if args.emulator is not None:
        cfg.e2.emulator = args.emulator
        overrides["emulator"] = args.emulator
    if args.main_clock is not None:
        cfg.e2.main_clock_mhz = args.main_clock
        overrides["main_clock_mhz"] = args.main_clock
    if args.lpd_type is not None:
        cfg.e2.lpd_type = args.lpd_type
        overrides["lpd_type"] = args.lpd_type
    if args.power_target:
        cfg.e2.power_target = True
        overrides["power_target"] = True
    if args.supply_voltage is not None:
        cfg.e2.supply_voltage = args.supply_voltage
        overrides["supply_voltage"] = args.supply_voltage
    if args.elf is not None:
        cfg.elf_path = args.elf
    if args.project_dir is not None:
        cfg.project_dir = args.project_dir

    if overrides and cfg.e2.raw_server_args:
        cfg.e2.raw_server_args = patch_raw_server_args(cfg.e2.raw_server_args, overrides)
    return cfg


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
    parser.add_argument("--project-dir", default=None, help="Optional project dir for --doctor / --smoke-test.")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Inspect local Renesas RH850 environment, print JSON report, and exit.",
    )

    smoke = parser.add_argument_group("hardware smoke test")
    smoke.add_argument(
        "--smoke-test",
        action="store_true",
        help="Run an end-to-end E2 Emulator + RH850 connection/inspection smoke test and exit.",
    )
    smoke.add_argument(
        "--preset",
        choices=list(STARTER_KIT_PRESETS.keys()),
        default=None,
        help="Built-in RH850/U2A Starter Kit preset.",
    )
    smoke.add_argument("--device", default=None, help="Target RH850 device code (e.g. R7F702300).")
    smoke.add_argument("--emulator", default=None, help="Emulator type (e.g. E2, E2LITE, E1, IE850A).")
    smoke.add_argument("--main-clock", type=float, default=None, help="Main crystal frequency in MHz (-umFreq=).")
    smoke.add_argument("--lpd-type", type=int, default=None, help="Debug interface (-ulpdType=: 0/4/15).")
    smoke.add_argument(
        "--power-target",
        action="store_true",
        help="Enable target power supply from E2 Emulator (-w 1).",
    )
    smoke.add_argument(
        "--supply-voltage",
        choices=["3.3V", "5.5V"],
        default=None,
        help="Emulator supply voltage (-usupplyVoltage=).",
    )
    smoke.add_argument(
        "--raw-options",
        default=None,
        help="Raw e2-server-gdb '[Raw options]' line imported from e2 studio.",
    )
    smoke.add_argument(
        "--launch-file",
        default=None,
        help="Path to e2 studio .launch XML or VS Code launch.json file.",
    )
    smoke.add_argument("--elf", default=None, help="Optional firmware binary (.x/.elf/.abs).")
    smoke.add_argument("--flash", action="store_true", help="Flash --elf during smoke test.")
    smoke.add_argument("--verify", action="store_true", help="Verify flash contents after flashing.")
    smoke.add_argument("--read-addr", default=None, help="Optional address/symbol for memory read check.")
    smoke.add_argument(
        "--timeout",
        type=float,
        default=25.0,
        help="e2-server-gdb startup timeout in seconds (default: 25.0).",
    )
    smoke.add_argument("--json", action="store_true", help="Print smoke test output as JSON.")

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

    if args.smoke_test:
        try:
            cfg = _resolve_smoke_test_config(args)
        except Exception as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"Smoke test configuration error: {exc}", file=sys.stderr)
            sys.exit(1)
        report = asyncio.run(
            run_smoke_test(
                cfg,
                flash=args.flash,
                verify=args.verify,
                read_addr=args.read_addr,
                startup_timeout=args.timeout,
            )
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_smoke_test_report(report))
        sys.exit(0 if report["ok"] else 1)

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
