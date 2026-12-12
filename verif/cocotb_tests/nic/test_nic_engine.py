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

Proves that nic_engine operates across its core-clock 64-bit AXI4-Stream and
sideband boundary with no MAC RTL attached: frame TX/RX across every TKEEP
termination lane, TX checksum and segmentation metadata, descriptor errors
and accounting, MAC sideband controls and counters, and RESET restart pulses.
"""

from collections import deque
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, with_timeout

from cocotb_tests.axi.axil_model import AxilMaster
from cocotb_tests.nic.dma_model import (
    ABORT,
    DONE,
    ERR,
    FIRST,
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
    CNT_RX_FRAMES,
    CNT_TX_BYTES,
    CNT_TX_FRAMES,
    COUNTERS,
    COUNTERS_EXT,
    CTRL,
    CTRL_PROMISC,
    CTRL_RESET,
    CTRL_RX_EN,
    CTRL_TX_EN,
    ID,
    IRQ_DESC_ERR,
    IRQ_LINK,
    IRQ_MASK,
    IRQ_STATUS,
    IRQ_TX,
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
    RX_FIFO_LIMIT,
    RX_HEAD,
    RX_RING,
    RX_SIZE,
    RX_SIZE_LOG2,
    RX_TAIL,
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
        self.tx_frames: list[tuple[bytes, int, bool]] = []
        self.rx_queue: deque[bytes] = deque()
        self.restarts = 0
        self.limit_writes: list[int] = []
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

            tx_ready = 0 if (self.stall_tx and self.rng.randrange(4) == 0) else 1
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
                self._limit_busy = 3
            elif self._limit_busy > 0:
                self._limit_busy -= 1

            if tx_ready and int(dut.o_mac_tx_tvalid.value):
                keep = int(dut.o_mac_tx_tkeep.value)
                assert keep in {0x01, 0x03, 0x07, 0x0F, 0x1F, 0x3F, 0x7F, 0xFF}, (
                    f"non-contiguous TX tkeep: {hex(keep)}"
                )
                nbytes = keep.bit_count()
                csum = int(dut.o_mac_tx_csum.value)
                if tx_csum_first is None:
                    tx_csum_first = csum
                else:
                    assert csum == tx_csum_first, "TX csum changed mid-frame"
                word = int(dut.o_mac_tx_tdata.value).to_bytes(8, "little")
                tx_buf.extend(word[:nbytes])
                last = bool(int(dut.o_mac_tx_tlast.value))
                abort = bool(int(dut.o_mac_tx_tuser.value))
                if last or abort:
                    frame_bytes = bytes(tx_buf)
                    self.tx_frames.append((frame_bytes, tx_csum_first, abort))
                    if self.loopback and not abort:
                        self.rx_queue.append(frame_bytes)
                    tx_buf.clear()
                    tx_csum_first = None

            if rx_beats and int(dut.o_mac_rx_tready.value):
                rx_beats.popleft()


class _EngineBench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.seed = seed
        self.mem = Memory()
        self.dma: _AxiPort | None = None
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


class _TxMismatchError(AssertionError):
    """A known TX result, raised only after the setup and control checks pass."""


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
                assert words == self.posted[slot], (
                    f"undecided: slot {slot} fetched {words}"
                )
                assert not int(tx.in_frame_q.value), "undecided: already in a frame"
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
    assert bench.mac.tx_frames == [
        (segment, pkt.csum_request(), False) for segment in pkt.segments()
    ] + [(_PLAIN, 0, False)]
    bench.stop()


@cocotb.xfail(
    raises=_TxMismatchError,
    reason="A rejected FIRST leaves PARAM pending for the next frame.",
)
@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_param_rejected_first(dut: Any) -> None:
    """PARAM applies to the next FIRST even if its buffer is rejected."""
    bench = _TxDescriptorBench(dut)
    await bench.start()
    bench.param(2000, 1000)
    bench.post(_INVALID, FIRST | LAST | 64)
    bench.frame()
    assert await bench.publish(DONE, DONE | ERR, DONE) == IRQ_TX | IRQ_DESC_ERR
    assert bench.pending[:2] == [0, 1], "undecided: rejected FIRST did not follow PARAM"
    frames = bench.mac.tx_frames
    bench.stop()
    if len(frames) == 2:
        assert bench.pending[2] == 1 and bench.segmented == [1]
        assert bench.desc_errors == 2 and bench.segment_errors == 1
        assert [(len(f), c) for f, c, _ in frames] == [(1054, 0x823)] * 2
        payload = b"".join(frame[54:] for frame, _, _ in frames)
        assert payload == _PLAIN[54:] + bytes(1990)
        raise _TxMismatchError(
            "PARAM reached the independent FIRST and added 1990 zero bytes"
        )
    assert bench.pending[2] == 0 and bench.segmented == [0], (
        "PARAM reached the independent FIRST"
    )
    assert bench.desc_errors == 1 and bench.segment_errors == 0
    assert frames == [(_PLAIN, 0, False)]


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


@cocotb.xfail(
    raises=_TxMismatchError, reason="The segmenter accepts a 22-byte IPv4 header."
)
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
    irq = await bench.publish(DONE, DONE)
    assert bench.pending == [0, 1] and bench.segmented == [1], (
        "undecided: no segmented input"
    )
    frames = bench.mac.tx_frames.copy()
    await _plain_control(bench)
    bench.stop()
    if len(frames) == 2:
        assert irq == IRQ_TX and bench.desc_errors == bench.segment_errors == 0
        assert [(len(f), c) for f, c, _ in frames] == [(88, 0x825)] * 2
        assert b"".join(f[56:] for f, _, _ in frames) == pkt.frame[56:]
        # The sequence field has moved to byte 40, four bytes past the declared L4.
        seq = [int.from_bytes(frame[40:44], "big") for frame, _, _ in frames]
        dut._log.info("TCP sequence at 36+4: %08x -> %08x", *seq)
        assert seq[0] == int.from_bytes(pkt.frame[40:44], "big")
        assert seq[1] == (seq[0] + 32) & 0xFFFFFFFF
        raise _TxMismatchError("Patched two segments at L4=36 without DESC_ERR")
    assert not frames and irq & IRQ_DESC_ERR, (
        "inconsistent IPv4 header escaped without a drop and DESC_ERR"
    )
    assert bench.desc_errors == bench.segment_errors == 1


@cocotb.xfail(
    raises=_TxMismatchError,
    reason="TX frames and bytes exclude completed descriptors with ERR.",
)
@cocotb.test(timeout_time=_TX_TIMEOUT_PS, timeout_unit="ps")
async def test_tx_descriptor_error_counters(dut: Any) -> None:
    """Count a completed 64-byte LAST without FIRST, then a clean frame."""
    bench = _TxDescriptorBench(dut)
    await bench.start()

    async def counters() -> tuple[int, int, int]:
        return await bench.rd64(0x0B0), await bench.rd64(0x0B8), await bench.rd64(0x0C0)

    assert await counters() == (0, 0, 0), "undecided: TX counters not clear"
    bench.frame(flags=LAST)
    assert await bench.publish(DONE | ERR) == IRQ_TX | IRQ_DESC_ERR
    assert not bench.mac.tx_frames and bench.pending == [0] and not bench.segmented
    assert bench.desc_errors == 1 and bench.segment_errors == 0
    bad = await counters()
    assert bad[2] == 1
    await _plain_control(bench)
    good = await counters()
    dut._log.info(
        "TX (frames, bytes, descriptor errors) after ERR=%s after clean=%s", bad, good
    )
    bench.stop()
    assert good == (bad[0] + 1, bad[1] + 64, 1)
    if bad == (0, 0, 1):
        raise _TxMismatchError("DONE|ERR omitted from TX completions and buffer bytes")
    assert bad == (1, 64, 1)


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

    # Status writes apply on request acceptance; counters increment when B returns.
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
    bench.stop()
