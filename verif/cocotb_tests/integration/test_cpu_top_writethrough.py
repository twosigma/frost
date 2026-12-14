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

"""Architectural checks for private Normal memory with read caching."""

from typing import Any
import cocotb
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    System,
    addi,
    csr,
    load,
    store,
    trap_program,
    watch_errors,
)


def atomic(funct5: int, rd: int, address_reg: int, value_reg: int = 0) -> int:
    """Encode a doubleword AMO, LR or SC."""
    return (
        (funct5 << 27)
        | (value_reg << 20)
        | (address_reg << 15)
        | (3 << 12)
        | (rd << 7)
        | 0x2F
    )


def _bram_mapping(s: System, pbmt: int) -> list[int]:
    """Map x4 (VA 0x200000) to a writable, dirty Sv39 leaf at PA 0x18000."""
    root, l1, l0 = 0x80002000, 0x80003000, 0x80004000
    for addr, pte in (
        (root, (l1 >> 2) | 1),
        (l1 + 8, (l0 >> 2) | 1),
        (l0, (pbmt << 61) | (0x18 << 10) | 0xC7),  # D, A, W, R, V
    ):
        for offset, byte in enumerate(pte.to_bytes(8, "little")):
            s.memory[addr + offset] = byte
    return [
        *literal(11, 1 << 62),
        csr(0, 11, 0x30A),  # menvcfg.PBMTE
        *literal(11, (8 << 60) | (root >> 12)),
        csr(0, 11, 0x180),
        0x12000073,  # sfence.vma
        *literal(11, 0x20800),
        csr(0, 11, 0x300),  # MPRV=1, MPP=S
        *literal(4, 0x200000),
    ]


@cocotb.test()
@cocotb.parametrize(pbmt=[1, 2])
async def retired_pbmt_store_error(dut: Any, pbmt: int) -> None:
    """Require a late SW failure to stop the hart before a post-fence marker."""
    s = System(dut)
    s.allow_fatal = True
    s.error_writes.add(0x18000)
    setup = _bram_mapping(s, pbmt) + [addi(6, 0, 0x5A)]
    body = [store(6, 4, 0, 2), 0x0FF0000F, csr(0, 0, 0x300)]
    pc = trap_program(s, setup + body) + 4 * len(setup)
    await s.reset()
    retired: list[int] = []

    def observe() -> None:
        valid = int(dut.o_debug_commit_valid.value)
        if (valid & 1 and dut.o_debug_commit_pc.value == pc) or (
            valid & 2 and dut.o_debug_commit_2_pc.value == pc
        ):
            retired.append(s.cycle)

    s.before_edge = observe
    for _ in range(4000):
        await s.step()
        if s.completed_writes == [(s.cycle, 0x18000)]:
            assert dut.i_axi_bresp.value == 2
        if dut.o_fatal_error.value:
            break
        assert all(addr == 0x18000 for _, addr, _ in s.effects), s.effects
    else:
        raise AssertionError("No fatal stop after a retired store failed")

    [(response, addr)] = s.completed_writes
    assert addr == 0x18000 and dut.o_fatal_addr.value == addr
    assert len(retired) == 1 and retired[0] < response <= s.cycle
    dut._log.info(
        "PBMT=%d SW PC=%#x PA=%#x retired=%d SLVERR=%d fatal=%d",
        pbmt,
        pc,
        addr,
        retired[0],
        response,
        s.cycle,
    )
    for _ in range(200):
        await s.step()
        assert dut.o_fatal_error.value and dut.o_fatal_addr.value == addr
    assert [(pa, value) for _, pa, value in s.effects] == [(addr, 0x5A)]
    writes = [(pa, size) for _, kind, pa, size, *_ in s.transactions if kind == "write"]
    assert writes == [(addr, 2)]


