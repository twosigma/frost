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

"""Test nic_top across core, TX, and RX clocks.

The DMA memory model answers the NIC's AXI4 master, reordering responses
across ids. Register accesses use AXI4-Lite with independent AW and W
timing, 32-bit write lanes and aligned 64-bit read pairs. Frames use
nic_mac_10g's raw loopback or the independent net10g 64b/66b wire model.

RAW_LOOPBACK=1 uses aligned TX and RX clocks. RAW_LOOPBACK=0 runs the
unrelated-clock case, reports no shared clock in PHY_STATUS, exchanges
frames in both directions and checks LINK across resets with and without clocks.
The wire receiver also checks that a failed TX payload read drops the frame.
"""

import random
from collections import deque
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer, with_timeout

from cocotb_tests.axi.axil_model import AxilMaster
from cocotb_tests.nic.dma_model import (
    ABORT,
    DONE,
    ERR,
    FIRST,
    LAST,
    TRUNC,
    Memory,
    desc_status,
    post_desc,
    post_desc64,
)
from cocotb_tests.nic.test_nic_pause import PAUSE_DA, StationChange, _check_pause_body
from net10g.test_codec import encode_reference
from net10g.test_integration import WireReceiver, frame_words
from net10g.test_mac_rx import frame_symbols, pack_symbols
from net10g.test_scrambler import SerialReference

CORE_PS = 3334
MAC_PS = 6206
# Give RX a different period and offset its first edge from TX.
UNRELATED_RX_PS = 5818
UNRELATED_RX_DELAY_PS = 2011
LINE = 32

# Register map (nic_pkg).
ID, CTRL, STATUS, MAC_LO, MAC_HI = 0x000, 0x004, 0x008, 0x00C, 0x010
RX_BASE, RX_SIZE, RX_TAIL, RX_HEAD = 0x020, 0x024, 0x028, 0x02C
TX_BASE, TX_SIZE, TX_TAIL, TX_HEAD = 0x030, 0x034, 0x038, 0x03C
IRQ_STATUS, IRQ_MASK, RX_COALESCE, TX_COALESCE, TICK = 0x040, 0x044, 0x048, 0x04C, 0x050
LINK, PHY_CTRL, PHY_STATUS, COUNTERS = 0x060, 0x064, 0x068, 0x080
ABI_CTRL, RX_BASE64, TX_BASE64 = 0x06C, 0x070, 0x078
RX_FIFO_LIMIT, RX_FIFO_DEPTH_REG = 0x014, 0x018
RX_FIFO_LIMIT_MIN, RX_FIFO_LIMIT_DEFAULT = 8, 512
NUM_COUNTERS = 36
NUM_BASE_COUNTERS = 21
COUNTERS_EXT = 0x140
PAUSE_CTRL, PAUSE_HIGH_WATER, PAUSE_LOW_WATER, PAUSE_INTERVAL = (
    0x01C,
    0x130,
    0x134,
    0x138,
)
# ABI_CTRL bits, as nic_pkg and the NIC README document them.
ABI_EXT_MODE, ABI_EXT_SUPPORTED, ABI_RX_CSUM = 0x1, 0x2, 0x4
ABI_CSUM_SUPPORTED, ABI_SEGMENT_SUPPORTED, ABI_PAUSE_SUPPORTED = 0x8, 0x10, 0x20
ABI_TX_LONG_SEGMENTS = 0x40
CTRL_RX_EN, CTRL_TX_EN, CTRL_PROMISC, CTRL_RESET = 1, 2, 4, 0x100
ST_RX_IDLE, ST_TX_IDLE, ST_RESET_BUSY, ST_RX_FIFO_EMPTY = 1, 2, 4, 8
ST_RX_READY, ST_TX_READY, ST_RX_CONFIG_ERR, ST_TX_CONFIG_ERR = 0x10, 0x20, 0x40, 0x80
IRQ_RX, IRQ_TX, IRQ_RX_DROP, IRQ_LINK, IRQ_DESC_ERR = 1, 2, 4, 8, 16
LINK_CARRIER = 1 << 8
CNT_RX_FRAMES, CNT_RX_BYTES, CNT_RX_FILTERED = 0, 1, 2
CNT_RX_TRUNCATED, CNT_RX_DESC_ERR = 3, 4
CNT_RX_MAC_OVERFLOW, CNT_RX_MAC_BAD_FRAME, CNT_RX_MAC_BAD_FCS = 10, 11, 12
CNT_RX_PCS_BAD_BLOCK = 13
CNT_RX_MAC_OVERFLOW_NO_DESC = 25

CNT_TX_FRAMES, CNT_TX_BYTES = 6, 7
CNT_TX_DESC_ERR, CNT_TX_ABORTED, CNT_TX_MAC_DROP = 8, 9, 14

RX_RING, TX_RING = 0x8010_0000, 0x8011_0000
RX_SIZE_LOG2, TX_SIZE_LOG2 = 4, 4
RX_BUF, TX_BUF = 0x8020_0000, 0x8030_0000
SLVERR, DECERR = 2, 3
STATION = bytes([0x02, 0x11, 0x22, 0x33, 0x44, 0x55])
OTHER = bytes([0x02, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE])
BROADCAST = bytes([0xFF] * 6)


def _raw_loopback_built() -> bool:
    """Return whether the nic_top under simulation has the raw loopback.

    Outside a simulation (an import for type checking or collection) there is
    no top, and the default build is assumed.
    """
    top: Any = getattr(cocotb, "top", None)
    return (
        top is None
        or not hasattr(top, "RAW_LOOPBACK")
        or int(top.RAW_LOOPBACK.value) != 0
    )


RAW_LOOPBACK = _raw_loopback_built()


@dataclass
class _AxiResponse:
    """One line request and its pending or accepted response."""

    delay: int
    channel: str
    xid: int
    resp: int
    addr: int
    data: int
    strb: int = 0


def _has_mac_ready_override() -> bool:
    top: Any = getattr(cocotb, "top", None)
    return hasattr(top, "RX_FIFO_DEPTH") and int(top.RX_FIFO_DEPTH.value) == 8192


class _AxiPort:
    """The NIC's DMA AXI4 master's slave: a memory, gaps, reordered responses.

    Like the coherent port behind the bridge it holds at most three requests
    at once. It answers each single-beat line burst after 2 to 10 cycles, in
    any order across ids, and checks the burst forms the NIC must use. A
    burst in error_ranges ([start, end) pairs) gets error_resp (default
    SLVERR). With single_shot each range fails only its first access.
    Failed reads return error_rdata (default zero) and failed writes leave
    memory unchanged. hold_b delays new B offers without blocking reads.
    Directed engine tests can set a fixed response latency and remove random stalls.
    """

    def __init__(self, dut: Any, mem: Memory, seed: int) -> None:
        self.dut = dut
        self.mem = mem
        self.rng = random.Random(seed)
        self.fixed_latency: int | None = None
        self.pending: list[_AxiResponse] = []
        self.requests = 0
        self.writes = 0
        self.seen_addrs: list[int] = []
        self.error_ranges: list[tuple[int, int]] = []
        self.single_shot = False
        self.error_resp = SLVERR
        self.error_rdata = 0
        self.hold_b = False
        self.trace: list[_AxiResponse] | None = None
        self.allocating_ranges = [
            (ring, ring + 32 * (1 << size))
            for ring, size in ((RX_RING, RX_SIZE_LOG2), (TX_RING, TX_SIZE_LOG2))
        ]
        self._aw: list[tuple[int, int]] = []  # accepted AWs waiting for W: (id, addr)
        self._b: _AxiResponse | None = None
        self._r: _AxiResponse | None = None
        self._task = cocotb.start_soon(self._run())

    def _response(self, addr: int) -> int:
        for i, (start, end) in enumerate(self.error_ranges):
            if start <= addr < end:
                if self.single_shot:
                    self.error_ranges.pop(i)
                return self.error_resp
        return 0

    def _record(self, entry: _AxiResponse) -> None:
        if self.trace is not None:
            self.trace.append(entry)
            self.dut._log.info(
                "AXI %s id=%d line=%#x resp=%d strb=%08x data=%064x",
                entry.channel.upper(),
                entry.xid,
                entry.addr,
                entry.resp,
                entry.strb,
                entry.data,
            )

    def _check_form(self, addr: int, length: int, size: int, burst: int) -> None:
        dut = self.dut
        base = int(dut.APERTURE_BASE.value)
        assert base <= addr < base + int(dut.APERTURE_BYTES.value), (
            f"request outside the aperture: {addr:#x}"
        )
        assert addr % LINE == 0 and length == 0 and size == 5 and burst == 1, (
            f"not a single-beat line burst: {addr:#x} len {length} size {size} burst {burst}"
        )

    async def _run(self) -> None:
        dut = self.dut
        prefer_read = False
        for sig in (dut.i_dma_axi_awready, dut.i_dma_axi_wready, dut.i_dma_axi_arready):
            sig.value = 0
        dut.i_dma_axi_bvalid.value = 0
        dut.i_dma_axi_rvalid.value = 0
        while True:
            await FallingEdge(dut.i_clk)
            rng = self.rng
            for entry in self.pending:
                entry.delay -= 1
            for kind in ("b", "r"):
                if kind == "b" and self.hold_b:
                    continue
                if getattr(self, "_" + kind) is None:
                    due = [
                        e for e in self.pending if e.delay <= 0 and e.channel == kind
                    ]
                    if due:
                        entry = rng.choice(due)
                        self.pending.remove(entry)
                        setattr(self, "_" + kind, entry)
            dut.i_dma_axi_bvalid.value = int(self._b is not None)
            if self._b is not None:
                dut.i_dma_axi_bid.value = self._b.xid
                dut.i_dma_axi_bresp.value = self._b.resp
            dut.i_dma_axi_rvalid.value = int(self._r is not None)
            if self._r is not None:
                dut.i_dma_axi_rid.value = self._r.xid
                dut.i_dma_axi_rdata.value = self._r.data
                dut.i_dma_axi_rresp.value = self._r.resp
                dut.i_dma_axi_rlast.value = 1
            room = 3 - len(self.pending) - len(self._aw)
            if self.fixed_latency is None:
                awready = room > 0 and rng.random() >= 0.15
                arready = room > 0 and not awready and rng.random() >= 0.15
                wready = bool(self._aw) and rng.random() >= 0.15
            else:
                awready = arready = room > 0
                if room == 1:
                    read = bool(dut.o_dma_axi_arvalid.value)
                    write = bool(dut.o_dma_axi_awvalid.value)
                    awready = write and not (read and prefer_read)
                    arready = not awready
                    prefer_read = awready
                wready = bool(self._aw)
            dut.i_dma_axi_awready.value = int(awready)
            dut.i_dma_axi_arready.value = int(arready)
            dut.i_dma_axi_wready.value = int(wready)
            await ReadOnly()
            for channel in ("aw", "ar"):
                if int(getattr(dut, f"o_dma_axi_{channel}valid").value):
                    address = int(getattr(dut, f"o_dma_axi_{channel}addr").value)
                    allocating = any(
                        lo <= address < hi for lo, hi in self.allocating_ranges
                    )
                    assert int(getattr(dut, f"o_dma_axi_{channel}cache").value) == (
                        15 if allocating else 3
                    )
            if self._b is not None and int(dut.o_dma_axi_bready.value):
                self._record(self._b)
                self._b = None
            if self._r is not None and int(dut.o_dma_axi_rready.value):
                self._record(self._r)
                self._r = None
            if awready and int(dut.o_dma_axi_awvalid.value):
                addr = int(dut.o_dma_axi_awaddr.value)
                self._check_form(
                    addr,
                    int(dut.o_dma_axi_awlen.value),
                    int(dut.o_dma_axi_awsize.value),
                    int(dut.o_dma_axi_awburst.value),
                )
                self._aw.append((int(dut.o_dma_axi_awid.value), addr))
            if int(dut.i_dma_axi_wready.value) and int(dut.o_dma_axi_wvalid.value):
                wid, addr = self._aw.pop(0)
                assert int(dut.o_dma_axi_wlast.value) == 1
                wdata = int(dut.o_dma_axi_wdata.value)
                wstrb = int(dut.o_dma_axi_wstrb.value)
                resp = self._response(addr)
                for b in range(LINE):
                    if (wstrb >> b) & 1 and not resp:
                        self.mem.write(addr + b, (wdata >> (8 * b)) & 0xFF)
                self.writes += 1
                self.requests += 1
                self.seen_addrs.append(addr)
                self.pending.append(
                    _AxiResponse(
                        self.fixed_latency or rng.randint(2, 10),
                        "b",
                        wid,
                        resp,
                        addr,
                        wdata,
                        wstrb,
                    )
                )
            if arready and int(dut.o_dma_axi_arvalid.value):
                addr = int(dut.o_dma_axi_araddr.value)
                self._check_form(
                    addr,
                    int(dut.o_dma_axi_arlen.value),
                    int(dut.o_dma_axi_arsize.value),
                    int(dut.o_dma_axi_arburst.value),
                )
                self.requests += 1
                self.seen_addrs.append(addr)
                resp = self._response(addr)
                rdata = self.error_rdata if resp else self.mem.read_line(addr)
                self.pending.append(
                    _AxiResponse(
                        self.fixed_latency or rng.randint(2, 10),
                        "r",
                        int(dut.o_dma_axi_arid.value),
                        resp,
                        addr,
                        rdata,
                    )
                )

    def stop(self) -> None:
        self._task.cancel()


