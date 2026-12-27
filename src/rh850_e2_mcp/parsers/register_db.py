"""Unified peripheral register database supporting CMSIS-SVD, Renesas SFRX/IOReg XML, and JSON."""

from __future__ import annotations

import difflib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..exceptions import RegisterDatabaseError


class BitFieldDef(BaseModel):
    name: str
    bit_offset: int
    bit_width: int = 1
    access: str = "read-write"
    description: str = ""
    enumerated_values: dict[int, str] = Field(default_factory=dict)

    @property
    def mask(self) -> int:
        return ((1 << self.bit_width) - 1) << self.bit_offset

    @property
    def max_value(self) -> int:
        return (1 << self.bit_width) - 1


class RegisterDef(BaseModel):
    name: str
    peripheral: str
    address: int
    offset: int = 0
    size_bits: int = 32
    access: str = "read-write"
    reset_value: int | None = None
    description: str = ""
    fields: list[BitFieldDef] = Field(default_factory=list)


class PeripheralDef(BaseModel):
    name: str
    base_address: int
    description: str = ""
    registers: dict[str, RegisterDef] = Field(default_factory=dict)


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _parse_int(val: str | int | None, default: int | None = None) -> int | None:
    if val is None:
        return default
    if isinstance(val, int):
        return val
    s = val.strip()
    if not s:
        return default
    # Support Renesas 0x..., H'..., ...h notation
    if s.lower().startswith("h'") and s.endswith("'"):
        s = "0x" + s[2:-1]
    elif s.startswith("#"):
        s = s[1:]
    elif s.lower().endswith("h") and all(c in "0123456789abcdefABCDEF" for c in s[:-1]) and s[:-1]:
        s = "0x" + s[:-1]
    try:
        return int(s, 0)
    except ValueError:
        try:
            return int(s, 16)
        except ValueError:
            return default


def _child_text(elem: ET.Element, *names: str) -> str | None:
    targets = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag).lower() in targets and child.text is not None:
            return child.text.strip()
    return None


def _parse_bit_range(text: str) -> tuple[int, int] | None:
    """Parse '[msb:lsb]' -> (bit_offset, bit_width)."""
    m = re.match(r"^\s*\[?\s*(\d+)\s*:\s*(\d+)\s*\]?\s*$", text)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    lsb, msb = (b, a) if a >= b else (a, b)
    return lsb, msb - lsb + 1


def _expand_dim_indices(dim: int, dim_index: str | None) -> list[str]:
    """Expand SVD <dim> and <dimIndex> (e.g. '0-7', '1-23', 'A-D', '0,2,4') into index strings."""
    if not dim_index or not dim_index.strip():
        return [str(i) for i in range(dim)]
    indices: list[str] = []
    for part in dim_index.split(","):
        tok = part.strip()
        if not tok:
            continue
        m_num = re.match(r"^(\d+)\s*-\s*(\d+)$", tok)
        if m_num:
            start, end = int(m_num.group(1)), int(m_num.group(2))
            step = 1 if end >= start else -1
            indices.extend(str(i) for i in range(start, end + step, step))
            continue
        m_alpha = re.match(r"^([A-Za-z])\s*-\s*([A-Za-z])$", tok)
        if m_alpha:
            start_c, end_c = ord(m_alpha.group(1)), ord(m_alpha.group(2))
            step = 1 if end_c >= start_c else -1
            indices.extend(chr(c) for c in range(start_c, end_c + step, step))
            continue
        indices.append(tok)
    if len(indices) < dim:
        indices.extend(str(i) for i in range(len(indices), dim))
    return indices[:dim]


def _format_dim_name(template: str, idx: str) -> str:
    """Format an SVD dim name template replacing '[%s]' or '%s' with idx."""
    if "[%s]" in template:
        return template.replace("[%s]", f"[{idx}]")
    if "%s" in template:
        return template.replace("%s", idx)
    return f"{template}{idx}"


