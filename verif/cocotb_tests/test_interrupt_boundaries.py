#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Short RV64 programs and edge observations at the IMSIC and timer boundaries."""

from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
import os
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge

from cocotb_tests.axi.timer import MASK32, MASK64, MTIME, MTIMECMP, TimerModel
from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.imsic.imsic_model import topei_value
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    RESET_CYCLES,
    generate_divided_clock,
    hold_nic_without_mac_clocks,
    prepare_program_start,
    start_clocks,
    wait_for_power_on_reset,
)

# Keep every instruction four bytes wide for mepc and adjacency checks.
# The two loops at PC 4 and 8 signal completion and a trap mismatch. Send
# observations through an integer ALU instruction so they include the actual
# RV64 result consumed by software, including forwarding and extension.
PRELUDE = r"""
    .option norvc
    j start
done:
    j done
fail:
    j fail
trap:
    csrr t6, mcause
    bne t6, s9, fail
    csrr t6, mepc
    bne t6, s10, fail
    addi t6, t6, 4
    csrw mepc, t6
    csrs mstatus, s11
    li s9, 0
    mret
    .macro fault cause, instruction:vararg
    li s9, \cause
    la s10, 1f
1:  \instruction
    bnez s9, fail
    .endm
    .macro enter mpp
    li t6, 0x1800
    csrc mstatus, t6
    li t6, \mpp
    csrs mstatus, t6
    la t6, 1f
    csrw mepc, t6
    mret
1:
    .endm
    .macro report reg
    add a7, \reg, zero
    .endm
    .macro read_csr addr
    csrr t5, \addr
    report t5
    .endm
    .macro write_csr addr, value
    li t5, \value
    csrw \addr, t5
    .endm
start:
    li s9, 0
    li s11, 0
    la t6, trap
    csrw mtvec, t6
    csrw mie, zero
    csrw medeleg, zero
    write_csr 0x30c, 0x1c00000000000000
"""


def assemble(body: str) -> list[tuple[int, int]]:
    """Link a stackless text image at the low BRAM reset vector."""
    prefix = os.environ.get("RISCV_PREFIX", "riscv64-linux-")
    with TemporaryDirectory() as tmp:
        obj = Path(tmp) / "boundary-test.o"
        elf = obj.with_suffix(".elf")
        binary = obj.with_suffix(".bin")
        subprocess.run(
            [prefix + "as", "-march=rv64ima_zicsr", "-mabi=lp64", "-o", obj],
            input=PRELUDE + body + "\n j done\n",
            text=True,
            check=True,
        )
        subprocess.run(
            [prefix + "ld", "-Ttext=0", "-e0", "--no-relax", "-o", elf, obj],
            check=True,
        )
        subprocess.run(
            [prefix + "objcopy", "-O", "binary", "-j", ".text", elf, binary], check=True
        )
        words = struct.iter_unpack("<I", binary.read_bytes())
        return [(4 * i, word) for i, (word,) in enumerate(words)]


def cover(condition: bool, detail: str) -> None:
    """Reject a run that missed a required stimulus or observation."""
    assert condition, f"undecided: {detail}"


class Access(NamedTuple):
    """A committed file CSR, including its position among all retirements."""

    cycle: int
    retirement: int
    pc: int
    addr: int
    selector: int
    claim: bool
    write: bool
    priv: int

    def cover_next(self, other: "Access") -> None:
        """Require consecutive instructions at retirement, allowing serialization."""
        cover(
            other.retirement == self.retirement + 1 and other.pc == self.pc + 4,
            f"adjacent {self}, {other}",
        )


