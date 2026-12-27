"""Tests for E2ServerProcess CLI flag generation, port discovery, error diagnosis, and cleanup."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from rh850_e2_mcp.config import CoreConfig, E2ServerConfig
from rh850_e2_mcp.exceptions import E2ServerError
from rh850_e2_mcp.gdb.e2_server import E2ServerProcess, build_command_args, patch_raw_server_args
from rh850_e2_mcp.parsers.launch_parser import parse_raw_server_options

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
    assert "-n 0" in joined
    assert "-l" in args
    assert "-uCore= PE0|enabled|256|main" in joined
    assert "-uCore= PE1|enabled|257|61235" in joined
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


async def test_e2_server_renesas_real_output_strict_single_client(tmp_path: Path):
    srv_exe = _make_wrapper_script(
        tmp_path,
        "fake-e2-real",
        "server",
        "--renesas-real-output --single-client-strict",
    )
    cfg = E2ServerConfig(device="R7F702300", main_clock_mhz=20.0, port=0)
    proc = E2ServerProcess(srv_exe, cfg)
    try:
        info = await proc.start(timeout=5.0)
        assert info.main_port > 0
        assert proc.is_alive()
        logs = proc.get_logs()
        assert f"GDB: {info.main_port}" in logs
        assert "prematurely" not in logs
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


async def test_e2_server_detects_fail_error_code(tmp_path: Path):
    srv_exe = _make_wrapper_script(tmp_path, "fake-e2-code", "server", "--fail-error-code")
    cfg = E2ServerConfig(device="R7F702300")
    proc = E2ServerProcess(srv_exe, cfg)
    with pytest.raises(E2ServerError, match="0x00000d05"):
        await proc.start(timeout=5.0)
    assert not proc.is_alive()


def test_raw_server_options_not_duplicated():
    raw = (
        "[Raw options] : -g E2 -t R7F702300 -p 61234 -umFreq= 20.00 "
        "-n 0 -l -uCore= PE0|enabled|256|main"
    )
    e2 = parse_raw_server_options(raw)
    assert e2.extra_server_args == []
    args = build_command_args(e2, 65000)
    assert args.count("-n") == 1
    assert args.count("-l") == 1
    assert args.count("-umFreq=") == 1
    assert args[args.index("-p") + 1] == "65000"


def test_patch_raw_server_args_in_place():
    raw_args = [
        "-g",
        "E2",
        "-t",
        "R7F702300",
        "-umFreq=",
        "16.00",
        "-ulpdType=",
        "0",
        "-w",
        "0",
        "-n",
        "0",
        "-l",
        "-uCustomFlag=",
        "keep_me",
        "-uCore=",
        "PE0|enabled|256|main",
    ]
    patched = patch_raw_server_args(
        raw_args,
        {
            "device": "R7F702301",
            "main_clock_mhz": 20.0,
            "power_target": True,
            "lpd_type": 4,
            "cores": [
                CoreConfig(name="PE0", state="enabled", core_id=256, gdb_target="main"),
                CoreConfig(name="PE1", state="enabled", core_id=257, gdb_target="main"),
                CoreConfig(name="PE2", state="disabled", core_id=258, gdb_target="main"),
            ],
        },
    )
    joined = " ".join(patched)
    assert "-t R7F702301" in joined
    assert "-umFreq= 20.00" in joined
    assert "-ulpdType= 4" in joined
    assert "-w 1" in joined
    assert "-uCustomFlag= keep_me" in joined
    assert "-uCore= PE0|enabled|256|main" in joined
    assert "-uCore= PE1|enabled|257|main" in joined
    assert "PE2" not in joined
    assert patched.count("-t") == 1
    assert patched.count("-umFreq=") == 1
