"""Tests for RH850/U2A Starter Kit presets, smoke test runner, formatter, and CLI mode."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from rh850_e2_mcp.config import (
    STARTER_KIT_PRESETS,
    get_starter_kit_preset,
    save_project_config,
)
from rh850_e2_mcp.gdb.session_manager import DebugSessionManager
from rh850_e2_mcp.smoke_test import format_smoke_test_report, run_smoke_test

MOCK_SCRIPT = Path(__file__).parent / "mock_gdb_server.py"


def _make_wrapper(tmp_path: Path, name: str, mode: str, extra_flag: str = "") -> str:
    p = tmp_path / name
    p.write_text(
        f"#!/bin/sh\nexec '{sys.executable}' '{MOCK_SCRIPT}' {mode} {extra_flag} \"$@\"\n",
        encoding="utf-8",
    )
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_starter_kit_presets():
    assert {"u2a16", "u2a16-single", "u2a8", "u2a6"} <= set(STARTER_KIT_PRESETS.keys())

    u2a16 = get_starter_kit_preset("u2a16")
    assert u2a16.e2.device == "R7F702300"
    assert u2a16.e2.main_clock_mhz == 20.0
    assert u2a16.e2.lpd_type == 4
    assert u2a16.e2.power_target is False
    assert len(u2a16.e2.cores) == 4

    single = get_starter_kit_preset("u2a16-single")
    assert single.e2.device == "R7F702300"
    assert len(single.e2.cores) == 1

    u2a8 = get_starter_kit_preset("u2a8")
    assert u2a8.e2.device == "R7F702301"
    assert len(u2a8.e2.cores) == 2
    assert get_starter_kit_preset("u2a6").e2.device == "R7F702302"

    with pytest.raises(ValueError, match="Unknown starter kit preset"):
        get_starter_kit_preset("nonexistent")


async def test_smoke_test_resolves_bare_gdb_name_via_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    srv_exe = _make_wrapper(
        tmp_path, "e2-server-gdb", "server", "--renesas-real-output --single-client-strict"
    )
    gdb_exe = _make_wrapper(tmp_path, "v850-elf-gdb", "gdb")
    monkeypatch.setenv("RH850_E2_SERVER_GDB", srv_exe)
    monkeypatch.setenv("RH850_GDB", gdb_exe)

    cfg = get_starter_kit_preset("u2a16-single")
    cfg.e2.gdb_executable = "v850-elf-gdb"
    report = await run_smoke_test(cfg, startup_timeout=5.0)
    assert report["ok"] is True


async def test_run_smoke_test_pass_real_output_strict_single_client(tmp_path: Path):
    srv_exe = _make_wrapper(
        tmp_path, "fake-e2-real", "server", "--renesas-real-output --single-client-strict"
    )
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb", "gdb")
    cfg = get_starter_kit_preset("u2a16-single")
    cfg.e2.server_executable = srv_exe
    cfg.e2.gdb_executable = gdb_exe

    orig_cfg = get_starter_kit_preset("u2a8")
    session = DebugSessionManager(project_config=orig_cfg)
    report = await run_smoke_test(cfg, session=session, startup_timeout=5.0)
    assert report["ok"] is True
    assert session.project_config.e2.device == "R7F702301"

    step_status = {s["name"]: s["status"] for s in report["steps"]}
    for name in (
        "environment",
        "connect",
        "cores",
        "registers",
        "system_registers",
        "fault_analysis",
        "memory_read",
        "disconnect",
    ):
        assert step_status[name] == "pass", f"Expected {name}=pass, got {step_status[name]}"
    assert step_status["flash"] == "skip"

    rendered = format_smoke_test_report(report)
    assert "PASS" in rendered


async def test_run_smoke_test_failure_diagnostics(tmp_path: Path):
    srv_exe = _make_wrapper(tmp_path, "fake-e2-err", "server", "--fail-error-code")
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb", "gdb")
    cfg = get_starter_kit_preset("u2a16-single")
    cfg.e2.server_executable = srv_exe
    cfg.e2.gdb_executable = gdb_exe

    report = await run_smoke_test(cfg, startup_timeout=5.0)
    assert report["ok"] is False
    step_status = {s["name"]: s["status"] for s in report["steps"]}
    assert step_status["connect"] == "fail"
    assert step_status["disconnect"] == "skip"
    assert "0x00000d05" in (report["logs"].get("e2_server") or "")
    assert len(report["hints"]) > 0

    rendered = format_smoke_test_report(report)
    assert "FAIL" in rendered
    assert "Troubleshooting hints:" in rendered


def test_smoke_test_cli_subprocess_exit_codes(tmp_path: Path):
    gdb_exe = _make_wrapper(tmp_path, "fake-gdb", "gdb")

    srv_ok = _make_wrapper(
        tmp_path, "fake-e2-ok", "server", "--renesas-real-output --single-client-strict"
    )
    cfg_ok = get_starter_kit_preset("u2a16-single")
    cfg_ok.e2.server_executable = srv_ok
    cfg_ok.e2.gdb_executable = gdb_exe
    ok_path = save_project_config(cfg_ok, tmp_path / "ok.json")

    res_ok = subprocess.run(
        [sys.executable, "-m", "rh850_e2_mcp", "--smoke-test", "--config", str(ok_path), "--json"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_ok.returncode == 0, res_ok.stderr + res_ok.stdout
    data_ok = json.loads(res_ok.stdout)
    assert data_ok["ok"] is True

    srv_fail = _make_wrapper(tmp_path, "fake-e2-fail", "server", "--fail-error-code")
    cfg_fail = get_starter_kit_preset("u2a16-single")
    cfg_fail.e2.server_executable = srv_fail
    cfg_fail.e2.gdb_executable = gdb_exe
    fail_path = save_project_config(cfg_fail, tmp_path / "fail.json")

    res_fail = subprocess.run(
        [sys.executable, "-m", "rh850_e2_mcp", "--smoke-test", "--config", str(fail_path), "--json"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_fail.returncode == 1
    data_fail = json.loads(res_fail.stdout)
    assert data_fail["ok"] is False
    assert len(data_fail["hints"]) > 0
