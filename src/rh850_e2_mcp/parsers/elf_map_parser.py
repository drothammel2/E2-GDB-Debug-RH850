"""ELF binary inspection (via pyelftools) and Renesas CC-RH OptLinker .map file parser."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection
from pydantic import BaseModel, Field

_RH850_MACHINE_NAMES = {
    36: "EM_V850 (NEC/Renesas V850/RH850)",
    87: "EM_V850 (Renesas V850/RH850)",
    194: "EM_RH850 (Renesas RH850)",
}


class SectionInfo(BaseModel):
    name: str
    address: int
    size: int
    type: str
    flags: int
    category: str = "other"  # flash, ram, debug, other


class SymbolInfo(BaseModel):
    name: str
    address: int
    size: int
    sym_type: str
    bind: str
    section: str | None = None


class ElfReport(BaseModel):
    path: str
    elf_class: int
    endianness: str
    machine: str
    entry_point: int
    has_dwarf_debug: bool
    rom_bytes: int
    ram_bytes: int
    sections: list[SectionInfo] = Field(default_factory=list)
    symbols: list[SymbolInfo] = Field(default_factory=list)
    total_symbols: int = 0
    compile_units: list[str] = Field(default_factory=list)


class MapSection(BaseModel):
    name: str
    start_addr: int
    end_addr: int
    size: int
    align: str | None = None
    area_type: str | None = None


class MapSymbol(BaseModel):
    name: str
    address: int
    size: int | None = None
    section: str | None = None


class MapReport(BaseModel):
    path: str
    sections: list[MapSection] = Field(default_factory=list)
    symbols: list[MapSymbol] = Field(default_factory=list)
    total_code_bytes: int = 0
    total_ram_bytes: int = 0


def _classify_section(name: str, sh_type: str, flags: int) -> str:
    low = name.lower()
    if low.startswith((".debug", ".stab", ".comment", ".shstrtab", ".strtab", ".symtab")):
        return "debug"
    shf_write = 0x1
    shf_alloc = 0x2
    shf_exec = 0x4
    if not (flags & shf_alloc):
        return "other"
    if flags & shf_exec:
        return "flash"
    if (flags & shf_write) or sh_type == "SHT_NOBITS":
        return "ram"
    return "flash"


def inspect_elf_binary(
    path: str | Path,
    symbol_filter: str | None = None,
    limit: int = 100,
    sort_by: str = "address",
) -> ElfReport:
    """Inspect an ELF / CC-RH .x / .abs binary using pyelftools."""
    elf_path = Path(path).expanduser().resolve()
    with elf_path.open("rb") as fh:
        elf = ELFFile(fh)
        header = elf.header
        e_machine = header["e_machine"]
        if isinstance(e_machine, int):
            machine_str = _RH850_MACHINE_NAMES.get(e_machine, f"e_machine={e_machine}")
        else:
            machine_str = str(e_machine)

        sections: list[SectionInfo] = []
        rom_bytes = 0
        ram_bytes = 0
        sh_names: dict[int, str] = {}
        for idx, sec in enumerate(elf.iter_sections()):
            sh_names[idx] = sec.name
            sh_type = str(sec["sh_type"])
            flags = int(sec["sh_flags"])
            size = int(sec["sh_size"])
            addr = int(sec["sh_addr"])
            cat = _classify_section(sec.name, sh_type, flags)
            if cat == "flash":
                rom_bytes += size
            elif cat == "ram":
                ram_bytes += size
            if sec.name or size > 0:
                sections.append(
                    SectionInfo(
                        name=sec.name,
                        address=addr,
                        size=size,
                        type=sh_type,
                        flags=flags,
                        category=cat,
                    )
                )

        # Symbol table
        all_symbols: list[SymbolInfo] = []
        flt = symbol_filter.lower() if symbol_filter else None
        for sec in elf.iter_sections():
            if not isinstance(sec, SymbolTableSection):
                continue
            for sym in sec.iter_symbols():
                name = sym.name
                if not name:
                    continue
                if flt and flt not in name.lower():
                    continue
                st_info = sym["st_info"]
                shndx = sym["st_shndx"]
                sec_name = sh_names.get(shndx) if isinstance(shndx, int) else str(shndx)
                all_symbols.append(
                    SymbolInfo(
                        name=name,
                        address=int(sym["st_value"]),
                        size=int(sym["st_size"]),
                        sym_type=str(st_info["type"]),
                        bind=str(st_info["bind"]),
                        section=sec_name,
                    )
                )

        total_syms = len(all_symbols)
        if sort_by == "size":
            all_symbols.sort(key=lambda s: s.size, reverse=True)
        elif sort_by == "name":
            all_symbols.sort(key=lambda s: s.name)
        else:
            all_symbols.sort(key=lambda s: s.address)

        # DWARF compile units (best effort)
        has_dwarf = bool(elf.has_dwarf_info())
        compile_units: list[str] = []
        if has_dwarf:
            try:
                dwarf = elf.get_dwarf_info()
                for cu in dwarf.iter_CUs():
                    top_die = cu.get_top_DIE()
                    name_attr = top_die.attributes.get("DW_AT_name")
                    if name_attr:
                        val = name_attr.value
                        if isinstance(val, bytes):
                            val = val.decode("utf-8", errors="replace")
                        compile_units.append(str(val))
                        if len(compile_units) >= 200:
                            break
            except Exception:
                pass

        return ElfReport(
            path=str(elf_path),
            elf_class=int(elf.elfclass),
            endianness="little" if elf.little_endian else "big",
            machine=machine_str,
            entry_point=int(header["e_entry"]),
            has_dwarf_debug=has_dwarf,
            rom_bytes=rom_bytes,
            ram_bytes=ram_bytes,
            sections=sections,
            symbols=all_symbols[:limit],
            total_symbols=total_syms,
            compile_units=compile_units,
        )


def lookup_address_in_elf(path: str | Path, address: int) -> dict[str, Any]:
    """Resolve an address to its containing ELF section and nearest preceding symbol."""
    elf_path = Path(path).expanduser().resolve()
    with elf_path.open("rb") as fh:
        elf = ELFFile(fh)
        containing_section: dict[str, Any] | None = None
        for sec in elf.iter_sections():
            addr = int(sec["sh_addr"])
            size = int(sec["sh_size"])
            if (int(sec["sh_flags"]) & 0x2) and size > 0 and addr <= address < addr + size:
                containing_section = {
                    "name": sec.name,
                    "start": hex(addr),
                    "size": size,
                    "offset": hex(address - addr),
                }
                break

        best_sym: tuple[int, str, int, str] | None = None
        for sec in elf.iter_sections():
            if not isinstance(sec, SymbolTableSection):
                continue
            for sym in sec.iter_symbols():
                if not sym.name:
                    continue
                val = int(sym["st_value"])
                size = int(sym["st_size"])
                if val <= address and (size == 0 or address < val + max(size, 1)):
                    if best_sym is None or val > best_sym[0]:
                        best_sym = (val, sym.name, size, str(sym["st_info"]["type"]))

        result: dict[str, Any] = {
            "address": hex(address),
            "section": containing_section,
            "symbol": None,
        }
        if best_sym:
            result["symbol"] = {
                "name": best_sym[1],
                "address": hex(best_sym[0]),
                "offset": hex(address - best_sym[0]),
                "size": best_sym[2],
                "type": best_sym[3],
            }
        return result


# CC-RH OptLinker mapping line patterns:
#   .text             00000100   0000123f      1140   4
#   .bss              febf0000   00000400  (or 3-col hex with start/end/size)
_RE_MAP_SEC = re.compile(
    r"^\s*([.\w$@]+)\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]+)(?:\s+(\w+))?"
)
# CC-RH symbol line examples:
#   _main                                  00000200         0   func ,g        main.obj
#   _g_counter                             febf0010         4   data ,g        main.obj
_RE_MAP_SYM = re.compile(
    r"^\s*([A-Za-z_.$][A-Za-z0-9_.$@]*)\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]+)\s+(func|data|none|entry|object|code)?",
    re.IGNORECASE,
)


def parse_ccrh_map_file(path: str | Path) -> MapReport:
    """Parse a Renesas CC-RH OptLinker (rlink) .map file."""
    mp = Path(path).expanduser().resolve()
    text = mp.read_text(encoding="utf-8", errors="replace")
    report = MapReport(path=str(mp))

    mode = "none"
    current_section: str | None = None
    pending_section: str | None = None
    re_map_cont = re.compile(r"^\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]{4,8})\s+([0-9a-fA-F]+)(?:\s+(\w+))?")
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        low = line.lower()

        if "mapping list" in low:
            mode = "mapping"
            pending_section = None
            continue
        if "symbol list" in low or "cross reference" in low:
            mode = "symbols" if "symbol list" in low else "xref"
            pending_section = None
            continue
        if not line.strip() or line.lstrip().startswith(("***", "---", "FILE=", "SYMBOL")):
            continue

        if mode == "mapping":
            if line.lstrip().startswith("SECTION"):
                continue
            m = _RE_MAP_SEC.match(line)
            if m:
                sec_name = m.group(1)
                start = int(m.group(2), 16)
                end = int(m.group(3), 16)
                size = int(m.group(4), 16)
                align = m.group(5)
                pending_section = None
            elif pending_section and (mc := re_map_cont.match(line)):
                sec_name = pending_section
                start = int(mc.group(1), 16)
                end = int(mc.group(2), 16)
                size = int(mc.group(3), 16)
                align = mc.group(4)
                pending_section = None
            elif len(line.split()) == 1 and line.strip().startswith("."):
                pending_section = line.strip()
                continue
            else:
                continue

            # Distinguish end-address format vs size-only format
            if end >= start and size > 0 and (end - start + 1 == size or end - start == size):
                calc_end = end
            else:
                calc_end = start + size - 1 if size > 0 else start
            area_type = "other"
            sl = sec_name.lower()
            if any(tok in sl for tok in (".text", ".const", ".vector", "reset", "code", "rom", "rodata")):
                area_type = "rom"
                report.total_code_bytes += size
            elif any(tok in sl for tok in (".bss", ".data", ".stack", ".sdata", ".sbss", "ram")):
                area_type = "ram"
                report.total_ram_bytes += size
            report.sections.append(
                MapSection(
                    name=sec_name,
                    start_addr=start,
                    end_addr=calc_end,
                    size=size,
                    align=align,
                    area_type=area_type,
                )
            )
            current_section = sec_name
        elif mode == "symbols":
            stripped = line.strip()
            if stripped.startswith("SECTION="):
                current_section = stripped.split("=", 1)[1].strip()
                continue
            if stripped.startswith("SECTION"):
                continue
            # Optional section header line like "  .text"
            if stripped.startswith(".") and " " not in stripped:
                current_section = stripped
                continue
            m = _RE_MAP_SYM.match(line)
            if m:
                sym_name = m.group(1)
                if sym_name.upper() in ("START", "END", "SIZE", "ALIGN", "ATTRIBUTE", "TYPE"):
                    continue
                addr = int(m.group(2), 16)
                sz = int(m.group(3), 16)
                report.symbols.append(
                    MapSymbol(name=sym_name, address=addr, size=sz, section=current_section)
                )

    return report
