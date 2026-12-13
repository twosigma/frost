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

import zlib
from collections import deque
from typing import Any

import cocotb
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    RisingEdge,
    ValueChange,
    with_timeout,
)

from cocotb_tests.cpu_structs import COMMIT_FIELDS
from cocotb_tests.instruction_trace import IntegerRegisters, fields
from cocotb_tests.sim_assertions import enable_simulation_assertions
from cocotb_tests.test_real_program import (
    _load_imem_predecode_model,
    hold_nic_without_mac_clocks,
    load_program_images,
    prepare_program_start,
    read_low_bram_words,
    start_clocks,
    wait_for_power_on_reset,
)
from cocotb_tests.vcu118_flash import (
    DTB,
    FLASH_BASE,
    FSBL,
    JEDEC,
    KEEP,
    MARKER,
    OPENSBI,
    POISON,
    SLOT,
    UBOOT,
    Image,
    SpiNor,
    build_image,
)

STATUS, BYTE, WORD, PROGRAM = 0x40023004, 0x40023008, 0x4002300C, 0x40023014
SCRUB = ((OPENSBI, 0x40000), (UBOOT, 0x200000), (DTB, 0x20000))
STALL = 1 << 20
SCALAR = 200_000_000
VECTOR = 162_500_000
EXC_MEM_REPLAY = 24


def cover(condition: bool, message: str) -> None:
    """Report missing stimulus or observations as undecided."""
    assert condition, f"undecided (missing coverage): {message}"


async def _fast_uart(dut: Any) -> None:
    """Shorten each TX bit to one divided clock, retaining the FIFO and TEMT."""
    counter = dut.uart_transmitter.baud_rate_prescaler_counter
    while True:
        await ValueChange(counter)
        if int(counter.value):
            counter.value = 0


async def _reset(dut: Any, period: int) -> None:
    await prepare_program_start(dut)
    soc = dut.cpu_and_memory_subsystem.soc
    hold_nic_without_mac_clocks(dut, (soc.nic_access_q,))
    dut.i_instr_mem_we.value = 0
    dut.i_uart_rx.value = 1
    dut.i_spi_miso.value = 1
    dut.i_ddr_status.value = 3
    dut.i_external_interrupt.value = 0
    dut.i_power_on_rst.value = 1
    soc.data_memory.sim_load_image.value = 0
    soc.gen_behavioral_ddr.ddr_model.sim_load_image.value = 0
    start_clocks((dut.i_clk,), period)
    start_clocks((dut.i_clk_div4,), 4 * period)
    await ClockCycles(dut.i_clk, 8)
    dut.i_power_on_rst.value = 0
    await ClockCycles(dut.i_clk, 12)
    await wait_for_power_on_reset(dut)
    await FallingEdge(dut.i_clk)
    load_program_images(dut)
    enable_simulation_assertions()
    cocotb.start_soon(_fast_uart(dut))
    # Use actual divided edges to establish phase zero for the monitor.
    await RisingEdge(dut.i_clk_div4)
    await ClockCycles(dut.i_clk, 3)
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1


async def _delay_responses(dut: Any, delay: int) -> None:
    """Stretch local response latency without replaying the MMIO request."""
    soc = dut.cpu_and_memory_subsystem.soc
    while True:
        await RisingEdge(soc.local_resp_valid)
        addr = int(soc.local_addr.value)
        # A one-clock delay makes the steady copy loop exactly 500 clocks.
        # Shift the preceding SPI receive by one clock too in that case.
        if (addr == PROGRAM and soc.local_write.value) or (
            delay == 1 and addr == WORD and not soc.local_write.value
        ):
            await FallingEdge(dut.i_clk)
            assert int(soc.local_state_q.value) == 3
            soc.local_resp_valid.value = 0
            await ClockCycles(dut.i_clk, delay, rising=False)
            assert int(soc.local_state_q.value) == 3 and not soc.local_resp_valid.value
            soc.local_resp_valid.value = 1
            await FallingEdge(soc.local_resp_valid)


