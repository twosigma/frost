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

"""Directed and random RISC-V C-extension tests.

Compressed instructions are 16 bits wide, sit on 2-byte boundaries, and have
bits [1:0] != 0b11. The rd' and rs2' fields encode x8-x15 by adding 8 to the
three-bit field.

The tests check committed register values against the op_tables evaluators.
The random stream also checks both retirement packets for paired writes.
The directed streams also check write enables for unchanged values, hints,
restoring pairs and dependent compressed consumers of CSR results.
The random stream uses cocotb's seed and can put instructions in both halves
of a word to exercise bundled dispatch.

Usage: ``./scripts/frost.py cocotb compressed``.
"""

import random
from itertools import product

import cocotb
from cocotb.triggers import RisingEdge, FallingEdge
from typing import Any

from config import MASK_XLEN, NOP_INSTRUCTION, PIPELINE_DEPTH
from encoders.compressed_encode import (
    enc_c_li,
    enc_c_addi,
    enc_c_mv,
    enc_c_add,
    enc_c_sub,
    enc_c_and,
    enc_c_or,
    enc_c_xor,
    enc_c_slli,
    enc_c_srli,
    enc_c_srai,
    enc_c_andi,
    enc_c_nop,
)
from encoders.op_tables import (
    C_ALU_FULL,
    C_ALU_IMM_FULL,
    C_ALU_IMM_LIMITED,
    C_ALU_REG,
)
from encoders.instruction_encode import IType, RType, enc_csr
from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cpu_ooo.perf.csr_state import CSR_CASES, FCSR, MSCRATCH, CsrState
from cocotb_tests.directed import CheckedBins, integer_edges
from cocotb_tests.retirement_stream import Result, run_stream
from models.memory_model import MemoryModel
from cocotb_tests.test_helpers import DUTInterface, TestStatistics
from cocotb_tests.test_common import TestConfig, EVENT_WAIT_BUDGET_CYCLES


async def settle_check_reg(
    dut_if: DUTInterface,
    read_fn: Any,
    reg_name: str,
    expected: int,
    desc: str,
    budget: int = EVENT_WAIT_BUDGET_CYCLES,
) -> None:
    """Poll a committed register until it equals expected or budget expires.

    ROB commit latency varies. Each checked instruction must change its
    register, so a stale value cannot end the poll early. The preceding execute
    helper leaves NOP filler on the instruction bus while this helper waits.

    read_fn returns the masked register value; expected must use the same mask.
    reg_name and desc identify failures. budget is measured in clock cycles.
    """
    for _ in range(budget):
        if read_fn() == expected:
            break
        await RisingEdge(dut_if.clock)
    actual = read_fn()
    if actual != expected:
        raise AssertionError(
            f"FAIL: {desc} - {reg_name} = 0x{actual:08x}, "
            f"expected 0x{expected:08x} (after {budget}-cycle settle window)"
        )
    cocotb.log.info(f"  PASS: {desc} ({reg_name} = 0x{actual:08x})")