@dataclass
class Trace:
    """Collect the program's reports and independent boundary observations."""

    reports: list[int] = field(default_factory=list)
    traps: list[tuple[int, int]] = field(default_factory=list)
    csrs: list[Access] = field(default_factory=list)
    msis: list[tuple[int, int, int]] = field(default_factory=list)
    mmio: list[tuple[int, int, int]] = field(default_factory=list)
    selectors: list[set[int]] = field(default_factory=lambda: [set(), set()])
    ingress: tuple[int, int] = (0, 0)
    page_word_store: bool = False
    retired: int = 0

    def sample(self, cpu: Any, soc: Any, cycle: int) -> bool:
        """Sample settled inputs before the edge that consumes them."""
        valid, identity = self.ingress
        assert int(cpu.msi_valid_q.value) == valid
        if valid:
            assert int(cpu.msi_id_q.value) == identity
            self.msis.append((cycle, valid.bit_length() - 1, identity))
        self.ingress = (
            int(cpu.i_msi_valid.value) << int(cpu.i_msi_level.value),
            int(cpu.i_msi_id.value),
        )
        for level in (0, 1):
            sel = int(cpu.imsic_select[level].value)
            self.selectors[level].add(sel)
            mask = {0x70: 1, 0x72: 2, 0x80: 4, 0xC0: 8}.get(sel, 0)
            assert int(cpu.imsic_select_onehot[level].value) == mask
            hit = valid == 1 << level and 0 < identity <= 63
            assert int(cpu.msi_onehot_q[level].value) == (1 << identity if hit else 0)

        # Check the size filter before identity validation. A replicated
        # byte or halfword could otherwise look like an out-of-range ID.
        assert int(soc.imsic_cpu_write.value) == self.page_word_store, cycle
        self.page_word_store = False
        if int(soc.local_fire.value):
            addr = int(soc.local_addr.value)
            if 0x48000000 <= addr < 0x48200000 and int(soc.local_write.value):
                self.page_word_store = int(soc.local_size.value) == 2 and addr % 4 == 0
            if 0x40000000 <= addr < 0x50000000:
                self.mmio.append(
                    (addr, int(soc.local_size.value), int(soc.local_write.value))
                )
        # The misaligned assist also redirects the pipeline before a real trap.
        if int(cpu.trap_save_m.value):
            self.traps.append(
                (int(cpu.csr_priv.value), int(cpu.trap_cause_internal.value))
            )
        claim, write = int(cpu.imsic_claim.value), int(cpu.imsic_we.value)
        if int(cpu.csr_commit_fire.value):
            assert int(cpu.dbg_rob_commit_reg_valid.value)
            addr = int(cpu.csr_file_inst.i_csr_address.value)
            if addr in (0x351, 0x35C, 0x151, 0x15C):
                level = int(addr < 0x300)
                assert claim in (0, 1 << level) and write in (0, 1 << level)
                self.csrs.append(
                    Access(
                        cycle,
                        self.retired,
                        int(cpu.dbg_rob_commit_reg_pc.value),
                        addr,
                        int(cpu.imsic_select[level].value),
                        bool(claim),
                        bool(write),
                        int(cpu.csr_priv.value),
                    )
                )
            else:
                assert not (claim or write)
        else:
            assert not (claim or write)
        for ready, pc, valid_dest, dest, value in (
            (
                cpu.dbg_rob_commit_reg_valid,
                cpu.dbg_rob_commit_reg_pc,
                cpu.dbg_rob_commit_reg_dest_valid,
                cpu.dbg_rob_commit_reg_dest_reg,
                cpu.dbg_rob_commit_reg_value,
            ),
            (
                cpu.dbg_rob_commit_2_reg_valid,
                cpu.dbg_rob_commit_2_reg_pc,
                cpu.dbg_rob_commit_2_reg_dest_valid,
                cpu.dbg_rob_commit_2_reg_dest_reg,
                cpu.dbg_rob_commit_2_reg_value,
            ),
        ):
            if int(ready.value):
                self.retired += 1
                assert int(pc.value) != 8, f"unexpected or missing trap: {self.traps}"
                if int(pc.value) == 4:
                    return True
                # Only the report macro writes a7.
                if int(valid_dest.value) and int(dest.value) == 17:
                    self.reports.append(int(value.value))
        return False


