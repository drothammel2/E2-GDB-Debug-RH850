"""RH850 (G3K/G3M/G3KH/G4MH/G4KH) architecture catalog and automated fault decoder."""

from __future__ import annotations

from typing import Any

GPR_NAMES: list[str] = [f"r{i}" for i in range(32)] + ["pc"]

GPR_ALIASES: dict[str, str] = {
    "r0": "zero (hardwired 0)",
    "r3": "sp (stack pointer)",
    "r4": "gp (global pointer)",
    "r5": "tp (text pointer)",
    "r30": "ep (element pointer)",
    "r31": "lp (link pointer / return address)",
}

SYSTEM_REGISTER_GROUPS: dict[str, list[str]] = {
    "basic": [
        "eipc",
        "eipsw",
        "fepc",
        "fepsw",
        "psw",
        "fpsr",
        "fpepc",
        "fpst",
        "fpcc",
        "fpcfg",
        "eiic",
        "feic",
        "ctpc",
        "ctpsw",
        "ctbp",
        "eiwr",
        "fewr",
    ],
    "config": [
        "mcfg0",
        "rbase",
        "ebase",
        "intbp",
        "mctl",
        "pid",
        "sccfg",
        "scbp",
    ],
    "interrupt_error": [
        "htcfg0",
        "peid",
        "mea",
        "asid",
        "mei",
        "ispr",
        "pmr",
        "icsr",
        "intcfg",
        "plmr",
    ],
    "mpu": [
        "mpm",
        "mprc",
        "mpbrgn",
        "mptrgn",
        "mca",
        "mcs",
        "mcc",
        "mcr",
        *[f"mpla{i}" for i in range(16)],
        *[f"mpua{i}" for i in range(16)],
        *[f"mpat{i}" for i in range(16)],
    ],
    "hypervisor": [
        "gmpsw",
        "gmeipc",
        "gmeipsw",
        "gmfepc",
        "gmfepsw",
        "gmeiic",
        "gmfeic",
        "gmebase",
        "gmintbp",
        "gmpeid",
        "gmmea",
        "gmmei",
    ],
    "pmu": [
        "pmctrl0",
        "pmctrl1",
        "pmctrl2",
        "pmctrl3",
        "pmcount0",
        "pmcount1",
        "pmcount2",
        "pmcount3",
        "pmumctrl",
        "pmgmctrl",
    ],
}

ALL_SYSTEM_REGISTERS: list[str] = [
    reg for group in SYSTEM_REGISTER_GROUPS.values() for reg in group
]

_MEI_DS_SIZES: dict[int, str] = {
    0: "1 byte (byte)",
    1: "2 bytes (halfword)",
    2: "4 bytes (word)",
    3: "8 bytes (doubleword)",
    4: "16 bytes (quadword)",
}

_EXCEPTION_TABLE: dict[int, tuple[str, str]] = {
    0x0000: ("RESET", "Hardware/Software reset"),
    0x0010: ("SYSERR_FETCH", "System Error during instruction fetch (bus/ECC/protection error)"),
    0x0011: ("SYSERR_OPERAND", "System Error during operand access (bus/ECC/timeout)"),
    0x0012: ("SYSERR_FETCH_EXT", "System Error on instruction fetch (G4MH variant)"),
    0x0013: ("SYSERR_OP_EXT", "System Error on operand access (G4MH variant)"),
    0x0014: ("SYSERR_BUS", "Bus System Error"),
    0x0015: ("SYSERR_MEM", "Memory System Error"),
    0x001F: ("SYSERR_UNKNOWN", "Fatal System Error"),
    0x0020: ("HVTRAP", "Hypervisor trap instruction (HVTRAP)"),
    0x0060: ("RIE", "Reserved Instruction Exception (illegal/undefined opcode)"),
    0x0071: ("FPE", "Floating-Point Exception (FPU imprecise/precise error)"),
    0x0072: ("FXE", "FXU Exception (SIMD/vector unit)"),
    0x0090: ("MIP", "Memory Instruction Protection exception (MPU fetch violation)"),
    0x0091: ("MDP", "Memory Data Protection exception (MPU read/write violation)"),
    0x0095: ("MDP", "Memory Data Protection exception (G4MH MPU/bus data violation)"),
    0x00A0: ("PIE", "Privileged Instruction Exception (executed in User Mode UM=1)"),
    0x00C0: ("MAE", "Misaligned Access Exception"),
    0x00D0: ("BGFEINT", "Background FE-level interrupt"),
    0x00E0: ("FENMI", "FE-level Non-Maskable Interrupt (e.g. watchdog/ECC NMI)"),
}