class CompressedHarness:
    """Drive compressed instructions into cpu_tb and check committed registers."""

    def __init__(self, dut: Any) -> None:
        """Create the harness for one test."""
        self.dut = dut
        self.dut_if = DUTInterface(dut)
        self.c_nop = enc_c_nop()
        self.nop_packed = (self.c_nop << 16) | self.c_nop

    async def start(
        self, config: TestConfig, registers: list[int] | None = None
    ) -> None:
        """Load x1-x31, start the clock, reset, and feed NOPs.

        Reset does not clear the register file. Initialize every register to avoid
        inheriting values from another test. registers supplies x0-x31 (x0 is
        ignored), or None to load zeros. config sets the clock and reset timing.
        """
        for reg in range(1, 32):
            self.dut_if.write_register(reg, registers[reg] if registers else 0)
        self.dut_if.instruction = NOP_INSTRUCTION

        start_clock_low(self.dut, config.clock_period_ns)
        await self.dut_if.reset_dut(config.reset_cycles)

        # These tests never store, so with empty expected-write queues any
        # DUT store fails the test.
        mem_model = MemoryModel(self.dut)
        cocotb.start_soon(mem_model.driver_and_monitor([]))

        cocotb.log.info("=== Flushing pipeline ===")
        await self.flush_pipeline()
        cocotb.log.info(f"Pipeline flushed, PC = {int(self.dut_if.dut.o_pc.value)}")

    async def flush_pipeline(self) -> None:
        """Feed compressed NOPs while pending instructions drain."""
        for _ in range(PIPELINE_DEPTH * 2):
            await FallingEdge(self.dut_if.clock)
            self.dut_if.instruction = self.nop_packed
            await RisingEdge(self.dut_if.clock)

    async def execute(self, instr_16bit: int, high_16bit: int | None = None) -> None:
        """Drive a word of compressed instructions, followed by NOP filler.

        Wait for word alignment before driving instr_16bit in the low half and
        high_16bit in the high half (C.NOP if None). The low half runs first.
        This does not wait for commit; check polls for the result.
        """
        # With PC[1]=1 and prev_was_compressed_at_lo=1 the CPU reads from
        # instr_buffer rather than i_instr, so an instruction driven now would
        # be ignored. Wait for PC[1]=0.
        while True:
            pc_val = int(self.dut_if.dut.o_pc.value)
            if (pc_val & 0x2) == 0:  # PC[1] == 0, word-aligned
                break
            await FallingEdge(self.dut_if.clock)
            self.dut_if.instruction = self.nop_packed
            await RisingEdge(self.dut_if.clock)

        # The two halves can dispatch together as one bundle.
        high = self.c_nop if high_16bit is None else high_16bit
        packed = (high << 16) | instr_16bit
        await FallingEdge(self.dut_if.clock)
        self.dut_if.instruction = packed
        await RisingEdge(self.dut_if.clock)

        # NOP filler behind the instruction
        for _ in range(PIPELINE_DEPTH + 1):
            await FallingEdge(self.dut_if.clock)
            self.dut_if.instruction = self.nop_packed
            await RisingEdge(self.dut_if.clock)

    async def check(self, reg: int, expected: int, desc: str) -> None:
        """Check that x<reg> commits expected, masked to XLEN bits."""
        await settle_check_reg(
            self.dut_if,
            lambda: self.dut_if.read_register(reg) & MASK_XLEN,
            f"x{reg}",
            expected & MASK_XLEN,
            desc,
        )


