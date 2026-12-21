"""Tests for RH850 architecture catalog and automated fault decoder."""

from rh850_e2_mcp.gdb.rh850_arch import (
    build_fault_analysis,
    decode_exception_code,
    decode_mei,
    decode_mpm,
    decode_psw,
)


def test_decode_psw():
    psw = decode_psw(0x400180E0)  # UM=1, CU0=1, EBV=1, NP=1, EP=1, ID=1
    assert psw["mode"] == "User Mode (UM=1)"
    assert psw["fpu_enabled"] is True
    assert psw["vector_base"] == "EBASE (EBV=1)"
    assert psw["fe_exception_in_process"] is True
    assert psw["exception_in_process"] is True
    assert psw["ei_interrupts_masked"] is True


def test_decode_exception_codes():
    assert decode_exception_code(0x0091, "EI")["name"] == "MDP"
    assert decode_exception_code(0x0090, "EI")["name"] == "MIP"
    assert decode_exception_code(0x0060, "FE")["name"] == "RIE"
    assert decode_exception_code(0x0080, "EI")["name"] == "UCPOP"
    eiint = decode_exception_code(0x104C, "EI")
    assert eiint["name"] == "EIINT"
    assert eiint["channel"] == 0x4C
    assert decode_exception_code(0x00E0, "FE")["name"] == "FENMI"


def test_decode_mei_and_mpm():
    mei = decode_mei((5 << 16) | (2 << 9) | 1)  # r5, 4-byte WRITE
    assert mei["access_type"] == "WRITE"
    assert mei["access_size"] == "4 bytes (word)"
    assert mei["target_register"] == "r5"

    mpm = decode_mpm(0x03)
    assert mpm["MPE"] is True
    assert mpm["SVP"] is True
    assert "ENABLED" in mpm["summary"]


def test_build_fault_analysis_mdp():
    regs = {
        "psw": 0x00008060,  # EP=1, ID=1, EBV=1
        "eiic": 0x0091,
        "eipc": 0x00000310,
        "eipsw": 0x40008000,
        "mea": 0xDEADBEEF,
        "mei": (3 << 16) | (2 << 9) | 1,
        "mpm": 0x03,
        "r3": 0xFEBF1F00,
        "r31": 0x00000400,
        "pc": 0x00000500,
    }
    res = build_fault_analysis(regs)
    assert res["active_exception_level"] == "EI"
    assert res["active_exception"]["name"] == "MDP"
    assert res["faulting_pc"] == "0x00000310"
    assert res["mea"] == "0xDEADBEEF"
    assert "0xDEADBEEF" in res["summary"]
    assert any("MPU" in s for s in res["next_steps"])


def test_build_fault_analysis_rie_fe_level():
    regs = {
        "psw": 0x00000080,  # NP=1
        "feic": 0x0060,
        "fepc": 0x00001234,
        "fepsw": 0x00000000,
        "pc": 0x00000030,
    }
    res = build_fault_analysis(regs)
    assert res["active_exception_level"] == "FE"
    assert res["active_exception"]["name"] == "RIE"
    assert res["faulting_pc"] == "0x00001234"
    assert any("Disassemble" in s for s in res["next_steps"])
