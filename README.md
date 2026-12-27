# rh850-e2-mcp

Vollständiger **Model Context Protocol (MCP)** Server zum Debuggen von **Renesas RH850 FSP**-Projekten mit dem **Renesas E2 Emulator** (`e2-server-gdb` + RH850 GDB/MI).  
Entwickelt für **Windows 10/11** (lokaler E2 per USB, **CC-RH** Compiler, **Multi-Core** U2A/U2B/U2C/F1H/E2x) — vollständig portabel und unter Linux testbar.

> **MCP SDK v2 (`mcp>=2.0.0`)**: Kompatibel mit MCP-2025-Clients (Session/stdio/HTTP) sowie der neuen 2026-07-28-Revision.

---

## Funktionsumfang

| Kategorie | Tools |
| --- | --- |
| **1. Umgebung & Projekt** | `doctor_environment`, `discover_project_configs`, `import_launch_config` (VS Code `launch.json`/JSONC, e² studio `.launch` XML, `[Raw options]`), `inspect_fsp_project` (`configuration.xml`: Clocks, Pins, Stacks, Interrupts), `inspect_binary` (ELF/`.x`/`.abs` & CC-RH `.map`), `save_or_get_config` |
| **2. Session & E2 Lifecycle** | `connect_target`, `disconnect_target`, `smoke_test_target`, `session_status`, `get_server_logs`, `flash_program`, `reset_target`, `list_cores_and_threads`, `select_core` |
| **3. Execution Control** | `resume`, `halt`, `wait_for_stop`, `step_into`, `step_over`, `step_out`, `run_until`, `jump_to`, `run_to_function` |
| **4. Breakpoints & Watchpoints** | `set_breakpoint` (HW-Breakpoint Standard für Flash), `set_watchpoint`, `list_breakpoints`, `delete_breakpoint`, `toggle_breakpoint`, `set_breakpoint_condition` |
| **5. Inspektion & Disassembly** | `get_backtrace`, `select_frame`, `get_locals`, `evaluate_expression`, `set_variable`, `get_source_context`, `disassemble`, `resolve_symbol` |
| **6. Register & RH850 Faults** | `read_registers`, `write_register`, `read_rh850_system_registers` (`basic`, `config`, `interrupt_error`, `mpu`, `hypervisor`, `pmu`), `analyze_rh850_fault` (PSW, EIIC/FEIC, EIPC/FEPC, MEA, MEI, MPM + Root-Cause & Next Steps), `get_debug_snapshot` |
| **7. Speicher** | `read_memory`, `write_memory` (exakte 1/2/4-Byte Busbreite!), `fill_memory`, `search_memory`, `dump_memory_to_file`, `load_binary_to_memory` |
| **8. Peripherie / SFR / SVD** | `load_register_definitions` (CMSIS-SVD, Renesas `.sfrx`/IOReg XML, JSON), `list_peripherals`, `describe_peripheral_register`, `read_peripheral_register`, `write_peripheral_register` (Bitfield-RMW mit Enum-Namen & Read-Back) |
| **9. Live-Watch, Trace & Raw** | `live_watch_add`, `live_watch_remove`, `live_watch_read`, `live_watch_sample`, `live_watch_wait_until`, `performance_timer`, `trace_control`, `gdb_raw_command` |
| **10. Build & Stack** | `build_project` (CMake/Ninja, `e2studioc` Headless, `make`, custom + CC-RH/OptLinker-Diagnosen), `convert_ccrh_binary` (`.abs` → `.x`), `build_and_flash`, `check_stack_usage` |
| **11. UART Serial Monitor** | `serial_list_ports`, `serial_open`, `serial_close`, `serial_read` (mit `since_seq`-Cursor), `serial_write` (Text/Hex), `serial_wait_for` (async Regex/Substring) |

Dazu **4 MCP Resources** (`rh850://session/status`, `rh850://server/logs`, `rh850://rh850/system-registers`, `rh850://peripherals/summary`) und **3 MCP Prompts** (`debug_crash_triage`, `build_flash_verify`, `multicore_bringup_check`).

---

## Voraussetzungen (Windows 10/11)

- **Python 3.10+** (empfohlen: 3.12)
- **Renesas e² studio** oder **Renesas VS Code Extensions (RH850 Debug Tools)** inkl. `e2-server-gdb.exe`, RH850 GDB (`v850-elf-gdb.exe` / `rh850-elf-gdb.exe`) und E2 USB-Treiber
- **CC-RH Compiler** (`ccrh.exe`, `rlink.exe`) und `renesas_cc_converter.exe` (für automatische `.abs` → `.x` Konvertierung)
- **Wichtig**: e² studio darf beim Verbinden **nicht gleichzeitig** denselben E2 Emulator belegen (es sei denn, du nutzt `attach_existing_server=true`).

---

## Installation