class PortCollisionError(AssertionError):
    """Both BRAM clocks wrote at least one common byte on the same edge."""


class Programming:
    """Scoreboard the independent ports at their respective rising edges."""

    def __init__(self, dut: Any, data: bytes, delay: int | None) -> None:
        """Start with empty physical traces and a known payload."""
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.mem = self.soc.data_memory
        self.writer = self.soc.u_slice_writer
        self.words = [
            int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)
        ]
        self.delay = delay
        self.requests: list[int] = []
        self.responses: list[int] = []
        self.accept: list[int] = []
        self.a: list[tuple[int, int, int, int]] = []
        self.b: list[tuple[int, int, int, int]] = []
        self.done = 0
        self.blocked = 0
        self.tail_busy = False
        self.collisions: list[tuple[int, int, int, int]] = []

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

    def sample(self, cycle: int, phase: int) -> None:
        """Sample handshakes before the edge, including both ports on phase zero."""
        soc, mem, writer = self.soc, self.mem, self.writer
        if self.delay is not None:
            assert int(self.dut.i_clk_div4.value) == int(phase < 2), (cycle, phase)
        if (
            soc.local_valid.value
            and soc.local_ready.value
            and soc.local_req_write.value
        ):
            if int(soc.local_req_addr.value) == PROGRAM:
                self.requests.append(cycle)
                if self.delay is not None and len(self.requests) == len(self.words):
                    # Reserve port A with all loader write strobes low.
                    self.dut.i_instr_mem_en.value = 1
        if writer.accept.value and soc.boot_sram_slice_valid.value:
            assert soc.slice_req_ready.value
            index = len(self.accept)
            assert len(self.requests) == index + 1
            assert int(soc.boot_sram_word_addr_q.value) == FSBL // 4 + index
            assert int(soc.boot_sram_wdata_q.value) == self.words[index]
            self.accept.append(cycle)
        if (
            self.delay is not None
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
                if self.a and self.a[-1][0] == cycle and self.a[-1][1] == row:
                    if self.a[-1][2] & b_mask:
                        self.collisions.append(self.a[-1])
                        cocotb.log.warning(
                            "Same-edge collision A=%s B=%s", self.a[-1], self.b[-1]
                        )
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
            distance = abs(self.a[i][0] - self.b[i][0])
            if i < len(self.words) - 1:
                closest[phase] = min(closest.get(phase, distance), distance)
                writer_phases.add(writer_phase)
            assert self.requests[i] < self.accept[i] <= self.a[i][0]
            assert self.requests[i] < self.responses[i] < self.b[i][0]
            if self.delay is not None:
                cocotb.log.info(
                    "delay=%d phase=%d request=%d writer=%d writer_phase=%d response=%d "
                    "pop/A=(%d,%#x,%#x,%#018x) B=(%d,%#x,%#x,%#018x)",
                    self.delay,
                    phase,
                    self.requests[i],
                    self.accept[i],
                    writer_phase,
                    self.responses[i],
                    *self.a[i],
                    *self.b[i],
                )
        cocotb.log.info(
            "SRAM %d words, delay=%s, minimum separation by phase %s, drain=%d, held=%d",
            len(self.words),
            self.delay,
            closest,
            cycle - self.requests[-1],
            self.blocked,
        )
        if self.delay is not None:
            cover(
                set(closest) == set(range(4)), f"delay {self.delay} reached {closest}"
            )
            cover(writer_phases == set(range(4)), f"slice phases {writer_phases}")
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
        if self.probes < 16:
            # Eight test points then eight restores, including the 1 GiB offset.
            if self.probes in (7, 15):
                assert addr == 0xC0000000
            self.probes += 1
            return
        if self.region < len(SCRUB):
            start, size = SCRUB[self.region]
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
        if pc == self.image.bounds_pc:
            assert self.region == len(SCRUB)
            if self.mode == "bounds":
                cover(
                    (boot.regs[15], boot.regs[12]) == (SLOT - 32, SLOT - 31),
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
        if pc == self.image.compare_pc:
            data = self.image.payloads[self.stage]
            cover(self.checked == len(data), "complete CRC readback")
            assert self.first <= self.last < self.drained <= self.fence < cycle
            expected = int.from_bytes(
                self.image.flash[self.stage * SLOT + 16 : self.stage * SLOT + 20],
                "little",
            )
            actual = zlib.crc32(data)
            assert (boot.regs[11] & 0xFFFFFFFF, boot.regs[12] & 0xFFFFFFFF) == (
                expected,
                actual,
            )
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

    def __init__(self, dut: Any) -> None:
        """Pair AW and W in order and B by ID."""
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
            if addr in (MARKER, OPENSBI) and mask & 15:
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
        self, dut: Any, nor: SpiNor, hz: int, delay: int | None, mode: str
    ) -> None:
        """Use a new architectural shadow and scoreboards for each boot."""
        self.dut = dut
        self.soc = dut.cpu_and_memory_subsystem.soc
        self.core = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.nor = nor
        self.image = nor.image
        self.hz = hz
        self.prog = Programming(dut, self.image.payloads[0], delay)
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
        assert len(self.nor.frames) == count + 3
        assert not self.nor.tx and not self.nor.received and self.dut.o_spi_cs_n.value
        for index, (tx, rx) in enumerate(self.nor.frames[3:]):
            stage, payload = divmod(index, 2)
            offset = SLOT * stage + 32 * payload
            size = (len(self.image.payloads[stage]) + 3) & ~3 if payload else 32
            assert tx == b"\x13" + (FLASH_BASE + offset).to_bytes(4, "big") + bytes(
                size
            )
            assert rx[5:] == self.image.flash[offset : offset + size]

    def _response(self) -> None:
        soc = self.soc
        addr = int(soc.local_addr.value)
        if soc.local_write.value:
            if addr == PROGRAM:
                start = self.prog.requests[len(self.prog.responses)]
                assert self.cycle - start == 4 + (self.prog.delay or 0), (
                    self.cycle,
                    start,
                )
                self.prog.responses.append(self.cycle)
            return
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
        if self.prog.delay is not None and pc == FSBL + len(self.image.payloads[0]) - 4:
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
        if self.fsbl and self.prog.delay is None:
            self.dram.retire(self, commit, slot)
        if not commit["is_csr"]:
            self.regs.retire(commit)

    def sample(self, phase: int) -> None:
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
        if soc.local_resp_valid.value and soc.local_resp_ready.value:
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
            self.prog.sample(self.cycle, phase)
            if self.prog.a and not self.started:
                cover(len(self.nor.frames) == 4, "three commands and one FSBL header")
                cover(self.status is not None, "ROM status read")
                self.nor.check_start(self.hz)
                cover(self.read_bytes == 8 + 5 + 32 + 5 + 4, "ROM receive responses")
                cover(len(self.header) == 32, "all ROM header stores")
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
        if self.fsbl and self.prog.delay is None:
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


async def _run(dut: Any, image: Image, hz: int, delay: int | None, mode: str) -> None:
    period = round(1e12 / hz)
    nor = SpiNor(dut, image, period)
    total = (
        (1 << 24)
        + 64 * sum(size for _, size in SCRUB)
        + 8192 * sum(len(p) + 32 for p in image.payloads)
    )

    async def simulate() -> None:
        await _reset(dut, period)
        cocotb.start_soon(nor.clock())
        cocotb.start_soon(nor.select())
        if delay:
            cocotb.start_soon(_delay_responses(dut, delay))
        boot = Boot(dut, nor, hz, delay, mode)
        writes = Writebacks(dut)
        restart = 0
        pulse = 0
        edge = RisingEdge(dut.i_clk)
        for cycle in range(1, total + 1):
            await edge
            if mode == "reboot":
                writes.sample(cycle)
                if boot.dram.reset_store:
                    assert writes.saved == {MARKER: KEEP, OPENSBI: POISON}, writes.saved
                if boot.soc.sysreset_q.value:
                    assert not boot.soc.soc_axi_rst.value and dut.i_rst_n.value
                    if not restart:
                        cover(
                            boot.dram.reset_store and "PASS\n" in boot.uart,
                            "U-Boot reset request",
                        )
                        assert boot.replay_pc is None
                        assert not boot.prog.collisions
                        nor.restart()
                        restart = cycle
                        cocotb.log.info("SYSRESET at clock %d", cycle)
                        boot = Boot(dut, nor, hz, delay, mode)
                        boot.progress = cycle
                    pulse += 1
                    assert pulse <= 64
                    if pulse > 1:
                        assert boot.soc.soc_cpu_rst.value
                    assert not boot.soc.debug_soc_rst.value
                    continue
                if restart:
                    assert pulse == 64 and not boot.soc.soc_axi_rst.value
                    assert writes.saved[MARKER] == KEEP
                    if cycle == restart + pulse:
                        cocotb.log.info("SYSRESET released after %d clocks", pulse)
            boot.cycle = cycle
            phase = (cycle - 1) % 4
            if cycle <= 8:
                assert int(dut.i_clk_div4.value) == int(phase < 2)
            boot.sample(phase)
            if (mode == "start" and boot.started) or boot.signature:
                await ReadOnly()
                if boot.prog.collisions:
                    raise PortCollisionError(
                        f"first (clock,row,mask,data): {boot.prog.collisions[0]}"
                    )
                return
            if boot.dram.halt and cycle - boot.dram.halt == 4096:
                cover(boot.dram.wfi, "FSBL halted at WFI")
                cover(boot.dram.failure != 0, "failed header or CRC comparison")
                assert boot.dram.stage == 1
                assert boot.dram.copied == (
                    len(image.payloads[1]) if mode == "crc" else 0
                )
                assert (
                    not boot.dram.entry
                    and not boot.dram.pending
                    and not boot.prog.collisions
                )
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
                assert writes.saved[MARKER] == KEEP and not boot.prog.collisions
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

    await with_timeout(simulate(), (total + 32) * period, "ps")


@cocotb.test()
@cocotb.parametrize(hz=[SCALAR, VECTOR])
async def bootrom_spi_first_read(dut: Any, hz: int) -> None:
    """Check SPI framing, ID, all header receives and the first SRAM word."""
    await _run(dut, build_image(), hz, None, "start")


@cocotb.test()
@cocotb.parametrize(delay=[0, 1, 2, 8])
async def bootrom_dual_port_overlap(dut: Any, delay: int) -> None:
    """Sweep the local response and execute the final delayed word."""
    await _run(dut, build_image(True), SCALAR, delay, "signature")


# Four extra response clocks align the CPU store with the port A FIFO take.
@cocotb.test(expect_error=PortCollisionError)
async def bootrom_dual_port_collision(dut: Any) -> None:
    """Report equal-data overlap even when both raw copies read back correctly."""
    await _run(dut, build_image(True), SCALAR, 4, "signature")


@cocotb.test()
async def opensbi_entry_and_sysreset(dut: Any) -> None:
    """Observe both firmware handoffs across a CPU-requested reboot."""
    await _run(dut, build_image(), SCALAR, None, "reboot")


@cocotb.test()
@cocotb.parametrize(fault=["crc", "bounds"])
async def fsbl_bad_image(dut: Any, fault: str) -> None:
    """Distinguish a post-copy CRC failure from a pre-copy bounds rejection."""
    await _run(dut, build_image().corrupt(fault), SCALAR, None, fault)
