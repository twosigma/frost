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

"""Exercise nic_engine standalone against a Python AXI4-Stream MAC model.

Check every TKEEP termination lane, TX checksum and segmentation metadata,
abort signalling, MAC sideband controls and counters, and RESET restart pulses.
Trace ring progress, completions and interrupts after descriptor and status
errors. Check open-chain TX ring restart and TX readiness loss around stalled
MAC offers and the final merge transfer.
"""

from collections import deque
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, with_timeout

from cocotb_tests.axi.axil_model import AxilMaster
from cocotb_tests.nic.dma_model import (
    ABORT,
    DONE,
    ERR,
    FIRST,
    KIND_DATA,
    KIND_DESC,
    KIND_STATUS,
    LAST,
    PARAM,
    Memory,
    desc_status,
    post_desc,
)
from cocotb_tests.nic.test_nic_top import (
    ABI_CTRL,
    ABI_RX_CSUM,
    CNT_RX_BYTES,
    CNT_RX_DESC_ERR,
    CNT_RX_FRAMES,
    CNT_TX_ABORTED,
    CNT_TX_BYTES,
    CNT_TX_DESC_ERR,
    CNT_TX_FRAMES,
    COUNTERS,
    COUNTERS_EXT,
    CTRL,
    CTRL_PROMISC,
    CTRL_RESET,
    CTRL_RX_EN,
    CTRL_TX_EN,
    DECERR,
    ID,
    IRQ_DESC_ERR,
    IRQ_LINK,
    IRQ_MASK,
    IRQ_RX,
    IRQ_RX_DROP,
    IRQ_STATUS,
    IRQ_TX,
    LINE,
    LINK,
    LINK_CARRIER,
    MAC_HI,
    MAC_LO,
    NUM_BASE_COUNTERS,
    OTHER,
    PAUSE_CTRL,
    PAUSE_HIGH_WATER,
    PAUSE_INTERVAL,
    PAUSE_LOW_WATER,
    PHY_CTRL,
    PHY_STATUS,
    RX_BASE,
    RX_BUF,
    RX_COALESCE,
    RX_FIFO_DEPTH_REG,
    RX_FIFO_LIMIT,
    RX_HEAD,
    RX_RING,
    RX_SIZE,
    RX_SIZE_LOG2,
    RX_TAIL,
    SLVERR,
    STATION,
    ST_RESET_BUSY,
    ST_RX_IDLE,
    ST_RX_READY,
    ST_TX_IDLE,
    ST_TX_READY,
    STATUS,
    TX_BASE,
    TX_BUF,
    TX_COALESCE,
    TX_HEAD,
    TX_RING,
    TX_SIZE,
    TX_SIZE_LOG2,
    TX_TAIL,
    _AxiPort,
)
from cocotb_tests.nic.test_nic_tx_segment import Packet

CORE_PS = 3334
CNT_RX_ABORTED = 5


def _counter_offset(index: int) -> int:
    if index < NUM_BASE_COUNTERS:
        return COUNTERS + 8 * index
    return COUNTERS_EXT + 8 * (index - NUM_BASE_COUNTERS)


class _AxisMacModel:
    """Core-clock 64-bit AXI4-Stream MAC peer with optional loopback and stalls."""

    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.loopback = True
        self.stall_tx = True
        self.hold_tx = False
        self.tx_frames: list[tuple[bytes, int, bool]] = []
        self.rx_queue: deque[bytes] = deque()
        self.restarts = 0
        self.limit_writes: list[int] = []
        self.limit_cycles = 3
        self._limit_busy = 0
        self.ready_bits = 3
        # RX_CLK_OK | TX_CLK_OK | RX_SIGNAL_OK | TX_LINK_READY | RX_LOCKED -> CARRIER=1.
        self.link_bits = 0xF1
        self.raw_loopback_en = 1
        self.totals = [0] * 21

    def pack_totals(self) -> int:
        value = 0
        for idx, count in enumerate(self.totals):
            value |= (count & ((1 << 64) - 1)) << (64 * idx)
        return value

    async def run(self) -> None:
        dut = self.dut
        tx_buf = bytearray()
        tx_csum_first: int | None = None
        rx_beats: deque[tuple[int, int, int]] = deque()
        while True:
            await FallingEdge(dut.i_clk)
            dut.i_mac_ready.value = self.ready_bits
            dut.i_mac_link.value = self.link_bits
            dut.i_mac_raw_loopback_en.value = self.raw_loopback_en
            dut.i_mac_totals.value = self.pack_totals()
            dut.i_mac_rx_fifo_limit_busy.value = int(self._limit_busy > 0)

            tx_ready = int(
                not self.hold_tx and (not self.stall_tx or self.rng.randrange(4) != 0)
            )
            dut.i_mac_tx_tready.value = tx_ready

            if not rx_beats and self.rx_queue:
                frame = self.rx_queue.popleft()
                for off in range(0, len(frame), 8):
                    chunk = frame[off : off + 8]
                    keep = (1 << len(chunk)) - 1
                    last = int(off + 8 >= len(frame))
                    rx_beats.append((int.from_bytes(chunk, "little"), keep, last))
            if rx_beats:
                data, keep, last = rx_beats[0]
                dut.i_mac_rx_tvalid.value = 1
                dut.i_mac_rx_tdata.value = data
                dut.i_mac_rx_tkeep.value = keep
                dut.i_mac_rx_tlast.value = last
            else:
                dut.i_mac_rx_tvalid.value = 0
                dut.i_mac_rx_tdata.value = 0
                dut.i_mac_rx_tkeep.value = 0
                dut.i_mac_rx_tlast.value = 0

            await RisingEdge(dut.i_clk)
            if int(dut.o_mac_rst.value):
                tx_buf.clear()
                tx_csum_first = None
                rx_beats.clear()
                self._limit_busy = 0
                continue
            if int(dut.o_mac_restart.value):
                self.restarts += 1
            if int(dut.o_mac_rx_fifo_limit_wr.value):
                self.limit_writes.append(int(dut.o_mac_rx_fifo_limit.value))
                self._limit_busy = self.limit_cycles
            elif self._limit_busy > 0:
                self._limit_busy -= 1

            if not (int(dut.i_mac_ready.value) & 1):
                # A TX-domain reset discards the unfinished frame in the MAC FIFO.
                tx_buf.clear()
                tx_csum_first = None
            elif tx_ready and int(dut.o_mac_tx_tvalid.value):
                keep = int(dut.o_mac_tx_tkeep.value)
                assert keep in {0x01, 0x03, 0x07, 0x0F, 0x1F, 0x3F, 0x7F, 0xFF}, (
                    f"non-contiguous TX tkeep: {hex(keep)}"
                )
                nbytes = keep.bit_count()
                abort = bool(int(dut.o_mac_tx_tuser.value))
                csum = int(dut.o_mac_tx_csum.value)
                # A closing abort beat needs no checksum metadata.
                if tx_csum_first is None:
                    tx_csum_first = csum
                elif not abort:
                    assert csum == tx_csum_first, "TX csum changed mid-frame"
                word = int(dut.o_mac_tx_tdata.value).to_bytes(8, "little")
                tx_buf.extend(word[:nbytes])
                last = bool(int(dut.o_mac_tx_tlast.value))
                if last or abort:
                    frame_bytes = bytes(tx_buf)
                    self.tx_frames.append((frame_bytes, tx_csum_first, abort))
                    if self.loopback and not abort:
                        self.rx_queue.append(frame_bytes)
                    tx_buf.clear()
                    tx_csum_first = None

            if not (int(dut.i_mac_ready.value) & 2):
                # RX reset discards the rest of the current frame.
                rx_beats.clear()
            elif rx_beats and int(dut.o_mac_rx_tready.value):
                rx_beats.popleft()


