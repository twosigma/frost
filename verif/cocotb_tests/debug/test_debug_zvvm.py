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


"""Interrupt and halt the hart in each observed Zvvm control state.

Record a reference execution first. Replay it from reset with a separate
request at the first cycle of each state. Both handlers switch vtype and
restore the interrupted state before returning. The resulting data and
flags must still match the reference, including an interrupted element run.
"""

import os
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb_tests.debug.test_debug_vector import (
    CSR_MSTATUS,
    CSR_VL,
    CSR_VTYPE,
    CSR_VSTART,
    CSR_FFLAGS,
    DDR,
    DONE,
    FENCE,
    MMIO,
    SPIN,
    Bench,
    Code,
    addi,
    cbo_flush,
    check_precise,
    csrr,
    csrw,
    csrwi,
    li,
    slli,
    store,
)

from cocotb_tests.vector.test_vec_unit_offhead import enc_vmv_vx, enc_vmv_xs

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from models.zvvm_ref import matrix_word, tile_word  # noqa: E402

SRC = DDR + 0x10000
DST = DDR + 0x12000
IRQ = 0x3000
ROWS = int(os.environ.get("ZVVM_DEBUG_VLEN", "256")) // 32


def vsetvl(rs1: int, rs2: int) -> int:
    """Set vl and restore the complete register form of vtype."""
    return (1 << 31) | (rs2 << 20) | (rs1 << 15) | 0x7057


def switch_context() -> list[int]:
    """Run in another vector configuration, then restore all three CSRs."""
    return [
        csrr(28, CSR_VSTART),
        csrwi(CSR_VSTART, 0),
        csrr(29, CSR_VL),
        csrr(30, CSR_VTYPE),
        # The register form also clears both saved alternate format bits.
        vsetvl(29, 0),
        vsetvl(29, 30),
        csrw(CSR_VSTART, 28),
    ]


def setup(bench: Bench, op: str) -> tuple[Code, dict[int, int]]:
    """Prepare a straight-line test, an MSIP handler and the expected stores."""
    c = Code(bench.s.boot)
    c.put(
        "init",
        *li(1, MMIO),
        *li(2, IRQ),
        csrw(0x305, 2),
        csrwi(0x304, 8),
        *li(2, 0x6608),
        csrw(CSR_MSTATUS, 2),
        csrwi(CSR_FFLAGS, 0),
    )
    c.put(
        "config",
        addi(5, 0, ROWS),
        addi(6, 0, 3),
        slli(6, 6, 57),
        addi(6, 6, 16),
        vsetvl(5, 6),
    )
    expect = {0x20: 0, 0x28: 0x1600000000000010, 0x30: ROWS, 0x38: 0}
    if op.startswith("tile"):
        uncached = op == "tile-uncached"
        dst = 0x12000 if uncached else DST
        step = 1 if op == "tile-span" else 3
        src = 0x10000 if uncached else SRC
        if uncached:
            c.put("mask", addi(10, 0, -1), enc_vmv_vx(0, 10))
        for i in range(ROWS):
            bench.s.memory.update(
                enumerate((0xF010 + i).to_bytes(4, "little"), src + 4 * step * i)
            )
        c.put("ptrs", *li(10, src), *li(11, dst), addi(12, 0, step))
        c.put("load", tile_word(False, False, 0, int(not uncached), 12, 10, 8))
        c.put("store", tile_word(True, False, 0, int(not uncached), 12, 11, 8))
        if uncached:
            c.put("flush", FENCE)
        else:
            c.put("flush", FENCE, cbo_flush(11), addi(11, 11, 64), cbo_flush(11), FENCE)

    else:
        # Each nonzero addend distinguishes a lost or repeated execution.
        a, b, old = 0x01010101, 0x01010101, 7
        value = 7 + 4
        if op == "vfwmmacc.vv":
            a, b, old = 0x3E3D41C3, 0x3B014030, 0xBE5FEB97
            value = 0x4285A039
            expect[0x38] = 1
        for r, word in ((0, a), (2, b), *((8 + j, old) for j in range(ROWS))):
            c.put(f"v{r}", *li(10, word), enc_vmv_vx(r, 10))
        c.put("compute", matrix_word(op, 8, 0, 2))
        delay_restore(c, op)
        for j in reversed(range(ROWS)):
            c.put(f"result{j}", enc_vmv_xs(8 + j, 4), store(4, 1, 0x40 + 8 * j, 3))
            expect[0x40 + 8 * j] = value

    c.put(
        "signature",
        csrr(4, CSR_VSTART),
        store(4, 1, 0x20, 3),
        csrr(4, CSR_VTYPE),
        store(4, 1, 0x28, 3),
        csrr(4, CSR_VL),
        store(4, 1, 0x30, 3),
        csrr(4, CSR_FFLAGS),
        store(4, 1, 0x38, 3),
    )
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3), SPIN)
    bench.s.program(c.words, c.base)
    bench.s.program(
        [csrr(27, 0x342), store(27, 1, 0x18, 3), *switch_context(), 0x30200073], IRQ
    )
    return c, expect