async def run(
    dut: Any,
    body: str,
    observe: Callable[[Trace, int], None] | None = None,
    *,
    timer: TimerModel | None = None,
) -> Trace:
    """Program low BRAM and bound execution independently of assembly loops."""
    image = assemble(body)
    await prepare_program_start(dut)
    dut.i_external_interrupt.value = 0
    dut.i_uart_rx.value = 1
    dut.i_ddr_axi_rst_n.value = 0
    soc = dut.cpu_and_memory_subsystem.soc
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    hold_nic_without_mac_clocks(dut, (soc.nic_access_q,))
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    cocotb.start_soon(generate_divided_clock(dut, image_loader=lambda _: None))
    await ClockCycles(dut.i_clk, RESET_CYCLES)
    await wait_for_power_on_reset(dut)
    await program_bram_image(dut, image)
    dut.i_ddr_axi_rst_n.value = 1
    dut.i_rst_n.value = 1
    trace = Trace()
    for cycle in range(5000):
        await FallingEdge(dut.i_clk)
        core_in_reset = int(cpu.rst_self.value)
        if timer and not int(soc.rst_core.value):
            expected = timer.sample(soc)
            if not core_in_reset:
                assert (int(cpu.csr_file_inst.mip.value) >> 7) & 1 == expected, cycle
        if core_in_reset:
            continue
        if trace.sample(cpu, soc, cycle):
            cocotb.log.info(
                "Completed in %d cycles, %d retired, traps %s, MSIs %s",
                cycle,
                trace.retired,
                trace.traps,
                trace.msis,
            )
            return trace
        if observe:
            observe(trace, cycle)
    raise AssertionError(
        f"no completion, pc={cpu.dbg_rob_commit_reg_pc.value}, {trace}"
    )


# Run the second sequence in S mode, with CSRIND and IMSIC already granted.
FILES = (("", 0x350, 0x351, 0x35C), ("enter 0x800", 0x150, 0x151, 0x15C))
PAGES = (0x48000000, 0x48100000)


@cocotb.test()
async def imsic_page_access_filter(dut: Any) -> None:
    """Reject wrong widths, misaligned stores and AMOs on both file pages."""
    body = ""
    expected: list[tuple[int, int, int]] = []
    for (enter, sel, reg, _), page in zip(FILES, PAGES):
        body += f"""
            {enter}
            li a0, {page}
            li a1, 9
            write_csr {sel}, 0x80
            read_csr {reg}
        """
        for store in ("sb", "sh", "sd"):
            body += f"{store} a1, 0(a0)\n fence iorw, iorw\n read_csr {reg}\n"
        body += f"""
            fault 6, sw a1, 1(a0)
            read_csr {reg}
            fault 7, amoswap.w t1, a1, (a0)
            read_csr {reg}
            sw a1, 8(a0)
            fence iorw, iorw
            read_csr {reg}
            sw a1, 0(a0)
            fence iorw, iorw
            read_csr {reg}
            csrw {reg}, zero
            read_csr {reg}
            li a1, 0x09000000
            sw a1, 4(a0)
            fence iorw, iorw
            read_csr {reg}
        """
        expected.extend((page, size, 1) for size in (0, 1, 3))
        expected.extend((page + offset, 2, 1) for offset in (8, 0, 4))
    trace = await run(dut, body)
    cover(trace.mmio == expected, f"store widths and addresses {trace.mmio}")
    assert trace.traps == [(3, 6), (3, 7), (1, 6), (1, 7)]
    cover(trace.reports[::10] == [0, 0], "both pending words initially empty")
    assert trace.reports == ([0] * 7 + [512, 0, 512]) * 2
    assert [(level, i) for _, level, i in trace.msis] == [(0, 9)] * 2 + [(1, 9)] * 2