class RegisterDatabase:
    """In-memory database of RH850 peripherals, registers, and bitfields."""

    def __init__(self) -> None:
        self.peripherals: dict[str, PeripheralDef] = {}
        self.loaded_files: list[str] = []

    def load_file(self, path: str | Path, fmt: str = "auto") -> dict[str, Any]:
        """Load register definitions from CMSIS-SVD, Renesas SFRX/IOReg XML, or JSON."""
        fp = Path(path).expanduser().resolve()
        if not fp.exists():
            raise RegisterDatabaseError(f"Register definition file not found: {fp}")

        resolved_fmt = fmt.lower()
        if resolved_fmt == "auto":
            ext = fp.suffix.lower()
            if ext == ".svd":
                resolved_fmt = "svd"
            elif ext == ".json":
                resolved_fmt = "json"
            elif ext == ".sfrx":
                resolved_fmt = "sfrx"
            elif ext == ".xml":
                head = fp.read_text(encoding="utf-8", errors="replace")[:1500].lower()
                resolved_fmt = "svd" if "<peripherals" in head or "<device" in head and "cmsis" in head else "sfrx"
            else:
                raise RegisterDatabaseError(f"Cannot auto-detect register format for: {fp.name}")

        before_periph = len(self.peripherals)
        if resolved_fmt == "svd":
            self._load_svd(fp)
        elif resolved_fmt in ("sfrx", "ioreg", "xml"):
            self._load_sfrx(fp)
        elif resolved_fmt == "json":
            self._load_json(fp)
        else:
            raise RegisterDatabaseError(f"Unsupported register file format: {fmt}")

        self.loaded_files.append(str(fp))
        total_regs = sum(len(p.registers) for p in self.peripherals.values())
        return {
            "file": str(fp),
            "format": resolved_fmt,
            "peripherals_added": len(self.peripherals) - before_periph,
            "total_peripherals": len(self.peripherals),
            "total_registers": total_regs,
        }

    def _add_svd_register(
        self,
        r_elem: ET.Element,
        regs: dict[str, RegisterDef],
        periph_name: str,
        base_addr: int,
        p_size: int,
        p_access: str,
        cluster_offset: int = 0,
        cluster_prefix: str = "",
    ) -> None:
        rname_raw = _child_text(r_elem, "name")
        if not rname_raw:
            return
        roffset = _parse_int(_child_text(r_elem, "addressOffset"), 0) or 0
        rsize = _parse_int(_child_text(r_elem, "size"), p_size) or p_size
        raccess = _child_text(r_elem, "access") or p_access
        rreset = _parse_int(_child_text(r_elem, "resetValue"))
        rdesc = _child_text(r_elem, "description") or ""
        fields = self._parse_svd_fields(r_elem, raccess)

        r_derived = r_elem.attrib.get("derivedFrom")
        if r_derived and r_derived in regs and not fields:
            fields = regs[r_derived].fields

        dim = _parse_int(_child_text(r_elem, "dim"), 0) or 0
        if dim > 0:
            dim_inc = _parse_int(_child_text(r_elem, "dimIncrement"), 0) or 0
            dim_indices = _expand_dim_indices(dim, _child_text(r_elem, "dimIndex"))
            for i, idx_str in enumerate(dim_indices):
                full_name = f"{cluster_prefix}{_format_dim_name(rname_raw, idx_str)}"
                off = cluster_offset + roffset + i * dim_inc
                regs[full_name] = RegisterDef(
                    name=full_name,
                    peripheral=periph_name,
                    address=base_addr + off,
                    offset=off,
                    size_bits=rsize,
                    access=raccess,
                    reset_value=rreset,
                    description=rdesc,
                    fields=fields,
                )
        else:
            full_name = f"{cluster_prefix}{rname_raw}"
            off = cluster_offset + roffset
            regs[full_name] = RegisterDef(
                name=full_name,
                peripheral=periph_name,
                address=base_addr + off,
                offset=off,
                size_bits=rsize,
                access=raccess,
                reset_value=rreset,
                description=rdesc,
                fields=fields,
            )

    def _walk_svd_registers(
        self,
        container: ET.Element,
        regs: dict[str, RegisterDef],
        periph_name: str,
        base_addr: int,
        p_size: int,
        p_access: str,
        cluster_offset: int = 0,
        cluster_prefix: str = "",
    ) -> None:
        for elem in container:
            tag = _local_tag(elem.tag).lower()
            if tag == "register":
                self._add_svd_register(
                    elem,
                    regs,
                    periph_name,
                    base_addr,
                    p_size,
                    p_access,
                    cluster_offset=cluster_offset,
                    cluster_prefix=cluster_prefix,
                )
            elif tag == "cluster":
                cname_raw = _child_text(elem, "name") or ""
                coff = _parse_int(_child_text(elem, "addressOffset"), 0) or 0
                c_dim = _parse_int(_child_text(elem, "dim"), 0) or 0
                if c_dim > 0:
                    c_inc = _parse_int(_child_text(elem, "dimIncrement"), 0) or 0
                    c_indices = _expand_dim_indices(c_dim, _child_text(elem, "dimIndex"))
                    for i, idx_str in enumerate(c_indices):
                        prefix = f"{cluster_prefix}{_format_dim_name(cname_raw, idx_str)}_" if cname_raw else cluster_prefix
                        self._walk_svd_registers(
                            elem,
                            regs,
                            periph_name,
                            base_addr,
                            p_size,
                            p_access,
                            cluster_offset=cluster_offset + coff + i * c_inc,
                            cluster_prefix=prefix,
                        )
                else:
                    prefix = f"{cluster_prefix}{cname_raw}_" if cname_raw else cluster_prefix
                    self._walk_svd_registers(
                        elem,
                        regs,
                        periph_name,
                        base_addr,
                        p_size,
                        p_access,
                        cluster_offset=cluster_offset + coff,
                        cluster_prefix=prefix,
                    )

    def _load_svd(self, fp: Path) -> None:
        tree = ET.parse(fp)
        root = tree.getroot()
        periph_container = None
        for child in root:
            if _local_tag(child.tag).lower() == "peripherals":
                periph_container = child
                break
        if periph_container is None:
            raise RegisterDatabaseError(f"No <peripherals> element found in SVD file: {fp}")

        default_size = _parse_int(_child_text(root, "size"), 32) or 32
        default_access = _child_text(root, "access") or "read-write"

        for p_elem in periph_container:
            if _local_tag(p_elem.tag).lower() != "peripheral":
                continue
            name = _child_text(p_elem, "name")
            if not name:
                continue
            base_addr = _parse_int(_child_text(p_elem, "baseAddress"), 0) or 0
            desc = _child_text(p_elem, "description") or ""
            derived_from = p_elem.attrib.get("derivedFrom")
            p_size = _parse_int(_child_text(p_elem, "size"), default_size) or default_size
            p_access = _child_text(p_elem, "access") or default_access

            regs: dict[str, RegisterDef] = {}
            if derived_from:
                src = self._find_peripheral(derived_from)
                if src:
                    if not desc:
                        desc = src.description
                    for rname, rdef in src.registers.items():
                        regs[rname] = rdef.model_copy(
                            update={"peripheral": name, "address": base_addr + rdef.offset}
                        )

            for r_container in p_elem:
                if _local_tag(r_container.tag).lower() == "registers":
                    self._walk_svd_registers(
                        r_container, regs, name, base_addr, p_size, p_access
                    )

            self.peripherals[name] = PeripheralDef(
                name=name,
                base_address=base_addr,
                description=desc,
                registers=regs,
            )

    def _parse_svd_fields(self, r_elem: ET.Element, default_access: str) -> list[BitFieldDef]:
        fields: list[BitFieldDef] = []
        for f_container in r_elem:
            if _local_tag(f_container.tag).lower() != "fields":
                continue
            for f_elem in f_container:
                if _local_tag(f_elem.tag).lower() != "field":
                    continue
                fname = _child_text(f_elem, "name")
                if not fname:
                    continue
                bit_offset: int | None = None
                bit_width: int = 1

                bo_text = _child_text(f_elem, "bitOffset")
                bw_text = _child_text(f_elem, "bitWidth")
                lsb_text = _child_text(f_elem, "lsb")
                msb_text = _child_text(f_elem, "msb")
                range_text = _child_text(f_elem, "bitRange")

                if bo_text is not None:
                    bit_offset = _parse_int(bo_text, 0)
                    bit_width = _parse_int(bw_text, 1) or 1
                elif lsb_text is not None and msb_text is not None:
                    lsb = _parse_int(lsb_text, 0) or 0
                    msb = _parse_int(msb_text, lsb) or lsb
                    bit_offset = min(lsb, msb)
                    bit_width = abs(msb - lsb) + 1
                elif range_text is not None:
                    parsed = _parse_bit_range(range_text)
                    if parsed:
                        bit_offset, bit_width = parsed

                if bit_offset is None:
                    continue

                faccess = _child_text(f_elem, "access") or default_access
                fdesc = _child_text(f_elem, "description") or ""
                enums: dict[int, str] = {}
                for ev_container in f_elem:
                    if _local_tag(ev_container.tag).lower() != "enumeratedvalues":
                        continue
                    for ev in ev_container:
                        if _local_tag(ev.tag).lower() != "enumeratedvalue":
                            continue
                        ev_name = _child_text(ev, "name")
                        ev_val = _parse_int(_child_text(ev, "value"))
                        if ev_name and ev_val is not None:
                            enums[ev_val] = ev_name

                fields.append(
                    BitFieldDef(
                        name=fname,
                        bit_offset=bit_offset,
                        bit_width=bit_width,
                        access=faccess,
                        description=fdesc,
                        enumerated_values=enums,
                    )
                )
        fields.sort(key=lambda f: f.bit_offset)
        return fields

    def _load_sfrx(self, fp: Path) -> None:
        """Parse Renesas e2 studio .sfrx / IOReg XML register definition files."""
        tree = ET.parse(fp)
        root = tree.getroot()

        def _parse_sfr_fields(reg_elem: ET.Element, default_access: str) -> list[BitFieldDef]:
            fields: list[BitFieldDef] = []
            for elem in reg_elem.iter():
                if elem is reg_elem:
                    continue
                tag = _local_tag(elem.tag).lower()
                if tag not in ("bitfield", "field", "bit", "bits"):
                    continue
                fname = elem.attrib.get("name") or _child_text(elem, "name")
                if not fname:
                    continue
                bit_offset: int | None = None
                bit_width = 1

                pos = elem.attrib.get("bit") or elem.attrib.get("offset") or elem.attrib.get("position") or _child_text(elem, "bit", "bitOffset", "position")
                width = elem.attrib.get("width") or elem.attrib.get("size") or elem.attrib.get("bits") or _child_text(elem, "width", "bitWidth", "size")
                lsb_s = elem.attrib.get("lsb") or elem.attrib.get("start") or _child_text(elem, "lsb", "start")
                msb_s = elem.attrib.get("msb") or elem.attrib.get("end") or _child_text(elem, "msb", "end")
                mask_s = elem.attrib.get("mask") or _child_text(elem, "mask")
                rng_s = elem.attrib.get("range") or elem.attrib.get("bitRange") or _child_text(elem, "bitRange", "range")

                if lsb_s is not None and msb_s is not None:
                    lsb = _parse_int(lsb_s, 0) or 0
                    msb = _parse_int(msb_s, lsb) or lsb
                    bit_offset = min(lsb, msb)
                    bit_width = abs(msb - lsb) + 1
                elif rng_s:
                    parsed = _parse_bit_range(rng_s)
                    if parsed:
                        bit_offset, bit_width = parsed
                elif pos is not None:
                    parsed = _parse_bit_range(pos)
                    if parsed:
                        bit_offset, bit_width = parsed
                    else:
                        bit_offset = _parse_int(pos, 0)
                        bit_width = _parse_int(width, 1) or 1
                elif mask_s:
                    mask_val = _parse_int(mask_s, 0) or 0
                    if mask_val > 0:
                        bit_offset = (mask_val & -mask_val).bit_length() - 1
                        shifted = mask_val >> bit_offset
                        bit_width = shifted.bit_length()

                if bit_offset is None:
                    continue

                fdesc = elem.attrib.get("description") or elem.attrib.get("desc") or _child_text(elem, "description", "desc") or ""
                faccess = elem.attrib.get("access") or _child_text(elem, "access") or default_access
                enums: dict[int, str] = {}
                for ev in elem.iter():
                    if _local_tag(ev.tag).lower() in ("enum", "enumeratedvalue", "value"):
                        ev_name = ev.attrib.get("name") or _child_text(ev, "name")
                        ev_val = _parse_int(ev.attrib.get("value") or _child_text(ev, "value"))
                        if ev_name and ev_val is not None:
                            enums[ev_val] = ev_name

                fields.append(
                    BitFieldDef(
                        name=fname,
                        bit_offset=bit_offset,
                        bit_width=bit_width,
                        access=faccess,
                        description=fdesc,
                        enumerated_values=enums,
                    )
                )
            fields.sort(key=lambda f: f.bit_offset)
            return fields

        def _parse_register_elem(reg_elem: ET.Element, periph_name: str, base_addr: int) -> RegisterDef | None:
            rname = reg_elem.attrib.get("name") or _child_text(reg_elem, "name")
            if not rname:
                return None
            addr_s = reg_elem.attrib.get("address") or reg_elem.attrib.get("addr") or _child_text(reg_elem, "address", "addr")
            off_s = reg_elem.attrib.get("offset") or reg_elem.attrib.get("addressOffset") or _child_text(reg_elem, "offset", "addressOffset")
            addr = _parse_int(addr_s)
            off = _parse_int(off_s, 0) or 0
            if addr is None:
                addr = base_addr + off
            else:
                off = addr - base_addr if base_addr else 0

            size_raw = reg_elem.attrib.get("size") or reg_elem.attrib.get("width") or reg_elem.attrib.get("bits") or _child_text(reg_elem, "size", "width", "bits")
            size_bits = _parse_int(size_raw, 32) or 32
            # Renesas SFRX sometimes stores size in bytes (1, 2, 4) vs bits (8, 16, 32)
            if size_bits in (1, 2, 4):
                size_bits *= 8

            access = reg_elem.attrib.get("access") or _child_text(reg_elem, "access") or "read-write"
            desc = reg_elem.attrib.get("description") or reg_elem.attrib.get("desc") or _child_text(reg_elem, "description", "desc") or ""
            reset = _parse_int(reg_elem.attrib.get("reset") or reg_elem.attrib.get("resetValue") or _child_text(reg_elem, "reset", "resetValue"))
            fields = _parse_sfr_fields(reg_elem, access)
            return RegisterDef(
                name=rname,
                peripheral=periph_name,
                address=addr,
                offset=off,
                size_bits=size_bits,
                access=access,
                reset_value=reset,
                description=desc,
                fields=fields,
            )

        def _walk_group(elem: ET.Element, parent_name: str = "", parent_base: int = 0) -> None:
            for child in elem:
                tag = _local_tag(child.tag).lower()
                if tag in ("module", "group", "peripheral", "unit", "cluster"):
                    gname = child.attrib.get("name") or _child_text(child, "name") or parent_name or "SFR"
                    gbase = _parse_int(
                        child.attrib.get("baseAddress")
                        or child.attrib.get("base")
                        or child.attrib.get("address")
                        or child.attrib.get("addr")
                        or _child_text(child, "baseAddress", "base"),
                        parent_base,
                    ) or parent_base
                    gdesc = child.attrib.get("description") or child.attrib.get("desc") or _child_text(child, "description") or ""
                    pdef = self.peripherals.setdefault(
                        gname,
                        PeripheralDef(name=gname, base_address=gbase, description=gdesc),
                    )
                    # Parse direct register children inside this group
                    has_regs = False
                    for sub in child:
                        stag = _local_tag(sub.tag).lower()
                        if stag in ("register", "sfr", "reg", "ioreg"):
                            rdef = _parse_register_elem(sub, gname, gbase)
                            if rdef:
                                pdef.registers[rdef.name] = rdef
                                has_regs = True
                        elif stag in ("registers", "sfrs"):
                            for r in sub:
                                if _local_tag(r.tag).lower() in ("register", "sfr", "reg", "ioreg"):
                                    rdef = _parse_register_elem(r, gname, gbase)
                                    if rdef:
                                        pdef.registers[rdef.name] = rdef
                                        has_regs = True
                        elif stag in ("module", "group", "unit", "cluster"):
                            _walk_group_single(sub, gname, gbase)
                    if not has_regs and not pdef.registers:
                        if gname in self.peripherals and not self.peripherals[gname].registers:
                            del self.peripherals[gname]
                elif tag in ("register", "sfr", "reg", "ioreg"):
                    gname = parent_name or "SFR"
                    pdef = self.peripherals.setdefault(
                        gname,
                        PeripheralDef(name=gname, base_address=parent_base),
                    )
                    rdef = _parse_register_elem(child, gname, parent_base)
                    if rdef:
                        pdef.registers[rdef.name] = rdef
                elif tag in ("modules", "groups", "peripherals", "registers", "sfrs", "device", "sfrfile", "ioregs"):
                    _walk_group(child, parent_name, parent_base)

        def _walk_group_single(child: ET.Element, parent_name: str, parent_base: int) -> None:
            gname = child.attrib.get("name") or _child_text(child, "name") or parent_name or "SFR"
            gbase = _parse_int(
                child.attrib.get("baseAddress")
                or child.attrib.get("base")
                or child.attrib.get("address")
                or _child_text(child, "baseAddress", "base"),
                parent_base,
            ) or parent_base
            gdesc = child.attrib.get("description") or _child_text(child, "description") or ""
            pdef = self.peripherals.setdefault(
                gname,
                PeripheralDef(name=gname, base_address=gbase, description=gdesc),
            )
            for sub in child:
                stag = _local_tag(sub.tag).lower()
                if stag in ("register", "sfr", "reg", "ioreg"):
                    rdef = _parse_register_elem(sub, gname, gbase)
                    if rdef:
                        pdef.registers[rdef.name] = rdef
                elif stag in ("registers", "sfrs"):
                    for r in sub:
                        if _local_tag(r.tag).lower() in ("register", "sfr", "reg", "ioreg"):
                            rdef = _parse_register_elem(r, gname, gbase)
                            if rdef:
                                pdef.registers[rdef.name] = rdef
                elif stag in ("module", "group", "unit", "cluster"):
                    _walk_group_single(sub, gname, gbase)
            if not pdef.registers and gname in self.peripherals:
                del self.peripherals[gname]

        _walk_group(root)

    def _load_json(self, fp: Path) -> None:
        data = json.loads(fp.read_text(encoding="utf-8"))
        periphs = data.get("peripherals", data)
        if not isinstance(periphs, dict):
            raise RegisterDatabaseError(f"Invalid JSON register format in {fp}")
        for pname, pdata in periphs.items():
            base = _parse_int(pdata.get("base_address", 0), 0) or 0
            pdesc = str(pdata.get("description", ""))
            regs: dict[str, RegisterDef] = {}
            for rname, rdata in (pdata.get("registers") or {}).items():
                off = _parse_int(rdata.get("offset", 0), 0) or 0
                addr = _parse_int(rdata.get("address"), base + off)
                if addr is None:
                    addr = base + off
                fields: list[BitFieldDef] = []
                for fdata in rdata.get("fields", []):
                    enums = {
                        int(k, 0) if isinstance(k, str) else int(k): str(v)
                        for k, v in (fdata.get("enumerated_values") or {}).items()
                    }
                    fields.append(
                        BitFieldDef(
                            name=fdata["name"],
                            bit_offset=int(fdata["bit_offset"]),
                            bit_width=int(fdata.get("bit_width", 1)),
                            access=str(fdata.get("access", "read-write")),
                            description=str(fdata.get("description", "")),
                            enumerated_values=enums,
                        )
                    )
                regs[rname] = RegisterDef(
                    name=rname,
                    peripheral=pname,
                    address=addr,
                    offset=off,
                    size_bits=int(rdata.get("size_bits", 32)),
                    access=str(rdata.get("access", "read-write")),
                    reset_value=_parse_int(rdata.get("reset_value")),
                    description=str(rdata.get("description", "")),
                    fields=fields,
                )
            self.peripherals[pname] = PeripheralDef(
                name=pname, base_address=base, description=pdesc, registers=regs
            )

    def _find_peripheral(self, name: str) -> PeripheralDef | None:
        if name in self.peripherals:
            return self.peripherals[name]
        low = name.lower()
        for k, v in self.peripherals.items():
            if k.lower() == low:
                return v
        if not low.startswith("r_"):
            prefixed = f"r_{low}"
            for k, v in self.peripherals.items():
                if k.lower() == prefixed:
                    return v
        return None

    def list_peripherals(self, filter_str: str | None = None) -> list[dict[str, Any]]:
        flt = filter_str.lower() if filter_str else None
        out: list[dict[str, Any]] = []
        for p in sorted(self.peripherals.values(), key=lambda x: x.name):
            if flt and flt not in p.name.lower() and flt not in p.description.lower():
                continue
            out.append(
                {
                    "name": p.name,
                    "base_address": hex(p.base_address),
                    "register_count": len(p.registers),
                    "description": p.description,
                }
            )
        return out

    def get_peripheral(self, name: str) -> PeripheralDef:
        p = self._find_peripheral(name)
        if not p:
            suggestions = difflib.get_close_matches(name, list(self.peripherals.keys()), n=5)
            hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
            raise RegisterDatabaseError(f"Peripheral '{name}' not found.{hint}")
        return p

    def get_register(self, peripheral: str, register: str) -> RegisterDef:
        p = self.get_peripheral(peripheral)
        if register in p.registers:
            return p.registers[register]
        low = register.lower()
        for k, v in p.registers.items():
            if k.lower() == low:
                return v
        norm = low.replace("[", "").replace("]", "")
        for k, v in p.registers.items():
            if k.lower().replace("[", "").replace("]", "") == norm:
                return v
        suggestions = difflib.get_close_matches(register, list(p.registers.keys()), n=5)
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        raise RegisterDatabaseError(f"Register '{register}' not found in peripheral '{p.name}'.{hint}")

    def decode_value(self, reg_def: RegisterDef, raw_value: int) -> dict[str, Any]:
        width = max(reg_def.size_bits, 8)
        raw_masked = raw_value & ((1 << width) - 1)
        hex_digits = width // 4
        decoded_fields: dict[str, Any] = {}
        for f in reg_def.fields:
            fval = (raw_masked >> f.bit_offset) & f.max_value
            entry: dict[str, Any] = {
                "value": fval,
                "hex": hex(fval),
                "bits": f"[{f.bit_offset + f.bit_width - 1}:{f.bit_offset}]" if f.bit_width > 1 else f"[{f.bit_offset}]",
            }
            if fval in f.enumerated_values:
                entry["enum"] = f.enumerated_values[fval]
            if f.description:
                entry["description"] = f.description
            decoded_fields[f.name] = entry

        return {
            "peripheral": reg_def.peripheral,
            "register": reg_def.name,
            "address": hex(reg_def.address),
            "size_bits": reg_def.size_bits,
            "raw_value": raw_masked,
            "hex": f"0x{raw_masked:0{hex_digits}X}",
            "binary": f"0b{raw_masked:0{width}b}",
            "fields": decoded_fields,
        }

    def encode_bitfields(
        self,
        reg_def: RegisterDef,
        base_value: int,
        bitfields: dict[str, int | str],
    ) -> int:
        width = max(reg_def.size_bits, 8)
        result = base_value & ((1 << width) - 1)
        field_map = {f.name.lower(): f for f in reg_def.fields}

        for fname, raw_in in bitfields.items():
            f = field_map.get(fname.lower())
            if not f:
                suggestions = difflib.get_close_matches(fname, [x.name for x in reg_def.fields], n=5)
                hint = f" Available: {', '.join(x.name for x in reg_def.fields)}" if reg_def.fields else ""
                if suggestions:
                    hint = f" Did you mean: {', '.join(suggestions)}?"
                raise RegisterDatabaseError(
                    f"Bitfield '{fname}' not found in {reg_def.peripheral}.{reg_def.name}.{hint}"
                )

            fval: int | None = None
            if isinstance(raw_in, int):
                fval = raw_in
            else:
                s = str(raw_in).strip()
                # Check enumerated value name first (case-insensitive)
                rev_enum = {v.lower(): k for k, v in f.enumerated_values.items()}
                if s.lower() in rev_enum:
                    fval = rev_enum[s.lower()]
                else:
                    fval = _parse_int(s)
            if fval is None:
                raise RegisterDatabaseError(
                    f"Invalid value '{raw_in}' for bitfield {f.name} (expected int or enum name)."
                )
            if not (0 <= fval <= f.max_value):
                raise RegisterDatabaseError(
                    f"Value {fval} out of range for bitfield {f.name} (width={f.bit_width}, max={f.max_value})."
                )
            result = (result & ~f.mask) | ((fval << f.bit_offset) & f.mask)

        return result
