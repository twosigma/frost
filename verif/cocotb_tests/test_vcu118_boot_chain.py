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

"""Run the VCU118 ROM and FSBL from flash, stopping at test firmware or HALT."""

import os
import zlib
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import cocotb
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    RisingEdge,
    Timer,
    with_timeout,
)

from cocotb_tests.cpu_structs import COMMIT_FIELDS
from cocotb_tests.instruction_trace import IntegerRegisters, fields
from cocotb_tests.sim_assertions import enable_simulation_assertions
from cocotb_tests.test_real_program import (
    _load_imem_predecode_model,
    check_program_entry,
    hold_nic_without_mac_clocks,
    load_program_images,
    prepare_program_start,
    read_low_bram_words,
    start_clocks,
    start_cpu_clock,
    wait_for_power_on_reset,
)
from cocotb_tests.vcu118_flash import (
    DTB,
    FLASH_BASE,
    FSBL,
    JEDEC,
    KEEP,
    HEADER_SIZE,
    SCALAR,
    VECTOR,
    OPENSBI,
    POISON,
    SLOT,
    UBOOT,
    Image,
    SpiNor,
    build_image,
)

STATUS, BYTE, WORD, PROGRAM = 0x40023004, 0x40023008, 0x4002300C, 0x40023014
STALL = 1 << 20
ASYNC_CPU = bool(os.environ.get("FROST_CPU_PERIOD_PS", "").strip())
SHARED_RESET_RELEASE_PHASES = (3, 2, 1, 0)
PROGRAMMING_PHASES = frozenset(range(4))
EXC_MEM_REPLAY = 24

type ProgrammingPhases = tuple[set[int], set[int]]


def cover(condition: bool, message: str) -> None:
    """Report missing stimulus or observations as undecided."""
    assert condition, f"undecided (missing coverage): {message}"


@asynccontextmanager
async def start_flash(
    dut: Any,
    nor: SpiNor,
    *,
    reload_images: bool,
    reset_release_phase: int = 3,
    clocks_running: bool = False,
) -> AsyncIterator[None]:
    """Release reset on a known phase and serve flash for one boot."""
    soc = dut.cpu_and_memory_subsystem.soc
    if reload_images and not clocks_running:
        # Multiple boot cases can share one simulator process.
        await prepare_program_start(dut)
    else:
        if clocks_running:
            await FallingEdge(dut.i_clk)
        dut.i_rst_n.value = 0
        dut.i_instr_mem_en.value = 0
        await Timer(1, unit="ps")
    if reload_images:
        soc.data_memory.sim_load_image.value = 0
        soc.gen_behavioral_ddr.ddr_model.sim_load_image.value = 0

    hold_nic_without_mac_clocks(dut, (soc.nic_access_q,))
    dut.i_instr_mem_we.value = 0
    dut.i_uart_rx.value = 1
    dut.i_spi_miso.value = 1
    dut.i_ddr_status.value = 3
    dut.i_external_interrupt.value = 0
    dut.i_power_on_rst.value = 1
    if not clocks_running:
        start_clocks((dut.i_clk,), nor.period_ps)
        start_cpu_clock(dut)
        start_clocks((dut.i_clk_div4,), 4 * nor.period_ps)
    await ClockCycles(dut.i_clk, 8)
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk, 12)
    await wait_for_power_on_reset(dut)
    await FallingEdge(dut.i_clk)
    if not clocks_running:
        # This bench supplies its own clocks, also for preloaded SRAM.
        cocotb.start_soon(check_program_entry(dut))
    if reload_images:
        load_program_images(dut)
    else:
        # Only the independent-clock build asserts this reset pair.
        assert bool(dut.async_soc_reset.value) == ASYNC_CPU
    enable_simulation_assertions()
    # Release reset after the selected SoC edge within the divided-clock period.
    await RisingEdge(dut.i_clk_div4)
    # Both clocks rise in one time step. Count SoC edges from the next fall,
    # so a task already waiting for them does not change the phase.
    await FallingEdge(dut.i_clk)
    if reset_release_phase:
        await ClockCycles(dut.i_clk, reset_release_phase)
        await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1
    clock = cocotb.start_soon(nor.clock())
    select = cocotb.start_soon(nor.select())
    try:
        # The monitor always starts on a divided-clock rising edge.
        if reset_release_phase < 3:
            await ClockCycles(dut.i_clk, 3 - reset_release_phase)
            await FallingEdge(dut.i_clk)
        yield
    finally:
        clock.cancel()
        select.cancel()


