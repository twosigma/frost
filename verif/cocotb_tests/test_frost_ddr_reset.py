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

"""Check the board handoff at FROST's external DDR port with a real BRAM boot."""

from collections import deque
import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Release
from cocotb.triggers import ClockCycles, FallingEdge, Timer

from cocotb_tests.bram_programmer import program_bram_image
from cocotb_tests.cache.l2_index import l2_alias
from cocotb_tests.test_real_program import generate_divided_clock, prepare_program_start
from encoders.instruction_encode import (
    enc_b,
    enc_csr,
    enc_i,
    enc_i_load,
    enc_j,
    enc_lui,
    enc_r,
    enc_s,
)

BITS = int(os.environ["FROST_DDR_CAPACITY_LOG2_BYTES"])
BASE = 0x8000_0000
OFFSET = (1 << (BITS - 1)) + 0x100_0000
LINE = BASE + OFFSET
DIRTY = 0x5A
SLVERR, DECERR = 2, 3


def _address(addr: int) -> list[int]:
    # Shift a positive RV64 LUI result to avoid sign-extending bit 31.
    assert addr % 8192 == 0
    return [enc_lui(5, addr >> 13), enc_i(1, 5, 1, 5)]


def _program(cache_bytes: int, read_fault: bool) -> list[int]:
    # A trap parks at 0x100. The only demand load before the store is PC 16.
    words = [
        enc_i(0x100, 0, 0, 6),
        enc_csr(0x305, 6, 1, 0),
        *_address(LINE),
        enc_i_load(0, 5, 3, 7),
    ]
    if not read_fault:
        # Make the dirty data depend on the first fill. As in memerr_test,
        # serialize the conflict reads behind fence.i with a CSR dependency.
        words += [
            enc_i(DIRTY - 1, 7, 0, 7),
            enc_s(7, 5, 3, 0),
            0x0000100F,  # fence.i
            enc_csr(0xC00, 0, 2, 7),
        ]
        for k in range(1, 9):
            other = l2_alias(LINE, LINE + k * cache_bytes, cache_bytes)
            words += [
                *_address(other),
                enc_r(0, 0, 7, 7, 7),  # and x7,x7,zero
                enc_r(0, 7, 5, 0, 5),
                enc_i_load(0, 5, 3, 7),
            ]
    assert len(words) < 64
    return words + [enc_j(0, 0)] * (65 - len(words))


async def _start(dut: Any, words: list[int]) -> None:
    """Load BRAM, release only the interconnect and wait for its reset pipeline."""
    assert len(dut.o_ddr_axi_awaddr) == len(dut.o_ddr_axi_araddr) == BITS
    await prepare_program_start(dut)
    dut.i_uart_rx.value = 1
    dut.i_jtag_trst_n.value = 0
    dut.i_ddr_axi_rst_n.value = 0
    dut.i_instr_mem_we.value = 0
    dut.i_ddr_axi_awready.value = dut.i_ddr_axi_wready.value = 0
    dut.i_ddr_axi_arready.value = 1
    dut.i_ddr_axi_bvalid.value = dut.i_ddr_axi_rvalid.value = 0
    dut.i_ddr_axi_bresp.value = dut.i_ddr_axi_rresp.value = 0
    dut.i_ddr_axi_rlast.value = 1
    dut.i_ecc_present.value = dut.i_ecc_poll.value = 0
    dut.i_ecc_ce_valid.value = dut.i_ecc_ue_valid.value = 0
    dut.i_ecc_ce_addr_valid.value = dut.i_ecc_ue_addr_valid.value = 0
    await Timer(1, unit="ns")
    Clock(dut.i_clk, 10, unit="ns").start()
    cocotb.start_soon(generate_divided_clock(dut, image_loader=lambda _: None))
    await ClockCycles(dut.i_clk_div4, 8)
    await program_bram_image(dut, [(4 * i, word) for i, word in enumerate(words)])
    await FallingEdge(dut.i_clk)
    assert dut.ddr_axi_reset.value
    dut.i_ddr_axi_rst_n.value = 1
    # ddr_axi_isolation releases soc_axi_rst on the 8th edge, and soc_axi_slave
    # accepts write responses from the 9th.
    for _ in range(9):
        await FallingEdge(dut.i_clk)
        assert not dut.o_ddr_axi_awvalid.value and not dut.o_ddr_axi_wvalid.value
        assert not dut.o_ddr_axi_arvalid.value
        assert not dut.cpu_and_memory_subsystem.cpu.cluster_memory.f_resp_valid.value
    assert not dut.cpu_and_memory_subsystem.soc.soc_axi_rst.value
    assert not dut.ddr_axi_reset.value and dut.reset_synchronized.value


