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

"""Directed trap and interrupt tests with controlled CSR and interrupt timing.

Machine trap entry writes mepc and mcause, copies mstatus.MIE into MPIE,
clears MIE, and jumps to mtvec. MRET restores MIE from MPIE, sets MPIE,
and returns to mepc. FP cases check paired flag accrual around an illegal
instruction. The IMSIC tests check external versus timer priority at both
privilege levels, including delegated interrupts in S-mode.
The Sstc tests race a timer compare write against HPM counter overflow.

Usage: ``./scripts/frost.py cocotb directed_traps``.

The RVY warm reset cases use the core's reset parameters. Keep the default
RVY options and append the following to FROST_VERILATOR_EXTRA_ARGS with
L and A each set to 0 or 1.

    +define+TEST_RESET_LEAVES=L +define+TEST_RESET_ASYNC_SET=A
    ../verif/cocotb_tests/cpu_ooo/cpu_reset_leaves.sv
"""

import os
from dataclasses import dataclass
from random import Random
from types import SimpleNamespace
from typing import Any

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from cocotb_tests.clock_start import start_clock_low
from config import (
    MASK32,
    MASK_XLEN,
    NOP_INSTRUCTION,
    PIPELINE_DEPTH,
    RVY,
    RVY_HYBRID,
    RVY_TAG_TABLE,
    XLEN,
    pma_cached_limit,
)
from encoders.op_tables import I_ALU
from models.memory_model import MemoryModel
from models.rvy_cap_model import ROOT_META, ROOT_META_PURECAP
from cocotb_tests.test_helpers import DUTInterface, read_port_ram_entry
from cocotb_tests.test_state import TestState
from cocotb_tests.test_common import (
    EVENT_WAIT_BUDGET_CYCLES,
    TestConfig,
    execute_nop,
    feed_instructions,
    wait_for_int_reg_commit,
)
from cocotb_tests.rvy_pointers import rvy_pointer_instructions
from models.rvy_cap_model import pack as rvy_pack


# cpu_tb ties i_boot_addr to zero. Retire 32-bit NOPs during reset
# recovery, then serve fixed addresses for the test and its handlers.
_BOOT_PC = 0
_PROGRAM_PC = 0x480
_MTVEC = 0x1000
_FFLAGS = 0x001
# RVY purecap leaves reset in Capability Pointer Mode: a code pointer written
# whole to mtvec or mepc, and a load's base, must be a capability. The hybrid
# build leaves reset in Integer Pointer Mode, where the addresses serve.
_CAP_MODE = RVY and not RVY_HYBRID


class _ProgramTrace:
    """Addressed instruction source and independent in-order retirement cursor."""

    def __init__(self, interface: DUTInterface) -> None:
        """Bind both combinational retirement ports and start at the boot PC."""
        self.interface = interface
        self.dut = interface.dut
        self.core = self.dut.device_under_test
        self.trap = self.core.trap_unit_inst
        self.csr = self.core.csr_file_inst
        self.ports = [
            SimpleNamespace(
                **{
                    field: getattr(self.core, f"{prefix}_{field}")
                    for field in (
                        "valid",
                        "pc",
                        "dest_valid",
                        "dest_rf",
                        "dest_reg",
                        "value",
                    )
                }
            )
            for prefix in ("dbg_commit", "dbg_commit_2")
        ]
        self.words: dict[int, int] = {}
        self.writes: dict[int, tuple[bool, int, int]] = {}
        self.pending: dict[tuple[int, int], tuple[bool, int, int]] = {}
        self.pc = _PROGRAM_PC  # assembly cursor
        self.next_pc = _BOOT_PC  # next architectural instruction
        self.accepted: set[int] = set()
        self.request: int | None = None
        self.ready = False
        self.taken = False
        self.mret = False
        self.traps = 0
        self.cycle = 0
        self.entry: tuple[int, int, int] | None = None

    def emit(self, word: int, rd: int = 0, value: int = 0, *, fp: bool = False) -> int:
        """Place a word with its independently predicted retirement effect."""
        pc = self.pc
        assert pc not in self.words
        self.words[pc] = word
        if rd or fp:
            # RVY: a capability result is checked whole at the write port.
            whole = RVY and not fp and value > MASK_XLEN
            self.writes[pc] = (fp, rd, value if whole else value & MASK_XLEN)
        self.pc += 4
        return pc

    def marker(self, rd: int, value: int) -> int:
        """Place a signed 12-bit ADDI marker."""
        assert -2048 <= value < 2048
        return self.emit(I_ALU["addi"][0](rd, 0, value), rd, value)

    def pointers(self, root: int, regs: dict[int, int], *, force: bool = False) -> None:
        """RVY purecap: make each register, holding its address, a pointer.

        The sequence of rvy_pointer_instructions; root is overwritten. Nothing
        is placed in the other builds unless force is true.
        """
        if not (_CAP_MODE or force):
            return
        meta = ROOT_META_PURECAP if force else ROOT_META
        auipc, *yaddrw = rvy_pointer_instructions(root, tuple(regs))
        self.emit(auipc, root, rvy_pack(self.pc, meta))
        for word, (reg, addr) in zip(yaddrw, regs.items(), strict=True):
            self.emit(word, reg, rvy_pack(addr, meta))

    def pad(self, count: int) -> None:
        """Unmapped words are NOPs and must still retire in order."""
        self.pc += 4 * count

    async def reset(self, cycles: int) -> None:
        """Observe from reset release, including the wait for o_rst_done."""
        self.dut.i_interrupts_reg.value = 0
        self.interface.instruction = NOP_INSTRUCTION
        self.interface.reset = 1
        for _ in range(cycles):
            await RisingEdge(self.interface.clock)
        self.interface.reset = 0

    def _retire(self, slot: int, port: Any) -> None:
        pc = int(port.pc.value)
        assert pc == self.next_pc, (
            f"cycle {self.cycle}: retired {pc:#x}, expected {self.next_pc:#x}"
        )
        assert pc in self.accepted, f"retired {pc:#x} without an accepted fetch"
        self.accepted.remove(pc)
        expected = self.writes.get(pc)
        dest = None
        if int(port.dest_valid.value):
            fp = bool(int(port.dest_rf.value))
            rd = int(port.dest_reg.value)
            if fp or rd:
                dest = (fp, rd)
        assert dest == (expected[:2] if expected else None), (pc, dest, expected)
        if expected is not None:
            # The CSR commit packet carries the source operand. Its read
            # result reaches the write port one cycle later than other data.
            csr = (self.words[pc] & 0x7F) == 0x73
            if not csr:
                assert int(port.value.value) == expected[2] & MASK_XLEN, (pc, expected)
            due = (self.cycle + (2 if csr else 1), slot)
            assert due not in self.pending
            self.pending[due] = expected
        self.next_pc += 4

    def _check_writeback(self, slot: int) -> None:
        expected = self.pending.pop((self.cycle, slot), None)
        actual = None
        for bank in ("int", "fp"):
            prefix = f"port{slot}_{bank}"
            if int(getattr(self.core, f"{prefix}_we").value):
                rd = int(getattr(self.core, f"{prefix}_addr").value)
                if bank == "fp" or rd:
                    assert actual is None
                    actual = (
                        bank == "fp",
                        rd,
                        int(getattr(self.core, f"{prefix}_data").value),
                    )
        assert actual == expected, (
            f"cycle {self.cycle} port {slot}: write {actual}, expected {expected}"
        )

    async def step(self, *, raise_mtip: bool = False) -> None:
        """One clock, even when the source is blocked. Sample before the flops update."""
        await FallingEdge(self.interface.clock)
        if raise_mtip:
            self.dut.i_interrupts_reg.value = 0b010
        self.ready = self.interface.is_ready()
        self.request = None
        if self.ready:
            pc = int(self.dut.o_pc.value)
            self.interface.instruction = self.words.get(pc, NOP_INSTRUCTION)
            if not int(self.dut.tb_flush.value):
                self.request = pc
                self.accepted.add(pc)

        await RisingEdge(self.interface.clock)
        self.cycle += 1
        assert int(self.dut.o_data_mem_per_byte_wr_en.value) == 0, "unexpected store"
        if self.entry is not None:
            observed = (
                int(self.csr.mepc.value),
                int(self.csr.mcause.value),
                int(self.csr.mtval.value),
            )
            assert observed == self.entry, f"entry {observed}, expected {self.entry}"
            self.entry = None
        self.taken = bool(int(self.core.dbg_trap_taken_raw.value))
        self.mret = bool(int(self.trap.o_mret_taken.value))
        assert not (self.taken and self.mret)
        self.traps += int(self.taken)
        for slot, port in enumerate(self.ports):
            self._check_writeback(slot)
            if int(port.valid.value):
                assert not self.taken, (
                    f"commit on trap edge at PC {int(port.pc.value):#x}"
                )
                self._retire(slot, port)

    def redirect(self, target: int) -> None:
        """Discard speculative fetches, then require a new fetch and retirement at target."""
        observed = int(self.trap.o_trap_target.value)
        assert observed == target, f"redirect to {observed:#x}, expected {target:#x}"
        self.accepted.clear()
        self.next_pc = target

    def check_trap(self, cause: int, tval: int, handler: int) -> None:
        """Check the take and the saved CSR tuple on the following edge."""
        assert self.taken
        record = (
            int(self.trap.o_trap_pc.value),
            int(self.trap.o_trap_cause.value),
            int(self.trap.o_trap_value.value),
        )
        self.entry = (self.next_pc, cause, tval)
        assert record == self.entry, f"trap {record}, expected {self.entry}"
        self.redirect(handler)


if RVY:

    @cocotb.test()
    async def test_directed_rvy_bounded_memory(dut: Any) -> None:
        """Bounds take priority over alignment at retirement and preserve mtval."""
        from encoders.instruction_encode import CSRAddress
        from encoders.op_tables import CSRS

        config = TestConfig()
        interface = DUTInterface(dut)
        start_clock_low(dut, config.clock_period_ns)
        # Set bounds [0x5000, 0x5020) in a0. Each access starts on the
        # last byte. The next instruction is a legal byte store there via
        # the original pointer. Neither instruction may write memory.
        base = 0x5000
        meta = ROOT_META_PURECAP | (1 << 26) | 0x1000 | (0x20 << 14)
        for word, cause in (
            (0x01F52603, 33),  # lw a2, 31(a0)
            (0x00B52FA3, 34),  # sw a1, 31(a0)
            (0x01F5167B, 33),  # ly a2, 31(a0)
            (0x00B52FFB, 34),  # sy a1, 31(a0)
        ):
            trace = _ProgramTrace(interface)
            await trace.reset(config.reset_cycles)
            trace.emit(0x5600007B)  # ymodeswy enters Capability Pointer Mode
            for reg, addr in ((1, _MTVEC), (11, base)):
                trace.marker(reg, addr >> 8)
                trace.emit(I_ALU["slli"][0](reg, reg, 8), reg, addr)
            trace.pointers(30, {1: _MTVEC, 11: base}, force=True)
            trace.emit(CSRS["csrrw"](0, CSRAddress.MTVEC, 1))
            trace.marker(12, 0x235)
            trace.emit(0xE205D57B, 10, rvy_pack(base, meta))  # ybndswi a0, a1, 32
            fault = trace.emit(word)
            trace.emit(0x00B58FA3)  # sb a1, 31(a1)
            trace.pc = _MTVEC
            trace.marker(20, 0x127)
            trace.pad(4)
            for _ in range(500):
                await trace.step()
                if trace.taken:
                    assert trace.traps == 1 and trace.next_pc == fault
                    trace.check_trap(cause, base + 31, _MTVEC)
                if trace.traps and trace.next_pc >= trace.pc:
                    break
            else:
                raise AssertionError(f"no handler retirement for {word:#x}")
            assert interface.read_register(12) == 0x235
            assert interface.read_register(20) == 0x127
            assert not trace.pending and trace.traps == 1