class _EngineBench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.seed = seed
        self.mem = Memory()
        self.dma: _AxiPort
        self.regs = AxilMaster(dut, "reg_axil")
        self.mac = _AxisMacModel(dut, seed + 17)
        self.tasks: list[Any] = []
        self.tx_tail = 0
        self.rx_tail = 0

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.i_clk, CORE_PS, unit="ps").start()
        self.regs.idle()
        for sig in (
            dut.i_dma_axi_awready,
            dut.i_dma_axi_wready,
            dut.i_dma_axi_bvalid,
            dut.i_dma_axi_bid,
            dut.i_dma_axi_bresp,
            dut.i_dma_axi_arready,
            dut.i_dma_axi_rvalid,
            dut.i_dma_axi_rid,
            dut.i_dma_axi_rdata,
            dut.i_dma_axi_rresp,
            dut.i_dma_axi_rlast,
            dut.i_mac_tx_tready,
            dut.i_mac_rx_tvalid,
            dut.i_mac_rx_tdata,
            dut.i_mac_rx_tkeep,
            dut.i_mac_rx_tlast,
            dut.i_mac_ready,
            dut.i_mac_link,
            dut.i_mac_raw_loopback_en,
            dut.i_mac_rx_fifo_limit_busy,
            dut.i_mac_totals,
            dut.i_phy_diag,
        ):
            sig.value = 0
        dut.i_phy_status.value = 0xF
        dut.i_rst_hold.value = 0
        dut.i_rst_preset.value = 0
        dut.i_rst.value = 1
        self.dma = _AxiPort(dut, self.mem, self.seed)
        self.tasks = [
            self.dma._task,
            cocotb.start_soon(self.mac.run()),
        ]
        await self.cycles(6)
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = 0
        await self.wait_status(ST_RESET_BUSY, 0)
        await self.wait_status(ST_RX_READY | ST_TX_READY, ST_RX_READY | ST_TX_READY)

    def stop(self) -> None:
        for task in self.tasks:
            task.cancel()

    async def cycles(self, count: int) -> None:
        for _ in range(count):
            await RisingEdge(self.dut.i_clk)

    async def wr(self, offset: int, value: int) -> None:
        strb = 0xF0 if offset & 4 else 0x0F
        await self.regs.write(offset, (value << 32) | value, strb)

    async def rd(self, offset: int) -> int:
        pair = await self.regs.read(offset)
        return (pair >> (32 if offset & 4 else 0)) & 0xFFFFFFFF

    async def rd64(self, offset: int) -> int:
        return await self.regs.read(offset)

    async def tx_counters(self) -> tuple[int, int, int, int]:
        return (
            await self.rd64(_counter_offset(CNT_TX_FRAMES)),
            await self.rd64(_counter_offset(CNT_TX_BYTES)),
            await self.rd64(_counter_offset(CNT_TX_DESC_ERR)),
            await self.rd64(_counter_offset(CNT_TX_ABORTED)),
        )

    async def wait_status(self, mask: int, want: int, limit: int = 500) -> int:
        for _ in range(limit):
            st = await self.rd(STATUS)
            if (st & mask) == want:
                return st
            await self.cycles(1)
        raise AssertionError(
            f"STATUS {hex(await self.rd(STATUS))} != {hex(want)} (mask {hex(mask)})"
        )

    async def program_rings(self, promisc: bool = False) -> None:
        await self.wr(MAC_LO, int.from_bytes(STATION[:4], "little"))
        await self.wr(MAC_HI, int.from_bytes(STATION[4:], "little"))
        await self.wr(RX_BASE, RX_RING)
        await self.wr(RX_SIZE, RX_SIZE_LOG2)
        await self.wr(TX_BASE, TX_RING)
        await self.wr(TX_SIZE, TX_SIZE_LOG2)
        for slot in range(1 << RX_SIZE_LOG2):
            post_desc(self.mem, RX_RING, slot, RX_BUF + slot * 2048, 2048)
        self.rx_tail = (1 << RX_SIZE_LOG2) - 1
        await self.wr(RX_TAIL, self.rx_tail)
        ctrl = CTRL_RX_EN | CTRL_TX_EN | (CTRL_PROMISC if promisc else 0)
        await self.wr(CTRL, ctrl)

    async def send_tx(self, frame: bytes, flags: int = FIRST | LAST) -> int:
        slot = self.tx_tail
        buf = TX_BUF + slot * 2048
        self.mem.write_bytes(buf, frame)
        post_desc(self.mem, TX_RING, slot, buf, len(frame) | flags)
        self.tx_tail = (self.tx_tail + 1) & ((1 << TX_SIZE_LOG2) - 1)
        await self.wr(TX_TAIL, self.tx_tail)
        return slot

    async def wait_desc(self, ring: int, slot: int, limit: int = 3000) -> int:
        for _ in range(limit):
            st = desc_status(self.mem, ring, slot)
            if st & DONE:
                return st
            await self.cycles(2)
        raise AssertionError(f"descriptor {slot} on ring {hex(ring)} did not complete")


_PLAIN = STATION + OTHER + b"\x88\xb5" + bytes(range(1, 51))
_INVALID = 0x1000
_TX_TIMEOUT_PS = 32768 * CORE_PS