def _records(dut: Any) -> tuple[int, int, int, int]:
    unit = dut.cpu_and_memory_subsystem.soc.memory_errors
    assert not unit.i_ecc_present.value and not unit.i_ecc_poll.value
    assert not unit.ecc_polls_q.value
    return (
        int(unit.axi_rd_errs_q.value),
        int(unit.axi_wr_errs_q.value),
        int(unit.status_q.value),
        int(unit.axi_err_q.value),
    )


async def _broadcast(dut: Any) -> set[int]:
    """Send scrub replies and exercise the fill and writeback ID ranges."""
    platform = dut.cpu_and_memory_subsystem
    ids = set()
    for cycle in range(72):
        dut.i_ddr_axi_awready.value = int(cycle % 7 < 4)
        dut.i_ddr_axi_wready.value = int(cycle % 5 < 3)
        dut.i_ddr_axi_bid.value = cycle % 32 if 32 <= cycle < 64 else 0
        dut.i_ddr_axi_bvalid.value = int(cycle >= 32 or cycle % 8 < 5)
        # A refused sweep would withhold release. Probe those codes too
        # during the hold, then end with a clean ID-zero burst.
        dut.i_ddr_axi_bresp.value = SLVERR if 16 <= cycle < 24 else 0
        await Timer(1, unit="ns")
        assert platform.soc.rst_core.value and not platform.soc.soc_axi_rst.value
        assert not dut.o_ddr_axi_awvalid.value and not dut.o_ddr_axi_wvalid.value
        assert not dut.o_ddr_axi_arvalid.value
        assert not platform.cpu.cluster_memory.f_resp_valid.value
        assert _records(dut) == (0, 0, 0, 0)
        if dut.i_ddr_axi_bvalid.value:
            assert dut.o_ddr_axi_bready.value
            ids.add(int(dut.i_ddr_axi_bid.value))
        await FallingEdge(dut.i_clk)
    assert ids == set(range(32))
    dut.i_ddr_axi_bvalid.value = 0
    return ids


