"""Pure-Python recursive-descent GDB/MI2 & MI3 parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class MiRecord:
    """Single parsed GDB/MI output record."""

    record_type: str  # result, exec, status, notify, console, target, log, prompt, raw
    token: int | None = None
    message: str = ""
    payload: dict[str, Any] | list[Any] | str | None = None
    raw: str = ""


@dataclass
class MiCommandResult:
    """Aggregated response for a single token-correlated MI command."""

    token: int
    command: str
    status: str  # done, running, connected, error, exit
    payload: dict[str, Any] = field(default_factory=dict)
    console_output: str = ""
    target_output: str = ""
    log_output: str = ""
    raw_records: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != "error"

    @property
    def error_message(self) -> str:
        if isinstance(self.payload, dict) and "msg" in self.payload:
            return str(self.payload["msg"])
        return self.console_output.strip() or self.log_output.strip() or f"GDB error ({self.status})"


class _MiScanner:
    """Recursive-descent parser for GDB/MI values, tuples, and result lists."""

    def __init__(self, text: str, pos: int = 0) -> None:
        self.text = text
        self.pos = pos
        self.n = len(text)

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.text[self.pos] in " \t":
            self.pos += 1

    def parse_c_string(self) -> str:
        if self.pos >= self.n or self.text[self.pos] != '"':
            return ""
        self.pos += 1
        out: list[str] = []
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch == '"':
                self.pos += 1
                break
            if ch == "\\" and self.pos + 1 < self.n:
                self.pos += 1
                esc = self.text[self.pos]
                if esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc == "\\":
                    out.append("\\")
                elif esc == '"':
                    out.append('"')
                elif esc == "'":
                    out.append("'")
                elif esc in "01234567":
                    oct_digits = esc
                    for _ in range(2):
                        if self.pos + 1 < self.n and self.text[self.pos + 1] in "01234567":
                            self.pos += 1
                            oct_digits += self.text[self.pos]
                        else:
                            break
                    out.append(chr(int(oct_digits, 8)))
                else:
                    out.append(esc)
                self.pos += 1
            else:
                out.append(ch)
                self.pos += 1
        return "".join(out)

    def parse_key(self) -> str:
        start = self.pos
        while self.pos < self.n and self.text[self.pos] not in "=,]} \t\r\n":
            self.pos += 1
        return self.text[start : self.pos]

    def parse_value(self) -> Any:
        self._skip_ws()
        if self.pos >= self.n:
            return ""
        ch = self.text[self.pos]
        if ch == '"':
            return self.parse_c_string()
        if ch == "{":
            return self.parse_tuple()
        if ch == "[":
            return self.parse_list()
        # Fallback bare value
        start = self.pos
        while self.pos < self.n and self.text[self.pos] not in ",}] \t\r\n":
            self.pos += 1
        return self.text[start : self.pos]

    def parse_result_into_dict(self, dest: dict[str, Any]) -> None:
        key = self.parse_key()
        self._skip_ws()
        if self.pos < self.n and self.text[self.pos] == "=":
            self.pos += 1
            val = self.parse_value()
        else:
            val = ""
        if not key:
            return
        if key in dest:
            existing = dest[key]
            if isinstance(existing, list):
                existing.append(val)
            else:
                dest[key] = [existing, val]
        else:
            dest[key] = val

    def parse_tuple(self) -> dict[str, Any]:
        # Skip '{'
        self.pos += 1
        result: dict[str, Any] = {}
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            if self.text[self.pos] == "}":
                self.pos += 1
                break
            self.parse_result_into_dict(result)
            self._skip_ws()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
        return result

    def parse_list(self) -> list[Any]:
        # Skip '['
        self.pos += 1
        items: list[Any] = []
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            if self.text[self.pos] == "]":
                self.pos += 1
                break
            # Distinguish value-list ([{...},"a"]) vs result-list ([frame={...},frame={...}])
            ch = self.text[self.pos]
            if ch in ('"', "{", "["):
                items.append(self.parse_value())
            else:
                key = self.parse_key()
                self._skip_ws()
                if self.pos < self.n and self.text[self.pos] == "=":
                    self.pos += 1
                    val = self.parse_value()
                    items.append({key: val})
                else:
                    items.append(key)
            self._skip_ws()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
        return items

    def parse_results(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            if self.text[self.pos] == ",":
                self.pos += 1
                continue
            self.parse_result_into_dict(result)
            self._skip_ws()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1
            else:
                break
        return result


def parse_mi_line(line: str) -> MiRecord:
    """Parse a single line of GDB/MI output into an MiRecord."""
    raw = line.rstrip("\r\n")
    if not raw:
        return MiRecord(record_type="raw", raw=raw)
    if raw == "(gdb)" or raw == "(gdb) ":
        return MiRecord(record_type="prompt", message="(gdb)", raw=raw)

    pos = 0
    n = len(raw)
    while pos < n and raw[pos].isdigit():
        pos += 1
    token = int(raw[:pos]) if pos > 0 else None

    if pos >= n:
        return MiRecord(record_type="raw", token=token, raw=raw)

    prefix = raw[pos]
    pos += 1

    # Stream records
    if prefix in ("~", "@", "&"):
        stype = {"~": "console", "@": "target", "&": "log"}[prefix]
        scanner = _MiScanner(raw, pos)
        text = scanner.parse_c_string() if pos < n and raw[pos] == '"' else raw[pos:]
        return MiRecord(record_type=stype, token=token, message=text, payload=text, raw=raw)

    # Result and async records
    rtype_map = {"^": "result", "*": "exec", "+": "status", "=": "notify"}
    if prefix in rtype_map:
        rtype = rtype_map[prefix]
        comma_idx = raw.find(",", pos)
        if comma_idx == -1:
            msg_class = raw[pos:].strip()
            payload: dict[str, Any] = {}
        else:
            msg_class = raw[pos:comma_idx].strip()
            scanner = _MiScanner(raw, comma_idx + 1)
            payload = scanner.parse_results()
        return MiRecord(record_type=rtype, token=token, message=msg_class, payload=payload, raw=raw)

    return MiRecord(record_type="raw", token=token, message=raw, raw=raw)


def extract_list(payload: Any, key: str) -> list[Any]:
    """Safely extract a list from an MI payload dict, wrapping single items if needed."""
    if not isinstance(payload, dict) or key not in payload:
        return []
    val = payload[key]
    if isinstance(val, list):
        return val
    return [val]


def unwrap_mi_items(items: list[Any], wrapper_key: str) -> list[dict[str, Any]]:
    """Unwrap MI result-list items like [{'frame': {...}}, {'frame': {...}}] -> [{...}, {...}]."""
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and wrapper_key in item and isinstance(item[wrapper_key], dict):
            out.append(item[wrapper_key])
        elif isinstance(item, dict):
            out.append(item)
    return out


def normalize_gdb_int(val: Any) -> int | None:
    """Parse integer values returned by GDB (hex, decimal, octal, or annotated strings)."""
    if val is None:
        return None
    if isinstance(val, int):
        return val
    s = str(val).strip()
    if not s:
        return None
    # Strip trailing annotations like "0x1000 <main>" or "42 '*'"
    first = s.split()[0].rstrip(",")
    try:
        return int(first, 0)
    except ValueError:
        try:
            return int(first, 16)
        except ValueError:
            return None