def check_programming_phases(phases: ProgrammingPhases) -> None:
    """Require all four phases at both the MMIO request and FIFO acceptance."""
    requests, accepts = phases
    cover(requests == PROGRAMMING_PHASES, f"SRAM request phases {requests}")
    cover(accepts == PROGRAMMING_PHASES, f"slice acceptance phases {accepts}")


class PortCollisionError(AssertionError):
    """Both BRAM clocks wrote at least one common byte on the same edge."""


class Programming:
    """Scoreboard the independent ports at their respective rising edges."""

    def __init__(
        self,
        dut: Any,
        data: bytes,
        *,
        hold_last: bool = False,
        phase_coverage: ProgrammingPhases | None = None,
    ) -> None:
        """Start with empty physical traces and a known payload."""
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.mem = self.soc.data_memory
        self.writer = self.soc.u_slice_writer
        self.words = [
            int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)
        ]
        self.hold_last = hold_last
        self.phase_coverage = phase_coverage
        self.requests: list[int] = []
        self.responses: list[int] = []
        self.accept: list[int] = []
        self.a: list[tuple[int, int, int, int]] = []
        self.b: list[tuple[int, int, int, int]] = []
        self.done = 0
        self.blocked = 0
        self.tail_busy = False

    def _write(
        self,
        trace: list[tuple[int, int, int, int]],
        cycle: int,
        row: int,
        mask: int,
        value: int,
    ) -> None:
        index = len(trace)
        addr = FSBL + 4 * index
        assert row == addr // 8 and mask == 15 << (addr & 4), (cycle, addr, row, mask)
        assert value >> (8 * (addr & 4)) & 0xFFFFFFFF == self.words[index], (
            cycle,
            addr,
            value,
        )
        trace.append((cycle, row, mask, value))

    def sample(self, cycle: int) -> None:
        """Sample handshakes before the edge, including both ports on phase zero."""
        soc, mem, writer = self.soc, self.mem, self.writer
        phase = (cycle - 1) % 4
        assert int(self.dut.i_clk_div4.value) == int(phase < 2), (cycle, phase)
        if (
            soc.local_valid.value
            and soc.local_ready.value
            and soc.local_req_write.value
        ):
            if int(soc.local_req_addr.value) == PROGRAM:
                self.requests.append(cycle)
                if self.hold_last and len(self.requests) == len(self.words):
                    # Reserve port A with all loader write strobes low.
                    self.dut.i_instr_mem_en.value = 1
        if (
            soc.local_resp_valid.value
            and soc.local_resp_ready.value
            and soc.local_write.value
            and int(soc.local_addr.value) == PROGRAM
        ):
            start = self.requests[len(self.responses)]
            assert cycle - start == 4, (cycle, start)
            self.responses.append(cycle)
        if writer.accept.value and soc.boot_sram_slice_valid.value:
            assert soc.slice_req_ready.value
            index = len(self.accept)
            assert len(self.requests) == index + 1
            assert int(soc.boot_sram_word_addr_q.value) == FSBL // 4 + index
            assert int(soc.boot_sram_wdata_q.value) == self.words[index]
            self.accept.append(cycle)
        if (
            self.hold_last
            and len(self.requests) == len(self.words)
            and cycle == self.requests[-1] + 128
        ):
            self.dut.i_instr_mem_en.value = 0
        if not phase:
            assert self.dut.i_clk_div4.value
            if writer.fifo_out_valid.value and self.dut.i_instr_mem_en.value:
                self.blocked += 1
                assert not writer.fifo_pop.value and not self.dut.i_instr_mem_we.value
            a_mask = int(mem.i_port_a_byte_write_enable.value)
            assert bool(a_mask) == bool(writer.fifo_pop.value)
            if a_mask:
                self._write(
                    self.a,
                    cycle,
                    int(mem.port_a_word_address.value),
                    a_mask,
                    int(mem.i_port_a_write_data.value),
                )
        b_mask = int(mem.i_port_b_byte_write_enable.value)
        if b_mask:
            row = int(mem.port_b_word_address.value)
            if FSBL <= row * 8 < FSBL + len(self.words) * 4:
                self._write(
                    self.b, cycle, row, b_mask, int(mem.i_port_b_write_data.value)
                )
                if self.a and self.a[-1][:2] == (cycle, row) and self.a[-1][2] & b_mask:
                    index = len(self.b) - 1
                    request = self.requests[index]
                    collision = PortCollisionError(
                        f"Same-edge SRAM writes at SoC clock {cycle}, row {row:#x}, "
                        f"mask {self.a[-1][2] & b_mask:#x}, A={self.a[-1][3]:#018x} "
                        f"B={self.b[-1][3]:#018x}, request={request} "
                        f"phase={(request - 1) % 4} writer={self.accept[index]} "
                        f"response={self.responses[index]}"
                    )
                    cocotb.log.warning("%s", collision)
                    raise collision
        if len(self.requests) == len(self.words):
            assert cycle - self.requests[-1] <= 512, "SRAM drain deadline"
            if (
                len(self.a) == len(self.b) == len(self.responses) == len(self.words)
                and soc.slice_all_done.value
            ):
                self._verify(cycle)
                self.done = cycle

    def _verify(self, cycle: int) -> None:
        assert len(self.accept) == len(self.words)
        assert read_low_bram_words(self.dut, FSBL, len(self.words)) == self.words
        model = _load_imem_predecode_model()
        mem = self.soc.instruction_memory
        banks = (
            (mem.u_even_cold.ram, mem.u_even_frontend_hot.ram),
            (mem.u_odd_cold.ram, mem.u_odd_frontend_hot.ram),
        )
        closest: dict[int, int] = {}
        writer_phases: set[int] = set()
        for i, word in enumerate(self.words):
            cold, hot = banks[i % 2]
            row = FSBL // 8 + i // 2
            assert (
                model.join_data_banks(int(cold[row].value), int(hot[row].value)) == word
            ), (row, i, word)
            phase = (self.requests[i] - 1) % 4
            writer_phase = (self.accept[i] - 1) % 4
            margin = self.b[i][0] - self.a[i][0]
            if not self.hold_last or i < len(self.words) - 1:
                closest[phase] = min(closest.get(phase, margin), margin)
                writer_phases.add(writer_phase)
            assert self.requests[i] < self.accept[i] <= self.a[i][0]
            assert self.requests[i] < self.responses[i] < self.b[i][0]
            if self.hold_last:
                cocotb.log.info(
                    "phase=%d request=%d writer=%d writer_phase=%d response=%d "
                    "pop/A=(%d,%#x,%#x,%#018x) B=(%d,%#x,%#x,%#018x)",
                    phase,
                    self.requests[i],
                    self.accept[i],
                    writer_phase,
                    self.responses[i],
                    *self.a[i],
                    *self.b[i],
                )
        cocotb.log.info(
            "SRAM %d words, minimum B minus A clocks by request phase %s, drain=%d, held=%d",
            len(self.words),
            closest,
            cycle - self.requests[-1],
            self.blocked,
        )
        # Check every word, including the held final word in the signature case.
        for i, (a, b) in enumerate(zip(self.a, self.b, strict=True)):
            assert a[0] < b[0], (
                f"SRAM write margin shrank: word {i}, port A at {a[0]}, "
                f"port B at {b[0]}, minimum margins {closest}"
            )
        if self.phase_coverage is not None:
            requests, accepts = self.phase_coverage
            requests.update(closest)
            accepts.update(writer_phases)
        if self.hold_last:
            cover(self.blocked > 0 and self.tail_busy, "ROM polling delayed last write")
            assert self.a[-1][0] >= self.requests[-1] + 128


