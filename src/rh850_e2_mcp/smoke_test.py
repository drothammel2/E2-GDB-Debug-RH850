"""End-to-end hardware smoke test for Renesas E2 Emulator + RH850 targets."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .discovery import discover_renesas_environment, resolve_executable
from .gdb.session_manager import DebugSessionManager


def _exe_available(path_or_cmd: str | None) -> bool:
    if not path_or_cmd:
        return False
    return Path(path_or_cmd).is_file() or shutil.which(path_or_cmd) is not None


def _build_hints(config: ProjectConfig, error_text: str, logs: dict[str, Any]) -> list[str]:
    """Generate actionable Renesas E2 / RH850/U2A troubleshooting hints from errors and logs."""
    blob = f"{error_text}\n{logs.get('e2_server', '')}".lower()
    hints: list[str] = []

    def _add(msg: str) -> None:
        if msg not in hints:
            hints.append(msg)

    if any(k in blob for k in ("cannot communicate", "can not communicate", "emulator", "usb", "0x00000d05")):
        _add(
            "Verify the E2 Emulator USB cable is connected, Renesas USB drivers are installed, "
            "and no other session (e.g. e2 studio) holds the emulator open."
        )
    if any(k in blob for k in ("0x80080008", "failed in connecting", "has failed with error code", "0xffffffff")):
        _add(
            "Check target power supply (use external power with -w 0 on Y-ASK-RH850U2A Starter Kits, "
            "or enable power_target=True / -w 1 only if the board draws <= 200 mA)."
        )
        _add(
            "Check main crystal frequency (-umFreq= 20.00 for RH850/U2A Starter Kits) and "
            "debug interface (-ulpdType= 4 for LPD 4-pin, 0 for LPD 1-pin, 15 for JTAG)."
        )
    if any(k in blob for k in ("security", "authentication", "ocd")):
        _add("Verify security_id (-usecurityID=) and ocd_id (-uocdID=) match the target device.")
    if "not supported" in blob or "undefined symbol" in blob:
        _add(
            "Confirm the RH850 device code (e.g. R7F702300 for U2A16, R7F702301 for U2A8, "
            "R7F702302 for U2A6) matches your installed IoFiles / DebugComp package."
        )
    if "raw options" in blob or not hints:
        _add(
            "If connecting fails with structured defaults, copy the '[Raw options]' line from "
            "e2 studio's Console and pass it via --raw-options or import_launch_config(source_type='raw')."
        )
    if config.e2.device.upper().startswith("R7F7023") and config.e2.main_clock_mhz != 20.0:
        _add(
            f"Y-ASK-RH850U2A Starter Kits use a 20 MHz crystal; current main_clock_mhz is "
            f"{config.e2.main_clock_mhz}."
        )
    if config.e2.device.upper().startswith("R7F7023") and config.e2.lpd_type != 4:
        _add(
            f"Y-ASK-RH850U2A Starter Kits normally use 4-pin LPD (-ulpdType= 4); current "
            f"lpd_type is {config.e2.lpd_type}."
        )
    return hints


def _record_step(
    steps: list[dict[str, Any]],
    name: str,
    status: str,
    started: float,
    *,
    details: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    steps.append(
        {
            "name": name,
            "status": status,
            "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
            "details": details or {},
            "error": error,
        }
    )


def _skip_step(steps: list[dict[str, Any]], name: str, reason: str) -> None:
    steps.append(
        {
            "name": name,
            "status": "skip",
            "duration_ms": 0.0,
            "details": {"reason": reason},
            "error": None,
        }
    )


async def run_smoke_test(
    config: ProjectConfig,
    *,
    session: DebugSessionManager | None = None,
    flash: bool = False,
    verify: bool = False,
    read_addr: str | int | None = None,
    startup_timeout: float = 25.0,
    keep_connected: bool = False,
) -> dict[str, Any]:
    """Run an end-to-end E2 Emulator + RH850 target verification sequence."""
    overall_start = time.monotonic()
    cfg = config.model_copy(deep=True)
    prev_cfg = session.project_config if session is not None else None
    active_session = session or DebugSessionManager(project_config=cfg)
    if session is not None:
        active_session.project_config = cfg

    steps: list[dict[str, Any]] = []
    ok = True
    connected = False
    first_error = ""
    captured_logs: dict[str, Any] = {"e2_server": "", "gdb_mi": {}}
    hints: list[str] = []

    # 1. Environment check
    t0 = time.monotonic()
    env = discover_renesas_environment(cfg.project_dir)
    server_exe = resolve_executable(
        cfg.e2.server_executable, env.e2_server_gdb, env.e2_server_gdb_candidates
    )
    gdb_exe = resolve_executable(
        cfg.e2.gdb_executable, env.rh850_gdb, env.rh850_gdb_candidates
    )
    server_ok = cfg.e2.attach_existing_server or _exe_available(server_exe)
    gdb_ok = _exe_available(gdb_exe)
    env_details = {
        "os": env.os,
        "e2_server_gdb": server_exe,
        "e2_server_available": server_ok,
        "rh850_gdb": gdb_exe,
        "rh850_gdb_available": gdb_ok,
        "attach_existing_server": cfg.e2.attach_existing_server,
        "io_files_dirs": len(env.io_files_dirs),
        "warnings": env.warnings,
    }
    if server_ok and gdb_ok:
        _record_step(steps, "environment", "pass", t0, details=env_details)
    else:
        missing = []
        if not server_ok:
            missing.append("e2-server-gdb")
        if not gdb_ok:
            missing.append("RH850 GDB (v850-elf-gdb / rh850-elf-gdb)")
        err = f"Missing required debugger executable(s): {', '.join(missing)}"
        _record_step(steps, "environment", "fail", t0, details=env_details, error=err)
        ok = False
        first_error = err

    try:
        # 2. Connect
        pc_value: str | None = None
        if not ok:
            _skip_step(steps, "connect", "Skipped because environment check failed.")
        else:
            t0 = time.monotonic()
            try:
                conn_res = await active_session.connect(startup_timeout=startup_timeout)
                connected = True
                _record_step(steps, "connect", "pass", t0, details=conn_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "connect", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # 3. Cores & threads
        if not connected:
            _skip_step(steps, "cores", "Skipped because target is not connected.")
        else:
            t0 = time.monotonic()
            try:
                cores_res = await active_session.list_cores_and_threads()
                _record_step(steps, "cores", "pass", t0, details=cores_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "cores", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # 4. General registers
        if not connected:
            _skip_step(steps, "registers", "Skipped because target is not connected.")
        else:
            t0 = time.monotonic()
            try:
                regs_res = await active_session.read_registers(names=["pc", "r3", "r31", "psw"])
                regs_map = regs_res.get("registers", {})
                pc_value = next(
                    (v for k, v in regs_map.items() if k.lower() == "pc" and v is not None),
                    None,
                )
                _record_step(steps, "registers", "pass", t0, details=regs_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "registers", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # 5. RH850 system registers
        if not connected:
            _skip_step(steps, "system_registers", "Skipped because target is not connected.")
        else:
            t0 = time.monotonic()
            try:
                sys_res = await active_session.read_rh850_system_registers(group="basic")
                _record_step(steps, "system_registers", "pass", t0, details=sys_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "system_registers", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # 6. Fault analysis
        if not connected:
            _skip_step(steps, "fault_analysis", "Skipped because target is not connected.")
        else:
            t0 = time.monotonic()
            try:
                fault_res = await active_session.analyze_rh850_fault()
                _record_step(steps, "fault_analysis", "pass", t0, details=fault_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "fault_analysis", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # 7. Memory read
        if not connected:
            _skip_step(steps, "memory_read", "Skipped because target is not connected.")
        else:
            target_addr = str(read_addr) if read_addr is not None else pc_value
            if not target_addr:
                _skip_step(steps, "memory_read", "No read_addr supplied and PC register unavailable.")
            else:
                t0 = time.monotonic()
                try:
                    mem_res = await active_session.read_memory(target_addr, length=16, word_size=4)
                    _record_step(steps, "memory_read", "pass", t0, details=mem_res)
                except Exception as exc:
                    err = str(exc)
                    _record_step(steps, "memory_read", "fail", t0, error=err)
                    ok = False
                    first_error = first_error or err

        # 8. Optional flash
        if not flash:
            _skip_step(steps, "flash", "Flash test not requested (pass flash=True / --flash).")
        elif not connected:
            _skip_step(steps, "flash", "Skipped because target is not connected.")
        elif not cfg.elf_path:
            _skip_step(steps, "flash", "Skipped because elf_path / --elf is not configured.")
        else:
            t0 = time.monotonic()
            try:
                flash_res = await active_session.flash_program(elf_path=cfg.elf_path, verify=verify)
                _record_step(steps, "flash", "pass", t0, details=flash_res)
            except Exception as exc:
                err = str(exc)
                _record_step(steps, "flash", "fail", t0, error=err)
                ok = False
                first_error = first_error or err

        # Capture logs before disconnecting if anything failed
        if not ok:
            try:
                captured_logs = active_session.get_server_logs(lines=120)
            except Exception:
                captured_logs = {"e2_server": "", "gdb_mi": {}}
            hints = _build_hints(cfg, first_error, captured_logs)
    finally:
        if keep_connected and ok and connected:
            _skip_step(steps, "disconnect", "Kept session connected (keep_connected=True).")
        else:
            t0 = time.monotonic()
            try:
                disc_res = await active_session.disconnect()
                if connected:
                    _record_step(steps, "disconnect", "pass", t0, details=disc_res)
                else:
                    _skip_step(steps, "disconnect", "Not connected.")
            except Exception as exc:
                _record_step(steps, "disconnect", "fail", t0, error=str(exc))
                if not ok:
                    first_error = first_error or str(exc)
                ok = False
            if session is not None:
                active_session.project_config = prev_cfg

    return {
        "ok": ok,
        "target": {
            "name": cfg.name,
            "emulator": cfg.e2.emulator,
            "device": cfg.e2.device,
            "main_clock_mhz": cfg.e2.main_clock_mhz,
            "lpd_type": cfg.e2.lpd_type,
            "power_target": cfg.e2.power_target,
            "cores": [c.name for c in cfg.e2.cores if c.is_enabled],
        },
        "duration_ms": round((time.monotonic() - overall_start) * 1000.0, 1),
        "steps": steps,
        "hints": hints,
        "logs": captured_logs if not ok else {},
    }


def format_smoke_test_report(report: dict[str, Any]) -> str:
    """Render a smoke test report dict as concise human-readable text."""
    target = report.get("target", {})
    status_label = "PASS" if report.get("ok") else "FAIL"
    cores_str = ", ".join(target.get("cores") or []) or "default"
    lines = [
        f"RH850 E2 Smoke Test: {status_label} ({report.get('duration_ms', 0)} ms)",
        (
            f"Target: {target.get('name', 'rh850')} | "
            f"Emulator: {target.get('emulator', '?')} | "
            f"Device: {target.get('device') or '(unset)'} | "
            f"Clock: {target.get('main_clock_mhz')} MHz | "
            f"LPD: {target.get('lpd_type')} | "
            f"Power: {'ON' if target.get('power_target') else 'OFF'} | "
            f"Cores: {cores_str}"
        ),
        "",
    ]
    badge = {"pass": "[PASS]", "fail": "[FAIL]", "skip": "[SKIP]"}
    for step in report.get("steps", []):
        tag = badge.get(step.get("status", ""), "[????]")
        dur = step.get("duration_ms", 0)
        line = f"  {tag} {step.get('name')} ({dur} ms)"
        if step.get("error"):
            line += f" -- {step['error']}"
        elif step.get("status") == "skip" and step.get("details", {}).get("reason"):
            line += f" -- {step['details']['reason']}"
        lines.append(line)

    hints = report.get("hints") or []
    if hints:
        lines.append("")
        lines.append("Troubleshooting hints:")
        for hint in hints:
            lines.append(f"  - {hint}")

    srv_log = (report.get("logs") or {}).get("e2_server", "").strip()
    if srv_log:
        tail = "\n".join(srv_log.splitlines()[-25:])
        lines.append("")
        lines.append("e2-server-gdb log (tail):")
        lines.append(tail)

    return "\n".join(lines)