class _TxDescriptorBench(_EngineBench):
    """Publish short chains in one doorbell and track admission through stream drain."""

    def __init__(self, dut: Any) -> None:
        super().__init__(dut, seed=17)
        self.mac.loopback = self.mac.stall_tx = False
        self.posted: list[tuple[int, int]] = []
        self.pending: list[int] = []
        self.segmented: list[int] = []
        self.completions: list[tuple[int, int]] = []
        self.responses = self.notifications = self.segment_errors = self.desc_errors = 0
        self.stream_bytes = 0

    async def wr(self, offset: int, value: int) -> None:
        await with_timeout(super().wr(offset, value), 128 * CORE_PS, "ps")

    async def rd(self, offset: int) -> int:
        return await with_timeout(super().rd(offset), 128 * CORE_PS, "ps")

    async def rd64(self, offset: int) -> int:
        return await with_timeout(super().rd64(offset), 128 * CORE_PS, "ps")

    async def start(self) -> None:
        await with_timeout(super().start(), 8192 * CORE_PS, "ps")
        assert self.dma is not None
        self.dma.fixed_latency = 4
        await self.wr(ABI_CTRL, 0)
        await self.wr(TX_BASE, TX_RING)
        await self.wr(TX_SIZE, 3)
        await self.wr(TX_COALESCE, 0)
        await self.wr(IRQ_MASK, IRQ_TX)
        await self.wr(IRQ_STATUS, 0x1F)
        await self.wr(CTRL, CTRL_TX_EN)
        assert await self.rd(CTRL) == CTRL_TX_EN and await self.rd(TX_HEAD) == 0
        assert await self.rd(TX_COALESCE) == await self.rd(IRQ_STATUS) == 0
        assert int(self.dut.APERTURE_BASE.value) > _INVALID + 64
        self.tasks.append(cocotb.start_soon(self._observe()))

    def post(self, word0: int, word1: int) -> None:
        post_desc(self.mem, TX_RING, self.tx_tail, word0, word1)
        self.posted.append((word0, word1))
        self.tx_tail += 1

    def param(self, payload: int, mss: int, l4off2: int = 17) -> None:
        self.post((payload << 16) | mss, PARAM | (l4off2 << 19) | (5 << 26))

    def frame(self, data: bytes = _PLAIN, flags: int = FIRST | LAST) -> None:
        addr = TX_BUF + self.tx_tail * 0x4000
        self.mem.write_bytes(addr, data)
        self.post(addr, flags | len(data))

    async def _observe(self) -> None:
        dut = self.dut
        tx = dut.u_tx
        write_id = None
        first = True
        while True:
            await RisingEdge(dut.i_clk)
            assert int(dut.i_mac_ready.value) == 3 and int(dut.i_mac_tx_tready.value)
            if int(tx.admit.value):
                slot = len(self.pending)
                words = int(tx.df_word0.value), int(tx.df_word1.value)
                assert words == self.posted[slot], f"slot {slot} fetched {words}"
                assert not int(tx.in_frame_q.value), "already in a frame"
                self.pending.append(int(tx.param_pending_q.value))
                dut._log.info(
                    "Admit %d words=%#x,%#x param_pending_q=%d valid_data=%d",
                    slot,
                    *words,
                    self.pending[-1],
                    int(tx.desc_ok_q.value),
                )
            if int(tx.mg_out_valid.value) and int(tx.mg_out_ready.value):
                if first:
                    self.segmented.append(int(tx.fseg_en_q.value))
                first = bool(int(tx.mg_out_code.value) & 8)
            if int(dut.o_dma_axi_awvalid.value) and int(dut.i_dma_axi_awready.value):
                assert write_id is None
                write_id = int(dut.o_dma_axi_awid.value)
                dut._log.debug(
                    "AW id=%d addr=%#x", write_id, int(dut.o_dma_axi_awaddr.value)
                )
            if int(dut.o_dma_axi_wvalid.value) and int(dut.i_dma_axi_wready.value):
                dut._log.debug(
                    "W slot=%d status=%#x",
                    self.responses,
                    desc_status(self.mem, TX_RING, self.responses),
                )
            if int(dut.i_dma_axi_bvalid.value) and int(dut.o_dma_axi_bready.value):
                assert int(dut.i_dma_axi_bid.value) == write_id
                assert int(dut.i_dma_axi_bresp.value) == 0
                dut._log.debug("B id=%d OKAY", write_id)
                write_id = None
                self.responses += 1
            if int(dut.tx_complete.value):
                flags = int(dut.tx_complete_flags.value)
                length = int(dut.tx_complete_bytes.value)
                self.completions.append((flags, length))
                dut._log.info("TX completion flags=%#x bytes=%d", flags, length)
            self.notifications += (int(dut.u_irq.set_now.value) & IRQ_TX) != 0
            self.desc_errors += int(dut.desc_err.value)
            self.segment_errors += int(dut.tx_segment_err.value)
            if int(dut.o_mac_tx_tvalid.value):
                self.stream_bytes += int(dut.o_mac_tx_tkeep.value).bit_count()
                dut._log.debug(
                    "TX data=%016x keep=%02x last=%d csum=%04x",
                    int(dut.o_mac_tx_tdata.value),
                    int(dut.o_mac_tx_tkeep.value),
                    int(dut.o_mac_tx_tlast.value),
                    int(dut.o_mac_tx_csum.value),
                )

    async def publish(self, *statuses: int) -> int:
        """Wait for successful status responses and separately for both TX stages."""
        start = len(self.completions)
        assert start + len(statuses) == self.tx_tail < 8
        await self.wr(TX_TAIL, self.tx_tail)
        tx = self.dut.u_tx
        for _ in range(4096):
            await RisingEdge(self.dut.i_clk)
            if (
                len(self.completions) == self.tx_tail
                and int(tx.o_idle.value)
                and not int(tx.mg_busy.value)
                and not int(tx.seg_busy.value)
            ):
                break
        else:
            raise AssertionError(f"TX did not drain: {self.completions}")
        sent = self.stream_bytes
        await self.cycles(128)
        assert (
            sent
            == self.stream_bytes
            == sum(len(frame) for frame, _, _ in self.mac.tx_frames)
        )
        assert (
            len(self.pending) == self.responses == len(self.completions) == self.tx_tail
        )
        assert (
            await self.rd(TX_HEAD) == self.tx_tail
            and await self.rd(STATUS) & ST_TX_IDLE
        )
        actual = tuple(
            desc_status(self.mem, TX_RING, i) for i in range(start, self.tx_tail)
        )
        irq = await self.rd(IRQ_STATUS)
        self.dut._log.info(
            "HEAD=%d status=%s B_OK=%d IRQ_STATUS=%#x TX notifications=%d "
            "DESC_ERR pulses=%d segment errors=%d segmented=%s frames (length, csum)=%s",
            self.tx_tail,
            [hex(st) for st in actual],
            self.responses,
            irq,
            self.notifications,
            self.desc_errors,
            self.segment_errors,
            self.segmented,
            [(len(f), hex(c)) for f, c, _ in self.mac.tx_frames],
        )
        assert actual == statuses
        assert self.completions[start:] == [
            (st >> 17, ctrl & 0xFFFF)
            for st, (_, ctrl) in zip(statuses, self.posted[start:])
        ]
        assert all(not abort for _, _, abort in self.mac.tx_frames)
        assert self.dma is not None and _INVALID not in self.dma.seen_addrs
        assert self.notifications == 1 and irq & IRQ_TX and int(self.dut.o_irq.value)
        return irq

    async def acknowledge(self) -> None:
        await self.wr(IRQ_STATUS, IRQ_TX | IRQ_DESC_ERR)
        assert await self.rd(IRQ_STATUS) == 0 and not int(self.dut.o_irq.value)
        self.notifications = 0


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_rejected_first_without_param(dut: Any) -> None:
    """An out-of-aperture frame alone leaves the next plain frame intact."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    bench.post(_INVALID, FIRST | LAST | 64)
    bench.frame()
    assert await bench.publish(DONE | ERR, DONE) == IRQ_TX | IRQ_DESC_ERR
    assert bench.pending == [0, 0] and bench.segmented == [0]
    assert bench.desc_errors == 1 and bench.segment_errors == 0
    assert bench.mac.tx_frames == [(_PLAIN, 0, False)]
    bench.stop()


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_param_valid_first(dut: Any) -> None:
    """A valid 2054-byte FIRST consumes PARAM before the independent frame."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    pkt = Packet(random.Random(17), payload_len=2000, mss=1000)
    bench.param(2000, 1000)
    bench.frame(pkt.frame)
    bench.frame()
    assert await bench.publish(DONE, DONE, DONE) == IRQ_TX
    assert bench.pending == [0, 1, 0] and bench.segmented == [1, 0]
    assert bench.desc_errors == bench.segment_errors == 0
    assert await bench.tx_counters() == (3, len(pkt.frame) + len(_PLAIN), 0, 0)
    assert bench.mac.tx_frames == [
        (segment, pkt.csum_request(), False) for segment in pkt.segments()
    ] + [(_PLAIN, 0, False)]
    bench.stop()


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_param_rejected_first(dut: Any) -> None:
    """PARAM applies to the next FIRST even if its buffer is rejected."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    bench.param(2000, 1000)
    bench.post(_INVALID, FIRST | LAST | 64)
    bench.frame()
    assert await bench.publish(DONE, DONE | ERR, DONE) == IRQ_TX | IRQ_DESC_ERR
    assert bench.pending == [0, 1, 0] and bench.segmented == [0]
    assert bench.desc_errors == 1 and bench.segment_errors == 0
    assert bench.mac.tx_frames == [(_PLAIN, 0, False)]
    bench.stop()


async def _plain_control(bench: _TxDescriptorBench) -> None:
    """Acknowledge the last interval and check a fresh, clean completion."""
    await bench.acknowledge()
    previous = bench.mac.tx_frames.copy()
    errors = bench.desc_errors
    bench.frame()
    assert await bench.publish(DONE) == IRQ_TX
    assert bench.desc_errors == errors and bench.segmented[-1] == 0
    assert bench.mac.tx_frames == previous + [(_PLAIN, 0, False)]


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_ipv4_segment_control(dut: Any) -> None:
    """Matching IPv4 metadata produces 32, 32 and 2 payload bytes."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    pkt = Packet(random.Random(17), payload_len=66, mss=32)
    bench.param(66, 32)
    bench.frame(pkt.frame)
    assert await bench.publish(DONE, DONE) == IRQ_TX
    assert bench.pending == [0, 1] and bench.segmented == [1]
    assert bench.desc_errors == bench.segment_errors == 0
    assert bench.mac.tx_frames == [
        (segment, pkt.csum_request(), False) for segment in pkt.segments()
    ]
    bench.stop()


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_inconsistent_ipv4_header(dut: Any) -> None:
    """An impossible IPv4 length must drop the frame even when totals agree."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    pkt = Packet(random.Random(17), payload_len=66, mss=32)
    assert pkt.frame[12:15] == b"\x08\x00\x45" and pkt.l4 == 34 and pkt.tcp_hl == 20
    assert len(pkt.frame) == 36 + 20 + 64 == 120
    bench.param(64, 32, l4off2=18)
    bench.frame(pkt.frame)
    assert await bench.publish(DONE, DONE) == IRQ_TX | IRQ_DESC_ERR
    assert bench.pending == [0, 1] and bench.segmented == [1]
    assert not bench.mac.tx_frames
    assert bench.desc_errors == bench.segment_errors == 1
    await _plain_control(bench)
    bench.stop()


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_descriptor_error_counters(dut: Any) -> None:
    """Count a completed 64-byte LAST without FIRST, then a clean frame."""
    bench = _TxDescriptorBench(dut)
    await bench.start()

    assert await bench.tx_counters() == (0, 0, 0, 0)
    bench.frame(flags=LAST)
    assert await bench.publish(DONE | ERR) == IRQ_TX | IRQ_DESC_ERR
    assert not bench.mac.tx_frames and bench.pending == [0] and not bench.segmented
    assert bench.desc_errors == 1 and bench.segment_errors == 0
    bad = await bench.tx_counters()
    await _plain_control(bench)
    good = await bench.tx_counters()
    dut._log.info(
        "TX (frames, bytes, errors, aborts) after ERR=%s after clean=%s", bad, good
    )
    bench.stop()
    assert bad == (1, 64, 1, 0)
    assert good == (2, 128, 1, 0)


@cocotb.test()
async def axis_loopback_all_keep_lanes(dut: Any) -> None:
    """Loop back frames of every TKEEP termination length over core-clock AXIS."""
    bench = _EngineBench(dut, seed=101)
    await bench.start()
    assert await bench.rd(ID) == 0x4E494301
    assert bench.mac.restarts == 1
    await bench.program_rings()

    lengths = [60, 61, 62, 63, 64, 65, 66, 67, 68, 255, 1514]
    total_bytes = 0
    for rx_slot, length in enumerate(lengths):
        frame = STATION + bytes((rx_slot * 31 + i) & 0xFF for i in range(length - 6))
        tx_slot = await bench.send_tx(frame)
        tx_st = await bench.wait_desc(TX_RING, tx_slot)
        assert tx_st == DONE, hex(tx_st)
        rx_st = await bench.wait_desc(RX_RING, rx_slot)
        assert rx_st == (DONE | length), hex(rx_st)
        got = bench.mem.read_bytes(RX_BUF + rx_slot * 2048, length)
        assert got == frame, (length, got[:16], frame[:16])
        total_bytes += length

    # Status writes apply on request acceptance. Completion counters wait for B.
    await bench.cycles(30)
    assert await bench.rd64(_counter_offset(CNT_TX_FRAMES)) == len(lengths)
    assert await bench.rd64(_counter_offset(CNT_RX_FRAMES)) == len(lengths)
    assert await bench.rd64(_counter_offset(CNT_TX_BYTES)) == total_bytes
    assert await bench.rd64(_counter_offset(CNT_RX_BYTES)) == total_bytes
    assert await bench.rd(TX_HEAD) == len(lengths)
    assert await bench.rd(RX_HEAD) == len(lengths)
    assert len(bench.mac.tx_frames) == len(lengths)
    bench.stop()


@cocotb.test()
@cocotb.parametrize(limit_cycles=[3, 35])
async def test_rx_ready_loss_counts_only_the_aborted_frame(
    dut: Any, limit_cycles: int
) -> None:
    """Losing RX readiness reports one abort and preserves the next descriptor."""
    bench = _EngineBench(dut, seed=204)
    await bench.start()
    await bench.program_rings()
    await bench.wr(IRQ_STATUS, 0x1F)
    await bench.wr(IRQ_MASK, IRQ_DESC_ERR)
    bench.mac.rx_queue.append(_PLAIN)
    for _ in range(256):
        await RisingEdge(dut.i_clk)
        if int(dut.i_mac_rx_tvalid.value) and int(dut.o_mac_rx_tready.value):
            break
    else:
        raise AssertionError("no RX beat accepted")
    writes = len(bench.mac.limit_writes)
    bench.mac.limit_cycles = limit_cycles
    bench.mac.ready_bits = 1  # TX ready, RX reset after eight bytes
    assert await bench.wait_desc(RX_RING, 0) == DONE | ERR | ABORT | 8
    await bench.wait_status(ST_RX_IDLE, ST_RX_IDLE)
    assert await bench.rd64(_counter_offset(CNT_RX_ABORTED)) == 1
    assert await bench.rd64(_counter_offset(CNT_RX_DESC_ERR)) == 0
    assert await bench.rd64(_counter_offset(CNT_RX_FRAMES)) == 0
    assert await bench.rd64(_counter_offset(CNT_RX_BYTES)) == 0
    assert await bench.rd(IRQ_STATUS) == IRQ_RX | IRQ_RX_DROP | IRQ_LINK | IRQ_DESC_ERR
    assert int(dut.o_irq.value)
    await bench.wr(IRQ_STATUS, 0x1F)
    assert await bench.rd(CTRL) & (CTRL_TX_EN | CTRL_RX_EN) == CTRL_TX_EN
    bench.mac.ready_bits = 3
    await bench.wait_status(ST_RX_READY, ST_RX_READY)
    # A pending replay can launch on the first quiet edge after busy
    # falls. Require a write and two consecutive quiet edges before RX_EN.
    quiet = 0
    for _ in range(256):
        await RisingEdge(dut.i_clk)
        if dut.i_mac_rx_fifo_limit_busy.value or dut.o_mac_rx_fifo_limit_wr.value:
            quiet = 0
        else:
            quiet += 1
            if quiet >= 2 and len(bench.mac.limit_writes) > writes:
                break
    else:
        raise AssertionError("RX configuration replay did not finish")
    await bench.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    assert await bench.rd(CTRL) & CTRL_RX_EN
    frame = STATION + bytes(range(80))
    bench.mac.rx_queue.append(frame)
    assert await bench.wait_desc(RX_RING, 1) == DONE | len(frame)
    await bench.wait_status(ST_RX_IDLE, ST_RX_IDLE)
    assert bench.mem.read_bytes(RX_BUF + 2048, len(frame)) == frame
    assert await bench.rd(RX_HEAD) == 2
    assert await bench.rd64(_counter_offset(CNT_RX_ABORTED)) == 1
    assert await bench.rd64(_counter_offset(CNT_RX_FRAMES)) == 1
    assert await bench.rd64(_counter_offset(CNT_RX_BYTES)) == len(frame)
    assert await bench.rd(IRQ_STATUS) == IRQ_RX | IRQ_LINK
    assert not int(dut.o_irq.value)
    bench.stop()


@cocotb.test()
async def test_carrier_requires_both_clocks_and_ready(dut: Any) -> None:
    """A MAC can retain lock and TX link status through a clock loss or restart."""
    bench = _EngineBench(dut, seed=203)
    await bench.start()
    await bench.wr(IRQ_MASK, IRQ_LINK)
    await bench.wr(IRQ_STATUS, IRQ_LINK)
    live = bench.mac.link_bits
    assert await bench.rd(LINK) == live | LINK_CARRIER
    for direction in range(2):
        # Vary the two indications independently on the external MAC boundary.
        for ready, link in (
            (3, live ^ (1 << (6 + direction))),
            (3 ^ (1 << direction), live),
        ):
            bench.mac.ready_bits = ready
            bench.mac.link_bits = link
            await bench.cycles(6)
            assert await bench.rd(LINK) == link
            assert await bench.rd(IRQ_STATUS) == IRQ_LINK
            await bench.wr(IRQ_STATUS, IRQ_LINK)
            bench.mac.ready_bits = 3
            bench.mac.link_bits = live
            await bench.cycles(6)
            assert await bench.rd(LINK) == live | LINK_CARRIER
            assert await bench.rd(IRQ_STATUS) == IRQ_LINK
            await bench.wr(IRQ_STATUS, IRQ_LINK)
    bench.stop()


@cocotb.test()
async def sideband_controls_counters_and_reset(dut: Any) -> None:
    """Verify MAC sideband wiring, CLK_SHARED masking, MAC totals and RESET."""
    bench = _EngineBench(dut, seed=202)
    await bench.start()

    # RAW_LOOPBACK capability masks PHY_STATUS.CLK_SHARED (bit 0).
    await bench.cycles(6)
    assert (await bench.rd(PHY_STATUS) & 1) == 1
    bench.mac.raw_loopback_en = 0
    await bench.cycles(4)
    assert (await bench.rd(PHY_STATUS) & 1) == 0
    bench.mac.raw_loopback_en = 1

    # Station MAC, loopback bit, RX FIFO limit, and pause registers cross sideband.
    await bench.wr(MAC_LO, int.from_bytes(STATION[:4], "little"))
    await bench.wr(MAC_HI, int.from_bytes(STATION[4:], "little"))
    await bench.wr(PHY_CTRL, 0x0F)
    await bench.wr(PAUSE_HIGH_WATER, 100)
    depth = await bench.rd(RX_FIFO_DEPTH_REG)
    await bench.wr(PAUSE_LOW_WATER, depth + 1)
    assert await bench.rd(PAUSE_LOW_WATER) == depth
    assert int(dut.o_mac_pause_low_water.value) == depth
    await bench.wr(PAUSE_LOW_WATER, 20)
    await bench.wr(PAUSE_INTERVAL, 0x1234)
    await bench.wr(PAUSE_CTRL, 3)
    await bench.wr(RX_FIFO_LIMIT, 128)
    await bench.cycles(10)
    assert int(dut.o_mac_station_addr.value) == int.from_bytes(STATION, "little")
    assert int(dut.o_mac_loopback.value) == 1
    assert int(dut.o_phy_ctrl.value) == 0x7
    assert int(dut.o_mac_pause_ctrl.value) == 3
    assert int(dut.o_mac_pause_high_water.value) == 100
    assert int(dut.o_mac_pause_low_water.value) == 20
    assert int(dut.o_mac_pause_interval.value) == 0x1234
    assert 128 in bench.mac.limit_writes

    # Link status vector and link-change interrupt (CARRIER 1 -> 0).
    assert (await bench.rd(LINK) & LINK_CARRIER) != 0
    await bench.wr(IRQ_MASK, IRQ_LINK)
    await bench.wr(IRQ_STATUS, IRQ_LINK)
    bench.mac.link_bits = 0x55
    await bench.cycles(4)
    assert (await bench.rd(LINK) & 0xFF) == 0x55
    assert (await bench.rd(LINK) & LINK_CARRIER) == 0
    assert (await bench.rd(IRQ_STATUS) & IRQ_LINK) != 0
    assert int(dut.o_irq.value) == 1
    await bench.wr(IRQ_STATUS, IRQ_LINK)
    assert int(dut.o_irq.value) == 0

    # All 21 MAC totals map to CSR counters 10..30.
    bench.mac.totals = [0x1000_0000_0000 + i * 7 + 1 for i in range(21)]
    await bench.cycles(4)
    for i in range(21):
        assert await bench.rd64(_counter_offset(10 + i)) == bench.mac.totals[i], i

    # CTRL.RESET pulses o_mac_restart once after DMA drains and leaves engines idle.
    before_restarts = bench.mac.restarts
    await bench.wr(CTRL, CTRL_RESET)
    await bench.wait_status(ST_RESET_BUSY, 0)
    assert bench.mac.restarts == before_restarts + 1
    st = await bench.rd(STATUS)
    assert (st & (ST_RX_IDLE | ST_TX_IDLE)) == (ST_RX_IDLE | ST_TX_IDLE)

    # RX checksum mode and aborted TX frame (o_mac_tx_tuser = 1).
    await bench.wr(ABI_CTRL, ABI_RX_CSUM)
    await bench.program_rings(promisc=True)
    bench.mac.loopback = False
    # Post a 2-descriptor frame where the second descriptor has an out-of-aperture address.
    good_seg = STATION + bytes(range(60))
    self_buf = TX_BUF
    bench.mem.write_bytes(self_buf, good_seg)
    post_desc(bench.mem, TX_RING, 0, self_buf, len(good_seg) | FIRST)
    post_desc(bench.mem, TX_RING, 1, 0x0000_1000, 64 | LAST)
    bench.tx_tail = 2
    await bench.wr(TX_TAIL, bench.tx_tail)
    st0 = await bench.wait_desc(TX_RING, 0)
    st1 = await bench.wait_desc(TX_RING, 1)
    assert (st0 & DONE) and (st1 & (DONE | ERR | ABORT)) == (DONE | ERR | ABORT)
    await bench.cycles(20)
    assert any(abort for _, _, abort in bench.mac.tx_frames), (
        "aborted TX frame did not assert o_mac_tx_tuser"
    )
    assert await bench.tx_counters() == (2, len(good_seg) + 64, 0, 1)
    bench.stop()


class _RingBench(_EngineBench):
    """Exercise one four-entry ring with no loopback, coalescing or random MAC stalls."""

    def __init__(self, dut: Any, tx: bool) -> None:
        super().__init__(dut, seed=303)
        self.tx = tx
        self.engine = dut.u_tx if tx else dut.u_rx
        self.ring = TX_RING if tx else RX_RING
        self.head = TX_HEAD if tx else RX_HEAD
        self.tail = TX_TAIL if tx else RX_TAIL
        self.enable = CTRL_TX_EN if tx else CTRL_RX_EN | CTRL_PROMISC
        self.irq = IRQ_TX if tx else IRQ_RX
        self.idle = ST_TX_IDLE if tx else ST_RX_IDLE
        self.pulses: list[tuple[int, int]] = []
        self.failed_kinds: list[int] = []

    async def start(self) -> None:
        await super().start()
        self.mac.loopback = self.mac.stall_tx = False
        await self.wr(TX_BASE if self.tx else RX_BASE, self.ring)
        await self.wr(TX_SIZE if self.tx else RX_SIZE, 2)
        await self.wr(TX_COALESCE if self.tx else RX_COALESCE, 0)
        await self.wr(CTRL, self.enable)
        await self.wr(IRQ_STATUS, 0x1F)
        await self.wr(IRQ_MASK, self.irq | IRQ_DESC_ERR)
        assert await self.rd(CTRL) == self.enable
        self.dma.single_shot = True

    def post(self, slot: int, length: int) -> int:
        """Prepare a frame and its descriptor before ringing the doorbell."""
        buf = (TX_BUF if self.tx else RX_BUF) + slot * 64
        frame = STATION + bytes([slot]) * (length - len(STATION))
        if self.tx:
            self.mem.write_bytes(buf, frame)
        else:
            self.mac.rx_queue.append(frame)
        post_desc(
            self.mem, self.ring, slot, buf, length | (FIRST | LAST if self.tx else 0)
        )
        return buf

    async def doorbell(self, tail: int, first_line: int, resp: int = 0) -> None:
        """Trace the posted work and wait for its first descriptor response."""
        self.dma.trace = []
        self.tasks.append(cocotb.start_soon(self._monitor()))
        await self.wr(self.tail, tail)
        for _ in range(256):
            if self.dma.trace:
                break
            await RisingEdge(self.dut.i_clk)
        assert self.dma.trace, "no descriptor response"
        fetch = self.dma.trace[0]
        assert (fetch.channel, fetch.addr, fetch.resp) == ("r", first_line, resp)

    async def _monitor(self) -> None:
        eng = self.engine
        while True:
            await RisingEdge(self.dut.i_clk)
            assert not int(eng.i_stop.value)
            if int(eng.i_resp_valid.value):
                kind = int(eng.i_resp_kind.value)
                error = int(eng.i_resp_error.value)
                self.dut._log.info("DMA kind=%d error=%d", kind, error)
                if kind == KIND_STATUS:
                    self.dut._log.info(
                        "saved flags=%d", int(eng.o_complete_flags.value)
                    )
                if error:
                    self.failed_kinds.append(kind)
            if int(eng.o_complete.value):
                pulse = (
                    int(eng.o_complete_bytes.value),
                    int(eng.o_complete_flags.value),
                )
                self.pulses.append(pulse)
                self.dut._log.info("completion bytes=%d flags=%d", *pulse)

    async def reports(self) -> tuple[int, int, int]:
        irq = await self.rd(IRQ_STATUS)
        errors = await self.rd64(
            _counter_offset(CNT_TX_DESC_ERR if self.tx else CNT_RX_DESC_ERR)
        )
        frames = await self.rd64(
            _counter_offset(CNT_TX_FRAMES if self.tx else CNT_RX_FRAMES)
        )
        self.dut._log.info(
            "IRQ_STATUS=%02x IRQ=%d desc_err_count=%d frames=%d pulses=%s",
            irq,
            int(self.dut.o_irq.value),
            errors,
            frames,
            self.pulses,
        )
        assert int(self.dut.o_irq.value) == bool(irq & (self.irq | IRQ_DESC_ERR))
        return irq, errors, frames


async def _descriptor_read(dut: Any, tx: bool, fail: bool) -> None:
    bench = _RingBench(dut, tx)
    await bench.start()
    bench.post(0, 64)
    if fail:
        bench.dma.error_ranges.append((bench.ring, bench.ring + LINE))
    await bench.doorbell(1, bench.ring, SLVERR if fail else 0)
    await bench.cycles(256)
    assert bench.failed_kinds == ([KIND_DESC] if fail else [])
    head, tail = await bench.rd(bench.head), await bench.rd(bench.tail)
    status = desc_status(bench.mem, bench.ring, 0)
    csr = await bench.rd(STATUS)
    reports = await bench.reports()
    cursor = int(bench.engine.u_desc.cursor_q.value)
    dut._log.info(
        "HEAD=%d TAIL=%d cursor=%d status=%08x STATUS=%02x requests=%d",
        head,
        tail,
        cursor,
        status,
        csr,
        bench.dma.requests,
    )
    assert await bench.rd(CTRL) == bench.enable and tail == 1
    assert csr & bench.idle and not (csr & ST_RESET_BUSY)
    clean = DONE if tx else DONE | 64
    assert head == cursor == tail and status == clean
    assert reports == (bench.irq | (IRQ_DESC_ERR if fail else 0), int(fail), 1)
    assert bench.pulses == [(64, 0)]
    assert bench.dma.trace is not None
    assert [
        e.resp for e in bench.dma.trace if e.channel == "r" and e.addr == bench.ring
    ] == ([SLVERR, 0] if fail else [0])
    if tx:
        assert bench.mac.tx_frames == [(bench.mem.read_bytes(TX_BUF, 64), 0, False)]
    else:
        assert bench.mem.read_bytes(RX_BUF, 64) == STATION + bytes(64 - len(STATION))
    bench.stop()


@cocotb.test()
@cocotb.parametrize(tx=[False, True])
async def test_posted_descriptor_completes(dut: Any, tx: bool) -> None:
    """One posted descriptor advances HEAD and raises the direction's IRQ."""
    await _descriptor_read(dut, tx, fail=False)