class _Wire:
    """The software wire on both sides of the raw PMA interface.

    Toward raw RX: a continuous idle stream with frames spliced in, one
    scrambler state for the whole test. From raw TX: the net10g receiver,
    restarted at every gap in valid (the PCS TX emits continuously once out
    of reset, so a gap is a reset).
    """

    IDLE = (0x0707070707070707, 0xFF)

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.incoming: deque[int] = deque()
        self.words: deque[tuple[int, int]] = deque()
        self.raw_blocks: deque[tuple[int, int]] = deque()
        self._scrambler = SerialReference()
        self._reservoir = 0
        self._count = 0
        self.receiver = WireReceiver()
        self.frames: list[bytes] = []
        self._streaming = False
        self._rx = cocotb.start_soon(self._feed())
        self._tx = cocotb.start_soon(self._collect())

    def _encode_next(self) -> None:
        if self.raw_blocks:
            payload, header = self.raw_blocks.popleft()
        else:
            data, ctrl = self.words.popleft() if self.words else self.IDLE
            payload, header, error = encode_reference(
                list(data.to_bytes(8, "little")), ctrl
            )
            assert not error
        block = (self._scrambler.word(payload) << 2) | header
        self._reservoir |= block << self._count
        self._count += 66
        while self._count >= 64:
            self.incoming.append(self._reservoir & ((1 << 64) - 1))
            self._reservoir >>= 64
            self._count -= 64

    async def _feed(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_rx_clk)
            if not self.incoming:
                self._encode_next()
            dut.i_rx_raw_data.value = self.incoming.popleft()
            dut.i_rx_raw_valid.value = 1

    async def _collect(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_tx_clk)
            if int(dut.o_tx_raw_valid.value):
                if not self._streaming:
                    self.receiver = WireReceiver()
                    self._streaming = True
                self.receiver.word(int(dut.o_tx_raw_data.value))
                if self.receiver.frames:
                    self.frames += self.receiver.frames
                    self.receiver.frames = []
            else:
                self._streaming = False

    def send(self, frames: list[bytes], lane: int = 0) -> None:
        """Splice the frames into the idle stream."""
        for f in frames:
            self.words.extend(frame_words(f, lane=lane))

    def stop(self) -> None:
        self._rx.cancel()
        self._tx.cancel()