def observe(bench: Bench, op: str) -> str | None:
    """Identify the active state from the real head and executor registers."""
    unit = bench.unit
    if op.startswith("tile"):
        head = unit.u_head_mmu
        insn = int(head.insn_q.value)
        state = int(head.state_q.value)
        if state and (insn & 0x1000005F) == 0x10000007:
            kind = "store" if insn & 32 else "load"
            return f"{kind}-{state}"

    else:
        if int(unit.xs.value):
            return f"head-{int(unit.xs.value)}"
        if int(unit.u_engine.mx_flags_valid.value):
            return "flags"
        if int(unit.pop_mx_exec.value):
            return "issue"
        mx = unit.u_engine.gen_mx_exec.u_matrix_exec
        engine = mx.gen_int_exec
        if op == "vfwmmacc.vv":
            engine = mx.gen_bf16_exec
        if int(engine.state_q.value):
            return f"execute-{int(engine.state_q.value)}"

    return None


def delay_restore(c: Code, op: str) -> None:
    """Reissue with zero VL after the fast head service and check it is inert."""
    c.put("empty_vl", addi(7, 0, 0), vsetvl(7, 6))
    c.put("empty", FENCE, matrix_word(op, 8, 0, 2))
    c.put("restore", vsetvl(5, 6))


async def run(dut: Any, op: str, event: str = "", target: str = "") -> dict[str, int]:
    """Inject one event and check architectural state through resume."""
    bench = Bench(dut)
    c, expect = setup(bench, op)
    await bench.start()
    states: dict[str, int] = {}
    injected = False
    for _ in range(10000):
        state = observe(bench, op)
        if state:
            states.setdefault(state, bench.s.cycle)
        if state == target and not injected:
            injected = True
            if event == "halt":
                await bench.halt()
                state_at_halt = check_precise(bench, c)
                saved = await bench.read_csrs(CSR_VL, CSR_VTYPE, CSR_VSTART)
                empty = (
                    "empty" in c.pc
                    and c.pc["empty"] <= state_at_halt["dpc"] <= c.pc["restore"]
                )
                assert saved[:2] == [0 if empty else ROWS, 0x1600000000000010], saved
                assert 0 <= saved[2] < (ROWS if op.startswith("tile") else 1)
                await bench.progbuf(switch_context())
                assert await bench.read_csrs(CSR_VL, CSR_VTYPE, CSR_VSTART) == saved
                await bench.resume()
            else:
                dut.i_interrupts.value = 1
                await bench.until(
                    lambda: int(bench.cpu.trap_taken.value), 4000, "MSIP entry"
                )
                assert not int(bench.unit.o_vmem_head_shield.value)
                await bench.step()
                dut.i_interrupts.value = 0
        await bench.step()
        if any(a == DONE for _, a, _ in bench.s.effects):
            break
    else:
        raise AssertionError((op, event, target, bench.retired[-12:]))
    assert injected == bool(event)
    assert states
    if event == "irq":
        expect[0x18] = (1 << 63) | 3
    for offset, want in expect.items():
        got = [v for _, a, v in bench.s.effects if a == MMIO + offset]
        assert got == [want], (op, event, target, offset, got, want)
    if op.startswith("tile"):
        uncached = op == "tile-uncached"
        dst = 0x12000 if uncached else DST
        step = 1 if op == "tile-span" else 3
        for i in range(ROWS):
            data = bytes(
                bench.s.memory.get(dst + 4 * step * i + j, 0) for j in range(4)
            )
            assert int.from_bytes(data, "little") == 0xF010 + i, (
                op,
                event,
                target,
                i,
                data,
            )
    return states


@cocotb.test()
async def zvvm_redirects(dut: Any) -> None:
    """Exercise interrupt and debug entry in both tile paths and each available executor."""
    visited: set[str] = set()
    for op in (
        "tile-run",
        "tile-span",
        "tile-uncached",
        "vqmmacc.vv",
        "vfwmmacc.vv",
    ):
        trace = await run(dut, op)
        dut._log.info("Zvvm %s reference states %s", op, trace)
        for state in trace:
            # The two cached paths each get a full sweep. For BRAM
            # repeat only the additional mask and uncached states.
            if op == "tile-uncached" and state in visited:
                continue
            visited.add(state)
            for event in ("irq", "halt"):
                await run(dut, op, event, state)