async def _run(dut: Any, error: int) -> None:
    """Match accepted replies to cache completions and the error registers."""
    await _start(dut, _program(int(dut.L2_CACHE_BYTES.value), error == SLVERR))
    ids = await _broadcast(dut)
    platform = dut.cpu_and_memory_subsystem
    cpu = platform.cpu.hart.cpu_inst
    cluster = platform.cpu.cluster_memory
    master = cluster.memory_fabric.master
    dut.i_rst_n.value = 1
    # A channel stays stalled for its first two offers. Replies are held
    # through READY backpressure, including three cycles for the error beat.
    reads: deque[tuple[int, int]] = deque()
    writes: deque[tuple[int, int]] = deque()
    aw: deque[tuple[int, int]] = deque()
    data: deque[int] = deque()
    expected: dict[int, tuple[int, int]] = {}
    channels = (
        ("ar", dut.o_ddr_axi_arvalid, dut.i_ddr_axi_arready),
        ("aw", dut.o_ddr_axi_awvalid, dut.i_ddr_axi_awready),
        ("w", dut.o_ddr_axi_wvalid, dut.i_ddr_axi_wready),
    )
    stalls = {ch: 0 for ch, _, _ in channels}
    record = (0, 0, 0, 0)
    forced = None
    blocked = 0
    completions = []
    first_read = None
    write_id = None
    stable = 0
    for cycle in range(6000):
        assert _records(dut) == record
        if cluster.f_resp_valid.value:
            tag = int(cluster.f_resp_id.value)
            assert tag in expected, f"unexpected completion ID {tag}"
            resp, payload = expected.pop(tag)
            assert int(cluster.f_resp_error.value) == int(resp != 0)
            assert int(cluster.f_resp_rdata.value) == payload
            completions.append(tag)

        for ch, _, ready in channels:
            ready.value = int(stalls[ch] >= 2)
        rcode = SLVERR if error == SLVERR and reads and reads[0][1] == OFFSET else 0
        bcode = DECERR if error == DECERR and writes else 0
        if (rcode or bcode) and blocked < 3 and forced is None:
            forced = master.o_axi_rready if rcode else master.o_axi_bready
            forced.value = Force(0)
        if forced is not None and blocked == 3:
            forced.value = Release()
            forced = None
        dut.i_ddr_axi_rvalid.value = int(bool(reads))
        dut.i_ddr_axi_bvalid.value = int(bool(writes))
        if reads:
            dut.i_ddr_axi_rid.value = reads[0][0]
            dut.i_ddr_axi_rdata.value = int(reads[0][1] == OFFSET)
            dut.i_ddr_axi_rresp.value = rcode
        if writes:
            dut.i_ddr_axi_bid.value = writes[0][0]
            dut.i_ddr_axi_bresp.value = bcode
        await Timer(1, unit="ns")
        if forced is not None:
            assert not (dut.o_ddr_axi_rready if rcode else dut.o_ddr_axi_bready).value
            blocked += 1
        for queue, ready, code in (
            (reads, dut.o_ddr_axi_rready, rcode),
            (writes, dut.o_ddr_axi_bready, bcode),
        ):
            if queue and ready.value:
                tag, offset = queue.popleft()
                assert tag in ids and tag not in expected
                expected[tag] = (code, int(queue is reads and offset == OFFSET))
                if code:
                    assert offset == OFFSET and blocked == 3 and not any(record)
                    write = int(code == DECERR)
                    record = (
                        1 - write,
                        write,
                        4 << write,
                        tag << 8 | code << 1 | write,
                    )
                    dut._log.info(
                        "accepted error offset=%#x ID=%d RESP=%d stalled=%d",
                        offset,
                        tag,
                        code,
                        blocked,
                    )
        for ch, valid, ready in channels:
            if not valid.value:
                continue
            if not ready.value:
                stalls[ch] += 1
                continue
            if ch == "ar":
                offer = (int(dut.o_ddr_axi_arid.value), int(dut.o_ddr_axi_araddr.value))
                if first_read is None:
                    first_read = offer
                    assert first_read[1] == OFFSET
                reads.append(offer)
            elif ch == "aw":
                aw.append(
                    (int(dut.o_ddr_axi_awid.value), int(dut.o_ddr_axi_awaddr.value))
                )
            else:
                assert (
                    dut.o_ddr_axi_wlast.value
                    and int(dut.o_ddr_axi_wstrb.value) == (1 << 64) - 1
                )
                data.append(int(dut.o_ddr_axi_wdata.value))
        if aw and data:
            write_id, addr = aw.popleft()
            assert addr == OFFSET and data.popleft() == DIRTY
            writes.append((write_id, addr))

        if error != DECERR:
            assert not platform.cpu.o_fatal_error.value
        if error == SLVERR and (
            stable or (int(cpu.csr_file_inst.mcause.value) == 5 and any(record))
        ):
            assert int(cpu.csr_file_inst.mcause.value) == 5
            assert int(cpu.csr_mepc.value) == 16
            assert int(cpu.csr_file_inst.mtval.value) == LINE
            stable += 1
        if error == DECERR and (stable or platform.cpu.o_fatal_error.value):
            assert (
                platform.cpu.o_fatal_error.value
                and int(platform.cpu.o_fatal_addr.value) == LINE
            )
            assert cpu.i_fatal_stop.value and any(record)
            stable += 1
            if stable > 3:
                assert not platform.cpu.o_debug_commit_valid.value
        if not error and write_id in completions:
            stable += 1
        if stable >= 32:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(
            f"handoff timeout AR={first_read} AW={write_id} completed={completions[:16]} record={record} mcause={cpu.csr_file_inst.mcause.value}"
        )
    assert first_read is not None and first_read[0] in completions and stalls["ar"] == 2
    if error != SLVERR:
        assert write_id is not None and completions.count(write_id) == 1
        assert stalls["aw"] == stalls["w"] == 2
    assert bool(error) == bool(any(record))
    if error == SLVERR:
        dut._log.info("demand load mcause=5 mepc=16 mtval=%#x", LINE)
    elif error == DECERR:
        dut._log.info("fatal address=%#x retirement stopped", LINE)
    dut._log.info(
        "aperture=%d held IDs=%d AR=%s AWID=%s cache completions=%s records=%s no ECC polls, stable for %d cycles",
        BITS,
        len(ids),
        first_read,
        write_id,
        completions,
        record,
        stable,
    )


