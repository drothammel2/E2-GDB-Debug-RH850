"""Multi-core RH850 session tests covering single-port, dual-port, SFR RMW, Live-Watch, faults, stack, ptimer & trace."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

from rh850_e2_mcp.config import CoreConfig, E2ServerConfig, ProjectConfig
from rh850_e2_mcp.gdb.e2_server import allocate_free_port
from rh850_e2_mcp.gdb.session_manager import DebugSessionManager

MOCK_SCRIPT = Path(__file__).parent / "mock_gdb_server.py"
FIXTURES = Path(__file__).parent / "fixtures"


def _make_wrapper(tmp_path: Path, name: str, mode: str, env_prefix: str = "") -> str:
    p = tmp_path / name
    prefix = f"{env_prefix} " if env_prefix else ""
    p.write_text(
        f"#!/bin/sh\nexec env {prefix}'{sys.executable}' '{MOCK_SCRIPT}' {mode} \"$@\"\n",
        encoding="utf-8",
    )
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


async def test_multicore_shared_port_full_workflow(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2-server", "server")
    gdb_exe = _make_wrapper(tmp_path, "fake-rh850-gdb", "gdb")
    cfg = ProjectConfig(
        name="U2A_Test",
        register_files=[str(FIXTURES / "sample_rh850.svd"), str(FIXTURES / "sample_rh850.sfrx")],
        e2=E2ServerConfig(
            server_executable=srv_exe,
            gdb_executable=gdb_exe,
            device="R7F702300",
            cores=[
                CoreConfig(name="PE0", state="enable", core_id=256, gdb_target="main"),
                CoreConfig(name="PE1", state="enable", core_id=257, gdb_target="main"),
            ],
        ),
    )

    session = DebugSessionManager()
    try:
        conn = await session.connect(config=cfg)
        assert conn["connected"] is True
        assert set(conn["cores"].keys()) == {"PE0", "PE1"}
        assert conn["cores"]["PE0"]["shared_gdb"] is True
        assert conn["cores"]["PE0"]["thread_id"] == "1"
        assert conn["cores"]["PE1"]["thread_id"] == "2"

        # PE0 is normal, PE1 has active MDP fault
        pe0_fault = await session.analyze_rh850_fault(core="PE0")
        assert pe0_fault["active_exception_level"] == "NORMAL"

        pe1_fault = await session.analyze_rh850_fault(core="PE1")
        assert pe1_fault["active_exception_level"] == "EI"
        assert pe1_fault["active_exception"]["name"] == "MDP"
        assert pe1_fault["mea"] == "0xDEADBEEF"
        assert pe1_fault["mei_decoded"]["access_type"] == "WRITE"

        # Core switching
        sel = await session.select_core("PE1")
        assert sel["active_core"] == "PE1"
        snap = await session.get_debug_snapshot()
        assert snap["core"] == "PE1"
        assert "MDP" in snap["fault_summary"]

        # Peripheral SFR decode + bitfield RMW write + read-back
        ctl_before = await session.read_peripheral_register("OSTM0", "CTL")
        assert ctl_before["fields"]["MD0"]["enum"] == "ENABLED"
        wres = await session.write_peripheral_register(
            "OSTM0", "CTL", bitfields={"MD1": "FREE_RUN"}
        )
        assert wres["read_back"]["fields"]["MD0"]["enum"] == "ENABLED"
        assert wres["read_back"]["fields"]["MD1"]["enum"] == "FREE_RUN"

        # SFRX register
        lwbr = await session.read_peripheral_register("RLIN30", "LWBR")
        assert lwbr["fields"]["LPRS"]["enum"] == "DIV4"

        # Stack watermark check (1024 bytes, top 256 bytes dirty => 25.0%)
        stk = await session.check_stack_usage(0xFEBF1000, 0x400, core="PE0")
        assert stk["used_watermark_bytes"] == 256
        assert stk["usage_percent"] == 25.0
        assert stk["sp_in_bounds"] is True
        assert stk["overflow_warning"] is False

        # Live-Watch while running (mock increments g_counter every 30ms when running)
        await session.live_watch.add(session, "g_counter", core="PE0")
        await session.resume(core="PE0")
        sample = await session.live_watch.sample(session, duration_ms=160, interval_ms=40, core="PE0")
        assert sample["stats"]["g_counter"]["changes"] >= 1
        assert sample["stats"]["g_counter"]["last"] > sample["stats"]["g_counter"]["first"]

        waited = await session.live_watch.wait_until(
            session, name="g_counter", operator="changed", timeout_ms=1000, interval_ms=25, core="PE0"
        )
        assert waited["matched"] is True

        await session.halt(core="PE0")

        # PTimer & Trace monitor commands
        pt = await session.performance_timer("read", core="PE0")
        assert "PTimer ch0" in pt["output"]
        tr_on = await session.trace_control("start", core="PE0")
        assert "Trace started" in tr_on["output"]
        tr_st = await session.trace_control("status", core="PE0")
        assert "active=True" in tr_st["output"]

        # Breakpoints & raw command
        bp = await session.set_breakpoint("main", hardware=True, core="PE0")
        assert bp["breakpoint"]["type"] == "hw breakpoint"
        blist = await session.list_breakpoints(core="PE0")
        assert blist["count"] == 1
        raw_mon = await session.raw_command("status_check", mode="monitor", core="PE0")
        assert "status_check" in raw_mon["output"]

        # Frame-specific locals/arguments query
        locs = await session.get_locals(include_args=True, frame=1, core="PE0")
        assert any(a["name"] == "caller_arg" for a in locs["arguments"])
    finally:
        await session.shutdown()


async def test_multicore_dual_port_dedicated_gdbs(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2-dual", "server")
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb-dual", "gdb")
    pe1_port = allocate_free_port()
    cfg = ProjectConfig(
        name="U2A_DualPort",
        e2=E2ServerConfig(
            server_executable=srv_exe,
            gdb_executable=gdb_exe,
            device="R7F702300",
            cores=[
                CoreConfig(name="PE0", state="enable", core_id=256, gdb_target="main"),
                CoreConfig(name="PE1", state="enable", core_id=257, gdb_target=str(pe1_port)),
            ],
        ),
    )

    session = DebugSessionManager()
    try:
        conn = await session.connect(config=cfg)
        assert conn["cores"]["PE0"]["shared_gdb"] is False
        assert conn["cores"]["PE1"]["shared_gdb"] is False
        assert conn["cores"]["PE1"]["port"] == pe1_port
        assert session.cores["PE0"].gdb is not session.cores["PE1"].gdb

        cores_info = await session.list_cores_and_threads()
        assert len(cores_info["cores"]) == 2
    finally:
        await session.shutdown()


async def test_uppercase_register_names_case_insensitive(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2-upper", "server")
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb-upper", "gdb", "MOCK_UPPERCASE_REGS=1")
    cfg = ProjectConfig(
        name="U2A_UpperRegs",
        e2=E2ServerConfig(
            server_executable=srv_exe,
            gdb_executable=gdb_exe,
            device="R7F702300",
            cores=[
                CoreConfig(name="PE0", state="enabled", core_id=256, gdb_target="main"),
                CoreConfig(name="PE1", state="enabled", core_id=257, gdb_target="main"),
            ],
        ),
    )
    session = DebugSessionManager()
    try:
        await session.connect(config=cfg)
        pe1_fault = await session.analyze_rh850_fault(core="PE1")
        assert pe1_fault["active_exception_level"] == "EI"
        assert pe1_fault["active_exception"]["name"] == "MDP"
        assert pe1_fault["mea"] == "0xDEADBEEF"

        dis = await session.disassemble(count=2, core="PE0")
        assert len(dis["asm_insns"]) == 2

        wr = await session.write_register("r1", "0x55", core="PE0")
        assert int(wr["value"], 0) == 0x55

        stk = await session.check_stack_usage(0xFEBF1000, 0x400, core="PE0")
        assert stk["sp_in_bounds"] is True
        assert stk["current_sp_r3"] is not None
    finally:
        await session.shutdown()


async def test_no_initial_stop_sync_autohalt_and_after_seq(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2-nostop", "server")
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb-nostop", "gdb", "MOCK_NO_INITIAL_STOP=1")
    dummy_elf = tmp_path / "dummy.x"
    dummy_elf.write_bytes(b"\x7fELF")
    cfg = ProjectConfig(
        name="U2A_NoInitialStop",
        elf_path=str(dummy_elf),
        e2=E2ServerConfig(
            server_executable=srv_exe,
            gdb_executable=gdb_exe,
            device="R7F702300",
            cores=[CoreConfig(name="PE0", state="enabled", core_id=256, gdb_target="main")],
        ),
    )
    session = DebugSessionManager()
    try:
        await session.connect(config=cfg)
        assert session.cores["PE0"].gdb.state == "halted"

        # Flash while halted
        f1 = await session.flash_program(core="PE0")
        assert f1["flashed"] == str(dummy_elf)

        # Resume then flash auto-halts
        await session.resume(core="PE0")
        assert session.cores["PE0"].gdb.state == "running"
        f2 = await session.flash_program(core="PE0")
        assert f2["flashed"] == str(dummy_elf)
        assert session.cores["PE0"].gdb.state == "halted"

        # Reset halt_at_main, run_to_function, and step all await fresh stop seq
        rst = await session.reset_target(halt_at_main=True, core="PE0")
        assert rst["stop"] is not None
        assert rst["stop"]["reason"] == "breakpoint-hit"

        rtf = await session.run_to_function("main", hardware=True, core="PE0")
        assert rtf["stop"] is not None
        assert rtf["stop"]["reason"] == "breakpoint-hit"

        stp = await session.step("over", core="PE0")
        assert stp["stop"] is not None
        assert stp["stop"]["reason"] == "end-stepping-range"
    finally:
        await session.shutdown()
