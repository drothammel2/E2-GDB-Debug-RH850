"""Executable test helpers simulating Renesas e2-server-gdb and RH850 multi-core GDB/MI."""

from __future__ import annotations

import os
import re
import socket
import sys
import threading
import time


def run_fake_e2_server(argv: list[str]) -> int:
    """Fake e2-server-gdb: echoes raw options, optionally fails, or listens on TCP port(s)."""
    if "--fail-error-code" in argv:
        print("GDBServer for Renesas targets.", flush=True)
        print(
            "Version Information: GDB action 'connect to target', has failed with error code, 0x00000d05",
            flush=True,
        )
        return 1

    if "--fail-connect" in argv or any("FAIL_DEV" in a for a in argv):
        print("GDBServer for Renesas targets.", flush=True)
        print(
            "Version Information: GDB action 'connect to target', has failed with error report, "
            "Failed in connecting. error code 0x80080008",
            flush=True,
        )
        return 1

    real_output = "--renesas-real-output" in argv
    strict_single = "--single-client-strict" in argv

    port = 0
    core_ports: list[tuple[str, int]] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "-p" and i + 1 < len(argv):
            port = int(argv[i + 1])
            i += 2
            continue
        if tok == "-uCore=" and i + 1 < len(argv):
            parts = argv[i + 1].split("|")
            if len(parts) >= 4 and parts[3].isdigit():
                core_ports.append((parts[0], int(parts[3])))
            i += 2
            continue
        i += 1

    socks: list[socket.socket] = []
    main_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    main_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    main_sock.bind(("127.0.0.1", port))
    main_sock.listen(4)
    actual_port = main_sock.getsockname()[1]
    socks.append(main_sock)

    if strict_single:
        def _watch_probe() -> None:
            try:
                conn, _addr = main_sock.accept()
                conn.settimeout(0.3)
                try:
                    data = conn.recv(16)
                except TimeoutError:
                    data = b"alive"
                conn.close()
                if data == b"":
                    print("Error: client disconnected prematurely (destructive TCP probe)", flush=True)
                    os._exit(2)
            except OSError:
                return

        threading.Thread(target=_watch_probe, daemon=True).start()

    print("GDBServer for Renesas targets.", flush=True)
    print(f"Raw options : {' '.join(argv)}", flush=True)
    if real_output:
        print("Finished target connection.", flush=True)
        for cname, cport in core_ports:
            print(f"{cname}: {cport}", flush=True)
            if cport != actual_port:
                cs = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                cs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                cs.bind(("127.0.0.1", cport))
                cs.listen(4)
                socks.append(cs)
        print(f"GDB: {actual_port}", flush=True)
    elif core_ports:
        for cname, cport in core_ports:
            print(f"{cname} Waiting for GDB connection on port {cport}", flush=True)
            if cport != actual_port:
                cs = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                cs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                cs.bind(("127.0.0.1", cport))
                cs.listen(4)
                socks.append(cs)
    else:
        print(f"Waiting for GDB connection on port {actual_port}", flush=True)

    # Stay alive until terminated
    try:
        while True:
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
    return 0


# Full simulated RH850 register list
RH850_REGS = [
    *[f"r{i}" for i in range(32)],
    "pc",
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
    "mcfg0",
    "rbase",
    "ebase",
    "intbp",
    "mctl",
    "pid",
    "sccfg",
    "scbp",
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
    "mpm",
    "mprc",
    "mpbrgn",
    "mptrgn",
]


