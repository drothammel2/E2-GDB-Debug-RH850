"""Tests for GDB/MI2 & MI3 parser."""

from rh850_e2_mcp.gdb.mi_parser import (
    extract_list,
    normalize_gdb_int,
    parse_mi_line,
    unwrap_mi_items,
)


def test_parse_result_done_and_error():
    rec = parse_mi_line('42^done,value="0x00000220"')
    assert rec.record_type == "result"
    assert rec.token == 42
    assert rec.message == "done"
    assert rec.payload == {"value": "0x00000220"}

    err = parse_mi_line('7^error,msg="No symbol \\"foo\\" in current context."')
    assert err.record_type == "result"
    assert err.token == 7
    assert err.message == "error"
    assert err.payload == {"msg": 'No symbol "foo" in current context.'}


def test_parse_stream_and_escaped_c_strings():
    con = parse_mi_line('~"line1\\nline2\\t\\"quoted\\"\\\\end\\n"')
    assert con.record_type == "console"
    assert con.payload == 'line1\nline2\t"quoted"\\end\n'

    octal = parse_mi_line('@"\\101\\102"')
    assert octal.record_type == "target"
    assert octal.payload == "AB"

    log = parse_mi_line('&"warning: test\\n"')
    assert log.record_type == "log"
    assert log.payload == "warning: test\n"


def test_parse_duplicate_keys_in_result_lists():
    line = (
        '10^done,stack=['
        'frame={level="0",addr="0x220",func="main",file="main.c",line="12"},'
        'frame={level="1",addr="0x200",func="Reset_Handler",file="cstart.c",line="5"}'
        "]"
    )
    rec = parse_mi_line(line)
    frames = unwrap_mi_items(extract_list(rec.payload, "stack"), "frame")
    assert len(frames) == 2
    assert frames[0]["func"] == "main"
    assert frames[1]["func"] == "Reset_Handler"


def test_parse_breakpoint_table_and_async_records():
    bp_line = (
        '15^done,BreakpointTable={nr_rows="2",body=['
        'bkpt={number="1",type="hw breakpoint",addr="0x100"},'
        'bkpt={number="2",type="breakpoint",addr="0x200"}'
        "]}"
    )
    rec = parse_mi_line(bp_line)
    body = rec.payload["BreakpointTable"]["body"]
    bkpts = unwrap_mi_items(body, "bkpt")
    assert [b["number"] for b in bkpts] == ["1", "2"]

    stopped = parse_mi_line('*stopped,reason="breakpoint-hit",thread-id="2",bkptno="1"')
    assert stopped.record_type == "exec"
    assert stopped.message == "stopped"
    assert stopped.payload["thread-id"] == "2"

    prompt = parse_mi_line("(gdb)")
    assert prompt.record_type == "prompt"


def test_normalize_gdb_int():
    assert normalize_gdb_int("0x00001000 <main>") == 0x1000
    assert normalize_gdb_int("42 '*'") == 42
    assert normalize_gdb_int(256) == 256
    assert normalize_gdb_int("not_a_number") is None
