"""Tests for E2ServerProcess CLI flag generation, port discovery, error diagnosis, and cleanup."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from rh850_e2_mcp.config import CoreConfig, E2ServerConfig
from rh850_e2_mcp.exceptions import E2ServerError
from rh850_e2_mcp.gdb.e2_server import E2ServerProcess, build_command_args

MOCK_SCRIPT = Path(__file__).parent / "mock_gdb_server.py"


def _make_wrapper_script(tmp_path: Path, name: str, mode: str, extra_flag: str = "") -> str:
    wrapper = tmp_path / name
    wrapper.write_text(
        f"#!/bin/sh\nexec '{sys.executable}' '{MOCK_SCRIPT}' {mode} {extra_flag} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    return str(wrapper)


def test_build_command_args_multicore_full():
    cfg = E2ServerConfig(
        emulator="E2",
        device="R7F702300",
        serial_number="e2:_9es002310c",
        main_clock_mhz=20.0,
        lpd_type=4,
        power_target=True,
        supply_voltage="5.5V",
        security_id="FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF",
        ptimer_clock_mhz=20.0,
        force_reset=True,
        cores=[
            CoreConfig(name="PE0", state="enable", core_id=256, gdb_target="main"),
            CoreConfig(name="PE1", state="enable", core_id=257, gdb_target="61235"),
        ],
        sync_mode="sync",
        trace_enable=["PE0", "PE1"],
        trace_clock={"PE0": 400.0, "PE1": 200.0},
    )
    args = build_command_args(cfg, 61234)
    joined = " ".join(args)
    assert "-g E2 -t R7F702300 -p 61234" in joined
    assert "-sn= e2:_9es002310c" in joined
    assert "-umFreq= 20.00" in joined
    assert "-w 1 -usupplyVoltage= 1" in joined
    assert "-uCore= PE0|enable|256|main" in joined
    assert "-uCore= PE1|enable|257|61235" in joined
    assert "-uSyncMode= sync" in joined
    assert "-uTraceEnable= PE0|PE1" in joined
    assert "-uTraceClock= PE0|400.0|PE1|200.0" in joined
    assert "-uPTimerClock= 20.0" in joined
    assert "-uForceReset= 1" in joined


async def test_e2_server_start_and_stop(tmp_path: Path):
    srv_exe = _make_wrapper_script(tmp_path, "fake-e2-server-gdb", "server")
    cfg = E2ServerConfig(device="R7F702300", main_clock_mhz=16.0)
    proc = E2ServerProcess(srv_exe, cfg)
    try:
        info = await proc.start(timeout=5.0)
        assert info.main_port > 0
        assert proc.is_alive()
        logs = proc.get_logs()
        assert "GDBServer for Renesas targets" in logs
    finally:
        await proc.stop()
    assert not proc.is_alive()


async def test_e2_server_detects_fatal_error(tmp_path: Path):
    srv_exe = _make_wrapper_script(tmp_path, "fake-e2-fail", "server", "--fail-connect")
    cfg = E2ServerConfig(device="R7F702300")
    proc = E2ServerProcess(srv_exe, cfg)
    with pytest.raises(E2ServerError, match="0x80080008|error"):
        await proc.start(timeout=5.0)
    assert not proc.is_alive()