class Dram:
    """Check the FSBL's committed cached stores independently of DDR writeback."""

    def __init__(self, image: Image, mode: str) -> None:
        """Expect probes and three distinct clears before the first copy."""
        self.image = image
        self.mode = mode
        self.probes = 0
        self.region = 0
        self.offset = 0
        self.stage = 1
        self.copied = 0
        self.checked = 0
        self.pending: deque[tuple[int, int]] = deque()
        self.first = self.last = self.drained = self.fence = 0
        self.failure = self.halt = 0
        self.wfi = False
        self.entry = self.uboot = False
        self.reset_store = False
        self.fence_i = False

    def store(self, boot: "Boot") -> None:
        """Match each committed write to its intended region and byte lanes."""
        core, cycle = boot.core, boot.cycle
        addr = int(core.sq_mem_write_addr.value)
        if not core.sq_mem_write_is_cached.value:
            if addr == 0x4002F000:
                assert self.uboot and int(core.sq_mem_write_byte_en.value) == 15
                assert int(core.sq_mem_write_data.value) & 0xFFFFFFFF == 0x7777
                self.reset_store = True
            return
        if self.uboot:
            return
        mask = int(core.sq_mem_write_byte_en.value)
        data = int(core.sq_mem_write_data.value)
        probes = self.image.params.probes
        if self.probes < len(probes):
            probe = probes[self.probes]
            assert (addr, data) == probe and mask == 0xFF, (
                f"FSBL probe {self.probes} at clock {cycle}: "
                f"got {addr:#x} data={data:#x} mask={mask:#x}, "
                f"expected {probe[0]:#x} data={probe[1]:#x}"
            )
            self.probes += 1
            if self.probes == len(probes):
                cocotb.log.info(
                    "Checked %d FSBL probe stores at clock %d", self.probes, cycle
                )
            return
        if self.region < len(self.image.params.scrub):
            start, size = self.image.params.scrub[self.region]
            assert (addr, mask, data) == (start + self.offset, 255, 0), (
                cycle,
                self.region,
                self.offset,
                addr,
                mask,
                data,
            )
            self.offset += 8
            if self.offset == size:
                cocotb.log.info(
                    "Cleared %#x bytes at %#x by clock %d", size, start, cycle
                )
                self.region += 1
                self.offset = 0
        else:
            assert self.pending and not self.failure, (cycle, addr, mask, data)
            pc, retired = self.pending.popleft()
            # store_wbuf drains an aligned doubleword with byte strobes,
            # including when the FSBL stored only its high half.
            dest = (OPENSBI, DTB, UBOOT)[self.stage - 1] + self.copied
            expected = self.image.payloads[self.stage][self.copied : self.copied + 4]
            assert expected and (addr, mask) == (dest & ~7, 15 << (dest & 4)), (
                cycle,
                addr,
                mask,
                dest,
            )
            word = (data >> (8 * (dest & 4))) & 0xFFFFFFFF
            assert word.to_bytes(4, "little")[: len(expected)] == expected, (
                cycle,
                dest,
                word,
            )
            if not self.copied:
                self.first = retired
            self.copied += len(expected)
            self.last = retired
            if self.copied == 4 or self.copied == len(self.image.payloads[self.stage]):
                cocotb.log.info(
                    "Copy pc=%#x retired=%d launch=%d addr=%#x mask=%#x value=%#x",
                    pc,
                    retired,
                    cycle,
                    dest,
                    mask,
                    word,
                )
        boot.progress = cycle

    def retire(self, boot: "Boot", commit: dict[str, int], slot: int) -> None:
        """Tag the payload stores and require load, drain, fence and CRC in order."""
        pc, cycle = commit["pc"], boot.cycle
        bounds = self.image.bounds_branch
        if pc == bounds.pc:
            assert self.region == len(self.image.params.scrub)
            if self.mode == "bounds":
                cover(
                    (boot.regs[bounds.rs1], boot.regs[bounds.rs2])
                    == (SLOT - HEADER_SIZE, SLOT - HEADER_SIZE + 1),
                    "compare the corrupted length with the OpenSBI capacity",
                )
                assert commit["branch_taken"]
                self.failure = cycle
        if pc == self.image.copy_pc:
            assert commit["is_store"] and self.mode != "bounds" and not self.failure
            assert self.stage < 4 and not self.fence
            self.pending.append((pc, cycle))
        if pc == self.image.fence_pc:
            cover(
                commit["is_fence"] == 1 and not self.fence, "payload fence retirement"
            )
            assert (
                not self.pending
                and self.drained
                and self.copied == len(self.image.payloads[self.stage])
            )
            self.fence = cycle
        if pc == self.image.crc_load_pc:
            assert self.fence and self.fence < cycle
            assert commit["value"] == self.image.payloads[self.stage][self.checked]
            self.checked += 1
            if self.checked == 1:
                cocotb.log.info("CRC readback starts at clock %d", cycle)
            boot.progress = cycle
        crc = self.image.crc_branch
        if pc == crc.pc:
            data = self.image.payloads[self.stage]
            cover(self.checked == len(data), "complete CRC readback")
            assert self.first <= self.last < self.drained <= self.fence < cycle
            expected = int.from_bytes(
                self.image.flash[self.stage * SLOT + 16 : self.stage * SLOT + 20],
                "little",
            )
            actual = zlib.crc32(data)
            assert {
                boot.regs[crc.rs1] & 0xFFFFFFFF,
                boot.regs[crc.rs2] & 0xFFFFFFFF,
            } == {expected, actual}
            cocotb.log.info(
                "Stage %d, first/last stores %d/%d, drain %d, fence %d, CRC pc=%#x clock=%d expected=%08x actual=%08x",
                self.stage,
                self.first,
                self.last,
                self.drained,
                self.fence,
                pc,
                cycle,
                expected,
                actual,
            )
            if self.mode == "crc":
                assert (
                    self.stage == 1
                    and expected ^ actual == 1
                    and commit["branch_taken"]
                )
                self.failure = cycle
            else:
                assert expected == actual and not commit["branch_taken"]
                self.stage += 1
                self.copied = self.checked = self.fence = self.drained = 0
        if commit["is_fence_i"] and pc >= FSBL and not self.entry:
            assert self.stage == 4
            self.fence_i = True
        if pc == OPENSBI and not self.entry:
            assert self.mode == "reboot" and self.fence_i
            cover(
                commit["valid"] == 1
                and slot in (1, 2)
                and 10 in boot.regs
                and 11 in boot.regs,
                "firmware retirement with both arguments written",
            )
            mode = int(boot.core.csr_priv.value)
            mstatus = int(boot.core.csr_mstatus.value)
            satp = int(boot.core.csr_file_inst.satp.value)
            cocotb.log.info(
                "Entry clock=%d slot=%d tag=%d pc=%016x x10=%016x x11=%016x priv=%d mstatus=%016x satp=%016x",
                cycle,
                slot,
                commit["tag"],
                pc,
                boot.regs[10],
                boot.regs[11],
                mode,
                mstatus,
                satp,
            )
            assert (boot.regs[10], boot.regs[11], mode, satp) == (0, DTB, 3, 0)
            assert mstatus & ((1 << 3) | (1 << 17)) == 0
            assert (commit["dest_valid"], commit["dest_reg"], commit["value"]) == (
                1,
                5,
                OPENSBI,
            )
            assert (
                boot.uart.count("CRC OK") == 3 and "Handing off to OpenSBI" in boot.uart
            )
            boot.check_reads(8)
            self.entry = True
            boot.progress = cycle
        if pc == UBOOT and not self.uboot:
            cover(self.entry, "retired firmware entry")
            assert boot.uart.endswith("PASS\n"), "firmware load checks did not pass"
            self.uboot = True
            boot.progress = cycle
            cocotb.log.info("U-Boot retirement at clock %d", cycle)

    def sample(self, boot: "Boot") -> None:
        """Check the queue drain and enforce the negative-image deadlines."""
        if boot.core.sq_mem_write_en.value:
            self.store(boot)
        if (
            self.copied
            and not self.drained
            and self.copied == len(self.image.payloads[self.stage])
            and boot.core.sq_committed_empty.value
        ):
            self.drained = boot.cycle
        if self.failure:
            if not self.halt:
                if "[FSBL] HALT:" in boot.uart and boot.uart.endswith("\n"):
                    if self.mode == "crc":
                        crc = zlib.crc32(self.image.payloads[1])
                        assert (
                            f"FAIL (exp=0x{crc ^ 1:08x} got=0x{crc:08x})" in boot.uart
                        )
                        assert "HALT: DRAM image CRC-32 mismatch" in boot.uart
                    else:
                        assert (
                            "HALT: Image header does not match its boot partition"
                            in boot.uart
                        )
                        assert not self.copied
                    self.halt = boot.cycle
                    cocotb.log.info(
                        "%s comparison=%d HALT=%d", self.mode, self.failure, self.halt
                    )
                assert boot.cycle - self.failure < 65536 or self.halt, (
                    "error/HALT deadline"
                )
            if (
                self.halt
                and boot.core.head_valid.value
                and boot.core.rob_head_is_wfi.value
            ):
                self.wfi = True