@cocotb.test()
async def imsic_store_lanes(dut: Any) -> None:
    """Check the size and alignment filters upstream of imsic_decode.

    The decoder sees qualified word writes only. Check every byte and
    halfword lane, every misaligned word offset and a valid store to each
    register. Trace.sample checks the SoC qualifier before ID rejection.
    """
    body = ""
    expected = []
    for (enter, sel, reg, _), page in zip(FILES, PAGES):
        body += f"""
            {enter}
            li a0, {page}
            write_csr {sel}, 0x80
            li a1, 1
        """
        for size, op in enumerate(("sb", "sh")):
            for offset in range(0, 8, 1 << size):
                body += f"{op} a1, {offset}(a0)\n"
                expected.append((page + offset, size, 1))
        for offset in (1, 2, 3, 5, 6, 7):
            body += f"fault 6, sw a1, {offset}(a0)\n"
        body += f"""
            fence iorw, iorw
            read_csr {reg}
            li a2, 0x02000000
            sw a1, 0(a0)
            sw a2, 4(a0)
            fence iorw, iorw
            read_csr {reg}
        """
        expected.extend(((page, 2, 1), (page + 4, 2, 1)))
    trace = await run(dut, body)
    cover(trace.mmio == expected, f"store lanes {trace.mmio}")
    assert trace.traps == [(3, 6)] * 6 + [(1, 6)] * 6
    assert trace.reports == [0, 6, 0, 6]
    assert [(level, i) for _, level, i in trace.msis] == [
        (0, 1),
        (0, 2),
        (1, 1),
        (1, 2),
    ]


@cocotb.test()
async def imsic_page_read_zero(dut: Any) -> None:
    """Read both files and unused pages with both pending words nonempty."""
    body = """
        write_csr 0x350, 0x80
        write_csr 0x150, 0x80
        write_csr 0x351, 512
        write_csr 0x151, 512
        read_csr 0x351
        read_csr 0x151
    """
    expected = []
    for page in (*PAGES, *(base + 4096 for base in PAGES)):
        for offset in (0, 4, 8, 0xFFC):
            addr = page + offset
            body += f"""
                li a0, {addr}
                lw t0, 0(a0)
                report t0
                read_csr 0x351
                read_csr 0x151
            """
            expected.append((addr, 2, 0))
    trace = await run(dut, body)
    cover(trace.mmio == expected, f"load addresses {trace.mmio}")
    cover(trace.reports[:2] == [512, 512], "both ID 9s pending")
    assert trace.reports[2:] == [0, 512, 512] * len(expected)
    assert not trace.traps and not trace.msis


@cocotb.test()
async def imsic_topei_write_intent(dut: Any) -> None:
    """Distinguish a zero operand from a zero register or immediate field."""
    forms = (
        ("csrrw", "t0", "zero", True),
        ("csrrwi", "t0", "0", True),
        ("csrrw", "zero", "zero", True),
        ("csrrwi", "zero", "0", True),
        ("csrrw", "zero", "a1", True),
        ("csrrwi", "zero", "1", True),
        ("csrrs", "t0", "a0", True),
        ("csrrc", "t0", "a0", True),
        ("csrrsi", "t0", "1", True),
        ("csrrci", "t0", "1", True),
        ("csrrs", "t0", "zero", False),
        ("csrrc", "t0", "zero", False),
        ("csrrsi", "t0", "0", False),
        ("csrrci", "t0", "0", False),
    )
    body = "li a0, 0\n li a1, 1\n"
    expected: list[int] = []
    strobes = []
    starts = []
    for (enter, sel, reg, top), priv in zip(FILES, (3, 1)):
        # Return from a U-mode attempt to M for the pending-word check.
        body += f"""
            write_csr {sel}, 0xc0
            write_csr {reg}, 512
            write_csr {sel}, 0x80
            write_csr {reg}, 512
            read_csr {top}
            li s11, 0x1800
            li t0, 123
            enter 0
            fault 2, csrrw t0, {top}, zero
            li s11, 0
            report t0
            read_csr {reg}
            {enter}
        """
        starts.append(len(expected))
        expected.extend([topei_value(9), 123, 512])
        strobes.append((3, top, False))
        for op, rd, src, claim in forms:
            starts.append(len(expected))
            body += f"""
                write_csr {reg}, 512
                read_csr {top}
                {op} {rd}, {top}, {src}
                report {rd}
                read_csr {reg}
            """
            expected.extend(
                [
                    topei_value(9),
                    0 if rd == "zero" else topei_value(9),
                    0 if claim else 512,
                ]
            )
            strobes.extend([(priv, top, False), (priv, top, claim)])
    trace = await run(dut, body)
    assert trace.traps == [(0, 2), (0, 2)]
    for start in starts:
        cover(
            trace.reports[start : start + 1] == [topei_value(9)],
            f"ID 9 visible at report {start}",
        )
    assert trace.reports == expected
    actual = [(a.priv, a.addr, a.claim) for a in trace.csrs if a.addr in (0x35C, 0x15C)]
    cover(len(actual) == len(strobes), "all topei forms committed")
    assert actual == strobes


