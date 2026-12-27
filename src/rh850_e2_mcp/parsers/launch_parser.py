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


def _parse_core_spec(spec: str, default_core_id: int = 256) -> CoreConfig:
    """Parse -uCore / coreSettings value such as 'PE0|enabled|256|main' or 'PE1|disabled'."""
    parts = spec.split("|")
    name = parts[0].strip() if len(parts) > 0 and parts[0].strip() else "SINGLE_CORE"
    raw_state = parts[1].strip().lower() if len(parts) > 1 else "enabled"
    if raw_state in ("enabled", "enable"):
        state = "enabled"
    elif raw_state in ("disabled", "disable"):
        state = "disabled"
    elif raw_state in ("freerunning", "free_running", "free running"):
        state = "freerunning"
    else:
        state = "enabled"
    core_id = default_core_id
    if len(parts) > 2 and parts[2].strip():
        try:
            core_id = int(parts[2].strip())
        except ValueError:
            core_id = default_core_id
    else:
        m_idx = re.search(r"(\d+)$", name)
        if m_idx:
            core_id = 256 + int(m_idx.group(1))
    gdb_target = parts[3].strip() if len(parts) > 3 and parts[3].strip() else "main"
    return CoreConfig(name=name, state=state, core_id=core_id, gdb_target=gdb_target)