async def run_compressed_instruction_test(
    dut: Any, config: TestConfig | None = None
) -> None:
    """Check committed results of directed compressed instructions.

    Each instruction is packed with a C.NOP in the high half of a word.
    config sets the clock and reset timing, or uses defaults if None.
    """
    harness = CompressedHarness(dut)
    await harness.start(config or TestConfig())
    execute_compressed_instr = harness.execute
    check_reg = harness.check

    # ========================================================================
    # Test 1: C.LI (Load Immediate)
    # ========================================================================
    cocotb.log.info("=== Test 1: C.LI ===")
    await execute_compressed_instr(enc_c_li(rd=10, imm=25))
    await check_reg(10, 25, "c.li x10, 25")

    await execute_compressed_instr(enc_c_li(rd=11, imm=-5))
    await check_reg(11, -5, "c.li x11, -5")

    # ========================================================================
    # Test 2: C.ADDI (Add Immediate)
    # ========================================================================
    cocotb.log.info("=== Test 2: C.ADDI ===")
    # x10 = 25 from previous test, add 10 -> 35
    await execute_compressed_instr(enc_c_addi(rd=10, nzimm=10))
    await check_reg(10, 35, "c.addi x10, 10 (25 + 10 = 35)")

    await execute_compressed_instr(enc_c_addi(rd=10, nzimm=-3))
    await check_reg(10, 32, "c.addi x10, -3 (35 - 3 = 32)")

    # ========================================================================
    # Test 3: C.MV (Move Register)
    # ========================================================================
    cocotb.log.info("=== Test 3: C.MV ===")
    await execute_compressed_instr(enc_c_li(rd=12, imm=17))
    await execute_compressed_instr(enc_c_mv(rd=13, rs2=12))
    await check_reg(13, 17, "c.mv x13, x12 (copy 17)")

    # ========================================================================
    # Test 4: C.ADD (Add Registers)
    # ========================================================================
    cocotb.log.info("=== Test 4: C.ADD ===")
    # x10 = 32, x12 = 17, set x10 = x10 + x12 = 49
    await execute_compressed_instr(enc_c_add(rd=10, rs2=12))
    await check_reg(10, 49, "c.add x10, x12 (32 + 17 = 49)")

    # ========================================================================
    # Test 5: C.SUB (Subtract Registers) - uses x8-x15 only
    # ========================================================================
    cocotb.log.info("=== Test 5: C.SUB ===")
    await execute_compressed_instr(enc_c_li(rd=8, imm=31))  # Max positive imm is 31
    await execute_compressed_instr(enc_c_addi(rd=8, nzimm=31))  # 31 + 31 = 62
    await execute_compressed_instr(enc_c_addi(rd=8, nzimm=31))  # 62 + 31 = 93
    await execute_compressed_instr(enc_c_li(rd=9, imm=30))
    await execute_compressed_instr(enc_c_sub(rd_prime=8, rs2_prime=9))
    await check_reg(8, 63, "c.sub x8, x9 (93 - 30 = 63)")

    # ========================================================================
    # Test 6: C.AND (AND Registers)
    # ========================================================================
    cocotb.log.info("=== Test 6: C.AND ===")
    await execute_compressed_instr(enc_c_li(rd=14, imm=0x1F))  # 0b11111
    await execute_compressed_instr(enc_c_li(rd=15, imm=0x0A))  # 0b01010
    await execute_compressed_instr(enc_c_and(rd_prime=14, rs2_prime=15))
    await check_reg(14, 0x0A, "c.and x14, x15 (0x1F & 0x0A = 0x0A)")

    # ========================================================================
    # Test 7: C.OR (OR Registers)
    # ========================================================================
    cocotb.log.info("=== Test 7: C.OR ===")
    await execute_compressed_instr(enc_c_li(rd=14, imm=0x05))  # 0b00101
    await execute_compressed_instr(enc_c_li(rd=15, imm=0x0A))  # 0b01010
    await execute_compressed_instr(enc_c_or(rd_prime=14, rs2_prime=15))
    await check_reg(14, 0x0F, "c.or x14, x15 (0x05 | 0x0A = 0x0F)")

    # ========================================================================
    # Test 8: C.XOR (XOR Registers)
    # ========================================================================
    cocotb.log.info("=== Test 8: C.XOR ===")
    await execute_compressed_instr(enc_c_li(rd=14, imm=0x0F))  # 0b01111
    await execute_compressed_instr(enc_c_li(rd=15, imm=0x03))  # 0b00011
    await execute_compressed_instr(enc_c_xor(rd_prime=14, rs2_prime=15))
    await check_reg(14, 0x0C, "c.xor x14, x15 (0x0F ^ 0x03 = 0x0C)")

    # ========================================================================
    # Test 9: C.SLLI (Shift Left Logical Immediate)
    # ========================================================================
    cocotb.log.info("=== Test 9: C.SLLI ===")
    await execute_compressed_instr(enc_c_li(rd=10, imm=1))
    await execute_compressed_instr(enc_c_slli(rd=10, shamt=4))
    await check_reg(10, 16, "c.slli x10, 4 (1 << 4 = 16)")

    # ========================================================================
    # Test 10: C.SRLI (Shift Right Logical Immediate) - uses x8-x15
    # ========================================================================
    cocotb.log.info("=== Test 10: C.SRLI ===")
    await execute_compressed_instr(enc_c_li(rd=8, imm=31))  # 31 (max single imm)
    await execute_compressed_instr(enc_c_addi(rd=8, nzimm=1))  # 32
    await execute_compressed_instr(enc_c_srli(rd_prime=8, shamt=2))
    await check_reg(8, 8, "c.srli x8, 2 (32 >> 2 = 8)")

    # ========================================================================
    # Test 11: C.SRAI (Shift Right Arithmetic Immediate) - uses x8-x15
    # ========================================================================
    cocotb.log.info("=== Test 11: C.SRAI ===")
    await execute_compressed_instr(enc_c_li(rd=8, imm=-16))
    await execute_compressed_instr(enc_c_srai(rd_prime=8, shamt=2))
    await check_reg(8, -4, "c.srai x8, 2 (-16 >>> 2 = -4)")

    # ========================================================================
    # Test 12: C.ANDI (AND Immediate) - uses x8-x15
    # ========================================================================
    cocotb.log.info("=== Test 12: C.ANDI ===")
    await execute_compressed_instr(enc_c_li(rd=8, imm=0x1F))  # 0b11111
    await execute_compressed_instr(enc_c_andi(rd_prime=8, imm=0x07))  # 0b00111
    await check_reg(8, 0x07, "c.andi x8, 7 (0x1F & 0x07 = 0x07)")

    cocotb.log.info("=== All compressed instruction tests passed! ===")