@cocotb.test()
async def imsic_topei_next_access(dut: Any) -> None:
    """Issue adjacent CSR instructions and count intervening file cycles."""
    body = ""
    expected: list[int] = []
    starts = []
    for enter, sel, reg, top in FILES:
        starts.append(len(expected))
        body += f"""
            {enter}
            write_csr {sel}, 0xc0
            write_csr {reg}, 520
            read_csr {reg}
            write_csr {sel}, 0x80
            write_csr {reg}, 520
            read_csr {reg}
            read_csr {top}
            csrrw a0, {top}, zero
            csrrw a1, {top}, zero
            csrr a2, {top}
            report a0
            report a1
            report a2
            read_csr {reg}
        """
        expected.extend(
            [520, 520, topei_value(3), topei_value(3), topei_value(9), 0, 0]
        )
        for selector, value, winner, pending in (
            (0x80, 512, 9, 512),
            (0xC0, 512, 9, 520),
            (0x72, 3, 0, 520),
        ):
            starts.append(len(expected))
            body += f"""
                write_csr {sel}, 0xc0
                write_csr {reg}, 520
                read_csr {reg}
                write_csr {sel}, 0x80
                write_csr {reg}, 520
                read_csr {reg}
                read_csr {top}
                write_csr {sel}, {selector}
                write_csr {reg}, {value}
                csrr a0, {top}
                report a0
                write_csr {sel}, 0x80
                read_csr {reg}
            """
            expected.extend([520, 520, topei_value(3), topei_value(winner), pending])
    trace = await run(dut, body)
    assert not trace.traps
    for start in starts:
        cover(
            trace.reports[start : start + 3] == [520, 520, topei_value(3)],
            f"IDs 3 and 9 enabled and pending at report {start}",
        )
    pairs = []
    for a, b in pairwise(trace.csrs):
        if a.write or a.claim:
            assert b.cycle - a.cycle >= 2, (a, b)
            if b.addr in (0x35C, 0x15C):
                a.cover_next(b)
                pairs.append((b.priv, b.addr, a.selector if a.write else None, b.claim))
                cocotb.log.info("Adjacent file accesses %s -> %s", a, b)
    cover(
        pairs
        == [
            (priv, top, sel, claim)
            for priv, top in ((3, 0x35C), (1, 0x15C))
            for sel, claim in (
                (None, True),
                (None, False),
                (0x80, False),
                (0xC0, False),
                (0x72, False),
            )
        ],
        f"adjacency coverage {pairs}",
    )
    assert trace.reports == expected