@cocotb.test()
@cocotb.parametrize(tx=[False, True])
async def test_descriptor_read_error_retries_posted_slot(dut: Any, tx: bool) -> None:
    """Report the SLVERR and complete once without a second doorbell or enable."""
    await _descriptor_read(dut, tx, fail=True)


async def _status_at_wrap(
    dut: Any, tx: bool, resp: int, bad_data: bool = False
) -> None:
    bench = _RingBench(dut, tx)
    await bench.start()
    # Reach the last slot through ordinary completions, then reclaim slot 0.
    for slot in range(3):
        bench.post(slot, 64)
    await bench.wr(bench.tail, 3)
    await bench.wait_desc(bench.ring, 2)
    await bench.wait_status(bench.idle, bench.idle)
    assert await bench.rd(bench.head) == 3
    await bench.wr(IRQ_STATUS, 0x1F)
    assert await bench.reports() == (0, 0, 3)

    buf = bench.post(3, 64)
    bench.post(0, 60)
    last_line = bench.ring + LINE
    await bench.doorbell(1, last_line)
    # Slot 3's fetch already succeeded. Only its status uses this line again.
    if bad_data:
        bench.dma.error_ranges.append((buf + LINE, buf + 2 * LINE))
    if resp:
        bench.dma.error_resp = resp
        bench.dma.error_ranges.append((last_line, last_line + LINE))
        if bad_data:
            # The data error must already be visible with the first B held.
            bench.dma.hold_b = True
            await bench.cycles(100)
            assert bench.failed_kinds == [KIND_DATA] and not bench.pulses
            assert await bench.reports() == (IRQ_DESC_ERR, 1, 3)
            await bench.wr(IRQ_STATUS, IRQ_DESC_ERR)
            bench.dma.hold_b = False
        for _ in range(256):
            await RisingEdge(dut.i_clk)
            if KIND_STATUS in bench.failed_kinds:
                break
        else:
            raise AssertionError("the failed status response never arrived")
        # Hold the retry response while the next slot is admitted. The
        # failed B alone must set DESC_ERR, without a completion or RX_DROP.
        bench.dma.hold_b = True
        await bench.cycles(100)
        assert await bench.rd(bench.head) == 1
        assert not (await bench.rd(STATUS) & bench.idle)
        assert desc_status(bench.mem, bench.ring, 0) == 0 and not bench.pulses
        assert await bench.reports() == (IRQ_DESC_ERR, 1 + int(bad_data), 3)
        bench.dma.hold_b = False
    await bench.wait_desc(bench.ring, 0)
    await bench.wait_status(bench.idle, bench.idle)
    await bench.cycles(32)
    assert await bench.rd(bench.head) == 1
    assert await bench.rd(CTRL) == bench.enable
    reports = await bench.reports()
    if tx:
        # Count acknowledged descriptors and their full lengths, even on ERR.
        assert await bench.tx_counters() == (
            5,
            4 * 64 + 60,
            int(bool(resp)) + int(bad_data),
            0,
        )
    words = [desc_status(bench.mem, bench.ring, i) for i in (3, 0)]
    dut._log.info("HEAD=1 status[3,0]=%08x,%08x", *words)
    bench.stop()

    first = (DONE if tx else DONE | 64) | (ERR if bad_data else 0)
    second = DONE if tx else DONE | 60
    assert bench.dma.trace is not None
    writes = [
        e
        for e in bench.dma.trace
        if e.channel == "b" and e.addr in (last_line, bench.ring)
    ]
    expected = [(last_line, 0x0F000000, 0), (bench.ring, 0x00000F00, 0)]
    if resp:
        expected.insert(0, (last_line, 0x0F000000, resp))
        assert writes[0].data == writes[1].data
    assert [(e.addr, e.strb, e.resp) for e in writes] == expected
    assert (writes[0].data >> (24 * 8)) & 0xFFFFFFFF == first
    assert (writes[-1].data >> (8 * 8)) & 0xFFFFFFFF == second
    assert [
        (e.addr, e.resp) for e in bench.dma.trace if e.channel == "r" and e.resp
    ] == ([(buf + LINE, SLVERR)] if bad_data else [])
    assert bench.failed_kinds == ([KIND_DATA] if bad_data else []) + (
        [KIND_STATUS] if resp else []
    )
    assert words == [first, second]
    assert bench.pulses == [(64, (first >> 17) & 7), (60, 0)]
    assert reports == (
        bench.irq | (IRQ_DESC_ERR if resp or bad_data else 0),
        int(bool(resp)) + int(bad_data),
        5,
    )