class Writebacks:
    """Track accepted, single-beat DDR writes through successful B responses."""

    def __init__(self, dut: Any, marker: int) -> None:
        """Pair AW and W in order and B by ID."""
        self.marker = marker
        self.ddr = dut.cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model
        self.aw: deque[tuple[int, int]] = deque()
        self.w: deque[tuple[int, int]] = deque()
        self.pending: dict[int, deque[tuple[int, int, int]]] = {}
        self.saved: dict[int, int] = {}

    def sample(self, cycle: int) -> None:
        """Record the last completed write to each word of interest."""
        ddr = self.ddr
        if ddr.i_axi_awvalid.value and ddr.o_axi_awready.value:
            self.aw.append(
                (int(ddr.i_axi_awid.value), OPENSBI + int(ddr.i_axi_awaddr.value))
            )
        if ddr.i_axi_wvalid.value and ddr.o_axi_wready.value:
            self.w.append((int(ddr.i_axi_wstrb.value), int(ddr.i_axi_wdata.value)))
        if self.aw and self.w:
            tag, addr = self.aw.popleft()
            mask, data = self.w.popleft()
            self.pending.setdefault(tag, deque()).append((addr, mask, data))
        if ddr.o_axi_bvalid.value and ddr.i_axi_bready.value:
            tag = int(ddr.o_axi_bid.value)
            assert not int(ddr.o_axi_bresp.value)
            addr, mask, data = self.pending[tag].popleft()
            if addr in (self.marker, OPENSBI) and mask & 15:
                assert mask & 15 == 15
                self.saved[addr] = data & 0xFFFFFFFF
                cocotb.log.info(
                    "DDR write completed clock=%d id=%d addr=%#x data=%#x",
                    cycle,
                    tag,
                    addr,
                    self.saved[addr],
                )