def _apply_server_tokens(
    cfg: E2ServerConfig,
    tokens: list[str],
    *,
    collect_extra: bool = True,
) -> None:
    """Populate typed E2ServerConfig fields from tokenized server arguments."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Handle "-flag= value" (separate value token) or "-flag=value" or "-flag value"
        key: str
        val: str | None = None
        consumed_next = False
        if "=" in tok and tok.startswith("-"):
            k, v = tok.split("=", 1)
            key = k
            if v != "":
                val = v
            elif i + 1 < n and not tokens[i + 1].startswith("-"):
                val = tokens[i + 1]
                consumed_next = True
                i += 1
            else:
                val = ""
        elif tok in ("-g", "-t", "-p", "-n", "-w", "-c", "-sn"):
            key = tok
            if i + 1 < n:
                val = tokens[i + 1]
                consumed_next = True
                i += 1
        elif tok.startswith("--") and i + 1 < n and tok in ("--gdbVersion",):
            key = tok
            val = tokens[i + 1]
            consumed_next = True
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
        elif klow == "-n" and val is not None:
            cfg.endian = "big" if val.strip() == "1" else "little"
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
        elif klow == "-l":
            cfg.listen_flag = True
        elif collect_extra:
            if consumed_next and val is not None:
                cfg.extra_server_args.extend([tok, val])
            elif val is not None and "=" in tok:
                cfg.extra_server_args.append(f"{key}={val}")
            else:
                cfg.extra_server_args.append(tok)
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

    # Preserve verbatim args as well (normalized pairs stay intact without duplicating into extra_server_args)
    cfg.raw_server_args = list(arg_tokens)
    _apply_server_tokens(cfg, arg_tokens, collect_extra=False)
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
            elif isinstance(v, bool):
                if key.endswith("=") or key == "-w":
                    tokens.append(key)
                    tokens.append("1" if v else "0")
                elif v:
                    tokens.append(key)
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
                    raw_cstate = str(c_entry.get("state", "enabled")).lower()
                    if raw_cstate in ("enable", "enabled"):
                        c_state = "enabled"
                    elif raw_cstate in ("disable", "disabled"):
                        c_state = "disabled"
                    else:
                        c_state = "freerunning"
                    e2.cores.append(
                        CoreConfig(
                            name=str(c_entry.get("name", "PE0")),
                            state=c_state,
                            core_id=int(c_entry.get("coreId", 256)),
                            gdb_target=str(c_entry.get("gdbPort", c_entry.get("gdbTarget", "main"))),
                            elf_path=_expand_vars(str(c_elf), ws) if c_elf else None,
                        )
                    )

        disabled_cores = target.get("disabledCores")
        if isinstance(disabled_cores, list) and disabled_cores:
            disabled_low = {str(dc).strip().lower() for dc in disabled_cores}
            for c in e2.cores:
                if c.name.lower() in disabled_low:
                    c.state = "disabled"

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

    def _find_str(*patterns: str, skip_e1: bool = False) -> str | None:
        for pat in patterns:
            if pat in str_attrs and str_attrs[pat]:
                return str_attrs[pat]
        for pat in patterns:
            pl = pat.lower()
            for k, v in str_attrs.items():
                if skip_e1 and "e1rh850." in k.lower():
                    continue
                if pl in k.lower() and v:
                    return v
        return None

    def _find_bool(*patterns: str, skip_e1: bool = False) -> bool | None:
        for pat in patterns:
            if pat in bool_attrs:
                return bool_attrs[pat]
        for pat in patterns:
            pl = pat.lower()
            for k, v in bool_attrs.items():
                if skip_e1 and "e1rh850." in k.lower():
                    continue
                if pl in k.lower():
                    return v
        return None

    def _find_int(*patterns: str, skip_e1: bool = False) -> int | None:
        for pat in patterns:
            if pat in int_attrs:
                return int_attrs[pat]
        for pat in patterns:
            pl = pat.lower()
            for k, v in int_attrs.items():
                if skip_e1 and "e1rh850." in k.lower():
                    continue
                if pl in k.lower():
                    return v
        return None

    e2 = E2ServerConfig()

    # 1. Parse serverParam / additionalServerArgs / legacy serverArgs FIRST so explicit CLI args win
    server_flags: set[str] = set()
    for arg_key in (
        "com.renesas.cdt.core.serverParam",
        "com.renesas.cdt.core.additionalServerArgs",
    ):
        raw_val = str_attrs.get(arg_key, "")
        if raw_val.strip():
            tokens = _tokenize_windows_aware(raw_val)
            server_flags.update(t.split("=", 1)[0].lower() for t in tokens if t.startswith("-"))
            _apply_server_tokens(e2, tokens, collect_extra=True)

    legacy_extra = _find_str("gdbServerArgs", "additionalGdbServerArgs", "serverArgs")
    if legacy_extra and legacy_extra != str_attrs.get("com.renesas.cdt.core.additionalServerArgs"):
        tokens = _tokenize_windows_aware(legacy_extra)
        server_flags.update(t.split("=", 1)[0].lower() for t in tokens if t.startswith("-"))
        _apply_server_tokens(e2, tokens, collect_extra=True)

    # 2. Identify emulator (check E2LITE, IE850A, E2 before E1)
    hw_candidates = [
        str_attrs.get("com.renesas.cdt.core.jtagDeviceId", ""),
        str_attrs.get("com.renesas.cdt.core.jtagDevice", ""),
        _find_str(
            "com.renesas.hardwaredebug.rh850.debugger",
            "com.renesas.cdt.debug.hardware",
            "hardwaredebug.e2",
            "debuggerType",
        )
        or "",
    ]
    if "-g" not in server_flags:
        for hw in hw_candidates:
            if not hw:
                continue
            hw_up = hw.upper()
            if "E2LITE" in hw_up or "E2 LITE" in hw_up:
                e2.emulator = "E2LITE"
                break
            if "IE850A" in hw_up:
                e2.emulator = "IE850A"
                break
            if "E2" in hw_up:
                e2.emulator = "E2"
                break
            if "E1" in hw_up:
                e2.emulator = "E1"
                break

    skip_e1 = e2.emulator != "E1"
    prefix = (
        "com.renesas.hardwaredebug.e1rh850."
        if e2.emulator == "E1"
        else "com.renesas.hardwaredebug.rh850.e2."
    )

    # 3. Fill structured fields not already supplied by serverParam
    device = str_attrs.get("com.renesas.cdt.core.targetDevice") or _find_str(
        "com.renesas.hardwaredebug.rh850.device",
        "targetDevice",
        skip_e1=skip_e1,
    )
    if device and ("-t" not in server_flags or not e2.device):
        e2.device = device

    ip_addr = str_attrs.get("com.renesas.cdt.core.ipAddress", "").strip()
    if ip_addr:
        e2.host = "127.0.0.1" if ip_addr.lower() == "localhost" else ip_addr

    if bool_attrs.get("com.renesas.cdt.core.startServer") is False:
        e2.attach_existing_server = True
        if "-p" not in server_flags and "com.renesas.cdt.core.portNumber" in int_attrs:
            e2.port = int_attrs["com.renesas.cdt.core.portNumber"]

    if (
        "-uconnectiontimeout" not in server_flags
        and "com.renesas.cdt.core.connectionTimeout" in int_attrs
    ):
        e2.connection_timeout = int_attrs["com.renesas.cdt.core.connectionTimeout"]

    if "org.eclipse.cdt.dsf.gdb.NON_STOP" in bool_attrs:
        e2.non_stop = bool_attrs["org.eclipse.cdt.dsf.gdb.NON_STOP"]

    if "-usyncmode" not in server_flags:
        sync_mode = str_attrs.get("com.renesas.cdt.launch.dsf.SyncMode", "").strip().lower()
        if sync_mode in ("sync", "async"):
            e2.sync_mode = sync_mode

    if e2.main_clock_mhz is None:
        m_freq = str_attrs.get(f"{prefix}mainFreq") or _find_str(
            "mainClockFreq",
            "mFreq",
            "clock.main",
            skip_e1=skip_e1,
        )
        if m_freq:
            try:
                e2.main_clock_mhz = float(m_freq)
            except ValueError:
                pass

    if "-ulpdtype" not in server_flags:
        conn_type = _find_int(f"{prefix}connection_type", skip_e1=skip_e1)
        if conn_type is not None:
            e2.lpd_type = conn_type
        else:
            lpd_type_str = _find_str(
                "lpdType",
                "communication.type",
                "connectionType",
                skip_e1=skip_e1,
            )
            if lpd_type_str:
                lt_low = lpd_type_str.lower()
                if "jtag" in lt_low or lt_low == "15":
                    e2.lpd_type = 15
                elif "1pin" in lt_low or "1-pin" in lt_low or lt_low == "0":
                    e2.lpd_type = 0
                elif "4pin" in lt_low or "4-pin" in lt_low or lt_low == "4":
                    e2.lpd_type = 4

    if "-w" not in server_flags:
        pwr_keys = [f"{prefix}e2_pwr", "com.renesas.hardwaredebug.e2rh850.e2_pwr"]
        if e2.emulator == "E1":
            pwr_keys.append(f"{prefix}e1_pwr")
        pwr_keys.extend(["powerTarget", "supplyPower", "power.enable"])
        power = _find_bool(*pwr_keys, skip_e1=skip_e1)
        if power is not None:
            e2.power_target = power

    if "-usupplyvoltage" not in server_flags:
        voltage = _find_str(
            f"{prefix}supply_voltage",
            "com.renesas.hardwaredebug.e2rh850.supply_voltage",
            "supplyVoltage",
            "power.voltage",
            skip_e1=skip_e1,
        )
        if voltage and (voltage.strip() == "1" or "5" in voltage):
            e2.supply_voltage = "5.5V"
        elif voltage and voltage.strip() in ("0", "3.3", "3.3V"):
            e2.supply_voltage = "3.3V"

    if e2.security_id is None:
        sec_id = _find_str(
            f"{prefix}security_id",
            "securityID",
            "securityId",
            "idCode",
            skip_e1=skip_e1,
        )
        if sec_id:
            e2.security_id = sec_id

    if e2.ocd_id is None:
        ocd_id = _find_str(f"{prefix}ocd_id", "ocdID", skip_e1=skip_e1)
        if ocd_id:
            e2.ocd_id = ocd_id

    if e2.serial_number is None:
        sn = _find_str(
            f"{prefix}serial_number",
            "serialNumber",
            "emulatorSerial",
            skip_e1=skip_e1,
        )
        if sn:
            e2.serial_number = sn

    if e2.work_ram_address is None:
        work_ram = str_attrs.get(f"{prefix}work_ram_start")
        if work_ram:
            e2.work_ram_address = work_ram

    if e2.map_mode is None and f"{prefix}map_mode" in int_attrs:
        e2.map_mode = int_attrs[f"{prefix}map_mode"]

    if "-uresetonreload" not in server_flags:
        reset_reload = _find_bool(
            f"{prefix}E2RH850TreeDebugToolSettings.resetAfterReload",
            "resetOnReload",
            "resetAfterDownload",
            skip_e1=skip_e1,
        )
        if reset_reload is not None:
            e2.reset_on_reload = reset_reload

    if "-ustopperiemu" not in server_flags:
        stop_peri = _find_bool(
            f"{prefix}stop_peripheral_emulation",
            "stopPeriEmu",
            "stopPeripheral",
            skip_e1=skip_e1,
        )
        if stop_peri is not None:
            e2.stop_peri_emu = stop_peri

    if "-uhotplug" not in server_flags and f"{prefix}hotplug" in bool_attrs:
        e2.hot_plug = bool_attrs[f"{prefix}hotplug"]
    if "-uinitialstop" not in server_flags and f"{prefix}initialstop" in bool_attrs:
        e2.initial_stop = bool_attrs[f"{prefix}initialstop"]
    if (
        "-uverifyonwritingmemory" not in server_flags
        and f"{prefix}verify_on_writing_to_memory" in bool_attrs
    ):
        e2.verify_on_write = bool_attrs[f"{prefix}verify_on_writing_to_memory"]
    if "-udebugcodesram" not in server_flags and f"{prefix}debug_codesram" in bool_attrs:
        e2.debug_code_sram = bool_attrs[f"{prefix}debug_codesram"]

    # 4. Multi-core attributes (prefer coreSettings / rh850.cores; skip debug_context and trace lists)
    if not e2.cores:
        core_list = (
            list_attrs.get("com.renesas.cdt.launch.dsf.coreSettings")
            or list_attrs.get("com.renesas.hardwaredebug.rh850.cores")
            or []
        )
        if not core_list:
            for k, vals in list_attrs.items():
                kl = k.lower()
                if "debug_context" in kl or "trace" in kl:
                    continue
                if "core" in kl and any("|" in v for v in vals):
                    core_list = vals
                    break
        for idx, spec in enumerate(core_list):
            if "|" in spec:
                e2.cores.append(_parse_core_spec(spec, default_core_id=256 + idx))

    # 5. Program / ELF path (with useProjBinaryForImage fallback)
    program = str_attrs.get("org.eclipse.cdt.launch.PROGRAM_NAME", "").strip()
    elf_path: str | None = None
    if program:
        p = Path(program)
        if not p.is_absolute():
            elf_path = str((Path(ws) / program).resolve())
        else:
            elf_path = str(p)
    elif bool_attrs.get("org.eclipse.cdt.debug.gdbjtag.core.useProjBinaryForImage"):
        proj_attr = str_attrs.get("org.eclipse.cdt.launch.PROJECT_ATTR", "").strip()
        if proj_attr:
            for sub in ("Debug", "HardwareDebug", "Release"):
                for ext in (".x", ".elf", ".abs"):
                    cand = Path(ws) / sub / f"{proj_attr}{ext}"
                    if cand.is_file():
                        elf_path = str(cand.resolve())
                        break
                if elf_path:
                    break

    # 6. GDB client executable
    gdb_cmd = str_attrs.get("org.eclipse.cdt.dsf.gdb.DEBUG_NAME", "").strip()
    if not gdb_cmd:
        gdb_list = list_attrs.get("com.renesas.cdt.core.listGDBExe", [])
        gdb_cmd = next((g.strip() for g in gdb_list if g.strip()), "")
    if not gdb_cmd:
        gdb_cmd = _find_str("gdb.path", skip_e1=skip_e1) or ""
    if gdb_cmd:
        e2.gdb_executable = gdb_cmd

    return ProjectConfig(
        name=lp.stem,
        project_dir=ws,
        elf_path=elf_path,
        e2=e2,
    )