class _Nic:
    def __init__(self, dut: Any, seed: int, tx_clk: Clock, rx_clk: Clock) -> None:
        self.dut = dut
        self.mac_clocks = (tx_clk, rx_clk)
        self.rng = random.Random(seed)
        self.mem = Memory()
        self.port = _AxiPort(dut, self.mem, seed + 1)
        self.regs = AxilMaster(dut, "reg_axil")
        self.wire = _Wire(dut)
        self.rx_posted = 0
        self.tx_posted = 0
        self.rx_bufs: list[int] = []

    def stop(self) -> None:
        self.port.stop()
        self.wire.stop()

    async def wr(self, off: int, val: int) -> None:
        await self.regs.write(
            off,
            (val << 32) | val,
            0xF0 if off & 4 else 0x0F,
            aw_delay=self.rng.randrange(3),
            w_delay=self.rng.randrange(3),
        )

    async def wr64(self, off: int, val: int) -> None:
        await self.regs.write(
            off, val, aw_delay=self.rng.randrange(3), w_delay=self.rng.randrange(3)
        )

    async def rd64(self, off: int) -> int:
        return await self.regs.read(off, response_delay=self.rng.randrange(3))

    async def rd(self, off: int) -> int:
        pair = await self.rd64(off)
        return (pair >> (32 if off & 4 else 0)) & 0xFFFF_FFFF

    async def cycles(self, n: int) -> None:
        for _ in range(n):
            await FallingEdge(self.dut.i_clk)

    async def wait_status(
        self, mask: int, value: int, limit: int = 20000, what: str = ""
    ) -> None:
        for _ in range(limit // 10):
            if (await self.rd(STATUS)) & mask == value:
                return
            await self.cycles(10)
        raise AssertionError(f"STATUS never reached {what}: {await self.rd(STATUS):#x}")

    async def wait_done(self, ring: int, index: int, limit: int = 400000) -> int:
        for _ in range(limit // 20):
            s = desc_status(self.mem, ring, index)
            if s & DONE:
                return s
            await self.cycles(20)
        raise AssertionError(f"descriptor {index} of ring {ring:#x} never completed")

    async def wait_irq_bits(self, bits: int, limit: int = 200000) -> None:
        for _ in range(limit // 20):
            if (await self.rd(IRQ_STATUS)) & bits == bits:
                return
            await self.cycles(20)
        raise AssertionError(
            f"IRQ_STATUS never showed {bits:#x}: {await self.rd(IRQ_STATUS):#x}"
        )

    async def wait_carrier(self, limit: int = 400000) -> None:
        for _ in range(limit // 50):
            if (await self.rd(LINK)) & LINK_CARRIER:
                return
            await self.cycles(50)
        raise AssertionError(f"no carrier: LINK={await self.rd(LINK):#x}")

    async def reset_and_ready(self) -> None:
        await self.wr(CTRL, CTRL_RESET)
        await self.wait_status(ST_RESET_BUSY, 0, what="RESET done")
        await self.wait_status(
            ST_RX_READY | ST_TX_READY, ST_RX_READY | ST_TX_READY, what="READY"
        )

    async def program_rings(self) -> None:
        await self.wr(RX_BASE, RX_RING)
        await self.wr(RX_SIZE, RX_SIZE_LOG2)
        await self.wr(TX_BASE, TX_RING)
        await self.wr(TX_SIZE, TX_SIZE_LOG2)
        self.rx_posted = 0
        self.tx_posted = 0
        self.rx_bufs = []

    async def post_rx(self, n: int, buf_len: int = 9216) -> None:
        for _ in range(n):
            i = self.rx_posted
            addr = (
                RX_BUF
                + (i % ((1 << RX_SIZE_LOG2) - 1)) * 0x4000
                + self.rng.randrange(64)
            )
            post_desc(self.mem, RX_RING, i % (1 << RX_SIZE_LOG2), addr, buf_len)
            self.rx_bufs.append(addr)
            self.rx_posted += 1
        await self.wr(RX_TAIL, self.rx_posted % (1 << RX_SIZE_LOG2))

    async def send_tx(self, frame: bytes, flags: int = FIRST | LAST) -> int:
        i = self.tx_posted
        addr = (
            TX_BUF + (i % ((1 << TX_SIZE_LOG2) - 1)) * 0x4000 + self.rng.randrange(64)
        )
        self.mem.write_bytes(addr, frame)
        post_desc(self.mem, TX_RING, i % (1 << TX_SIZE_LOG2), addr, len(frame) | flags)
        self.tx_posted += 1
        await self.wr(TX_TAIL, self.tx_posted % (1 << TX_SIZE_LOG2))
        return i

    def rx_frame(self, index: int) -> bytes:
        s = desc_status(self.mem, RX_RING, index % (1 << RX_SIZE_LOG2))
        return self.mem.read_bytes(self.rx_bufs[index], s & 0xFFFF)

    def frame(self, length: int, da: bytes = STATION) -> bytes:
        return da + bytes(self.rng.getrandbits(8) for _ in range(length - 6))


async def _start_clock_after(clock: Clock, delay_ps: int) -> None:
    clock.signal.value = 0
    await Timer(delay_ps, unit="ps")
    clock.start()


async def _start(
    dut: Any,
    seed: int,
    loopback: bool,
    rx_ps: int = MAC_PS,
    rx_delay_ps: int = 0,
    phy_status: int = 0xF,
) -> _Nic:
    """Clock, reset and bring up the NIC.

    By default one MAC period, phase-aligned, and a board PHY status of
    "clock shared, transceiver ready".
    """
    Clock(dut.i_clk, CORE_PS, unit="ps").start()
    tx_clk = Clock(dut.i_tx_clk, MAC_PS, unit="ps")
    rx_clk = Clock(dut.i_rx_clk, rx_ps, unit="ps")
    tx_clk.start()
    if rx_delay_ps:
        cocotb.start_soon(_start_clock_after(rx_clk, rx_delay_ps))
    else:
        rx_clk.start()
    AxilMaster(dut, "reg_axil").idle()
    for sig in (
        dut.i_dma_axi_awready,
        dut.i_dma_axi_wready,
        dut.i_dma_axi_arready,
        dut.i_dma_axi_bvalid,
        dut.i_dma_axi_rvalid,
        dut.i_rx_raw_data,
        dut.i_rx_raw_valid,
        dut.i_phy_diag,
    ):
        sig.value = 0
    dut.i_tx_clk_ok.value = 1
    dut.i_rx_clk_ok.value = 1
    dut.i_phy_status.value = phy_status
    dut.i_rx_signal_ok.value = 1
    dut.i_rst.value = 1
    # Hold core reset for four TX clocks so nic_domain_reset asserts tx_rst
    # before _Wire starts sampling o_tx_raw_valid (mirrors test_nic_pause.py).
    for _ in range(max(5, -(-4 * MAC_PS // CORE_PS))):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    nic = _Nic(dut, seed, tx_clk, rx_clk)
    await nic.wait_status(
        ST_RX_READY | ST_TX_READY, ST_RX_READY | ST_TX_READY, what="READY at start"
    )
    if loopback:
        await nic.wr(PHY_CTRL, 1)
        await nic.reset_and_ready()
    await nic.wr(MAC_LO, int.from_bytes(STATION[:4], "little"))
    await nic.wr(MAC_HI, int.from_bytes(STATION[4:], "little"))
    return nic


@cocotb.test()
async def test_extended_address_descriptor(dut: Any) -> None:
    """A versioned TX descriptor above 4 GiB must not alias its low 32 bits."""
    if int(dut.ADDR_WIDTH.value) < 37:
        return
    assert int(dut.APERTURE_BYTES.value) == 1 << 36
    nic = await _start(dut, seed=6810, loopback=True)
    try:
        ring = 0x1_8011_0000
        nic.port.allocating_ranges.append((ring, ring + 32 * (1 << TX_SIZE_LOG2)))
        buf = 0x1_8030_0023
        frame = nic.frame(97)
        # Idle: extended mode, checksum offload and segmentation supported; RX checksum off.
        abi_idle = (
            ABI_EXT_SUPPORTED
            | ABI_CSUM_SUPPORTED
            | ABI_SEGMENT_SUPPORTED
            | ABI_PAUSE_SUPPORTED
            | ABI_TX_LONG_SEGMENTS
        )
        assert await nic.rd(ABI_CTRL) == abi_idle
        await nic.wr(ABI_CTRL, ABI_EXT_MODE)
        assert await nic.rd(ABI_CTRL) == abi_idle | ABI_EXT_MODE
        await nic.wr64(TX_BASE64, ring)
        await nic.wr(TX_SIZE, TX_SIZE_LOG2)
        assert await nic.rd64(TX_BASE64) == ring
        nic.mem.write_bytes(buf, frame)
        post_desc64(nic.mem, ring, 0, buf, len(frame) | FIRST | LAST)
        await nic.wr(CTRL, CTRL_TX_EN)
        await nic.wr(TX_TAIL, 1)
        for _ in range(20000):
            status = nic.mem.read_word32(ring + 12)
            if status & DONE:
                break
            await nic.cycles(10)
        else:
            raise AssertionError("wide TX descriptor never completed")
        assert status == DONE
        assert not (status & (1 << 18))
        assert nic.mem.read_word32(ring + 8) == len(frame) | FIRST | LAST
        assert any(a >= 0x1_0000_0000 for a in nic.port.seen_addrs)
        # A descriptor with a set bit above the configured PA width must
        # complete with ERR and never fetch the matching low-address buffer.
        invalid = (1 << int(dut.ADDR_WIDTH.value)) | (buf & 0xFFFF_FFFF)
        post_desc64(nic.mem, ring, 1, invalid, len(frame) | FIRST | LAST)
        before = list(nic.port.seen_addrs)
        await nic.wr(TX_TAIL, 2)
        for _ in range(20000):
            bad_status = nic.mem.read_word32(ring + 16 + 12)
            if bad_status & DONE:
                break
            await nic.cycles(10)
        else:
            raise AssertionError("invalid wide descriptor never completed")
        assert bad_status & (1 << 18)
        assert not any(
            a == (buf & 0xFFFF_FFE0) for a in nic.port.seen_addrs[len(before) :]
        )
    finally:
        nic.stop()


PAUSE_HIGH_WATER_OFF, PAUSE_LOW_WATER_OFF, PAUSE_INTERVAL_OFF = 0x130, 0x134, 0x138


@cocotb.test()
async def test_counter_map_leaves_the_pause_registers_alone(dut: Any) -> None:
    """Check the pause registers and zeroed diagnostic slots on the 10G port."""
    nic = await _start(dut, 1, loopback=False)
    await FallingEdge(dut.i_clk)
    dut.i_phy_diag.value = (1 << 32) | (3 << 16) | 7
    await nic.cycles(12)
    assert int(dut.o_phy_diag_ack.value) == 0
    for index in range(NUM_COUNTERS):
        offset = (
            COUNTERS + 8 * index
            if index < NUM_BASE_COUNTERS
            else COUNTERS_EXT + 8 * (index - NUM_BASE_COUNTERS)
        )
        assert await nic.rd64(offset) == 0, f"counter {index} at {offset:#x}"
    assert await nic.rd(PAUSE_INTERVAL_OFF) == 0xFFFF
    assert await nic.rd(PAUSE_HIGH_WATER_OFF) == 0
    assert await nic.rd(PAUSE_LOW_WATER_OFF) == 0
    nic.stop()


@cocotb.test()
async def test_descriptor_starved_overflow_on_10g(dut: Any) -> None:
    """Without RX descriptors, MAC overflows count in both overflow registers."""
    nic = await _start(dut, 13, loopback=False)
    await nic.program_rings()
    await nic.wr(RX_FIFO_LIMIT, RX_FIFO_LIMIT_DEFAULT)
    await nic.cycles(40)
    await nic.wr(CTRL, CTRL_RX_EN)
    assert await nic.rd(CTRL) & CTRL_RX_EN
    await nic.wait_carrier()
    frame = nic.frame(1514, STATION)
    nic.wire.send([frame] * 32)
    for _ in range(200):
        if not nic.wire.words:
            break
        await nic.cycles(100)
    else:
        raise AssertionError("wire model did not send the overflow burst")
    await nic.cycles(100)
    overflow = await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_OVERFLOW)
    offset = COUNTERS_EXT + 8 * (CNT_RX_MAC_OVERFLOW_NO_DESC - NUM_BASE_COUNTERS)
    starved = await nic.rd64(offset)
    assert overflow > 0
    assert starved == overflow
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="runs in the RAW_LOOPBACK = 1 build")
@cocotb.test()
async def test_registers_and_bringup(dut: Any) -> None:
    """Check reset defaults, enable validation, and ring-register write rules."""
    nic = await _start(dut, 1, loopback=False)
    assert await nic.rd(ID) == 0x4E49_4301
    assert await nic.rd(TICK) == 300
    assert await nic.rd(PHY_STATUS) == 0xF
    assert await nic.rd(MAC_LO) == int.from_bytes(STATION[:4], "little")
    assert await nic.rd(MAC_HI) == int.from_bytes(STATION[4:], "little")
    status = await nic.rd(STATUS)
    assert (
        status & (ST_RX_IDLE | ST_TX_IDLE | ST_RX_FIFO_EMPTY)
        == ST_RX_IDLE | ST_TX_IDLE | ST_RX_FIFO_EMPTY
    )
    # An enable with unprogrammed rings is refused.
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.cycles(3)
    assert await nic.rd(CTRL) & (CTRL_RX_EN | CTRL_TX_EN) == 0
    assert (
        await nic.rd(STATUS) & (ST_RX_CONFIG_ERR | ST_TX_CONFIG_ERR)
        == ST_RX_CONFIG_ERR | ST_TX_CONFIG_ERR
    )
    assert await nic.rd(IRQ_STATUS) & IRQ_DESC_ERR
    await nic.wr(IRQ_STATUS, IRQ_DESC_ERR)
    # A ring outside the aperture or with SIZE out of range is refused too;
    # BASE drops its low five bits.
    await nic.wr(RX_BASE, 0x1000_0000)
    await nic.wr(RX_SIZE, 4)
    await nic.wr(CTRL, CTRL_RX_EN)
    await nic.cycles(3)
    assert await nic.rd(CTRL) & CTRL_RX_EN == 0
    await nic.wr(RX_BASE, RX_RING + 16)
    assert await nic.rd(RX_BASE) == RX_RING, "BASE bits 4:0 must read 0"
    await nic.wr(RX_SIZE, 17)
    await nic.wr(CTRL, CTRL_RX_EN)
    await nic.cycles(3)
    assert await nic.rd(CTRL) & CTRL_RX_EN == 0
    # Valid rings: accepted, CONFIG_ERR clears.
    await nic.program_rings()
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.cycles(3)
    assert await nic.rd(CTRL) & (CTRL_RX_EN | CTRL_TX_EN) == CTRL_RX_EN | CTRL_TX_EN
    assert await nic.rd(STATUS) & (ST_RX_CONFIG_ERR | ST_TX_CONFIG_ERR) == 0
    # BASE is not writable while enabled; TAIL is.
    await nic.wr(RX_BASE, 0x8050_0000)
    assert await nic.rd(RX_BASE) == RX_RING
    await nic.wr(RX_TAIL, 3)
    assert await nic.rd(RX_TAIL) == 3
    # Disable, then a BASE write starts a new generation: TAIL and HEAD read 0.
    await nic.wr(CTRL, 0)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="RX idle")
    await nic.wr(RX_BASE, 0x8050_0000)
    assert await nic.rd(RX_BASE) == 0x8050_0000
    assert await nic.rd(RX_TAIL) == 0 and await nic.rd(RX_HEAD) == 0
    # RESET: busy then done, rings back to defaults, station address kept.
    await nic.wr(CTRL, CTRL_RESET)
    assert await nic.rd(STATUS) & ST_RESET_BUSY
    await nic.wait_status(ST_RESET_BUSY, 0, what="RESET done")
    assert await nic.rd(RX_BASE) == 0 and await nic.rd(TX_SIZE) == 0
    assert await nic.rd(MAC_LO) == int.from_bytes(STATION[:4], "little")
    # The TAIL write above posted three descriptors: one line read, and no write
    # since no frame arrived.
    assert nic.port.requests == 1 and nic.port.writes == 0, (
        nic.port.requests,
        nic.port.writes,
    )
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="runs in the RAW_LOOPBACK = 1 build")
@cocotb.test()
async def test_rx_fifo_limit_register(dut: Any) -> None:
    """RX_FIFO_LIMIT resets to 512, clamps, is write-gated like RX_SIZE, and DEPTH reads the build."""
    depth = int(dut.RX_FIFO_DEPTH.value)
    default = min(RX_FIFO_LIMIT_DEFAULT, depth)
    nic = await _start(dut, 11, loopback=False)
    assert await nic.rd(RX_FIFO_DEPTH_REG) == depth
    assert await nic.rd(RX_FIFO_LIMIT) == default
    # DEPTH is read-only.
    await nic.wr(RX_FIFO_DEPTH_REG, 4)
    assert await nic.rd(RX_FIFO_DEPTH_REG) == depth
    # A write is clamped to 8..depth and reads back immediately. The FIFO applies
    # the programmed limit one RX clock edge after mailbox delivery.
    for value, expected in (
        (100, 100),
        (0, RX_FIFO_LIMIT_MIN),
        (7, RX_FIFO_LIMIT_MIN),
        (2048, min(2048, depth)),
        (0xFFFF_FFFF, depth),
        (depth, depth),
        (default, default),
    ):
        await nic.wr(RX_FIFO_LIMIT, value)
        await nic.cycles(40)  # the crossing to the MAC clock completes
        assert await nic.rd(RX_FIFO_LIMIT) == expected, (value, expected)
    # With RX enabled the limit is frozen, like RX_SIZE.
    await nic.program_rings()
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.cycles(3)
    assert await nic.rd(CTRL) & CTRL_RX_EN
    await nic.wr(RX_FIFO_LIMIT, 64)
    await nic.cycles(40)
    assert await nic.rd(RX_FIFO_LIMIT) == default
    # RESET returns the limit to its default.
    await nic.wr(CTRL, 0)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="RX idle")
    await nic.wr(RX_FIFO_LIMIT, 64)
    await nic.cycles(40)
    assert await nic.rd(RX_FIFO_LIMIT) == 64
    await nic.wr(CTRL, CTRL_RESET)
    await nic.wait_status(ST_RESET_BUSY, 0, what="RESET done")
    assert await nic.rd(RX_FIFO_LIMIT) == default
    # The 802.3x registers: reset values, clamping, the same write gate as the limit.
    depth_cap = depth
    assert await nic.rd(PAUSE_CTRL) == 0
    assert await nic.rd(PAUSE_HIGH_WATER) == 0 and await nic.rd(PAUSE_LOW_WATER) == 0
    assert await nic.rd(PAUSE_INTERVAL) == 0xFFFF
    await nic.wr(PAUSE_CTRL, 0xFFFF_FFFF)
    await nic.wr(PAUSE_HIGH_WATER, 0x7FFF_FFFF)
    await nic.wr(PAUSE_LOW_WATER, 40)
    await nic.wr(PAUSE_INTERVAL, 0)
    await nic.cycles(100)
    assert await nic.rd(PAUSE_CTRL) == 3
    assert await nic.rd(PAUSE_HIGH_WATER) == depth_cap
    assert await nic.rd(PAUSE_LOW_WATER) == 40
    assert await nic.rd(PAUSE_INTERVAL) == 1
    await nic.wr(PAUSE_INTERVAL, 0x1234)
    await nic.cycles(100)
    assert await nic.rd(PAUSE_INTERVAL) == 0x1234
    await nic.wr(CTRL, CTRL_RESET)
    await nic.wait_status(ST_RESET_BUSY, 0, what="RESET done")
    assert await nic.rd(PAUSE_CTRL) == 0 and await nic.rd(PAUSE_INTERVAL) == 0xFFFF
    # The extension follows the pause registers; the reserved gap reads zero.
    for index in range(NUM_COUNTERS):
        offset = (
            COUNTERS + 8 * index
            if index < NUM_BASE_COUNTERS
            else COUNTERS_EXT + 8 * (index - NUM_BASE_COUNTERS)
        )
        assert await nic.rd(offset) == 0, index
    assert await nic.rd(COUNTERS + 8 * NUM_BASE_COUNTERS) == 0
    assert await nic.rd(COUNTERS_EXT + 8 * (NUM_COUNTERS - NUM_BASE_COUNTERS)) == 0
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="needs the raw loopback")
@cocotb.test()
async def test_loopback_frames(dut: Any) -> None:
    """Frames around the raw loopback into RX buffers: data, status, counters, interrupts."""
    nic = await _start(dut, 2, loopback=True)
    await nic.program_rings()
    await nic.post_rx(8)
    await nic.wr(RX_COALESCE, 0)
    await nic.wr(TX_COALESCE, 0)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    await nic.wait_irq_bits(IRQ_LINK)
    await nic.wr(IRQ_STATUS, IRQ_LINK)
    frames = [nic.frame(n) for n in (60, 61, 64, 100, 1518, 9000, 20, 200)]
    for f in frames:
        await nic.send_tx(f)
    for i, f in enumerate(frames):
        s = await nic.wait_done(RX_RING, i)
        expected = f.ljust(60, b"\0")
        assert s == DONE | len(expected), f"RX descriptor {i}: {s:#x}"
        assert nic.rx_frame(i) == expected, f"frame {i} differs"
        assert desc_status(nic.mem, TX_RING, i) == DONE
    # The port model applies DONE at request acceptance; counters and IRQs
    # follow the later status-write response. Wait for both responses to
    # drain before checking their completion events.
    await nic.wait_status(
        ST_RX_IDLE | ST_TX_IDLE,
        ST_RX_IDLE | ST_TX_IDLE,
        what="descriptor responses",
    )
    assert await nic.rd(RX_HEAD) == 8 and await nic.rd(TX_HEAD) == 8
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == 8
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_FRAMES) == 8
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_BYTES) == sum(len(f) for f in frames)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_BYTES) == sum(
        max(len(f), 60) for f in frames
    )
    irq = await nic.rd(IRQ_STATUS)
    assert irq & (IRQ_RX | IRQ_TX) == IRQ_RX | IRQ_TX and int(dut.o_irq.value) == 1
    await nic.wr(IRQ_MASK, 0)
    await nic.cycles(2)
    assert int(dut.o_irq.value) == 0
    await nic.wr(IRQ_STATUS, IRQ_RX | IRQ_TX)
    assert await nic.rd(IRQ_STATUS) & (IRQ_RX | IRQ_TX) == 0
    # Moderation: RX raises after 3 completions, TX after a delay of 4 ticks.
    await nic.wr(RX_COALESCE, (3 << 16) | 0xFFFF)
    await nic.wr(TX_COALESCE, 4)
    await nic.wr(TICK, 50)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.post_rx(4)
    for n in (70, 71, 72):
        await nic.send_tx(nic.frame(n))
    await nic.wait_done(RX_RING, 10)
    await nic.wait_irq_bits(IRQ_RX | IRQ_TX)
    await nic.wait_status(ST_TX_IDLE, ST_TX_IDLE, what="TX idle")
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="runs in the RAW_LOOPBACK = 1 build")
@cocotb.test()
async def test_wire_rx_filter_and_tx_capture(dut: Any) -> None:
    """Frames from the software wire: the filter, the MAC drop counters, and TX capture.

    Station and group frames are taken and another unicast is filtered until
    PROMISC is set; a bad FCS and a runt are counted by the MAC; a TX frame is
    seen on the wire.
    """
    nic = await _start(dut, 3, loopback=False)
    await nic.program_rings()
    await nic.post_rx(6)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    frames = [
        nic.frame(80, STATION),
        nic.frame(90, OTHER),
        nic.frame(100, BROADCAST),
        nic.frame(110, OTHER),
    ]
    nic.wire.send(frames)
    taken = [f for f in frames if f[:6] != OTHER]
    for i, f in enumerate(taken):
        s = await nic.wait_done(RX_RING, i)
        assert s == DONE | len(f)
        assert nic.rx_frame(i) == f
    for _ in range(50):
        await nic.cycles(50)
        if await nic.rd64(COUNTERS + 8 * CNT_RX_FILTERED) == 2:
            break
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FILTERED) == 2
    assert await nic.rd(IRQ_STATUS) & IRQ_RX_DROP
    assert await nic.rd(RX_HEAD) == 2
    # Promiscuous: the other unicast is taken now.
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN | CTRL_PROMISC)
    other = nic.frame(120, OTHER)
    nic.wire.send([other])
    s = await nic.wait_done(RX_RING, 2)
    assert s == DONE | 120 and nic.rx_frame(2) == other
    # MAC drops: a bad FCS and a CRC-correct runt only advance the MAC totals
    # (neither is an overflow, so no RX_DROP); the next frame takes descriptor 3.
    mac_totals = [
        COUNTERS + 8 * i
        for i in (CNT_RX_MAC_OVERFLOW, CNT_RX_MAC_BAD_FRAME, CNT_RX_MAC_BAD_FCS)
    ]
    before = [await nic.rd64(off) for off in mac_totals]
    await nic.wr(IRQ_STATUS, IRQ_RX_DROP)
    nic.wire.words.extend(frame_words(nic.frame(100), bad_crc=True))
    nic.wire.words.extend(pack_symbols(frame_symbols(nic.frame(40))))
    nic.wire.words.extend([nic.wire.IDLE] * 2)
    good = nic.frame(130)
    nic.wire.send([good])
    s = await nic.wait_done(RX_RING, 3)
    assert s == DONE | 130 and nic.rx_frame(3) == good
    expected = [before[0], before[1] + 2, before[2] + 1]
    for _ in range(50):
        if [await nic.rd64(off) for off in mac_totals] == expected:
            break
        await nic.cycles(50)
    after = [await nic.rd64(off) for off in mac_totals]
    assert after == expected, f"MAC totals {before} -> {after}"
    assert await nic.rd(IRQ_STATUS) & IRQ_RX_DROP == 0
    # TX: the wire receiver validates the frame independently.
    out = nic.frame(300, OTHER)
    idx = await nic.send_tx(out)
    for _ in range(4000):
        await nic.cycles(20)
        if nic.wire.frames:
            break
    assert nic.wire.frames == [out]
    assert desc_status(nic.mem, TX_RING, idx) == DONE
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="needs the raw loopback")
@cocotb.test()
async def test_dma_error_responses(dut: Any) -> None:
    """SLVERR on a buffer read or write fails the descriptor it serves.

    The MAC drops the failed TX frame. The frames around both failures
    are delivered intact.
    """
    nic = await _start(dut, 6, loopback=True)
    await nic.program_rings()
    await nic.post_rx(4)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    # TX descriptor 1's buffer reads fail.
    nic.port.error_ranges.append((TX_BUF + 0x4000, TX_BUF + 0x8000))
    frames = [nic.frame(n) for n in (100, 200, 300)]
    for f in frames:
        await nic.send_tx(f)
    statuses = [await nic.wait_done(TX_RING, i) for i in range(3)]
    assert statuses == [DONE, DONE | ERR, DONE], [hex(s) for s in statuses]
    for i, f in enumerate((frames[0], frames[2])):
        assert await nic.wait_done(RX_RING, i) == DONE | len(f)
        assert nic.rx_frame(i) == f, f"RX frame {i} differs"
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FILTERED) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_DESC_ERR) == 1
    # RX descriptor 2's buffer writes fail.
    nic.port.error_ranges = [(RX_BUF + 0x8000, RX_BUF + 0xC000)]
    more = [nic.frame(n) for n in (400, 500)]
    for f in more:
        await nic.send_tx(f)
    s = await nic.wait_done(RX_RING, 2)
    assert s & (DONE | ERR) == DONE | ERR, hex(s)
    assert await nic.wait_done(RX_RING, 3) == DONE | len(more[1])
    assert nic.rx_frame(3) == more[1]
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_DESC_ERR) == 1
    assert (
        desc_status(nic.mem, TX_RING, 3) == DONE
        and desc_status(nic.mem, TX_RING, 4) == DONE
    )
    # All five status writes succeeded, including the descriptor with a failed buffer read.
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_FRAMES) == 5
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_BYTES) == sum(map(len, frames + more))
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_DESC_ERR) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_ABORTED) == 0
    nic.stop()