@cocotb.test()
async def io_bram_byte_read(dut: Any) -> None:
    """Check the address, width and Device attributes of two IO reads in one dword."""
    s = System(dut)
    s.memory[0x18003] = 0xA5
    s.memory[0x18006] = 0xFE
    s.memory[0x18007] = 0xCA
    body = _bram_mapping(s, 2)
    body += [
        load(5, 4, 3, 4),  # LBU
        load(6, 4, 6, 5),  # LHU on the same page
        csr(0, 0, 0x300),
        store(5, 1, 0x28, 0),
        store(6, 1, 0x30, 1),
    ]
    trap_program(s, body)
    await s.reset()
    mmu = dut.hart.cpu_inst.u_tomasulo
    adapter = dut.hart.uncached_adapter
    mmio: list[int] = []
    accepted: list[tuple[int, int, int]] = []

    def observe() -> None:
        if mmu.dmmu_out_valid.value and int(mmu.dmmu_out_addr.value) in (
            0x18003,
            0x18006,
        ):
            mmio.append(int(mmu.dmmu_out_is_mmio.value))
        if adapter.i_read_enable.value and adapter.o_read_ready.value:
            accepted.append(
                (
                    int(adapter.i_read_addr.value),
                    int(adapter.i_read_size.value),
                    int(adapter.i_read_device.value),
                )
            )

    s.before_edge = observe
    assert await s.until_write(0x40000028) == 0xA5
    assert await s.until_write(0x40000030) == 0xCAFE
    assert mmio == [1, 1]
    reads = [
        (addr, size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if kind == "read" and addr & ~7 == 0x18000
    ]
    for addr, size, cache in reads:
        dut._log.info("IO ARADDR=%#x ARSIZE=%d ARCACHE=%#x", addr, size, cache)
    assert accepted == [(0x18003, 0, 1), (0x18006, 1, 1)]
    assert reads == [(0x18003, 0, 0), (0x18006, 1, 0)]


@cocotb.test()
async def device_read_waits_for_buffered_store(dut: Any) -> None:
    """Check that a parked MMIO load leaves the device untouched until drain."""
    s = System(dut)
    s.program(
        [
            0x400000B7,  # x1 = device base
            0x00109213,  # slli x4, x1, 1 (cached DDR)
            addi(6, 0, 0x5A),
            # Distinct cold blocks keep a younger entry buffered while the
            # cache services the first miss and the LQ presents the read.
            store(6, 4, 0, 3),
            store(6, 4, 64, 3),
            store(6, 4, 128, 3),
            load(7, 1, 4, 4),  # destructive byte read
            store(7, 1, 8, 0),
            0x0000006F,
        ]
    )
    await s.reset()
    cpu = dut.hart.cpu_inst
    wrapper = cpu.u_tomasulo
    buffered_cycles = 0
    parked = 0
    accepts = 0

    def observe() -> None:
        nonlocal buffered_cycles, parked, accepts
        buffered = int(wrapper.wbuf_count.value)
        if buffered:
            buffered_cycles += 1
            assert not cpu.sq_committed_empty.value
            assert not cpu.o_mmio_read_pulse.value
            assert s.pops == 0
            parked += int(cpu.lq_device_request_pending.value)
        if cpu.o_mmio_read_pulse.value:
            assert not buffered and cpu.sq_committed_empty.value
            assert int(cpu.o_mmio_load_addr.value) == s.device_base + 4
            accepts += 1

    s.before_edge = observe
    assert await s.until_write(s.device_base + 8) == 0xA5
    assert buffered_cycles, "cached stores never reached the write buffer"
    assert parked, f"device request missed all {buffered_cycles} buffered cycles"
    assert accepts == s.pops == 1


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def normal_load_error_is_precise_and_does_not_fill_l0(
    dut: Any, status: int
) -> None:
    """Report a widened Normal-read fault against the requesting load."""
    s = System(dut)
    pc = trap_program(s, [0x00005237, load(5, 4, 3, 4)]) + 4
    s.error_reads.add(0x5000)
    await s.reset()
    errors = watch_errors(s, status)
    await s.until_write(0x40000020)
    assert errors == [("R", status)]
    assert [
        (size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if kind == "read" and addr == 0x5000
    ] == [(3, 14)]
    values = {a: v for _, a, v in s.effects}
    assert values[0x40000010] == 5 and values[0x40000018] == pc
    assert values[0x40000020] == 0x5003
    assert not int(dut.o_fatal_error.value)
    assert 0x40000008 not in values


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def normal_sc_and_amo_b_errors_remain_precise(dut: Any, status: int) -> None:
    """SC and AMO stay in the ROB until B even in the write-through region."""
    for kind in (3, 0):
        s = System(dut)
        body = [0x00005237, addi(6, 0, 1)]
        if kind == 3:
            body += [atomic(2, 5, 4)]
        body += [atomic(kind, 7, 4, 6)]
        pc = trap_program(s, body) + 4 * (len(body) - 1)
        s.error_writes.add(0x5000)
        await s.reset()
        errors = watch_errors(s, status)
        await s.until_write(0x40000020)
        assert errors == [("B", status)]
        values = {a: v for _, a, v in s.effects}
        assert values[0x40000010] == 7 and values[0x40000018] == pc
        assert values[0x40000020] == 0x5000
        assert not int(dut.o_fatal_error.value)
        assert 0x40000008 not in values
        assert sum(a == 0x5000 for _, a, _ in s.effects) == 1


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def retired_normal_store_failure_stops_at_fence(dut: Any, status: int) -> None:
    """Make a late Normal-store failure fatal without releasing FENCE."""
    s = System(dut)
    s.allow_fatal = True
    s.program(
        [
            0x400000B7,
            0x00005237,
            addi(6, 0, 0x5A),
            store(6, 4, 3, 0),
            0x0FF0000F,
            store(6, 1, 8, 0),
            0x0000006F,
        ]
    )
    s.error_writes.add(0x5003)
    await s.reset()
    errors = watch_errors(s, status)
    retired: list[int] = []
    for _ in range(4000):
        await s.step()
        valid = int(dut.o_debug_commit_valid.value)
        if valid & 1:
            retired.append(int(dut.o_debug_commit_pc.value))
        if valid & 2:
            retired.append(int(dut.o_debug_commit_2_pc.value))
        if valid:
            assert not errors, "retirement reached or followed the bad B response"
        if int(dut.o_fatal_error.value):
            break
    assert retired == [s.boot + 4 * i for i in range(4)]  # through SB, before FENCE
    assert errors == [("B", status)]
    assert int(dut.o_fatal_error.value)
    for _ in range(200):
        assert int(dut.o_fatal_error.value) and int(dut.o_fatal_addr.value) == 0x5003
        assert not dut.o_debug_commit_valid.value
        await s.step()
    assert sum(a == 0x5003 for _, a, _ in s.effects) == 1
    assert all(a != 0x40000008 for _, a, _ in s.effects)


@cocotb.test()
async def fence_i_observes_modified_normal_instruction(dut: Any) -> None:
    """Warm a line, rewrite its instruction, fence.i and execute the new code."""
    s = System(dut)
    # Function at 0x1200 returns x7=1. Replace its first ADDI with x7=2.
    s.program([addi(7, 0, 1), 0x00008067], 0x1200)
    s.memory.update(
        {0x5000 + n: b for n, b in enumerate(addi(7, 0, 2).to_bytes(4, "little"))}
    )
    s.program(
        [
            0x40000437,
            0x00001237,
            addi(4, 4, 0x200),
            (4 << 15) | (1 << 7) | 0x67,
            store(7, 8, 0x10, 3),
            0x000052B7,
            load(6, 5, 0, 2),
            store(6, 4, 0, 2),
            0x0000100F,
            (4 << 15) | (1 << 7) | 0x67,
            store(7, 8, 0x18, 3),
            addi(6, 0, 1),
            store(6, 8, 8, 0),
            0x0000006F,
        ]
    )
    await s.reset()
    assert await s.until_write(0x40000008) == 1
    values = {a: v for _, a, v in s.effects}
    assert values[0x40000010] == 1 and values[0x40000018] == 2
    assert sum(kind == "read" and a == 0x1200 for _, kind, a, *_ in s.transactions) >= 2


@cocotb.test()
async def late_normal_write_error_stops_an_unfenced_alu_loop(dut: Any) -> None:
    """Fatal control stops both retirement lanes without relying on a fence."""
    s = System(dut)
    s.allow_fatal = True
    s.program(
        [
            0x00005237,
            addi(6, 0, 0x5A),
            store(6, 4, 3, 0),
            addi(7, 0, 0),
            addi(7, 7, 1),
            addi(8, 8, 1),
            0xFF9FF06F,  # JAL x0,-8: repeat the independent ALU operations.
        ]
    )
    s.error_writes.add(0x5003)
    await s.reset()
    for _ in range(4000):
        await s.step()
        if int(dut.o_fatal_error.value):
            break
    assert int(dut.o_fatal_error.value)
    assert int(dut.o_fatal_addr.value) == 0x5003
    for cycle in range(200):
        await s.step()
        assert int(dut.o_fatal_error.value)
        if cycle > 3:
            assert not int(dut.o_commit_valid.value)
            assert not int(dut.o_debug_commit_valid.value)
    assert sum(a == 0x5003 for _, a, _ in s.effects) == 1