class Boot:
    """Observe a boot from reset through the last requested milestone."""

    def __init__(
        self,
        dut: Any,
        nor: SpiNor,
        hz: int,
        mode: str,
        *,
        phase_coverage: ProgrammingPhases | None = None,
    ) -> None:
        """Use a new architectural shadow and scoreboards for each boot."""
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.core = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.nor = nor
        self.image = nor.image
        self.hz = hz
        self.prog = Programming(
            dut,
            self.image.payloads[0],
            hold_last=mode == "signature",
            phase_coverage=phase_coverage,
        )
        self.regs = IntegerRegisters()
        self.uart = ""
        self.cycle = self.progress = 0
        self.last_pc: int | None = None
        self.replay_pc: int | None = None
        self.status: int | None = None
        self.read_bytes = 0
        self.header = bytearray()
        self.header_base: int | None = None
        self.started = False
        self.fenced = False
        self.fsbl = False
        self.signature = False
        self.dram = Dram(self.image, mode)

    def check_reads(self, count: int) -> None:
        """Require exactly the expected header and payload transactions in order."""
        self.nor.check_period()
        assert len(self.nor.frames) == count + 3
        assert not self.nor.tx and not self.nor.received and self.dut.o_spi_cs_n.value
        for index, (tx, rx) in enumerate(self.nor.frames[3:]):
            stage, payload = divmod(index, 2)
            offset = SLOT * stage + HEADER_SIZE * payload
            size = (
                (len(self.image.payloads[stage]) + 3) & ~3 if payload else HEADER_SIZE
            )
            assert tx == b"\x13" + (FLASH_BASE + offset).to_bytes(4, "big") + bytes(
                size
            )
            assert rx == b"\xff" * 5 + self.image.flash[offset : offset + size]

    def _response(self) -> None:
        soc = self.soc
        addr = int(soc.local_addr.value)
        if addr not in (STATUS, BYTE, WORD):
            return
        value = (int(soc.local_resp_data.value) >> (8 * (addr & 4))) & 0xFFFFFFFF
        if addr == STATUS:
            if self.status is None:
                self.status = value
                assert value == 0x46520300
            assert value >> 8 & 3 == int(self.dut.i_ddr_status.value)
            if value & 2 and self.prog.blocked:
                self.prog.tail_busy = True
            return
        size = 1 if addr == BYTE else 4
        pin_data = bytes(self.nor.received.popleft() for _ in range(size))
        assert value == int.from_bytes(pin_data, "little"), (addr, value, pin_data)
        self.read_bytes += size

    def _retire(self, commit: dict[str, int], slot: int) -> None:
        pc = commit["pc"]
        assert not commit["exception"], (self.cycle, pc, commit["exc_cause"])
        if self.last_pc is None:
            assert pc == 0, f"first retirement {pc:#x}"
            cocotb.log.info("First ROM retirement pc=0 clock=%d", self.cycle)
        if self.replay_pc is not None:
            assert pc == self.replay_pc
            assert commit["dest_valid"] and commit["dest_reg"] == 7
            cocotb.log.info(
                "Retried U-Boot load pc=%#x retired value=%#x at clock %d",
                pc,
                commit["value"],
                self.cycle,
            )
            self.replay_pc = None
        if pc == OPENSBI:
            assert self.fsbl and self.dram.mode == "reboot", (
                "unexpected firmware retirement"
            )
        self.last_pc = pc
        if commit["is_fence_i"] and pc < FSBL:
            assert self.prog.done
            self.fenced = True
        if pc == FSBL and not self.fsbl:
            assert (
                self.fenced and self.prog.done and "FSBL CRC-32 verified" in self.uart
            )
            self.fsbl = True
            self.progress = self.cycle
            cocotb.log.info("FSBL retirement at clock %d", self.cycle)
        if (
            self.dram.mode == "signature"
            and pc == FSBL + len(self.image.payloads[0]) - 4
        ):
            cover(self.fsbl and self.regs[26] == FSBL + 4, "signature entry")
            assert (
                commit["dest_valid"]
                and commit["dest_reg"] == 27
                and commit["value"] == pc + 4
            )
            self.signature = True
            cocotb.log.info(
                "Final signature pc=%#x slot=%d link=%#x clock=%d",
                pc,
                slot,
                commit["value"],
                self.cycle,
            )
        if self.fsbl and self.dram.mode != "signature":
            self.dram.retire(self, commit, slot)
        if not commit["is_csr"]:
            self.regs.retire(commit)

    def sample(self) -> None:
        """Observe the two commit slots in age order before their effects."""
        soc, core = self.soc, self.core
        if soc.o_uart_wr_en.value:
            self.uart += chr(int(soc.o_uart_wr_data.value))
            if self.uart.endswith("\n"):
                cocotb.log.info("%s", self.uart.splitlines()[-1])
                assert "[BOOTROM] HALT" not in self.uart
                assert not self.uart.endswith(("FAIL\n", "!\n"))
                if "[FSBL] HALT" in self.uart:
                    assert self.dram.failure, self.uart
        if (
            soc.local_resp_valid.value
            and soc.local_resp_ready.value
            and not soc.local_write.value
        ):
            self._response()
        if not self.prog.done:
            # Also check the individual bytes the ROM stores into its header
            # on the stack, independently of the local bus read responses.
            if (
                len(self.nor.frames) == 3
                and len(self.nor.tx) > 5
                and core.sq_mem_write_en.value
            ):
                addr = int(core.sq_mem_write_addr.value)
                if (
                    0x3000 <= addr < FSBL
                    and int(core.sq_mem_write_byte_en.value).bit_count() == 1
                ):
                    if self.header_base is None:
                        self.header_base = addr
                    assert addr == self.header_base + len(self.header)
                    assert int(core.sq_mem_write_byte_en.value) == 1 << (addr & 7)
                    self.header.append(
                        (int(core.sq_mem_write_data.value) >> (8 * (addr & 7))) & 255
                    )
            self.prog.sample(self.cycle)
            if self.prog.a and not self.started:
                cover(len(self.nor.frames) == 4, "three commands and one FSBL header")
                cover(self.status is not None, "ROM status read")
                self.nor.check_start(self.hz)
                cover(
                    self.read_bytes == 8 + 5 + HEADER_SIZE + 5 + 4,
                    "ROM receive responses",
                )
                cover(len(self.header) == HEADER_SIZE, "all ROM header stores")
                assert self.header == self.nor.frames[3][1][5:]
                assert not self.nor.received
                assert (
                    f"SYS_STATUS=0x{self.status:08x}  SPI Flash JEDEC ID=0x{JEDEC.hex()}"
                    in self.uart
                )
                cocotb.log.info(
                    "ROM header at %#x matches MISO. First SRAM programming write at clock %d, word=%08x",
                    self.header_base,
                    self.cycle,
                    self.prog.words[0],
                )
                self.started = True
            if self.prog.a and self.prog.a[-1][0] == self.cycle:
                self.progress = self.cycle
        if self.fsbl and self.dram.mode != "signature":
            self.dram.sample(self)
        if core.trap_taken.value:
            pc = int(core.trap_pc_internal.value)
            cause = int(core.trap_cause_internal.value)
            assert self.dram.uboot and cause == EXC_MEM_REPLAY, (
                f"clock {self.cycle} trap PC={pc:#x} cause={cause:#x}"
            )
            assert not core.trap_save_m.value and int(core.csr_priv.value) == 3
            assert int(core.trap_target.value) == pc
            assert UBOOT <= pc < UBOOT + len(self.image.payloads[3])
            self.replay_pc = pc
        # commit_actions sends older delayed CSR and auxiliary results to
        # integer port 0. Sample them before this edge's raw ROB commits.
        if core.csr_wb_pending.value or core.ma_wb_valid_q.value:
            if core.port0_int_we.value and int(core.port0_int_addr.value):
                self.regs[int(core.port0_int_addr.value)] = int(
                    core.port0_int_data.value
                )
        for slot, port in enumerate((core.rob_commit_comb, core.rob_commit_comb_2), 1):
            packet = int(port.value)
            if packet >> (len(port) - 1):
                self._retire(fields(COMMIT_FIELDS, packet), slot)


