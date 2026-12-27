"""Tests for CC-RH build diagnostics, converter wrapper, and parallel UART serial monitor."""

from __future__ import annotations

import stat
import sys
import threading
import time
from pathlib import Path

from rh850_e2_mcp.build.builder import (
    build_rh850_project,
    convert_ccrh_abs_to_x,
    parse_ccrh_diagnostics,
)
from rh850_e2_mcp.config import BuildConfig
from rh850_e2_mcp.serial.monitor import SerialMonitorManager


def test_parse_ccrh_diagnostics():
    sample = """
src/main.c(42):E0520020:identifier "foo" is undefined
src/main.c(18):W0520177:variable "x" was declared but never referenced
E0562310:Undefined external symbol "_bar" referenced in "main.obj"
F0563100:Section address overflow out of range : ".text"
src/util.c:9:3: warning: unused parameter 'p'
"""
    diags = parse_ccrh_diagnostics(sample)
    assert len(diags) == 5
    assert diags[0].severity == "error"
    assert diags[0].code == "E0520020"
    assert diags[0].file == "src/main.c"
    assert diags[0].line == 42
    assert diags[1].severity == "warning"
    assert diags[2].code == "E0562310"
    assert diags[3].severity == "fatal"
    assert diags[4].severity == "warning"


def test_build_and_auto_convert_abs(tmp_path: Path):
    proj = tmp_path / "app"
    proj.mkdir()
    out_dir = proj / "build"
    out_dir.mkdir()

    # Mock renesas_cc_converter script that copies .abs to .x
    conv = tmp_path / "mock_converter"
    conv.write_text(
        f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
src = args[args.index("-e") + 1]
dst = args[args.index("-o") + 1]
shutil.copyfile(src, dst)
print("Converted OK:", src, "->", dst)
""",
        encoding="utf-8",
    )
    conv.chmod(conv.stat().st_mode | stat.S_IEXEC)

    # Test direct conversion helper
    abs_file = out_dir / "fw.abs"
    abs_file.write_bytes(b"MOCKABS")
    conv_res = convert_ccrh_abs_to_x(abs_file, converter_path=str(conv))
    assert conv_res.success is True
    assert Path(conv_res.output_path).exists()
    Path(conv_res.output_path).unlink()

    # Test custom build producing .abs with auto-conversion to .x
    bcfg = BuildConfig(
        project_dir=str(proj),
        build_dir=str(out_dir),
        build_system="custom",
        custom_command=f'{sys.executable} -c "from pathlib import Path; Path(\'build/fw.abs\').write_bytes(b\'ABS2\'); print(\'src/a.c(3):W0520177:unused\')"',
        converter_path=str(conv),
        auto_convert_abs=True,
    )
    bres = build_rh850_project(bcfg)
    assert bres.success is True
    assert bres.converted_from_abs is True
    assert bres.artifact_path is not None and bres.artifact_path.endswith("fw.x")
    assert bres.warning_count == 1
    assert bres.error_count == 0


def test_e2studio_build_reads_eclipse_project_and_config(tmp_path: Path):
    proj_dir = tmp_path / "freertos_timeslicing_ep" / "e2studio"
    proj_dir.mkdir(parents=True)
    (proj_dir / ".project").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<projectDescription>
  <name>freertos_timeslicing_ep</name>
</projectDescription>
""",
        encoding="utf-8",
    )
    (proj_dir / ".cproject").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<cproject>
  <cconfiguration>
    <configuration name="Release"/>
  </cconfiguration>
  <cconfiguration>
    <configuration name="Debug"/>
  </cconfiguration>
</cproject>
""",
        encoding="utf-8",
    )
    out_dir = proj_dir / "Debug"
    out_dir.mkdir()
    (out_dir / "freertos_timeslicing_ep.x").write_bytes(b"\x7fELF")

    args_log = tmp_path / "e2studioc_args.txt"
    mock_e2c = tmp_path / "mock_e2studioc"
    mock_e2c.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
Path({str(args_log)!r}).write_text("\\n".join(sys.argv[1:]), encoding="utf-8")
""",
        encoding="utf-8",
    )
    mock_e2c.chmod(mock_e2c.stat().st_mode | stat.S_IEXEC)

    bcfg = BuildConfig(
        project_dir=str(proj_dir),
        build_system="auto",
        e2studioc_path=str(mock_e2c),
    )
    res = build_rh850_project(bcfg)
    assert res.success is True
    assert res.build_system == "e2studio"
    recorded = args_log.read_text(encoding="utf-8").splitlines()
    assert "-build" in recorded
    assert "freertos_timeslicing_ep/Debug" in recorded
    assert res.artifact_path is not None and res.artifact_path.endswith("freertos_timeslicing_ep.x")


class _FakeSerial:
    """In-memory pyserial double for deterministic UART monitor testing."""

    def __init__(self, **_kwargs):
        self._lock = threading.Lock()
        self._rx = bytearray()
        self.tx = bytearray()
        self._closed = False

    def push_rx(self, data: bytes) -> None:
        with self._lock:
            self._rx.extend(data)

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._rx)

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if self._closed:
                raise OSError("port closed")
            if not self._rx:
                data = b""
            else:
                data = bytes(self._rx[:size])
                del self._rx[:size]
        if not data:
            time.sleep(0.02)
        return data

    def write(self, data: bytes) -> int:
        self.tx.extend(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True


async def test_serial_monitor_incremental_write_and_wait_for():
    mgr = SerialMonitorManager()
    created: list[_FakeSerial] = []

    def factory(**kw):
        obj = _FakeSerial(**kw)
        created.append(obj)
        return obj

    try:
        info = mgr.open_port("COM_TEST", baudrate=115200, name="uart0", serial_factory=factory)
        assert info["status"] == "open"
        fake = created[0]

        fake.push_rx(b"BOOT v1.0\r\n")
        time.sleep(0.08)

        r1 = mgr.read("uart0")
        assert r1["count"] == 1
        assert r1["lines"][0]["text"] == "BOOT v1.0"
        cursor = r1["latest_seq"]

        # Write text & hex
        mgr.write("uart0", "AT+INFO", append_newline=True)
        assert b"AT+INFO\r\n" in fake.tx
        mgr.write("uart0", "DE AD BE EF", hex_mode=True)
        assert bytes.fromhex("DEADBEEF") in fake.tx

        # Push delayed line & wait_for asynchronously
        def _delayed():
            time.sleep(0.08)
            fake.push_rx(b"diag: ok\r\nREADY code=0\r\n")

        threading.Thread(target=_delayed, daemon=True).start()
        hit = await mgr.wait_for("uart0", r"READY code=\d+", timeout_sec=2.0, since_seq=cursor)
        assert hit["matched"] is True
        assert hit["match_line"]["text"] == "READY code=0"
        assert len(hit["lines"]) == 2

        # Incremental read from previous cursor
        r2 = mgr.read("uart0", since_seq=cursor)
        assert [ln["text"] for ln in r2["lines"]] == ["diag: ok", "READY code=0"]
    finally:
        mgr.close_all()