@cocotb.test()
async def test_compressed_instructions(dut: Any) -> None:
    """Test C extension compressed instruction execution."""
    await run_compressed_instruction_test(dut)


# Every modeled compressed ALU form, as (family, mnemonic).
_COMPRESSED_ALU_FORMS = (
    [("reg", mnemonic) for mnemonic in sorted(C_ALU_REG)]
    + [("full", mnemonic) for mnemonic in sorted(C_ALU_FULL)]
    + [("imm_limited", mnemonic) for mnemonic in sorted(C_ALU_IMM_LIMITED)]
    + [("imm_full", mnemonic) for mnemonic in sorted(C_ALU_IMM_FULL)]
)


def _operand_choices(family: str, mnemonic: str) -> list[tuple[int, int]]:
    """List every legal (rd, rs2 or immediate) pair for one compressed ALU form.

    The rd'/rs2' forms use x8-x15, the full-register forms use rd and rs2
    other than x0, the C.ADDI immediate is nonzero, and shift amounts are 1-63.
    """
    if family == "reg":
        return [(rd, rs2) for rd in range(8, 16) for rs2 in range(8, 16)]
    if family == "full":
        return [(rd, rs2) for rd in range(1, 32) for rs2 in range(1, 32)]
    if family == "imm_limited":
        rds = list(range(8, 16))
        imms = list(range(-32, 32) if mnemonic == "c.andi" else range(1, 64))
    else:
        rds = list(range(1, 32))
        if mnemonic == "c.slli":
            imms = list(range(1, 64))
        elif mnemonic == "c.addi":
            imms = [imm for imm in range(-32, 32) if imm]
        else:
            imms = list(range(-32, 32))
    return [(rd, imm) for rd in rds for imm in imms]


def _compressed_alu_instruction(
    family: str, mnemonic: str, rd: int, operand: int, regs: list[int]
) -> tuple[int, int]:
    """Encode one compressed ALU instruction and model its rd result.

    Returns:
        (16-bit encoding, expected rd value)
    """
    if family in ("reg", "full"):
        encoder, evaluator = (C_ALU_REG if family == "reg" else C_ALU_FULL)[mnemonic]
        rs1_value = 0 if mnemonic == "c.mv" else regs[rd]
        return encoder(rd, operand), evaluator(rs1_value, regs[operand])
    table = C_ALU_IMM_LIMITED if family == "imm_limited" else C_ALU_IMM_FULL
    encoder, evaluator = table[mnemonic]
    rs1_value = 0 if mnemonic == "c.li" else regs[rd]
    return encoder(rd, operand), evaluator(rs1_value, operand & MASK_XLEN)


def _draw_changing_instruction(
    rng: random.Random, family: str, mnemonic: str, regs: list[int]
) -> tuple[int, int, int] | None:
    """Draw operands whose result changes rd, uniformly among those that do.

    Returns:
        (16-bit encoding, rd, expected rd value), or None if no operands of
        the form change any register.
    """
    choices = _operand_choices(family, mnemonic)
    rng.shuffle(choices)
    for rd, operand in choices:
        encoding, expected = _compressed_alu_instruction(
            family, mnemonic, rd, operand, regs
        )
        if expected != regs[rd]:
            return encoding, rd, expected
    return None


