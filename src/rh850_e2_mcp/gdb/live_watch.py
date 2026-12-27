"""Non-halting Live-Watch manager for reading global variables and memory while RH850 runs."""

from __future__ import annotations

import asyncio
import struct
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..exceptions import DebugError, GdbMiError
from .mi_client import escape_mi_string
from .mi_parser import normalize_gdb_int

if TYPE_CHECKING:
    from .session_manager import DebugSessionManager

_TYPE_TO_STRUCT: dict[str, tuple[str, int]] = {
    "uint8_t": ("<B", 1),
    "unsigned char": ("<B", 1),
    "u8": ("<B", 1),
    "int8_t": ("<b", 1),
    "signed char": ("<b", 1),
    "char": ("<b", 1),
    "i8": ("<b", 1),
    "bool": ("<?", 1),
    "_bool": ("<?", 1),
    "uint16_t": ("<H", 2),
    "unsigned short": ("<H", 2),
    "u16": ("<H", 2),
    "int16_t": ("<h", 2),
    "short": ("<h", 2),
    "i16": ("<h", 2),
    "uint32_t": ("<I", 4),
    "unsigned int": ("<I", 4),
    "unsigned long": ("<I", 4),
    "u32": ("<I", 4),
    "int32_t": ("<i", 4),
    "int": ("<i", 4),
    "long": ("<i", 4),
    "i32": ("<i", 4),
    "uint64_t": ("<Q", 8),
    "unsigned long long": ("<Q", 8),
    "u64": ("<Q", 8),
    "int64_t": ("<q", 8),
    "long long": ("<q", 8),
    "i64": ("<q", 8),
    "float": ("<f", 4),
    "f32": ("<f", 4),
    "double": ("<d", 8),
    "f64": ("<d", 8),
    "ptr": ("<I", 4),
    "pointer": ("<I", 4),
}


def _resolve_struct_format(c_type: str, size: int | None = None) -> tuple[str | None, int]:
    t_norm = " ".join(c_type.lower().replace("volatile", "").replace("const", "").split())
    if t_norm.endswith("*"):
        return "<I", 4
    if t_norm in _TYPE_TO_STRUCT:
        return _TYPE_TO_STRUCT[t_norm]
    if size == 1:
        return "<B", 1
    if size == 2:
        return "<H", 2
    if size == 4:
        return "<I", 4
    if size == 8:
        return "<Q", 8
    return None, size or 4


def _decode_bytes(data: bytes, fmt: str | None) -> Any:
    if fmt is None:
        return data.hex()
    try:
        unpacked = struct.unpack(fmt, data)[0]
        if isinstance(unpacked, float):
            return round(unpacked, 7)
        return unpacked
    except struct.error:
        return data.hex()


@dataclass
class LiveWatchItem:
    """Tracked Live-Watch variable or raw memory location."""

    name: str
    expression: str
    address: int
    size: int
    c_type: str
    struct_format: str | None
    core: str
    last_value: Any = None
    last_raw_hex: str | None = None
    last_timestamp_ms: float | None = None
    read_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "expression": self.expression,
            "address": hex(self.address),
            "size": self.size,
            "type": self.c_type,
            "core": self.core,
            "last_value": self.last_value,
            "last_raw_hex": self.last_raw_hex,
            "last_timestamp_ms": self.last_timestamp_ms,
            "read_count": self.read_count,
        }


