"""End-to-end MCP SDK v2 Client test exercising tools, resources, prompts, and ToolError handling."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

from mcp import Client

from rh850_e2_mcp.config import CoreConfig, E2ServerConfig, ProjectConfig
from rh850_e2_mcp.gdb.session_manager import DebugSessionManager
from rh850_e2_mcp.server import create_mcp_server

MOCK_SCRIPT = Path(__file__).parent / "mock_gdb_server.py"
FIXTURES = Path(__file__).parent / "fixtures"


def _make_wrapper(tmp_path: Path, name: str, mode: str) -> str:
    p = tmp_path / name
    p.write_text(
        f"#!/bin/sh\nexec '{sys.executable}' '{MOCK_SCRIPT}' {mode} \"$@\"\n",
        encoding="utf-8",
    )
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def _extract_json(call_result) -> dict | list:
    if call_result.structured_content is not None:
        return call_result.structured_content
    text = call_result.content[0].text
    return json.loads(text)


async def test_mcp_server_end_to_end(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2", "server")
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb", "gdb")
    cfg = ProjectConfig(
        name="E2E_MCP",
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
    session = DebugSessionManager(project_config=cfg)
    mcp_srv, _ = create_mcp_server(session=session)

    try:
        async with Client(mcp_srv) as client:
            tools_resp = await client.list_tools()
            tool_names = {t.name for t in tools_resp.tools}
            assert len(tool_names) >= 50
            for expected in (
                "doctor_environment",
                "import_launch_config",
                "inspect_fsp_project",
                "connect_target",
                "smoke_test_target",
                "analyze_rh850_fault",
                "get_debug_snapshot",
                "read_peripheral_register",
                "write_peripheral_register",
                "live_watch_add",
                "live_watch_sample",
                "build_and_flash",
                "serial_wait_for",
                "gdb_raw_command",
            ):
                assert expected in tool_names, f"Missing tool: {expected}"

            # Resources & prompts
            res_list = await client.list_resources()
            res_uris = {str(r.uri) for r in res_list.resources}
            assert "rh850://session/status" in res_uris
            assert "rh850://rh850/system-registers" in res_uris

            prompts = await client.list_prompts()
            prompt_names = {p.name for p in prompts.prompts}
            assert {"debug_crash_triage", "build_flash_verify", "multicore_bringup_check"} <= prompt_names

            # Error handling: calling get_backtrace before connect returns is_error=True with actionable message
            err_res = await client.call_tool("get_backtrace", {})
            assert err_res.is_error is True
            assert "No active RH850 debug session" in err_res.content[0].text

            # FSP inspection tool
            fsp_res = await client.call_tool(
                "inspect_fsp_project",
                {"config_xml_path": str(FIXTURES / "sample_fsp_configuration.xml")},
            )
            assert fsp_res.is_error is False
            fsp_data = _extract_json(fsp_res)
            assert fsp_data["device"] == "R7F702300BFABB"

            # Load SVD register definitions
            load_res = await client.call_tool(
                "load_register_definitions",
                {"file_path": str(FIXTURES / "sample_rh850.svd")},
            )
            assert load_res.is_error is False

            # Connect target & run debug flow over MCP
            conn_res = await client.call_tool("connect_target", {"flash": False, "reset": False})
            assert conn_res.is_error is False
            conn_data = _extract_json(conn_res)
            assert conn_data["connected"] is True

            # Fault analysis on PE1
            fa_res = await client.call_tool("analyze_rh850_fault", {"core": "PE1"})
            assert fa_res.is_error is False
            fa_data = _extract_json(fa_res)
            assert fa_data["active_exception"]["name"] == "MDP"

            # Read/write peripheral register via MCP
            pr_res = await client.call_tool(
                "write_peripheral_register",
                {"peripheral": "OSTM0", "register": "CTL", "bitfields": {"MD1": "FREE_RUN"}},
            )
            assert pr_res.is_error is False
            pr_data = _extract_json(pr_res)
            assert pr_data["read_back"]["fields"]["MD1"]["enum"] == "FREE_RUN"

            # Live-Watch add + resume + read
            await client.call_tool("live_watch_add", {"expression": "g_counter", "core": "PE0"})
            await client.call_tool("resume", {"core": "PE0"})
            lw_res = await client.call_tool("live_watch_read", {"core": "PE0"})
            assert lw_res.is_error is False
            lw_data = _extract_json(lw_res)
            assert "g_counter" in lw_data["items"]

            # Read MCP resource
            status_r = await client.read_resource("rh850://session/status")
            status_text = status_r.contents[0].text
            assert json.loads(status_text)["connected"] is True

            # Disconnect cleanly
            disc_res = await client.call_tool("disconnect_target", {})
            assert disc_res.is_error is False

            # Run end-to-end smoke test tool
            st_res = await client.call_tool("smoke_test_target", {})
            assert st_res.is_error is False
            st_data = _extract_json(st_res)
            assert st_data["ok"] is True
    finally:
        await session.shutdown()