def _limited_register_refresh(regs: list[int]) -> tuple[int, int, int]:
    """Build a C.LI that loads x8 with a value no x8-x15 register holds.

    The value is neither 0 nor -1 either, so afterwards every compressed ALU
    form has operands that change a register: x8 is nonzero, differs from
    x9, and is not all ones (the one other value C.SRAI leaves unchanged).

    Returns:
        (16-bit encoding, rd, expected rd value)
    """
    encoder, evaluator = C_ALU_IMM_FULL["c.li"]
    held = {regs[reg] for reg in range(8, 16)}
    for imm in [*range(1, 32), *range(-32, -1)]:
        value = evaluator(0, imm & MASK_XLEN)
        if value not in held:
            return encoder(8, imm), 8, value
    raise AssertionError("x8-x15 hold every candidate C.LI value")


def _draw_high_parcel(
    rng: random.Random, regs: list[int], low: tuple[int, int, int]
) -> tuple[str, int, int, int] | None:
    """Draw an instruction for the high half of a word behind ``low``.

    It runs after the low-half instruction, so it is drawn against the
    registers that instruction leaves and changes its own rd from there. When
    both write one register, require a different final value so the register
    file poll still waits for the second write.

    Returns:
        (mnemonic, 16-bit encoding, rd, expected rd value), or None if the
        draw gives no such instruction
    """
    _, low_rd, low_expected = low
    after_low = regs.copy()
    after_low[low_rd] = low_expected
    family, mnemonic = rng.choice(_COMPRESSED_ALU_FORMS)
    drawn = _draw_changing_instruction(rng, family, mnemonic, after_low)
    if drawn is None or (drawn[1] == low_rd and drawn[2] == regs[low_rd]):
        return None
    return (mnemonic, *drawn)