async def _tx_line_on_wire(dut: Any, fail: bool) -> None:
    nic = await _start(dut, seed=69, loopback=False)
    await nic.program_rings()
    await nic.wr(CTRL, CTRL_TX_EN)
    await nic.wait_carrier()
    await nic.wr(IRQ_STATUS, 0x1F)
    await nic.wr(IRQ_MASK, IRQ_TX | IRQ_DESC_ERR)

    # Keep the Ethernet header and final line intact. Only the failed AXI
    # response supplies the marker sequence.
    frame = STATION + OTHER + b"\x88\xb5" + bytes(range(82))
    marker = bytes(range(0xC0, 0xE0))
    nic.mem.write_bytes(TX_BUF, frame)
    post_desc(nic.mem, TX_RING, 0, TX_BUF, len(frame) | FIRST | LAST)
    nic.port.trace = []
    if fail:
        nic.port.error_ranges.append((TX_BUF + LINE, TX_BUF + 2 * LINE))
        nic.port.single_shot = True
        nic.port.error_rdata = int.from_bytes(marker, "little")
    await nic.wr(TX_TAIL, 1)
    status = await nic.wait_done(TX_RING, 0)
    await nic.wait_status(ST_TX_IDLE, ST_TX_IDLE)
    await nic.cycles(1000)  # Allow the MAC to drain even if it discards the frame.
    irq = await nic.rd(IRQ_STATUS)
    errors = await nic.rd64(COUNTERS + 8 * CNT_TX_DESC_ERR)
    frames = nic.wire.frames
    nic.stop()
    dut._log.info(
        "TX status=%08x IRQ_STATUS=%02x TX_DESC_ERR=%d wire=%s",
        status,
        irq,
        errors,
        [f.hex() for f in frames],
    )
    assert [(e.channel, e.addr, e.resp, e.data) for e in nic.port.trace if e.resp] == (
        [("r", TX_BUF + LINE, SLVERR, int.from_bytes(marker, "little"))] if fail else []
    )
    assert status == DONE | (ERR if fail else 0)
    assert irq == IRQ_TX | (IRQ_DESC_ERR if fail else 0)
    assert int(dut.o_irq.value) == 1 and errors == int(fail)
    assert frames == ([] if fail else [frame])


