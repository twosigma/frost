#    Copyright 2026 John Goodacre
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

#    Copyright 2026 John Goodacre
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

"""IEEE 802.3x flow control in nic_mac_1g and nic_mac_10g across the GMII and 10GBASE-R paths.

Check PAUSE consumption, counting, timers and threshold-driven requests on both
builds. Measure GMII and XGMII frame boundaries separately from FIFO admission,
timer reloads and MAC handshakes. The 10G peer also checks the raw 64b/66b stream.
"""

import zlib
from collections import deque
from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Release
from cocotb.triggers import (
    ClockCycles,
    Event,
    FallingEdge,
    RisingEdge,
    Timer,
    with_timeout,
)
from cocotb.utils import get_sim_time

from net10g.test_integration import WireReceiver, frame_words
from net10g.test_codec import encode_reference
from net10g.test_scrambler import SerialReference

STATION = bytes([0x02, 0x11, 0x22, 0x33, 0x44, 0x55])
OTHER = bytes([0x02, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE])
PAUSE_DA = bytes([0x01, 0x80, 0xC2, 0x00, 0x00, 0x01])
OVERFLOW, RX_PAUSE, TX_PAUSE, TX_PAUSED = 0, 8, 9, 10
CTRL_RX, CTRL_TX = 1, 2


def _gmii() -> bool:
    return hasattr(getattr(cocotb, "top", None), "o_gmii_txd")


def pause_frame(
    quanta: int, da: bytes = PAUSE_DA, opcode: int = 1, ethertype: int = 0x8808
) -> bytes:
    """Build a MAC control frame body (without FCS), padded to 60 bytes."""
    body = da + OTHER + ethertype.to_bytes(2, "big") + opcode.to_bytes(2, "big")
    return (body + quanta.to_bytes(2, "big")).ljust(60, b"\0")


def data_frame(length: int, tag: int, da: bytes = STATION) -> bytes:
    """Build a data frame body of the given length."""
    return da + OTHER + bytes((tag + i) & 0xFF for i in range(length - 12))


class Link:
    """The wire: frames in toward the DUT, timestamped frames out of it."""

    def __init__(self, dut: Any) -> None:
        """Start the wire coroutines for the build under test."""
        self.dut = dut
        self.tx_log: list[tuple[float, bytes]] = []  # (end time ns, body without FCS)
        self.gmii = _gmii()
        self.period = 1
        self.trace: WireTrace | None = None
        if self.gmii:
            self.symbols: deque[int] = deque()
            cocotb.start_soon(self._gmii_wire())
        else:
            self.words: deque[tuple[int, int]] = deque()
            self.incoming: deque[int] = deque()
            self._scrambler = SerialReference()
            self._reservoir = 0
            self._count = 0
            self._receiver = WireReceiver()
            self._streaming = False
            cocotb.start_soon(self._feed())
            cocotb.start_soon(self._collect())

    # ---- toward the DUT -----------------------------------------------------------------
    def send(self, body: bytes) -> None:
        """Queue a frame (without FCS; padded to 60 bytes) for the DUT's receiver."""
        if self.gmii:
            padded = body.ljust(60, b"\0")
            wire = (
                b"\x55" * 7
                + b"\xd5"
                + padded
                + zlib.crc32(padded).to_bytes(4, "little")
            )
            self.symbols.extend(b | 0x100 for b in wire)
            self.symbols.extend([0] * 12)
        else:
            self.words.extend(frame_words(body))

    def idle(self) -> bool:
        """Return whether every queued frame has been sent."""
        return not (self.symbols if self.gmii else self.words)

    async def _gmii_wire(self) -> None:
        dut = self.dut
        frame = bytearray()
        while True:
            await FallingEdge(dut.i_rx_clk)
            symbol = self.symbols.popleft() if self.symbols else 0
            dut.i_gmii_rx_clk_en.value = 1
            dut.i_gmii_rxd.value = symbol & 0xFF
            dut.i_gmii_rx_dv.value = (symbol >> 8) & 1
            dut.i_gmii_rx_er.value = (symbol >> 9) & 1
            await RisingEdge(dut.i_rx_clk)
            if self.trace:
                self.trace.gmii_byte(bool(symbol & 0x100), bool(dut.o_gmii_tx_en.value))
            assert not int(dut.o_gmii_tx_er.value), "unexpected GMII transmit error"
            if int(dut.o_gmii_tx_en.value):
                frame.append(int(dut.o_gmii_txd.value))
            elif frame:
                assert frame[:8] == b"\x55" * 7 + b"\xd5"
                body, fcs = bytes(frame[8:-4]), bytes(frame[-4:])
                assert zlib.crc32(body) == int.from_bytes(fcs, "little")
                self.tx_log.append((get_sim_time("ns"), body))
                frame.clear()
            if self.period > 1:
                # Hold both peers between 125 MHz enable pulses.
                await FallingEdge(dut.i_rx_clk)
                dut.i_gmii_rx_clk_en.value = 0
                await Timer(8 * (self.period - 2) + 4, unit="ns")

    IDLE = (0x0707070707070707, 0xFF)

    def _encode_next(self) -> None:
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
                    self._receiver = WireReceiver()
                    self._streaming = True
                self._receiver.word(int(dut.o_tx_raw_data.value))
                if self._receiver.frames:
                    for body in self._receiver.frames:
                        self.tx_log.append((get_sim_time("ns"), body))
                    self._receiver.frames = []
            else:
                self._streaming = False