class FakeRh850GdbMi:
    """In-process simulated RH850 multi-core GDB/MI2 engine."""

    def __init__(
        self,
        port_label: str = "main",
        fault_on_pe1: bool = True,
        uppercase_regs: bool = False,
        no_initial_stop: bool = False,
    ) -> None:
        self.port_label = port_label
        self.active_thread = "1"
        self.state = "halted"
        self.uppercase_regs = uppercase_regs
        self.no_initial_stop = no_initial_stop
        self.mem: dict[int, int] = {}  # addr -> byte
        self.lock = threading.Lock()
        self.running_counter_enabled = True
        self.stop_counter = threading.Event()
        self.bkpts: dict[int, dict[str, str]] = {}
        self.next_bp = 1
        self.frame_level = 0
        self.ptimer_val = 123456
        self.trace_active = False

        # Base addresses for live counter & stack watermark
        self.counter_addr = 0xFEBF0100
        self.stack_start = 0xFEBF1000
        self.stack_size = 0x400  # 1024 bytes

        # Initialize stack with A5A5A5A5, top 256 bytes dirty
        for off in range(self.stack_size):
            self.mem[self.stack_start + off] = 0xA5 if off < (self.stack_size - 256) else 0x11

        # Initialize counter = 10
        self._write_u32(self.counter_addr, 10)
        # Initialize OSTM0 registers (CMP=0x0000EA60, CTL=0x01)
        self._write_u32(0xFFD70000, 0x0000EA60)
        self.mem[0xFFD70020] = 0x01
        # Initialize PORT.P0 = 0x0021
        self._write_u16(0xFFC10000, 0x0021)
        # Initialize RLIN30.LWBR = 0x04
        self.mem[0xFFCF0001] = 0x04

        # Per-thread registers
        self.regs: dict[str, dict[str, int]] = {
            "1": {name: 0 for name in RH850_REGS},
            "2": {name: 0 for name in RH850_REGS},
        }
        self.regs["1"].update(
            {
                "r1": 0x1234,
                "r3": self.stack_start + self.stack_size - 128,
                "r31": 0x00000240,
                "pc": 0x00000220,
                "psw": 0x00018020,  # CU0=1, EBV=1, ID=1
                "peid": 0,
                "ebase": 0x00000000,
            }
        )
        self.regs["2"].update(
            {
                "r3": self.stack_start + self.stack_size - 64,
                "r31": 0x00000400,
                "pc": 0x00000500,
                "peid": 1,
                "mpm": 0x00000003,  # MPE=1, SVP=1
            }
        )
        if fault_on_pe1:
            # Simulate active EI-level MDP fault on PE1
            self.regs["2"].update(
                {
                    "psw": 0x00008060,  # EP=1, ID=1, EBV=1
                    "eiic": 0x0091,  # MDP
                    "eipc": 0x00000310,
                    "eipsw": 0x40008000,  # User Mode UM=1
                    "mea": 0xDEADBEEF,
                    "mei": (3 << 16) | (2 << 9) | 1,  # r3, 4-byte WRITE
                }
            )
        else:
            self.regs["2"]["psw"] = 0x00008000

        self._symbols: dict[str, int] = {
            "main": 0x00000220,
            "g_counter": self.counter_addr,
            "g_flag": 0xFEBF0104,
            "fault_func": 0x00000310,
        }
        self._bg_thread = threading.Thread(target=self._tick_counter, daemon=True)
        self._bg_thread.start()

    def _read_u32(self, addr: int) -> int:
        return int.from_bytes(bytes(self.mem.get(addr + i, 0) for i in range(4)), "little")

    def _write_u32(self, addr: int, val: int) -> None:
        for i, b in enumerate((val & 0xFFFFFFFF).to_bytes(4, "little")):
            self.mem[addr + i] = b

    def _write_u16(self, addr: int, val: int) -> None:
        for i, b in enumerate((val & 0xFFFF).to_bytes(2, "little")):
            self.mem[addr + i] = b

    def _tick_counter(self) -> None:
        while not self.stop_counter.is_set():
            if self.state == "running" and self.running_counter_enabled:
                with self.lock:
                    cur = self._read_u32(self.counter_addr)
                    self._write_u32(self.counter_addr, cur + 1)
                    self.ptimer_val += 100
            time.sleep(0.03)

    def _emit(self, line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def handle_line(self, raw_line: str) -> bool:
        line = raw_line.strip()
        if not line:
            return True
        m = re.match(r"^(\d+)(.*)$", line)
        tok = m.group(1) if m else ""
        cmd = m.group(2).strip() if m else line

        if cmd == "-gdb-exit":
            self.stop_counter.set()
            self._emit(f"{tok}^exit")
            return False

        if cmd.startswith("-gdb-set") or cmd.startswith("-file-exec-and-symbols"):
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-target-select"):
            self._emit(f'{tok}^connected')
            self.state = "halted"
            if not self.no_initial_stop:
                self._emit(
                    f'*stopped,reason="signal-received",thread-id="{self.active_thread}",'
                    f'frame={{addr="0x00000220",func="main",args=[],file="main.c",line="12"}}'
                )
            return True

        if cmd.startswith("-thread-info"):
            t_state = "stopped" if self.state == "halted" else "running"
            self._emit(
                f'{tok}^done,threads=['
                f'{{id="1",target-id="PE0",name="PE0",state="{t_state}",frame={{addr="0x{self.regs["1"]["pc"]:08x}",func="main",file="main.c",line="12"}}}},'
                f'{{id="2",target-id="PE1",name="PE1",state="{t_state}",frame={{addr="0x{self.regs["2"]["pc"]:08x}",func="fault_func",file="core1.c",line="44"}}}}'
                f'],current-thread-id="{self.active_thread}"'
            )
            return True

        if cmd.startswith("-thread-select "):
            tid = cmd.split()[1].strip()
            if tid in self.regs:
                self.active_thread = tid
            self._emit(f'{tok}^done,new-thread-id="{self.active_thread}"')
            return True

        if cmd.startswith("-target-download"):
            self._emit(f'{tok}^done,address="0x00000200",load-size="1024",transfer-rate="512000",write-rate="1024"')
            return True

        if cmd.startswith("-exec-continue"):
            self.state = "running"
            self._emit(f"{tok}^running")
            self._emit(f'*running,thread-id="{self.active_thread}"')
            temp_id = next(
                (bid for bid, b in self.bkpts.items() if b.get("enabled") == "y" and b.get("temporary") == "y"),
                None,
            )
            if temp_id is not None:
                bp = self.bkpts.pop(temp_id)
                pc = self._symbols.get(bp["func"], self.regs[self.active_thread]["pc"])
                self.regs[self.active_thread]["pc"] = pc
                self.state = "halted"
                self._emit(
                    f'*stopped,reason="breakpoint-hit",disp="del",bkptno="{bp["number"]}",'
                    f'thread-id="{self.active_thread}",'
                    f'frame={{addr="0x{pc:08x}",func="{bp["func"]}",file="main.c",line="12"}}'
                )
            return True

        if cmd.startswith("-exec-interrupt"):
            self.state = "halted"
            self._emit(f"{tok}^done")
            pc = self.regs[self.active_thread]["pc"]
            self._emit(
                f'*stopped,reason="signal-received",signal-name="SIGINT",thread-id="{self.active_thread}",'
                f'frame={{addr="0x{pc:08x}",func="main",file="main.c",line="12"}}'
            )
            return True

        if cmd.startswith(("-exec-step", "-exec-next", "-exec-finish", "-exec-until")):
            self.regs[self.active_thread]["pc"] += 4
            pc = self.regs[self.active_thread]["pc"]
            self._emit(f"{tok}^running")
            self._emit(
                f'*stopped,reason="end-stepping-range",thread-id="{self.active_thread}",'
                f'frame={{addr="0x{pc:08x}",func="main",file="main.c",line="13"}}'
            )
            self.state = "halted"
            return True

        if cmd.startswith("-break-insert"):
            bp_id = self.next_bp
            self.next_bp += 1
            tokens = cmd.split()
            loc = tokens[-1]
            self.bkpts[bp_id] = {
                "number": str(bp_id),
                "type": "hw breakpoint" if "-h" in tokens else "breakpoint",
                "enabled": "y",
                "temporary": "y" if "-t" in tokens else "n",
                "addr": "0x00000220",
                "func": loc,
            }
            b = self.bkpts[bp_id]
            self._emit(f'{tok}^done,bkpt={{number="{b["number"]}",type="{b["type"]}",enabled="{b["enabled"]}",addr="{b["addr"]}",func="{b["func"]}"}}')
            return True

        if cmd.startswith("-break-watch"):
            bp_id = self.next_bp
            self.next_bp += 1
            self._emit(f'{tok}^done,hw-awpt={{number="{bp_id}",exp="{cmd.split()[-1]}"}}')
            return True

        if cmd == "-break-list":
            items = ",".join(
                f'bkpt={{number="{b["number"]}",type="{b["type"]}",enabled="{b["enabled"]}",addr="{b["addr"]}",func="{b["func"]}"}}'
                for b in self.bkpts.values()
            )
            self._emit(f'{tok}^done,BreakpointTable={{nr_rows="{len(self.bkpts)}",body=[{items}]}}')
            return True

        if cmd.startswith("-break-delete"):
            parts = cmd.split()
            if len(parts) == 1:
                self.bkpts.clear()
            else:
                self.bkpts.pop(int(parts[1]), None)
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-break-disable "):
            bid = int(cmd.split()[1])
            if bid in self.bkpts:
                self.bkpts[bid]["enabled"] = "n"
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-break-enable "):
            bid = int(cmd.split()[1])
            if bid in self.bkpts:
                self.bkpts[bid]["enabled"] = "y"
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-break-condition "):
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-stack-list-frames"):
            pc = self.regs[self.active_thread]["pc"]
            fn = "fault_func" if self.active_thread == "2" else "main"
            self._emit(
                f'{tok}^done,stack=['
                f'frame={{level="0",addr="0x{pc:08x}",func="{fn}",file="main.c",line="12"}},'
                f'frame={{level="1",addr="0x00000200",func="Reset_Handler",file="cstart.c",line="5"}}'
                f']'
            )
            return True

        if cmd.startswith("-stack-select-frame "):
            self.frame_level = int(cmd.split()[1])
            self._emit(f"{tok}^done")
            return True

        if cmd == "-stack-info-frame":
            self._emit(f'{tok}^done,frame={{level="{self.frame_level}",func="main",addr="0x00000220"}}')
            return True

        if cmd.startswith("-stack-list-locals"):
            self._emit(f'{tok}^done,locals=[{{name="local_x",value="42"}},{{name="status",value="0"}}]')
            return True

        if cmd.startswith("-stack-list-arguments"):
            parts = cmd.split()
            lvl = self.frame_level
            num_args = [p for p in parts[1:] if p.isdigit()]
            if num_args:
                lvl = int(num_args[0])
            if lvl == 0:
                args_str = '{name="argc",value="1"}'
            else:
                args_str = '{name="caller_arg",value="99"}'
            self._emit(f'{tok}^done,stack-args=[frame={{level="{lvl}",args=[{args_str}]}}]')
            return True

        if cmd.startswith("-data-list-register-names"):
            reg_names = [n.upper() for n in RH850_REGS] if self.uppercase_regs else RH850_REGS
            names = ",".join(f'"{n}"' for n in reg_names)
            self._emit(f"{tok}^done,register-names=[{names}]")
            return True

        if cmd.startswith("-data-list-register-values"):
            parts = cmd.split()
            indices = [int(x) for x in parts[2:]] if len(parts) > 2 else list(range(len(RH850_REGS)))
            rmap = self.regs[self.active_thread]
            items = ",".join(
                f'{{number="{i}",value="0x{rmap.get(RH850_REGS[i], 0):x}"}}'
                for i in indices
                if 0 <= i < len(RH850_REGS)
            )
            self._emit(f"{tok}^done,register-values=[{items}]")
            return True

        if cmd.startswith("-data-read-memory-bytes "):
            parts = cmd.split()
            addr = int(parts[1], 0)
            length = int(parts[2], 0)
            with self.lock:
                data = bytes(self.mem.get(addr + i, 0) for i in range(length))
            self._emit(
                f'{tok}^done,memory=[{{begin="0x{addr:08x}",offset="0x00000000",end="0x{addr + length:08x}",contents="{data.hex()}"}}]'
            )
            return True

        if cmd.startswith("-data-write-memory-bytes "):
            parts = cmd.split()
            addr = int(parts[1], 0)
            data = bytes.fromhex(parts[2])
            with self.lock:
                for i, b in enumerate(data):
                    self.mem[addr + i] = b
            self._emit(f"{tok}^done")
            return True

        if cmd.startswith("-data-evaluate-expression "):
            expr = cmd.split(" ", 1)[1].strip().strip('"')
            if expr.startswith("&(") and expr.endswith(")"):
                sym = expr[2:-1].strip()
                if sym in self._symbols:
                    self._emit(f'{tok}^done,value="0x{self._symbols[sym]:08x}"')
                    return True
            if expr.startswith("sizeof("):
                self._emit(f'{tok}^done,value="4"')
                return True
            if expr in self._symbols:
                val = self._read_u32(self._symbols[expr])
                self._emit(f'{tok}^done,value="{val}"')
                return True
            self._emit(f'{tok}^done,value="0x00000220"')
            return True

        if cmd.startswith("-data-disassemble"):
            self._emit(
                f'{tok}^done,asm_insns=['
                f'{{address="0x00000220",func-name="main",offset="0",inst="mov 1, r10"}},'
                f'{{address="0x00000224",func-name="main",offset="4",inst="jmp [r31]"}}'
                f']'
            )
            return True

        if cmd.startswith("-interpreter-exec console "):
            inner = cmd.split("console ", 1)[1].strip().strip('"').replace('\\"', '"')
            return self._handle_cli(tok, inner)

        self._emit(f'{tok}^error,msg="Unsupported mock MI command: {cmd}"')
        return True

    def _handle_cli(self, tok: str, cli: str) -> bool:
        low = cli.lower().strip()
        if low.startswith("monitor "):
            mon = cli[8:].strip()
            ml = mon.lower()
            if ml == "is_target_connected":
                self._emit('~"Target connected (Mock RH850 E2)\\n"')
            elif ml == "configuration_complete":
                self._emit('~"Configuration complete\\n"')
            elif ml in ("prg_download_start_on_connect", "prg_download_end"):
                self._emit(f'~"Monitor OK: {mon}\\n"')
            elif ml.startswith("reset") or ml == "force_reset":
                self.regs[self.active_thread]["pc"] = 0x00000200
                self._emit('~"Target reset OK\\n"')
            elif ml.startswith("ptimer start"):
                self._emit('~"PTimer started\\n"')
            elif ml.startswith("ptimer stop"):
                self._emit('~"PTimer stopped\\n"')
            elif ml.startswith("ptimer read"):
                self._emit(f'~"PTimer ch0: {self.ptimer_val} ticks\\n"')
            elif ml.startswith("ptimer reset"):
                self.ptimer_val = 0
                self._emit('~"PTimer reset\\n"')
            elif ml.startswith("trace start"):
                self.trace_active = True
                self._emit('~"Trace started\\n"')
            elif ml.startswith("trace stop"):
                self.trace_active = False
                self._emit('~"Trace stopped\\n"')
            elif ml.startswith("trace status"):
                self._emit(f'~"Trace active={self.trace_active}\\n"')
            else:
                self._emit(f'~"Monitor echo: {mon}\\n"')
            self._emit(f"{tok}^done")
            return True

        if low.startswith("whatis "):
            self._emit('~"type = uint32_t\\n"')
            self._emit(f"{tok}^done")
            return True

        if low.startswith("info symbol "):
            addr = int(cli.split()[2], 0)
            if addr == 0x00000310:
                self._emit('~"fault_func + 0 in section .text\\n"')
            elif addr == 0x00000220:
                self._emit('~"main + 0 in section .text\\n"')
            else:
                self._emit(f'~"No symbol matches 0x{addr:x}.\\n"')
            self._emit(f"{tok}^done")
            return True

        if low.startswith("set *(unsigned int*)") or low.startswith("set *(unsigned short*)"):
            is_u32 = "unsigned int" in low
            m_set = re.search(r"\*\)\s*(0x[0-9a-fA-F]+|\d+)\s*=\s*(0x[0-9a-fA-F]+|\d+)", cli)
            if m_set:
                addr = int(m_set.group(1), 0)
                val = int(m_set.group(2), 0)
                with self.lock:
                    if is_u32:
                        self._write_u32(addr, val)
                    else:
                        self._write_u16(addr, val)
            self._emit(f"{tok}^done")
            return True

        if low.startswith("set $"):
            m_reg = re.match(r"set\s+\$(\w+)\s*=\s*(.+)", cli, re.IGNORECASE)
            if m_reg:
                rname = m_reg.group(1).lower()
                rval = int(m_reg.group(2).strip(), 0)
                self.regs[self.active_thread][rname] = rval
            self._emit(f"{tok}^done")
            return True

        if low.startswith("set var "):
            m_var = re.match(r"set\s+var\s+(\w+)\s*=\s*(.+)", cli, re.IGNORECASE)
            if m_var and m_var.group(1) in self._symbols:
                addr = self._symbols[m_var.group(1)]
                val = int(m_var.group(2).strip(), 0)
                with self.lock:
                    self._write_u32(addr, val)
            self._emit(f"{tok}^done")
            return True

        if low == "compare-sections":
            self._emit('~"Section .text, range 0x200 -- 0x600: matched.\\n"')
            self._emit(f"{tok}^done")
            return True

        self._emit(f'~"CLI OK: {cli}\\n"')
        self._emit(f"{tok}^done")
        return True


def run_fake_gdb_mi(argv: list[str]) -> int:
    _ = argv
    fault_pe1 = os.environ.get("MOCK_FAULT_PE1", "1") == "1"
    uppercase_regs = os.environ.get("MOCK_UPPERCASE_REGS", "0") == "1"
    no_initial_stop = os.environ.get("MOCK_NO_INITIAL_STOP", "0") == "1"
    engine = FakeRh850GdbMi(
        fault_on_pe1=fault_pe1,
        uppercase_regs=uppercase_regs,
        no_initial_stop=no_initial_stop,
    )
    for line in sys.stdin:
        if not engine.handle_line(line):
            break
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "server"
    if mode == "server":
        sys.exit(run_fake_e2_server(sys.argv[2:]))
    elif mode == "gdb":
        sys.exit(run_fake_gdb_mi(sys.argv[2:]))
    else:
        print(f"Unknown mode: {mode}", file=sys.stderr)
        sys.exit(2)