async def run_random_compressed_test(dut: Any, config: TestConfig) -> None:
    """Check random compressed ALU instructions against the model.

    Each instruction must change its destination so a stale value cannot pass
    the commit check. If a form has no such operands in x8-x15, a checked C.LI
    refreshes x8. A random high-half instruction can dispatch in slot 2; if both
    halves write the same register, check both results in retirement order
    as well as the final register value.

    config.num_loops sets the number of draws. Check the final register file,
    config.min_coverage_count for each recorded form, and nonzero slot-2 dispatch.
    """
    rng = random.Random(cocotb.RANDOM_SEED)
    cocotb.log.info(f"Random compressed stream seeded with {cocotb.RANDOM_SEED}")
    regs = [0] + [rng.getrandbits(64) for _ in range(31)]
    regs[8] = 0
    harness = CompressedHarness(dut)
    await harness.start(config, regs)
    stats = TestStatistics()
    retired: list[tuple[int, int]] = []

    async def drive(mnemonic: str, encoding: int, rd: int, expected: int) -> None:
        regs[rd] = expected
        stats.record_instruction(mnemonic)
        await harness.execute(encoding)
        await harness.check(rd, expected, f"{mnemonic} (0x{encoding:04x})")

    async def drive_pair(
        mnemonic: str,
        encoding: int,
        rd: int,
        expected: int,
        high: tuple[str, int, int, int] | None = None,
    ) -> tuple[str, int, int, int] | None:
        """Drive a low-half instruction with a random high-half one, if drawn."""
        if high is None:
            high = _draw_high_parcel(rng, regs, (encoding, rd, expected))
        if high is None:
            await drive(mnemonic, encoding, rd, expected)
            return None
        high_mnemonic, high_encoding, high_rd, high_expected = high
        regs[rd] = expected
        regs[high_rd] = high_expected
        retired.clear()
        await harness.execute(encoding, high_encoding)
        if high_rd != rd:
            await harness.check(rd, expected, f"{mnemonic} (0x{encoding:04x}), low")
        await harness.check(
            high_rd, high_expected, f"{high_mnemonic} (0x{high_encoding:04x}), high"
        )
        assert retired == [(rd, expected), (high_rd, high_expected)], (
            mnemonic,
            high_mnemonic,
            retired,
        )
        stats.record_instruction(mnemonic)
        stats.record_instruction(high_mnemonic)
        return high

    # ROB allocation for slot 2 fires only when a word's two instructions
    # dispatch as one bundle; alloc_valid is the request struct's MSB.
    slot2_alloc = dut.device_under_test.rob_alloc_req_2
    slot2_valid_shift = len(slot2_alloc) - 1
    slot2_dispatches = 0

    async def monitor_pairs() -> None:
        nonlocal slot2_dispatches
        core = dut.device_under_test
        while True:
            await RisingEdge(harness.dut_if.clock)
            if (int(slot2_alloc.value) >> slot2_valid_shift) & 1:
                slot2_dispatches += 1
            for prefix in ("dbg_commit", "dbg_commit_2"):
                if int(getattr(core, f"{prefix}_valid").value) and int(
                    getattr(core, f"{prefix}_dest_valid").value
                ):
                    assert not int(getattr(core, f"{prefix}_dest_rf").value)
                    dest = int(getattr(core, f"{prefix}_dest_reg").value)
                    value = int(getattr(core, f"{prefix}_value").value)
                    retired.append((dest, value))

    monitor = cocotb.start_soon(monitor_pairs())
    # The independent LI hides a lost ADDI from the final register check.
    await drive_pair("c.addi", enc_c_addi(8, 1), 8, 1, ("c.li", enc_c_li(8, 2), 8, 2))
    word_pairs = 1
    for index in range(config.num_loops):
        family, mnemonic = _COMPRESSED_ALU_FORMS[index % len(_COMPRESSED_ALU_FORMS)]
        drawn = _draw_changing_instruction(rng, family, mnemonic, regs)
        if drawn is None:
            await drive("c.li", *_limited_register_refresh(regs))
            drawn = _draw_changing_instruction(rng, family, mnemonic, regs)
            assert drawn is not None, f"No {mnemonic} operands change a register"
        if rng.random() < 0.5:
            if await drive_pair(mnemonic, *drawn) is not None:
                word_pairs += 1
        else:
            await drive(mnemonic, *drawn)

    for reg in range(1, 32):
        actual = harness.dut_if.read_register(reg) & MASK_XLEN
        assert actual == regs[reg], (
            f"x{reg} = 0x{actual:016x} at the end of the stream, model 0x{regs[reg]:016x}"
        )
    coverage_issues = stats.check_coverage(config.min_coverage_count)
    assert not coverage_issues, "Coverage: " + "; ".join(coverage_issues)
    monitor.cancel()
    cocotb.log.info(
        f"{word_pairs} words carried two instructions; slot 2 dispatched in "
        f"{slot2_dispatches} cycles"
    )
    assert slot2_dispatches, "No word pair dispatched as one bundle"
    cocotb.log.info(stats.report())


@cocotb.test()
async def test_random_compressed_alu_instructions(dut: Any) -> None:
    """Random compressed ALU instructions, each checked against the op_tables model."""
    await run_random_compressed_test(
        dut, TestConfig(num_loops=400, min_coverage_count=5)
    )


def _shift(value: int, width: int, op: str, amount: int) -> int:
    """Compute at the effective width, then sign extend all W results."""
    mask = (1 << width) - 1
    x = value & mask
    if op == "sra" and x >> (width - 1):
        x -= 1 << width
    y = (x << amount if op == "sll" else x >> amount) & mask
    return (y - (1 << width) if y >> (width - 1) else y) & MASK_XLEN