@cocotb.test()
async def test_tx_good_payload_reaches_wire(dut: Any) -> None:
    """All three lines of a successful DMA read reach the wire intact."""
    await _tx_line_on_wire(dut, fail=False)


@cocotb.test()
async def test_tx_drops_frame_on_failed_payload_read(dut: Any) -> None:
    """A failed middle line must not be transmitted as valid frame data."""
    await _tx_line_on_wire(dut, fail=True)


@cocotb.skipif(not RAW_LOOPBACK, reason="needs the raw loopback")
@cocotb.test()
async def test_reset_mid_traffic(dut: Any) -> None:
    """RESET while frames are in flight and the RX ring is empty.

    Busy clears, state returns to defaults, and the NIC works again.
    """
    nic = await _start(dut, 4, loopback=True)
    await nic.program_rings()
    await nic.post_rx(1)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    for n in (9000, 9000, 9000, 9000):
        await nic.send_tx(nic.frame(n))
    await nic.wait_done(RX_RING, 0)
    # Reset with an empty ring while frames are still arriving.
    await nic.cycles(500)
    await nic.wr(CTRL, CTRL_RESET)
    await nic.wait_status(ST_RESET_BUSY, 0, limit=100000, what="RESET done")
    assert not nic.port.pending
    assert await nic.rd(CTRL) & (CTRL_RX_EN | CTRL_TX_EN) == 0
    assert (
        await nic.rd(RX_HEAD) == 0
        and await nic.rd(TX_HEAD) == 0
        and await nic.rd(RX_BASE) == 0
    )
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == 0
    assert await nic.rd(PHY_CTRL) == 1, "PHY_CTRL survives RESET"
    await nic.wait_status(
        ST_RX_READY | ST_TX_READY, ST_RX_READY | ST_TX_READY, what="READY after RESET"
    )
    await nic.program_rings()
    await nic.post_rx(2)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    f = nic.frame(500)
    await nic.send_tx(f)
    s = await nic.wait_done(RX_RING, 0)
    assert s == DONE | 500 and nic.rx_frame(0) == f
    nic.stop()


@cocotb.test()
async def test_rx_domain_restart_replays_fifo_and_pause_configuration(dut: Any) -> None:
    """A lost RX clock clears the MAC copy; the surviving CSRs must republish it."""
    nic = await _start(dut, 194, loopback=False)
    await nic.program_rings()
    settings = ((0x014, 64), (0x01C, 3), (0x130, 20), (0x134, 4), (0x138, 0x456))
    for offset, value in settings:
        await nic.wr(offset, value)
    await nic.cycles(100)
    mac = (
        dut.gen_mac_1g.u_mac.u_cdc
        if hasattr(dut, "gen_mac_1g")
        else dut.gen_mac_10g.u_mac.u_cdc
    )

    def applied() -> tuple[int, ...]:
        return tuple(
            int(getattr(mac, name).value)
            for name in (
                "rx_limit_q",
                "cfg_ctrl",
                "cfg_high_water",
                "cfg_low_water",
                "interval_cfg_s",
            )
        )

    expected = tuple(value for _, value in settings)
    assert applied() == expected
    dut.i_rx_clk_ok.value = 0
    await nic.wait_status(ST_RX_READY, 0, what="RX clock loss")
    await nic.cycles(80)
    dut.i_rx_clk_ok.value = 1
    await nic.wait_status(ST_RX_READY, ST_RX_READY, what="RX clock return")
    await nic.cycles(100)
    assert [await nic.rd(offset) for offset, _ in settings] == list(expected)
    assert applied() == expected, (
        "RX restart lost the applied FIFO or pause configuration"
    )
    nic.stop()


@cocotb.skipif(RAW_LOOPBACK, reason="needs RAW_LOOPBACK = 0")
@cocotb.test()
async def test_unrelated_mac_clocks(dut: Any) -> None:
    """No raw loopback, with unrelated TX and RX clocks.

    No shared clock is reported, MAC_LOOPBACK selects nothing, and frames cross
    the wire both ways at once.
    """
    nic = await _start(
        dut,
        5,
        loopback=False,
        rx_ps=UNRELATED_RX_PS,
        rx_delay_ps=UNRELATED_RX_DELAY_PS,
        phy_status=0xE,
    )
    # A transceiver board reports no shared clock, and PHY_STATUS shows none
    # even when the board input claims one, since software picks MAC_LOOPBACK
    # from CLK_SHARED and this build has no raw loopback. The other bits (LOS
    # here) follow the board.
    assert await nic.rd(PHY_STATUS) == 0xE
    dut.i_phy_status.value = 0x1F
    await nic.cycles(4)
    assert await nic.rd(PHY_STATUS) == 0x1E
    dut.i_phy_status.value = 0xE
    await nic.cycles(4)
    assert await nic.rd(PHY_STATUS) == 0xE
    # PHY_CTRL still stores MAC_LOOPBACK and keeps it across RESET, but with
    # no loopback path the RESET that would apply it leaves RX on the wire.
    await nic.wr(PHY_CTRL, 1)
    await nic.reset_and_ready()
    assert await nic.rd(PHY_CTRL) == 1
    await nic.program_rings()
    await nic.post_rx(8)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_TX_EN)
    await nic.wait_carrier()
    incoming = [nic.frame(n) for n in (60, 1518, 9000, 64, 333, 1000)]
    outgoing = [nic.frame(n, OTHER) for n in (61, 9000, 20, 1514, 128, 777)]
    nic.wire.send(incoming)
    for f in outgoing:
        await nic.send_tx(f)
    for i, f in enumerate(incoming):
        s = await nic.wait_done(RX_RING, i)
        assert s == DONE | len(f), f"RX descriptor {i}: {s:#x}"
        assert nic.rx_frame(i) == f, f"RX frame {i} differs"
    for _ in range(4000):
        if len(nic.wire.frames) >= len(outgoing):
            break
        await nic.cycles(20)
    assert nic.wire.frames == [f.ljust(60, b"\0") for f in outgoing], [
        len(f) for f in nic.wire.frames
    ]
    for i in range(len(outgoing)):
        assert desc_status(nic.mem, TX_RING, i) == DONE, f"TX descriptor {i}"
    await nic.wait_status(
        ST_RX_IDLE | ST_TX_IDLE,
        ST_RX_IDLE | ST_TX_IDLE,
        what="descriptor responses",
    )
    assert await nic.rd(RX_HEAD) == len(incoming)
    assert await nic.rd(TX_HEAD) == len(outgoing)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == len(incoming)
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_FRAMES) == len(outgoing)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_BYTES) == sum(map(len, incoming))
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_BYTES) == sum(map(len, outgoing))
    nic.stop()