def decode_psw(val: int) -> dict[str, Any]:
    """Decode RH850 Program Status Word (PSW / EIPSW / FEPSW)."""
    v = val & 0xFFFFFFFF
    bits = {
        "Z": bool(v & (1 << 0)),
        "S": bool(v & (1 << 1)),
        "OV": bool(v & (1 << 2)),
        "CY": bool(v & (1 << 3)),
        "SAT": bool(v & (1 << 4)),
        "ID": bool(v & (1 << 5)),
        "EP": bool(v & (1 << 6)),
        "NP": bool(v & (1 << 7)),
        "CM": bool(v & (1 << 9)),
        "IMP": bool(v & (1 << 10)),
        "DMP": bool(v & (1 << 11)),
        "NMP": bool(v & (1 << 12)),
        "EBV": bool(v & (1 << 15)),
        "CU0": bool(v & (1 << 16)),
        "CU1": bool(v & (1 << 17)),
        "CU2": bool(v & (1 << 18)),
        "UM": bool(v & (1 << 30)),
    }
    return {
        "raw": f"0x{v:08X}",
        "mode": "User Mode (UM=1)" if bits["UM"] else "Supervisor Mode (UM=0)",
        "ei_interrupts_masked": bits["ID"],
        "exception_in_process": bits["EP"],
        "fe_exception_in_process": bits["NP"],
        "vector_base": "EBASE (EBV=1)" if bits["EBV"] else "RBASE (EBV=0)",
        "fpu_enabled": bits["CU0"],
        "bits": bits,
    }


def decode_exception_code(code: int, level: str = "EI") -> dict[str, Any]:
    """Decode RH850 EIIC or FEIC exception cause code."""
    c = code & 0xFFFFFFFF
    name = "UNKNOWN"
    desc = f"Unrecognized {level}-level exception code 0x{c:04X}"
    channel: int | None = None

    if c == 0:
        return {"code": f"0x{c:04X}", "level": level, "name": "NONE", "description": "No active exception code"}

    if c in _EXCEPTION_TABLE:
        name, desc = _EXCEPTION_TABLE[c]
    elif 0x0010 <= c <= 0x001F:
        name = "SYSERR"
        desc = f"System Error (subcode 0x{c & 0xF:X})"
    elif 0x0030 <= c <= 0x003F:
        name = "FETRAP"
        channel = c & 0xF
        desc = f"FE-level software trap vector {channel}"
    elif 0x0040 <= c <= 0x005F:
        name = "TRAP0" if c < 0x0050 else "TRAP1"
        channel = c & 0xF
        desc = f"EI-level software trap {name} vector {channel}"
    elif 0x0080 <= c <= 0x008F:
        coproc = c & 0xF
        name = "UCPOP"
        desc = (
            f"Coprocessor Unusable exception (coprocessor {coproc}"
            + (" — FPU instruction executed while PSW.CU0=0)" if coproc == 0 else ")")
        )
    elif 0x00F0 <= c <= 0x00FF:
        name = "FEINT"
        channel = c & 0xF
        desc = f"FE-level maskable interrupt channel {channel}"
    elif 0x1000 <= c <= 0x1FFF:
        name = "EIINT"
        channel = c - 0x1000
        desc = f"EI-level peripheral/external interrupt channel {channel} (0x{channel:03X})"
    elif 0x8000 <= c <= 0x8FFF:
        name = "SYSCALL"
        channel = c - 0x8000
        desc = f"System call vector {channel}"

    result: dict[str, Any] = {
        "code": f"0x{c:04X}",
        "level": level,
        "name": name,
        "description": desc,
    }
    if channel is not None:
        result["channel"] = channel
    return result