async def _run(
    dut: Any,
    image: Image,
    hz: int,
    mode: str,
    *,
    phase_coverage: ProgrammingPhases | None = None,
    reset_release_phase: int = 3,
    clocks_running: bool = False,
) -> None:
    period = round(1e12 / hz)
    nor = SpiNor(dut, image, period)
    total = (
        (1 << 24)
        + 64 * sum(size for _, size in image.params.scrub)
        + 8192 * sum(len(p) + HEADER_SIZE for p in image.payloads)
    )

    async def observe_boot() -> None:
        boot = Boot(dut, nor, hz, mode, phase_coverage=phase_coverage)
        marker = image.params.marker
        writes = Writebacks(dut, marker)
        restart = 0
        pulse = 0
        edge = RisingEdge(dut.i_clk)
        for cycle in range(1, total + 1):
            await edge
            if mode == "reboot":
                writes.sample(cycle)
                if boot.dram.reset_store:
                    assert writes.saved == {marker: KEEP, OPENSBI: POISON}, writes.saved
                if boot.soc.sysreset_q.value:
                    assert not boot.soc.soc_axi_rst.value and dut.i_rst_n.value
                    if not restart:
                        cover(
                            boot.dram.reset_store and "PASS\n" in boot.uart,
                            "U-Boot reset request",
                        )
                        assert boot.replay_pc is None
                        nor.restart()
                        restart = cycle
                        cocotb.log.info("SYSRESET at clock %d", cycle)
                        boot = Boot(dut, nor, hz, mode)
                        boot.progress = cycle
                    pulse += 1
                    assert pulse <= 64
                    if pulse > 1:
                        assert boot.soc.soc_cpu_rst.value
                    assert not boot.soc.debug_soc_rst.value
                    continue
                if restart:
                    assert pulse == 64 and not boot.soc.soc_axi_rst.value
                    assert writes.saved[marker] == KEEP
                    if cycle == restart + pulse:
                        cocotb.log.info("SYSRESET released after %d clocks", pulse)
            boot.cycle = cycle
            boot.sample()
            if (mode == "start" and boot.started) or boot.signature:
                await ReadOnly()
                return
            if boot.dram.halt and cycle - boot.dram.halt == 4096:
                cover(boot.dram.wfi, "FSBL halted at WFI")
                cover(boot.dram.failure != 0, "failed header or CRC comparison")
                assert boot.dram.stage == 1
                assert boot.dram.copied == (
                    len(image.payloads[1]) if mode == "crc" else 0
                )
                assert not boot.dram.entry and not boot.dram.pending
                boot.check_reads(4 if mode == "crc" else 3)
                cocotb.log.info(
                    "%s copied=%d checked=%d, no firmware retirement through clock %d",
                    mode,
                    boot.dram.copied,
                    boot.dram.checked,
                    cycle,
                )
                await ReadOnly()
                return
            if restart and boot.uart.endswith("K\n"):
                cover(
                    boot.dram.entry and boot.dram.uboot and "PASS\n" in boot.uart,
                    "reloaded firmware and marker",
                )
                assert writes.saved[marker] == KEEP
                cocotb.log.info(
                    "Retained marker and restored entry after reboot at clock %d", cycle
                )
                await ReadOnly()
                return
            assert boot.started or cycle - restart < STALL, (
                "first SRAM programming deadline"
            )
            assert cycle - boot.progress < STALL, (cycle, boot.last_pc, boot.uart)
        raise AssertionError("total boot deadline")

    async def simulate() -> None:
        async with start_flash(
            dut,
            nor,
            reload_images=True,
            reset_release_phase=reset_release_phase,
            clocks_running=clocks_running,
        ):
            await observe_boot()

    await with_timeout(simulate(), (total + 32) * period, "ps")


