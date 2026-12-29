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
For uncached tiles also check each accepted access and the restart point
when a request interrupts the first store before the write response.
"""

import os
import struct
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
    load,
    slli,
    store,
    vsetvli,
)

from cocotb_tests.vector.test_vec_unit_offhead import enc_vmv_vx, enc_vmv_xs

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from models.zvvm_ref import matrix_word, tile_word  # noqa: E402

UNCACHED_SRC = 0x10000
UNCACHED_DST = 0x12000
SRC = DDR + UNCACHED_SRC
DST = DDR + UNCACHED_DST
IRQ = 0x3000
ROWS = int(os.environ.get("ZVVM_DEBUG_VLEN", "256")) // 32
C_BASE = max(8, ROWS)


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
        dst = UNCACHED_DST if uncached else DST
        step = 1 if op == "tile-span" else 3
        src = UNCACHED_SRC if uncached else SRC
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
            flush = [FENCE, cbo_flush(11)]
            for _ in range((ROWS * step * 4 - 1) // 64):
                flush.extend((addi(11, 11, 64), cbo_flush(11)))
            c.put("flush", *flush, FENCE)

    else:
        # Each nonzero addend distinguishes a lost or repeated execution.
        a, b, old = 0x01010101, 0x01010101, 7
        value = 7 + 4
        if op == "vfwmmacc.vv":
            a, b, old = 0x3E3D41C3, 0x3B014030, 0xBE5FEB97
            value = 0x4285A039
            expect[0x38] = 1
        for r, word in ((0, a), (2, b), *((C_BASE + j, old) for j in range(ROWS))):
            c.put(f"v{r}", *li(10, word), enc_vmv_vx(r, 10))
        c.put("compute", matrix_word(op, C_BASE, 0, 2))
        delay_restore(c, op)
        for j in reversed(range(ROWS)):
            c.put(f"result{j}", enc_vmv_xs(C_BASE + j, 4), store(4, 1, 0x40 + 8 * j, 3))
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
    save = []
    if op == "tile-uncached":
        # Save mepc and vstart before changing the interrupted context.
        save = [
            csrr(27, 0x341),
            store(27, 1, 0x40, 3),
            csrr(27, CSR_VSTART),
            store(27, 1, 0x48, 3),
        ]
    bench.s.program(
        [csrr(27, 0x342), store(27, 1, 0x18, 3), *save, *switch_context(), 0x30200073],
        IRQ,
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
    c.put("empty", FENCE, matrix_word(op, C_BASE, 0, 2))
    c.put("restore", vsetvl(5, 6))


async def run(dut: Any, op: str, event: str = "", target: str = "") -> dict[str, int]:
    """Inject one event and check architectural state through resume."""
    bench = Bench(dut)
    c, expect = setup(bench, op)
    await bench.start()
    states: dict[str, int] = {}
    first_store = target == "first-store"
    injected = False
    for _ in range(10000):
        state = observe(bench, op)
        if state:
            states.setdefault(state, bench.s.cycle)
        # In addition to the state sweep, interrupt immediately after
        # the first store has reached memory, before its response.
        hit = state == target
        if first_store:
            hit = bool(bench.s.effects) and bench.s.effects[-1][1] == UNCACHED_DST
        if hit and not injected:
            if first_store:
                assert int(bench.unit.o_vmem_head_shield.value)
                assert all(addr != UNCACHED_DST for _, addr in bench.s.completed_writes)
                dut._log.info(
                    "Interrupting the first uncached tile store with %s", event
                )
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
                if first_store:
                    assert state_at_halt["dpc"] == c.pc["store"], state_at_halt
                    assert saved[2] == 1, saved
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
        if first_store:
            expect[0x40] = c.pc["store"]
            expect[0x48] = 1
    if op == "tile-uncached":
        # Equal final data would also result from replaying a store.
        accesses = [
            (kind, addr, size)
            for _, kind, addr, size, _, _ in bench.s.transactions
            if UNCACHED_SRC <= addr < UNCACHED_DST + ROWS * 12
        ]
        # The uncached adapter widens normal BRAM reads to aligned
        # doublewords. Writes keep the four-byte element address and size.
        reads = [("read", (UNCACHED_SRC + 12 * i) & ~7, 3) for i in range(ROWS)]
        writes = [("write", UNCACHED_DST + 12 * i, 2) for i in range(ROWS)]
        assert accesses == reads + writes, (event, target, accesses)
    for offset, want in expect.items():
        got = [v for _, a, v in bench.s.effects if a == MMIO + offset]
        assert got == [want], (op, event, target, offset, got, want)
    if op.startswith("tile"):
        uncached = op == "tile-uncached"
        dst = UNCACHED_DST if uncached else DST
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
        if op == "tile-uncached":
            for event in ("irq", "halt"):
                await run(dut, op, event, "first-store")
        for state in trace:
            # The two cached paths each get a full sweep. For BRAM
            # repeat only the additional mask and uncached states.
            if op == "tile-uncached" and state in visited:
                continue
            visited.add(state)
            for event in ("irq", "halt"):
                await run(dut, op, event, state)


@cocotb.test()
async def zvvm_scalar_and_bf16_handoffs(dut: Any) -> None:
    """Back-to-back tile I/O and format conversion under scalar result pressure."""
    bench = Bench(dut)
    c = Code(bench.s.boot)
    width = ROWS * 4
    trigger = SRC + 0x1000
    bench.s.memory.update(enumerate(ROWS.to_bytes(4, "little"), trigger))
    values = [1 + i % 7 for i in range(2 * ROWS)]
    for i, value in enumerate(values):
        bench.s.memory.update(enumerate(struct.pack("<f", value), SRC + i * 4))
    c.put(
        "start",
        *li(1, MMIO),
        *li(2, 0x6600),
        csrw(CSR_MSTATUS, 2),
        csrwi(CSR_FFLAGS, 0),
        *li(9, SRC),
        *li(14, trigger),
        *li(11, DST),
        addi(5, 0, ROWS),
        addi(6, 0, 3),
        slli(6, 6, 57),
        addi(6, 6, 16),
        vsetvli(3, 0, 16),  # e32, m1
    )

    def pressure(base: int, offset: int) -> list[int]:
        # The first scalar load misses. Its return releases four products
        # and a burst of paired ALU writes together. Compute the tile base
        # and stride in that burst and check results from both ALU ports.
        mul = 0x02000033 | (5 << 20) | (26 << 15)
        add_base = 0x33 | (10 << 7) | (base << 15) | (27 << 20)
        return [
            load(26, 14, 0, 2),
            *(mul | (rd << 7) for rd in (20, 21, 28, 29)),
            *(addi(rd, 26, rd) for rd in range(15, 20)),
            addi(22, 26, 11),
            addi(23, 26, 19),
            addi(24, 26, 37),
            addi(25, 26, 41),
            addi(12, 26, 1 - ROWS),
            addi(27, 26, offset - ROWS),
            add_base,
        ]

    for i in range(2):
        c.put(
            f"read{i}",
            *pressure(9, i * width),
            tile_word(False, False, 0, 1, 12, 10, 8 + i),
        )
    c.put(
        "narrow",
        vsetvli(3, 0, 8),  # e16, m1. Read both FP32 registers.
        0x4A8E9057,  # vfncvtbf16.f.f.w v0, v8
        0x4A8E9057 | (4 << 7),
        vsetvli(3, 0, 19),  # e32, m8
        enc_vmv_vx(C_BASE, 0),
        *([enc_vmv_vx(C_BASE + 8, 0)] if ROWS == 16 else []),
        vsetvl(5, 6),
    )
    c.put(
        "multiply",
        matrix_word("vfwmmacc.vv", C_BASE, 0, 4),
        *pressure(11, 0),
        tile_word(True, False, 0, 1, 12, 10, C_BASE),
        vsetvli(3, 0, 8),
        0x4A0E9057 | (C_BASE << 20) | (6 << 7),  # Narrow the first two columns.
        vsetvli(3, 0, 16),
    )
    for i in range(1, ROWS + 1):
        c.put(
            f"write{i}",
            FENCE,
            *pressure(11, i * width),
            tile_word(True, False, 0, 1, 12, 10, 6 if i == ROWS else C_BASE + i),
            FENCE,
            cbo_flush(10),
        )
    c.put("first", FENCE, cbo_flush(11), FENCE)
    for r in range(20, 26):
        c.put(f"check{r}", store(r, 1, 0x40 + 8 * (r - 20), 3))
    c.put("flags", csrr(4, CSR_FFLAGS), store(4, 1, 0x38, 3))
    c.put("done", addi(7, 0, 1), store(7, 1, 8, 3), SPIN)
    bench.s.program(c.words, c.base)
    await bench.start()
    pending = full = swaps = grants = 0
    back = bench.cpu.u_tomasulo
    fp = bench.unit.u_engine.u_fp_exec
    for _ in range(20000):
        pending += int(back.alu2_adapter_result_pending.value)
        full += int(back.alu2_adapter_full.value)
        swaps += int(fp.roll_swap.value)
        grants += int(bench.unit.pop_mx_exec.value)
        await bench.step()
        if any(a == DONE for _, a, _ in bench.s.effects):
            break
    else:
        raise AssertionError(bench.retired[-12:])
    dut._log.info(
        "ALU2 pending %d full %d FP swaps %d matrix grants %d",
        pending,
        full,
        swaps,
        grants,
    )
    if ROWS == 8 and int(fp.Rolling.value) and int(fp.LANES.value) == 4:
        assert swaps >= 3
    expected = [0, ROWS**2, ROWS**2, *(ROWS + k for k in (11, 19, 37, 41))]
    for i, want in enumerate(expected):
        got = [v for _, a, v in bench.s.effects if a == MMIO + 0x38 + 8 * i]
        assert got == [want], (i, got, want)
    # Small positive integers make both the dot sums and narrowing exact.
    cols = [
        struct.pack("<f", sum(values[2 * i + k] * values[2 * j + k] for k in (0, 1)))
        for j in range(ROWS)
        for i in range(ROWS)
    ]
    data = b"".join(cols) + b"".join(x[2:] for x in cols[: 2 * ROWS])
    for i, want in enumerate(data):
        assert bench.s.memory.get(DST + i) == want, (i, want)
    assert grants == 1 and pending and full


@cocotb.test()
async def zvvm_full_int4_tiles(dut: Any) -> None:
    """Read both ends of an LMUL 8 result immediately after each product."""
    # A and B occupy eight registers each. The largest tile at VLEN 512
    # writes the other sixteen. Both aligned placements must work.
    for c_base, a, b in ((0, 16, 24), (16, 0, 8)):
        bench = Bench(dut)
        c = Code(bench.s.boot)
        c.put(
            "enter",
            *li(1, MMIO),
            *li(2, 0x6600),
            csrw(CSR_MSTATUS, 2),
            csrwi(CSR_FFLAGS, 0),
            addi(5, 0, ROWS * 8),
            vsetvli(3, 0, 19),
        )
        # Both halves use high-bit-set nibbles. Unsigned and signed
        # interpretations and the two operands all give distinct sums.
        x = 0x8F63D510
        y = 0xAE217B4F
        c.put("operands", *li(6, x), enc_vmv_vx(a, 6), *li(7, y), enc_vmv_vx(b, 7))
        expect: dict[int, int] = {}

        def nibble(word: int, k: int, unsigned: int) -> int:
            value = (word >> (4 * k)) & 15
            return value if unsigned or value < 8 else value - 16

        for fmt in range(4):
            c.put(
                f"format{fmt}",
                addi(6, 0, fmt),
                slli(6, 6, 57),
                addi(6, 6, 19),
                addi(7, 0, 37 + fmt),
                vsetvl(5, 6),
                enc_vmv_vx(c_base, 7),
            )
            if ROWS == 16:
                c.put(f"upper{fmt}", enc_vmv_vx(c_base + 8, 7))
            c.put(
                f"product{fmt}",
                matrix_word("v8wmmacc.vv", c_base, a, b),
                enc_vmv_xs(c_base + ROWS - 1, 8),
                enc_vmv_xs(c_base, 9),
            )
            value = (
                37
                + fmt
                + 8
                * sum(nibble(x, k, fmt & 2) * nibble(y, k, fmt & 1) for k in range(8))
            )
            offset = 0x40 + 16 * fmt
            c.put(f"read{fmt}", store(8, 1, offset, 3), store(9, 1, offset + 8, 3))
            expect[offset] = expect[offset + 8] = value & ((1 << 64) - 1)
        c.put("done", addi(7, 0, 1), store(7, 1, 8, 3), SPIN)
        bench.s.program(c.words, c.base)
        await bench.start()
        grants = 0
        for _ in range(20000):
            grants += int(bench.unit.pop_mx_exec.value)
            await bench.step()
            if any(a == DONE for _, a, _ in bench.s.effects):
                break
        else:
            raise AssertionError((c_base, bench.retired[-12:]))
        assert grants == 4
        for offset, value in expect.items():
            got = [v for _, addr, v in bench.s.effects if addr == MMIO + offset]
            assert got == [value], (c_base, offset, got, value)