@cocotb.test()
async def imsic_rv64_ireg_exception(dut: Any) -> None:
    """Odd arrays trap. Reserved controls and absent even words are RAZ/WI."""
    odd = (0x81, 0xBF, 0xC1, 0xFF)
    reserved = (0x71, 0x73, 0x7F, 0x82, 0xC2)
    state = {0x70: 1, 0x72: 10, 0x80: 512, 0xC0: 520}
    body = "li a0, -1\n"
    expected = []
    for enter, sel, reg, top in FILES:
        body += f"{enter}\n"
        for selector, value in state.items():
            body += f"write_csr {sel}, {selector}\n write_csr {reg}, {value}\n"
        for selector in (*odd, *reserved):
            body += f"write_csr {sel}, {selector}\n read_csr {sel}\n"
            expected.append(selector)
            if selector in odd:
                body += f"""
                    li t0, 123
                    fault 2, csrr t0, {reg}
                    report t0
                    fault 2, csrw {reg}, a0
                """
                expected.append(123)
            else:
                body += f"read_csr {reg}\n csrw {reg}, a0\n read_csr {reg}\n"
                expected.extend([0, 0])
            for key, value in state.items():
                body += f"write_csr {sel}, {key}\n read_csr {reg}\n"
                expected.append(value)
            body += f"read_csr {top}\n"
            expected.append(topei_value(9))
    trace = await run(dut, body)
    for selected in trace.selectors:
        cover(set((*odd, *reserved)) <= selected, f"selectors observed {selected}")
    assert trace.traps == [(priv, 2) for priv in (3, 1) for _ in range(2 * len(odd))]
    assert trace.reports == expected
    assert all(a.selector not in odd for a in trace.csrs)


@cocotb.test()
async def imsic_predecode_producer(dut: Any) -> None:
    """Check the CPU's own registered decode against the ingress and selectors."""
    selectors = (0x70, 0x72, 0x80, 0xC0, 0x81)
    body = ""
    for m, s in zip(selectors, reversed(selectors)):
        body += f"write_csr 0x350, {m}\n write_csr 0x150, {s}\n"
    traffic = [(level, identity) for identity in (1, 63, 2) for level in (0, 1)]
    for level, identity in traffic:
        body += f"li a0, {PAGES[level]}\n li a1, {identity}\n sw a1, 0(a0)\n"
    body += """
        fence iorw, iorw
        write_csr 0x350, 0x80
        write_csr 0x150, 0x80
        read_csr 0x351
        read_csr 0x151
    """
    trace = await run(dut, body)
    for selected in trace.selectors:
        cover(set(selectors) <= selected, f"selectors observed {selected}")
    assert [(level, identity) for _, level, identity in trace.msis] == traffic
    assert not trace.traps
    assert trace.reports == [(1 << 63) | 6] * 2