class LiveWatchManager:
    """Manages non-halting variable/memory live watching across RH850 cores."""

    def __init__(self) -> None:
        self.items: dict[str, LiveWatchItem] = {}

    async def add(
        self,
        session: DebugSessionManager,
        expression: str,
        *,
        name: str | None = None,
        type_hint: str | None = None,
        address: int | None = None,
        size: int | None = None,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Register a global variable or memory address for non-halting reads."""
        cs = await session.resolve_core(core)
        watch_name = name or expression.strip()
        resolved_addr = address
        resolved_size = size
        resolved_type = type_hint or "uint32_t"

        # If address not provided, resolve via GDB (or ELF symbol fallback if running)
        if resolved_addr is None:
            try:
                addr_expr = escape_mi_string(f"&({expression})")
                res = await cs.gdb.send_mi(f'-data-evaluate-expression "{addr_expr}"', check=True)
                resolved_addr = normalize_gdb_int(res.payload.get("value"))
            except GdbMiError:
                resolved_addr = None

        if resolved_addr is None:
            # Try ELF symbol lookup if available
            elf_path = cs.elf_path or (session.project_config.elf_path if session.project_config else None)
            if elf_path:
                from ..parsers.elf_map_parser import inspect_elf_binary

                try:
                    report = inspect_elf_binary(elf_path, symbol_filter=expression, limit=20)
                    for sym in report.symbols:
                        if sym.name == expression or sym.name == f"_{expression}":
                            resolved_addr = sym.address
                            if resolved_size is None and sym.size > 0:
                                resolved_size = sym.size
                            break
                except Exception:
                    pass

        if resolved_addr is None:
            raise DebugError(
                f"Cannot resolve address for '{expression}'. Provide explicit address= or halt target to evaluate '&({expression})'."
            )

        if not type_hint:
            try:
                wt = await cs.gdb.send_cli(f"whatis {expression}", check=False)
                if wt.ok and "type =" in wt.console_output:
                    resolved_type = wt.console_output.split("type =", 1)[1].strip().splitlines()[0]
            except GdbMiError:
                pass

        if resolved_size is None:
            try:
                sz_expr = escape_mi_string(f"sizeof({expression})")
                sz_res = await cs.gdb.send_mi(f'-data-evaluate-expression "{sz_expr}"', check=False)
                if sz_res.ok:
                    parsed_sz = normalize_gdb_int(sz_res.payload.get("value"))
                    if parsed_sz and parsed_sz > 0:
                        resolved_size = parsed_sz
            except GdbMiError:
                pass

        fmt, default_size = _resolve_struct_format(resolved_type, resolved_size)
        final_size = resolved_size if resolved_size is not None else default_size
        if fmt is not None and struct.calcsize(fmt) != final_size:
            fmt, _ = _resolve_struct_format("raw", final_size)

        item = LiveWatchItem(
            name=watch_name,
            expression=expression,
            address=resolved_addr,
            size=final_size,
            c_type=resolved_type,
            struct_format=fmt,
            core=cs.core_name,
        )
        self.items[watch_name] = item
        return item.to_dict()

    def remove(self, name: str | None = None) -> dict[str, Any]:
        """Remove one live-watch entry or clear all when name is None/'*'."""
        if name is None or name == "*":
            count = len(self.items)
            self.items.clear()
            return {"removed_count": count, "remaining": 0}
        if name not in self.items:
            raise DebugError(f"Live-watch item '{name}' not found. Active: {list(self.items.keys())}")
        del self.items[name]
        return {"removed": name, "remaining": len(self.items)}

    async def read(
        self,
        session: DebugSessionManager,
        *,
        names: list[str] | None = None,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Read tracked items without stopping the CPU (optional brief halt fallback)."""
        targets = [self.items[n] for n in names] if names else list(self.items.values())
        if not targets:
            return {"items": {}, "timestamp_ms": time.time() * 1000.0}

        now_ms = time.time() * 1000.0
        results: dict[str, Any] = {}

        for item in targets:
            cs = await session.resolve_core(core or item.core)
            method = "live_read"
            was_running = cs.gdb.state == "running"
            try:
                data = await cs.gdb.read_memory_bytes(item.address, item.size)
            except GdbMiError as exc:
                if allow_brief_halt and was_running:
                    method = "brief_halt"
                    await cs.gdb.interrupt(timeout=3.0)
                    try:
                        data = await cs.gdb.read_memory_bytes(item.address, item.size)
                    finally:
                        await cs.gdb.send_mi("-exec-continue", check=False)
                else:
                    results[item.name] = {
                        "error": str(exc),
                        "address": hex(item.address),
                        "hint": "Target may disallow non-halting reads in all-stop mode; enable non_stop or pass allow_brief_halt=True.",
                    }
                    continue

            val = _decode_bytes(data, item.struct_format)
            prev_val = item.last_value
            changed = prev_val is not None and val != prev_val
            delta = None
            if (
                prev_val is not None
                and isinstance(val, (int, float))
                and isinstance(prev_val, (int, float))
                and not isinstance(val, bool)
            ):
                delta = val - prev_val

            raw_hex = data.hex()
            item.last_value = val
            item.last_raw_hex = raw_hex
            item.last_timestamp_ms = now_ms
            item.read_count += 1

            entry: dict[str, Any] = {
                "value": val,
                "raw_hex": raw_hex,
                "address": hex(item.address),
                "type": item.c_type,
                "changed": changed,
                "method": method,
                "timestamp_ms": now_ms,
            }
            if delta is not None:
                entry["delta"] = delta
            results[item.name] = entry

        return {"items": results, "timestamp_ms": now_ms}

    async def sample(
        self,
        session: DebugSessionManager,
        *,
        names: list[str] | None = None,
        duration_ms: int = 1000,
        interval_ms: int = 100,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Poll live-watch items periodically and compute time-series statistics."""
        interval_s = max(interval_ms, 10) / 1000.0
        deadline = time.monotonic() + max(duration_ms, 0) / 1000.0
        series: dict[str, list[dict[str, Any]]] = {}
        start_ms = time.time() * 1000.0

        while True:
            snap = await self.read(
                session,
                names=names,
                allow_brief_halt=allow_brief_halt,
                core=core,
            )
            rel_ms = round(snap["timestamp_ms"] - start_ms, 2)
            for k, v in snap["items"].items():
                series.setdefault(k, []).append({"t_ms": rel_ms, **v})
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(interval_s)

        stats: dict[str, Any] = {}
        for k, samples in series.items():
            nums = [
                s["value"]
                for s in samples
                if "value" in s and isinstance(s["value"], (int, float)) and not isinstance(s["value"], bool)
            ]
            changes = sum(1 for s in samples if s.get("changed"))
            st: dict[str, Any] = {"sample_count": len(samples), "changes": changes}
            if nums:
                st["min"] = min(nums)
                st["max"] = max(nums)
                st["mean"] = round(sum(nums) / len(nums), 4)
                st["first"] = nums[0]
                st["last"] = nums[-1]
            stats[k] = st

        return {"duration_ms": duration_ms, "interval_ms": interval_ms, "stats": stats, "series": series}

    async def wait_until(
        self,
        session: DebugSessionManager,
        *,
        name: str,
        operator: str,
        target_value: float | int | str | None = None,
        timeout_ms: int = 5000,
        interval_ms: int = 50,
        allow_brief_halt: bool = False,
        core: str | None = None,
    ) -> dict[str, Any]:
        """Poll a live-watch item until a condition holds (without halting the CPU)."""
        if name not in self.items:
            raise DebugError(f"Live-watch item '{name}' not found. Active: {list(self.items.keys())}")
        valid_ops = ("==", "!=", ">", ">=", "<", "<=", "bit_set", "bit_clear", "changed")
        if operator not in valid_ops:
            raise DebugError(f"Unsupported operator '{operator}'. Expected one of {valid_ops}.")

        interval_s = max(interval_ms, 10) / 1000.0
        start_mono = time.monotonic()
        deadline = start_mono + max(timeout_ms, 10) / 1000.0
        initial_val = self.items[name].last_value
        polls = 0
        last_val: Any = None

        while True:
            snap = await self.read(
                session,
                names=[name],
                allow_brief_halt=allow_brief_halt,
                core=core,
            )
            polls += 1
            entry = snap["items"].get(name, {})
            if "error" in entry:
                raise DebugError(f"Live-watch read failed while waiting on '{name}': {entry['error']}")
            val = entry["value"]
            last_val = val
            if polls == 1 and initial_val is None:
                initial_val = val

            matched = False
            if operator == "changed":
                matched = val != initial_val
            elif operator == "==":
                matched = val == target_value
            elif operator == "!=":
                matched = val != target_value
            elif operator == ">":
                matched = val > target_value  # type: ignore[operator]
            elif operator == ">=":
                matched = val >= target_value  # type: ignore[operator]
            elif operator == "<":
                matched = val < target_value  # type: ignore[operator]
            elif operator == "<=":
                matched = val <= target_value  # type: ignore[operator]
            elif operator == "bit_set":
                matched = bool(int(val) & (1 << int(target_value or 0)))
            elif operator == "bit_clear":
                matched = not bool(int(val) & (1 << int(target_value or 0)))

            if matched:
                return {
                    "matched": True,
                    "name": name,
                    "operator": operator,
                    "target_value": target_value,
                    "value": val,
                    "polls": polls,
                    "elapsed_ms": round((time.monotonic() - start_mono) * 1000.0, 2),
                }

            if time.monotonic() >= deadline:
                return {
                    "matched": False,
                    "name": name,
                    "operator": operator,
                    "target_value": target_value,
                    "last_value": last_val,
                    "polls": polls,
                    "elapsed_ms": round((time.monotonic() - start_mono) * 1000.0, 2),
                }
            await asyncio.sleep(interval_s)