async def _link_after_live_reset(
    dut: Any, *, stop_clocks: bool, extra_reset: bool = True, silent: bool = False
) -> None:
    """Compare loss of clock-OK alone with loss of the actual clock edges too."""
    nic = await with_timeout(
        _start(dut, 17, False, UNRELATED_RX_PS, UNRELATED_RX_DELAY_PS, 0xE),
        100,
        "us",
    )
    engine = dut.u_engine
    edges = [0, 0]
    changes: list[int] = []
    busy_cycles = 0

    async def count_edges(index: int, clock: Clock) -> None:
        while True:
            await with_timeout(RisingEdge(clock.signal), 5, "us")
            edges[index] += 1

    async def monitor() -> None:
        nonlocal busy_cycles
        while True:
            await with_timeout(RisingEdge(dut.i_clk), 10, "ns")
            busy_cycles += int(engine.reset_busy.value)
            # IRQ_STATUS is sticky. Count pulses and their direction independently.
            if int(engine.link_change.value):
                changes.append(int(engine.u_csr.carrier_q.value))
                if changes[-1]:
                    assert int(dut.mac_ready.value) == 3, "carrier rose before READY"

    async def acknowledge() -> None:
        await nic.wr(IRQ_STATUS, IRQ_LINK)
        assert await nic.rd(IRQ_STATUS) == 0 and not int(dut.o_irq.value)
        changes.clear()

    async def live() -> None:
        await with_timeout(nic.wait_carrier(), 500, "us")
        await with_timeout(nic.cycles(64), 1, "us")
        link = await nic.rd(LINK)
        assert link == 0x1F1, f"expected clean RX lock and TX ready, LINK={link:#x}"
        assert int(dut.mac_ready.value) == 3
        dut._log.info("Live LINK=%#x MAC edges=%s changes=%s", link, edges, changes)

    tasks = [
        cocotb.start_soon(count_edges(i, clk)) for i, clk in enumerate(nic.mac_clocks)
    ]
    tasks.append(cocotb.start_soon(monitor()))
    try:
        # Exercise both possible generations of the last live acknowledgement.
        if extra_reset:
            await with_timeout(nic.reset_and_ready(), 10, "us")
        await live()
        assert min(edges) > 0, "missing live MAC edges"
        await nic.wr(IRQ_MASK, IRQ_LINK)
        await acknowledge()
        if stop_clocks:
            for clk in nic.mac_clocks:
                clk.stop()
        if not silent:
            dut.i_tx_clk_ok.value = 0
            dut.i_rx_clk_ok.value = 0
        for phase in ("clock loss", "CTRL.RESET", "i_rst"):
            before = edges.copy()
            busy_cycles = 0
            if phase == "CTRL.RESET":
                await nic.wr(CTRL, CTRL_RESET)
            elif phase == "i_rst":
                dut.i_rst.value = 1
                await with_timeout(nic.cycles(6), 100, "ns")
                dut.i_rst.value = 0
            if phase != "clock loss":
                await with_timeout(nic.wait_status(ST_RESET_BUSY, 0), 5, "us")
                assert busy_cycles, f"{phase} missed RESET_BUSY"
            await with_timeout(nic.cycles(145 if silent else 64), 2, "us")
            link = await nic.rd(LINK)
            irq = await nic.rd(IRQ_STATUS)
            assert not (
                await nic.rd(STATUS) & (ST_RESET_BUSY | ST_RX_READY | ST_TX_READY)
            )
            # Both resets clear the mask. A pending LINK must be visible on unmask.
            await nic.wr(IRQ_MASK, IRQ_LINK)
            await with_timeout(nic.cycles(4), 100, "ns")
            pin = int(dut.o_irq.value)
            delta = [n - old for n, old in zip(edges, before)]
            dut._log.info(
                "%s: MAC edges=%s busy=%d LINK=%#x IRQ_STATUS=%#x IRQ=%d changes=%s",
                phase,
                delta,
                busy_cycles,
                link,
                irq,
                pin,
                changes,
            )
            assert all((n == 0) == stop_clocks for n in delta), "MAC clock coverage"
            assert int(dut.i_tx_clk_ok.value) == int(dut.i_rx_clk_ok.value) == silent
            assert link & (LINK_CARRIER | 0xC0) == 0
            assert changes == ([0] if phase == "clock loss" else []), phase
            assert irq == (IRQ_LINK if changes else 0) and pin == bool(changes)
            await acknowledge()

        before = edges.copy()
        if stop_clocks:
            for clk in nic.mac_clocks:
                clk.start()
        dut.i_tx_clk_ok.value = 1
        dut.i_rx_clk_ok.value = 1
        await with_timeout(
            nic.wait_status(ST_RX_READY | ST_TX_READY, ST_RX_READY | ST_TX_READY),
            10,
            "us",
        )
        await live()
        assert all(n > old for n, old in zip(edges, before)), "MAC clock restart"
        assert changes == [1]
        assert await nic.rd(IRQ_STATUS) == IRQ_LINK and int(dut.o_irq.value)
        await acknowledge()
    finally:
        # The MAC clocks may still be stopped if an assertion failed.
        for task in tasks:
            task.cancel()
        for task in tasks:
            await task.complete
        nic.stop()


@cocotb.skipif(RAW_LOOPBACK, reason="needs RAW_LOOPBACK = 0")
@cocotb.test(timeout_time=1200, timeout_unit="us")
async def test_clock_ok_low_link_after_live_reset(dut: Any) -> None:
    """Keep both MAC clocks running while their clock-OK inputs are low."""
    await _link_after_live_reset(dut, stop_clocks=False)


@cocotb.skipif(RAW_LOOPBACK, reason="needs RAW_LOOPBACK = 0")
@cocotb.test(timeout_time=1200, timeout_unit="us")
async def test_no_clock_link_after_live_reset(dut: Any) -> None:
    """Reset a live NIC twice with both MAC clocks stopped, then restore link."""
    await _link_after_live_reset(dut, stop_clocks=True)


@cocotb.skipif(RAW_LOOPBACK, reason="needs RAW_LOOPBACK = 0")
@cocotb.test(timeout_time=1200, timeout_unit="us")
async def test_no_clock_link_from_startup(dut: Any) -> None:
    """The pre-reset startup acknowledgement cannot release a new request."""
    await _link_after_live_reset(dut, stop_clocks=True, extra_reset=False)


@cocotb.skipif(RAW_LOOPBACK, reason="needs independent clocks")
@cocotb.test(timeout_time=1200, timeout_unit="us")
async def silent_clock_loss(dut: Any) -> None:
    """Drop carrier and interrupt on parked clocks with both pins still high."""
    await _link_after_live_reset(dut, stop_clocks=True, silent=True)


@cocotb.test()
async def test_reject_with_full_tx_fifo(dut: Any) -> None:
    """Use PAUSE to fill the TX FIFO and follow a rejected frame through the MAC.

    Sample the engine's offer at the CDC slave's AXI4-Stream inputs. The
    former beat code 7 is TKEEP=0xFF with TLAST low. The closing code 8
    is TKEEP=0x01 with TLAST high, and TUSER carries the abort bit.
    The checksum request is still on i_tx_csum. The MAC drop pulse
    enters the CDC at i_tx_drop.
    """
    from cocotb_tests.nic.test_nic_pause import CTRL_RX, pause_frame

    nic = await _start(dut, 101, loopback=False)
    await nic.program_rings()
    await nic.wr(PAUSE_CTRL, CTRL_RX)
    await nic.wr(CTRL, CTRL_TX_EN | CTRL_RX_EN)
    await nic.wait_carrier()
    mac = (
        dut.gen_mac_1g.u_mac.u_cdc
        if hasattr(dut, "gen_mac_1g")
        else dut.gen_mac_10g.u_mac.u_cdc
    )
    fifo = mac.u_tx_fifo
    nic.wire.send([pause_frame(0xFFFF)])
    for _ in range(4000):
        await RisingEdge(dut.i_tx_clk)
        if int(mac.tx_paused.value):
            break
    assert int(mac.tx_paused.value)

    # The read-side skid prefetches two entries while PAUSE blocks the drain.
    limit = int(fifo.stop_at.value)
    partial = nic.frame(8 * (limit + 2 + 1))
    await nic.send_tx(partial, FIRST)
    last_word = int.from_bytes(partial[-8:], "little")
    for _ in range(20000):
        await RisingEdge(dut.i_clk)
        if int(mac.s_axis_tx_tvalid.value) and not int(mac.s_axis_tx_tready.value):
            break
    assert int(fifo.o_occupancy.value) == limit
    assert int(mac.tx_paused.value) and not int(mac.s_axis_tx_tready.value)

    async def check_fifo_offer() -> None:
        accepted = False
        for _ in range(20000):
            await RisingEdge(dut.i_clk)
            if not accepted:
                assert int(mac.s_axis_tx_tvalid.value), "withdrew the stalled data beat"
                assert int(mac.s_axis_tx_tdata.value) == last_word
                assert int(mac.s_axis_tx_tkeep.value) == 0xFF
                assert not int(mac.s_axis_tx_tlast.value)
                assert int(mac.i_tx_csum.value) == 0 and not int(
                    mac.s_axis_tx_tuser.value
                )
                accepted = bool(mac.s_axis_tx_tready.value)
                if accepted:
                    dut._log.info("TX FIFO accepted held data %016x", last_word)
            elif int(mac.s_axis_tx_tvalid.value) and int(mac.s_axis_tx_tready.value):
                assert int(mac.s_axis_tx_tuser.value)
                assert (
                    int(mac.s_axis_tx_tlast.value)
                    and int(mac.s_axis_tx_tkeep.value) == 0x01
                )
                dut._log.info("TX FIFO accepted closing abort")
                return
        raise AssertionError("TX FIFO did not accept held data followed by abort")

    async def check_mac_drop() -> None:
        data = bytearray()
        closed = False
        for _ in range(20000):
            await RisingEdge(dut.i_tx_clk)
            if int(mac.t_valid.value) and int(mac.t_ready.value):
                word = int(mac.t_word.value)
                code = (word >> 64) & 15
                assert not closed
                if word >> 83:
                    assert code == 8 and data == partial
                    closed = True
                else:
                    assert code == 7
                    data.extend((word & ((1 << 64) - 1)).to_bytes(8, "little"))
            if int(mac.i_tx_drop.value):
                assert closed
                dut._log.info("MAC dropped %d data bytes followed by abort", len(data))
                return
        raise AssertionError("MAC never dropped the aborted frame")

    dut._log.info("TX FIFO reached its RAM limit of %d with the drain paused", limit)
    core_check = cocotb.start_soon(check_fifo_offer())
    mac_check = cocotb.start_soon(check_mac_drop())
    post_desc(nic.mem, TX_RING, 1, 0x1000, LAST | 8)
    nic.tx_posted += 1
    await nic.wr(TX_TAIL, nic.tx_posted)
    assert await nic.wait_done(TX_RING, 1) == DONE | ERR | ABORT
    assert desc_status(nic.mem, TX_RING, 0) == DONE
    await nic.cycles(64)
    assert int(mac.tx_paused.value) and int(fifo.o_occupancy.value) == limit
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_MAC_DROP) == 0
    nic.wire.send([pause_frame(0)])
    await core_check
    await mac_check
    await nic.cycles(1200)
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_MAC_DROP) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_ABORTED) == 1
    assert not nic.wire.frames and nic.wire.receiver.active is None

    good = nic.frame(80)
    index = await nic.send_tx(good)
    assert await nic.wait_done(TX_RING, index) == DONE
    await nic.cycles(1200)
    assert nic.wire.frames == [good] and nic.wire.receiver.active is None
    assert await nic.rd64(COUNTERS + 8 * CNT_TX_MAC_DROP) == 1
    dut._log.info(
        "TX_MAC_DROP 0 -> 1, TX_ABORTED 1, wire captured only the 80-byte successor"
    )
    nic.stop()


