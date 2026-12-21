"""Parser for Renesas FSP configuration.xml files (RH850 FSP / RA / RX)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from pydantic import BaseModel, Field


class FspModuleInfo(BaseModel):
    """Configured FSP driver/middleware/RTOS stack entry."""

    module_id: str
    display_name: str | None = None
    instance_name: str | None = None
    properties: dict[str, str] = Field(default_factory=dict)


class FspPinInfo(BaseModel):
    """Configured pin entry from FSP pin configuration."""

    pin_id: str
    function: str | None = None
    properties: dict[str, str] = Field(default_factory=dict)


class FspInterruptInfo(BaseModel):
    """Detected interrupt configuration entry."""

    source: str
    name: str
    value: str


class FspProjectSummary(BaseModel):
    """Structured summary of a Renesas FSP configuration.xml."""

    path: str
    root_tag: str
    fsp_version: str | None = None
    device: str | None = None
    board: str | None = None
    toolchain: str | None = None
    toolchain_version: str | None = None
    cores: list[str] = Field(default_factory=list)
    bsp_properties: dict[str, str] = Field(default_factory=dict)
    clocks: dict[str, str] = Field(default_factory=dict)
    pins: list[FspPinInfo] = Field(default_factory=list)
    modules: list[FspModuleInfo] = Field(default_factory=list)
    interrupts: list[FspInterruptInfo] = Field(default_factory=list)
    summary_text: str = ""


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _collect_props(elem: ET.Element) -> dict[str, str]:
    props: dict[str, str] = {}
    for child in elem.iter():
        t = _local_tag(child.tag).lower()
        if t in ("property", "setting", "config"):
            key = child.attrib.get("id") or child.attrib.get("name") or ""
            val = child.attrib.get("value")
            if val is None:
                val = (child.text or "").strip()
            if key and val != "":
                props[key] = val
    return props


def parse_fsp_configuration_xml(path: str | Path) -> FspProjectSummary:
    """Parse a Renesas RH850 FSP (or RA/RX FSP) configuration.xml file."""
    xml_path = Path(path).expanduser().resolve()
    tree = ET.parse(xml_path)
    root = tree.getroot()
    root_tag = _local_tag(root.tag)

    summary = FspProjectSummary(path=str(xml_path), root_tag=root_tag)
    summary.fsp_version = root.attrib.get("version") or root.attrib.get("fspVersion")

    seen_cores: set[str] = set()

    for section in root:
        stag = _local_tag(section.tag).lower()

        if "generalsettings" in stag or "general" in stag:
            props = _collect_props(section)
            for k, v in props.items():
                kl = k.lower()
                if "board" in kl and not summary.board:
                    summary.board = v
                elif "device" in kl and not summary.device:
                    summary.device = v
                elif ("toolchain" in kl or "compiler" in kl) and "version" not in kl:
                    summary.toolchain = v
                elif "toolchain" in kl and "version" in kl:
                    summary.toolchain_version = v
                elif "fsp" in kl and "version" in kl and not summary.fsp_version:
                    summary.fsp_version = v
                elif "core" in kl:
                    for c in v.replace(";", ",").split(","):
                        c = c.strip()
                        if c and c not in seen_cores:
                            seen_cores.add(c)
                            summary.cores.append(c)
            # Also check direct child text tags (e.g. <option id="board" value="..."/>)
            for child in section:
                ctag = _local_tag(child.tag).lower()
                if ctag == "option":
                    oid = child.attrib.get("id", "").lower()
                    oval = child.attrib.get("value", "")
                    if "board" in oid and not summary.board:
                        summary.board = oval
                    elif "device" in oid and not summary.device:
                        summary.device = oval
                    elif "toolchain" in oid and not summary.toolchain:
                        summary.toolchain = oval

        elif "bsp" in stag:
            props = _collect_props(section)
            summary.bsp_properties.update(props)
            for k, v in props.items():
                kl = k.lower()
                if "device" in kl and not summary.device:
                    summary.device = v
                if "core" in kl and v.upper().startswith(("PE", "CPU", "CORE")):
                    if v not in seen_cores:
                        seen_cores.add(v)
                        summary.cores.append(v)

        elif "clock" in stag:
            for child in section.iter():
                ctag = _local_tag(child.tag).lower()
                if ctag in ("node", "property", "clock"):
                    cid = child.attrib.get("id") or child.attrib.get("name") or ""
                    cval = child.attrib.get("value") or ""
                    if cid and cval != "":
                        summary.clocks[cid] = cval

        elif "pin" in stag:
            for child in section.iter():
                ctag = _local_tag(child.tag).lower()
                if ctag in ("configsetting", "pin", "pinconfig"):
                    pid = (
                        child.attrib.get("configurationId")
                        or child.attrib.get("id")
                        or child.attrib.get("name")
                        or ""
                    )
                    if not pid:
                        continue
                    alt = child.attrib.get("altId") or child.attrib.get("function") or child.attrib.get("mode")
                    p_props = {
                        k: v
                        for k, v in child.attrib.items()
                        if k not in ("configurationId", "id", "name", "altId", "function")
                    }
                    summary.pins.append(FspPinInfo(pin_id=pid, function=alt, properties=p_props))

        elif "module" in stag or "stack" in stag:
            for child in section.iter():
                ctag = _local_tag(child.tag).lower()
                if ctag in ("config", "module", "instance"):
                    mid = child.attrib.get("id") or child.attrib.get("moduleId") or ""
                    if not mid:
                        continue
                    # Skip nested property-only <config> elements without a module-like id
                    props: dict[str, str] = {}
                    for pchild in child:
                        ptag = _local_tag(pchild.tag).lower()
                        if ptag == "property":
                            pk = pchild.attrib.get("id") or pchild.attrib.get("name") or ""
                            pv = pchild.attrib.get("value") or ""
                            if pk and pv != "":
                                props[pk] = pv
                    if not props and ctag == "config":
                        continue
                    inst_name = None
                    disp_name = child.attrib.get("name") or child.attrib.get("displayName")
                    for pk, pv in props.items():
                        pkl = pk.lower()
                        if pkl.endswith(".name") or pkl == "name":
                            inst_name = pv
                        if any(tok in pkl for tok in ("ipl", "priority", "isr", "interrupt", "callback")):
                            summary.interrupts.append(
                                FspInterruptInfo(source=inst_name or mid, name=pk, value=pv)
                            )
                    summary.modules.append(
                        FspModuleInfo(
                            module_id=mid,
                            display_name=disp_name,
                            instance_name=inst_name,
                            properties=props,
                        )
                    )

        elif "icu" in stag or "interrupt" in stag:
            props = _collect_props(section)
            for k, v in props.items():
                summary.interrupts.append(FspInterruptInfo(source=stag, name=k, value=v))

    # Extract stack/heap quick overview for summary text
    stack_entries = [
        f"{k}={v}"
        for k, v in summary.bsp_properties.items()
        if "stack" in k.lower() or "heap" in k.lower()
    ][:6]

    lines = [
        f"FSP Project: {xml_path.name} (root={root_tag})",
        f"  Device: {summary.device or 'unknown'} | Board: {summary.board or 'unknown'}",
        f"  Toolchain: {summary.toolchain or 'unknown'} {summary.toolchain_version or ''}".rstrip(),
        f"  Cores: {', '.join(summary.cores) if summary.cores else 'unspecified'}",
        f"  Clocks: {len(summary.clocks)} entries | Pins: {len(summary.pins)} | Modules: {len(summary.modules)} | Interrupts: {len(summary.interrupts)}",
    ]
    if stack_entries:
        lines.append(f"  Stack/Heap: {', '.join(stack_entries)}")
    summary.summary_text = "\n".join(lines)
    return summary