@cocotb.test()
async def test_paired_fp_flags_before_illegal_instruction(dut: Any) -> None:
    """Accrue both slots' flags, exclude a fault and restart after clearing."""
    from encoders.instruction_encode import (
        CSRAddress,
        enc_fadd_s,
        enc_fdiv_s,
        enc_flt_s,
        enc_fmul_s,
        enc_fmv_w_x,
    )
    from encoders.op_tables import CSRS, R_ALU

    config = TestConfig()
    interface = DUTInterface(dut)
    trace = _ProgramTrace(interface)
    start_clock_low(dut, config.clock_period_ns)
    await trace.reset(config.reset_cycles)

    trace.marker(1, _MTVEC >> 8)
    trace.emit(I_ALU["slli"][0](1, 1, 8), 1, _MTVEC)
    trace.pointers(30, {1: _MTVEC})
    trace.emit(CSRS["csrrw"](0, CSRAddress.MTVEC, 1))
    # +0, 1, signaling NaN, 3, least subnormal and greatest finite.
    inputs = (0, 0x3F800000, 0x7F800001, 0x40400000, 1, 0x7F7FFFFF)
    box = 0xFFFFFFFF00000000
    for reg, bits in enumerate(inputs):
        interface.write_register(reg + 8, bits)
        trace.emit(enc_fmv_w_x(reg, reg + 8), reg, box | bits, fp=True)

    # Keep the results together in the ROB behind a long integer divide.
    # Use different divisors to avoid memo hits. One NOP retires beside DIVU.
    dividend = (1 << 63) - 1
    interface.write_register(24, dividend)

    def hold_head(rs2: int, divisor: int) -> None:
        interface.write_register(rs2, divisor)
        trace.emit(CSRS["csrrwi"](0, _FFLAGS, 0))
        trace.pad(4)
        trace.emit(R_ALU["divu"][0](15, 24, rs2), 15, dividend // divisor)
        trace.pad(1)

    read = CSRS["csrrs"]
    hold_head(25, 3)
    dz = trace.emit(enc_fdiv_s(6, 1, 0, rm=0), 6, box | 0x7F800000, fp=True)
    # FLTQ.S on a signaling NaN raises NV even with rd=x0.
    nv = trace.emit(enc_flt_s(0, 2, 1) | (4 << 12))
    trace.emit(read(16, _FFLAGS, 0), 16, 0x18)

    hold_head(26, 5)
    tiny = trace.emit(enc_fdiv_s(6, 4, 3, rm=0), 6, box, fp=True)
    large = trace.emit(enc_fmul_s(7, 5, 3, rm=0), 7, box | 0x7F800000, fp=True)
    trace.emit(read(17, _FFLAGS, 0), 17, 0x07)  # UF, OF and shared NX

    hold_head(27, 7)
    survivor = trace.emit(enc_fdiv_s(6, 1, 0, rm=0), 6, box | 0x7F800000, fp=True)
    # FROST traps on the reserved rounding mode. Neither this instruction
    # nor its speculative legal neighbor may raise NV in the handler.
    bad = enc_fadd_s(7, 2, 1, rm=5)
    fault_pc = trace.emit(bad)
    trace.emit(enc_fadd_s(7, 2, 1, rm=0))
    trace.pc = _MTVEC
    trace.emit(read(18, _FFLAGS, 0), 18, 0x08)
    trace.emit(CSRS["csrrwi"](19, _FFLAGS, 0), 19, 0x08)
    trace.emit(enc_fdiv_s(6, 1, 3, rm=0), 6, box | 0x3EAAAAAB, fp=True)
    trace.emit(read(20, _FFLAGS, 0), 20, 0x01)
    trace.pad(6)
    end = trace.pc
    groups = []
    for _ in range(1100):
        await trace.step()
        retired = [int(p.pc.value) for p in trace.ports if p.valid.value]
        if any(pc in (dz, nv, tiny, large, survivor) for pc in retired):
            groups.append(retired)
        if trace.taken:
            assert trace.traps == 1 and trace.next_pc == fault_pc
            assert fault_pc in trace.accepted
            trace.check_trap(2, bad, _MTVEC)
        if trace.traps and trace.next_pc >= end:
            break
    else:
        raise AssertionError(f"FP retirement stopped at {trace.next_pc:#x}")
    assert not trace.pending and trace.traps == 1
    assert groups == [[dz, nv], [tiny, large], [survivor]], groups


@dataclass(frozen=True)
class _Fault:
    name: str
    pc: int
    cause: int
    tval: int
    handler: int
    mret: int
    poison: int


async def _run_fault_program(
    dut: Any, config: TestConfig, cases: list[tuple[str, int, int]]
) -> None:
    """Run synchronous faults, advancing mepc by one word in each handler."""
    from encoders.instruction_encode import CSRAddress, enc_fmv_w_x
    from encoders.op_tables import CSRS, TRAP_INSTRS

    interface = DUTInterface(dut)
    trace = _ProgramTrace(interface)
    start_clock_low(dut, config.clock_period_ns)
    await trace.reset(config.reset_cycles)
    read, write = CSRS["csrrs"], CSRS["csrrw"]
    illegal = all(cause == 2 for _, _, cause in cases)
    # An sNaN makes both legal FP controls write canonical NaN and raise
    # NV, readily distinguished from the poisoned f3 and accrued DZ.
    fp_inputs = (0x3F800000, 0x7F800001, 0x3F800000, 0x40400000)
    if illegal:
        for reg, bits in enumerate(fp_inputs):
            interface.write_register(8 + reg, bits)
    faults = []
    for i, (name, word, cause) in enumerate(cases):
        handler = _MTVEC + 0x100 * i
        trace.marker(1, handler >> 8)
        trace.emit(I_ALU["slli"][0](1, 1, 8), 1, handler)
        trace.pointers(30, {1: handler})
        trace.emit(write(0, CSRAddress.MTVEC, 1))
        trace.marker(5, 0x50 + i)
        trace.emit(write(0, CSRAddress.MCAUSE, 5))
        poison = 0x330 + i
        trace.marker(3, poison)
        if illegal:
            for reg, bits in enumerate(fp_inputs):
                trace.emit(
                    enc_fmv_w_x(reg, 8 + reg), reg, 0xFFFFFFFF00000000 | bits, fp=True
                )
            trace.emit(CSRS["csrrwi"](0, _FFLAGS, 8))
        trace.pad(8)
        pc = trace.emit(word)
        tval = word if cause == 2 else pc if cause == 3 else 0
        trace.pc = handler
        trace.marker(20, 0x100 + i)
        trace.emit(read(2, CSRAddress.MEPC, 0), 2, rvy_pack(pc) if _CAP_MODE else pc)
        trace.emit(read(3, CSRAddress.MCAUSE, 0), 3, cause)
        trace.emit(read(4, CSRAddress.MTVAL, 0), 4, tval)
        if illegal:
            trace.emit(read(6, _FFLAGS, 0), 6, 8)
        trace.emit(I_ALU["addi"][0](7, 2, 4), 7, pc + 4)
        trace.pointers(30, {7: pc + 4})
        trace.emit(write(0, CSRAddress.MEPC, 7))
        trace.pad(4)
        mret = trace.emit(TRAP_INSTRS["mret"]())
        faults.append(_Fault(name, pc, cause, tval, handler, mret, poison))
        trace.pc = pc + 4
        trace.marker(21, 0x200 + i)
        if illegal and word & 0x7F in (0x53, 0x43):
            # Legal RNE neighbor, preserving opcode, sources and destination.
            trace.emit(word & ~(7 << 12), 3, 0xFFFFFFFF7FC00000, fp=True)
            trace.emit(read(6, _FFLAGS, 0), 6, 0x18)
        trace.pad(8)

    end = trace.pc
    returns = 0
    for _ in range(500 + 300 * len(cases)):
        await trace.step()
        if trace.taken:
            assert trace.traps == returns + 1 <= len(faults), "unexpected trap"
            fault = faults[returns]
            assert trace.next_pc == fault.pc, (fault.name, trace.next_pc, fault.pc)
            assert fault.pc in trace.accepted, (
                f"{fault.name}: fault PC was never supplied"
            )
            trace.check_trap(fault.cause, fault.tval, fault.handler)
            assert int(trace.csr.mcause.value) == 0x50 + returns
            assert interface.read_register(3) == fault.poison
            cocotb.log.info(
                "%s: pc=%#x cause=%d mtval=%#x handler=%#x",
                fault.name,
                fault.pc,
                fault.cause,
                fault.tval,
                fault.handler,
            )
        if trace.mret:
            assert returns < trace.traps, "MRET without fresh trap"
            fault = faults[returns]
            assert trace.next_pc == fault.mret and fault.mret in trace.accepted
            assert interface.read_register(2) == fault.pc
            assert interface.read_register(3) == fault.cause
            assert interface.read_register(4) == fault.tval
            assert interface.read_register(5) == 0x50 + returns
            assert interface.read_register(20) == 0x100 + returns
            if illegal:
                fp = trace.core.ooo_register_files_inst.fp_regfile_inst
                ram = fp.gen_read_port[0].gen_multi_write.read_port_ram
                assert read_port_ram_entry(ram, 3) == 0xFFFFFFFF40400000
                assert int(trace.csr.fflags.value) == 8
                assert interface.read_register(6) == 8
            trace.redirect(fault.pc + 4)
            returns += 1
        if returns == len(faults) and trace.next_pc >= end:
            break
    else:
        raise AssertionError(
            f"fault program stalled at {trace.next_pc:#x}, traps={trace.traps}"
        )
    assert int(dut.o_rst_done.value)
    assert not trace.pending
    assert trace.traps == returns == len(cases)
    assert interface.read_register(21) == 0x200 + returns - 1


async def _check_machine_traps(
    dut: Any, config: TestConfig | None, cases: list[tuple[str, int, int]]
) -> None:
    """Check each faulting word through entry, CSR readback and return."""
    from encoders.op_tables import I_ALU, CSRS, TRAP_INSTRS
    from encoders.instruction_encode import CSRAddress

    config = config or TestConfig()
    dut_if = DUTInterface(dut)
    core = dut.device_under_test
    csr = core.csr_file_inst
    trap = core.trap_unit_inst
    state = TestState()
    nop = 0x00000013
    dut_if.instruction = nop
    dut.i_interrupts_reg.value = 0
    start_clock_low(dut, config.clock_period_ns)
    await dut_if.reset_dut(config.reset_cycles)
    # Empty expected-write queues reject stores by a faulting instruction.
    cocotb.start_soon(MemoryModel(dut).driver_and_monitor([]))

    async def feed(word: int) -> int:
        """Return the request PC that cpu_tb pairs with this word."""
        await FallingEdge(dut_if.clock)
        await dut_if.wait_ready()
        pc = int(dut.o_pc.value)
        dut_if.instruction = word
        await RisingEdge(dut_if.clock)
        return pc

    async def check_redirect(
        name: str, source: int, target: int, *, returning: bool = False
    ) -> None:
        # Check every cycle, including fetch stalls. The first retirement
        # after the take (apart from MRET itself) is on the redirected path.
        taken = False
        for _ in range(EVENT_WAIT_BUDGET_CYCLES):
            await FallingEdge(dut_if.clock)
            dut_if.instruction = nop
            await RisingEdge(dut_if.clock)
            entry = bool(trap.o_trap_taken.value)
            mret = bool(trap.o_mret_taken.value)
            if entry or mret:
                assert not taken and (entry, mret) == (not returning, returning), name
                assert int(trap.o_trap_target.value) == target, name
                if entry:
                    assert int(trap.o_trap_pc.value) == source, name
                taken = True
            if not returning:
                assert not int(dut.o_data_mem_read_enable.value), f"{name}: data read"
                assert not int(core.csr_commit_fire.value), f"{name}: CSR write"
            for prefix in ("dbg_commit", "dbg_commit_2"):
                if not int(getattr(core, f"{prefix}_valid").value):
                    continue
                pc = int(getattr(core, f"{prefix}_pc").value)
                if not returning:
                    assert pc != source, f"{name}: faulting instruction retired"
                    assert not int(getattr(core, f"{prefix}_dest_valid").value), name
                if taken and not (returning and pc == source):
                    assert pc == target, (
                        f"{name}: retired {pc:#x}, expected {target:#x}"
                    )
                    return
        raise AssertionError(f"{name}: no redirect to {target:#x} (taken={taken})")

    addi = I_ALU["addi"][0]
    for _ in range(8):
        await feed(nop)
    await feed(addi(1, 0, 1))
    await feed(I_ALU["slli"][0](1, 1, 12))  # x1 = mtvec = 0x1000
    # RVY: the whole write to mtvec takes a capability (x30 is the scratch).
    for word in rvy_pointer_instructions(30, (1,)):
        await feed(word)
    for index, (name, encoding, cause) in enumerate(cases):
        await feed(CSRS["csrrw"](0, CSRAddress.MTVEC, 1))
        # Exercise both saved MIE states and poison both the cause and its
        # read destination, even between two cases with the same cause.
        mie = MSTATUS_MIE if index % 2 == 0 else 0
        # A write to mstatus can squash younger words. Wait for its readback
        # to retire before issuing the poison writes on the resumed path.
        await feed(
            CSRS["csrrsi" if mie else "csrrci"](4, CSRAddress.MSTATUS, MSTATUS_MIE)
        )
        await wait_for_int_reg_commit(dut, dut_if, state, 4, f"{name}: set MIE")
        await feed(CSRS["csrrwi"](0, CSRAddress.MCAUSE, 31))
        await feed(addi(3, 0, -1))
        await wait_for_int_reg_commit(dut, dut_if, state, 3, f"{name}: poison x3")
        assert int(csr.mcause.value) == 31 and dut_if.read_register(3) == MASK_XLEN
        assert int(csr.mstatus.value) & MSTATUS_MIE == mie
        priv = int(core.csr_priv.value)
        assert priv == 3

        pc = await feed(encoding)
        cocotb.log.info(f"{name}: {encoding:#010x} at {pc:#x}")
        await check_redirect(name, pc, _MTVEC)
        assert int(csr.mepc.value) == pc and int(csr.mcause.value) == cause, name
        if cause == EXC_ILLEGAL_INSTR:
            assert int(csr.mtval.value) == encoding, name
        status = int(csr.mstatus.value)
        assert (status >> 11) & 3 == priv and not status & MSTATUS_MIE
        assert bool(status & MSTATUS_MPIE) == bool(mie)
        for rd, address, expected in (
            (2, CSRAddress.MEPC, pc),
            (3, CSRAddress.MCAUSE, cause),
        ):
            await feed(CSRS["csrrs"](rd, address, 0))
            await wait_for_int_reg_commit(
                dut, dut_if, state, rd, f"{name}: read {address}"
            )
            assert dut_if.read_register(rd) == expected, name

        mret_pc = await feed(TRAP_INSTRS["mret"]())
        await check_redirect(f"MRET after {name}", mret_pc, pc, returning=True)
        assert int(core.csr_priv.value) == priv
        status = int(csr.mstatus.value)
        assert status & MSTATUS_MIE == mie and status & MSTATUS_MPIE
        assert (status >> 11) & 3 == 0, "MRET did not clear MPP"


@cocotb.test()
async def test_machine_trap_mie_round_trip(dut: Any) -> None:
    """Check both saved interrupt-enable states across entry and MRET."""
    from encoders.op_tables import TRAP_INSTRS

    await _check_machine_traps(
        dut,
        None,
        [("ECALL", TRAP_INSTRS["ecall"](), 11), ("EBREAK", TRAP_INSTRS["ebreak"](), 3)],
    )


async def run_directed_trap_test(dut: Any, config: TestConfig | None = None) -> None:
    """Check ECALL and EBREAK entry, handler readback and both MRET paths."""
    from encoders.op_tables import TRAP_INSTRS

    await _run_fault_program(
        dut,
        config or TestConfig(),
        [("ECALL", TRAP_INSTRS["ecall"](), 11), ("EBREAK", TRAP_INSTRS["ebreak"](), 3)],
    )


@cocotb.test()
async def test_directed_trap_handling(dut: Any) -> None:
    """Directed test for machine-mode trap handling (ECALL, EBREAK, MRET)."""
    await run_directed_trap_test(dut)


# ============================================================================
# Directed Test for Interrupt Trap mstatus Behavior
# ============================================================================


async def run_directed_interrupt_trap_test(
    dut: Any, config: TestConfig | None = None
) -> None:
    """Check that interrupt entry saves MIE into MPIE and clears MIE.

    MIE (bit 3) is saved in MPIE (bit 7) and cleared, which blocks further
    machine interrupts while the handler runs in M-mode. After the timer source clears, no machine
    interrupt may remain pending. config uses defaults if None.
    """
    from encoders.op_tables import CSRS
    from encoders.instruction_encode import CSRAddress

    if config is None:
        config = TestConfig(num_loops=100)

    # ========================================================================
    # Initialization
    # ========================================================================
    dut_if = DUTInterface(dut)
    state = TestState()

    dut_if.instruction = 0x00000013  # 32-bit NOP (addi x0, x0, 0)

    state.register_file_current = [0] * 32
    for i in range(1, 32):
        state.register_file_current[i] = (i * 0x11111111) & MASK32

    trap_handler_address = 0x1000
    state.register_file_current[1] = trap_handler_address  # x1 = trap handler addr
    state.register_file_current[2] = 0x80  # x2 = MTIE bit (bit 7 of mie)
    state.register_file_current[3] = 0x08  # x3 = MIE bit (bit 3 of mstatus)

    for i in range(1, 32):
        dut_if.write_register(i, state.register_file_current[i])

    start_clock_low(dut, config.clock_period_ns)

    await dut_if.reset_dut(config.reset_cycles)

    mem_model = MemoryModel(dut)
    cocotb.start_soon(mem_model.driver_and_monitor(state.expected_writes))

    state.register_file_previous = state.register_file_current.copy()

    # ========================================================================
    # Warmup
    # ========================================================================
    cocotb.log.info("=== Warming up pipeline ===")
    for _ in range(8):
        await execute_nop(dut_if, state)

    # RVY: the whole write to mtvec below takes a capability, so x1 becomes a
    # pointer to the handler (x4 is the scratch register).
    await feed_instructions(dut_if, rvy_pointer_instructions(4, (1,)))

    # ========================================================================
    # Step 1: Set up mtvec (trap vector base address)
    # ========================================================================
    cocotb.log.info("=== Setting up mtvec ===")

    enc_csrrw = CSRS["csrrw"]
    instr_csrrw_mtvec = enc_csrrw(0, CSRAddress.MTVEC, 1)  # rd=0, csr=mtvec, rs1=x1

    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrrw_mtvec
    await RisingEdge(dut_if.clock)

    state.register_file_current_expected_queue.append(
        state.register_file_current.copy()
    )
    expected_pc = (state.program_counter_current + 4) & MASK32
    state.program_counter_expected_values_queue.append(expected_pc)
    state.update_program_counter(expected_pc)
    state.advance_register_state()

    cocotb.log.info(f"Set mtvec = 0x{trap_handler_address:08X}")

    for _ in range(PIPELINE_DEPTH):
        await execute_nop(dut_if, state)

    # ========================================================================
    # Step 2: Enable timer interrupt in mie (set MTIE bit 7)
    # ========================================================================
    cocotb.log.info("=== Enabling timer interrupt in mie ===")

    # CSRRW x0, mie, x2 - write 0x80 to mie (MTIE = 1)
    instr_csrrw_mie = enc_csrrw(0, CSRAddress.MIE, 2)

    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrrw_mie
    await RisingEdge(dut_if.clock)

    state.register_file_current_expected_queue.append(
        state.register_file_current.copy()
    )
    expected_pc = (state.program_counter_current + 4) & MASK32
    state.program_counter_expected_values_queue.append(expected_pc)
    state.update_program_counter(expected_pc)
    state.advance_register_state()

    cocotb.log.info("Set mie = 0x80 (MTIE enabled)")

    for _ in range(PIPELINE_DEPTH):
        await execute_nop(dut_if, state)

    # ========================================================================
    # Step 3: Enable global interrupts in mstatus (set MIE bit 3)
    # ========================================================================
    cocotb.log.info("=== Enabling global interrupts in mstatus ===")

    # CSRRW x0, mstatus, x3 - write 0x08 to mstatus (MIE = 1)
    instr_csrrw_mstatus = enc_csrrw(0, CSRAddress.MSTATUS, 3)

    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrrw_mstatus
    await RisingEdge(dut_if.clock)

    state.register_file_current_expected_queue.append(
        state.register_file_current.copy()
    )
    expected_pc = (state.program_counter_current + 4) & MASK32
    state.program_counter_expected_values_queue.append(expected_pc)
    state.update_program_counter(expected_pc)
    state.advance_register_state()

    cocotb.log.info("Set mstatus = 0x08 (MIE enabled)")

    # ========================================================================
    # Step 4: Verify mstatus.MIE is set before triggering interrupt
    # ========================================================================
    cocotb.log.info("=== Verifying mstatus before interrupt ===")

    # CSR write latency varies; require MIE to be set before triggering MTIP.
    for _ in range(PIPELINE_DEPTH * 3):
        await execute_nop(dut_if, state)
        mstatus_before = int(dut.device_under_test.csr_file_inst.mstatus.value)
        if (mstatus_before >> 3) & 1:
            break
    else:
        raise AssertionError(
            f"mstatus.MIE did not become 1: mstatus=0x{mstatus_before:X}"
        )

    mie_before = (mstatus_before >> 3) & 1
    mpie_before = (mstatus_before >> 7) & 1
    cocotb.log.info(
        f"Before interrupt: mstatus=0x{mstatus_before:08X}, "
        f"MIE={mie_before}, MPIE={mpie_before}"
    )

    # ========================================================================
    # Step 5: Trigger timer interrupt by setting mtip
    # ========================================================================
    cocotb.log.info("=== Triggering timer interrupt ===")

    # interrupt_t is {meip, mtip, msip} = {bit2, bit1, bit0}.
    dut.i_interrupts_reg.value = 0b010  # mtip = 1

    cocotb.log.info("Set i_interrupts_reg = 0b010 (mtip=1)")

    # ========================================================================
    # Step 6: Wait for trap to be taken and monitor mstatus
    # ========================================================================
    cocotb.log.info("=== Monitoring trap_taken and mstatus ===")

    trap_detected = False
    for cycle in range(20):
        await RisingEdge(dut_if.clock)

        try:
            trap_taken = int(dut.device_under_test.trap_unit_inst.o_trap_taken.value)
            mstatus_current = int(dut.device_under_test.csr_file_inst.mstatus.value)
            mie_current = (mstatus_current >> 3) & 1
            mpie_current = (mstatus_current >> 7) & 1

            if trap_taken:
                trap_detected = True
                cocotb.log.info(
                    f"Cycle {cycle}: trap_taken=1, mstatus=0x{mstatus_current:08X}, "
                    f"MIE={mie_current}, MPIE={mpie_current}"
                )
                break
            else:
                cocotb.log.info(
                    f"Cycle {cycle}: trap_taken=0, mstatus=0x{mstatus_current:08X}, "
                    f"MIE={mie_current}, MPIE={mpie_current}"
                )
        except Exception as e:
            cocotb.log.warning(f"Cycle {cycle}: Could not read signals: {e}")

    assert trap_detected, "Timer interrupt trap was not taken!"

    # ========================================================================
    # Step 7: Wait one more cycle and verify mstatus.MIE is cleared
    # ========================================================================
    await RisingEdge(dut_if.clock)

    try:
        mstatus_after = int(dut.device_under_test.csr_file_inst.mstatus.value)
        mie_after = (mstatus_after >> 3) & 1
        mpie_after = (mstatus_after >> 7) & 1

        cocotb.log.info(
            f"After trap: mstatus=0x{mstatus_after:08X}, "
            f"MIE={mie_after}, MPIE={mpie_after}"
        )

        if mie_after != 0:
            cocotb.log.error(
                f"BUG DETECTED! mstatus.MIE should be 0 after trap entry, "
                f"but got MIE={mie_after}. mstatus=0x{mstatus_after:08X}"
            )
            cocotb.log.info(f"MPIE={mpie_after} (should be 1, saving old MIE)")

        assert mie_after == 0, (
            f"TRAP BUG: mstatus.MIE should be 0 after interrupt trap entry! "
            f"Got mstatus=0x{mstatus_after:08X} (MIE={mie_after})"
        )
        assert mpie_after == 1, (
            f"TRAP BUG: mstatus.MPIE should be 1 (old MIE value)! "
            f"Got mstatus=0x{mstatus_after:08X} (MPIE={mpie_after})"
        )

        cocotb.log.info("SUCCESS: mstatus.MIE correctly cleared to 0 on trap entry!")
        cocotb.log.info("SUCCESS: mstatus.MPIE correctly set to 1 (old MIE value)!")

    except AttributeError as e:
        cocotb.log.error(f"Could not access internal signals: {e}")
        raise

    # ========================================================================
    # Step 8: Clear the interrupt and verify the pending state drains
    # ========================================================================
    dut.i_interrupts_reg.value = 0b000  # Clear all interrupts

    for _ in range(10):
        await execute_nop(dut_if, state)

    trap_unit = dut.device_under_test.trap_unit_inst
    assert int(trap_unit.m_int_pending.value) == 0, (
        "machine interrupt remained pending after its source cleared"
    )
    assert int(trap_unit.o_trap_taken.value) == 0, (
        "trap re-fired after the timer source cleared"
    )

    cocotb.log.info("=== Interrupt trap mstatus test PASSED! ===")


@cocotb.test()
async def test_directed_interrupt_trap_mstatus(dut: Any) -> None:
    """Check that interrupt trap entry clears mstatus.MIE."""
    await run_directed_interrupt_trap_test(dut)


# ============================================================================
# MRET + Timer Interrupt Ordering Sweep
# ============================================================================


MRET_RACE_TARGET = 0x2000  # mepc written before the MRET
MSTATUS_MIE = 1 << 3
MSTATUS_MPIE = 1 << 7


async def sweep_mret_interrupt_race(
    dut: Any, config: TestConfig | None = None
) -> list[dict[str, Any]]:
    """Sweep MTIP's rise across an MRET and record each offset's retirements.

    Start in M-mode with MIE=1, MPIE=1, MPP=U, MTIE=1, mtvec=0x1000, and
    mepc=0x2000. Hold MTIP high from each offset after the MRET feed.
    Results include interrupt and MRET take cycles, post-entry CSR values,
    and the expected mepc: the PC after the last retired 32-bit instruction,
    or the target if MRET retired last.
    """
    from encoders.op_tables import I_ALU, CSRS, TRAP_INSTRS
    from encoders.instruction_encode import CSRAddress

    if config is None:
        config = TestConfig(num_loops=100)

    nop = 0x00000013
    instr_mret = TRAP_INSTRS["mret"]()
    fire_offsets = range(0, 24)
    window = 40  # feed steps after the MRET before giving up on a take
    post_trap = 8  # feed steps to keep watching after the first take

    enc_addi = I_ALU["addi"][0]
    enc_slli = I_ALU["slli"][0]
    enc_csrrw = CSRS["csrrw"]

    dut_if = DUTInterface(dut)
    clk = dut_if.clock
    d = dut.device_under_test
    trap_unit = d.trap_unit_inst
    csr = d.csr_file_inst
    start_clock_low(dut, config.clock_period_ns)

    # Retirements and control takes, sampled after every rising edge so that
    # stall cycles are not skipped, plus the CSR state one cycle after each
    # take (when the entry's CSR writes are visible).
    events: list[tuple[int, str, int]] = []
    entry_state: list[tuple[int, int, int]] = []
    both_high: list[int] = []
    cycle = [0]

    async def monitor() -> None:
        capture = False
        while True:
            await RisingEdge(clk)
            cycle[0] += 1
            n = cycle[0]
            if capture:
                entry_state.append(
                    (int(csr.mepc.value), int(csr.mcause.value), int(csr.mstatus.value))
                )
            capture = False
            if int(d.dbg_commit_valid.value):
                events.append((n, "commit", int(d.dbg_commit_pc.value)))
            if int(d.dbg_commit_2_valid.value):
                events.append((n, "commit", int(d.dbg_commit_2_pc.value)))
            mret_taken = int(trap_unit.o_mret_taken.value)
            trap_taken = int(trap_unit.o_trap_taken.value)
            if mret_taken and trap_taken:
                both_high.append(n)
            if mret_taken:
                events.append((n, "mret", 0))
            if trap_taken:
                events.append((n, "trap", 0))
                capture = True

    cocotb.start_soon(monitor())

    async def feed(instr: int) -> None:
        await FallingEdge(clk)
        await dut_if.wait_ready()
        dut_if.instruction = instr
        await RisingEdge(clk)

    async def raise_mtip_after(cycles: int) -> None:
        """Raise mtip `cycles` falling edges after the MRET is presented.

        Counting clock edges here, not feed steps, keeps the offset exact
        when wait_ready() stalls the feed.
        """
        for _ in range(cycles):
            await FallingEdge(clk)
        dut.i_interrupts_reg.value = 0b010  # mtip

    async def setup() -> None:
        """Reset, then set mtvec, mepc, mie.MTIE and mstatus with fed instructions."""
        dut.i_interrupts_reg.value = 0
        dut_if.instruction = nop
        await dut_if.reset_dut(config.reset_cycles)
        events.clear()
        entry_state.clear()
        for _ in range(6):
            await feed(nop)
        await feed(enc_addi(1, 0, 1))
        await feed(enc_slli(1, 1, 12))  # x1 = mtvec = 0x1000
        await feed(enc_addi(4, 0, 1))
        await feed(enc_slli(4, 4, 13))  # x4 = mepc = 0x2000
        # RVY: mtvec and mepc take capabilities (x5 is the scratch register).
        for instr in rvy_pointer_instructions(5, (1, 4)):
            await feed(instr)
        await feed(enc_addi(2, 0, 0x80))  # x2 = mie.MTIE
        await feed(enc_addi(3, 0, MSTATUS_MIE | MSTATUS_MPIE))  # x3: MPP = U
        for _ in range(4):
            await feed(nop)
        for csr_address, reg in (
            (CSRAddress.MTVEC, 1),
            (CSRAddress.MEPC, 4),
            (CSRAddress.MIE, 2),
            (CSRAddress.MSTATUS, 3),
        ):
            await feed(enc_csrrw(0, csr_address, reg))
            for _ in range(4):
                await feed(nop)
        # The mstatus write lands after a variable delay; wait for MIE.
        for _ in range(64):
            if int(csr.mstatus.value) & MSTATUS_MIE:
                break
            await feed(nop)
        else:
            raise AssertionError("mstatus.MIE never became 1 during setup")
        for _ in range(4):
            await feed(nop)

    results: list[dict[str, Any]] = []
    for fire_offset in fire_offsets:
        await setup()
        start = cycle[0]
        first_trap_c: int | None = None
        injector = None
        for c in range(window + post_trap):
            await FallingEdge(clk)
            await dut_if.wait_ready()
            dut_if.instruction = instr_mret if c == 0 else nop
            if c == 0:
                injector = cocotb.start_soon(raise_mtip_after(fire_offset))
            await RisingEdge(clk)
            if first_trap_c is None and any(
                kind == "trap" and n > start for n, kind, _ in events
            ):
                first_trap_c = c
            if first_trap_c is not None and c >= first_trap_c + post_trap:
                break
        if injector is not None and not injector.done():
            injector.cancel()
        dut.i_interrupts_reg.value = 0

        traps = [n for n, kind, _ in events if kind == "trap" and n > start]
        mrets = [n for n, kind, _ in events if kind == "mret" and n > start]
        want_mepc = None
        if traps:
            for n, kind, pc in events:
                if n >= traps[0]:
                    break
                if kind == "commit":
                    want_mepc = pc + 4
                elif kind == "mret":
                    want_mepc = MRET_RACE_TARGET
        results.append(
            {
                "fire_offset": fire_offset,
                "traps": [n - start for n in traps],
                "mrets": [n - start for n in mrets],
                "entry": entry_state[0] if entry_state else None,
                "want_mepc": want_mepc,
            }
        )
        entry = entry_state[0] if entry_state else (0, 0, 0)
        cocotb.log.info(
            f"offset={fire_offset:2d} takes={results[-1]['traps']} "
            f"mrets={results[-1]['mrets']} mepc=0x{entry[0]:x} "
            f"want=0x{(want_mepc or 0):x} mcause=0x{entry[1]:x} mstatus=0x{entry[2]:x}"
        )

    assert not both_high, (
        f"o_trap_taken and o_mret_taken both high at cycles {both_high}"
    )
    return results


@cocotb.test()
async def test_directed_mret_interrupt_race(dut: Any) -> None:
    """Sweep MTIP across an MRET and check the first interrupt entry.

    At every offset the interrupt must be taken (none lost), as a machine
    timer interrupt with MIE=0 and MPIE=1 after entry, and mepc must be the PC
    after the last retired instruction. MPP must match the order: M if the
    interrupt is taken before the MRET retires; U if after it, and then mepc
    is on the MRET's target path, the target itself or past the NOPs that
    retired there. The sweep must produce both orders.
    """
    results = await sweep_mret_interrupt_race(dut)
    timer_cause = (1 << 63) | 7
    orders: dict[str, list[int]] = {"interrupt first": [], "mret first": []}
    for r in results:
        offset = r["fire_offset"]
        assert r["traps"], f"offset {offset}: no interrupt taken (mtip stays high)"
        assert r["entry"] is not None, f"offset {offset}: no CSR state after the take"
        mepc, mcause, mstatus = r["entry"]
        mret_first = any(n < r["traps"][0] for n in r["mrets"])
        order = "mret first" if mret_first else "interrupt first"
        mpp = (mstatus >> 11) & 0b11
        assert mcause == timer_cause, (
            f"offset {offset}: mcause=0x{mcause:x}, want machine timer 0x{timer_cause:x}"
        )
        assert mepc == r["want_mepc"], (
            f"offset {offset} ({order}): mepc=0x{mepc:x}, want 0x{(r['want_mepc'] or 0):x}, "
            f"the PC after the last instruction retired before the take"
        )
        if mret_first:
            assert mepc >= MRET_RACE_TARGET, (
                f"offset {offset}: mepc=0x{mepc:x}, but an interrupt after the MRET "
                f"must save a PC on its target path (0x{MRET_RACE_TARGET:x} on)"
            )
            assert mpp == 0, f"offset {offset}: MPP={mpp}, want U after the MRET"
        else:
            assert mpp == 3, (
                f"offset {offset}: MPP={mpp}, want M (taken before the MRET)"
            )
        assert not (mstatus & MSTATUS_MIE), (
            f"offset {offset}: MIE still set after entry"
        )
        assert mstatus & MSTATUS_MPIE, f"offset {offset}: MPIE not set after entry"
        orders[order].append(offset)
    cocotb.log.info(f"Orders by fire offset: {orders}")
    for order, offsets in orders.items():
        assert offsets, (
            f"no offset produced '{order}'; widen the sweep so it crosses the MRET "
            f"take (orders seen: {orders})"
        )


@cocotb.test()
async def test_directed_mret_interrupt_race_no_xret_after_take(dut: Any) -> None:
    """Check that no MRET and no second interrupt are taken after the entry.

    An MRET dispatched in the take cycle can be the ROB head in the entry's
    flush cycle; the flush removes it, so the trap unit must not take it
    there. Once the entry clears MIE, the interrupt must not be taken again.
    """
    results = await sweep_mret_interrupt_race(dut)
    extra: list[tuple[int, list[int], list[int]]] = []
    for r in results:
        if not r["traps"]:
            continue  # test_directed_mret_interrupt_race checks that each offset traps
        first = r["traps"][0]
        if any(n > first for n in r["mrets"]) or len(r["traps"]) != 1:
            extra.append((r["fire_offset"], r["traps"], r["mrets"]))
    assert not extra, (
        "an MRET or a second interrupt was taken after the entry "
        f"(offset, takes, mrets): {extra}"
    )


# ============================================================================
# Interrupt Resume PC Around a Waiting WFI
# ============================================================================


WFI_AT = 0x2000  # MRET target: the WFI is fetched here
M_VECTOR = 0x1000
S_VECTOR = 0x3000
EXC_ILLEGAL_INSTR = 2
INT_MACHINE_TIMER = (1 << 63) | 7
INT_SUPERVISOR_TIMER = (1 << 63) | 5
INT_SUPERVISOR_SOFTWARE = (1 << 63) | 1
SERIAL_WFI_WAIT = 4  # riscv_pkg::serial_state_e
MTIP = 0b010  # interrupt_t = {meip, mtip, msip}
CSR_STVEC = 0x105
CSR_STIMECMP = 0x14D
CSR_MIDELEG = 0x303
CSR_MVIP = 0x309
CSR_MENVCFG = 0x30A
CSR_MEPC = 0x341
CSR_MTVEC = 0x305
# CSRs that hold a code pointer: with RVY a whole write gives them a capability.
CODE_POINTER_CSRS = (CSR_MTVEC, CSR_STVEC, CSR_MEPC)
WFI_SCRATCH_REG = 31  # holds the root capability while a pointer is made


class WfiBench:
    """cpu_tb driver for the WFI resume-PC tests.

    It feeds instructions one fetch at a time, records every trap take with
    whether a WFI was the valid ROB head and whether it targeted S, and
    captures mepc, mcause, sepc and scause one cycle after each take.
    """

    def __init__(self, dut: Any) -> None:
        """Start the clock and the take monitor."""
        from encoders.op_tables import I_ALU, CSRS, TRAP_INSTRS

        self.dut = dut
        self.config = TestConfig(num_loops=100)
        self.dut_if = DUTInterface(dut)
        self.clk = self.dut_if.clock
        self.core = dut.device_under_test
        self.nop = 0x00000013
        self.mret = TRAP_INSTRS["mret"]()
        self.wfi = TRAP_INSTRS["wfi"]()
        self.addi = I_ALU["addi"][0]
        self.slli = I_ALU["slli"][0]
        self.csrrw = CSRS["csrrw"]
        self.csrrs = CSRS["csrrs"]
        self.takes: list[tuple[bool, bool]] = []  # (WFI at the valid head, to S)
        self.entries: list[tuple[int, int, int, int]] = []  # mepc, mcause, sepc, scause
        start_clock_low(dut, self.config.clock_period_ns)
        cocotb.start_soon(self._monitor())

    async def _monitor(self) -> None:
        trap_unit = self.core.trap_unit_inst
        csr = self.core.csr_file_inst
        capture = False
        while True:
            await RisingEdge(self.clk)
            if capture:
                self.entries.append(
                    (
                        int(csr.mepc.value),
                        int(csr.mcause.value),
                        int(csr.sepc.value),
                        int(csr.scause.value),
                    )
                )
            capture = bool(int(trap_unit.o_trap_taken.value))
            if capture:
                wfi_head = bool(int(self.core.rob_head_is_wfi.value)) and bool(
                    int(self.core.head_valid.value)
                )
                self.takes.append((wfi_head, bool(int(trap_unit.o_trap_to_s.value))))

    async def feed(self, instr: int) -> None:
        """Present one instruction to the next fetch."""
        await FallingEdge(self.clk)
        await self.dut_if.wait_ready()
        self.dut_if.instruction = instr
        await RisingEdge(self.clk)

    async def write_csr(self, address: int, rd: int, value: int, op: str = "w") -> None:
        """Write or set CSR bits using scratch register rd, then feed NOPs.

        Build value from a signed 12-bit ADDI immediate and SLLI steps of
        at most 31 bits. With RVY the value written to a code-pointer CSR is
        made a capability first (WFI_SCRATCH_REG is overwritten).
        """
        shift = 0
        while value >> shift > 0x7FF:
            shift += 1
        assert (value >> shift) << shift == value, f"cannot build 0x{value:x}"
        await self.feed(self.addi(rd, 0, value >> shift))
        while shift:
            step = min(shift, 31)
            await self.feed(self.slli(rd, rd, step))
            shift -= step
        if int(address) in CODE_POINTER_CSRS:
            assert op == "w" and rd != WFI_SCRATCH_REG
            for instr in rvy_pointer_instructions(WFI_SCRATCH_REG, (rd,)):
                await self.feed(instr)
        encode = self.csrrw if op == "w" else self.csrrs
        await self.feed(encode(0, address, rd))
        for _ in range(4):
            await self.feed(self.nop)

    async def reset(self) -> None:
        """Reset the core with no interrupt pending and mtime at 0."""
        self.dut.i_interrupts_reg.value = 0
        self.dut.i_mtime_reg.value = 0
        self.dut_if.instruction = self.nop
        await self.dut_if.reset_dut(self.config.reset_cycles)
        for _ in range(6):
            await self.feed(self.nop)
        self.takes.clear()
        self.entries.clear()

    def predict_not_taken(self, pc: int) -> None:
        """Make the bimodal and TAGE predictors say not taken for pc.

        Disabling branch prediction suppresses only the BTBs and ITTAGE; PD
        still redirects on these two direction predictors. Reset leaves their
        RAMs alone, and random start fills them. PC[10:1] selects the bimodal
        counter. TAGE also hashes history into its index, so empty its tables.
        """
        front = self.core.if_stage_inst
        bimodal = front.u_fetch_dir_4b.gen_bank[(pc >> 1) & 3]
        row = (pc >> 3) & 0xFF
        bimodal.u_pred_ram.ram[row].value = 0
        bimodal.u_upd_ram.ram[row].value = 0
        for bank in range(2):
            for table in range(4):
                tage = front.u_tage_predictor.gen_bank[bank].gen_table[table]
                for ram in (tage.u_lookup_copy.ram, tage.u_train_copy.ram):
                    for entry in range(len(ram)):
                        ram[entry].value = 0

    async def enter_wfi(self, mstatus: int) -> None:
        """Write mepc and mstatus, MRET, and feed a WFI at the MRET target."""
        from encoders.instruction_encode import CSRAddress

        await self.write_csr(CSRAddress.MEPC, 3, WFI_AT)
        await self.write_csr(CSRAddress.MSTATUS, 4, mstatus)
        await self.feed(self.mret)
        for _ in range(40):
            await FallingEdge(self.clk)
            await self.dut_if.wait_ready()
            at_target = int(self.dut.o_pc.value) == WFI_AT
            self.dut_if.instruction = self.wfi if at_target else self.nop
            await RisingEdge(self.clk)
            if at_target:
                return
        raise AssertionError(f"the MRET never redirected fetch to 0x{WFI_AT:x}")

    async def raise_mtip_after(self, cycles: int) -> None:
        """Raise mtip after `cycles` falling edges."""
        for _ in range(cycles):
            await FallingEdge(self.clk)
        self.dut.i_interrupts_reg.value = 0b010


async def _timer_wfi(
    dut: Any, *, mie: bool, not_taken_pc: int | None = None
) -> WfiBench:
    """Return to M at WFI_AT with MTIE set and MIE restored from MPIE.

    A branch at not_taken_pc is predicted not taken. The predictors are set
    right after reset, before fetch can read them for that branch.
    """
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    await bench.reset()
    if not_taken_pc is not None:
        bench.predict_not_taken(not_taken_pc)
    await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
    await bench.write_csr(CSRAddress.MIE, 2, 1 << 7)
    await bench.enter_wfi((3 << 11) | (int(mie) << 7))
    assert bench.core.csr_priv.value == 3
    assert bench.core.csr_mie.value == 1 << 7
    assert bool(bench.core.csr_mstatus_mie_direct.value) == mie
    assert not bench.core.interrupt_pending.value
    return bench


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_second_wfi_after_wake_keeps_its_pc(dut: Any) -> None:
    """A timer waking the first WFI must save the second WFI's PC and count one."""
    bench = await _timer_wfi(dut, mie=True)
    await bench.feed(bench.wfi)
    await bench.feed(bench.addi(8, 8, 1))
    await bench.feed(bench.nop)
    await ClockCycles(bench.clk, 12)  # Drain older retire counts before sampling.
    await FallingEdge(bench.clk)
    core = bench.core
    rob = core.u_tomasulo.u_rob
    assert rob.serial_state.value == SERIAL_WFI_WAIT and rob.head_pc.value == WFI_AT
    assert rob.head_next_valid.value and rob.head_next_is_wfi.value
    assert rob.head_next_pc.value == WFI_AT + 4
    counter = core.csr_file_inst.instret_counter
    before = int(counter.value)
    dut.i_interrupts_reg.value = MTIP
    for _ in range(16):
        await RisingEdge(bench.clk)
        cocotb.log.info(
            f"head={int(rob.head_pc.value):#x} state={int(rob.serial_state.value)} "
            f"commit={rob.commit_en.value} hold={rob.i_commit_hold.value} "
            f"seed={core.wfi_resume_seed.value} trap={core.trap_taken.value} "
            f"resume={int(core.interrupt_resume_pc.value):#x}"
        )
        if core.trap_taken.value:
            break
    else:
        raise AssertionError("MTIP never trapped")
    # Allow the trap's staged retire count to reach minstret before the handler.
    await ClockCycles(bench.clk, 3)
    dut.i_interrupts_reg.value = 0
    mepc, cause, _, _ = bench.entries[0]
    delta = int(counter.value) - before
    cocotb.log.info(
        f"mcause={cause:#x} mepc={mepc:#x} minstret={before}->{before + delta}"
    )
    assert cause == INT_MACHINE_TIMER
    assert (mepc, delta) == (WFI_AT + 4, 1)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_wfi_wake_survives_branch_recovery(dut: Any) -> None:
    """A single MTIP sample must wake WFI even if a younger BEQ recovers.

    The BEQ is always taken, so it recovers only if predicted not taken.
    """
    from encoders.op_tables import BRANCHES

    bench = await _timer_wfi(dut, mie=False, not_taken_pc=WFI_AT + 4)
    core = bench.core
    rob = core.u_tomasulo.u_rob
    await bench.feed(BRANCHES["beq"](0, 0, 8))
    await bench.feed(bench.nop)
    for _ in range(32):
        await FallingEdge(bench.clk)
        if rob.i_early_recovery_en.value:
            break
    else:
        raise AssertionError("BEQ never started early recovery")
    assert core.early_mispredict_pc.value == WFI_AT + 4
    assert rob.serial_state.value == SERIAL_WFI_WAIT and rob.head_pc.value == WFI_AT
    # With mtimecmp=UINT64_MAX the registered compare is high for one tick at wrap.
    dut.i_interrupts_reg.value = MTIP
    for cycle in range(32):
        await RisingEdge(bench.clk)
        if cycle < 4:
            cocotb.log.info(
                f"head={int(rob.head_pc.value):#x} state={int(rob.serial_state.value)} "
                f"wake={rob.i_interrupt_pending.value} recovery={rob.i_early_recovery_en.value} "
                f"flush={rob.i_flush_en.value} commit={rob.commit_en.value}"
            )
        assert bool(rob.i_interrupt_pending.value) == (cycle == 0)
        assert not core.trap_taken.value
        if rob.commit_en.value:
            assert rob.head_pc.value == WFI_AT
            return
        if cycle == 0:
            await FallingEdge(bench.clk)
            dut.i_interrupts_reg.value = 0

    raise AssertionError(
        "WFI failed to retire after the one-cycle MTIP during recovery"
    )


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_mideleg_clear_traps_before_lr(dut: Any) -> None:
    """Clearing mideleg.SSI must trap to M before the following LR.D."""
    from encoders.instruction_encode import CSRAddress
    from encoders.op_tables import CSRS, JUMPS
    from models.memory_model import poke_dut_memory_dword

    bench = WfiBench(dut)
    await bench.reset()
    core = bench.core
    csr = core.csr_file_inst
    trap = core.trap_unit_inst
    target = 0x2000
    poke_dut_memory_dword(dut, 0x400, 42)
    await bench.feed(bench.addi(11, 0, 0x400))
    await bench.feed(bench.addi(10, 0, 1))
    await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
    await bench.write_csr(CSRAddress.MEPC, 2, target)
    await bench.write_csr(CSR_MIDELEG, 3, 2)
    await bench.write_csr(CSRAddress.MIE, 4, 2)
    await bench.write_csr(CSRAddress.MIP, 5, 2)
    await bench.write_csr(CSRAddress.MSTATUS, 6, 0x1808)  # MPP=M, MIE=1, MPIE=0
    await ClockCycles(bench.clk, 12)  # Let the mstatus flush complete.
    assert csr.mideleg.value == csr.mie.value == csr.mip.value == 2
    assert int(csr.mstatus.value) & 0x1888 == 0x1808
    assert bench.dut_if.read_register(10) == 1
    await bench.feed(CSRS["csrrci"](0, CSR_MIDELEG, 2))
    lr_pc = int(dut.o_pc.value) + 4
    await bench.feed(0x1005B52F)  # lr.d a0, (a1)
    assert dut.o_pc.value == lr_pc
    await bench.feed(bench.mret)
    assert dut.o_pc.value == lr_pc + 4
    returned = False
    for _ in range(40):
        await FallingEdge(bench.clk)
        bench.dut_if.instruction = (
            JUMPS["jal"](0, 0) if dut.o_pc.value == target else bench.nop
        )
        if trap.o_mret_taken.value:
            assert trap.o_trap_target.value == target
            returned = True
        if trap.ssip_m_enabled.value and core.head_valid.value:
            cocotb.log.info(
                f"SSI enabled for M head={int(core.rob_trap_pc.value):#x} "
                f"armed={trap.m_take_armed_q.value} shield={trap.i_amo_at_head.value} "
                f"commit={core.rob_commit_valid_raw.value} mret={trap.o_mret_taken.value} "
                f"trap={trap.o_trap_taken.value}"
            )
        if bench.entries or (
            core.dbg_commit_valid.value and core.dbg_commit_pc.value == target
        ):
            break
    else:
        raise AssertionError("neither trap entry nor retirement at the MRET target")
    a0 = bench.dut_if.read_register(10)
    cocotb.log.info(
        f"lr_pc={lr_pc:#x} a0={a0} returned={returned} MIE={csr.mstatus_mie.value} "
        f"mideleg={int(csr.mideleg.value):#x} mip={int(csr.mip.value):#x} entries={bench.entries}"
    )
    assert csr.mideleg.value == 0 and csr.mip.value == 2
    assert bench.entries and bench.entries[0][:2] == (lr_pc, INT_SUPERVISOR_SOFTWARE)
    assert a0 == 1 and not returned


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(write=["mip", "mvip", "mie", "mscratch"])
async def test_interrupt_first_pending_on_csr_refresh_before_lr(
    dut: Any, write: str
) -> None:
    """An empty pre-write sample must not let LR.D shield a new interrupt."""
    from encoders.instruction_encode import CSRAddress
    from encoders.op_tables import CSRS
    from models.memory_model import poke_dut_memory_dword

    bench = WfiBench(dut)
    await bench.reset()
    core = bench.core
    poke_dut_memory_dword(dut, 0x400, 42)
    await bench.feed(bench.addi(11, 0, 0x400))
    await bench.feed(bench.addi(10, 0, 1))
    await bench.feed(bench.addi(4, 0, 1 << 7))
    await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
    if write == "mscratch":
        await bench.write_csr(CSRAddress.MIE, 2, 1 << 7)
    elif write != "mie":
        await bench.write_csr(CSRAddress.MIE, 2, 2)
    await bench.write_csr(CSRAddress.MSTATUS, 3, 0x1808)
    await ClockCycles(bench.clk, 12)
    assert not core.interrupt_pending.value

    if write in ("mie", "mscratch"):
        address: int = CSRAddress.MIE if write == "mie" else CSRAddress.MSCRATCH
        await bench.feed(bench.csrrw(0, address, 4))
        cause = INT_MACHINE_TIMER
    else:
        address = CSRAddress.MIP if write == "mip" else CSR_MVIP
        await bench.feed(CSRS["csrrsi"](0, address, 2))
        cause = INT_SUPERVISOR_SOFTWARE
    await bench.feed(0x1005B52F)  # lr.d a0, (a1)
    lr_pc = int(dut.o_pc.value)
    await bench.feed(bench.mret)
    bench.dut_if.instruction = bench.nop

    for _ in range(32):
        await FallingEdge(bench.clk)
        if core.csr_irq_update_q.value:
            break
        assert not core.interrupt_pending.value
    else:
        raise AssertionError("CSR refresh never started")
    assert core.u_dispatch.i_hold.value, "refresh must be reserved at CSR commit"
    if cause == INT_MACHINE_TIMER:
        # MTIP first rises after the write, on the first possible dispatch.
        assert not core.interrupt_pending.value
        dut.i_interrupts_reg.value = MTIP
    await RisingEdge(bench.clk)
    assert core.interrupt_pending.value and core.u_dispatch.i_hold.value
    for _ in range(16):
        await FallingEdge(bench.clk)
        assert not core.trap_unit_inst.o_mret_taken.value
        if bench.entries:
            break
    assert bench.entries and bench.entries[0][:2] == (lr_pc, cause)
    assert bench.dut_if.read_register(10) == 1


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_withdrawn_mtip_keeps_m_ahead_of_s(dut: Any) -> None:
    """Dropping MTIP after MRET must leave M-target SEI ahead of delegated SSI."""
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    await bench.reset()
    core = bench.core
    csr = core.csr_file_inst
    trap = core.trap_unit_inst
    target = 0x2000
    await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
    await bench.write_csr(CSR_STVEC, 2, S_VECTOR)
    await bench.write_csr(CSRAddress.MEPC, 3, target)
    await bench.write_csr(CSR_MIDELEG, 4, 2)
    await bench.write_csr(CSRAddress.MIE, 5, 0x282)
    await bench.write_csr(CSRAddress.MIP, 6, 0x202)
    # MPP=U, MIE=SIE=0 at reset. Both targets become eligible in U.
    dut.i_interrupts_reg.value = MTIP
    await bench.feed(bench.mret)
    bench.dut_if.instruction = bench.nop
    for _ in range(32):
        await FallingEdge(bench.clk)
        if trap.o_mret_taken.value:
            assert csr.mip.value == csr.mie.value == 0x282 and csr.mideleg.value == 2
            cocotb.log.info(
                f"MRET to U at {int(trap.o_trap_target.value):#x}, mip=0x282"
            )
        if trap.m_take_armed_q.value and trap.s_take_armed_q.value:
            break
    else:
        raise AssertionError("M and S never armed together")
    assert core.csr_priv.value == 0 and not bench.takes
    assert trap.m_int_cause.value == INT_MACHINE_TIMER
    assert (
        trap.mtip_enabled.value
        and trap.seip_m_enabled.value
        and trap.ssip_s_enabled.value
    )
    dut.i_interrupts_reg.value = 0
    await RisingEdge(bench.clk)
    assert csr.mip.value == 0x202 and trap.seip_m_enabled.value
    sampled = (
        f"{int(trap.m_sources_q.value):#x}" if hasattr(trap, "m_sources_q") else "n/a"
    )
    cocotb.log.info(
        f"mip=0x282->0x202 sampled={sampled} "
        f"pick={int(trap.m_int_sel.value):#x} eligible={trap.m_int_eligible.value} "
        f"save_m={trap.o_trap_save_m.value} save_s={trap.o_trap_save_s.value} "
        f"target={int(trap.o_trap_target.value):#x}"
    )
    await ClockCycles(bench.clk, 8)
    assert bench.entries
    mepc, mcause, sepc, scause = bench.entries[0]
    cocotb.log.info(
        f"first entry mepc={mepc:#x} mcause={mcause:#x} sepc={sepc:#x} scause={scause:#x}"
    )
    _, to_s = bench.takes[0]
    assert not to_s and mepc == target
    assert mcause == (1 << 63) | 9  # MTIP was withdrawn before the take.


@cocotb.test()
async def test_directed_interrupt_at_illegal_wfi_resumes_at_it(dut: Any) -> None:
    """An interrupt taken at an illegal WFI saves the WFI's own PC.

    A WFI in U-mode is illegal and has not executed, so a machine timer
    interrupt that wins the take over its illegal-instruction exception must
    save mepc = the WFI's PC, as the exception does. MTIP rises 0 to 23 clock
    cycles after the WFI is fetched; the sweep must include interrupts taken
    with the WFI at the ROB head.
    """
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    at_head: list[int] = []
    for offset in range(24):
        await bench.reset()
        await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
        await bench.write_csr(CSRAddress.MIE, 2, 1 << 7)  # MTIE
        await bench.enter_wfi(0)  # MPP = U, MIE = MPIE = 0
        injector = cocotb.start_soon(bench.raise_mtip_after(offset))
        for _ in range(40):
            await bench.feed(bench.nop)
            if bench.entries:
                break
        if not injector.done():
            injector.cancel()
        dut.i_interrupts_reg.value = 0
        assert bench.entries, f"offset {offset}: no trap taken"
        mepc, mcause, _, _ = bench.entries[0]
        wfi_head, _ = bench.takes[0]
        cocotb.log.info(
            f"offset={offset:2d} mcause=0x{mcause:x} mepc=0x{mepc:x} wfi_at_head={wfi_head}"
        )
        assert mcause in (EXC_ILLEGAL_INSTR, INT_MACHINE_TIMER), (
            f"offset {offset}: mcause=0x{mcause:x}"
        )
        assert mepc == WFI_AT, (
            f"offset {offset}: mcause=0x{mcause:x} saved mepc=0x{mepc:x}, want the "
            f"illegal WFI's PC 0x{WFI_AT:x}"
        )
        if mcause == INT_MACHINE_TIMER and wfi_head:
            at_head.append(offset)
    assert at_head, (
        "no offset took the interrupt with the illegal WFI at the ROB head; widen "
        "the sweep"
    )
    cocotb.log.info(f"interrupt taken at the illegal WFI for offsets {at_head}")


@cocotb.test()
async def test_directed_interrupt_after_s_entry_at_wfi_saves_the_handler(
    dut: Any,
) -> None:
    """An M interrupt after S interrupt entry must save the S handler's address.

    Sweep a delegated Sstc timer interrupt across a WFI in S-mode, including
    takes that leave WFI at the ROB head during the entry's flush cycle.
    Raise MTIP immediately after each entry, before a handler instruction
    retires; mepc must point to the first S handler instruction.
    """
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    at_head: list[int] = []

    async def raise_stip_after(cycles: int) -> None:
        for _ in range(cycles):
            await FallingEdge(bench.clk)
        dut.i_mtime_reg.value = 1 << 17  # past stimecmp

    for offset in range(12):
        await bench.reset()
        await bench.write_csr(CSRAddress.MTVEC, 1, M_VECTOR)
        await bench.write_csr(CSR_STVEC, 2, S_VECTOR)
        await bench.write_csr(CSR_MIDELEG, 5, 1 << 5)  # STI to S
        await bench.write_csr(CSRAddress.MIE, 6, (1 << 7) | (1 << 5))  # MTIE, STIE
        await bench.write_csr(CSR_MENVCFG, 7, 1 << 63, op="s")  # STCE
        await bench.write_csr(CSR_STIMECMP, 8, 1 << 16)  # above mtime (0)
        await bench.enter_wfi((1 << 11) | (1 << 1))  # MPP = S, SIE = 1, MIE = 0
        injector = cocotb.start_soon(raise_stip_after(offset))
        for _ in range(40):
            await bench.feed(bench.nop)
            if bench.takes:
                break
        assert bench.takes, f"offset {offset}: the S timer interrupt was never taken"
        dut.i_interrupts_reg.value = 0b010  # mtip, right after the S entry
        for _ in range(40):
            await bench.feed(bench.nop)
            if len(bench.entries) >= 2:
                break
        if not injector.done():
            injector.cancel()
        dut.i_interrupts_reg.value = 0
        assert len(bench.entries) >= 2, (
            f"offset {offset}: the machine timer interrupt was not taken: {bench.takes}"
        )
        (wfi_head, to_s), (_, second_to_s) = bench.takes[0], bench.takes[1]
        _, _, sepc, scause = bench.entries[0]
        mepc, mcause, _, _ = bench.entries[1]
        cocotb.log.info(
            f"offset={offset:2d} S entry at WFI={wfi_head} scause=0x{scause:x} "
            f"sepc=0x{sepc:x}; M entry mcause=0x{mcause:x} mepc=0x{mepc:x}"
        )
        assert to_s and scause == INT_SUPERVISOR_TIMER, (
            f"offset {offset}: first take to S={to_s}, scause=0x{scause:x}"
        )
        if wfi_head:
            # WFI_AT when the take lands in the WFI's first cycle at the head
            # (it has not executed), WFI_AT + 4 once it waits there.
            assert sepc in (WFI_AT, WFI_AT + 4), (
                f"offset {offset}: sepc=0x{sepc:x}, want the WFI's PC or PC + 4"
            )
            at_head.append(offset)
        assert not second_to_s and mcause == INT_MACHINE_TIMER, (
            f"offset {offset}: second take to S={second_to_s}, mcause=0x{mcause:x}"
        )
        assert mepc == S_VECTOR, (
            f"offset {offset}: mepc=0x{mepc:x}, want the S handler entry 0x{S_VECTOR:x} "
            "(no handler instruction retired before the take)"
        )
    assert at_head, "no S entry was taken with the WFI at the ROB head; widen the sweep"
    cocotb.log.info(f"S entries taken at the WFI for offsets {at_head}")


# ============================================================================
# Directed Test for CSRSI enables MIE while interrupt pending
# ============================================================================


async def run_directed_csrsi_enable_mie_test(
    dut: Any, config: TestConfig | None = None
) -> None:
    """Directed test for CSRSI enabling MIE while interrupt is already pending.

    A timer interrupt is pending with MIE=0, and CSRSI mstatus, 0x8 enables
    MIE. The interrupt must be taken once the write lands, and trap entry
    must leave MIE=0 and MPIE=1.
    """
    from encoders.op_tables import CSRS
    from encoders.instruction_encode import CSRAddress

    if config is None:
        config = TestConfig(num_loops=100)

    dut_if = DUTInterface(dut)
    state = TestState()
    dut_if.instruction = 0x00000013  # 32-bit NOP (addi x0, x0, 0)

    state.register_file_current = [0] * 32
    for i in range(1, 32):
        state.register_file_current[i] = (i * 0x11111111) & MASK32

    trap_handler_address = 0x1000
    state.register_file_current[1] = trap_handler_address
    state.register_file_current[2] = 0x80  # MTIE

    for i in range(1, 32):
        dut_if.write_register(i, state.register_file_current[i])

    start_clock_low(dut, config.clock_period_ns)
    await dut_if.reset_dut(config.reset_cycles)

    mem_model = MemoryModel(dut)
    cocotb.start_soon(mem_model.driver_and_monitor(state.expected_writes))

    state.register_file_previous = state.register_file_current.copy()

    # Warmup
    cocotb.log.info("=== Warming up pipeline ===")
    for _ in range(8):
        await execute_nop(dut_if, state)

    # RVY: the whole write to mtvec below takes a capability, so x1 becomes a
    # pointer to the handler (x4 is the scratch register).
    await feed_instructions(dut_if, rvy_pointer_instructions(4, (1,)))

    # Set up mtvec
    cocotb.log.info("=== Setting up mtvec ===")
    enc_csrrw = CSRS["csrrw"]
    instr_csrrw_mtvec = enc_csrrw(0, CSRAddress.MTVEC, 1)
    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrrw_mtvec
    await RisingEdge(dut_if.clock)
    state.register_file_current_expected_queue.append(
        state.register_file_current.copy()
    )
    expected_pc = (state.program_counter_current + 4) & MASK32
    state.program_counter_expected_values_queue.append(expected_pc)
    state.update_program_counter(expected_pc)
    state.advance_register_state()

    for _ in range(3):
        await execute_nop(dut_if, state)

    # Enable timer interrupt in mie
    cocotb.log.info("=== Enabling timer interrupt in mie ===")
    instr_csrrw_mie = enc_csrrw(0, CSRAddress.MIE, 2)
    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrrw_mie
    await RisingEdge(dut_if.clock)
    state.register_file_current_expected_queue.append(
        state.register_file_current.copy()
    )
    expected_pc = (state.program_counter_current + 4) & MASK32
    state.program_counter_expected_values_queue.append(expected_pc)
    state.update_program_counter(expected_pc)
    state.advance_register_state()

    for _ in range(3):
        await execute_nop(dut_if, state)

    # Assert the timer interrupt before enabling MIE.
    cocotb.log.info("=== Asserting timer interrupt (MIE still 0) ===")
    dut.i_interrupts_reg.value = 0b010  # mtip = 1

    # Require MIE=0; a missing signal must fail this check.
    mstatus_before = int(dut.device_under_test.csr_file_inst.mstatus.value)
    cocotb.log.info(f"Before CSRSI: mstatus=0x{mstatus_before:08X}")
    assert (mstatus_before & 0x8) == 0, "MIE should be 0 before CSRSI!"

    # A few NOPs with the interrupt pending and MIE=0; no trap should fire.
    for _ in range(3):
        await execute_nop(dut_if, state)

    # Verify no trap has been taken (MIE=0).
    trap_taken = int(dut.device_under_test.trap_unit_inst.o_trap_taken.value)
    cocotb.log.info(f"Before CSRSI: trap_taken={trap_taken} (should be 0)")
    assert trap_taken == 0, "Trap should not be taken with MIE=0!"

    # Execute CSRSI mstatus, 0x8 to enable MIE
    cocotb.log.info("=== Executing CSRSI mstatus, 0x8 (enable MIE) ===")
    enc_csrsi = CSRS["csrrsi"]
    instr_csrsi_mstatus = enc_csrsi(0, CSRAddress.MSTATUS, 0x8)  # Set bit 3 (MIE)

    await FallingEdge(dut_if.clock)
    await dut_if.wait_ready()
    dut_if.instruction = instr_csrsi_mstatus
    await RisingEdge(dut_if.clock)
    # Park a NOP after the CSRSI. Repeated CSRSIs would re-enable MIE in
    # the handler and cause a trap loop.
    dut_if.instruction = 0x00000013

    # The interrupt waits for the serialized CSR write to land from the
    # registered commit bus, so trap latency varies.
    cocotb.log.info("=== Waiting for CSRSI commit + interrupt trap ===")
    trap_seen_cycle = -1
    for cycle in range(100):
        await RisingEdge(dut_if.clock)
        try:
            trap_taken = int(dut.device_under_test.trap_unit_inst.o_trap_taken.value)
            mstatus = int(dut.device_under_test.csr_file_inst.mstatus.value)
            csr_fire = int(dut.device_under_test.csr_commit_fire.value)
            if csr_fire or trap_taken:
                cocotb.log.info(
                    f"Cycle {cycle}: trap_taken={trap_taken}, "
                    f"csr_commit_fire={csr_fire}, mstatus=0x{mstatus:08X}"
                )
            if trap_taken:
                trap_seen_cycle = cycle
                cocotb.log.info(f">>> Trap detected at cycle {cycle}")
                break
        except Exception as e:
            cocotb.log.warning(f"Cycle {cycle}: Could not read signals: {e}")

    assert trap_seen_cycle >= 0, (
        "CSRSI+TRAP BUG: no trap taken within 100 cycles of the CSRSI "
        "(MIE enable never took effect or pending interrupt not delivered)"
    )

    # mstatus updates on the edge after trap_taken asserts; give it two edges
    # so the registered trap state settles before the final check.
    await RisingEdge(dut_if.clock)
    await RisingEdge(dut_if.clock)

    try:
        mstatus_final = int(dut.device_under_test.csr_file_inst.mstatus.value)
        mie_final = (mstatus_final >> 3) & 1
        mpie_final = (mstatus_final >> 7) & 1
        cocotb.log.info(
            f"Final: mstatus=0x{mstatus_final:08X}, MIE={mie_final}, MPIE={mpie_final}"
        )

        if mie_final != 0:
            cocotb.log.error(
                f"BUG: MIE should be 0 after trap entry, got MIE={mie_final}! "
                f"mstatus=0x{mstatus_final:08X}"
            )

        assert mie_final == 0, (
            f"CSRSI+TRAP BUG: MIE should be 0 after trap! Got mstatus=0x{mstatus_final:08X}"
        )
        assert mpie_final == 1, (
            f"CSRSI+TRAP BUG: MPIE should be 1! Got mstatus=0x{mstatus_final:08X}"
        )

        cocotb.log.info("SUCCESS: MIE correctly cleared after CSRSI + trap!")

    except Exception as e:
        cocotb.log.error(f"Final check failed: {e}")
        raise

    dut.i_interrupts_reg.value = 0b000

    for _ in range(10):
        await execute_nop(dut_if, state)

    cocotb.log.info("=== CSRSI enable MIE test complete ===")


@cocotb.test()
async def test_directed_csrsi_enable_mie(dut: Any) -> None:
    """Directed test for CSRSI enabling MIE while interrupt pending."""
    await run_directed_csrsi_enable_mie_test(dut)


# ============================================================================
# Directed Test for Illegal Instruction Trapping (mcause=2)
# ============================================================================


async def run_directed_illegal_instruction_test(
    dut: Any, config: TestConfig | None = None
) -> None:
    """Require a fresh fault and no architectural side effects per illegal word."""
    from encoders.instruction_encode import (
        RType,
        IType,
        SType,
        BType,
        FPType,
        R4Type,
        FPFunct7,
        Opcode,
    )

    illegal_cases = [
        ("unknown opcode 0x7F", IType.encode(0, 0, 0, 0, 0b1111111)),
        ("bad funct3=010 in BRANCH", BType.encode(0, 0, 0, 0b010, 0x63)),
        ("bad funct7=0x7F in OP", RType.encode(0b1111111, 0, 0, 0b000, 0, 0x33)),
        # funct3=111 is reserved in LOAD and STORE at both XLENs. Do not use
        # 011: at RV64 it is LD/SD, a legal 8-byte access that does not trap.
        ("bad funct3=111 in LOAD", IType.encode(0, 0, 0b111, 0, 0x03)),
        ("bad funct3=111 in STORE", SType.encode(0, 0, 0, 0b111, 0x23)),
        # Retain the x0 cases and exercise a writable, poisoned rd as well.
        ("bad OP with rd=x5", RType.encode(0b1111111, 0, 0, 0b000, 5, 0x33)),
        ("bad LOAD with rd=x5", IType.encode(0, 0, 0b111, 5, 0x03)),
        # FP reserved rounding mode: rm=101 on FADD.S (OPC_OP_FP arithmetic)
        ("reserved rm=5 in FADD.S", FPType.encode(FPFunct7.FADD_S, 2, 1, 5, 3)),
        # FP reserved rounding mode: rm=110 on FMADD.S (FMA opcode)
        ("reserved rm=6 in FMADD.S", R4Type.encode(0, 2, 1, 6, 3, Opcode.FMADD, fmt=0)),
    ]

    await _run_fault_program(
        dut, config or TestConfig(), [(name, word, 2) for name, word in illegal_cases]
    )


@cocotb.test()
async def test_directed_illegal_instruction(dut: Any) -> None:
    """Check fresh illegal traps, preserved destinations and flags, and legal FP controls."""
    await run_directed_illegal_instruction_test(dut)


# ============================================================================
# Directed Test for Precise Interrupt Entry (mepc off-by-one detector)
# ============================================================================
# The trap unit arms an interrupt one cycle early so the ROB commit hold
# is active on the take edge. Both combinational commit ports must be quiet.
# The older registered writes can still be reaching the architectural RAM.


async def run_directed_interrupt_commit_race_test(
    dut: Any, config: TestConfig | None = None, mode: str = "alu"
) -> None:
    """Inject MTIP on consecutive clock offsets, including blocked fetches.

    Only instruction delivery is ready-gated. Every edge checks retirement
    against the supplied 32-bit program, including all padding NOPs.
    """
    from encoders.op_tables import CSRS, LOADS
    from encoders.instruction_encode import CSRAddress
    from models.memory_model import poke_dut_memory_dword

    config = config or TestConfig()
    interface = DUTInterface(dut)
    start_clock_low(dut, config.clock_period_ns)
    mem_base = 0x400
    marker_regs = range(5, 32)
    timer_cause = (1 << (XLEN - 1)) | 7
    fire_offsets = range(40)
    obs = 56
    blocked = []

    def check_regs(expected: list[int], where: str) -> None:
        for reg, want in enumerate(expected):
            value = interface.read_register(reg)
            assert value == want, f"{where} x{reg}={value:#018x}, expected {want:#018x}"

    # Preserve the uninterrupted stream. The second pass interleaves a
    # serializing CSR read to exercise backpressure with markers in flight.
    # Both passes start with a clean control and get distinct register data.
    scenarios = [
        (serialize, fire)
        for serialize in (False, True)
        for fire in (None, *fire_offsets)
    ]
    for generation, (serialize, fire) in enumerate(scenarios):
        trace = _ProgramTrace(interface)
        await trace.reset(config.reset_cycles)
        before = [0, _MTVEC, 0x80, 0x08, mem_base]
        markers = []
        for reg in marker_regs:
            before.append(0xD00D_1234_0000_0000 | (generation << 8) | reg)
            interface.write_register(reg, before[reg])
            i = reg - 5
            if mode == "load":
                magnitude = 0x19990000 | (generation << 8) | i
            else:
                magnitude = 0x40 + (0 if fire is None else fire + 1) * 48 + i
            # Include negative ADDI immediates and sign-extending LW results.
            markers.append(-magnitude if bool(i % 2) != serialize else magnitude)
        if mode == "load":
            # Deposit both 32-bit words of a BRAM row together.
            for i in range(0, len(markers), 2):
                high = markers[i + 1] if i + 1 < len(markers) else 0
                poke_dut_memory_dword(
                    dut, mem_base + i * 4, (high << 32) | (markers[i] & MASK32)
                )

        trace.pad(6)
        trace.marker(1, 1)
        trace.emit(I_ALU["slli"][0](1, 1, 12), 1, _MTVEC)
        for reg in range(2, 5):
            trace.marker(reg, before[reg])
        if _CAP_MODE:
            # mtvec and the loads' base take capabilities. Every other
            # register is a marker, so x2 is the scratch and is remade.
            trace.pointers(2, {1: _MTVEC, 4: mem_base})
            trace.marker(2, before[2])
        trace.pad(6)
        for reg, csr in enumerate(
            (CSRAddress.MTVEC, CSRAddress.MIE, CSRAddress.MSTATUS), 1
        ):
            trace.emit(CSRS["csrrw"](0, csr, reg))
            trace.pad(4)
        stream = trace.pc
        marker_pcs = []
        for i, reg in enumerate(marker_regs):
            if serialize and i == 6:
                trace.emit(CSRS["csrrs"](0, CSRAddress.MSCRATCH, 0))
            marker_pcs.append(trace.pc)
            if mode == "load":
                trace.emit(LOADS["lw"][0](reg, 4, 4 * i), reg, markers[i])
            else:
                trace.marker(reg, markers[i])

        # Zero is the clock immediately after the final setup word is
        # accepted. No wait_ready calls or instruction-count delays follow.
        for _ in range(600):
            await trace.step()
            assert trace.traps == 0 and not trace.mret
            if trace.request == stream - 4:
                break
        else:
            raise AssertionError(f"setup did not reach stream at {stream:#x}")
        assert int(dut.o_rst_done.value)
        label = f"{mode} serialize={serialize} fire={fire}"
        check_regs(before, f"{label} prestream")

        trap_cycle = None
        resume = None
        for cycle in range(obs):
            await trace.step(raise_mtip=cycle == fire)
            assert not trace.mret, label
            if cycle == fire and not trace.ready:
                blocked.append((serialize, cycle))
            if trace.taken:
                assert fire is not None and cycle >= fire and trace.traps == 1, label
                trap_cycle = cycle
                resume = trace.next_pc
                assert int(trace.core.dbg_interrupt_resume_pc.value) == resume, label
                trace.check_trap(timer_cause, 0, _MTVEC)
        dut.i_interrupts_reg.value = 0

        if fire is None:
            assert trace.traps == 0 and trace.next_pc >= trace.pc, (
                "incomplete clean stream"
            )
            count = len(markers)
        else:
            assert trace.traps == 1 and trap_cycle is not None and resume is not None, (
                f"{label}: missing MTIP in {obs} cycles"
            )
            assert trace.entry is None and int(trace.csr.mepc.value) == resume, label
            assert int(trace.csr.mcause.value) == timer_cause, label
            assert int(trace.csr.mtval.value) == 0, label
            # resume is the independent retirement cursor, including the
            # optional CSR and all NOPs. mepc has already matched it exactly.
            count = sum(pc < resume for pc in marker_pcs)
        assert not trace.pending, label
        expected = before.copy()
        for i in range(count):
            expected[5 + i] = markers[i] & MASK_XLEN
        check_regs(expected, label)
        cocotb.log.info(
            "%s trap=%s expected resume=%s committed=%d",
            label,
            trap_cycle,
            hex(resume) if resume is not None else "clean",
            count,
        )

    cocotb.log.info("%s MTIP offsets with ready low: %s", mode, blocked)
    assert any(serialized for serialized, _ in blocked), (
        f"{mode}: no injection during backpressure"
    )


@cocotb.test()
async def test_directed_interrupt_commit_race(dut: Any) -> None:
    """Check exact MTIP resume PC and full-width integer state across an ALU stream."""
    await run_directed_interrupt_commit_race_test(dut, mode="alu")


@cocotb.test()
async def test_directed_interrupt_commit_race_loads(dut: Any) -> None:
    """Run the same precise-interrupt sweep across a stream of loads.

    The stream is `lw` instructions whose results come through the load queue
    and data memory.
    """
    await run_directed_interrupt_commit_race_test(dut, mode="load")


@cocotb.test()
async def test_directed_line_end_short_window(dut: Any) -> None:
    """Fetch across a 32-byte fetch-line end in cpu_tb must deliver every word.

    Both a direct MRET to the last word of a 32-byte fetch line (0x71c) and
    sequential fetch arriving there from an odd word (0x70c) trigger if_stage's
    single-word realignment window. cpu_tb must serve 0x71c as a short window
    and advance by +4 so the instruction at 0x720 is neither dropped nor
    re-fetched as a NOP.
    """
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    cases = (
        # (mepc target, privilege mode, register base, count)
        (0x71C, 0, 5, 3),  # direct landing on line end: 0x71c, 0x720, 0x724
        (0x70C, 1, 10, 7),  # sequential crossing: 0x70c..0x71c..0x724
    )
    line_end = 0x71C
    for target, mode, reg_base, count in cases:
        await bench.reset()
        for reg in range(reg_base, reg_base + count):
            bench.dut_if.write_register(reg, 0)
        await bench.write_csr(CSRAddress.MEPC, 3, target)
        await bench.write_csr(CSRAddress.MSTATUS, 4, mode << 11)
        await bench.feed(bench.mret)

        seen_pcs: list[int] = []
        fed = 0
        line_end_need_word1: int | None = None
        short_window_seen = False
        for _ in range(60):
            await FallingEdge(bench.clk)
            if (
                fed > 0
                and int(dut.tb_short_q.value) == 1
                and int(dut.tb_req_pc_q.value) == line_end
                and int(dut.i_instr_word1_ready.value) == 0
            ):
                short_window_seen = True
            await bench.dut_if.wait_ready()
            pc = int(dut.o_pc.value)
            if fed == 0:
                if pc == target:
                    if pc == line_end:
                        line_end_need_word1 = int(dut.o_fetch_need_word1.value)
                    bench.dut_if.instruction = bench.addi(reg_base, 0, 0x20)
                    seen_pcs.append(pc)
                    fed = 1
                else:
                    bench.dut_if.instruction = bench.nop
            else:
                if pc == line_end:
                    line_end_need_word1 = int(dut.o_fetch_need_word1.value)
                bench.dut_if.instruction = bench.addi(reg_base + fed, 0, 0x20 + fed)
                seen_pcs.append(pc)
                fed += 1
            await RisingEdge(bench.clk)
            if fed == count:
                break

        assert fed == count, f"MRET to 0x{target:x} never reached target"
        for _ in range(40):
            await bench.feed(bench.nop)

        expected_pcs = [target + 4 * i for i in range(count)]
        assert seen_pcs == expected_pcs, (
            f"target=0x{target:x}: fetched PCs {[hex(p) for p in seen_pcs]}, "
            f"expected {[hex(p) for p in expected_pcs]}"
        )
        assert line_end_need_word1 == 0, (
            f"target=0x{target:x}: o_fetch_need_word1={line_end_need_word1} at "
            f"0x{line_end:x}, expected 0"
        )
        assert short_window_seen, (
            f"target=0x{target:x}: cpu_tb did not serve short window at 0x{line_end:x}"
        )
        assert int(bench.core.csr_priv.value) == mode, (
            f"target=0x{target:x}: csr_priv={int(bench.core.csr_priv.value)}, "
            f"expected {mode}"
        )
        for i in range(count):
            got = bench.dut_if.read_register(reg_base + i)
            want = 0x20 + i
            assert got == want, (
                f"target=0x{target:x} pc=0x{target + 4 * i:x}: "
                f"x{reg_base + i}=0x{got:x}, expected 0x{want:x}"
            )


@cocotb.test()
async def test_directed_line_end_protected_entry(dut: Any) -> None:
    """A protected taken-transfer entry at a 32-byte line end keeps a full window.

    A JAL or taken BEQ landing on the last word of a fetch line (0x71c) is a
    protected entry, so o_fetch_need_word1 is high there and cpu_tb must pair
    0x71c with 0x720 instead of serving a single-word short window. The words
    at 0x71c, 0x720 and 0x724 must each be fetched once, in order.
    """
    from encoders.op_tables import BRANCHES, JUMPS

    bench = WfiBench(dut)
    line_end = 0x71C
    count = 3
    reg_base = 5
    cases = {
        "jal": lambda off: JUMPS["jal"](0, off),
        "beq": lambda off: BRANCHES["beq"](0, 0, off),
    }
    for name, encode in cases.items():
        await bench.reset()
        for reg in range(reg_base, reg_base + count):
            bench.dut_if.write_register(reg, 0)

        seen_pcs: list[int] = []
        fed = 0
        sent_transfer = False
        line_end_need_word1: int | None = None
        full_window_seen = False
        for _ in range(80):
            await FallingEdge(bench.clk)
            if (
                fed > 0
                and int(dut.tb_req_pc_q.value) == line_end
                and int(dut.i_instr_word1_ready.value) == 1
                and int(dut.tb_state_q.value) != 0
            ):
                full_window_seen = True
            await bench.dut_if.wait_ready()
            pc = int(dut.o_pc.value)
            if not sent_transfer:
                bench.dut_if.instruction = encode(line_end - pc)
                sent_transfer = True
            elif fed == 0 and pc == line_end:
                line_end_need_word1 = int(dut.o_fetch_need_word1.value)
                bench.dut_if.instruction = bench.addi(reg_base, 0, 0x20)
                seen_pcs.append(pc)
                fed = 1
            elif fed > 0:
                bench.dut_if.instruction = bench.addi(reg_base + fed, 0, 0x20 + fed)
                seen_pcs.append(pc)
                fed += 1
            else:
                bench.dut_if.instruction = bench.nop
            await RisingEdge(bench.clk)
            if fed == count:
                break

        assert fed == count, f"{name} to 0x{line_end:x} never reached the target"
        for _ in range(40):
            await bench.feed(bench.nop)

        expected_pcs = [line_end + 4 * i for i in range(count)]
        assert seen_pcs == expected_pcs, (
            f"{name}: fetched PCs {[hex(p) for p in seen_pcs]}, "
            f"expected {[hex(p) for p in expected_pcs]}"
        )
        assert line_end_need_word1 == 1, (
            f"{name}: o_fetch_need_word1={line_end_need_word1} at 0x{line_end:x}, "
            f"expected 1 for a protected entry"
        )
        assert full_window_seen, (
            f"{name}: cpu_tb did not serve a full window at 0x{line_end:x}"
        )
        for i in range(count):
            got = bench.dut_if.read_register(reg_base + i)
            want = 0x20 + i
            assert got == want, (
                f"{name} pc=0x{line_end + 4 * i:x}: x{reg_base + i}=0x{got:x}, "
                f"expected 0x{want:x}"
            )


async def _imsic_vs_timer(dut: Any, *, supervisor: bool, write: str) -> None:
    """Race a retiring interrupt-file update against a newly pending timer."""
    from encoders.instruction_encode import CSRAddress
    from encoders.op_tables import CSRS

    bench = WfiBench(dut)
    await bench.reset()
    core = bench.core
    trap = core.trap_unit_inst
    imsic = core.gen_imsic[int(supervisor)].interrupt_file
    base = 0x400
    iselect, ireg, topei = (
        (0x150, 0x151, 0x15C) if supervisor else (0x350, 0x351, 0x35C)
    )
    external, timer = (9, 5) if supervisor else (11, 7)
    enables = (1 << external) | (1 << timer)
    await bench.write_csr(CSR_STVEC if supervisor else CSRAddress.MTVEC, 1, base | 1)

    # Withhold just the bit (or threshold change) that would deliver ID 3.
    # For clears and claims leave delivery off and check that the timer wins.
    clear = write in ("clear", "claim")
    selector, value = {
        "delivery": (0x70, 1),
        "threshold": (0x72, 0),
        "pending": (0x80, 8),
        "enable": (0xC0, 8),
        "clear": (0x80, 0),
        "claim": (0x80, 0),
    }[write]
    for select, word in (
        (0x70, int(write != "delivery" and not clear)),
        (0x80, 0 if write == "pending" else 8),
        (0xC0, 0 if write == "enable" else 8),
    ):
        await bench.write_csr(iselect, 2, select)
        await bench.write_csr(ireg, 3, word)
    await bench.write_csr(iselect, 2, selector)
    if write == "threshold":
        await bench.write_csr(ireg, 3, 3)  # threshold excludes the equal identity
    await bench.write_csr(CSRAddress.MIE, 4, enables)
    if supervisor:
        await bench.write_csr(CSR_MIDELEG, 5, enables)
        await bench.write_csr(0x30C, 6, (1 << 60) | (1 << 58))  # CSRIND and IMSIC
        await bench.write_csr(CSR_MENVCFG, 7, 1 << 63, op="s")  # STCE
        await bench.write_csr(CSR_STIMECMP, 8, 1 << 16)
        await bench.write_csr(CSRAddress.MEPC, 3, 0x2000)
        await bench.write_csr(CSRAddress.MSTATUS, 5, (1 << 11) | 2)  # MPP=S, SIE
        await bench.feed(bench.mret)
    else:
        await bench.write_csr(CSRAddress.MSTATUS, 5, 8)
    for _ in range(12):
        await bench.feed(bench.nop)
    assert not bench.takes
    if supervisor:
        assert trap.i_priv.value == 1 and trap.i_sstatus_sie_direct.value
        assert trap.i_stvec.value == base | 1
    else:
        assert trap.i_priv.value == 3 and trap.i_mstatus_mie_direct.value
        assert trap.i_mtvec.value == base | 1
    assert trap.i_mie.value == enables and imsic.i_iselect.value == selector
    assert imsic.eithreshold_q.value == (3 if write == "threshold" else 0)
    assert imsic.eip_q.value == (0 if write == "pending" else 8)
    assert imsic.eie_q.value == (0 if write == "enable" else 8)
    assert imsic.top_q.value == (3 if write == "delivery" or clear else 0)
    assert not imsic.o_eip.value

    await bench.feed(CSRS["csrrwi"](0, topei if write == "claim" else ireg, value))
    pc = int(dut.o_pc.value)
    bench.dut_if.instruction = bench.nop
    for _ in range(32):
        await FallingEdge(bench.clk)
        if core.rob_commit_valid_raw.value and core.dbg_commit_pc.value == pc:
            break
    else:
        raise AssertionError(f"no raw retirement at {pc:#x}")
    pending = trap.i_s_pending if supervisor else trap.i_interrupts
    armed = trap.s_take_armed_q if supervisor else trap.m_take_armed_q
    assert not bench.takes and pending.value == 0
    if supervisor:
        # The registered Sstc comparison raises STIP on the CSR storage edge.
        dut.i_mtime_reg.value = 1 << 17
    else:
        dut.i_interrupts_reg.value = 0b010  # MTIP at raw retirement

    for cycle in range(16):
        await RisingEdge(bench.clk)
        assert core.sq_empty.value and trap.i_sq_committed_empty.value
        assert not (trap.i_amo_at_head.value or trap.i_device_read_at_head.value)
        if cycle == 0:
            assert core.rob_commit_valid_raw.value and core.dbg_commit_pc.value == pc
        if cycle == 1:
            assert core.csr_commit_fire.value
            assert (imsic.i_topei_claim if write == "claim" else imsic.i_ireg_we).value
        if cycle >= int(supervisor):
            assert (trap.stip_s_enabled if supervisor else trap.mtip_enabled).value
        if cycle == 2:
            assert trap.i_csr_irq_update.value and not imsic.o_eip.value
            assert supervisor or armed.value
        if cycle == 3:
            assert armed.value and imsic.top_q.value == (0 if clear else 3)
        cocotb.log.info(
            f"{write} retire+{cycle} irq={pending.value} refresh={trap.i_csr_irq_update.value} "
            f"armed={armed.value} take={trap.o_trap_taken.value}"
        )
        if trap.o_trap_taken.value:
            assert (trap.o_trap_save_s if supervisor else trap.o_trap_save_m).value
            assert pending.value == (0b010 if clear else 0b110)
            assert bool(imsic.o_eip.value) == (not clear)
            target = int(trap.o_trap_target.value)
            await FallingEdge(bench.clk)
            csr = core.csr_file_inst
            cause = int((csr.scause if supervisor else csr.mcause).value)
            cocotb.log.info(f"first cause={cause:#x} target={target:#x}")
            expected = timer if clear else external
            assert (cause, target) == ((1 << 63) | expected, base + 4 * expected)
            assert cycle == 4, (
                "take on the first cycle after the registered line refresh"
            )
            return
    raise AssertionError("no trap with timer pending")


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_imsic_delivery_enable_vs_armed_mti(dut: Any) -> None:
    """Enabling a pending MEI must refresh the cause and vector of an armed MTI."""
    await _imsic_vs_timer(dut, supervisor=False, write="delivery")


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_imsic_delivery_enable_vs_armed_sti(dut: Any) -> None:
    """A supervisor sireg write must select SEI ahead of delegated STI."""
    await _imsic_vs_timer(dut, supervisor=True, write="delivery")


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(
    supervisor=[False, True], write=["threshold", "enable", "pending", "clear", "claim"]
)
async def test_imsic_file_update_vs_timer(
    dut: Any, supervisor: bool, write: str
) -> None:
    """Check both interrupt files' threshold, enable, pending and claim operations."""
    await _imsic_vs_timer(dut, supervisor=supervisor, write=write)


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(supervisor=[False, True], stie=[True, False])
async def test_stimecmp_vs_lcofip(dut: Any, supervisor: bool, stie: bool) -> None:
    """STIP from a stimecmp write outranks a simultaneous LCOFI when STIE is set."""
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    core = bench.core
    csr = core.csr_file_inst
    trap = core.trap_unit_inst
    base = 0x400
    sources = (1 << 5) | (1 << 13)
    enables = sources if stie else 1 << 13

    async def retire_stimecmp(preload: int) -> int:
        await bench.reset()
        await bench.write_csr(
            CSR_STVEC if supervisor else CSRAddress.MTVEC, 1, base | 1
        )
        await bench.write_csr(CSR_MENVCFG, 2, 1 << 63, op="s")  # STCE
        await bench.write_csr(CSRAddress.MIE, 3, enables)
        await bench.write_csr(0x329, 4, 9)  # mhpmevent9 counts cycles
        if supervisor:
            await bench.write_csr(CSR_MIDELEG, 5, sources)
            await bench.write_csr(CSRAddress.MEPC, 3, 0x2000)
            await bench.write_csr(CSRAddress.MSTATUS, 5, (1 << 11) | 2)  # MPP=S, SIE
        else:
            await bench.write_csr(CSRAddress.MSTATUS, 5, 8)  # MIE
        for _ in range(12):
            await bench.feed(bench.nop)
        await bench.feed(bench.addi(6, 0, preload))
        await bench.feed(bench.csrrw(0, 0xB09, 6))  # mhpmcounter9
        if supervisor:
            await bench.feed(bench.mret)
        for _ in range(12):
            await bench.feed(bench.nop)
        await bench.feed(bench.csrrw(0, CSR_STIMECMP, 0))  # mtime is zero
        pc = int(dut.o_pc.value)
        bench.dut_if.instruction = bench.nop
        for _ in range(32):
            await FallingEdge(bench.clk)
            if core.rob_commit_valid_raw.value and core.dbg_commit_pc.value == pc:
                return pc
        raise AssertionError(f"no stimecmp retirement at {pc:#x}")

    # Measure the increments through raw retirement, including any MRET delay.
    # Replay from reset so counter 9 wraps there and its registered overflow
    # sets LCOFIP alongside csr_commit_fire. The packed counters start at 3.
    await retire_stimecmp(0)
    increments = (int(csr.mhpmcounter.value) >> (XLEN * (9 - 3))) & MASK_XLEN
    assert 0 < increments <= 2048
    pc = await retire_stimecmp(-increments)
    assert not bench.takes and trap.i_priv.value == (1 if supervisor else 3)
    assert csr.hpm_lcof_request_q.value and not csr.mip_lcofip.value
    await FallingEdge(bench.clk)
    assert core.csr_commit_fire.value and csr.i_csr_address.value == CSR_STIMECMP
    assert csr.stimecmp.value == MASK_XLEN and not csr.stimecmp_pending_q.value
    assert csr.mip_lcofip.value and trap.i_mie.value == enables

    expected = 5 if stie else 13
    topi = csr.stopi if supervisor else csr.mtopi
    for cycle in range(1, 4):
        await FallingEdge(bench.clk)
        assert csr.stimecmp.value == 0 and csr.mip_lcofip.value
        assert csr.stimecmp_pending_q.value == int(cycle >= 2)
        assert int(topi.value) >> 16 == (13 if cycle == 1 else expected)
        if trap.o_trap_taken.value:
            break
        assert trap.i_csr_irq_update.value and core.csr_irq_dispatch_hold_q.value
    else:
        raise AssertionError("no interrupt after the stimecmp refresh")

    assert not trap.i_csr_irq_update.value
    assert (trap.o_trap_save_s if supervisor else trap.o_trap_save_m).value
    target = int(trap.o_trap_target.value)
    await FallingEdge(bench.clk)
    cause = int((csr.scause if supervisor else csr.mcause).value)
    epc = int((csr.sepc if supervisor else csr.mepc).value)
    cocotb.log.info(
        f"stimecmp+{cycle} cause={cause:#x} target={target:#x} epc={epc:#x}"
    )
    assert cause == (1 << 63) | expected, (
        f"took cause {cause & 63}, expected {expected}"
    )
    assert target == base + 4 * expected and epc == pc + 4
    if stie:
        assert cycle == 3, "take on the first cycle after sampling the new STIP"


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_single_cycle_csr_irq_refresh(dut: Any) -> None:
    """A plain CSR write, stimecmp read or STCE change needs only one sample."""
    from encoders.instruction_encode import CSRAddress

    bench = WfiBench(dut)
    await bench.reset()
    core = bench.core
    # Reserve dispatch on CSR commits, with no pending interrupt to extend it.
    await bench.write_csr(CSR_MENVCFG, 1, 1 << 63, op="s")
    await bench.write_csr(CSRAddress.MIE, 2, 1 << 7)
    await bench.write_csr(CSRAddress.MSTATUS, 3, 8)
    for _ in range(12):
        await bench.feed(bench.nop)
    for address, encode in (
        (CSRAddress.MSCRATCH, bench.csrrw),
        (CSR_STIMECMP, bench.csrrs),
        (CSR_MENVCFG, bench.csrrw),
    ):
        await bench.feed(encode(0, address, 0))
        bench.dut_if.instruction = bench.nop
        for _ in range(32):
            await FallingEdge(bench.clk)
            if core.csr_commit_fire.value:
                break
        else:
            raise AssertionError(f"no CSR commit for {address:#x}")
        assert core.csr_file_inst.i_csr_address.value == address
        await FallingEdge(bench.clk)
        assert core.csr_irq_update_q.value and core.csr_irq_dispatch_hold_q.value
        await FallingEdge(bench.clk)
        assert (
            not core.csr_irq_update_q.value and not core.csr_irq_dispatch_hold_q.value
        )


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def test_irq_aliases_before_mret(dut: Any) -> None:
    """Compare CSR aliases and TOPI with the interrupt taken on return to U."""
    from encoders.instruction_encode import CSRAddress
    from encoders.op_tables import CSRS

    bench = WfiBench(dut)
    trap = bench.core.trap_unit_inst
    csr = bench.core.csr_file_inst
    rng = Random(0x12_29_1A)
    software = 0x2222  # SEIP, SSIP, STIP (STCE=0), LCOFIP

    async def change(op: str, rd: int, address: int, bits: int) -> None:
        # Assemble sparse 14-bit masks without sign-extending the low byte.
        await bench.feed(bench.addi(6, 0, bits >> 8))
        await bench.feed(bench.slli(6, 6, 8))
        await bench.feed(bench.addi(6, 6, bits & 255))
        await bench.feed(CSRS[op](rd, address, 6))

    def topi(active: int) -> int:
        # AIA default major interrupt priorities, no programmable priorities.
        for code in (11, 3, 7, 9, 1, 5, 13):
            if active & 1 << code:
                return (code << 16) | 1
        return 0

    for trial in range(96):
        await bench.reset()
        # Keep MIE clear through setup. Alternate mixed destinations with
        # exclusively delegated sources so M cannot hide every S outcome.
        delegated = software if trial & 1 else rng.getrandbits(14) & software
        lines = 0 if trial & 1 else rng.randrange(8)
        dut.i_interrupts_reg.value = lines
        pending = rng.getrandbits(14) & software
        enabled = rng.getrandbits(14) & 0x2AAA
        status = rng.choice((0, 2, 128, 130))  # SIE and MPIE, MPP=U
        vectored = rng.randrange(2)
        await bench.write_csr(CSRAddress.MTVEC, 1, 0x400 | vectored)
        await bench.write_csr(CSR_STVEC, 2, 0x600 | vectored)
        await bench.write_csr(CSRAddress.MEPC, 3, WFI_AT)
        await bench.write_csr(CSRAddress.MSTATUS, 4, status)
        await change("csrrw", 0, CSR_MIDELEG, delegated)
        await change("csrrw", 0, CSRAddress.MIE, enabled)
        await change("csrrw", 0, CSRAddress.MIP, pending)
        # SIE exposes only delegated enables. SIP can change only delegated
        # SSIP and LCOFIP. Both RMW instructions return their previous views.
        old_sie, old_sip = enabled & delegated, pending & delegated
        add, clear = rng.getrandbits(14), rng.getrandbits(14)
        await change("csrrs", 10, 0x104, add)
        await change("csrrc", 11, 0x144, clear)
        enabled |= add & delegated
        pending &= ~(clear & delegated & 0x2002)
        for bit, code in enumerate((3, 7, 11)):
            if lines & 1 << bit:
                pending |= 1 << code
        if not pending & enabled:
            await bench.feed(CSRS["csrrsi"](0, CSRAddress.MIP, 2))
            await bench.feed(CSRS["csrrsi"](0, CSRAddress.MIE, 2))
            pending |= 2
            enabled |= 2
        machine = topi(pending & enabled & ~delegated)
        supervisor = topi(pending & enabled & delegated)
        for rd, address in enumerate((0x304, 0x344, 0xFB0, 0xDB0), 12):
            await bench.feed(bench.csrrs(rd, address, 0))
        await bench.feed(bench.mret)
        bench.dut_if.instruction = bench.nop
        tag = f"{trial=} {pending=:#x} {enabled=:#x} {delegated=:#x} {status=:#x}"
        code = (machine or supervisor) >> 16
        base = 0x400 if machine else 0x600
        targets: list[int] = []
        for _ in range(128):
            await FallingEdge(bench.clk)
            if trap.o_trap_taken.value:
                targets.append(int(trap.o_trap_target.value))
            if bench.entries:
                break
        assert targets == [base + 4 * code * vectored], (tag, targets)
        assert bench.entries and bench.takes[0][1] == (not machine), tag
        mepc, mcause, sepc, scause = bench.entries[0]
        taken = (mepc, mcause) if machine else (sepc, scause)
        assert taken == (WFI_AT, (1 << 63) | code), (tag, taken)
        # MRET restores MIE from MPIE. M entry saves it again, whereas
        # S entry saves SIE and leaves the restored M status alone.
        saved = status if machine else 128 | ((status & 128) >> 4) | ((status & 2) << 4)
        assert int(csr.mstatus.value) & 0x19AA == saved, (tag, saved)
        expected = [old_sie, old_sip, enabled, pending, machine, supervisor]
        observed = [bench.dut_if.read_register(rd) for rd in range(10, 16)]
        assert observed == expected, (tag, observed, expected)


# ============================================================================
# RVY: capability CSRs through the whole core
# ============================================================================
RVY_ROOT_META = ROOT_META  # riscv_pkg::YRootMeta, the Infinite capability


def rvy_value(addr: int, meta: int = 0, tag: int = 0) -> int:
    """Return a register value: address, metadata, capability tag.

    The derived fields above the tag are stored XORed with those of zero
    metadata, and the Infinite capability has the same ones, so they are zero
    for both forms used here.
    """
    return (tag << 128) | (meta << 64) | addr


if RVY:

    @cocotb.test()
    async def test_directed_rvy_dependent_results(dut: Any) -> None:
        """Wake both integer ports from one divide and cross their tagged results."""
        from encoders.op_tables import CSRS, R_ALU

        def yrr(funct7: int, rd: int, rs1: int, rs2: int) -> int:
            return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (rd << 7) | 0x7B

        config = TestConfig()
        interface = DUTInterface(dut)
        interface.instruction = NOP_INSTRUCTION
        start_clock_low(dut, config.clock_period_ns)
        await interface.reset_dut(config.reset_cycles)
        nops = [NOP_INSTRUCTION] * (4 * PIPELINE_DEPTH)
        if RVY_HYBRID:
            # Enter Capability Pointer Mode before reading mtvec whole.
            await feed_instructions(interface, [0x5600007B, *nops])
        addi = I_ALU["addi"][0]
        await feed_instructions(
            interface,
            [
                CSRS["csrrs"](5, 0x305, 0),  # mtvec resets to the root at zero
                addi(1, 0, -1),
                addi(2, 0, 3),
                addi(3, 0, 256),
                addi(12, 0, 1),  # Both tag reads must change the destination.
                addi(13, 0, 0),
                yrr(0x1B, 6, 5, 3),  # ybndsw y6, y5, x3: [0, 256)
                *nops,
            ],
        )
        # The quotient is representable only in y5. Capture both consumers
        # before the divide completes, then cross their results through
        # YSH2ADD and YADDI and read the tags in the capability unit.
        program = [
            R_ALU["divu"][0](7, 1, 2),
            yrr(3, 8, 5, 7),  # yadd y8, y5, x7
            yrr(0x0B, 9, 6, 7),  # yaddrw y9, y6, x7
            yrr(0x0D, 10, 2, 9),  # ysh2add y10, x2, y9
            (17 << 20) | (8 << 15) | (4 << 12) | (11 << 7) | 0x7B,  # yaddi
            yrr(0x7A, 12, 10, 4),  # ytagr x12, y10
            yrr(0x7A, 13, 11, 4),  # ytagr x13, y11
        ]
        station = dut.device_under_test.u_tomasulo.u_int_rs
        words = iter(program)
        both = False
        for _ in range(EVENT_WAIT_BUDGET_CYCLES):
            await FallingEdge(interface.clock)
            if interface.is_ready():
                interface.instruction = next(words, NOP_INSTRUCTION)
            both |= bool(station.prepare_addr.value and station.prepare_addr_2.value)
            if interface.read_register_value(13) == 1:
                break
        assert both, "the two address checks never overlapped"
        quotient = MASK_XLEN // 3
        bounded = (ROOT_META & ~0x7FF_FFFF) | (1 << 26) | (256 << 14)
        for reg, expected in enumerate(
            (
                rvy_pack(quotient),
                rvy_pack(quotient, bounded, False),
                rvy_pack(quotient + 12, bounded, False),
                rvy_pack(quotient + 17),
                0,
                1,
            ),
            start=8,
        ):
            actual = interface.read_register_value(reg)
            assert actual == expected, (reg, hex(actual), hex(expected))

    @cocotb.test()
    async def test_directed_rvy_capability_csrs(dut: Any) -> None:
        """CSR instructions read and write capability CSRs whole.

        CSRRW with a register writes metadata and tag; the other forms write
        the address by the address-set rule; an odd write to mepc clears the
        tag; an integer result has no metadata; menvcfg.Y and senvcfg.Y read
        one. In the hybrid build the core leaves reset in Integer Pointer
        Mode, where mtvec reads its address alone; a YMODESW switches to
        Capability Pointer Mode for the rest, and the Y bits read their
        reset value, zero.
        """
        from encoders.op_tables import CSRS, I_ALU

        config = TestConfig(num_loops=100)
        dut_if = DUTInterface(dut)
        dut_if.instruction = 0x00000013
        start_clock_low(dut, config.clock_period_ns)
        await dut_if.reset_dut(config.reset_cycles)

        async def issue(instr: int) -> None:
            await FallingEdge(dut_if.clock)
            await dut_if.wait_ready()
            dut_if.instruction = instr
            await RisingEdge(dut_if.clock)

        async def run(*instrs: int) -> None:
            for instr in instrs:
                await issue(instr)
            # A CSR instruction executes alone at the head of the ROB.
            for _ in range(4 * PIPELINE_DEPTH):
                await issue(0x00000013)

        csrrw, csrrs = CSRS["csrrw"], CSRS["csrrs"]
        csrrwi, csrrsi = CSRS["csrrwi"], CSRS["csrrsi"]
        addi, _ = I_ALU["addi"]
        mtvec, mscratch, mepc = 0x305, 0x340, 0x341
        utidc, stidc, senvcfg, menvcfg = 0x07F, 0x17F, 0x10A, 0x30A
        root = rvy_value(0, RVY_ROOT_META, 1)

        await run()

        if RVY_HYBRID:
            # Integer Pointer Mode from reset (the Infinite capability's P):
            # a widened CSR reads its address alone. ymodeswy then switches
            # to Capability Pointer Mode.
            await run(csrrs(5, mtvec, 0))
            assert dut_if.read_register_value(5) == 0
            await run(0x5600007B)

        # mtvec resets to the Infinite capability, and a read gives it whole.
        await run(csrrs(5, mtvec, 0))
        assert dut_if.read_register_value(5) == root

        # A whole write (CSRRW with a register) keeps metadata and tag.
        await run(csrrw(0, mscratch, 5), csrrs(6, mscratch, 0))
        assert dut_if.read_register_value(6) == root

        # An odd write to mepc clears its tag and stores the even address.
        await run(csrrwi(0, mepc, 1), csrrs(7, mepc, 0))
        assert dut_if.read_register_value(7) == rvy_value(0, RVY_ROOT_META, 0)

        # A whole write of an even address restores it.
        await run(csrrw(0, mepc, 5), csrrs(8, mepc, 0))
        assert dut_if.read_register_value(8) == root

        # An integer result has no metadata, so writing it whole to mtvec
        # leaves a null capability at that address.
        await run(addi(9, 0, 0x100), csrrw(0, mtvec, 9), csrrs(10, mtvec, 0))
        assert dut_if.read_register_value(9) == 0x100
        assert dut_if.read_register_value(10) == rvy_value(0x100)

        # The set form changes the address only (the address-set rule).
        await run(csrrsi(0, mscratch, 8), csrrs(11, mscratch, 0))
        assert dut_if.read_register_value(11) == rvy_value(8, RVY_ROOT_META, 1)

        # Thread identifier capabilities: whole, and address only.
        await run(csrrw(0, utidc, 5), csrrs(12, utidc, 0))
        assert dut_if.read_register_value(12) == root
        await run(csrrsi(0, stidc, 5), csrrs(13, stidc, 0))
        assert dut_if.read_register_value(13) == rvy_value(5)

        # The Y bit (bit 9) of both environment configuration registers:
        # read-only one with RVY alone, stored and reset to zero with
        # Zyhybrid (Smyhybrid, Ssyhybrid).
        await run(csrrs(14, senvcfg, 0), csrrs(15, menvcfg, 0))
        y_bit = 0 if RVY_HYBRID else 1 << 9
        assert dut_if.read_register_value(14) == y_bit
        assert dut_if.read_register_value(15) == y_bit

        # Integer arithmetic on a capability gives an integer.
        await run(addi(16, 5, 4))
        assert dut_if.read_register_value(16) == 4

    @cocotb.test()
    async def test_directed_rvy_svyrg_status_fields(dut: Any) -> None:
        """Svyrg's mstatus fields through the whole core (riscv-cheri Svyrg).

        riscv-cheri f24621e3, riscv-priv-integration.adoc: YRGE (bit 59), SYRG
        (60) and UYRG (61) reside in mstatus and show in sstatus at the same
        bits. They reset to zero, every value is kept, each view writes the
        one storage, and bits 58 and 62 stay zero. A write that changes YRGE
        empties the TLBs and discards the walk in flight; the instructions
        after it still run.
        """
        from encoders.op_tables import CSRS, I_ALU

        config = TestConfig(num_loops=100)
        dut_if = DUTInterface(dut)
        dut_if.instruction = 0x00000013
        start_clock_low(dut, config.clock_period_ns)
        await dut_if.reset_dut(config.reset_cycles)

        async def issue(instr: int) -> None:
            await FallingEdge(dut_if.clock)
            await dut_if.wait_ready()
            dut_if.instruction = instr
            await RisingEdge(dut_if.clock)

        async def run(*instrs: int) -> None:
            for instr in instrs:
                await issue(instr)
            for _ in range(4 * PIPELINE_DEPTH):
                await issue(0x00000013)

        csrrw, csrrs, csrrc = CSRS["csrrw"], CSRS["csrrs"], CSRS["csrrc"]
        addi, _ = I_ALU["addi"]
        slli, _ = I_ALU["slli"]
        mstatus, sstatus = 0x300, 0x100
        csr = dut.device_under_test.csr_file_inst
        flushes = 0

        async def count_flushes() -> None:
            nonlocal flushes
            while True:
                await RisingEdge(dut_if.clock)
                if int(csr.o_csr_tlb_flush_all_req.value):
                    assert int(csr.o_csr_translation_flush_req.value)
                    flushes += 1

        cocotb.start_soon(count_flushes())

        async def field(view: int) -> int:
            """Bits 62:58 of a view, read by a CSR instruction into x7."""
            await run(csrrs(7, view, 0))
            return (dut_if.read_register_value(7) >> 58) & 0x1F

        await run()
        assert await field(mstatus) == 0 and await field(sstatus) == 0
        # x5 = all five bits 62:58, for clearing; x6 = the value under test.
        # The SLLI encoder takes shift amounts below 32, as WfiBench.write_csr notes.
        await run(addi(5, 0, 0x1F), slli(5, 5, 29), slli(5, 5, 29))
        yrge = 0
        expected_flushes = 0
        for view in (mstatus, sstatus):
            for value in (1, 2, 4, 3, 5, 6, 7, 0, 7, 0):
                # An mstatus or sstatus write ends in a full flush, and this
                # bench feeds instructions without refetching, so each write
                # is the last instruction of its run.
                await run(addi(6, 0, value), slli(6, 6, 30), slli(6, 6, 29))
                await run(csrrc(0, view, 5))
                await run(csrrs(0, view, 6))
                # The clear changes YRGE when it was set; the set when it is.
                expected_flushes += yrge + (value & 1)
                yrge = value & 1
                for read in (mstatus, sstatus):
                    got = await field(read)
                    assert got == value << 1, (hex(view), value, hex(read), got)
                assert flushes == expected_flushes, (hex(view), value, flushes)
        # A whole write of bits 62:58 keeps only the three fields.
        await run(csrrw(0, mstatus, 5))
        assert await field(mstatus) == 0b01110 and await field(sstatus) == 0b01110
        await run(csrrw(0, sstatus, 0))
        assert await field(mstatus) == 0 and await field(sstatus) == 0
        # The core still executes after the flushes.
        await run(addi(8, 0, 0x123))
        assert dut_if.read_register_value(8) == 0x123

    @cocotb.test()
    async def test_directed_rvy_reset_clears_register_tags(dut: Any) -> None:
        """A capability left in the register file does not survive a reset.

        The file is a RAM that keeps its contents through a reset. x5 holds a
        tagged capability there; after the reset YMV copies it and YTAGR reads
        its tag, and both see NULL.
        """
        config = TestConfig(num_loops=100)
        dut_if = DUTInterface(dut)
        dut_if.instruction = 0x00000013
        start_clock_low(dut, config.clock_period_ns)
        # Deposit into the RAM without marking the register as written.
        tagged = rvy_value(0x8000_1000, RVY_ROOT_META, 1)
        dut_if._deposit_regfile_value(
            dut_if._int_regfile_inst(), dut_if._INT_RF_READ_PORTS, 5, tagged
        )
        await dut_if.reset_dut(config.reset_cycles)
        assert dut_if.read_register_value(5) == tagged, "the RAM lost the deposit"

        async def issue(instr: int) -> None:
            await FallingEdge(dut_if.clock)
            await dut_if.wait_ready()
            dut_if.instruction = instr
            await RisingEdge(dut_if.clock)

        opc_rvy = 0x7B
        ymv_x6_x5 = (0b0000011 << 25) | (5 << 15) | (6 << 7) | opc_rvy
        ytagr_x7_x5 = (
            (0b1111010 << 25) | (0b00100 << 20) | (5 << 15) | (7 << 7) | opc_rvy
        )
        for instr in (0x00000013,) * 8 + (ymv_x6_x5, ytagr_x7_x5) + (0x00000013,) * 24:
            await issue(instr)
        assert dut_if.read_register_value(6) == 0, "YMV copied a stale capability"
        assert dut_if.read_register_value(7) == 0, "YTAGR read a stale tag"

    @cocotb.test(skip=not RVY_TAG_TABLE)
    async def test_directed_rvy_jump_into_the_tag_table_faults(dut: Any) -> None:
        """A jump to the tag table, DDR outside cached memory, faults precisely.

        The table fills the top of the DDR window, so the address has the
        window's prefix. if_stage checks each PC's memory tier against the PMA
        map (p_rvy_pc_tier).
        """
        config = TestConfig(num_loops=100)
        dut_if = DUTInterface(dut)
        dut_if.instruction = 0x00000013
        start_clock_low(dut, config.clock_period_ns)
        table = pma_cached_limit(
            int(os.environ.get("FROST_DDR_CAPACITY_LOG2_BYTES", "30"))
        )
        # x5 = the table's base as ADDI and SLLI make it, then a pointer to it.
        shift = (table & -table).bit_length() - 1
        assert table >> shift < 2048
        program = (
            ((table >> shift) << 20) | 0x00000293,
            (shift << 20) | 0x00029293,
            *rvy_pointer_instructions(29, (5,)),
            0x00028067,
        )
        await dut_if.reset_dut(config.reset_cycles)
        csr = dut.device_under_test.csr_file_inst
        for instr in (0x00000013,) * 8 + program + (0x00000013,) * 48:
            await FallingEdge(dut_if.clock)
            await dut_if.wait_ready()
            dut_if.instruction = instr
            await RisingEdge(dut_if.clock)
        assert int(csr.mcause.value) == 1, "not an instruction access fault"
        assert int(csr.mepc.value) & MASK_XLEN == table, hex(int(csr.mepc.value))

    def _bounded_jump(top: int) -> dict[int, int]:
        """Install a PCC with the given exclusive top and jump to 0x10."""
        return {
            0: 0x5600007B if RVY_HYBRID else NOP_INSTRUCTION,  # ymodeswy
            4: 0x00000297,  # auipc x5, 0
            8: 0xE002D2FB | ((top - 4) << 20),  # ybndswi x5, x5, top-4
            12: 0x00C28067,  # jalr x0, 12(x5)
        }

    @cocotb.test()
    @cocotb.parametrize(retiring_pc=[4, 12])
    async def test_rvy_warm_reset(dut: Any, retiring_pc: int) -> None:
        """Reset on a retiring tagged write or a jump that installs a finite PCC."""
        from cocotb.triggers import Timer

        cpu = DUTInterface(dut)
        core = dut.device_under_test
        start_clock_low(dut, 10)
        cpu.instruction = NOP_INSTRUCTION
        await ClockCycles(cpu.clock, 3, FallingEdge)
        cpu.reset = 0
        root = int(core.rvy_arch_pcc.value)
        assert int(core.rvy_pcc_chk.value) & 0b111 == 0b111
        leaves = bool(core.RESET_LEAVES.value)
        async_set = bool(core.RESET_ASYNC_SET.value)
        cocotb.log.info("RESET_LEAVES=%d RESET_ASYNC_SET=%d", leaves, async_set)
        words = _bounded_jump(0x20)
        for _ in range(1024):
            cpu.instruction = words.get(int(dut.o_pc.value), NOP_INSTRUCTION)
            if (
                core.dbg_commit_valid.value and core.dbg_commit_pc.value == retiring_pc
            ) or (
                core.dbg_commit_2_valid.value
                and core.dbg_commit_2_pc.value == retiring_pc
            ):
                break
            await FallingEdge(cpu.clock)
        else:
            raise AssertionError(f"No retirement at {retiring_pc:#x}")

        cpu.reset = 1
        await FallingEdge(cpu.clock)
        cpu.reset = 0
        cpu.instruction = NOP_INSTRUCTION
        await FallingEdge(cpu.clock)
        written = core.ooo_register_files_inst.gen_rvy_reset_null.written_q
        assert int(written.value) == 0
        assert int(core.rvy_arch_pcc.value) == root
        assert int(core.rvy_pcc_addr.value) == 0
        assert int(core.rvy_pcc_chk.value) & 0b111 == 0b111
        assert not core.id_cbo_inval_asr_q.value
        if RVY_HYBRID:
            assert core.id_rvy_y_enabled_q.value and core.rvy_int_mode.value
        # A pulse entirely between clock edges must also clear live state
        # when the leaves have asynchronous set.
        if leaves and async_set:
            for _ in range(1024):
                cpu.instruction = words.get(int(dut.o_pc.value), NOP_INSTRUCTION)
                if core.rvy_pcc_addr.value == 16:
                    break
                await FallingEdge(cpu.clock)
            assert int(written.value) & (1 << 5)
            assert int(core.rvy_arch_pcc.value) != root
            cpu.reset = 1
            await Timer(2, unit="ns")
            cpu.reset = 0
            await FallingEdge(cpu.clock)
            assert int(written.value) == 0
            assert int(core.rvy_arch_pcc.value) == root
        # YTAGR x6,x5 must observe NULL through the register file.
        for _ in range(1024):
            cpu.instruction = 0xF442837B
            if core.port0_int_we.value and core.port0_int_addr.value == 6:
                assert int(core.port0_int_data.value) == 0
                return
            await FallingEdge(cpu.clock)
        raise AssertionError("YTAGR did not write x6")

    @cocotb.test()
    @cocotb.parametrize(case=["amo", "copy_ld", "jalr"])
    async def test_rvy_refused_fetch(dut: Any, case: str) -> None:
        """Bytes at PCC.top cannot select an atomic, a load bypass or a jump."""
        from cocotb_tests.cpu_structs import ID_TO_EX_FIELDS
        from utils.packed_structs import unpack_struct

        cpu = DUTInterface(dut)
        core = dut.device_under_test
        start_clock_low(dut, 10)
        cpu.instruction = NOP_INSTRUCTION
        await ClockCycles(cpu.clock, 3, FallingEdge)
        cpu.reset = 0
        top = 20 if case == "copy_ld" else 16
        words = _bounded_jump(top)
        if case == "jalr":
            words[16] = 0x00030067  # jalr x0, 0(x6)
        elif case == "amo":
            words[16] = 0x0072A32F  # amoadd.w x6, x7, (x5)
        else:
            words[16] = 0x00030293  # addi x5, x6, 0
            words[20] = 0x0002B383  # ld x7, 0(x5)
        seen = False
        for _ in range(1024):
            cpu.instruction = words.get(int(dut.o_pc.value), NOP_INSTRUCTION)
            if core.rvy_fetch_cheri.value and core.dbg_pd_pc.value == top:
                assert not core.frontend_validity_tracker_inst.pd_has_control_flow.value
            slot = core.from_id_to_ex if top == 16 else core.from_id_to_ex_2
            packet = unpack_struct(ID_TO_EX_FIELDS, int(slot.value))
            if packet["program_counter"] == top and packet["is_fetch_fault"]:
                seen = True
                if top == 20:
                    first = unpack_struct(
                        ID_TO_EX_FIELDS, int(core.from_id_to_ex.value)
                    )
                    assert first["is_real"] and first["program_counter"] == 16
                    assert not core.dispatch_copy_ld.value
                assert not packet["is_amo_instruction"]
                assert packet["instruction"] == NOP_INSTRUCTION
            if seen:
                assert not core.trap_amo_shield.value
            if core.csr_file_inst.mcause.value == 32:
                assert seen and int(core.csr_file_inst.mepc.value) & MASK_XLEN == top
                return
            await FallingEdge(cpu.clock)
        raise AssertionError(f"No instruction capability fault at {top:#x}")

    @cocotb.test()
    @cocotb.parametrize(
        bad=[
            0x18C0357B,  # sc.y a0, a2, (x0)
            0x18C0352F,  # sc.d a0, a2, (x0)
            0x1000352F,  # lr.d a0, (x0)
        ]
    )
    async def test_rvy_reserved_sc_trap(dut: Any, bad: int) -> None:
        """An atomic based on x0 traps without marking the ROB head as atomic."""
        cpu = DUTInterface(dut)
        core = dut.device_under_test
        start_clock_low(dut, 10)
        cpu.instruction = NOP_INSTRUCTION
        await ClockCycles(cpu.clock, 3, FallingEdge)
        cpu.reset = 0
        # x0 is reserved as a base in capability mode.
        words = {0: 0x5600007B if RVY_HYBRID else NOP_INSTRUCTION, 4: bad}
        saw_reserved = False
        for _ in range(1024):
            cpu.instruction = words.get(int(dut.o_pc.value), NOP_INSTRUCTION)
            # YMODESW discards the integer-mode copy, where x0 is a legal
            # base. Check the refetched instruction in capability mode.
            if (
                core.head_valid.value
                and core.rob_trap_pc.value == 4
                and not core.flush_all.value
            ):
                assert not core.rvy_int_mode.value
                assert not core.rob_head_is_amo.value
                assert not core.trap_amo_shield.value
                assert not core.rob_head_mem_atomic.value
                saw_reserved = True
            if core.csr_file_inst.mcause.value == 2:
                assert saw_reserved
                assert int(core.csr_file_inst.mepc.value) & MASK_XLEN == 4
                assert int(core.csr_file_inst.mtval.value) == bad
                return
            await FallingEdge(cpu.clock)
        raise AssertionError(f"Reserved atomic {bad:#x} did not trap")

    @cocotb.test()
    @cocotb.parametrize(
        case=[
            "second_bne",
            "second_jalr",
            "first_bne",
            "first_jalr",
            "first_jal",
            "first_addi",
        ]
    )
    async def test_rvy_refused_history(dut: Any, case: str) -> None:
        """Only permitted control flow owns FTQ entries and trains fetch history."""
        if case != "first_bne":
            await _check_rvy_refused_history(dut, case)
            return

        from cocotb.handle import Force, Release

        # Keep the refused BNE's fall-through partner and drive a younger
        # taken branch to recover before the capability fault can retire.
        fetch = dut.device_under_test.if_stage_inst
        fetch.dir_taken_f0.value = Force(0)
        fetch.f1_tage_cov.value = Force(0)
        try:
            await _check_rvy_refused_history(dut, case)
        finally:
            fetch.dir_taken_f0.value = Release()
            fetch.f1_tage_cov.value = Release()

    async def _check_rvy_refused_history(dut: Any, case: str) -> None:
        """Check the decoded branch class, qualified history and younger recovery."""
        from cocotb_tests.cpu_structs import PD_TO_ID_FIELDS
        from encoders.instruction_encode import enc_b, enc_i_jalr, enc_j, enc_lui, enc_r
        from utils.packed_structs import unpack_struct

        cpu = DUTInterface(dut)
        dut.i_disable_branch_prediction.value = 0
        core = dut.device_under_test
        history = core.u_tage_history
        fetch = core.if_stage_inst
        start_clock_low(dut, 10)
        cpu.instruction = NOP_INSTRUCTION
        await ClockCycles(cpu.clock, 3, FallingEdge)
        cpu.reset = 0
        first = case.startswith("first_")
        permitted_branch = case == "first_addi"
        refused = 24 if first else 20
        addi = I_ALU["addi"][0](9, 0, 1)
        bne = enc_b(0, 0, 1, 8)  # falls through to the next slot
        jalr = enc_i_jalr(0, 6, 0)
        peer = bne if permitted_branch else addi
        if first:
            # DIV keeps the fault from retiring while younger, in-bounds
            # control flow recovers. If BEQ at 32 is correctly predicted
            # taken, the cold JALR at 40 still forces a recovery. Neither
            # may consume an FTQ entry belonging to PC 24.
            refused_op = {
                "first_bne": bne,
                "first_jalr": jalr,
                "first_jal": enc_j(0, 8),
                "first_addi": addi,
            }[case]
            words = {
                0: 0x5600007B if RVY_HYBRID else NOP_INSTRUCTION,
                4: enc_j(0, 60),
                24: refused_op,
                28: peer,
                32: enc_b(0, 0, 0, 8),  # beq x0, x0, +8
                40: enc_i_jalr(20, 5, 0),  # jalr x0, 20(x5)
                48: enc_lui(6, 0x40000),
                52: I_ALU["addi"][0](7, 0, 3),
                56: enc_r(1, 7, 6, 4, 8),  # div x8, x6, x7
                60: enc_j(0, 24 - 60),
                64: 0x00000297,  # auipc x5, 0
                68: 0xFDC2C2FB,  # yaddi x5, x5, -36
                72: 0xE402D2FB,  # ybndswi x5, x5, 64
                76: enc_i_jalr(20, 5, 0),  # install [28, 92) at PC 48
            }
        else:
            words = _bounded_jump(refused)
            words[16] = peer
            words[20] = bne if case == "second_bne" else jalr

        seen = recovered = False
        for _ in range(1024):
            cpu.instruction = words.get(int(dut.o_pc.value), NOP_INSTRUCTION)
            slots = [
                unpack_struct(PD_TO_ID_FIELDS, int(p.value))
                for p in (core.from_pd_to_id, core.from_pd_to_id_2)
            ]
            faults = [
                int(core.rvy_fetch_cheri.value),
                int(core.rvy_fetch_cheri_2.value),
            ]
            if (
                history.pd_accept_q.value
                and faults[int(not first)]
                and slots[int(not first)]["program_counter"] == refused
            ):
                assert not core.rvy_int_mode.value
                bad_slot = int(not first)
                assert not slots[bad_slot]["inject_nop"]
                assert slots[bad_slot]["instruction"] == words[refused]
                assert not faults[int(first)]
                if case not in ("first_jal", "first_jalr"):
                    assert not slots[int(first)]["inject_nop"]
                    assert slots[int(first)]["instruction"] == peer
                # Exercise the live PD class before the permission mask.
                expected_raw = 1 if first and not permitted_branch else 2
                assert int(core.pd_q_cf.value) == expected_raw
                if case == "first_jalr":
                    assert int(core.pd_q_jalr.value) == 1
                seen = True
                # A refused ADDI in slot 1 must leave slot 2's branch,
                # its single FTQ entry and both training paths intact.
                for signal in (
                    history.i_pd_q_cond_branch,
                    history.i_pd_q_cf,
                    fetch.i_pd_q_cond_branch,
                ):
                    assert int(signal.value) == (2 if permitted_branch else 0), (
                        f"{case} {signal._name}={signal.value}"
                    )
                for signal in (
                    history.pd_entry_pending,
                    history.pd_dir_push,
                    fetch.f0_ghr_train_valid,
                ):
                    assert int(signal.value) == int(permitted_branch), (
                        f"{case} {signal._name}={signal.value}"
                    )
                assert not history.i_pd_q_jalr.value
                assert not history.i_pd_q_itt_eligible.value
                if permitted_branch:
                    assert history.pd_branch_slot.value
                    assert fetch.f0_ghr_train_slot.value
            if (
                seen
                and core.early_mispredict_active.value
                and int(core.early_mispredict_pc.value) in (32, 40)
            ):
                recovered = True
            if core.csr_file_inst.mcause.value == 32:
                assert int(core.csr_file_inst.mepc.value) & MASK_XLEN == refused
                assert seen
                if first:
                    assert recovered
                return
            await FallingEdge(cpu.clock)
        raise AssertionError(f"No instruction capability fault at {refused:#x}")

    @cocotb.test()
    async def test_rvy_taken_pair_pcc(dut: Any) -> None:
        """Check a queued C.J's partner at its target with fall-through at PCC.top."""
        from cocotb_tests.cpu_structs import PD_TO_ID_FIELDS
        from encoders.compressed_encode import enc_c_bnez, enc_c_j
        from utils.packed_structs import unpack_struct

        cpu = DUTInterface(dut)
        dut.i_disable_branch_prediction.value = 0
        core = dut.device_under_test
        start_clock_low(dut, 10)
        cpu.instruction = NOP_INSTRUCTION
        await ClockCycles(cpu.clock, 3, FallingEdge)
        cpu.reset = 0
        top = 48
        words = _bounded_jump(top)
        # Consecutive conditional branches cannot pair with each other.
        # They fall through (x8 is NULL), leaving the jump queued long
        # enough for the predicted target to arrive alongside it.
        branch = enc_c_bnez(8, 4)
        words[16] = I_ALU["addi"][0](7, 7, 1)
        for pc in range(20, top - 4, 4):
            words[pc] = branch | (branch << 16)
        words[top - 4] = branch | (enc_c_j(16 - (top - 2)) << 16)
        first_pair_at = None
        retired = 0
        for cycle in range(1024):
            # A predicted compressed branch can restart at the upper
            # parcel. cpu_tb requests its containing word at that PC.
            cpu.instruction = words.get(int(dut.o_pc.value) & ~3, NOP_INSTRUCTION)
            assert not core.dbg_trap_taken_raw.value, (
                cycle,
                retired,
                int(core.trap_unit_inst.o_trap_pc.value),
                int(core.trap_unit_inst.o_trap_cause.value),
            )
            older = unpack_struct(PD_TO_ID_FIELDS, int(core.from_pd_to_id.value))
            partner = unpack_struct(PD_TO_ID_FIELDS, int(core.from_pd_to_id_2.value))
            if (
                not older["inject_nop"]
                and older["program_counter"] == top - 2
                and older["btb_predicted_taken"]
                and not partner["inject_nop"]
            ):
                assert older["btb_predicted_target"] == partner["program_counter"] == 16
                assert partner["instruction"] == words[16]
                assert not core.rvy_fetch_cheri_2.value, "PCC permits the target at 16"
                if first_pair_at is None:
                    first_pair_at = retired

            for we, addr, data in (
                (core.port0_int_we, core.port0_int_addr, core.port0_int_data),
                (core.port1_int_we, core.port1_int_addr, core.port1_int_data),
            ):
                if we.value and addr.value == 7:
                    retired += 1
                    assert int(data.value) == retired
            # Allow in-flight iterations to drain past the observed pair.
            if first_pair_at is not None and retired >= first_pair_at + 4:
                return
            await FallingEdge(cpu.clock)
        raise AssertionError(f"Pair first seen at {first_pair_at}, retired {retired}")