def decode_mei(val: int) -> dict[str, Any]:
    """Decode RH850 Memory Error Information (MEI) register."""
    v = val & 0xFFFFFFFF
    rw = bool(v & 0x1)
    itype = (v >> 1) & 0x1F
    unsigned = bool(v & (1 << 8))
    ds_raw = (v >> 9) & 0x7
    reg_num = (v >> 16) & 0x1F
    return {
        "raw": f"0x{v:08X}",
        "access_type": "WRITE" if rw else "READ",
        "rw_bit": int(rw),
        "itype": itype,
        "unsigned": unsigned,
        "access_size_code": ds_raw,
        "access_size": _MEI_DS_SIZES.get(ds_raw, f"unknown ({ds_raw})"),
        "target_register": f"r{reg_num}",
    }


def decode_mpm(val: int) -> dict[str, Any]:
    """Decode RH850 Memory Protection Mode (MPM) register."""
    v = val & 0xFFFFFFFF
    return {
        "raw": f"0x{v:08X}",
        "MPE": bool(v & (1 << 0)),
        "SVP": bool(v & (1 << 1)),
        "GMPE": bool(v & (1 << 2)),
        "summary": (
            f"MPU {'ENABLED' if (v & 1) else 'DISABLED'}, "
            f"Supervisor restrictions {'ON' if (v & 2) else 'OFF'}"
        ),
    }


def _next_steps_for_fault(exc_name: str, psw_info: dict[str, Any] | None, mei_info: dict[str, Any] | None) -> list[str]:
    steps: list[str] = []
    if exc_name in ("MDP", "MIP"):
        steps.append("Inspect offending address in MEA against MPU regions (MPLA0..15 / MPUA0..15 / MPAT0..15) and linker RAM/ROM map.")
        if mei_info:
            steps.append(f"Check the faulting {mei_info['access_type']} ({mei_info['access_size']}) using register {mei_info['target_register']}.")
        steps.append("Verify whether a NULL/corrupted pointer, stack overflow, or missing peripheral clock/bus permission triggered the protection fault.")
    elif exc_name == "RIE":
        steps.append("Disassemble around faulting PC (FEPC/EIPC) to verify valid code vs corrupted PC/branch target or stack corruption.")
        steps.append("Check return pointer r31 (lp) and stack pointer r3 (sp) for overwriting.")
    elif exc_name == "MAE":
        steps.append("Check MEA for unaligned 16/32/64-bit pointer cast or packed struct access.")
    elif exc_name == "PIE":
        steps.append("Privileged instruction executed with PSW.UM=1; verify execution privilege level or syscall transition.")
    elif exc_name == "UCPOP":
        steps.append("Enable FPU/coprocessor in PSW.CU0 (or check CC-RH compiler FPU flags vs MCU variant).")
    elif exc_name.startswith("SYSERR"):
        steps.append("Check MEA and peripheral clock/reset registers (e.g. standby/module stop) and ECC error status registers.")
    elif exc_name == "FENMI":
        steps.append("Check watchdog timer, clock monitor, voltage monitor, and ECC NMI source status registers.")
    elif exc_name == "EIINT":
        steps.append("Target is stopped inside an EI interrupt handler; inspect interrupt vector table (INTBP/EBASE) and ISPR/PMR priorities.")
    else:
        steps.append("Inspect backtrace, disassembly around faulting PC, and local variables.")

    if psw_info and psw_info.get("ei_interrupts_masked"):
        steps.append("Note: PSW.ID=1 (EI-level interrupts are currently disabled).")
    return steps