@cocotb.test()
async def imsic_topei_msi_order(dut: Any) -> None:
    """Drive an APLIC edge at several phases of a read/claim pair."""
    phases = ((3, -2), (3, -1), (3, 0), (3, 1), (9, -1), (9, 0))
    body = ""
    for level, (enter, sel, reg, top) in enumerate(FILES):
        if level:
            body += "li t0, 0x44000000\n li t1, 0x400\n sw t1, 8(t0)\n"
        # Source 2 is the external pin. Enable rising-edge MSI delivery.
        domain = 0x44000000 + level * 0x8000
        body += f"""
            li t0, {domain}
            li t1, 0x104
            sw t1, 0(t0)
            li t1, 4
            sw t1, 8(t0)
            li t0, {domain + 0x1EDC}
            li t1, 2
            sw t1, 0(t0)
            li t0, {domain + 0x3008}
            {enter}
            write_csr {sel}, 0xc0
            write_csr {reg}, 520
            write_csr {sel}, 0x80
        """
        for identity, _ in phases:
            body += f"""
                li t1, {identity}
                sw t1, 0(t0)
                fence iorw, iorw
                write_csr {reg}, 512
                csrr a0, {top}
                csrrw a1, {top}, zero
                csrr a2, {reg}
                csrrw a3, {top}, zero
                csrr a4, {top}
                csrr a5, {reg}
                report a0
                report a1
                report a2
                report a3
                report a4
                report a5
            """
    pulse = -1
    trial = 0

    def inject(trace: Trace, cycle: int) -> None:
        nonlocal pulse, trial
        # Read to claim takes eight cycles. The external pin to file path
        # takes four (pending, offer, store decode, hart ingress). Require
        # the actual offsets below in case either pipeline changes.
        if len(trace.csrs) >= 2:
            prev, read = trace.csrs[-2:]
            if read.cycle == cycle and prev.write and read.addr in (0x35C, 0x15C):
                pulse = cycle + 8 - 4 + phases[trial % len(phases)][1]
                trial += 1
        dut.i_external_interrupt.value = int(cycle == pulse)

    trace = await run(dut, body, inject)
    assert not trace.traps
    claims = [a for a in trace.csrs if a.claim]
    for a, b in pairwise(trace.csrs):
        if a.claim or b.claim:
            a.cover_next(b)
    cover(trial == 2 * len(phases) and len(claims) == 2 * trial, "all claim pairs")
    assert len(trace.msis) == trial
    observed = [
        (level, i, cycle - a.cycle)
        for (cycle, level, i), a in zip(trace.msis, claims[::2])
    ]
    cocotb.log.info("MSIs (level, ID, cycles from claim) %s", observed)
    cover(
        observed == [(level, i, t) for level in (0, 1) for i, t in phases],
        f"MSI phases {observed}",
    )
    cover(trace.reports[::6] == [topei_value(9)] * trial, "ID 9 ahead of each MSI")
    expected = []
    for _, identity, offset in observed:
        # A new 3 must reach the registered top before it can be claimed.
        # A duplicate 9 coalesces before the clear, but wins on the same edge.
        if identity == 3:
            first, remaining = (3, 9) if offset <= -2 else (9, 3)
        else:
            first, remaining = 9, 9 if offset == 0 else 0
        expected.extend(
            [
                topei_value(9),
                topei_value(first),
                1 << remaining if remaining else 0,
                topei_value(remaining),
                0,
                0,
            ]
        )
    assert trace.reports == expected