@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_live_transport(dut: Any) -> None:
    """Keep the DDR transport running through the sweep and complete the first fill and eviction."""
    await _run(dut, 0)


if BITS == 31:

    @cocotb.test(timeout_time=100, timeout_unit="us")
    async def test_read_slverr(dut: Any) -> None:
        """One stalled read error records its ID and faults the demand load."""
        await _run(dut, SLVERR)

    @cocotb.test(timeout_time=100, timeout_unit="us")
    async def test_writeback_decerr(dut: Any) -> None:
        """One stalled dirty eviction error records its ID and stops retirement."""
        await _run(dut, DECERR)

    @cocotb.test(timeout_time=150, timeout_unit="us")
    async def test_dma_concurrent_with_ddr_errors_and_reset(dut: Any) -> None:
        """Check DMA and scrub errors, fatal writeback during a fill and reset."""
        src = LINE + 0x2000
        dst = LINE + 0x4000
        scrub = LINE + 0x6000
        dst2 = LINE + 0x8000
        src_off = OFFSET + 0x2000
        scrub_off = OFFSET + 0x6000
        cache_bytes = int(dut.L2_CACHE_BYTES.value)

        # Compact BRAM program:
        # Enable memerr IRQs and start a DMA copy that gets SLVERR. Issue
        # a scrub AMO that gets DECERR before polling the DMA status.
        # Clear the error and check a clean fill at DST. On the first boot,
        # evict dirty LINE during a 256-line fill at DST2 and fail writeback.
        words: list[int] = [
            enc_i(0x300, 0, 0, 6),
            enc_csr(0x305, 6, 1, 0),  # mtvec = 0x300
            enc_lui(8, 0x40020),  # x8 = dma_test_engine
            enc_lui(9, 0x40021),  # x9 = memory_error_unit
            enc_i(0x3F, 0, 0, 6),
            enc_s(6, 9, 2, 0x08),  # memerr IRQ_EN = 0x3F
            # Program DMA copy SRC -> DST (64 B, MODE=4 copy+IRQ) and start.
            *_address(src),
            enc_s(5, 8, 2, 0x08),  # DMA SRC
            *_address(dst),
            enc_s(5, 8, 2, 0x0C),  # DMA DST
            enc_i(64, 0, 0, 6),
            enc_s(6, 8, 2, 0x10),  # DMA LEN = 64
            enc_i(4, 0, 0, 6),
            enc_s(6, 8, 2, 0x14),  # DMA MODE = IRQ (copy)
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x00),  # DMA CTRL = START
            # Execute a scrub AMO before polling the DMA result.
            *_address(scrub),
            0x0002B02F,  # amoadd.d x0, x0, (x5)
        ]
        # Poll DMA CTRL until BUSY (bit 0) clears.
        poll1 = len(words)
        words += [
            enc_i_load(0x00, 8, 2, 6),  # lw x6, 0(x8)
            enc_i(1, 6, 7, 7),  # andi x7, x6, 1
            enc_b(0, 7, 1, -8),  # bne x7, x0, poll1
            enc_lui(10, 0x40000),  # x10 = UART TX
            enc_s(6, 10, 0, 0),  # emit phase-1 DMA CTRL (expect 0x0C)
            enc_i_load(0x24, 8, 2, 7),
            enc_s(7, 10, 0, 0),  # emit phase-1 DMA LINES (expect 0x00)
            # Clear DMA error, then run a clean 64-byte fill to DST.
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x04),  # DMA ACK
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x14),  # DMA MODE = FILL
            enc_lui(6, 0x12340),
            enc_i(0x55, 6, 0, 6),  # DMA PATTERN = 0x12340055
            enc_s(6, 8, 2, 0x18),
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x00),  # DMA CTRL = START
        ]
        assert poll1 > 0
        words += [
            enc_i_load(0x00, 8, 2, 6),
            enc_i(1, 6, 7, 7),
            enc_b(0, 7, 1, -8),  # poll until !BUSY
            enc_s(6, 10, 0, 0),  # emit clean DMA CTRL (expect 0x02)
            *_address(dst),
            enc_i_load(0, 5, 2, 7),  # read back filled word 0 (0x12340055)
            enc_s(7, 10, 0, 0),  # emit low byte (expect 0x55)
            enc_i_load(0x04, 9, 2, 7),  # memerr STATUS
            enc_s(7, 10, 0, 0),
            enc_i_load(0x10, 9, 2, 7),  # memerr CE_COUNT
            enc_s(7, 10, 0, 0),
            enc_i_load(0x14, 9, 2, 7),  # memerr UE_COUNT
            enc_s(7, 10, 0, 0),
            # Phase 2: dirty LINE, start 256-line DMA fill to DST2, evict LINE.
            *_address(LINE),
            enc_i_load(0, 5, 3, 7),
            enc_i(DIRTY, 0, 0, 7),
            enc_s(7, 5, 3, 0),
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x04),  # DMA ACK
            *_address(dst2),
            enc_s(5, 8, 2, 0x0C),  # DMA DST = dst2
            enc_lui(6, 2),
            enc_s(6, 8, 2, 0x10),  # DMA LEN = 8192 (256 lines)
            enc_i(1, 0, 0, 6),
            enc_s(6, 8, 2, 0x00),  # DMA START (active during eviction)
            0x0000100F,  # fence.i
            enc_csr(0xC00, 0, 2, 7),
        ]
        for k in range(1, 9):
            other = l2_alias(LINE, LINE + k * cache_bytes, cache_bytes)
            words += [
                *_address(other),
                enc_r(0, 0, 7, 7, 7),
                enc_r(0, 7, 5, 0, 5),
                enc_i_load(0, 5, 3, 7),
            ]
        words.append(enc_j(0, 0))
        assert len(words) <= 192, len(words)
        words += [0] * (192 - len(words))
        # Trap handler at 0x300: record mcause/mtval/mepc to 0x380..0x390 and resume.
        words += [
            enc_csr(0x342, 0, 2, 28),
            enc_s(28, 0, 3, 0x380),
            enc_csr(0x343, 0, 2, 28),
            enc_s(28, 0, 3, 0x388),
            enc_csr(0x341, 0, 2, 28),
            enc_s(28, 0, 3, 0x390),
            enc_i(4, 28, 0, 28),
            enc_csr(0x341, 28, 1, 0),
            0x30200073,  # mret
        ]
        words += [0] * (240 - len(words))

        await _start(dut, words)
        await _broadcast(dut)
        platform = dut.cpu_and_memory_subsystem
        soc = platform.soc
        unit = soc.memory_errors
        cpu = platform.cpu.hart.cpu_inst
        mem: dict[int, int] = {}

        async def run_boot(inject_ecc: bool, expect_fatal: bool) -> None:
            dut.i_rst_n.value = 1
            reads: deque[tuple[int, int]] = deque()
            writes: deque[tuple[int, int]] = deque()
            aw: deque[tuple[int, int]] = deque()
            wdata_q: deque[int] = deque()
            uart_bytes: list[int] = []
            ecc_sent = False
            phase1_checked = False
            fatal_cycles = 0
            post_fatal_axi = 0
            for cycle in range(12000):
                dut.i_ddr_axi_arready.value = 1
                dut.i_ddr_axi_awready.value = 1
                dut.i_ddr_axi_wready.value = 1
                if inject_ecc and not ecc_sent and cycle == 40:
                    dut.i_ecc_present.value = 1
                    dut.i_ecc_ce_valid.value = 1
                    dut.i_ecc_ce_count.value = 3
                    dut.i_ecc_ce_addr_valid.value = 1
                    dut.i_ecc_ce_addr.value = LINE + 0x100
                    dut.i_ecc_ue_valid.value = 1
                    dut.i_ecc_ue_addr_valid.value = 1
                    dut.i_ecc_ue_addr.value = LINE + 0x200
                    ecc_sent = True
                else:
                    dut.i_ecc_ce_valid.value = 0
                    dut.i_ecc_ce_addr_valid.value = 0
                    dut.i_ecc_ue_valid.value = 0
                    dut.i_ecc_ue_addr_valid.value = 0

                dut.i_ddr_axi_rvalid.value = int(bool(reads))
                if reads:
                    rid, raddr = reads[0]
                    dut.i_ddr_axi_rid.value = rid
                    dut.i_ddr_axi_rdata.value = mem.get(raddr, 0)
                    if raddr == src_off:
                        dut.i_ddr_axi_rresp.value = SLVERR
                    elif raddr == scrub_off:
                        dut.i_ddr_axi_rresp.value = DECERR
                    else:
                        dut.i_ddr_axi_rresp.value = 0
                dut.i_ddr_axi_bvalid.value = int(bool(writes))
                if writes:
                    bid, waddr = writes[0]
                    dut.i_ddr_axi_bid.value = bid
                    dut.i_ddr_axi_bresp.value = (
                        DECERR if expect_fatal and waddr == OFFSET else 0
                    )
                await Timer(1, unit="ns")
                if soc.o_uart_wr_en.value:
                    uart_bytes.append(int(soc.o_uart_wr_data.value))
                if reads and dut.o_ddr_axi_rready.value:
                    reads.popleft()
                if writes and dut.o_ddr_axi_bready.value:
                    writes.popleft()
                if dut.o_ddr_axi_arvalid.value and dut.i_ddr_axi_arready.value:
                    ar = (
                        int(dut.o_ddr_axi_arid.value),
                        int(dut.o_ddr_axi_araddr.value),
                    )
                    reads.append(ar)
                    if fatal_cycles > 0:
                        post_fatal_axi += 1
                if dut.o_ddr_axi_awvalid.value and dut.i_ddr_axi_awready.value:
                    aw.append(
                        (
                            int(dut.o_ddr_axi_awid.value),
                            int(dut.o_ddr_axi_awaddr.value),
                        )
                    )
                    if fatal_cycles > 0:
                        post_fatal_axi += 1
                if dut.o_ddr_axi_wvalid.value and dut.i_ddr_axi_wready.value:
                    wdata_q.append(int(dut.o_ddr_axi_wdata.value))
                    if fatal_cycles > 0:
                        post_fatal_axi += 1
                if aw and wdata_q:
                    wid, waddr = aw.popleft()
                    wval = wdata_q.popleft()
                    if not (expect_fatal and waddr == OFFSET):
                        mem[waddr] = wval
                    writes.append((wid, waddr))

                if not phase1_checked and len(uart_bytes) >= 7:
                    assert uart_bytes[:4] == [0x0C, 0x00, 0x02, 0x55], uart_bytes
                    assert int(unit.axi_rd_errs_q.value) == 2
                    assert not platform.cpu.o_fatal_error.value
                    assert int(cpu.csr_file_inst.mcause.value) == 7
                    assert int(cpu.csr_file_inst.mtval.value) == scrub
                    assert int(unit.irq_en_q.value) == 0x3F
                    if inject_ecc:
                        assert uart_bytes[4:7] == [0x37, 0x03, 0x01], uart_bytes
                        assert int(unit.status_q.value) & 0x37 == 0x37
                    else:
                        assert uart_bytes[4:7] == [0x04, 0x00, 0x00], uart_bytes
                    phase1_checked = True
                    if not expect_fatal:
                        return

                if expect_fatal and platform.cpu.o_fatal_error.value:
                    if fatal_cycles == 0:
                        engine = soc.gen_cached_tier.dma_engine.engine
                        assert int(engine.busy_q.value)
                        assert 0 < int(engine.lines_q.value) < 256
                    assert int(platform.cpu.o_fatal_addr.value) == LINE
                    assert int(unit.axi_wr_errs_q.value) == 1
                    assert int(unit.status_q.value) & 0x08
                    assert int(unit.axi_err_q.value) & 0x07 == (DECERR << 1) | 1
                    assert not soc.gen_cached_tier.dma_bridge.i_line_req_ready.value
                    fatal_cycles += 1
                    if fatal_cycles > 4:
                        assert not platform.cpu.o_debug_commit_valid.value
                    if fatal_cycles >= 32:
                        assert phase1_checked
                        assert post_fatal_axi == 0, (
                            f"{post_fatal_axi} DDR transfers after fatal stop"
                        )
                        return
                await FallingEdge(dut.i_clk)
            raise AssertionError(
                f"timeout phase1={phase1_checked} uart={uart_bytes} "
                f"fatal={platform.cpu.o_fatal_error.value} "
                f"rd_errs={unit.axi_rd_errs_q.value} wr_errs={unit.axi_wr_errs_q.value}"
            )

        await run_boot(inject_ecc=True, expect_fatal=True)
        # Core-only reset while DDR AXI stays out of reset must clear fatal
        # state and memerr registers and allow a clean rebooted DMA transfer.
        await FallingEdge(dut.i_clk)
        dut.i_rst_n.value = 0
        dut.i_ecc_present.value = 0
        for _ in range(16):
            await FallingEdge(dut.i_clk)
        assert not platform.cpu.o_fatal_error.value
        assert int(unit.axi_rd_errs_q.value) == 0
        assert int(unit.axi_wr_errs_q.value) == 0
        assert int(unit.status_q.value) == 0
        mem.clear()
        await run_boot(inject_ecc=False, expect_fatal=False)