@cocotb.test()
@cocotb.parametrize(tx=[False, True])
async def test_status_writes_complete_in_order_at_wrap(dut: Any, tx: bool) -> None:
    """Both slots complete and report success across ring wrap."""
    await _status_at_wrap(dut, tx, 0)


@cocotb.test()
@cocotb.parametrize(tx=[False, True], resp=[SLVERR, DECERR])
async def test_status_write_error_retries_in_order(
    dut: Any, tx: bool, resp: int
) -> None:
    """A failed status B must not leave an unreported gap before the next DONE."""
    await _status_at_wrap(dut, tx, resp)


@cocotb.test()
async def test_tx_status_reports_payload_error(dut: Any) -> None:
    """A successful status write publishes the earlier TX read error."""
    await _status_at_wrap(dut, True, 0, bad_data=True)


@cocotb.test()
async def test_tx_status_retry_preserves_payload_error(dut: Any) -> None:
    """Retry the original DONE|ERR and count both the read and write failures."""
    await _status_at_wrap(dut, True, SLVERR, bad_data=True)


@cocotb.test()
async def test_reset_stops_persistent_status_retries(dut: Any) -> None:
    """Disable allows a pending write to retry. RESET drains it without replaying TX."""
    bench = _RingBench(dut, tx=True)
    await bench.start()
    bench.post(0, 64)
    await bench.wr(TX_TAIL, 1)
    for _ in range(256):
        await RisingEdge(dut.i_clk)
        if TX_RING in bench.dma.seen_addrs:
            break
    else:
        raise AssertionError("no descriptor read")
    bench.dma.single_shot = False
    bench.dma.error_ranges.append((TX_RING, TX_RING + LINE))
    await bench.cycles(128)
    attempts = bench.dma.writes
    assert attempts >= 2 and await bench.rd(TX_HEAD) == 1
    await bench.wr(CTRL, 0)
    await bench.cycles(128)
    assert bench.dma.writes > attempts
    assert not (await bench.rd(STATUS) & ST_TX_IDLE)
    irq, errors, frames = await bench.reports()
    assert irq == IRQ_DESC_ERR and errors >= attempts and frames == 0
    assert desc_status(bench.mem, TX_RING, 0) == 0
    assert bench.mac.tx_frames == [(bench.mem.read_bytes(TX_BUF, 64), 0, False)]

    await bench.wr(CTRL, CTRL_RESET)
    await bench.wait_status(ST_RESET_BUSY | ST_TX_IDLE, ST_TX_IDLE)
    attempts = bench.dma.writes
    await bench.cycles(64)
    assert bench.dma.writes == attempts and await bench.rd(TX_HEAD) == 0
    assert await bench.rd64(_counter_offset(CNT_TX_DESC_ERR)) == 0
    assert not (await bench.rd(IRQ_STATUS) & (IRQ_TX | IRQ_DESC_ERR))
    bench.stop()