```powershell
# Mit uv (empfohlen)
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"

# Oder klassisch mit pip
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

Umgebung prüfen (`--doctor`):

```powershell
.venv\Scripts\rh850-e2-mcp.exe --doctor --project-dir "C:\Projects\MyRH850App"
```

Optionale Umgebungsvariablen (falls Tools nicht im Standardpfad liegen):

```powershell
setx RH850_E2_SERVER_GDB "C:\Renesas\e2_studio\DebugComp\RH850\e2-server-gdb.exe"
setx RH850_GDB "C:\Renesas\e2_studio\DebugComp\RH850\v850-elf-gdb.exe"
setx RENESAS_CCRH_TOOLCHAIN_PATH "C:\Renesas\CC-RH\V2.08.00\bin"
setx RENESAS_UTILITIES_TOOLS_FOLDER "C:\Users\<USER>\.eclipse\com.renesas.platform_...\Utilities\ccrh"
setx RH850_E2_STUDIO_PATH "C:\Renesas\e2_studio"
```

---

## Konfiguration in MCP-Clients

### Claude Desktop / Cursor / Windsurf (`mcpServers` JSON)

```json
{
  "mcpServers": {
    "rh850-e2-debug": {
      "command": "C:\\path\\to\\E2-GDB-Debug-RH850\\.venv\\Scripts\\rh850-e2-mcp.exe",
      "args": [
        "--config",
        "C:\\Projects\\MyRH850App\\rh850_debug.json"
      ]
    }
  }
}
```

### VS Code (`.vscode/mcp.json`)

```json
{
  "servers": {
    "rh850-e2-debug": {
      "type": "stdio",
      "command": "${workspaceFolder}\\.venv\\Scripts\\rh850-e2-mcp.exe",
      "args": ["--config", "C:\\Projects\\MyRH850App\\rh850_debug.json"]
    }
  }
}
```

### HTTP-Modus (`streamable-http`)

```powershell
.venv\Scripts\rh850-e2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8765
```

Eine fertige Beispielkonfiguration findest du in [`config.example.json`](config.example.json).

---

## Multi-Core & Live-Watch

Der Server unterstützt beide Multi-Core-Varianten von `e2-server-gdb`:

1. **Single-Port (Shared GDB, Standard in neueren e² studio/VS Code Setups)**:  
   Alle Cores teilen sich einen TCP-Port (`"gdb_target": "main"`). `DebugSessionManager` bildet `PE0`, `PE1`, … auf GDB-Threads ab und sendet vor core-spezifischen Kommandos automatisch `-thread-select <id>`.
2. **Multi-Port (Dedizierter GDB-Prozess pro Core)**:  
   Gib je Core einen eigenen Port an (`"gdb_target": "61235"`, `"elf_path": "..."`), ideal für Multi-Project-Setups mit getrennten `.x`-Dateien.

**Live-Watch** liest globale Variablen und Adressen per `-data-read-memory-bytes` **ohne Anhalten der CPU** (`non-stop` + `mi-async`). Sollte ein Target/Stub keinen Read im laufenden Betrieb erlauben, kann optional `allow_brief_halt=true` übergeben werden.

---

## Typische Renesas-E2-Fehler & Lösung

| Problem / Fehler | Ursache & Lösung |
| --- | --- |
| `error code 0x80080008` / `Failed in connecting` | Spannungsversorgung prüfen (`-w 1 -usupplyVoltage= 0\|1`), LPD 4-pin vs. 1-pin vs. JTAG (`-ulpdType= 4\|0\|15`), Haupttakt `-umFreq=` und Security/OCD ID (`-usecurityID=`, `-uocdID=`). |
| `Can not communicate with Emulator` | E2 Emulator nicht verbunden, USB-Treiber fehlt oder e² studio hält noch eine aktive Session offen. |
| `[Raw options]` aus e² studio übernehmen | Einfach die gesamte Zeile aus der e² studio Console an `import_launch_config(source="...", source_type="raw")` übergeben — Backslashes und `-uKey= Value` werden exakt geparst. |
| GDB lädt CC-RH `.abs` nicht | `renesas_cc_converter.exe` erzeugt die GDB-kompatible `.x`-Datei (`convert_ccrh_binary` oder automatisch bei `build_project` / `connect_target`). |
| Flash-Breakpoint schlägt fehl | Auf internem Flash immer Hardware-Breakpoints verwenden (`hardware=true`, Standard). |
| Peripherie-Write zeigt keine Wirkung | Exakte Busbreite prüfen (`word_size=1\|2\|4` bzw. über `write_peripheral_register`, das `size_bits` aus SVD/SFRX nutzt). |

---

## Hardware-Smoke-Test (z. B. RH850/U2A Starter Kit)

Zum schnellen Prüfen der realen Verbindung zwischen Windows-PC, **E2 Emulator** und **RH850/U2A Starter Kit** (`Y-ASK-RH850U2A`, 20 MHz Quarz, 4-Pin LPD, externe Stromversorgung `-w 0`) gibt es den integrierten `--smoke-test`-Modus sowie das MCP-Tool `smoke_test_target`:

```powershell
# U2A16 Single-Core (PE0)
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --preset u2a16-single

# U2A16 Multi-Core (PE0-PE3)
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --preset u2a16

# U2A8 (4 Cores) oder U2A6 (2 Cores)
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --preset u2a8
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --preset u2a6

# Mit originaler [Raw options]-Zeile aus e² studio
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --raw-options "[Raw options] : -g E2 ..."

# Oder direkt aus einer e² studio .launch / VS Code launch.json Datei (+ optionalem Flash)
.venv\Scripts\rh850-e2-mcp.exe --smoke-test --launch-file "C:\Projects\MyRH850App\MyApp HardwareDebug.launch" --elf "C:\Projects\MyRH850App\HardwareDebug\MyApp.x" --flash --verify
```

Für maschinenlesbare Ausgaben kann `--json` angehängt werden (Exit-Code `0` bei Erfolg, `1` bei Fehler inkl. Logs und konkreten Fehlerhinweisen).

---

## Tests ausführen

```bash
.venv/bin/pytest -v
.venv/bin/ruff check src tests
```

Die Testsuite enthält reale Tests mit `/usr/bin/gdb --interpreter=mi2`, einem simulierten Multi-Core-RH850-GDB-Server (inkl. MDP/RIE/EIINT-Faults, Live-Watch, Peripherie-SFRs, PTimer & Trace), CC-RH-Build/Converter-Mocks, seriellem Monitor-Test sowie einem End-to-End-Test über den offiziellen MCP SDK v2 `Client`.

---

## Lizenz

MIT
