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


def test_parse_vscode_launch_dict_bool_params_and_disabled_cores(tmp_path: Path):
    lp = tmp_path / "launch.json"
    lp.write_text(
        json.dumps(
            {
                "version": "0.2.0",
                "configurations": [
                    {
                        "name": "U2A Dict Bool",
                        "type": "renesas-hardware",
                        "request": "launch",
                        "program": "${workspaceFolder}/build/app.x",
                        "target": {
                            "deviceFamily": "RH850",
                            "debuggerType": "E2",
                            "device": "R7F702300",
                            "serverParameters": {
                                "-w": True,
                                "-uresetOnReload=": False,
                                "--english": True,
                                "-l": False,
                                "-umFreq=": 20.0,
                            },
                            "cores": [
                                {"name": "PE0", "state": "enable", "coreId": 256, "gdbTarget": "main"},
                                {"name": "PE1", "state": "enabled", "coreId": 257, "gdbTarget": "main"},
                            ],
                            "disabledCores": ["PE1"],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    configs = parse_vscode_launch_json(lp, workspace_dir=str(tmp_path))
    assert len(configs) == 1
    e2 = configs[0].e2
    assert e2.power_target is True
    assert e2.reset_on_reload is False
    assert e2.english is True
    assert e2.main_clock_mhz == 20.0
    assert e2.extra_server_args == []
    assert e2.cores[0].state == "enabled"
    assert e2.cores[0].is_enabled is True
    assert e2.cores[1].state == "disabled"
    assert e2.cores[1].is_enabled is False


def test_parse_raw_server_options_endian_and_listen_flag():
    raw = "-g E2 -t R7F702300 -n 0 -l -uCore= PE0|enabled|256|main"
    e2 = parse_raw_server_options(raw)
    assert e2.endian == "little"
    assert e2.listen_flag is True
    assert e2.extra_server_args == []
    assert len(e2.cores) == 1
    assert e2.cores[0].state == "enabled"


def test_parse_fsp_v11_real_schema(tmp_path: Path):
    xml_path = tmp_path / "configuration.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<raConfiguration version="12">
  <generalSettings>
    <option key="#Board#" value="board.custom"/>
    <option key="CPU" value="RH850U2Ax"/>
    <option key="Core" value="G4MH_CPU0"/>
    <option key="#TargetName#" value="R7F702300BEBBC-C"/>
    <option key="#DeviceCommand#" value="R7F702300B"/>
    <option key="#RTOS#" value="rtos.awsfreertos"/>
    <option key="#FSPVersion#" value="1.1.0"/>
    <option key="#SELECTED_TOOLCHAIN#" value="Renesas_CCRH"/>
    <option key="#ToolchainVersion#" value="v2.08.00"/>
  </generalSettings>
  <raClockConfiguration>
    <node id="board.clock.node.clk_mosc.clk_freq.select" option="board.clock.clk_mosc.clk_freq.select.20m"/>
    <node id="board.clock.node.ckdivmd.cpu_freq.select" option="board.clock.ckdivmd.cpu_freq.select.400m"/>
  </raClockConfiguration>
  <raModuleConfiguration>
    <module id="module.driver.uart_on_rlin3_uart.1">
      <property id="module.driver.uart.name" value="g_uart2"/>
      <property id="module.driver.uart.callback" value="uart2_callback"/>
      <property id="module.driver.uart.txi_ipl" value="board.icu.common.irq.priority12"/>
      <property id="module.driver.uart.interrupt_sel_mux" value="INTSEL_DISABLED"/>
    </module>
    <module id="module.bsp.cpu_config.0">
      <property id="config.bsp.qos.interrupt" value="_disabled"/>
      <property id="config.bsp.qos.p_callback" value="NULL"/>
      <property id="config.bsp.interrupt.nested" value="config.bsp.interrupt.nested.enable"/>
    </module>
  </raModuleConfiguration>
  <raPinConfiguration>
    <symbolicName propertyId="p2_1.symbolic_name" value="LED4"/>
    <pincfg active="false" name="INACTIVE.pincfg" selected="false">
      <configSetting altId="p99_0.unused" configurationId="p99_0"/>
    </pincfg>
    <pincfg active="true" name="R7F702300BEBBC-C.pincfg" selected="true">
      <configSetting altId="p2_1.output.low" configurationId="p2_1"/>
      <configSetting altId="p02_7.rlin32.rlin32tx" configurationId="p02_7"/>
    </pincfg>
  </raPinConfiguration>
</raConfiguration>
""",
        encoding="utf-8",
    )
    summary = parse_fsp_configuration_xml(xml_path)
    assert summary.fsp_version == "1.1.0"
    assert summary.device == "R7F702300BEBBC-C"
    assert summary.device_command == "R7F702300B"
    assert summary.cpu_family == "RH850U2Ax"
    assert summary.rtos == "rtos.awsfreertos"
    assert summary.toolchain == "Renesas_CCRH"
    assert summary.toolchain_version == "v2.08.00"
    assert summary.cores == ["G4MH_CPU0"]
    assert len(summary.clocks) == 2
    assert summary.clocks["board.clock.node.clk_mosc.clk_freq.select"].endswith(".20m")
    assert summary.pin_symbols == {"p2_1": "LED4"}
    assert [p.pin_id for p in summary.pins] == ["p2_1", "p02_7"]
    assert summary.pins[0].properties["symbolic_name"] == "LED4"
    intr_vals = {i.value for i in summary.interrupts}
    assert "uart2_callback" in intr_vals
    assert "board.icu.common.irq.priority12" in intr_vals
    assert "_disabled" not in intr_vals
    assert "NULL" not in intr_vals
    assert "INTSEL_DISABLED" not in intr_vals
    assert "FSP=1.1.0" in summary.summary_text
    assert "DeviceCommand=R7F702300B" in summary.summary_text
    assert "RTOS: rtos.awsfreertos" in summary.summary_text


def test_parse_real_e2studio_launch_xml_structure(tmp_path: Path):
    debug_dir = tmp_path / "Debug"
    debug_dir.mkdir()
    proj_elf = debug_dir / "real_app.x"
    proj_elf.write_bytes(b"\x7fELF")

    lp = tmp_path / "real_app Debug.launch"
    lp.write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<launchConfiguration type="com.renesas.cdt.launch.dsf.gdbremote.launchConfigurationType">
    <intAttribute key="com.renesas.cdt.core.connectionTimeout" value="120"/>
    <stringAttribute key="com.renesas.cdt.core.ipAddress" value="localhost"/>
    <stringAttribute key="com.renesas.cdt.core.jtagDevice" value="E2 (RH850)"/>
    <stringAttribute key="com.renesas.cdt.core.jtagDeviceId" value="com.renesas.hardwaredebug.rh850.e2.e2rh850"/>
    <listAttribute key="com.renesas.cdt.core.listGDBExe">
        <listEntry value="v850-elf-gdb"/>
    </listAttribute>
    <stringAttribute key="com.renesas.cdt.core.serverParam" value="-g E2 -t R7F702300B -uConnectionTimeout= 30 -umFreq= 20.00 -ulpdType= &quot;4&quot; -w 0 -usupplyVoltage= 0 -uWorkRamAddress= &quot;0xfde07000&quot;"/>
    <booleanAttribute key="com.renesas.cdt.core.startServer" value="true"/>
    <stringAttribute key="com.renesas.cdt.core.targetDevice" value="R7F702300B"/>
    <stringAttribute key="com.renesas.cdt.launch.dsf.SyncMode" value="async"/>
    <listAttribute key="com.renesas.cdt.launch.dsf.coreSettings">
        <listEntry value="PE0|enabled"/>
        <listEntry value="PE1|disabled"/>
        <listEntry value="PE2|disabled"/>
        <listEntry value="PE3|disabled"/>
    </listAttribute>
    <booleanAttribute key="com.renesas.hardwaredebug.e1rh850.e1_pwr" value="true"/>
    <stringAttribute key="com.renesas.hardwaredebug.e1rh850.mainFreq" value="8.00"/>
    <intAttribute key="com.renesas.hardwaredebug.rh850.e2.connection_type" value="15"/>
    <listAttribute key="com.renesas.hardwaredebug.rh850.e2.debug_context">
        <listEntry value="PE0|0,0,Guest (GPID0)|8,0,Host"/>
    </listAttribute>
    <booleanAttribute key="org.eclipse.cdt.debug.gdbjtag.core.useProjBinaryForImage" value="true"/>
    <booleanAttribute key="org.eclipse.cdt.dsf.gdb.NON_STOP" value="true"/>
    <stringAttribute key="org.eclipse.cdt.dsf.gdb.DEBUG_NAME" value="v850-elf-gdb"/>
    <stringAttribute key="org.eclipse.cdt.launch.PROGRAM_NAME" value=""/>
    <stringAttribute key="org.eclipse.cdt.launch.PROJECT_ATTR" value="real_app"/>
</launchConfiguration>
""",
        encoding="utf-8",
    )
    cfg = parse_e2studio_launch_xml(lp, workspace_dir=str(tmp_path))
    assert cfg.e2.emulator == "E2"
    assert cfg.e2.device == "R7F702300B"
    assert cfg.e2.host == "127.0.0.1"
    assert cfg.e2.connection_timeout == 30
    assert cfg.e2.main_clock_mhz == 20.0
    assert cfg.e2.lpd_type == 4
    assert cfg.e2.power_target is False
    assert cfg.e2.supply_voltage == "3.3V"
    assert cfg.e2.work_ram_address == "0xfde07000"
    assert cfg.e2.non_stop is True
    assert cfg.e2.gdb_executable == "v850-elf-gdb"
    assert cfg.elf_path == str(proj_elf.resolve())
    assert [(c.name, c.state, c.core_id) for c in cfg.e2.cores] == [
        ("PE0", "enabled", 256),
        ("PE1", "disabled", 257),
        ("PE2", "disabled", 258),
        ("PE3", "disabled", 259),
    ]


def test_svd_dim_expansion_and_renesas_lookups(tmp_path: Path):
    svd_path = tmp_path / "u2a_mini.svd"
    svd_path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.1">
  <name>R7F7023x</name>
  <peripherals>
    <peripheral>
      <name>R_OSTM0</name>
      <baseAddress>0xFFBF0000</baseAddress>
      <registers>
        <register>
          <name>OSTMnCMP</name>
          <addressOffset>0x0</addressOffset>
          <size>32</size>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>R_PORT</name>
      <baseAddress>0xFFD90000</baseAddress>
      <registers>
        <register>
          <dim>3</dim>
          <dimIncrement>0x40</dimIncrement>
          <dimIndex>0-2</dimIndex>
          <name>P%s</name>
          <addressOffset>0x0</addressOffset>
          <size>16</size>
          <fields>
            <field><name>B0</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>R_CANFD0</name>
      <baseAddress>0xFFD00000</baseAddress>
      <registers>
        <register>
          <dim>2</dim>
          <dimIncrement>0x10</dimIncrement>
          <dimIndex>0-1</dimIndex>
          <name>CFDC%sNCFG</name>
          <addressOffset>0x0</addressOffset>
          <size>32</size>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>R_INTC1</name>
      <baseAddress>0xFFFC0000</baseAddress>
      <registers>
        <register>
          <dim>4</dim>
          <dimIncrement>0x2</dimIncrement>
          <name>EIC[%s]</name>
          <addressOffset>0x0</addressOffset>
          <size>16</size>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
""",
        encoding="utf-8",
    )
    db = RegisterDatabase()
    db.load_file(svd_path)

    # R_ prefix fallback
    assert db.get_register("OSTM0", "OSTMnCMP").address == 0xFFBF0000
    # %s dim expansion
    assert db.get_register("PORT", "P0").address == 0xFFD90000
    assert db.get_register("PORT", "P2").address == 0xFFD90080
    assert db.get_register("CANFD0", "CFDC1NCFG").address == 0xFFD00010
    # [%s] dim expansion + bracket-stripped lookup
    assert db.get_register("INTC1", "EIC[0]").address == 0xFFFC0000
    assert db.get_register("INTC1", "EIC0").address == 0xFFFC0000
    assert db.get_register("INTC1", "EIC3").address == 0xFFFC0006