@cocotb.test()
@cocotb.parametrize(profile=["scalar", "vector"])
async def bootrom_spi_first_read(dut: Any, profile: str) -> None:
    """Check SPI framing, ID, all header receives and the first SRAM word."""
    vector = profile == "vector"
    await _run(dut, build_image(vector=vector), VECTOR if vector else SCALAR, "start")


@cocotb.test()
async def bootrom_dual_port_margin(dut: Any) -> None:
    """Require port A before B in every phase and execute the held final word."""
    image = build_image(signature=True)
    phases: ProgrammingPhases = (set(), set())
    for boot, phase in enumerate(SHARED_RESET_RELEASE_PHASES):
        await _run(
            dut,
            image,
            SCALAR,
            "signature",
            phase_coverage=phases,
            reset_release_phase=phase,
            clocks_running=boot > 0,
        )
        if all(seen == PROGRAMMING_PHASES for seen in phases):
            break
    check_programming_phases(phases)


@cocotb.test()
async def opensbi_entry_and_sysreset(dut: Any) -> None:
    """Observe both firmware handoffs across a CPU-requested reboot."""
    await _run(dut, build_image(), SCALAR, "reboot")


@cocotb.test()
@cocotb.parametrize(fault=["crc", "bounds"])
async def fsbl_bad_image(dut: Any, fault: str) -> None:
    """Distinguish a post-copy CRC failure from a pre-copy bounds rejection."""
    await _run(dut, build_image().corrupt(fault), SCALAR, fault)