@cocotb.test(timeout_time=50, timeout_unit="us")
@cocotb.parametrize(old_da=[True, False])
async def test_pause_station_change_dma(dut: Any, old_da: bool) -> None:
    """Compare the wire counter with marked DMA packets across a live MAC write."""
    nic = await _start(dut, 47, loopback=False)
    await nic.program_rings()
    await nic.wr(RX_FIFO_LIMIT, 16)
    await nic.wr(PAUSE_CTRL, 1)
    await nic.cycles(64)
    await nic.wr(CTRL, CTRL_RX_EN | CTRL_PROMISC)
    assert await nic.rd(CTRL) == CTRL_RX_EN | CTRL_PROMISC
    await nic.wait_carrier(limit=4096)
    case = StationChange(dut.gen_mac_10g.u_mac, old_da)
    nic.wire.send(case.before)
    await case.wait_stall()
    nic.wire.send([case.target])
    await case.wait_target()
    await nic.wr(MAC_LO, int.from_bytes(case.new[:4], "little"))
    await nic.wr(MAC_HI, int.from_bytes(case.new[4:], "little"))
    await case.wait_change()
    count = await nic.rd64(COUNTERS + 8 * 18)
    nic.wire.send([case.after])
    await nic.post_rx(6)
    received = []
    for index in range(5):
        status = await nic.wait_done(RX_RING, index, limit=2048)
        frame = nic.rx_frame(index)
        assert status == DONE | len(frame)
        received.append(frame)
        if frame == case.after:
            break
    await nic.cycles(128)
    assert await nic.rd(RX_HEAD) == len(received)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_OVERFLOW) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FILTERED) == 0
    assert await nic.rd64(COUNTERS + 8 * 18) == count
    nic.stop()
    case.check(received, count)


@cocotb.skipif(
    not _has_mac_ready_override(),
    reason="nic_top_rx_fifo provides the MAC READY override",
)
@cocotb.test(timeout_time=30, timeout_unit="us")
async def test_pause_mac_lo_write(dut: Any) -> None:
    """Hold PAUSE beat zero through one AXI-Lite MAC_LO write and TX capture."""
    nic = await _start(dut, 52, loopback=False)
    await nic.wr(PAUSE_INTERVAL, 0x1234)
    await nic.wr(PAUSE_HIGH_WATER, 8)
    await nic.wr(PAUSE_CTRL, 2)
    await nic.wait_carrier()
    await nic.cycles(100)
    mac = dut.gen_mac_10g.u_mac
    cdc = mac.u_cdc
    ready = mac.u_mac.mac_tx.s_axis_tready
    ready.value = Force(0)
    try:
        nic.wire.send([nic.frame(144)])
        await RisingEdge(cdc.t_valid)
        await FallingEdge(dut.i_tx_clk)
        first = int(cdc.o_mac_tx_tdata.value)
        assert first == int.from_bytes(PAUSE_DA + STATION[:2], "little")
        new_lo = bytes.fromhex("06 aa bb cc")
        await nic.wr(MAC_LO, int.from_bytes(new_lo, "little"))
        await nic.cycles(64)
        assert int(cdc.mac_tx_s.value) == int.from_bytes(new_lo + STATION[4:], "little")
        assert int(cdc.t_valid.value) and not int(cdc.t_ready.value)
        assert int(cdc.o_mac_tx_tdata.value) == first
    finally:
        await FallingEdge(dut.i_tx_clk)
        ready.value = Release()
    await nic.cycles(256)
    nic.stop()
    assert len(nic.wire.frames) == 1
    _check_pause_body(nic.wire.frames[0], 0x1234)


@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_pause_enable_while_limit_busy(dut: Any) -> None:
    """Coalesce HIGH_WATER and PAUSE_CTRL behind an outstanding RX_FIFO_LIMIT."""
    # Slow RX enough to complete both AXI-Lite writes before the first capture.
    nic = await _start(dut, 51, loopback=False, rx_ps=24000)
    await nic.program_rings()
    await nic.wr(PAUSE_HIGH_WATER, 8)
    await nic.wr(PAUSE_LOW_WATER, 4)
    await nic.wait_carrier()
    await nic.cycles(160)
    cdc = dut.gen_mac_10g.u_mac.u_cdc
    assert int(cdc.high_water_eff_q.value) == 8
    assert int(cdc.low_water_eff_q.value) == 4
    assert int(cdc.cfg_ctrl.value) == 0
    frames = [nic.frame(144), nic.frame(128)]
    nic.wire.send(frames[:1])
    await nic.cycles(512)
    assert int(cdc.rx_occupancy.value) == 16
    assert not int(cdc.want_pause.value)
    messages = []

    async def observe() -> None:
        while True:
            await RisingEdge(dut.i_rx_clk)
            if int(cdc.rx_limit_msg_valid.value):
                await ReadOnly()
                messages.append(
                    tuple(
                        int(s.value)
                        for s in (
                            cdc.rx_limit_q,
                            cdc.cfg_high_water,
                            cdc.cfg_low_water,
                            cdc.cfg_ctrl,
                        )
                    )
                )

    monitor = cocotb.start_soon(observe())
    await nic.wr(RX_FIFO_LIMIT, 512)
    await nic.wr(PAUSE_HIGH_WATER, 32)
    assert int(cdc.o_rx_fifo_limit_busy.value)
    await nic.wr(PAUSE_CTRL, 2)
    assert int(cdc.o_rx_fifo_limit_busy.value) and not messages
    await nic.cycles(384)
    monitor.cancel()
    assert messages == [(512, 8, 4, 0), (512, 32, 4, 2)]
    assert int(cdc.rx_occupancy.value) == 16
    dut._log.info(
        "RX messages %s, at 16 words want_pause=%d frames=%d",
        messages,
        int(cdc.want_pause.value),
        len(nic.wire.frames),
    )
    assert not int(cdc.want_pause.value) and not nic.wire.frames
    nic.wire.send(frames[1:])
    await nic.cycles(512)
    assert int(cdc.rx_occupancy.value) == 32 and int(cdc.want_pause.value)
    assert len(nic.wire.frames) == 1
    _check_pause_body(nic.wire.frames[0], 0xFFFF)
    await nic.post_rx(2)
    await nic.wr(CTRL, CTRL_RX_EN)
    for index, frame in enumerate(frames):
        assert await nic.wait_done(RX_RING, index) == DONE | len(frame)
        assert nic.rx_frame(index) == frame
    await nic.cycles(256)
    assert not int(cdc.want_pause.value) and len(nic.wire.frames) == 2
    _check_pause_body(nic.wire.frames[1], 0)
    nic.stop()