@cocotb.test()
async def timer_compare_steps(dut: Any) -> None:
    """Check unsigned expiry, wrap, time rewrites and intermediate deadlines."""
    step = int(os.environ.get("TIMER_STEP", "1"))
    timer = TimerModel(step)
    body = f"li a0, {MTIME[0]}\n"
    deadlines = (0, (1 << 63) - 1, 1 << 63, (1 << 63) + 1, MASK64)
    points = set()
    for deadline in deadlines:
        body += f"li t0, {deadline}\n sd t0, 8(a0)\n"
        for offset in (-1, 0, 1):
            now = (deadline + offset) & MASK64
            points.add((now, deadline))
            body += f"li t0, {now}\n sd t0, 0(a0)\n"

    # Time crosses a fixed compare forwards and backwards. Fence before
    # sampling mip in software, in addition to checking it on every edge.
    body += "li t0, 1024\n sd t0, 8(a0)\n"
    for now in (256, 1280, 512):
        body += f"li t0, {now}\n sd t0, 0(a0)\n fence iorw, iorw\n read_csr mip\n"

    # Both complete deadlines exceed time. The unguarded low-first
    # intermediate value 0x1_00000010 is already due.
    body += "li t0, 0x180000000\n sd t0, 0(a0)\n"
    for guarded in (True, False):
        body += "li t0, 0x1fffffff0\n sd t0, 8(a0)\n"
        if guarded:
            body += "li t0, -1\n sw t0, 12(a0)\n"
        body += """
            li t0, 16
            sw t0, 8(a0)
            fence iorw, iorw
            read_csr mip
            li t0, 2
            sw t0, 12(a0)
            fence iorw, iorw
            read_csr mip
        """
    trace = await run(dut, body, timer=timer)
    assert not trace.traps
    cover(
        points <= set(timer.history),
        f"missing comparisons {points - set(timer.history)}",
    )
    edges = set(pairwise(timer.history))
    for deadline in deadlines[1:-1]:
        pair = ((deadline - 1, deadline), (deadline - 1 + step, deadline))
        cover(pair in edges, f"natural tick across {deadline:#x} by {step}")
    cover(((MASK64, MASK64), (step - 1, MASK64)) in edges, "maximum to wrap")
    cover(
        any(t < 1024 and n == 1280 and d == c == 1024 for (t, d), (n, c) in edges),
        "forward time rewrite across deadline",
    )
    cover(
        any(t > 1024 and n == 512 and d == c == 1024 for (t, d), (n, c) in edges),
        "backward time rewrite across deadline",
    )
    changes = [d for (_, old), (_, d) in pairwise(timer.history) if old != d]
    assert changes[-7:] == [
        0x1FFFFFFF0,
        0xFFFFFFFFFFFFFFF0,
        0xFFFFFFFF00000010,
        0x200000010,
        0x1FFFFFFF0,
        0x100000010,
        0x200000010,
    ]
    assert [(mip >> 7) & 1 for mip in trace.reports] == [0, 1, 0, 0, 0, 1, 0]
    cocotb.log.info(
        "Checked %d timer edges, step %d, %d comparison points",
        len(timer.history),
        step,
        len(points),
    )


@cocotb.test()
async def timer_alias_accesses(dut: Any) -> None:
    """Read through the opposite alias and reject every +4 doubleword."""
    body = ""
    stores = []
    loads = []
    for aliases in (MTIME, MTIMECMP):
        for source, target in (aliases, aliases[::-1]):
            body += f"li a0, {source}\n li a1, {target}\n"
            for order in ((0, 4), (4, 0)):
                initial = 0xA1B2C3D4_E5F60718
                body += f"""
                    li t0, {initial}
                    sd t0, 0(a0)
                    ld t0, 0(a1)
                    report t0
                """
                stores.append((source, 3, initial))
                loads.append((target, "ld"))
                for offset in order:
                    value = 0x89ABCDEF if offset else 0xFEDCBA98
                    body += f"""
                        li t0, {value}
                        sw t0, {offset}(a0)
                        lw t0, {offset}(a1)
                        report t0
                        lwu t0, {offset}(a1)
                        report t0
                        ld t0, 0(a1)
                        report t0
                    """
                    stores.append((source + offset, 2, value))
                    loads.extend(
                        [
                            (target + offset, "lw"),
                            (target + offset, "lwu"),
                            (target, "ld"),
                        ]
                    )
            body += """
                fault 4, ld t0, 4(a0)
                fault 6, sd t0, 4(a0)
            """
    timer = TimerModel()
    trace = await run(dut, body, timer=timer)
    cover(len(trace.traps) == 8, "both faulting instructions at all four addresses")
    assert trace.traps == [(3, 4), (3, 6)] * 4
    assert len(trace.mmio) == len(stores) + len(loads)
    assert [s[1:] for s in timer.stores] == stores
    assert [(r.addr, r.size) for r in timer.loads] == [
        (addr, 3 if op == "ld" else 2) for addr, op in loads
    ]
    expected = []
    for read, (_, op) in zip(timer.loads, loads):
        value = read.value
        if op == "lw":
            cover(bool(value >> 31), f"negative signed word at {read.addr:#x}")
            value |= MASK64 ^ MASK32
        expected.append(value)
    assert trace.reports == expected
    cocotb.log.info(
        "Timer transfers: %d stores and %d loads, no bus request for +4 ld/sd",
        len(stores),
        len(loads),
    )