def _scalar_cases(src: int, value: int, width: int) -> list[Result]:
    """Keep x8 for the dependent pairs and x9 for native shifts."""
    key = (width, value)
    cases = [
        Result(enc_c_mv(8, src), 8, value, (*key, "seed")),
        Result(enc_c_mv(8, 8), 8, value, (*key, "identity")),
        Result(enc_c_addi(8, 1), 8, (value + 1) & MASK_XLEN, (*key, "add")),
        Result(enc_c_addi(8, -1), 8, value, (*key, "restore")),
        Result(enc_c_nop(), 0, 0, (*key, "nop")),
        Result(0x0005, 0, 0, (*key, "addi-x0-hint")),
        Result(0x0401, 8, value, (*key, "addi-zero-hint")),
        Result(0x0006, 0, 0, (*key, "slli-x0-hint")),
    ]
    amounts = (0, 31, 32, 63) if width == 64 else (0, 31)
    for reg, n in enumerate(amounts, 2):
        for op, compressed in (
            ("sll", enc_c_slli),
            ("srl", enc_c_srli),
            ("sra", enc_c_srai),
        ):
            expected = _shift(value, width, op, n)
            funct3 = 1 if op == "sll" else 5
            funct7 = 32 if op == "sra" else 0
            imm = IType.encode(
                funct7 << 5 | n, src, funct3, 9, 0x13 if width == 64 else 0x1B
            )
            rr = RType.encode(
                funct7, reg, src, funct3, 9, 0x33 if width == 64 else 0x3B
            )
            cases += [
                Result(imm, 9, expected, (*key, op, "imm", n)),
                Result(rr, 9, expected, (*key, op, "reg", n)),
            ]
            if width == 64:
                # Clear shamt[4:0] of the shift-by-one encoding for the
                # legal HINT excluded by the normal compressed encoders.
                code = compressed(8, n) if n else compressed(8, 1) & ~0x7C
                cases += [
                    Result(enc_c_mv(8, src), 8, value, (*key, op, "reload", n)),
                    Result(code, 8, expected, (*key, op, "compressed", n)),
                ]
    return cases


@cocotb.test()
async def test_unchanged_and_restoring_pairs(dut: Any) -> None:
    """Observe retire and write enables even when the final value is unchanged."""
    rng = random.Random(cocotb.RANDOM_SEED)
    values = [(64, x) for x in integer_edges(64)]
    values += [(32, x | (rng.getrandbits(32) << 32)) for x in integer_edges(32)]
    rng.shuffle(values)
    batches = [values[i : i + 22] for i in range(0, len(values), 22)]
    programs = [
        [
            inst
            for reg, (width, value) in enumerate(batch, 10)
            for inst in _scalar_cases(reg, value, width)
        ]
        for batch in batches
    ]
    bins = CheckedBins("scalar", (inst.key for p in programs for inst in p))
    harness = CompressedHarness(dut)
    regs = [0] + [rng.getrandbits(64) for _ in range(31)]
    regs[2:6] = [0, 31, 32, 63]
    await harness.start(TestConfig(), regs)
    for batch, program in zip(batches, programs, strict=True):
        # Only NOPs are in flight while replacing the read-only source bank.
        for reg, (_, value) in enumerate(batch, 10):
            harness.dut_if.write_register(reg, value)
        await run_stream(harness.dut_if, program, bins)
    bins.finish()


@cocotb.test()
async def test_csr_compressed_consumers(dut: Any) -> None:
    """Decode real Zicsr instructions, checking write intent, rd and readback."""
    rng = random.Random(cocotb.RANDOM_SEED)
    regs = [0] + [rng.getrandbits(64) for _ in range(31)]
    regs[1:5] = [0, 3 << 13, 1, MASK_XLEN]
    harness = CompressedHarness(dut)
    await harness.start(TestConfig(), regs)
    state = CsrState()
    program = [Result(enc_csr(0x300, 2, 2, 0), 0, 0, ("enable-fs",))]
    cases = list(product(CSR_CASES, (0, 8)))
    rng.shuffle(cases)
    for (address, op, field), rd in cases:
        key = (address, op, field, rd)
        operand = field if op & 4 else regs[field]
        old = state.apply(address, op, operand)
        if rd:
            regs[rd] = old
        alias = MSCRATCH if address == MSCRATCH else FCSR
        program += [
            Result(enc_csr(address, field, op, rd), rd, old, (*key, "rmw")),
            Result(enc_c_mv(9, 8), 9, regs[8], (*key, "consumer")),
            Result(enc_c_mv(9, 9), 9, regs[8], (*key, "identity")),
            Result(enc_csr(alias, 0, 2, 10), 10, state.read(alias), (*key, "readback")),
        ]
    bins = CheckedBins("zicsr", (inst.key for inst in program))
    await run_stream(harness.dut_if, program, bins)
    bins.finish()