@cocotb.skipif(RAW_LOOPBACK, reason="needs independent clocks")
@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_rx_truncation_desc_err_and_config_busy_refusal(dut: Any) -> None:
    """Check RX_EN refusal, TRUNC and ERR accounting and IRQ_RX_DROP."""
    nic = await _start(dut, 71, loopback=False, rx_ps=24000, phy_status=0xE)
    await nic.program_rings()
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(IRQ_STATUS, 0x1F)
    # Slow RX clock keeps the RX_FIFO_LIMIT mailbox busy across the CTRL write.
    await nic.wr(RX_FIFO_LIMIT, 64)
    cdc = dut.gen_mac_10g.u_mac.u_cdc
    for _ in range(8):
        if int(cdc.o_rx_fifo_limit_busy.value):
            break
        await nic.cycles(1)
    else:
        raise AssertionError("RX_FIFO_LIMIT transfer never became busy")
    await nic.wr(CTRL, CTRL_RX_EN)
    assert int(cdc.o_rx_fifo_limit_busy.value)
    assert await nic.rd(CTRL) & CTRL_RX_EN == 0
    assert await nic.rd(STATUS) & ST_RX_CONFIG_ERR
    assert await nic.rd(IRQ_STATUS) & IRQ_DESC_ERR
    # Wait for crossing to complete, then RX_EN succeeds and clears CONFIG_ERR.
    await nic.cycles(256)
    await nic.wr(IRQ_STATUS, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN)
    await nic.cycles(4)
    assert await nic.rd(CTRL) & CTRL_RX_EN == CTRL_RX_EN
    assert await nic.rd(STATUS) & ST_RX_CONFIG_ERR == 0
    await nic.wait_carrier()

    # Desc 0: short buffer (80 B) receives a 200 B frame -> TRUNC only.
    buf0, buf1, buf2, buf3 = (RX_BUF + 0x4000 * i for i in range(4))
    post_desc(nic.mem, RX_RING, 0, buf0, 80)
    await nic.wr(RX_TAIL, 1)
    f0 = nic.frame(200, STATION)
    nic.wire.send([f0])
    s0 = await nic.wait_done(RX_RING, 0)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="desc 0 idle")
    assert s0 == DONE | TRUNC | 200, hex(s0)
    assert nic.mem.read_bytes(buf0, 80) == f0[:80]
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_TRUNCATED) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_BYTES) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_DESC_ERR) == 0
    irq0 = await nic.rd(IRQ_STATUS)
    assert irq0 & IRQ_RX and not (irq0 & (IRQ_RX_DROP | IRQ_DESC_ERR))

    # Desc 1: buf_len=0 -> ERR, CntRxDescErr++, IRQ_RX_DROP + IRQ_DESC_ERR.
    await nic.wr(IRQ_STATUS, 0x1F)
    post_desc(nic.mem, RX_RING, 1, buf1, 0)
    await nic.wr(RX_TAIL, 2)
    nic.wire.send([nic.frame(90, STATION)])
    s1 = await nic.wait_done(RX_RING, 1)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="desc 1 idle")
    assert s1 == DONE | ERR | 90, hex(s1)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_DESC_ERR) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_TRUNCATED) == 1
    assert await nic.rd(IRQ_STATUS) & (IRQ_RX_DROP | IRQ_DESC_ERR) == (
        IRQ_RX_DROP | IRQ_DESC_ERR
    )

    # Desc 2: DMA failure sets ERR alongside TRUNC and counts as a descriptor error.
    await nic.wr(IRQ_STATUS, 0x1F)
    nic.port.error_ranges.append((buf2, buf2 + 128))
    post_desc(nic.mem, RX_RING, 2, buf2, 80)
    await nic.wr(RX_TAIL, 3)
    nic.wire.send([nic.frame(200, STATION)])
    s2 = await nic.wait_done(RX_RING, 2)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="desc 2 idle")
    assert s2 == DONE | ERR | TRUNC | 200, hex(s2)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_DESC_ERR) == 2
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_TRUNCATED) == 1
    assert await nic.rd(IRQ_STATUS) & (IRQ_RX_DROP | IRQ_DESC_ERR) == (
        IRQ_RX_DROP | IRQ_DESC_ERR
    )
    nic.port.error_ranges.clear()

    # Desc 3: normal buffer recovers cleanly.
    await nic.wr(IRQ_STATUS, 0x1F)
    post_desc(nic.mem, RX_RING, 3, buf3, 2048)
    await nic.wr(RX_TAIL, 4)
    f3 = nic.frame(120, STATION)
    nic.wire.send([f3])
    s3 = await nic.wait_done(RX_RING, 3)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="desc 3 idle")
    assert s3 == DONE | 120, hex(s3)
    assert nic.mem.read_bytes(buf3, 120) == f3
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_BYTES) == 120
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_TRUNCATED) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_DESC_ERR) == 2
    assert not (await nic.rd(IRQ_STATUS) & IRQ_RX_DROP)
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="runs in the RAW_LOOPBACK = 1 build")
@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_rx_overflow_irq_drop_and_wrap_recovery(dut: Any) -> None:
    """Starved RX overflow raises IRQ_RX_DROP; refilling across ring wrap conserves frames."""
    nic = await _start(dut, 72, loopback=False)
    ring_size = 4
    await nic.wr(RX_BASE, RX_RING)
    await nic.wr(RX_SIZE, 2)  # 4-entry ring
    await nic.wr(TX_BASE, TX_RING)
    await nic.wr(TX_SIZE, TX_SIZE_LOG2)
    await nic.wr(RX_FIFO_LIMIT, 16)
    await nic.cycles(40)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(IRQ_STATUS, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN)
    assert await nic.rd(CTRL) & CTRL_RX_EN
    await nic.wait_carrier()

    # 36 x 1400 B (~50 KiB) exceeds the 32 KiB MAC RX store-and-forward buffer
    # plus RX_FIFO_LIMIT, forcing descriptor-starved overflows while leaving a
    # multi-wrap backlog of surviving frames to drain.
    sent = [STATION + bytes([i]) + nic.frame(1400, STATION)[7:] for i in range(36)]
    nic.wire.send(sent)
    for _ in range(400):
        if not nic.wire.words:
            break
        await nic.cycles(100)
    else:
        raise AssertionError("overflow burst did not finish")
    await nic.cycles(160)
    overflow = await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_OVERFLOW)
    no_desc = await nic.rd64(
        COUNTERS_EXT + 8 * (CNT_RX_MAC_OVERFLOW_NO_DESC - NUM_BASE_COUNTERS)
    )
    assert overflow > 0 and no_desc == overflow
    assert await nic.rd(IRQ_STATUS) & IRQ_RX_DROP, "overflow did not raise IRQ_RX_DROP"
    await nic.wr(IRQ_STATUS, IRQ_RX_DROP)

    # Drain every surviving queued frame by refilling across ring wraps.
    delivered: list[bytes] = []
    tail = head = 0
    while True:
        status_reg = await nic.rd(STATUS)
        if (
            status_reg & (ST_RX_FIFO_EMPTY | ST_RX_IDLE)
            == (ST_RX_FIFO_EMPTY | ST_RX_IDLE)
            and head == tail
        ):
            break
        if (tail - head) % ring_size < ring_size - 1:
            buf = RX_BUF + (tail % ring_size) * 0x4000
            post_desc(nic.mem, RX_RING, tail % ring_size, buf, 2048)
            tail = (tail + 1) % ring_size
            await nic.wr(RX_TAIL, tail)
        for _ in range(200):
            s = desc_status(nic.mem, RX_RING, head % ring_size)
            if s & DONE:
                buf = RX_BUF + (head % ring_size) * 0x4000
                assert s == DONE | 1400, hex(s)
                delivered.append(nic.mem.read_bytes(buf, s & 0xFFFF))
                head = (head + 1) % ring_size
                break
            if (await nic.rd(STATUS)) & (ST_RX_FIFO_EMPTY | ST_RX_IDLE) == (
                ST_RX_FIFO_EMPTY | ST_RX_IDLE
            ):
                break
            await nic.cycles(10)
    assert len(delivered) + overflow == len(sent), (len(delivered), overflow, len(sent))
    assert len(delivered) >= 2 * ring_size
    indices = [sent.index(frame) for frame in delivered]
    assert indices == sorted(set(indices)), indices
    # Follow-on frames across another ring wrap arrive with zero new drops.
    await nic.wr(IRQ_STATUS, 0x1F)
    fresh = [
        STATION + bytes([0x80 + i]) + nic.frame(121, STATION)[6:] for i in range(6)
    ]
    for frame in fresh:
        if (tail - head) % ring_size == 0:
            buf = RX_BUF + (tail % ring_size) * 0x4000
            post_desc(nic.mem, RX_RING, tail % ring_size, buf, 2048)
            tail = (tail + 1) % ring_size
            await nic.wr(RX_TAIL, tail)
        nic.wire.send([frame])
        s = await nic.wait_done(RX_RING, head % ring_size)
        buf = RX_BUF + (head % ring_size) * 0x4000
        assert s == DONE | len(frame) and nic.mem.read_bytes(buf, len(frame)) == frame
        head = (head + 1) % ring_size
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="wrap recovery idle")
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_OVERFLOW) == overflow
    assert not (await nic.rd(IRQ_STATUS) & IRQ_RX_DROP)
    nic.stop()


@cocotb.skipif(not RAW_LOOPBACK, reason="runs in the RAW_LOOPBACK = 1 build")
@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_rx_pcs_bad_blocks_and_damaged_frames(dut: Any) -> None:
    """Count PCS bad blocks and damaged wire frames through nic_top without corrupting RX."""
    nic = await _start(dut, 73, loopback=False)
    await nic.program_rings()
    await nic.post_rx(4)
    await nic.wr(IRQ_MASK, 0x1F)
    await nic.wr(IRQ_STATUS, 0x1F)
    await nic.wr(CTRL, CTRL_RX_EN)
    await nic.wait_carrier()

    # Wait until the wire has fed enough clean idles for a fresh lock window.
    await nic.cycles(64)
    # Three PCS bad blocks spaced apart so block lock stays up: invalid sync
    # headers 2'b00 and 2'b11, and a control block (header 2'b01) with
    # reserved block type 0x00.
    idle_payload, idle_hdr, _ = encode_reference([7] * 8, 0xFF)
    for bad_payload, bad_hdr in (
        (idle_payload, 0b00),
        (idle_payload, 0b11),
        (0x00, 0b01),
    ):
        nic.wire.raw_blocks.append((bad_payload, bad_hdr))
        for _ in range(8):
            nic.wire.raw_blocks.append((idle_payload, idle_hdr))
    while nic.wire.raw_blocks:
        await nic.cycles(20)
    await nic.cycles(120)
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_PCS_BAD_BLOCK) == 3
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_BAD_FRAME) == 0

    # Five damaged wire frames (none a bad-FCS case):
    # 1. Overlength 9217B frame (valid CRC).
    nic.wire.words.extend(frame_words(nic.frame(9217, STATION)))
    # 2. Tiny 0B runt (/S/ 55*6 D5 /T/).
    nic.wire.words.extend(
        pack_symbols(
            [(0xFB, 1)] + [(0x55, 0)] * 6 + [(0xD5, 0), (0xFD, 1)] + [(0x07, 1)] * 15
        )
    )
    # 3. Mid-frame /E/ control block (8x 0xFE, valid 64b/66b error block).
    err_words = list(frame_words(nic.frame(76, STATION)))
    err_words[4] = (0xFEFEFEFEFEFEFEFE, 0xFF)
    nic.wire.words.extend(err_words)
    # 4. Bad SFD (0xD4 instead of 0xD5).
    bad_sfd = frame_symbols(nic.frame(80, STATION))
    bad_sfd[7] = (0xD4, 0)
    nic.wire.words.extend(pack_symbols(bad_sfd))
    # 5. Missing /T/ (76B frame + 4B FCS ends on a word boundary; drop /T/ into IDLE).
    unterm_words = list(frame_words(nic.frame(76, STATION)))
    t_word_idx = next(
        i for i, (d, c) in enumerate(unterm_words) if c and ((d & 0xFF) == 0xFD)
    )
    nic.wire.words.extend(unterm_words[:t_word_idx] + [nic.wire.IDLE] * 4)

    good = nic.frame(128, STATION)
    nic.wire.send([good])
    s = await nic.wait_done(RX_RING, 0)
    await nic.wait_status(ST_RX_IDLE, ST_RX_IDLE, what="good frame idle")
    assert s == DONE | 128 and nic.rx_frame(0) == good
    # 3 injected PCS bad blocks + 2 Clause 49 sequence errors (mid-frame /E/
    # and unterminated D->IDLE without /T/).
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_PCS_BAD_BLOCK) == 5
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_BAD_FRAME) == 5
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_BAD_FCS) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_MAC_OVERFLOW) == 0
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_FRAMES) == 1
    assert await nic.rd64(COUNTERS + 8 * CNT_RX_BYTES) == 128
    assert not (await nic.rd(IRQ_STATUS) & IRQ_RX_DROP)
    nic.stop()