if BITS == 30:

    @cocotb.test(timeout_time=100, timeout_unit="us")
    @cocotb.parametrize(width=(1, 2, 3, 4, 20), phase=(0, 1, 2, 3))
    async def test_uart_bram_restart(dut: Any, width: int, phase: int) -> None:
        """Replay a board reset pulse at FROST with both UART FIFOs initially empty."""
        # The first boot initializes a zero BRAM byte and parks. The first
        # data access on restart must read back that byte and send it once.
        words = [
            enc_i_load(0x100, 0, 4, 5),
            enc_i(DIRTY, 0, 0, 6),
            enc_s(6, 0, 0, 0x100),
            enc_b(0, 5, 0, 12),
            enc_lui(7, 0x40000),
            enc_s(5, 7, 0, 0),
            enc_j(0, 0),
        ]
        await _start(dut, words + [0] * (65 - len(words)))
        dut.i_rst_n.value = 1
        tx = dut.uart_transmitter
        soc = dut.cpu_and_memory_subsystem.soc
        await ClockCycles(dut.i_clk_div4, 128)
        assert (
            int(
                dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_file_inst.instret_counter.value
            )
            > 10
        )
        assert tx.o_ready.value and not tx.i_valid.value
        await ClockCycles(dut.i_clk, 3 + phase)
        await FallingEdge(dut.i_clk)
        dut.i_rst_n.value = 0
        divided = 0
        writes = []
        transfers = []
        main_reset = slow_reset = 0
        for i in range(1000):
            if i == width:
                dut.i_rst_n.value = 1
            await Timer(1, unit="ns")
            assert int(dut.i_rst_n.value) == int(i >= width)
            if soc.o_uart_wr_en.value:
                writes.append(int(soc.o_uart_wr_data.value))
            if (i + phase) % 4 == 0:
                divided += int(not dut.i_rst_n.value)
                slow_reset += int(tx.i_rst.value)
                if not tx.i_rst.value and tx.i_valid.value and tx.o_ready.value:
                    transfers.append(int(tx.i_data.value))
            main_reset += int(dut.reset_synchronized.value)
            previous = int(dut.i_clk_div4.value)
            await FallingEdge(dut.i_clk)
            rise = not previous and dut.i_clk_div4.value
            assert bool(rise) == ((i + phase) % 4 == 0)
            if transfers and not tx.o_ready.value and i > width + 128:
                break
        assert main_reset >= width and slow_reset >= divided
        assert writes == transfers == [DIRTY]
        dut._log.info(
            "input width=%d phase=%d main/divided reset edges=%d/%d BRAM to UART=%s",
            width,
            phase,
            main_reset,
            slow_reset,
            transfers,
        )
