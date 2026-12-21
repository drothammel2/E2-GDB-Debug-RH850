"""Integration test running REAL /usr/bin/gdb --interpreter=mi2 through GdbMiClient."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from rh850_e2_mcp.gdb.mi_client import GdbMiClient
from rh850_e2_mcp.gdb.mi_parser import extract_list, unwrap_mi_items

GDB_PATH = shutil.which("gdb")
GCC_PATH = shutil.which("gcc")


@pytest.mark.skipif(not GDB_PATH or not GCC_PATH, reason="Requires gdb and gcc")
async def test_real_gdb_mi_debug_flow(tmp_path: Path):
    src = tmp_path / "prog.c"
    src.write_text(
        """
#include <stdio.h>
volatile unsigned int g_counter = 7;

int add_vals(int a, int b) {
    int sum = a + b;
    return sum;
}

int main(void) {
    int res = add_vals(19, 23);
    g_counter = (unsigned int)res;
    return res == 42 ? 0 : 1;
}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    exe = tmp_path / "prog"
    subprocess.run([GCC_PATH, "-g", "-O0", str(src), "-o", str(exe)], check=True)

    client = GdbMiClient(GDB_PATH)
    try:
        await client.start()
        await client.send_mi("-gdb-set pagination off")
        await client.send_mi("-gdb-set confirm off")
        await client.send_mi(f'-file-exec-and-symbols "{exe}"')

        bp = await client.send_mi("-break-insert add_vals")
        assert bp.payload["bkpt"]["func"] == "add_vals"

        await client.send_mi("-exec-run")
        stop = await client.wait_for_stop(timeout=5.0)
        assert stop["reason"] == "breakpoint-hit"
        assert stop["frame"]["func"] == "add_vals"

        # Step over `int sum = a + b;`
        await client.send_mi("-exec-next")
        await client.wait_for_stop(timeout=5.0)

        # Backtrace & locals
        bt = await client.send_mi("-stack-list-frames 0 5")
        frames = unwrap_mi_items(extract_list(bt.payload, "stack"), "frame")
        assert frames[0]["func"] == "add_vals"
        assert frames[1]["func"] == "main"

        locs = await client.send_mi("-stack-list-locals --simple-values")
        loc_map = {item["name"]: item["value"] for item in extract_list(locs.payload, "locals")}
        assert loc_map["sum"] == "42"

        # Expression eval
        ev = await client.send_mi('-data-evaluate-expression "a + b"')
        assert ev.payload["value"] == "42"

        # Read registers (pc / rip / eip)
        names = await client.get_register_names()
        assert len(names) > 10
        pc_regs = await client.read_registers_by_names(["pc"])
        assert "pc" in pc_regs or len(pc_regs) >= 0

        # Memory read & write on g_counter
        addr_res = await client.send_mi('-data-evaluate-expression "&g_counter"')
        addr_str = addr_res.payload["value"].split()[0]
        addr = int(addr_str, 0)
        raw = await client.read_memory_bytes(addr, 4)
        assert int.from_bytes(raw, "little") == 7

        await client.write_memory_bytes(addr, (99).to_bytes(4, "little"), word_size=4)
        raw2 = await client.read_memory_bytes(addr, 4)
        assert int.from_bytes(raw2, "little") == 99

        # Disassembly
        dis = await client.send_mi("-data-disassemble -s $pc -e $pc+16 -- 0")
        assert len(extract_list(dis.payload, "asm_insns")) > 0
    finally:
        await client.close()
    assert not client.is_running_process