def build_fault_analysis(
    registers: dict[str, int],
    *,
    pc_symbol: dict[str, Any] | None = None,
    fault_pc_symbol: dict[str, Any] | None = None,
    mea_symbol: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize a comprehensive RH850 fault/exception diagnosis from register values."""
    norm = {k.lower(): v for k, v in registers.items()}
    psw_val = norm.get("psw")
    psw_info = decode_psw(psw_val) if psw_val is not None else None
    eiic_val = norm.get("eiic", 0)
    feic_val = norm.get("feic", 0)
    eipc_val = norm.get("eipc")
    fepc_val = norm.get("fepc")
    eipsw_val = norm.get("eipsw")
    fepsw_val = norm.get("fepsw")
    pc_val = norm.get("pc")
    mea_val = norm.get("mea")
    mei_val = norm.get("mei")
    mpm_val = norm.get("mpm")

    active_level = "NORMAL"
    active_exc: dict[str, Any] | None = None
    fault_pc: int | None = None
    saved_psw: dict[str, Any] | None = None

    if psw_info and psw_info["fe_exception_in_process"] and feic_val:
        active_level = "FE"
        active_exc = decode_exception_code(feic_val, "FE")
        fault_pc = fepc_val
        saved_psw = decode_psw(fepsw_val) if fepsw_val is not None else None
    elif psw_info and psw_info["exception_in_process"] and eiic_val:
        active_level = "EI"
        active_exc = decode_exception_code(eiic_val, "EI")
        fault_pc = eipc_val
        saved_psw = decode_psw(eipsw_val) if eipsw_val is not None else None
    elif feic_val and not eiic_val:
        active_level = "FE"
        active_exc = decode_exception_code(feic_val, "FE")
        fault_pc = fepc_val
        saved_psw = decode_psw(fepsw_val) if fepsw_val is not None else None
    elif eiic_val:
        active_level = "EI"
        active_exc = decode_exception_code(eiic_val, "EI")
        fault_pc = eipc_val
        saved_psw = decode_psw(eipsw_val) if eipsw_val is not None else None

    mei_info = decode_mei(mei_val) if mei_val is not None else None
    mpm_info = decode_mpm(mpm_val) if mpm_val is not None else None

    if active_exc:
        summary = f"Active {active_level}-level exception: {active_exc['name']} ({active_exc['code']}) — {active_exc['description']}"
        if fault_pc is not None:
            summary += f" | Faulting PC: 0x{fault_pc:08X}"
        if mea_val is not None and active_exc["name"] in ("MDP", "MIP", "MAE", "SYSERR", "SYSERR_OPERAND", "SYSERR_FETCH"):
            summary += f" | Offending Address (MEA): 0x{mea_val:08X}"
        next_steps = _next_steps_for_fault(active_exc["name"], saved_psw or psw_info, mei_info)
    else:
        summary = "No active RH850 exception detected (normal execution state)."
        next_steps = ["CPU is not currently in an exception handler; inspect backtrace/locals or set a breakpoint on exception vectors."]

    return {
        "active_exception_level": active_level,
        "summary": summary,
        "active_exception": active_exc,
        "current_pc": f"0x{pc_val:08X}" if pc_val is not None else None,
        "current_pc_symbol": pc_symbol,
        "faulting_pc": f"0x{fault_pc:08X}" if fault_pc is not None else None,
        "faulting_pc_symbol": fault_pc_symbol,
        "stack_pointer_r3": f"0x{norm['r3']:08X}" if "r3" in norm else None,
        "link_pointer_r31": f"0x{norm['r31']:08X}" if "r31" in norm else None,
        "mea": f"0x{mea_val:08X}" if mea_val is not None else None,
        "mea_symbol": mea_symbol,
        "mei_decoded": mei_info,
        "psw_decoded": psw_info,
        "saved_psw_decoded": saved_psw,
        "mpm_decoded": mpm_info,
        "eiic_decoded": decode_exception_code(eiic_val, "EI") if eiic_val else None,
        "feic_decoded": decode_exception_code(feic_val, "FE") if feic_val else None,
        "next_steps": next_steps,
    }