@cocotb.test()
async def test_tx_read_error_closes_stalled_prefix(dut: Any) -> None:
    """A failed continuation preserves a stalled offer and aborts only its frame."""
    bench = _RingBench(dut, tx=True)
    await bench.start()
    bench.mac.hold_tx = True
    prefix = bytes(range(8))
    bench.mem.write_bytes(TX_BUF, prefix)
    post_desc(bench.mem, TX_RING, 0, TX_BUF, FIRST | len(prefix))
    post_desc(bench.mem, TX_RING, 1, TX_BUF + LINE, LAST | LINE)
    successor = bench.post(2, 60)
    await bench.doorbell(1, TX_RING)
    assert await bench.wait_desc(TX_RING, 0) == DONE
    bench.dma.error_ranges.append((TX_BUF + LINE, TX_BUF + 2 * LINE))
    bench.dma.error_rdata = (1 << (8 * LINE)) - 1
    await bench.wr(TX_TAIL, 3)
    assert await bench.wait_desc(TX_RING, 1) == DONE | ERR
    for _ in range(16):
        await RisingEdge(dut.i_clk)
        assert int(dut.o_mac_tx_tvalid.value) and not int(dut.o_mac_tx_tlast.value)
        assert int(dut.o_mac_tx_tdata.value) == int.from_bytes(prefix, "little")
    bench.mac.hold_tx = False
    assert await bench.wait_desc(TX_RING, 2) == DONE
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    assert bench.failed_kinds == [KIND_DATA]
    assert bench.mac.tx_frames == [
        (prefix + b"\0", 0, True),
        (bench.mem.read_bytes(successor, 60), 0, False),
    ]
    assert await bench.reports() == (IRQ_TX | IRQ_DESC_ERR, 1, 3)
    assert await bench.tx_counters() == (3, len(prefix) + LINE + 60, 1, 0)
    bench.stop()


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
@cocotb.parametrize(prefix_len=[5, 13], restart=[False, True])
async def test_tx_disable_with_open_frame(
    dut: Any, prefix_len: int, restart: bool
) -> None:
    """Rebasing discards a partial beat and closes only a prefix seen by the MAC."""
    bench = _RingBench(dut, tx=True)
    await bench.start()
    prefix = bytes(range(prefix_len))
    await bench.send_tx(prefix, FIRST)
    assert await bench.wait_desc(TX_RING, 0) == DONE
    await bench.wr(CTRL, 0)
    # An incomplete chain must allow a BASE write even if LAST is never posted.
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    assert await bench.rd(TX_HEAD) == 1
    if restart:
        ring = TX_RING + 0x8000
        bench.dma.allocating_ranges.append((ring, ring + 64))
        bench.mac.hold_tx = True
        await bench.wr(TX_BASE, ring)
        assert await bench.rd(TX_HEAD) == await bench.rd(TX_TAIL) == 0
        if prefix_len >= 8:
            assert int(dut.o_mac_tx_tvalid.value) and int(dut.o_mac_tx_tuser.value)
            assert not (await bench.rd(STATUS) & ST_TX_IDLE)
        bench.mac.hold_tx = False
        bench.mem.write_bytes(TX_BUF, _PLAIN)
        post_desc(bench.mem, ring, 0, TX_BUF, FIRST | LAST | len(_PLAIN))
        await bench.wr(TX_TAIL, 1)
        await bench.wr(CTRL, CTRL_TX_EN)
        assert await bench.wait_desc(ring, 0) == DONE
        expected = [(prefix[:8] + b"\0", 0, True)] if prefix_len >= 8 else []
        expected.append((_PLAIN, 0, False))
    else:
        await bench.wr(CTRL, CTRL_TX_EN)
        await bench.send_tx(_PLAIN, LAST)
        assert await bench.wait_desc(TX_RING, 1) == DONE
        expected = [(prefix + _PLAIN, 0, False)]
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    assert bench.mac.tx_frames == expected
    assert await bench.tx_counters() == (2, prefix_len + len(_PLAIN), 0, 0)
    bench.stop()


