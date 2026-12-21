"""Parsers for VS Code launch.json (JSONC), e2 studio .launch XML, and raw e2-server-gdb options."""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..config import CoreConfig, E2ServerConfig, ProjectConfig


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas without touching string contents."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] not in ("\r", "\n"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1

    cleaned = "".join(out)
    # Remove trailing commas before } or ] (outside strings)
    result: list[str] = []
    i = 0
    n = len(cleaned)
    in_str = False
    while i < n:
        ch = cleaned[i]
        if in_str:
            result.append(ch)
            if ch == "\\" and i + 1 < n:
                result.append(cleaned[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j < n and cleaned[j] in ("}", "]"):
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def _expand_vars(value: str, workspace_dir: str | None) -> str:
    """Expand VS Code ${workspaceFolder}, ${cwd}, and ${env:VAR} placeholders."""
    ws = workspace_dir or ""

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in ("workspaceFolder", "workspaceRoot", "cwd"):
            return ws if ws else match.group(0)
        if key.startswith("env:"):
            env_name = key[4:]
            return os.environ.get(env_name, "")
        if key == "workspaceFolderBasename" and ws:
            return Path(ws).name
        return match.group(0)

    return re.sub(r"\$\{([^}]+)\}", repl, value)


def _tokenize_windows_aware(cmd: str) -> list[str]:
    """Tokenize a command line preserving Windows backslashes inside unquoted/quoted paths."""
    tokens: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        while i < n and cmd[i].isspace():
            i += 1
        if i >= n:
            break
        if cmd[i] in ('"', "'"):
            quote = cmd[i]
            i += 1
            start = i
            buf: list[str] = []
            while i < n and cmd[i] != quote:
                if cmd[i] == "\\" and i + 1 < n and cmd[i + 1] == quote:
                    buf.append(quote)
                    i += 2
                else:
                    buf.append(cmd[i])
                    i += 1
            tokens.append("".join(buf))
            if i < n:
                i += 1
            _ = start
        else:
            start = i
            while i < n and not cmd[i].isspace():
                i += 1
            tokens.append(cmd[start:i])
    return tokens


def _parse_bool_flag(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_core_spec(spec: str) -> CoreConfig:
    """Parse -uCore value such as 'PE0|enable|256|main' or 'PE1|enabled|257|61235'."""
    parts = spec.split("|")
    name = parts[0].strip() if len(parts) > 0 and parts[0].strip() else "SINGLE_CORE"
    raw_state = parts[1].strip().lower() if len(parts) > 1 else "enable"
    if raw_state in ("enabled", "enable"):
        state = "enable"
    elif raw_state in ("disabled", "disable"):
        state = "disable"
    elif raw_state in ("freerunning", "free_running", "free running"):
        state = "freerunning"
    else:
        state = "enable"
    core_id = 256
    if len(parts) > 2:
        try:
            core_id = int(parts[2].strip())
        except ValueError:
            core_id = 256
    gdb_target = parts[3].strip() if len(parts) > 3 and parts[3].strip() else "main"
    return CoreConfig(name=name, state=state, core_id=core_id, gdb_target=gdb_target)


def _apply_server_tokens(cfg: E2ServerConfig, tokens: list[str]) -> None:
    """Populate typed E2ServerConfig fields from tokenized server arguments."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Handle "-flag= value" (separate value token) or "-flag=value" or "-flag value"
        key: str
        val: str | None = None
        if "=" in tok and tok.startswith("-"):
            k, v = tok.split("=", 1)
            key = k
            if v != "":
                val = v
            elif i + 1 < n and not tokens[i + 1].startswith("-"):
                val = tokens[i + 1]
                i += 1
            else:
                val = ""
        elif tok in ("-g", "-t", "-p", "-n", "-w", "-c", "-sn"):
            key = tok
            if i + 1 < n:
                val = tokens[i + 1]
                i += 1
        elif tok.startswith("--") and i + 1 < n and tok in ("--gdbVersion",):
            key = tok
            val = tokens[i + 1]
            i += 1
        else:
            key = tok

        klow = key.lower()
        if klow == "-g" and val:
            cfg.emulator = val
        elif klow == "-t" and val:
            cfg.device = val
        elif klow == "-p" and val:
            try:
                cfg.port = int(val)
            except ValueError:
                pass
        elif klow == "-sn" and val is not None:
            cfg.serial_number = val
        elif klow == "-w" and val is not None:
            cfg.power_target = _parse_bool_flag(val)
        elif klow == "-usupplyvoltage" and val is not None:
            cfg.supply_voltage = "5.5V" if val.strip() in ("1", "5.5", "5.5V", "5V") else "3.3V"
        elif klow == "-uconnectiontimeout" and val is not None:
            try:
                cfg.connection_timeout = int(float(val))
            except ValueError:
                pass
        elif klow == "-umfreq" and val is not None:
            try:
                cfg.main_clock_mhz = float(val)
            except ValueError:
                pass
        elif klow == "-ulpdtype" and val is not None:
            try:
                cfg.lpd_type = int(val)
            except ValueError:
                pass
        elif klow == "-ulpdfreq" and val is not None:
            cfg.lpd_freq_khz = int(val) if val.isdigit() else val
        elif klow == "-ulpdbaud" and val is not None:
            cfg.lpd_baud_kbps = int(val) if val.isdigit() else val
        elif klow == "-ujtagclockfreq" and val is not None:
            cfg.jtag_freq_khz = int(val) if val.isdigit() else val
        elif klow == "-setoptjtaglpd" and val is not None:
            cfg.set_opt_jtag_lpd = _parse_bool_flag(val)
        elif klow == "-setoptjtagjtag" and val is not None:
            cfg.set_opt_jtag_jtag = _parse_bool_flag(val)
        elif klow == "-uhotplug" and val is not None:
            cfg.hot_plug = _parse_bool_flag(val)
        elif klow == "-releasereset" and val is not None:
            cfg.release_reset = _parse_bool_flag(val)
        elif klow == "-uinitialstop" and val is not None:
            cfg.initial_stop = _parse_bool_flag(val)
        elif klow == "-usecurityid" and val is not None:
            cfg.security_id = val
        elif klow == "-uocdid" and val is not None:
            cfg.ocd_id = val
        elif klow == "-ucodeflashid" and val is not None:
            cfg.code_flash_id = val
        elif klow == "-udataflashid" and val is not None:
            cfg.data_flash_id = val
        elif klow == "-uneedauthentication" and val is not None:
            cfg.need_authentication = _parse_bool_flag(val)
        elif klow == "-uauthenticationdll" and val is not None:
            cfg.authentication_dll = val
        elif klow == "-uswopbtrv" and val is not None:
            cfg.sw_opbt_rv.append(val)
        elif klow == "-uswopbt" and val is not None:
            cfg.sw_opbt.append(val)
        elif klow == "-uswopbticum" and val is not None:
            cfg.sw_opbt_icum.append(val)
        elif klow == "-uresetonreload" and val is not None:
            cfg.reset_on_reload = _parse_bool_flag(val)
        elif klow == "-ustopperiemu" and val is not None:
            cfg.stop_peri_emu = _parse_bool_flag(val)
        elif klow == "-umaskreset" and val is not None:
            cfg.mask_reset = _parse_bool_flag(val)
        elif klow == "-umaskhldrq" and val is not None:
            cfg.mask_hldrq = _parse_bool_flag(val)
        elif klow == "-umaskstop" and val is not None:
            cfg.mask_stop = _parse_bool_flag(val)
        elif klow == "-umaskwait" and val is not None:
            cfg.mask_wait = _parse_bool_flag(val)
        elif klow == "-umapmode" and val is not None:
            try:
                cfg.map_mode = int(val)
            except ValueError:
                pass
        elif klow == "-uverifyonwritingmemory" and val is not None:
            cfg.verify_on_write = _parse_bool_flag(val)
        elif klow == "-uworkramaddress" and val is not None:
            cfg.work_ram_address = val
        elif klow == "-udebugcodesram" and val is not None:
            cfg.debug_code_sram = _parse_bool_flag(val)
        elif klow == "-uinitialiseram" and val is not None:
            cfg.initialise_ram = _parse_bool_flag(val)
        elif klow == "-uptimerclock" and val is not None and val != "":
            try:
                cfg.ptimer_clock_mhz = float(val)
            except ValueError:
                pass
        elif klow == "-uforcereset" and val is not None:
            cfg.force_reset = _parse_bool_flag(val)
        elif klow == "-ucore" and val is not None:
            cfg.cores.append(_parse_core_spec(val))
        elif klow == "-usyncmode" and val is not None:
            cfg.sync_mode = "sync" if val.strip().lower() == "sync" else "async"
        elif klow == "-ufirstgdb" and val is not None:
            cfg.first_gdb = val
        elif klow == "-utracecore" and val is not None:
            cfg.trace_core = val
        elif klow == "-utraceenable" and val is not None:
            cfg.trace_enable = [c.strip() for c in val.split("|") if c.strip()]
        elif klow == "-utraceclock" and val is not None:
            parts = [p.strip() for p in val.split("|") if p.strip()]
            for j in range(0, len(parts) - 1, 2):
                try:
                    cfg.trace_clock[parts[j]] = float(parts[j + 1])
                except ValueError:
                    pass
        elif klow == "-uusesynctrace" and val is not None:
            cfg.use_sync_trace = _parse_bool_flag(val)
        elif klow == "-usynctracestandard" and val is not None:
            try:
                cfg.sync_trace_standard = int(val)
            except ValueError:
                pass
        elif klow == "-uuseeramtrace" and val is not None:
            cfg.use_eram_trace = _parse_bool_flag(val)
        elif klow == "-ueramaddress" and val is not None:
            cfg.eram_address = val
        elif klow == "--gdbversion" and val is not None:
            cfg.gdb_version = val
        elif klow == "--english":
            cfg.english = True
        elif tok not in ("-l",):
            cfg.extra_server_args.append(tok if val is None else f"{key}={val}" if "=" in tok else tok)
        i += 1


def parse_raw_server_options(raw_cmd: str) -> E2ServerConfig:
    """Parse an e2 studio / VS Code '[Raw options]' e2-server-gdb command line."""
    line = raw_cmd.strip()
    # Strip leading "[Raw options] :" or "Raw options :" prefixes
    line = re.sub(r"^\[?\s*raw\s+options\s*\]?\s*:?\s*", "", line, flags=re.IGNORECASE)
    tokens = _tokenize_windows_aware(line)
    cfg = E2ServerConfig()

    if tokens and "e2-server-gdb" in tokens[0].lower():
        cfg.server_executable = tokens[0]
        arg_tokens = tokens[1:]
    else:
        arg_tokens = tokens

    # Preserve verbatim args as well (normalized pairs stay intact)
    cfg.raw_server_args = list(arg_tokens)
    _apply_server_tokens(cfg, arg_tokens)
    return cfg


def _flatten_server_params(params: dict[str, Any] | list[Any]) -> list[str]:
    tokens: list[str] = []
    if isinstance(params, dict):
        for k, v in params.items():
            key = str(k).strip()
            if isinstance(v, list):
                for item in v:
                    tokens.append(key)
                    tokens.append(str(item))
            elif v is None or v == "":
                tokens.append(key)
            else:
                tokens.append(key)
                tokens.append(str(v))
    elif isinstance(params, list):
        tokens = [str(item) for item in params]
    return tokens


def parse_vscode_launch_json(
    path: str | Path,
    config_name: str | None = None,
    workspace_dir: str | None = None,
) -> list[ProjectConfig]:
    """Parse VS Code .vscode/launch.json (JSONC) and return Renesas RH850 ProjectConfigs."""
    lp = Path(path).expanduser().resolve()
    raw_text = lp.read_text(encoding="utf-8-sig")
    data = json.loads(_strip_jsonc(raw_text))

    ws = workspace_dir
    if ws is None:
        ws = str(lp.parent.parent if lp.parent.name.lower() == ".vscode" else lp.parent)

    configs_raw = data.get("configurations", [])
    results: list[ProjectConfig] = []

    for entry in configs_raw:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "vscode-config"))
        if config_name and name != config_name:
            continue

        cfg_type = str(entry.get("type", "")).lower()
        target = entry.get("target") or {}
        family = str(target.get("deviceFamily", "")).upper()

        if cfg_type and cfg_type != "renesas-hardware" and family != "RH850":
            continue
        if family and family != "RH850" and cfg_type == "renesas-hardware":
            continue

        e2 = E2ServerConfig(
            emulator=str(target.get("debuggerType", "E2")),
            device=str(target.get("device", "")),
        )
        server_params = target.get("serverParameters")
        if server_params:
            tokens = _flatten_server_params(server_params)
            tokens = [_expand_vars(t, ws) for t in tokens]
            _apply_server_tokens(e2, tokens)

        # Optional explicit multi-core list in target.cores
        if isinstance(target.get("cores"), list) and not e2.cores:
            for c_entry in target["cores"]:
                if isinstance(c_entry, dict):
                    c_elf = c_entry.get("program") or c_entry.get("elf")
                    e2.cores.append(
                        CoreConfig(
                            name=str(c_entry.get("name", "PE0")),
                            state=str(c_entry.get("state", "enable")),
                            core_id=int(c_entry.get("coreId", 256)),
                            gdb_target=str(c_entry.get("gdbPort", c_entry.get("gdbTarget", "main"))),
                            elf_path=_expand_vars(str(c_elf), ws) if c_elf else None,
                        )
                    )

        gdb_args = entry.get("gdbArguments")
        if isinstance(gdb_args, list):
            e2.extra_gdb_args = [_expand_vars(str(a), ws) for a in gdb_args]

        program = entry.get("program")
        elf_path = _expand_vars(str(program), ws) if program else None

        if entry.get("gdbPath"):
            e2.gdb_executable = _expand_vars(str(entry["gdbPath"]), ws)

        # Remote attach fields if present
        if entry.get("request") == "attach" or entry.get("debugServer"):
            if entry.get("host"):
                e2.host = str(entry["host"])
            if entry.get("port"):
                try:
                    e2.port = int(entry["port"])
                except ValueError:
                    pass
            if entry.get("request") == "attach":
                e2.attach_existing_server = True

        results.append(
            ProjectConfig(
                name=name,
                project_dir=ws,
                elf_path=elf_path,
                e2=e2,
            )
        )

    return results


def parse_e2studio_launch_xml(
    path: str | Path,
    workspace_dir: str | None = None,
) -> ProjectConfig:
    """Parse an Eclipse CDT / Renesas e2 studio .launch XML file."""
    lp = Path(path).expanduser().resolve()
    tree = ET.parse(lp)
    root = tree.getroot()

    str_attrs: dict[str, str] = {}
    bool_attrs: dict[str, bool] = {}
    int_attrs: dict[str, int] = {}
    list_attrs: dict[str, list[str]] = {}

    for elem in root:
        key = elem.attrib.get("key", "")
        if not key:
            continue
        if elem.tag == "stringAttribute":
            str_attrs[key] = elem.attrib.get("value", "")
        elif elem.tag == "booleanAttribute":
            bool_attrs[key] = elem.attrib.get("value", "false").lower() == "true"
        elif elem.tag == "intAttribute":
            try:
                int_attrs[key] = int(elem.attrib.get("value", "0"))
            except ValueError:
                pass
        elif elem.tag == "listAttribute":
            vals = [le.attrib.get("value", "") for le in elem.findall("listEntry")]
            list_attrs[key] = vals

    ws = workspace_dir or str(lp.parent)

    def _find_str(*patterns: str) -> str | None:
        for pat in patterns:
            if pat in str_attrs and str_attrs[pat]:
                return str_attrs[pat]
        for pat in patterns:
            pl = pat.lower()
            for k, v in str_attrs.items():
                if pl in k.lower() and v:
                    return v
        return None

    def _find_bool(*patterns: str) -> bool | None:
        for pat in patterns:
            if pat in bool_attrs:
                return bool_attrs[pat]
        for pat in patterns:
            pl = pat.lower()
            for k, v in bool_attrs.items():
                if pl in k.lower():
                    return v
        return None

    e2 = E2ServerConfig()

    device = _find_str(
        "com.renesas.cdt.core.targetDevice",
        "com.renesas.hardwaredebug.rh850.device",
        "targetDevice",
    )
    if device:
        e2.device = device

    hw = _find_str(
        "com.renesas.hardwaredebug.rh850.debugger",
        "com.renesas.cdt.debug.hardware",
        "hardwaredebug.e2",
        "debuggerType",
    )
    if hw:
        hw_up = hw.upper()
        if "E2LITE" in hw_up or "E2 LITE" in hw_up:
            e2.emulator = "E2LITE"
        elif "IE850A" in hw_up:
            e2.emulator = "IE850A"
        elif "E1" in hw_up:
            e2.emulator = "E1"
        elif "E2" in hw_up:
            e2.emulator = "E2"

    m_freq = _find_str("mainClockFreq", "mFreq", "clock.main")
    if m_freq:
        try:
            e2.main_clock_mhz = float(m_freq)
        except ValueError:
            pass

    lpd_type_str = _find_str("lpdType", "communication.type", "connectionType")
    if lpd_type_str:
        lt_low = lpd_type_str.lower()
        if "jtag" in lt_low or lt_low == "15":
            e2.lpd_type = 15
        elif "1pin" in lt_low or "1-pin" in lt_low or lt_low == "0":
            e2.lpd_type = 0
        elif "4pin" in lt_low or "4-pin" in lt_low or lt_low == "4":
            e2.lpd_type = 4

    power = _find_bool("powerTarget", "supplyPower", "power.enable")
    if power is not None:
        e2.power_target = power

    voltage = _find_str("supplyVoltage", "power.voltage")
    if voltage and "5" in voltage:
        e2.supply_voltage = "5.5V"

    sec_id = _find_str("securityID", "securityId", "ocdID", "idCode")
    if sec_id:
        e2.security_id = sec_id

    sn = _find_str("serialNumber", "emulatorSerial")
    if sn:
        e2.serial_number = sn

    reset_reload = _find_bool("resetOnReload", "resetAfterDownload")
    if reset_reload is not None:
        e2.reset_on_reload = reset_reload

    stop_peri = _find_bool("stopPeriEmu", "stopPeripheral")
    if stop_peri is not None:
        e2.stop_peri_emu = stop_peri

    # Multi-core attributes if present
    core_list = list_attrs.get("com.renesas.hardwaredebug.rh850.cores", [])
    if not core_list:
        for k, vals in list_attrs.items():
            if "core" in k.lower() and any("|" in v for v in vals):
                core_list = vals
                break
    for spec in core_list:
        if "|" in spec:
            e2.cores.append(_parse_core_spec(spec))

    # Additional GDB server args
    extra_args = _find_str("gdbServerArgs", "additionalGdbServerArgs", "serverArgs")
    if extra_args:
        tokens = _tokenize_windows_aware(extra_args)
        _apply_server_tokens(e2, tokens)

    # Program path
    program = str_attrs.get("org.eclipse.cdt.launch.PROGRAM_NAME", "")
    elf_path: str | None = None
    if program:
        p = Path(program)
        if not p.is_absolute():
            elf_path = str((Path(ws) / program).resolve())
        else:
            elf_path = str(p)

    # GDB client executable
    gdb_cmd = _find_str("org.eclipse.cdt.dsf.gdb.DEBUG_NAME", "gdb.path")
    if gdb_cmd:
        e2.gdb_executable = gdb_cmd

    return ProjectConfig(
        name=lp.stem,
        project_dir=ws,
        elf_path=elf_path,
        e2=e2,
    )