class Bench:
    """Clocks, reset, the core-side reader and writer, and the configuration bus."""

    def __init__(self, dut: Any) -> None:
        """Bind the DUT."""
        self.dut = dut
        self.ready = True
        self.received: list[bytes] = []
        self.depth = int(dut.RX_FIFO_DEPTH.value)
        self.tx_pending = Event()
        self.hold_tail: Event | None = None
        self.link: Link
        self.tx_queue: deque[tuple[bytes, bool, int]] = deque()

    async def start(
        self,
        tx_ps: int | None = None,
        rx_ps: int | None = None,
        *,
        read_rx: bool = True,
        core_ps: int = 6000,
    ) -> None:
        """Start."""
        dut = self.dut
        init: dict[str, int] = {
            "i_rst": 1,
            "i_soft_rst": 0,
            "i_restart": 0,
            "i_tx_clk_ok": 1,
            "i_rx_clk_ok": 1,
            "i_mac_loopback": 0,
            "s_axis_tx_tvalid": 0,
            "s_axis_tx_tdata": 0,
            "s_axis_tx_tkeep": 0,
            "s_axis_tx_tlast": 0,
            "s_axis_tx_tuser": 0,
            "i_tx_csum": 0,
            "m_axis_rx_tready": 0,
            "i_rx_signal_ok": 1,
            "i_rx_fifo_limit": 512,
            "i_rx_fifo_limit_wr": 0,
            "i_rx_desc_starved": 0,
            "i_station_mac": int.from_bytes(STATION, "little"),
            "i_pause_ctrl": 0,
            "i_pause_high_water": 0,
            "i_pause_low_water": 0,
            "i_pause_interval": 0xFFFF,
        }
        if _gmii():
            init.update(
                {
                    "i_gmii_rxd": 0,
                    "i_gmii_rx_dv": 0,
                    "i_gmii_rx_er": 0,
                    "i_gmii_rx_clk_en": 1,
                    "i_pcs_status": 0,
                }
            )
        else:
            init.update({"i_rx_raw_data": 0, "i_rx_raw_valid": 1})
        for name, value in init.items():
            getattr(dut, name).value = value
        # The raw PMA clock carries encoded bits; the PCS advances 32 of every 33 cycles.
        mac_ps = 8000 if _gmii() else 6206
        tx_ps, rx_ps = tx_ps or mac_ps, rx_ps or mac_ps
        Clock(dut.i_clk, core_ps, unit="ps").start()
        Clock(dut.i_tx_clk, tx_ps, unit="ps").start()
        Clock(dut.i_rx_clk, rx_ps, unit="ps").start()
        # Each MAC domain samples the core reset on its own clock. Hold it for four
        # clocks of the slower one, so both MACs are in reset before the wire is read.
        await ClockCycles(dut.i_clk, max(20, -(-4 * max(tx_ps, rx_ps) // core_ps)))
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = 0
        self.link = Link(dut)
        await FallingEdge(dut.i_clk)
        dut.i_restart.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_restart.value = 0
        for _ in range(4000):
            if int(dut.o_ready.value) == 3:
                break
            await ClockCycles(dut.i_clk, 1)
        else:
            raise AssertionError(
                f"MAC domains did not become ready: o_ready={int(dut.o_ready.value)} "
                f"o_link={hex(int(dut.o_link.value))}"
            )
        if read_rx:
            cocotb.start_soon(self._reader())
        self.tx_task = cocotb.start_soon(self._tx_feeder())
        # Block lock (bit 0) and tx_link_ready (bit 4) take a while on 64b/66b.
        for _ in range(4000):
            if (int(dut.o_link.value) & 0x11) == 0x11:
                break
            await ClockCycles(dut.i_clk, 1)
        else:
            raise AssertionError(
                f"RX lock or TX link missing: o_link={int(dut.o_link.value):#x}"
            )
        await ClockCycles(dut.i_clk, 200)

    async def _reader(self) -> None:
        dut = self.dut
        frame = bytearray()
        while True:
            await FallingEdge(dut.i_clk)
            ready = self.ready
            dut.m_axis_rx_tready.value = int(ready)
            await RisingEdge(dut.i_clk)
            if ready and int(dut.m_axis_rx_tvalid.value):
                nbytes = int(dut.m_axis_rx_tkeep.value).bit_count()
                data = int(dut.m_axis_rx_tdata.value).to_bytes(8, "little")
                frame.extend(data[:nbytes])
                if int(dut.m_axis_rx_tlast.value):
                    self.received.append(bytes(frame))
                    frame.clear()

    async def configure(
        self,
        ctrl: int,
        high_water: int = 0,
        low_water: int = 0,
        interval: int = 0xFFFF,
        limit: int = 512,
    ) -> None:
        """Configure."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        dut.i_pause_ctrl.value = ctrl
        dut.i_pause_high_water.value = high_water
        dut.i_pause_low_water.value = low_water
        dut.i_pause_interval.value = interval
        dut.i_rx_fifo_limit.value = limit
        dut.i_rx_fifo_limit_wr.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_rx_fifo_limit_wr.value = 0
        await ClockCycles(dut.i_clk, 2)
        for _ in range(400):
            if not int(dut.o_rx_fifo_limit_busy.value):
                break
            await ClockCycles(dut.i_clk, 1)
        else:
            raise AssertionError("the configuration crossing never completed")
        await ClockCycles(dut.i_clk, 20)

    def send_tx(self, body: bytes, abort: bool = False, csum: int = 0) -> None:
        """Queue a frame for the TX FIFO."""
        self.tx_queue.append((body, abort, csum))
        self.tx_pending.set()

    async def _tx_feeder(self) -> None:
        """Feed queued frames to the TX FIFO, one beat per accepted cycle."""
        dut = self.dut
        while True:
            if not self.tx_queue:
                await FallingEdge(dut.i_clk)
                dut.s_axis_tx_tvalid.value = 0
                if not self.tx_queue:
                    self.tx_pending.clear()
                    await self.tx_pending.wait()
                continue
            body, abort, csum = self.tx_queue.popleft()
            for offset in range(0, len(body), 8):
                if offset == 8 and self.hold_tail is not None:
                    await FallingEdge(dut.i_clk)
                    dut.s_axis_tx_tvalid.value = 0
                    await self.hold_tail.wait()
                word = body[offset : offset + 8]
                last = offset + 8 >= len(body)
                while True:
                    await FallingEdge(dut.i_clk)
                    dut.s_axis_tx_tvalid.value = 1
                    dut.s_axis_tx_tdata.value = int.from_bytes(word, "little")
                    dut.i_tx_csum.value = csum
                    dut.s_axis_tx_tuser.value = int(abort and last)
                    dut.s_axis_tx_tkeep.value = (1 << len(word)) - 1
                    dut.s_axis_tx_tlast.value = int(last)
                    await Timer(1, unit="ns")
                    accepted = int(dut.s_axis_tx_tready.value)
                    await RisingEdge(dut.i_clk)
                    if accepted:
                        break
                    # Keep the offer stable through long stalls at low wire rates.
                    await RisingEdge(dut.s_axis_tx_tready)

    def total(self, index: int) -> int:
        """Total."""
        return (int(self.dut.o_totals.value) >> (64 * index)) & ((1 << 64) - 1)

    async def wait_wire(self, count: int, timeout_ns: float) -> None:
        """Wait until the DUT has put ``count`` frames on the wire."""
        waited = 0.0
        while len(self.link.tx_log) < count:
            await Timer(100, unit="ns")
            waited += 100
            assert waited < timeout_ns, (count, len(self.link.tx_log))

    async def drain_link(self) -> None:
        """Drain link."""
        while not self.link.idle():
            await ClockCycles(self.dut.i_rx_clk, 20)
        await ClockCycles(self.dut.i_clk, 100)


def quantum_ns() -> float:
    """512 bit times at the wire rate."""
    return 512.0 if _gmii() else 51.2


@cocotb.test()
async def pause_is_honoured_while_rx_data_is_blocked(dut: Any) -> None:
    """Honour a later PAUSE while an ordinary frame is stalled."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX, limit=8)
    bench.ready = False
    body = data_frame(65, 1)
    bench.link.send(body)
    bench.link.send(pause_frame(0xFFFF))
    await bench.drain_link()
    assert bench.total(OVERFLOW) == 0
    assert bench.total(RX_PAUSE) == 1, "PAUSE remained behind the stalled data frame"
    assert int(dut.u_cdc.tx_paused.value)
    bench.link.send(pause_frame(0))
    await bench.drain_link()
    assert bench.total(RX_PAUSE) == 2
    assert not int(dut.u_cdc.tx_paused.value), (
        "a stalled RX path prevented PAUSE release"
    )
    bench.ready = True
    await ClockCycles(dut.i_clk, 1000)
    assert bench.received == [body]
    assert bench.total(RX_PAUSE) == 2, "draining the data path replayed a PAUSE"


@cocotb.test()
async def pause_is_honoured_after_mac_storage_overflows(dut: Any) -> None:
    """PAUSE validation does not depend on reserving ordinary packet storage."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX, limit=8)
    bench.ready = False
    for tag in range(4):
        bench.link.send(data_frame(8192, tag))
    bench.link.send(pause_frame(0xFFFF))
    await bench.drain_link()
    assert bench.total(OVERFLOW) > 0
    assert bench.total(RX_PAUSE) == 1, "MAC storage exhaustion discarded the PAUSE"
    assert int(dut.u_cdc.tx_paused.value)


@cocotb.test()
async def pause_timer_counts_wire_word_enables(dut: Any) -> None:
    """Measure the complete pause interval with a bound tighter than the PCS cadence gap."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    quanta = 256
    bench.link.send(pause_frame(quanta))
    for _ in range(2000):
        await FallingEdge(dut.i_tx_clk)
        if int(dut.u_cdc.tx_paused.value):
            break
    else:
        raise AssertionError("the received pause never armed its timer")
    started = get_sim_time("ns")
    for _ in range(quanta * 70):
        await FallingEdge(dut.i_tx_clk)
        if not int(dut.u_cdc.tx_paused.value):
            break
    else:
        raise AssertionError("pause timer did not expire")
    elapsed = get_sim_time("ns") - started
    expected = quanta * quantum_ns()
    # The first word-time boundary is arbitrary; permit at most two raw clock cycles.
    tolerance = 16.0 if _gmii() else 12.5
    assert abs(elapsed - expected) <= tolerance, (elapsed, expected, tolerance)


@cocotb.test()
async def tx_restart_does_not_replay_an_expired_pause(dut: Any) -> None:
    """Check that a TX restart discards a received pause event without replaying it."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    bench.link.send(pause_frame(1))
    await bench.drain_link()
    await Timer(int(3 * quantum_ns()), unit="ns")
    assert not int(dut.u_cdc.tx_paused.value)
    assert bench.total(RX_PAUSE) == 1
    await FallingEdge(dut.i_clk)
    dut.i_tx_clk_ok.value = 0
    for _ in range(200):
        if (int(dut.o_ready.value) & 1) == 0:
            break
        await ClockCycles(dut.i_clk, 1)
    else:
        raise AssertionError("TX domain did not leave ready on clock loss")
    await ClockCycles(dut.i_clk, 40)
    await FallingEdge(dut.i_clk)
    dut.i_tx_clk_ok.value = 1
    for _ in range(100):
        await FallingEdge(dut.i_tx_clk)
        assert not int(dut.u_cdc.tx_paused.value), (
            "TX reset replayed the historical PAUSE interval"
        )
    for _ in range(400):
        if int(dut.o_ready.value) == 3:
            break
        await ClockCycles(dut.i_clk, 1)
    assert int(dut.o_ready.value) == 3
    await ClockCycles(dut.i_clk, 100)
    assert bench.total(RX_PAUSE) == 1


@cocotb.test()
async def pause_interval_is_published_with_its_event(dut: Any) -> None:
    """Hold the completed frame's interval until the next event."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    source = dut.u_cdc.u_pause_wire
    toggle = int(source.o_pause_tog.value)
    interval = int(source.o_pause_interval.value)
    seen = []
    for quanta in (5, 300, 0):
        bench.link.send(pause_frame(quanta))
    for _ in range(4000):
        await FallingEdge(dut.i_rx_clk)
        next_toggle = int(source.o_pause_tog.value)
        next_interval = int(source.o_pause_interval.value)
        if next_toggle != toggle:
            seen.append(next_interval)
        else:
            assert next_interval == interval, "pause interval changed before its event"
        toggle, interval = next_toggle, next_interval
        if len(seen) == 3:
            break
    assert seen == [5, 300, 0]


@cocotb.test()
async def pause_frames_are_consumed_and_counted(dut: Any) -> None:
    """Consume a PAUSE frame to the multicast or the station address without delivering it."""
    bench = Bench(dut)
    await bench.start()
    link = bench.link
    link.send(data_frame(100, 1))
    link.send(pause_frame(5))  # multicast, consumed
    link.send(data_frame(101, 2))
    link.send(pause_frame(0, da=STATION))  # station address, consumed
    link.send(
        pause_frame(5, opcode=0x0101)
    )  # priority flow control: not ours, delivered
    link.send(pause_frame(5, ethertype=0x0800))  # multicast, other EtherType: delivered
    link.send(pause_frame(5, da=OTHER))  # another station: delivered
    link.send(data_frame(102, 3))
    await bench.drain_link()
    await ClockCycles(dut.i_clk, 400)
    got = bench.received
    want = [
        data_frame(100, 1).ljust(60, b"\0"),
        data_frame(101, 2),
        pause_frame(5, opcode=0x0101),
        pause_frame(5, ethertype=0x0800),
        pause_frame(5, da=OTHER),
        data_frame(102, 3),
    ]
    assert got == want, [len(f) for f in got]
    assert bench.total(RX_PAUSE) == 2
    assert bench.total(OVERFLOW) == 0
    # No pause was sent: nothing is enabled and the FIFO never filled.
    assert bench.total(TX_PAUSE) == 0 and not bench.link.tx_log


async def _pause_run(bench: Bench, quanta: int) -> tuple[float, float]:
    """Inject PAUSE(quanta); return (time the frame was fully sent, time the pause ends)."""
    bench.link.send(pause_frame(quanta))
    await bench.drain_link()
    sent = get_sim_time("ns")
    return sent, sent + quanta * quantum_ns()


@cocotb.test()
async def received_pause_holds_the_next_frame(dut: Any) -> None:
    """Finish the frame in flight, hold its successor and resume on zero quanta."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    quanta = 300 if _gmii() else 600
    frames = [data_frame(1500, 10 * i) for i in range(6)]
    for body in frames:
        bench.send_tx(body)
    # Ingress to the store-and-forward MAC can precede the first preamble by a frame.
    busy = dut.o_gmii_tx_en if _gmii() else dut.u_mac.o_tx_busy
    await with_timeout(RisingEdge(busy), 50, "us")
    sent, end = await _pause_run(bench, quanta)
    await bench.wait_wire(6, 3 * (end - sent) + 400_000)
    log = bench.link.tx_log
    assert [b for _, b in log[:6]] == frames
    assert bench.total(RX_PAUSE) == 1
    # Even the second frame starts after the pause ends.
    duration = 1514 * (8.0 if _gmii() else 0.8)
    assert log[1][0] - duration >= end - 0.05 * (end - sent), (log[1][0], duration, end)
    # The first frame was not held.
    assert log[0][0] < end
    assert bench.total(TX_PAUSED) > 0

    # Quanta 0 resumes at once.
    bench.link.tx_log.clear()
    paused_before = bench.total(TX_PAUSED)
    sent, end = await _pause_run(bench, 0xFFFF)
    t0 = get_sim_time("ns")
    bench.send_tx(frames[0])
    await Timer(3000 if not _gmii() else 6000, unit="ns")
    assert not bench.link.tx_log, "frame left during a long pause"
    bench.link.send(pause_frame(0))
    await bench.drain_link()
    await bench.wait_wire(1, 200_000)
    assert bench.link.tx_log[0][1] == frames[0]
    assert bench.link.tx_log[0][0] < t0 + 60_000
    assert bench.total(TX_PAUSED) > paused_before


@cocotb.test()
async def pause_is_ignored_when_not_honoured(dut: Any) -> None:
    """With the receive-pause bit clear the transmitter ignores PAUSE (the frame is still consumed)."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(0)
    bench.send_tx(data_frame(200, 3))
    bench.link.send(pause_frame(0xFFFF))
    await bench.drain_link()
    await bench.wait_wire(1, 100_000)
    assert bench.total(RX_PAUSE) == 1 and bench.total(TX_PAUSED) == 0


def _check_pause_body(body: bytes, quanta: int, station: bytes = STATION) -> None:
    assert len(body) == 60, len(body)
    assert body[:6] == PAUSE_DA and body[6:12] == station, body[:18].hex()
    assert body[12:16] == bytes([0x88, 0x08, 0x00, 0x01])
    assert int.from_bytes(body[16:18], "big") == quanta
    assert body[18:] == bytes(42)


@cocotb.test(timeout_time=30, timeout_unit="us")
@cocotb.parametrize(defaults=[False, True])
async def pause_request_after_tx_restart(dut: Any, defaults: bool) -> None:
    """Keep RX demand asserted through a TX-only reset, including a default replay."""
    bench = Bench(dut)
    await bench.start(read_rx=False)
    station = bytes(6) if defaults else STATION
    interval = 0xFFFF if defaults else 0x1234
    dut.i_station_mac.value = int.from_bytes(station, "little")
    await bench.configure(CTRL_TX, 8, 4, interval)
    cdc = dut.u_cdc
    bench.link.send(data_frame(144, 1))
    await bench.wait_wire(1, 8000)
    _check_pause_body(bench.link.tx_log[0][1], interval, station)
    await FallingEdge(dut.i_clk)
    dut.i_tx_clk_ok.value = 0
    await RisingEdge(cdc.tx_rst)
    await ClockCycles(dut.i_clk, 40)
    assert int(dut.o_ready.value) == 2 and int(cdc.tx_rst.value)
    assert int(cdc.want_pause.value) and int(cdc.rx_occupancy.value) == 16
    await FallingEdge(dut.i_clk)
    dut.i_tx_clk_ok.value = 1
    await FallingEdge(cdc.tx_rst)
    replayed = False
    early = False
    while len(bench.link.tx_log) < 2:
        await RisingEdge(dut.i_tx_clk)
        assert int(cdc.want_pause.value)
        if not replayed and int(cdc.t_valid.value):
            early = True
        if int(cdc.txc_msg_valid.value):
            replayed = True
    body = bench.link.tx_log[1][1]
    dut._log.info(
        "First PAUSE after TX restart %s, replay=%s", body[:18].hex(), replayed
    )
    _check_pause_body(body, interval, station)
    assert replayed, "no TX configuration replay"
    assert not early, "PAUSE offered before configuration replay"


@cocotb.test(timeout_time=30, timeout_unit="us")
@cocotb.parametrize(change_interval=[False, True])
async def pause_snapshot_while_stalled(dut: Any, change_interval: bool) -> None:
    """Change MAC_LO with the first PAUSE beat stalled, then check the whole frame."""
    bench = Bench(dut)
    await bench.start(read_rx=False)
    await bench.configure(CTRL_TX, 8, 4, 0x1234)
    mac = dut.u_mac_tx if _gmii() else dut.u_mac.mac_tx
    cdc = dut.u_cdc
    mac.s_axis_tready.value = Force(0)
    try:
        bench.link.send(data_frame(144, 1))
        await RisingEdge(cdc.t_valid)
        await FallingEdge(dut.i_tx_clk)
        first = int(cdc.t_word.value)
        assert first & ((1 << 64) - 1) == int.from_bytes(
            PAUSE_DA + STATION[:2], "little"
        )
        await FallingEdge(dut.i_clk)
        new = bytes.fromhex("06 aa bb cc") + STATION[4:]
        dut.i_station_mac.value = int.from_bytes(new, "little")
        if change_interval:
            dut.i_pause_interval.value = 0x5678
        await RisingEdge(cdc.txc_msg_valid)
        await ClockCycles(dut.i_tx_clk, 4)
        assert int(cdc.mac_tx_s.value) == int.from_bytes(new, "little")
        assert int(cdc.interval_cfg_s.value) == (0x5678 if change_interval else 0x1234)
        assert int(cdc.t_valid.value) and not int(cdc.t_ready.value)
        assert int(cdc.t_word.value) == first
    finally:
        await FallingEdge(dut.i_tx_clk)
        mac.s_axis_tready.value = Release()
    await RisingEdge(cdc.tx_pause_ev)
    assert int(cdc.u_pause_tx.refresh_q.value) == 0x1234 * (32 if _gmii() else 4)
    await bench.wait_wire(1, 8000)
    body = bench.link.tx_log[0][1]
    dut._log.info("Stalled PAUSE %s", body[:18].hex())
    # B0 was already offered with the old first two octets.
    _check_pause_body(body, 0x1234)
    cocotb.start_soon(bench._reader())
    await bench.wait_wire(2, 8000)
    _check_pause_body(bench.link.tx_log[1][1], 0, new)


@cocotb.test(timeout_time=30, timeout_unit="us")
async def pause_enable_with_new_thresholds(dut: Any) -> None:
    """Compare the first enabled occupancy with the thresholds in that message."""
    bench = Bench(dut)
    await bench.start(read_rx=False)
    await bench.configure(0, 8, 4)
    cdc = dut.u_cdc
    # Two of the 18 words are prefetched by the FIFO reader.
    bench.link.send(data_frame(144, 1))
    await bench.drain_link()
    assert int(cdc.rx_occupancy.value) == 16 and not int(cdc.want_pause.value)
    assert int(cdc.high_water_eff_q.value) == 8
    await bench.configure(CTRL_TX, 32, 4)
    await ClockCycles(dut.i_rx_clk, 128)
    assert int(cdc.high_water_eff_q.value) == 32 and int(cdc.low_water_eff_q.value) == 4
    assert int(cdc.rx_occupancy.value) == 16
    dut._log.info(
        "At 16 words want_pause=%d frames=%d",
        int(cdc.want_pause.value),
        len(bench.link.tx_log),
    )
    assert not int(cdc.want_pause.value) and not bench.link.tx_log
    bench.link.send(data_frame(128, 2))
    await RisingEdge(cdc.want_pause)
    assert int(cdc.rx_occupancy.value) == 32
    await bench.wait_wire(1, 8000)
    _check_pause_body(bench.link.tx_log[0][1], 0xFFFF)

    async def drain(words: int) -> None:
        await FallingEdge(dut.i_clk)
        dut.m_axis_rx_tready.value = 1
        while words:
            await RisingEdge(dut.i_clk)
            words -= int(dut.m_axis_rx_tvalid.value)
        await FallingEdge(dut.i_clk)
        dut.m_axis_rx_tready.value = 0
        await ClockCycles(dut.i_rx_clk, 20)

    await drain(27)
    assert int(cdc.rx_occupancy.value) == 5 and int(cdc.want_pause.value)
    await drain(1)
    assert int(cdc.rx_occupancy.value) == 4 and not int(cdc.want_pause.value)
    await bench.wait_wire(2, 8000)
    _check_pause_body(bench.link.tx_log[1][1], 0)
    await ClockCycles(dut.i_rx_clk, 128)
    assert len(bench.link.tx_log) == 2


@cocotb.test()
async def pause_refresh_and_release_follow_the_fifo(dut: Any) -> None:
    """Check the request threshold, half-interval timer and single release after drain."""
    bench = Bench(dut)
    await bench.start()
    interval = 0x100
    await bench.configure(CTRL_TX, interval=interval)
    bench.ready = False
    # Fill the FIFO past three quarters of 512 words (60-byte frames are eight words each) while
    # data frames wait to go out: pause frames go between whole frames.
    for tag in range(4):
        bench.send_tx(data_frame(300, tag))
    for tag in range(56):
        bench.link.send(data_frame(60, tag))
    await bench.drain_link()

    def pause_log() -> list[tuple[float, bytes]]:
        """Pause log."""
        return [(t, b) for t, b in bench.link.tx_log if b[:6] == PAUSE_DA]

    for _ in range(2000):
        if pause_log():
            break
        await Timer(100, unit="ns")
    assert len(pause_log()) >= 1
    _check_pause_body(pause_log()[0][1], interval)
    # With no data left to transmit, wire gaps should track the half-interval timer.
    refresh_ns = interval / 2 * quantum_ns()
    await Timer(int(3.2 * refresh_ns), unit="ns")
    pauses = pause_log()
    assert len(pauses) >= 4, len(pauses)
    gaps = [b[0] - a[0] for a, b in zip(pauses, pauses[1:])]
    for gap in gaps:
        assert 0.9 * refresh_ns <= gap <= 1.4 * refresh_ns + 3000, (gap, refresh_ns)
    for _, body in pauses:
        _check_pause_body(body, interval)
    # The data frames made it, whole, around the pause frames.
    data = [b for _, b in bench.link.tx_log if b[:6] != PAUSE_DA]
    assert data == [data_frame(300, tag) for tag in range(4)]
    # Drain: one release (pause time 0) and then silence.
    count = len(pauses)
    bench.ready = True
    await Timer(int(2 * refresh_ns) + 20_000, unit="ns")
    pauses = pause_log()
    assert len(pauses) in (count + 1, count + 2), (count, len(pauses))
    _check_pause_body(pauses[-1][1], 0)
    final = len(pauses)
    await Timer(int(3 * refresh_ns), unit="ns")
    assert len(pause_log()) == final
    assert bench.total(TX_PAUSE) == final
    assert bench.total(OVERFLOW) == 0
    # Every frame sent toward us arrived once the reader opened.
    assert len(bench.received) == 56


@cocotb.test()
async def nothing_is_sent_without_enable(dut: Any) -> None:
    """Send nothing without TX pause enabled, though a stalled reader fills the FIFO."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    bench.ready = False
    for tag in range(60):
        bench.link.send(data_frame(60, tag))
    await bench.drain_link()
    await Timer(30_000 if not _gmii() else 120_000, unit="ns")
    assert not bench.link.tx_log
    assert bench.total(TX_PAUSE) == 0


@cocotb.test()
async def explicit_thresholds_and_pause_release(dut: Any) -> None:
    """Explicit high and low water words move the thresholds; a disable after pause releases with release."""
    bench = Bench(dut)
    await bench.start()
    interval = 0x4000
    await bench.configure(CTRL_TX, high_water=64, low_water=16, interval=interval)
    bench.ready = False
    for tag in range(12):  # 96 words: above 64, well under the 512-word limit
        bench.link.send(data_frame(60, tag))
    await bench.drain_link()
    await Timer(10_000 if not _gmii() else 60_000, unit="ns")
    pauses = [b for _, b in bench.link.tx_log if b[:6] == PAUSE_DA]
    assert len(pauses) == 1
    _check_pause_body(pauses[0], interval)
    # Draining below low-water releases it.
    bench.ready = True
    await Timer(10_000 if not _gmii() else 60_000, unit="ns")
    pauses = [b for _, b in bench.link.tx_log if b[:6] == PAUSE_DA]
    assert len(pauses) == 2
    _check_pause_body(pauses[1], 0)


@cocotb.test()
async def abandoned_frame_is_dropped_at_the_mac(dut: Any) -> None:
    """Drop a frame closed with the abort flag at the MAC while the next frame goes out."""
    bench = Bench(dut)
    await bench.start()
    bench.send_tx(data_frame(200, 1), abort=True)
    bench.send_tx(data_frame(120, 2))
    bench.send_tx(data_frame(64, 3), abort=True)
    bench.send_tx(data_frame(90, 4))
    await bench.wait_wire(2, 200_000)
    await Timer(5_000, unit="ns")
    assert [b for _, b in bench.link.tx_log] == [data_frame(120, 2), data_frame(90, 4)]
    assert bench.total(4) == 2  # tx_mac_drop counts the two dropped frames


@cocotb.test()
@cocotb.parametrize(clock_ps=[(31000, 17000), (4200, 5100)])
async def configuration_mailboxes_hold_and_replay(
    dut: Any, clock_ps: tuple[int, int]
) -> None:
    """Busy configuration updates coalesce, and either destination can restart."""
    bench = Bench(dut)
    await bench.start(tx_ps=clock_ps[0], rx_ps=clock_ps[1])
    cdc = dut.u_cdc
    mailboxes = (cdc.u_mac_rx_mbx, cdc.u_tx_cfg_mbx)

    async def check_hold(mailbox: Any) -> None:
        held = None
        while True:
            await FallingEdge(dut.i_clk)
            busy = not int(mailbox.o_src_idle.value)
            payload = int(mailbox.payload_q.value)
            if held is not None and busy:
                assert payload == held, "mailbox payload changed before acknowledgement"
            held = payload if busy else None

    for mailbox in mailboxes:
        cocotb.start_soon(check_hold(mailbox))
    values = (0x123456789ABC, 0xFEDCBA987654, 0x010203040506)

    async def check_values() -> None:
        allowed = {0, int.from_bytes(STATION, "little"), *values}
        while True:
            await Timer(1, unit="ns")
            assert int(cdc.mac_rx_s.value) in allowed
            assert int(cdc.mac_tx_s.value) in allowed
            if int(cdc.mac_tx_s.value) in values:
                assert int(cdc.interval_cfg_s.value) == (
                    int(cdc.mac_tx_s.value) & 0xFFFF
                )

    cocotb.start_soon(check_values())
    for value in values:
        await FallingEdge(dut.i_clk)
        dut.i_station_mac.value = value
        dut.i_pause_interval.value = value & 0xFFFF
        await ClockCycles(dut.i_clk, 2)
    await ClockCycles(dut.i_clk, 200)
    assert int(cdc.mac_rx_s.value) == values[-1]
    assert int(cdc.mac_tx_s.value) == values[-1]
    assert int(cdc.interval_cfg_s.value) == (values[-1] & 0xFFFF)
    for domain, clk_ok in ((1, dut.i_tx_clk_ok), (2, dut.i_rx_clk_ok)):
        # Launch an update immediately before the destination's reset request.
        await FallingEdge(dut.i_clk)
        dut.i_station_mac.value = values[0]
        dut.i_pause_interval.value = values[0] & 0xFFFF
        await FallingEdge(dut.i_clk)
        clk_ok.value = 0
        for _ in range(200):
            if (int(dut.o_ready.value) & domain) == 0:
                break
            await ClockCycles(dut.i_clk, 1)
        else:
            raise AssertionError(f"domain {domain} did not enter reset")
        await ClockCycles(dut.i_clk, 80)
        assert int(cdc.mac_tx_s.value if domain == 1 else cdc.mac_rx_s.value) == 0
        await FallingEdge(dut.i_clk)
        dut.i_station_mac.value = values[-1]
        dut.i_pause_interval.value = values[-1] & 0xFFFF
        clk_ok.value = 1
        for _ in range(1000):
            if int(dut.o_ready.value) == 3:
                break
            await ClockCycles(dut.i_clk, 1)
        else:
            raise AssertionError(f"domain {domain} did not recover after clock return")
        await ClockCycles(dut.i_clk, 200)
        assert int(cdc.mac_rx_s.value) == values[-1]
        assert int(cdc.mac_tx_s.value) == values[-1]
        assert int(cdc.interval_cfg_s.value) == (values[-1] & 0xFFFF)


@cocotb.skipif(_gmii(), reason="requires independent 10G receive stream")
@cocotb.test()
async def received_pause_mailbox_keeps_latest_pending_interval(dut: Any) -> None:
    """Check that a busy mailbox holds its payload, then sends the newest event."""
    bench = Bench(dut)
    await bench.start(tx_ps=140000, rx_ps=6206)
    await bench.configure(CTRL_RX)
    delivered: list[int] = []
    cdc = dut.u_cdc

    async def observe() -> None:
        while True:
            await RisingEdge(dut.i_tx_clk)
            if int(cdc.pause_ev_tx.value):
                delivered.append(int(cdc.pause_interval_tx.value))

    cocotb.start_soon(observe())
    for quanta in (0x1234, 0xABCD, 0):
        bench.link.send(pause_frame(quanta))
    await bench.drain_link()
    await ClockCycles(dut.i_tx_clk, 30)
    assert delivered == [0x1234, 0], delivered
    assert not int(cdc.tx_paused.value)


@cocotb.test()
async def tx_side_fifo_stays_with_frames_at_capacity(dut: Any) -> None:
    """Side entries stall at capacity and stay paired through abort and data stalls."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX)
    cdc = dut.u_cdc
    expected: deque[tuple[int, int, int, int | None]] = deque()
    observed = 0

    async def observe() -> None:
        nonlocal observed
        while True:
            await RisingEdge(dut.i_tx_clk)
            if int(cdc.tx_rst.value):
                # This edge clears the FIFO and the stage after it. No beat moves.
                continue
            if int(cdc.f_valid.value) and int(cdc.f_ready.value):
                assert expected, "extra FIFO beat"
                data, code, abort, csum = expected.popleft()
                word = int(cdc.f_word.value)
                assert word & ((1 << 64) - 1) == data
                assert (word >> 64) & 15 == code
                assert word >> 83 == abort
                if csum is not None:
                    assert (word >> 68) & 0x7FFF == csum
                observed += 1

    def queue(body: bytes, csum: int, abort: bool = False) -> None:
        for offset in range(0, len(body), 8):
            part = body[offset : offset + 8]
            last = offset + 8 >= len(body)
            dropped = abort and last
            code = 8 if dropped else len(part) - 1 + 8 * last
            expected.append(
                (
                    int.from_bytes(part, "little"),
                    code,
                    int(dropped),
                    csum if offset == 0 else None,
                )
            )
        bench.send_tx(body, abort=abort, csum=csum)

    async def pause() -> None:
        bench.link.send(pause_frame(0xFFFF))
        await bench.drain_link()
        assert int(cdc.tx_paused.value)

    async def release_and_drain() -> None:
        bench.link.send(pause_frame(0))
        for _ in range(10000):
            await ClockCycles(dut.i_clk, 20)
            if not expected:
                return
        raise AssertionError(f"{len(expected)} FIFO beats did not drain")

    cocotb.start_soon(observe())
    await pause()
    for index in range(40):
        body = bytes([index]) if index % 4 == 0 else data_frame(60, index)
        queue(body, (index * 997) & 0x7FFF, abort=index == 17)
    await ClockCycles(dut.i_clk, 700)
    assert not int(cdc.tx_csum_ready.value), "side FIFO did not reach capacity"
    assert int(cdc.tx_data_ready.value), "data FIFO hid the side FIFO limit"
    assert not int(dut.s_axis_tx_tready.value)
    await release_and_drain()
    await pause()
    queue(data_frame(9000, 99), 0x6543)
    await ClockCycles(dut.i_clk, 1000)
    assert not int(cdc.tx_data_ready.value), "jumbo frame did not fill the data FIFO"
    await release_and_drain()
    assert observed > 1100
    await bench.wait_wire(40, 300_000)

    # Discard a partial frame at both FIFO halves, then accept a fresh first beat.
    await pause()
    queue(data_frame(9000, 100), 0x1234)
    accepted = 0
    for _ in range(200):
        await RisingEdge(dut.i_clk)
        if int(dut.s_axis_tx_tvalid.value) and int(dut.s_axis_tx_tready.value):
            assert not int(dut.s_axis_tx_tlast.value), "frame completed before reset"
            accepted += 1
    assert accepted, "no partial frame accepted before TX reset"
    bench.tx_task.cancel()
    await FallingEdge(dut.i_clk)
    dut.s_axis_tx_tvalid.value = 0
    dut.i_tx_clk_ok.value = 0
    expected.clear()
    for _ in range(200):
        if (int(dut.o_ready.value) & 1) == 0:
            break
        await ClockCycles(dut.i_clk, 1)
    else:
        raise AssertionError("TX ready stayed high during clock loss")
    await ClockCycles(dut.i_clk, 80)
    dut.i_tx_clk_ok.value = 1
    for _ in range(1000):
        if int(dut.o_ready.value) == 3:
            break
        await ClockCycles(dut.i_clk, 1)
    else:
        raise AssertionError("MAC domains did not recover after TX clock return")
    await ClockCycles(dut.i_clk, 100)
    bench.tx_task = cocotb.start_soon(bench._tx_feeder())
    queue(data_frame(61, 101), 0x4566)
    await release_and_drain()


class StationChange:
    """Track the wire decision and the host result across a stalled station update."""

    new = bytes.fromhex("02 aa bb cc dd ef")

    def __init__(self, mac: Any, old_da: bool) -> None:
        """Put two 64-byte markers behind a prefill packet."""
        self.mac = mac
        self.cdc = mac.u_cdc
        self.old_da = old_da
        self.target = pause_frame(8, STATION if old_da else self.new)
        # Limit 16 holds 14 RAM beats plus two prefetched beats. Without the
        # prefill both markers would fit, letting the filter see the target.
        self.before = [data_frame(60, 0), data_frame(64, 1), data_frame(64, 2, OTHER)]
        self.after = data_frame(64, 3, OTHER)
        self.fifo: list[bytes] = []
        self.events: list[int] = []
        self.consumed: list[int] = []
        self.commit_ps = 0
        cocotb.start_soon(self._observe())

    async def _observe(self) -> None:
        cdc = self.cdc
        frame = bytearray()
        while True:
            await RisingEdge(self.mac.i_rx_clk)
            if int(cdc.pause_rx_ev.value):
                self.events.append(int(cdc.pause_rx_interval.value))
            if int(cdc.u_pause_rx.o_pause_ev.value):
                self.consumed.append(int(cdc.u_pause_rx.o_pause_interval.value))
            if int(cdc.pf_valid.value) and int(cdc.pf_ready.value):
                word = int(cdc.pf_word.value)
                frame.extend(word.to_bytes(9, "little")[: 1 + ((word >> 64) & 7)])
                if word >> 67:
                    self.fifo.append(bytes(frame))
                    frame.clear()

    def stalled(self) -> bool:
        """Cover the first beat of the predecessor still waiting for FIFO space."""
        cdc = self.cdc
        return (
            bool(cdc.pf_valid.value)
            and not int(cdc.pf_ready.value)
            and int(cdc.pf_word.value)
            == (7 << 64) | int.from_bytes(self.before[-1][:8], "little")
            and self.fifo == self.before[:2]
        )

    async def wait_stall(self) -> None:
        """Ensure the target will have MAC storage but cannot reach the filter."""
        for _ in range(512):
            await FallingEdge(self.mac.i_rx_clk)
            if self.stalled():
                break
        assert self.stalled(), "undecided: no stalled predecessor"
        assert int(self.cdc.rx_limit_q.value) == 16
        assert int(self.cdc.mac_rx_s.value) == int.from_bytes(STATION, "little")
        rx = self.mac.u_mac_rx if _gmii() else self.mac.u_mac.mac_rx
        assert int(rx.free_words.value) >= 8 and not int(rx.descriptors_full.value)

    async def wait_target(self) -> None:
        """Use the same commit-relative delay for either DA, including a nonmatch."""
        for _ in range(256):
            await RisingEdge(self.mac.i_rx_clk)
            if int(self.cdc.u_pause_wire.commit.value):
                break
        else:
            raise AssertionError("undecided: target did not commit")
        self.commit_ps = int(get_sim_time("ps"))
        await ClockCycles(self.mac.i_rx_clk, 12)
        assert self.stalled()
        assert self.events == ([8] if self.old_da else [])
        assert bool(self.cdc.tx_paused.value) == self.old_da

    async def wait_change(self) -> None:
        """Wait for the new station to reach RX before allowing any drain."""
        for _ in range(1024):
            await FallingEdge(self.mac.i_rx_clk)
            if int(self.cdc.mac_rx_s.value) == int.from_bytes(self.new, "little"):
                assert self.stalled()
                self.mac._log.info(
                    "Station B in RX %d ps after commit",
                    get_sim_time("ps") - self.commit_ps,
                )
                return
        raise AssertionError("undecided: station update did not cross")

    def check(self, received: list[bytes], count: int) -> None:
        """Require intact markers and a single reception-time decision."""
        assert count == len(self.events) == int(self.old_da)
        assert received == self.fifo
        assert received in (
            self.before + [self.after],
            self.before + [self.target, self.after],
        )
        delivered = self.target in received
        assert self.consumed == ([] if delivered else [8])
        self.mac._log.info(
            "PAUSE DA=%s wire=%s count=%d consumed=%s FIFO/host lengths=%s",
            self.target[:6].hex(),
            self.events,
            count,
            self.consumed,
            list(map(len, received)),
        )
        assert delivered != self.old_da, (count, delivered)


@cocotb.test(timeout_time=30, timeout_unit="us")
@cocotb.parametrize(old_da=[True, False])
async def pause_station_change_while_rx_stalled(dut: Any, old_da: bool) -> None:
    """Classify at reception even when host beat zero sees a new station."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX, limit=16)
    bench.ready = False
    case = StationChange(dut, old_da)
    for body in case.before:
        bench.link.send(body)
    await case.wait_stall()
    bench.link.send(case.target)
    await case.wait_target()
    await FallingEdge(dut.i_clk)
    dut.i_station_mac.value = int.from_bytes(case.new, "little")
    await case.wait_change()
    bench.link.send(case.after)
    bench.ready = True
    await bench.drain_link()
    await ClockCycles(dut.i_clk, 128)
    assert bench.total(OVERFLOW) == 0
    case.check(bench.received, bench.total(RX_PAUSE))


class WireTrace:
    """Time frame boundaries in enabled bytes on a common TX/RX clock phase."""

    def __init__(self, bench: Bench, period: int) -> None:
        """Attach after configuration so byte zero precedes the first stimulus."""
        self.bench = bench
        self.dut = bench.dut
        self.cdc = self.dut.u_cdc
        self.mac = self.dut.u_mac_tx if _gmii() else self.dut.u_mac.mac_tx
        self.period = period
        self.width = 1 if _gmii() else 8
        self.now = 0
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.rx_ends: list[int] = []
        self.rx_end = Event()
        self.fifo_first: list[int] = []
        self.mac_first: list[int] = []
        self.mac_last: list[int] = []
        self.staged: list[int] = []
        self.reloads: list[int] = []
        self.blocked: int | None = None
        self.accepted: list[int] = []
        self.full: list[int] = []
        self.rx_dv = self.tx_en = False
        bench.link.period = period
        bench.link.trace = self
        if not _gmii():
            cocotb.start_soon(self._xgmii())
        cocotb.start_soon(self._fifo())
        cocotb.start_soon(self._reload())
        cocotb.start_soon(self._watchdog())

    async def _watchdog(self) -> None:
        await Timer(
            1_000_000 + 140_000 * (8 * self.period if _gmii() else 0.8), unit="ns"
        )
        raise AssertionError("wire time did not advance")

    async def _fifo(self) -> None:
        # A first beat can enter an empty output stage even between enables.
        while True:
            await RisingEdge(self.cdc.f_csum_pop)
            time = self.now
            await RisingEdge(self.dut.i_tx_clk)
            if int(self.cdc.f_csum_pop.value):
                self.fifo_first.append(time)

    async def _reload(self) -> None:
        while True:
            await RisingEdge(self.cdc.tx_pause_ev)
            self.staged.append(self.now - self.width)
            self.reloads.append(int(self.cdc.u_pause_tx.refresh_q.value) * self.width)

    def gmii_byte(self, dv: bool, en: bool) -> None:
        """Timestamp the first preamble byte and the boundary just after FCS."""
        if self.rx_dv and not dv:
            self.rx_ends.append(self.now)
            self.rx_end.set()
        if en and not self.tx_en:
            self.starts.append(self.now)
        if self.tx_en and not en:
            self.ends.append(self.now)
        self.rx_dv, self.tx_en = dv, en
        self._tick()

    def _symbols(self, data: int, ctrl: int, rx: bool) -> None:
        for lane in range(8):
            if ctrl & (1 << lane):
                code = (data >> (lane * 8)) & 255
                if code == 0xFD:
                    (self.rx_ends if rx else self.ends).append(self.now + lane)
                    if rx:
                        self.rx_end.set()
                elif not rx and code == 0xFB:
                    self.starts.append(self.now + lane)

    async def _xgmii(self) -> None:
        # Project RX /T/ onto TX word time. Gearbox bubbles carry no MAC bytes.
        pcs = self.dut.u_mac
        while True:
            await RisingEdge(self.dut.i_tx_clk)
            if int(pcs.o_rx_xgmii_valid.value):
                self._symbols(
                    int(pcs.o_rx_xgmii_data.value), int(pcs.o_rx_xgmii_ctrl.value), True
                )
            if int(pcs.o_tx_word_tick.value):
                self._symbols(
                    int(pcs.rs_tx_data.value), int(pcs.rs_tx_ctrl.value), False
                )
                self._tick()

    def _tick(self) -> None:
        cdc = self.cdc
        if int(self.mac.buffer_full.value) == 3 and not self.full:
            self.full.append(self.now)
        if int(cdc.t_ready.value) and int(cdc.t_valid.value):
            if len(self.mac_first) == len(self.mac_last):
                self.mac_first.append(self.now)
            if int(self.dut.mac_tx_tlast.value):
                self.mac_last.append(self.now)
                if int(self.dut.mac_tx_tkeep.value) == 3:
                    self.accepted.append(self.now)
        gen = cdc.u_pause_tx
        if (
            self.blocked is None
            and int(gen.pause_sent_q.value)
            and int(gen.pend_pause.value)
            and not int(gen.f_at_start_q.value)
        ):
            self.blocked = self.now
        self.now += self.width
        assert self.now <= 131072, "trial exceeded enabled-byte budget"

    async def until(self, done: Callable[[], bool], budget: int = 32768) -> None:
        """Wait for a condition with a separate bound in enabled bytes."""
        limit = self.now + budget
        while not done():
            assert self.now <= limit, f"undecided: no progress by byte {limit}"
            await Timer(8000 * self.period if _gmii() else 6206, unit="ps")

    async def check_wire(self, expected: list[bytes]) -> None:
        """Compare raw wire packets with every observed start and end."""
        log = self.bench.link.tx_log
        await self.until(lambda: len(log) >= len(expected))
        await self.until(lambda: self.now >= self.ends[len(expected) - 1] + 32)
        assert [body for _, body in log] == expected
        assert len(self.starts) == len(self.ends) == len(expected)
        assert [end - start for start, end in zip(self.starts, self.ends)] == [
            len(body) + 12 for body in expected
        ]
        assert self.bench.total(OVERFLOW) == 0
        assert self.bench.total(RX_PAUSE) == len(self.rx_ends)
        assert (
            len(self.mac_first)
            == len(self.mac_last)
            == len(self.fifo_first)
            == len(expected)
        )
        assert not int(self.dut.m_axis_rx_tvalid.value)

    async def honour(self, quanta: int) -> int:
        """Cover a single validated PAUSE event, CDC transfer and timer load."""
        await self.rx_end.wait()
        # Allow 256 destination clocks plus 32 enabled byte times after FCS.
        budget_ps = (256 + 32 * self.period) * 8000 if _gmii() else 260 * 6206
        return await with_timeout(self._load(quanta), budget_ps, "ps")

    async def _load(self, quanta: int) -> int:
        await RisingEdge(self.cdc.pause_rx_ev)
        assert len(self.rx_ends) == 1
        rx = self.now
        await RisingEdge(self.cdc.pause_ev_tx)
        event = self.now
        assert int(self.cdc.pause_interval_tx.value) == quanta
        await RisingEdge(self.cdc.tx_paused)
        assert int(self.cdc.u_pause_tx.timer_q.value) * self.width == 64 * quanta
        start = self.now
        self.dut._log.info(
            "period=%d RX FCS=%s rx_event=%d tx_event=%d loaded=%d bytes at %d",
            self.period,
            self.rx_ends,
            rx,
            event,
            quanta * 64,
            start,
        )
        return start

    async def expiry(self, start: int, quanta: int) -> int:
        """Count only enabled bytes from the timer load through its last tick."""
        await FallingEdge(self.cdc.tx_paused)
        expiry = self.now
        assert expiry - start >= quanta * 64
        return expiry


async def _timed(dut: Any, period: int, interval: int = 0) -> WireTrace:
    bench = Bench(dut)
    await bench.start(read_rx=False, core_ps=8000 if _gmii() else 6206)
    if interval:
        await bench.configure(CTRL_TX, 16, 8, interval, 64)
    else:
        await bench.configure(CTRL_RX)
    await FallingEdge(dut.i_tx_clk)
    assert int(dut.u_cdc.cfg_ctrl.value) == (CTRL_TX if interval else CTRL_RX)
    return WireTrace(bench, period)


PERIODS = [1, 10, 100] if _gmii() else [1]


async def _busy_tx(dut: Any, period: int, pause: bool) -> int:
    trace = await _timed(dut, period)
    bench = trace.bench
    frames = [data_frame(1500, 1), data_frame(60, 2)]
    bench.send_tx(frames[0])
    await trace.until(lambda: bool(trace.starts))
    if pause:
        bench.link.send(pause_frame(8))
        loaded = await trace.honour(8)
        assert int(trace.cdc.tx_paused.value)
        assert not trace.ends and len(trace.fifo_first) == 1
    else:
        await trace.until(lambda: trace.now >= trace.starts[0] + 128)
    bench.send_tx(frames[1])
    expiry = await trace.expiry(loaded, 8) if pause else None
    await trace.check_wire(frames)
    if pause:
        assert trace.ends[0] - loaded > 1024, "undecided: PAUSE too late in A"
        assert expiry == trace.ends[0] + 8 * 64
    assert len(trace.rx_ends) == int(pause)
    gap = trace.starts[1] - trace.ends[0]
    dut._log.info(
        "period=%d pause=%s FIFO=%s MAC=%s expiry=%s starts=%s FCS=%s gap=%d",
        period,
        pause,
        trace.fifo_first,
        trace.mac_first,
        expiry,
        trace.starts,
        trace.ends,
        gap,
    )
    return gap


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def busy_tx_without_pause(dut: Any, period: int) -> None:
    """Measure the ordinary interframe gap with B queued during A."""
    assert 12 <= await _busy_tx(dut, period, False) <= 20


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_interval_after_busy_tx(dut: Any, period: int) -> None:
    """Annex 31B Figure 31B-2 waits for the current transmission to finish."""
    assert await _busy_tx(dut, period, True) >= 8 * 64


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_interval_while_idle(dut: Any, period: int) -> None:
    """Start counting at once on an idle link and hold a new packet until expiry."""
    trace = await _timed(dut, period)
    trace.bench.link.send(pause_frame(8))
    loaded = await trace.honour(8)
    body = data_frame(60, 1)
    trace.bench.send_tx(body)
    expiry = await trace.expiry(loaded, 8)
    assert expiry == loaded + 8 * 64
    await trace.check_wire([body])
    assert trace.starts[0] >= expiry


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_zero_during_busy_tx(dut: Any, period: int) -> None:
    """Cancel a pending interval before FCS and keep the usual interframe gap."""
    trace = await _timed(dut, period)
    bench = trace.bench
    frames = [data_frame(512, 1), data_frame(60, 2)]
    bench.send_tx(frames[0])
    await trace.until(lambda: bool(trace.starts))
    bench.link.send(pause_frame(256))
    await trace.honour(256)
    bench.send_tx(frames[1])
    bench.link.send(pause_frame(0))
    await RisingEdge(trace.cdc.pause_ev_tx)
    assert int(trace.cdc.pause_interval_tx.value) == 0
    assert int(trace.cdc.tx_paused.value)
    await RisingEdge(dut.i_tx_clk)
    await FallingEdge(dut.i_tx_clk)
    assert not int(trace.cdc.tx_paused.value) and not trace.ends
    await trace.check_wire(frames)
    assert len(trace.rx_ends) == 2
    # /T/ in lane four, then three idles and two complete idle words.
    assert trace.starts[1] - trace.ends[0] == 20


@cocotb.test()
@cocotb.parametrize(
    period=PERIODS,
    case=["queued", "event"] if _gmii() else ["staged", "event", "jumbo", "jumboevent"],
)
async def pause_last_start_deadline(dut: Any, period: int, case: str) -> None:
    """Check every GMII/XGMII start during PAUSE against the Annex 31B.3.7 budget."""
    trace = await _timed(dut, period)
    bench, cdc = trace.bench, trace.cdc
    third = not _gmii() and case in ("staged", "event")
    on_event = case.endswith("event")
    frames = [data_frame(8192 if case.startswith("jumbo") else 1500, 1)]
    if third:
        frames.append(data_frame(1500, 2))
    frames.append(data_frame(60, len(frames) + 1))
    for body in frames[:-1]:
        bench.send_tx(body)
    await trace.until(lambda: len(trace.starts) == len(frames) - 1)
    if third:
        bench.hold_tail = Event()
    elif not on_event:
        bench.send_tx(frames[-1])
        await trace.until(lambda: bool(trace.full))
        assert int(trace.mac.buffer_full.value) == 3
    bench.link.send(pause_frame(256))
    load = cocotb.start_soon(trace.honour(256))
    if third or on_event:
        # With aligned clocks the FIFO takes one edge less than the event
        # mailbox from commit. Delay by one to offer on the load edge itself.
        await RisingEdge(cdc.pause_rx_ev if on_event else cdc.u_pause_wire.commit)
        bench.send_tx(frames[-1])
        await RisingEdge(cdc.pause_ev_tx)
        await FallingEdge(dut.i_tx_clk)
        assert int(cdc.pause_ev_tx.value) and not int(cdc.tx_paused.value)
        dut._log.info(
            "%s event edge: FIFO first=%d stage=%d banks=%d MAC=%s",
            case,
            int(cdc.f_csum_pop.value),
            int(cdc.t_valid.value),
            int(trace.mac.buffer_full.value),
            trace.mac_first,
        )
        assert len(trace.mac_first) == len(frames) - 1
        if on_event:
            assert not int(cdc.t_valid.value) and int(cdc.f_csum_pop.value), (
                "undecided: missed simultaneous first beat"
            )
        else:
            assert int(cdc.t_valid.value) and not int(cdc.u_pause_tx.f_at_start_q.value)
            assert int(dut.mac_tx_tdata.value) == int.from_bytes(
                frames[-1][:8], "little"
            )
    loaded = await load
    end = trace.rx_ends[0]
    assert int(cdc.tx_paused.value)
    assert len(trace.fifo_first) == len(frames)
    if third:
        assert bench.hold_tail is not None
        await trace.until(lambda: trace.now >= end + 64 * 64)
        assert int(trace.mac.write_length.value) == 8 and not int(cdc.f_valid.value)
        bench.hold_tail.set()
    expiry = await trace.expiry(loaded, 256)
    await trace.check_wire(frames)
    # Also meet the tighter 10/100 exposed-MII bound at the GMII pins.
    budget = (128 if period == 1 else 64) if _gmii() else 3840
    remaining = trace.ends[-2] - end
    required = 128 if _gmii() else (0 if third else 3840)
    assert remaining > required, "undecided: PAUSE too late"
    assert len(trace.rx_ends) == 1
    deltas = [time - end for time in trace.starts if end <= time < expiry]
    dut._log.info(
        "period=%d %s FIFO=%s MAC=%s full=%s expiry=%d starts=%s FCS=%s remaining=%d deltas=%s budget=%d",
        period,
        case,
        trace.fifo_first,
        trace.mac_first,
        trace.full,
        expiry,
        trace.starts,
        trace.ends,
        remaining,
        deltas,
        budget,
    )
    assert all(delta <= budget for delta in deltas)
    assert loaded - end <= budget
    assert (
        expiry
        == (trace.ends[-2] + trace.width - 1) // trace.width * trace.width + 256 * 64
    )
    assert trace.starts[-1] >= expiry


@cocotb.test()
async def pause_holds_a_partial_packet(dut: Any) -> None:
    """Hold a partially buffered packet when its tail arrives during PAUSE."""
    trace = await _timed(dut, 1)
    bench = trace.bench
    bench.hold_tail = Event()
    body = data_frame(87, 1)
    bench.send_tx(body)
    await trace.until(lambda: bool(trace.mac_first))
    bench.link.send(pause_frame(32))
    loaded = await trace.honour(32)
    assert int(trace.mac.write_length.value) == 8 and not trace.starts
    bench.hold_tail.set()
    expiry = await trace.expiry(loaded, 32)
    await trace.check_wire([body])
    assert trace.mac_last[0] < expiry <= trace.starts[0]


@cocotb.test()
async def local_pause_passes_held_data(dut: Any) -> None:
    """Let a local request and release pass a buffered packet during received PAUSE."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX | CTRL_TX, 16, 8, 0xFFFF, 64)
    bench.ready = False
    await FallingEdge(dut.i_tx_clk)
    trace = WireTrace(bench, 1)
    frames = [data_frame(size, tag) for tag, size in enumerate((1500, 60, 80))]
    bench.send_tx(frames[0])
    await trace.until(lambda: bool(trace.starts))
    bench.send_tx(frames[1])
    await trace.until(lambda: bool(trace.full))
    bench.link.send(pause_frame(64))
    loaded = await trace.honour(64)
    for tag in range(4):
        bench.link.send(data_frame(60, tag))
    await bench.wait_wire(2, 50_000)
    log = bench.link.tx_log
    assert log[0][1] == frames[0]
    _check_pause_body(log[1][1], 0xFFFF)
    bench.ready = True
    await bench.wait_wire(3, 50_000)
    _check_pause_body(log[2][1], 0)
    assert int(trace.cdc.tx_paused.value)
    bench.send_tx(frames[2])
    expiry = await trace.expiry(loaded, 64)
    assert expiry == trace.ends[0] + 64 * 64
    await bench.wait_wire(5, 50_000)
    assert trace.starts[3] >= expiry
    assert [body for _, body in log[3:]] == frames[1:]


@cocotb.test()
@cocotb.parametrize(gap=[False, True])
async def local_pause_with_two_held_packets(dut: Any, gap: bool) -> None:
    """Send a request, refresh and release while two data packets occupy the MAC."""
    bench = Bench(dut)
    await bench.start()
    await bench.configure(CTRL_RX | CTRL_TX, 16, 8, 64, 64)
    bench.ready = False
    await FallingEdge(dut.i_tx_clk)
    trace = WireTrace(bench, 1)
    frames = [data_frame(size, tag) for tag, size in enumerate((1500, 60, 80, 93))]
    if gap:
        frames[2] = bytes(range(8))
    for body in frames:
        bench.send_tx(body)
    # A is on the wire, B in the other bank and C already at the MAC input.
    await trace.until(lambda: bool(trace.full) and bool(trace.starts))
    await trace.until(lambda: bool(trace.cdc.t_valid.value))
    assert int(dut.mac_tx_tdata.value) == int.from_bytes(frames[2][:8], "little")
    if gap:
        # Deliver the hold on the gap word that accepts all of C. A
        # prefetched D would now stall the generator behind B and C.
        # The lead fits the start-up phase of the MAC clocks. The check on
        # `loaded` below fails if the hold lands on another word.
        end = trace.starts[0] + len(frames[0]) + 12
        lead = 74 if _gmii() else 168
        await trace.until(lambda: trace.now >= end - lead)
    bench.link.send(pause_frame(256))
    loaded = await trace.honour(256)
    assert bool(trace.ends) == gap
    await trace.until(lambda: len(trace.mac_last) == 3)
    if gap:
        dut._log.info(
            "gap load=%d MAC last=%s next offered=%d",
            loaded,
            trace.mac_last,
            int(trace.cdc.t_valid.value),
        )
        assert loaded == trace.mac_last[2] + trace.width
    assert int(trace.mac.buffer_full.value) == 3 and len(trace.starts) == 1

    log = bench.link.tx_log
    for tag in range(4):
        bench.link.send(data_frame(60, tag))
    await trace.until(lambda: bool(trace.cdc.want_pause_s.value))
    demand = trace.now
    await trace.until(lambda: len(log) >= 3 or trace.now >= demand + 4096)
    dut._log.info(
        "demand=%d now=%d held=%d banks=%d starts=%s FCS=%s",
        demand,
        trace.now,
        int(trace.cdc.tx_paused.value),
        int(trace.mac.buffer_full.value),
        trace.starts,
        trace.ends,
    )
    assert len(log) == 3, "local request or refresh blocked by held data"
    assert log[0][1] == frames[0]
    for _, body in log[1:]:
        _check_pause_body(body, 64)
    assert trace.ends[2] - trace.ends[1] <= 64 * 64
    bench.ready = True
    await trace.until(lambda: len(log) >= 4, 2048)
    _check_pause_body(log[3][1], 0)
    assert int(trace.cdc.tx_paused.value) and int(trace.mac.buffer_full.value) == 3
    expiry = await trace.expiry(loaded, 256)
    assert expiry == max(loaded, trace.ends[0]) + 256 * 64
    await trace.until(lambda: len(log) >= 7)
    await trace.until(lambda: trace.now > trace.ends[-1] + 128)
    dut._log.info("gap=%s expiry=%d starts=%s", gap, expiry, trace.starts)
    assert trace.starts[4] >= expiry
    assert [body for _, body in log[4:]] == [f.ljust(60, b"\0") for f in frames[1:]]
    assert bench.total(TX_PAUSE) == 3 and bench.total(OVERFLOW) == 0


async def _stall_refresh(trace: WireTrace) -> None:
    """Hold the second B2 offer for eight enabled ticks at the MAC input."""
    mac, cdc = trace.mac, trace.cdc
    await trace.until(lambda: len(trace.staged) >= 2, 65536)
    assert len(trace.accepted) == 1, "undecided: missed refresh offer"
    word = int(cdc.t_word.value)
    assert word >> 64 & 15 == 9
    # Force the shared READY at its source so neither side counts a transfer.
    mac.s_axis_tready.value = Force(0)
    try:
        ticks = 0
        opportunities = 0
        while ticks < 8:
            await RisingEdge(trace.dut.i_tx_clk)
            assert int(cdc.t_valid.value) and int(cdc.t_word.value) == word
            assert not int(cdc.t_ready.value)
            ticks += int(trace.dut.tx_tick.value)
            if int(mac.i_enable.value) and not (
                int(mac.buffer_full.value) >> int(mac.write_buffer.value) & 1
            ):
                opportunities += 1
    finally:
        await FallingEdge(trace.dut.i_tx_clk)
        mac.s_axis_tready.value = Release()
    assert opportunities and len(trace.accepted) == 1


async def _refresh(
    dut: Any, period: int, interval: int, size: int, *, max_gap: int | None = None
) -> None:
    trace = await _timed(dut, period, interval)
    bench, cdc = trace.bench, trace.cdc
    half = interval * 32
    assert int(cdc.high_water_eff_q.value) == 16 and int(cdc.low_water_eff_q.value) == 8
    data = []
    if size == 9216:
        # Start demand with one jumbo transmitting and the other bank filling.
        data = [data_frame(size, i) for i in (1, 2)]
        for body in data:
            bench.send_tx(body)
        await trace.until(
            lambda: (
                len(trace.mac_first) == 2 and int(trace.mac.write_length.value) >= 64
            )
        )
        assert int(trace.mac.buffer_full.value) == 1 and len(trace.starts) == 1
    incoming = [data_frame(64, i) for i in range(4)]
    for body in incoming:
        bench.link.send(body)
    await RisingEdge(cdc.want_pause)
    if size == 9216:
        # At 10G the FIFO feeds the writer more slowly than the wire drains A.
        # Both banks are busy here, but only GMII can finish B before A ends.
        assert (
            int(trace.mac.buffer_full.value) == 1
            and int(trace.mac.write_buffer.value) == 1
        )
        dut._log.info(
            "Jumbo demand at %d, second bank holds %d bytes",
            trace.now,
            int(trace.mac.write_length.value),
        )
    if size:
        # The next data frame must be in progress at the first refresh.
        if size == 1500 and interval >= 4:
            await trace.until(lambda: bool(trace.staged))
            await trace.until(lambda: trace.now >= trace.staged[0] + half - 128)
        data.append(data_frame(size, 3))
        bench.send_tx(data[-1])
        await _stall_refresh(trace)
        assert trace.blocked is not None, "undecided: refresh missed the data frame"
        assert trace.staged[0] + half <= trace.blocked < trace.staged[1]
        assert len(trace.fifo_first) == len(data)
        if size == 9216 and _gmii():
            assert trace.full and trace.full[0] < trace.ends[0], (
                "undecided: both jumbo banks never full"
            )

    def requests() -> list[int]:
        return [
            i for i, (_, frame) in enumerate(bench.link.tx_log) if frame[:6] == PAUSE_DA
        ]

    await trace.until(lambda: len(requests()) >= 3, 65536)
    assert int(cdc.want_pause_s.value) and int(cdc.rx_occupancy.value) >= 16
    reader = cocotb.start_soon(bench._reader())
    await trace.until(lambda: len(bench.received) == 4)
    reader.cancel()
    assert bench.received == incoming
    await trace.until(lambda: not int(cdc.want_pause_s.value))
    assert int(cdc.rx_occupancy.value) <= 8
    await trace.until(lambda: bench.link.tx_log[requests()[-1]][1][16:18] == bytes(2))
    silent_until = trace.ends[-1] + 2 * half + 256
    await trace.until(lambda: trace.now >= silent_until)
    bodies = [body for _, body in bench.link.tx_log]
    indices = requests()
    assert len(trace.starts) == len(trace.ends) == len(bodies)
    assert (
        len(indices)
        == bench.total(TX_PAUSE)
        == len(trace.staged)
        == len(trace.accepted)
    )
    assert bench.total(OVERFLOW) == 0
    assert len(trace.rx_ends) == len(incoming)
    assert [end - start for start, end in zip(trace.starts, trace.ends)] == [
        len(body) + 12 for body in bodies
    ]
    assert [body for body in bodies if body[:6] != PAUSE_DA] == data
    for index in indices[:-1]:
        _check_pause_body(bodies[index], interval)
    assert indices[-1] == len(bodies) - 1
    _check_pause_body(bodies[-1], 0)
    assert trace.reloads[:-1] == [half] * (len(indices) - 1)
    if size:
        assert indices[:2] == [len(data) - 1, len(data) + 1]
        assert trace.accepted[1] - trace.staged[1] >= 8 * trace.width

    def gaps(times: list[int]) -> list[int]:
        return [b - a for a, b in zip(times, times[1:])]

    fcs = [trace.ends[i] for i in indices]
    wire = gaps(fcs[:-1])
    dut._log.info(
        "period=%d interval=%d data=%d FIFO=%s full=%s blocked=%s staged=%s accepted=%s FCS=%s stage_gaps=%s wire_gaps=%s half=%d",
        period,
        interval,
        size,
        trace.fifo_first,
        trace.full,
        trace.blocked,
        trace.staged,
        trace.accepted,
        fcs,
        gaps(trace.staged[:-1]),
        wire,
        half,
    )
    # By default require continuous coverage. For the deliberately short
    # intervals below, bound the actual FCS spacing for this load and phase.
    assert max(wire) <= (2 * half if max_gap is None else max_gap), wire


@cocotb.test()
@cocotb.parametrize(period=PERIODS, interval=[2, 3, 256])
async def pause_refresh_idle(dut: Any, period: int, interval: int) -> None:
    """Require a refresh before an idle peer expires."""
    await _refresh(dut, period, interval, 0)


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_refresh_one_quantum(dut: Any, period: int) -> None:
    """One quantum cannot fit a minimum frame, its preamble and the gap."""
    await _refresh(dut, period, 1, 0, max_gap=88)


@cocotb.test()
@cocotb.parametrize(period=PERIODS, interval=[1, 2, 3])
async def pause_refresh_wire_spacing(dut: Any, period: int, interval: int) -> None:
    """Cross a refresh deadline under load and stall the next PAUSE's last beat."""
    # A request cannot preempt a frame. Check the complete blocking
    # interval through the next good FCS even when the peer will expire.
    # At 10G the interval varies by up to two words with the start-up phase of
    # the two gearboxes. The bounds are the largest values measured across phases.
    if interval == 2:
        await _refresh(dut, period, interval, 9216, max_gap=18448 if _gmii() else 22632)
    else:
        await _refresh(dut, period, interval, 1500, max_gap=3032 if _gmii() else 3720)


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_refresh_under_load(dut: Any, period: int) -> None:
    """Check that a long interval covers the data frame and backpressure."""
    await _refresh(dut, period, 256, 1500)


# Bracket the crossover at each full-rate interface, at the start-up phase
# with the longest gap.
REFRESH_LIMIT = {1500: 91, 9216: 289} if _gmii() else {1500: 114, 9216: 354}


@cocotb.test()
@cocotb.parametrize(size=[1500, 9216])
async def pause_refresh_boundary_below(dut: Any, size: int) -> None:
    """Measure the last gap immediately below the observed crossover."""
    peak = {1500: 5776, 9216: 18448} if _gmii() else {1500: 7248, 9216: 22632}
    await _refresh(dut, 1, REFRESH_LIMIT[size] - 1, size, max_gap=peak[size])


@cocotb.test()
@cocotb.parametrize(size=[1500, 9216])
async def pause_refresh_boundary(dut: Any, size: int) -> None:
    """Check the first interval that covers the measured busy transmitter."""
    await _refresh(dut, 1, REFRESH_LIMIT[size], size)


@cocotb.test()
@cocotb.parametrize(period=PERIODS)
async def pause_refresh_at_supported_minimum(dut: Any, period: int) -> None:
    """Check the documented minimum with both banks full and a staged jumbo."""
    interval = 880 if _gmii() else 1024
    trace = await _timed(dut, period, interval)
    bench = trace.bench
    incoming = [data_frame(64, i) for i in range(4)]
    for body in incoming:
        bench.link.send(body)
    await trace.until(lambda: bool(trace.staged))
    due = trace.staged[0] + interval * 32
    # Fill A and the short B before the deadline. C's first beat enters
    # the pipeline, but must wait for A to finish before the MAC can take it.
    fill = 9216 if _gmii() else 13824
    await trace.until(lambda: trace.now >= due - fill - 512)
    data = [data_frame(n, tag) for tag, n in enumerate((9216, 128, 9216))]
    for body in data:
        bench.send_tx(body)
    await _stall_refresh(trace)
    assert trace.blocked is not None
    assert trace.full[0] < due <= trace.blocked < trace.ends[1]
    assert trace.fifo_first[2] < due < trace.mac_first[3]
    await trace.until(lambda: len(bench.link.tx_log) >= 5)
    assert int(trace.cdc.want_pause_s.value)
    assert trace.reloads[:2] == [interval * 32] * 2
    gap = trace.ends[4] - trace.ends[0]
    dut._log.info(
        "period=%d interval=%d due=%d full=%s FCS=%s gap=%d",
        period,
        interval,
        due,
        trace.full,
        trace.ends,
        gap,
    )
    assert gap <= interval * 64
    cocotb.start_soon(bench._reader())
    await trace.until(lambda: len(bench.link.tx_log) >= 6)
    assert bench.received == incoming
    frames = [body for _, body in bench.link.tx_log]
    assert frames[1:4] == data
    for i in (0, 4):
        _check_pause_body(frames[i], interval)
    _check_pause_body(frames[5], 0)
    assert len(frames) == 6 and bench.total(OVERFLOW) == 0


@cocotb.test()
async def pause_watermark_clamping_and_invalid_rx_pause(dut: Any) -> None:
    """Check nic_mac_cdc PAUSE watermark clamping and rejection of bad-FCS/runt PAUSE."""
    bench = Bench(dut)
    await bench.start()
    cdc = dut.u_cdc
    # high_water > rx_limit_q - 4 clamps to rx_limit_q - 4 (28), and
    # low_water >= high_water clamps to high_water >> 1 (14).
    await bench.configure(CTRL_TX, high_water=32, low_water=30, interval=64, limit=32)
    assert int(cdc.high_water_eff_q.value) == 28
    assert int(cdc.low_water_eff_q.value) == 14
    bench.ready = False
    incoming = [data_frame(120, 1), data_frame(120, 2)]
    for body in incoming:
        bench.link.send(body)
    await bench.drain_link()
    await bench.wait_wire(1, 500_000)
    assert int(cdc.want_pause.value) == 1
    assert bench.total(OVERFLOW) == 0
    _check_pause_body(bench.link.tx_log[0][1], 64)
    bench.ready = True
    await bench.wait_wire(2, 500_000)
    assert bench.received == incoming
    _check_pause_body(bench.link.tx_log[1][1], 0)

    # Zero watermarks with limit=8 derive high=4, low=2.
    await bench.configure(CTRL_TX, high_water=0, low_water=0, interval=64, limit=8)
    assert int(cdc.high_water_eff_q.value) == 4
    assert int(cdc.low_water_eff_q.value) == 2

    # Bad-FCS and 59B runt PAUSE frames must be rejected on the integrated wire.
    await bench.configure(CTRL_RX, limit=512)
    bench.received.clear()
    bad_before = bench.total(1)
    fcs_before = bench.total(2)
    rx_pause_before = bench.total(RX_PAUSE)
    pbody = pause_frame(0xFFFF)
    if _gmii():
        bad_fcs_wire = (
            b"\x55" * 7
            + b"\xd5"
            + pbody
            + (zlib.crc32(pbody) ^ 1).to_bytes(4, "little")
        )
        runt_body = pbody[:59]
        runt_wire = (
            b"\x55" * 7
            + b"\xd5"
            + runt_body
            + zlib.crc32(runt_body).to_bytes(4, "little")
        )
        for wire in (bad_fcs_wire, runt_wire):
            bench.link.symbols.extend(b | 0x100 for b in wire)
            bench.link.symbols.extend([0] * 12)
    else:
        bench.link.words.extend(frame_words(pbody, bad_crc=True))
        runt_body = pbody[:59]
        crc = zlib.crc32(runt_body).to_bytes(4, "little")
        syms = [(0xFB, 1)] + [(b, 0) for b in b"\x55" * 6 + b"\xd5" + runt_body + crc]
        syms += [(0xFD, 1)] + [(0x07, 1)] * ((-len(syms) - 1) % 8 + 16)
        for pos in range(0, len(syms), 8):
            chunk = syms[pos : pos + 8]
            data = sum(v << (8 * i) for i, (v, _) in enumerate(chunk))
            ctrl = sum(c << i for i, (_, c) in enumerate(chunk))
            bench.link.words.append((data, ctrl))
    good = data_frame(80, 9)
    bench.link.send(good)
    await bench.drain_link()
    await ClockCycles(dut.i_clk, 400)
    assert bench.received == [good]
    assert bench.total(RX_PAUSE) == rx_pause_before
    assert not int(cdc.tx_paused.value)
    assert bench.total(1) == bad_before + 2
    assert bench.total(2) == fcs_before + 1