def _mac_tx_offer(dut: Any) -> tuple[int, int, int, int, int, int]:
    return (
        int(dut.o_mac_tx_tvalid.value),
        int(dut.o_mac_tx_tdata.value),
        int(dut.o_mac_tx_tkeep.value),
        int(dut.o_mac_tx_tlast.value),
        int(dut.o_mac_tx_tuser.value),
        int(dut.o_mac_tx_csum.value),
    )


@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
@cocotb.parametrize(lose_ready=[False, True])
async def test_tx_restart_with_open_segmented_frame(dut: Any, lose_ready: bool) -> None:
    """Rebase a partial TCP segmentation chain and accept or cancel its held abort."""
    bench = _RingBench(dut, tx=True)
    await bench.start()
    pkt = Packet(random.Random(17), payload_len=66, mss=32)
    segment = pkt.segments()[0]
    # FIRST supplies the header and a few payload bytes, with no LAST posted.
    prefix = pkt.frame[: pkt.hdr_len + 3]
    bench.mac.hold_tx = True
    post_desc(
        bench.mem,
        TX_RING,
        0,
        (len(pkt.payload) << 16) | pkt.mss,
        PARAM | ((pkt.l4 // 2) << 19) | ((pkt.tcp_hl // 4) << 26),
    )
    bench.mem.write_bytes(TX_BUF, prefix)
    post_desc(bench.mem, TX_RING, 1, TX_BUF, FIRST | len(prefix))
    await bench.wr(TX_TAIL, 2)
    assert await bench.wait_desc(TX_RING, 0) == DONE
    assert await bench.wait_desc(TX_RING, 1) == DONE
    await bench.wr(CTRL, 0)

    if not int(dut.o_mac_tx_tvalid.value):
        await with_timeout(RisingEdge(dut.o_mac_tx_tvalid), 128 * CORE_PS, "ps")
    await RisingEdge(dut.i_clk)
    first_offer = (
        1,
        int.from_bytes(segment[:8], "little"),
        0xFF,
        0,
        0,
        pkt.csum_request(),
    )
    assert _mac_tx_offer(dut) == first_offer
    assert not int(dut.i_mac_tx_tready.value)
    assert not (await bench.rd(STATUS) & ST_TX_IDLE)
    ring = TX_RING + 0x8000
    await bench.wr(TX_BASE, ring)
    assert await bench.rd(TX_BASE) == TX_RING
    assert await bench.rd(TX_HEAD) == await bench.rd(TX_TAIL) == 2
    assert _mac_tx_offer(dut) == first_offer

    # With the header beats accepted, the open chain can be idle between descriptors.
    bench.mac.hold_tx = False
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    assert not bench.mac.tx_frames
    bench.mac.hold_tx = True
    bench.dma.allocating_ranges.append((ring, ring + 2 * LINE))
    await bench.wr(TX_BASE, ring)
    assert await bench.rd(TX_BASE) == ring
    assert await bench.rd(TX_HEAD) == await bench.rd(TX_TAIL) == 0
    abort_offer = (1, 0, 1, 1, 1, 0)
    assert _mac_tx_offer(dut) == abort_offer
    assert not (await bench.rd(STATUS) & ST_TX_IDLE)

    new_buf = TX_BUF + 0x1000
    bench.mem.write_bytes(new_buf, _PLAIN)
    post_desc(bench.mem, ring, 0, new_buf, FIRST | LAST | len(_PLAIN))
    await bench.wr(CTRL, CTRL_TX_EN)
    await bench.doorbell(1, ring)
    for _ in range(8):
        await RisingEdge(dut.i_clk)
        assert _mac_tx_offer(dut) == abort_offer
        assert not int(dut.i_mac_tx_tready.value)
    assert await bench.rd(TX_HEAD) == 0

    expected = []
    if lose_ready:
        # Lose domain READY with AXI4-Stream TREADY still deasserted.
        bench.mac.ready_bits &= ~1
        await bench.wait_status(ST_TX_READY | ST_TX_IDLE, ST_TX_IDLE)
        assert not int(dut.o_mac_tx_tvalid.value)
        assert not bench.mac.tx_frames and await bench.rd(CTRL) == 0
        assert await bench.rd(TX_HEAD) == 0 and await bench.rd(TX_TAIL) == 1
        bench.mac.ready_bits |= 1
        await bench.wait_status(ST_TX_READY, ST_TX_READY)
        assert not int(dut.o_mac_tx_tvalid.value), "cancelled abort was offered again"
        await bench.wr(CTRL, CTRL_TX_EN)
    else:
        # The accepted beats include the rewritten header and two payload bytes.
        sent = segment[: len(prefix) // 8 * 8]
        expected.append((sent + b"\0", pkt.csum_request(), True))
    bench.mac.hold_tx = False
    assert await bench.wait_desc(ring, 0) == DONE
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    assert await bench.rd(TX_HEAD) == await bench.rd(TX_TAIL) == 1
    assert bench.mac.tx_frames == expected + [(_PLAIN, 0, False)]
    assert [desc_status(bench.mem, TX_RING, slot) for slot in (0, 1)] == [DONE, DONE]
    assert await bench.tx_counters() == (3, len(prefix) + len(_PLAIN), 0, 0)
    assert not (await bench.rd(IRQ_STATUS) & IRQ_DESC_ERR)
    bench.stop()


class _LostFinalBeatError(AssertionError):
    """The MAC lost its held final beat but the pending status stayed clean."""


async def _tx_ready_at_merge(dut: Any, drop: str) -> None:
    bench = _RingBench(dut, tx=True)
    await bench.start()
    tx = bench.engine
    bench.dma.hold_b = True
    bench.post(0, 16)
    second_buf = bench.post(1, 8)
    await bench.doorbell(2, TX_RING)

    # The second frame has one beat. Sample before the falling edge so the
    # MAC can stall it or withdraw READY before the next rising edge.
    for _ in range(256):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if (
            int(tx.o_head.value) == 2
            and int(tx.unpack_fire.value)
            and int(tx.up_beat_last.value)
        ):
            break
    else:
        raise AssertionError("second frame did not reach the merge input")
    assert int(tx.u_completion.inflight_q.value) and len(bench.mac.tx_frames) == 1
    bench.mac.hold_tx = True
    if drop == "before":
        bench.mac.ready_bits &= ~1
    await RisingEdge(dut.i_clk)
    assert int(tx.unpack_fire.value) == (drop != "before")
    dut._log.info(
        "final merge fire=%d READY=%d",
        int(tx.unpack_fire.value),
        int(dut.i_mac_ready.value) & 1,
    )
    if drop != "before":
        await RisingEdge(dut.i_clk)
        assert int(dut.o_mac_tx_tvalid.value) and int(dut.o_mac_tx_tlast.value)
        assert not int(dut.i_mac_tx_tready.value)
        assert int(dut.o_mac_tx_tdata.value) == int.from_bytes(
            bench.mem.read_bytes(second_buf, 8), "little"
        )
        dut._log.info("final MAC beat stalled with first B held")
        if drop == "after":
            bench.mac.ready_bits &= ~1
    assert int(tx.u_completion.inflight_q.value) and bench.dma.writes == 1
    assert desc_status(bench.mem, TX_RING, 1) == 0
    bench.mac.hold_tx = False
    await RisingEdge(dut.i_clk)
    assert int(tx.i_abort.value) == (drop != "never")
    assert int(dut.o_mac_tx_tvalid.value) == (drop == "never")
    dut._log.info(
        "MAC release valid=%d READY=%d",
        int(dut.o_mac_tx_tvalid.value),
        int(dut.i_mac_ready.value) & 1,
    )
    bench.dma.hold_b = False
    status = await bench.wait_desc(TX_RING, 1)
    await bench.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    await bench.cycles(8)
    reports = await bench.reports()
    assert await bench.tx_counters() == (2, 24, 0, int(bool(status & ABORT)))
    dut._log.info(
        "READY loss=%s status[1]=%08x MAC frames=%d",
        drop,
        status,
        len(bench.mac.tx_frames),
    )
    bench.stop()
    assert not bench.failed_kinds and bench.dma.writes == 2
    assert desc_status(bench.mem, TX_RING, 0) == DONE
    assert len(bench.mac.tx_frames) == (2 if drop == "never" else 1)
    assert bench.pulses == [(16, 0), (8, (status >> 17) & 7)]
    # Losing TX readiness also drops carrier, independently of status timing.
    irq = IRQ_TX | (IRQ_LINK if drop != "never" else 0)
    if drop == "after" and status == DONE and reports == (irq, 0, 2):
        raise _LostFinalBeatError(
            "READY loss cancelled the held MAC beat without ABORT"
        )
    aborted = drop != "never"
    assert status == (DONE | ERR | ABORT if aborted else DONE)
    assert reports == (irq | (IRQ_DESC_ERR if aborted else 0), 0, 2)


@cocotb.test()
@cocotb.parametrize(drop=["before", "never"])
async def test_tx_ready_at_final_merge(dut: Any, drop: str) -> None:
    """Loss before the merge aborts. Sustained READY delivers both frames."""
    await _tx_ready_at_merge(dut, drop)


@cocotb.xfail(raises=_LostFinalBeatError)
@cocotb.test()
async def test_tx_ready_loss_after_merge_drops_beat_without_abort(dut: Any) -> None:
    """Check the still-unissued status when READY drops on a held final offer."""
    await _tx_ready_at_merge(dut, "after")
