"""Tests for launch configs, raw options, FSP XML, SVD/SFRX/JSON register DB, CC-RH map, and real ELF."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from rh850_e2_mcp.exceptions import RegisterDatabaseError
from rh850_e2_mcp.parsers.elf_map_parser import (
    inspect_elf_binary,
    lookup_address_in_elf,
    parse_ccrh_map_file,
)
from rh850_e2_mcp.parsers.fsp_parser import parse_fsp_configuration_xml
from rh850_e2_mcp.parsers.launch_parser import (
    parse_e2studio_launch_xml,
    parse_raw_server_options,
    parse_vscode_launch_json,
)
from rh850_e2_mcp.parsers.register_db import RegisterDatabase

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_vscode_launch_jsonc():
    configs = parse_vscode_launch_json(FIXTURES / "sample_launch.json", workspace_dir="/ws/app")
    assert len(configs) == 1
    cfg = configs[0]
    assert cfg.name == "RH850 U2B E2 HardwareDebug"
    assert cfg.elf_path == "/ws/app/build/HardwareDebug/app.x"
    assert cfg.e2.device == "R7F70254x_Fusa"
    assert cfg.e2.emulator == "E2"
    assert cfg.e2.main_clock_mhz == 16.0
    assert cfg.e2.lpd_type == 4
    assert cfg.e2.power_target is True
    assert cfg.e2.supply_voltage == "3.3V"
    assert cfg.e2.ptimer_clock_mhz == 16.0
    assert [c.name for c in cfg.e2.cores] == ["PE0", "PE1"]
    assert cfg.e2.extra_gdb_args == ["-readnow"]


def test_parse_e2studio_launch_xml():
    cfg = parse_e2studio_launch_xml(FIXTURES / "sample_e2studio.launch", workspace_dir="/proj")
    assert cfg.e2.device == "R7F702300"
    assert cfg.e2.emulator == "E2"
    assert cfg.e2.main_clock_mhz == 20.0
    assert cfg.e2.lpd_type == 4
    assert cfg.e2.power_target is True
    assert cfg.e2.supply_voltage == "5.5V"
    assert cfg.e2.serial_number == "e2:_9es002310c"
    assert cfg.e2.ptimer_clock_mhz == 20.0
    assert cfg.e2.force_reset is True
    assert len(cfg.e2.cores) == 2
    assert cfg.e2.cores[1].gdb_target == "61235"
    assert cfg.elf_path == str(Path("/proj/HardwareDebug/rh850_fsp_app.x").resolve())


def test_parse_raw_server_options_windows_backslashes():
    raw = (
        r"[Raw options] : C:\Renesas\e2_studio\DebugComp\RH850\e2-server-gdb.exe "
        r"-g E2 -t R7F70254x_F -uConnectionTimeout= 30 -umFreq= 8.00 -ulpdType= 4 "
        r"-w 1 -usupplyVoltage= 1 -uCore= PE0|enable|256|main -uCore= PE1|enable|257|61235 "
        r"-uTraceEnable= PE0|PE1 -uTraceClock= PE0|400.0|PE1|200.0 --english --gdbVersion= 12.1"
    )
    e2 = parse_raw_server_options(raw)
    assert e2.server_executable == r"C:\Renesas\e2_studio\DebugComp\RH850\e2-server-gdb.exe"
    assert e2.emulator == "E2"
    assert e2.device == "R7F70254x_F"
    assert e2.main_clock_mhz == 8.0
    assert e2.power_target is True
    assert e2.supply_voltage == "5.5V"
    assert len(e2.cores) == 2
    assert e2.cores[0].name == "PE0"
    assert e2.cores[1].gdb_target == "61235"
    assert e2.trace_enable == ["PE0", "PE1"]
    assert e2.trace_clock == {"PE0": 400.0, "PE1": 200.0}
    assert e2.gdb_version == "12.1"


def test_parse_fsp_configuration_xml():
    summary = parse_fsp_configuration_xml(FIXTURES / "sample_fsp_configuration.xml")
    assert summary.device == "R7F702300BFABB"
    assert summary.board == "Y-RH850-U2A16-516PIN-PB"
    assert summary.toolchain == "CC-RH"
    assert summary.toolchain_version == "2.08.00"
    assert summary.cores == ["PE0", "PE1", "PE2", "PE3"]
    assert summary.clocks["clock.pll0"] == "400000000"
    assert len(summary.pins) == 3
    assert len(summary.modules) == 2
    assert summary.modules[0].instance_name == "g_timer0"
    assert len(summary.interrupts) >= 3
    assert "R7F702300BFABB" in summary.summary_text


def test_register_db_svd_sfrx_json(tmp_path: Path):
    db = RegisterDatabase()
    r1 = db.load_file(FIXTURES / "sample_rh850.svd")
    assert r1["format"] == "svd"
    # OSTM1 derivedFrom OSTM0
    ostm1_ctl = db.get_register("OSTM1", "CTL")
    assert ostm1_ctl.address == 0xFFD70120
    assert ostm1_ctl.size_bits == 8

    # Decode & encode bitfields with enum name
    decoded = db.decode_value(ostm1_ctl, 0x03)
    assert decoded["fields"]["MD0"]["enum"] == "ENABLED"
    assert decoded["fields"]["MD1"]["enum"] == "FREE_RUN"
    encoded = db.encode_bitfields(ostm1_ctl, 0x00, {"MD0": "ENABLED", "MD1": "FREE_RUN"})
    assert encoded == 0x03

    # SFRX format
    r2 = db.load_file(FIXTURES / "sample_rh850.sfrx")
    assert r2["format"] == "sfrx"
    lwbr = db.get_register("RLIN30", "LWBR")
    assert lwbr.address == 0xFFCF0001
    assert lwbr.size_bits == 8
    assert db.encode_bitfields(lwbr, 0, {"LPRS": "DIV4", "LWBR0": 1}) == 0x05

    lcuc = db.get_register("RLIN30", "LCUC")
    assert lcuc.address == 0xFFCF0008
    assert db.encode_bitfields(lcuc, 0, {"OM1": 1}) == 0x02

    # JSON overlay format
    json_path = tmp_path / "custom_regs.json"
    json_path.write_text(
        json.dumps(
            {
                "peripherals": {
                    "CUSTOM": {
                        "base_address": "0xFFF00000",
                        "registers": {
                            "CTRL": {
                                "offset": "0x04",
                                "size_bits": 32,
                                "fields": [
                                    {"name": "EN", "bit_offset": 0, "bit_width": 1, "enumerated_values": {"0": "OFF", "1": "ON"}}
                                ],
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    r3 = db.load_file(json_path)
    assert r3["format"] == "json"
    assert db.get_register("CUSTOM", "CTRL").address == 0xFFF00004

    # Fuzzy suggestion on miss
    with pytest.raises(RegisterDatabaseError, match="OSTM0"):
        db.get_peripheral("OST0")


def test_parse_ccrh_map_file():
    report = parse_ccrh_map_file(FIXTURES / "sample_ccrh.map")
    assert report.total_code_bytes == 0x200 + 0x1000 + 0x200
    assert report.total_ram_bytes == 0x100 + 0x400 + 0x1000
    sym_names = [s.name for s in report.symbols]
    assert "_main" in sym_names
    assert "_g_counter" in sym_names


def test_inspect_real_elf_binary(tmp_path: Path):
    c_src = tmp_path / "tiny.c"
    c_src.write_text("int g_magic = 1234;\nint main(void) { return g_magic; }\n", encoding="utf-8")
    elf_out = tmp_path / "tiny.elf"
    subprocess.run(["gcc", "-g", "-O0", str(c_src), "-o", str(elf_out)], check=True)

    report = inspect_elf_binary(elf_out, symbol_filter="g_magic")
    assert report.has_dwarf_debug is True
    assert report.rom_bytes > 0
    assert any(s.name == "g_magic" for s in report.symbols)
    g_addr = next(s.address for s in report.symbols if s.name == "g_magic")

    lookup = lookup_address_in_elf(elf_out, g_addr)
    assert lookup["symbol"]["name"] == "g_magic"
