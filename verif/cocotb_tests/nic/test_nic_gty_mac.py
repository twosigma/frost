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

"""A transceiver supervisor with the 10G MAC across receive loss and TX resets.

The receive clock stops at each point of a frame and receive reset done drops
for less than one free-running clock before the clock returns. The pipeline
then resumes with words from before the loss. None of the words it writes to
the receive FIFO may reach the core, and a later frame must arrive intact. The
core side takes a beat only while the MAC is ready, as the NIC's RX engine does.
"""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, First, RisingEdge, Timer, ValueChange
from cocotb.utils import get_sim_time

CORE_PS, FREE_PS, TX_PS = 3334, 6668, 6206
X3_CORE_PS = 3104  # The X3 core clock, the shortest of the boards'.
# More than the XDC bounds from a receive loss to the core's clock-OK sampler
# (2.0, 1.0 and 1.5 ns) with the preset and clear delays between them.
LOSS_PATH_PS = 5500
SHORT, LONG = 40, 400  # Free-running clocks, against a watch of 128 clocks
FRAME = 96


def _beats(tag: int, length: int = FRAME) -> list[tuple[int, int, int]]:
    """Split a tagged frame into data, keep and last."""
    body = bytes([2, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 2, 0x88, 0xB5])
    body += bytes((tag + i) & 0xFF for i in range(length - len(body)))
    return [
        (
            int.from_bytes(body[at : at + 8], "little"),
            (1 << len(body[at : at + 8])) - 1,
            int(at + 8 >= length),
        )
        for at in range(0, length, 8)
    ]


class Bench:
    """Clocks, the core side of the MAC and a view of the receive FIFO's writes."""

    def __init__(self, dut: Any, core_ps: int = CORE_PS) -> None:
        """Bind the harness and find the receive FIFO."""
        self.dut = dut
        self.core_ps = core_ps
        self.cdc = dut.nic_mac.u_cdc
        self.fifo = self.cdc.u_rx_fifo
        self.received: list[tuple[int, int, int]] = []
        self.pushed: list[tuple[int, int]] = []  # Time and data
        self.read = True
        self.rx_clock: Any = None
        self.ready_low = False

    async def start(self) -> None:
        """Sequence the transceiver's reset levels and wait for the link."""
        dut = self.dut
        for name in ("restart", "tx_done", "rx_done", "rx_clk_ok_late"):
            getattr(dut, f"i_{name}").value = 0
        for name in ("tvalid", "tdata", "tkeep", "tlast"):
            getattr(dut, f"s_axis_tx_{name}").value = 0
        dut.m_axis_rx_tready.value = 0
        dut.i_rst.value = 1
        Clock(dut.i_clk, self.core_ps, unit="ps").start()
        Clock(dut.i_free_clk, FREE_PS, unit="ps").start()
        Clock(dut.i_tx_clk, TX_PS, unit="ps").start()
        await Timer(TX_PS // 3, unit="ps")
        self.rx_clock = Clock(dut.i_rx_clk, TX_PS, unit="ps")
        self.rx_clock.start(start_high=False)
        await self.core(20)
        dut.i_rst.value = 0
        # The engine restarts the MAC once after every core reset.
        await self.core(1)
        dut.i_restart.value = 1
        await self.core(1)
        dut.i_restart.value = 0
        cocotb.start_soon(self._reader())
        cocotb.start_soon(self._pushes())
        for pin in (dut.i_tx_done, dut.i_rx_done):
            for _ in range(8):
                await FallingEdge(dut.i_free_clk)
            pin.value = 1
        await self.linked()

    async def core(self, count: int) -> None:
        """Wait for falling core clock edges."""
        for _ in range(count):
            await FallingEdge(self.dut.i_clk)

    async def linked(self) -> None:
        """Wait for both MAC domains, block lock and a fault-free link."""
        for _ in range(8000):
            if int(self.dut.o_ready.value) == 3 and int(self.dut.o_link.value) & 1:
                break
            await self.core(1)
        else:
            raise AssertionError(
                f"no link: ready={self.dut.o_ready.value} link={self.dut.o_link.value}"
            )
        await self.core(300)

    async def _reader(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_clk)
            # The RX engine aborts, and takes no beat, while the MAC is not ready.
            dut.m_axis_rx_tready.value = int(self.read and int(dut.o_ready.value) >> 1)
            await RisingEdge(dut.i_clk)
            self.ready_low |= not int(dut.o_ready.value) & 2
            if int(dut.m_axis_rx_tvalid.value) and int(dut.m_axis_rx_tready.value):
                self.received.append(
                    (
                        int(dut.m_axis_rx_tdata.value),
                        int(dut.m_axis_rx_tkeep.value),
                        int(dut.m_axis_rx_tlast.value),
                    )
                )

    async def _pushes(self) -> None:
        fifo = self.fifo
        while True:
            await RisingEdge(self.dut.i_rx_clk)
            if int(fifo.push.value):
                self.pushed.append((int(get_sim_time("ps")), int(fifo.i_data.value)))

    async def send(self, beats: list[tuple[int, int, int]]) -> None:
        """Send one frame from the core."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        for data, keep, last in beats:
            dut.s_axis_tx_tdata.value = data
            dut.s_axis_tx_tkeep.value = keep
            dut.s_axis_tx_tlast.value = last
            dut.s_axis_tx_tvalid.value = 1
            await Timer(1, unit="ps")
            while not int(dut.s_axis_tx_tready.value):
                await FallingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
        dut.s_axis_tx_tvalid.value = 0

    async def lose(self, gap: int) -> int:
        """Stop the receive clock, pulse the loss between supervisor samples and resume."""
        dut = self.dut
        await FallingEdge(dut.i_rx_clk)
        self.rx_clock.stop()
        for _ in range(gap // 2):
            await FallingEdge(dut.i_free_clk)
        lost = int(get_sim_time("ps"))
        dut.i_rx_done.value = 0
        await Timer(100, unit="ps")
        dut.i_rx_done.value = 1
        return lost

    async def resume(self, gap: int) -> None:
        """Restart the receive clock after the rest of the gap."""
        for _ in range(gap - gap // 2):
            await FallingEdge(self.dut.i_free_clk)
        self.rx_clock.start(start_high=False)


async def _frame_time(b: Bench) -> int:
    """Return the receive clocks from a frame's request to its last FIFO write."""
    b.pushed.clear()
    b.received.clear()
    beats = _beats(1)
    clocks = 0
    cocotb.start_soon(b.send(beats))
    await FallingEdge(b.dut.i_clk)
    while len(b.pushed) < len(beats):
        await RisingEdge(b.dut.i_rx_clk)
        await Timer(1, unit="ps")
        clocks += 1
        assert clocks < 400, "the frame did not arrive"
    await b.core(40)
    assert b.received == beats
    return clocks


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(gap=(0, 1, SHORT, LONG))
async def test_loss_during_a_frame(dut: Any, gap: int) -> None:
    """Lose the receiver at each point of a frame, with and without a watch timeout."""
    b = Bench(dut)
    await b.start()
    clocks = await _frame_time(b)
    late = committed = 0
    # Start before the first beat and end after the last FIFO write. The last
    # points hold the end of the frame in the receive pipeline.
    for stop in range(clocks - FRAME // 8 - 6, clocks + 3):
        b.pushed.clear()
        b.received.clear()
        b.ready_low = False
        beats = _beats(stop)
        cocotb.start_soon(b.send(beats))
        await FallingEdge(dut.i_clk)
        for _ in range(stop):
            await RisingEdge(dut.i_rx_clk)
        lost = await b.lose(gap)
        await b.resume(gap)
        await b.core(60)
        assert b.ready_low, "READY survived the loss"
        before = sum(time <= lost for time, _ in b.pushed)
        after = b.pushed[before:]
        late += bool(after)
        committed += any(data >> 67 & 1 for _, data in after)
        assert len(b.received) <= before, (
            f"stop {stop}: {len(b.received)} words reached the core and "
            f"{before} were written before the loss"
        )
        assert b.received == beats[: len(b.received)]
        await b.linked()
        b.received.clear()
        fresh = _beats(0x80 + stop)
        await b.send(fresh)
        await b.core(400)
        assert b.received == fresh, "the frame after the loss is not intact"
    dut._log.info(
        "gap=%d: %d stops wrote words after the loss, %d of them a frame end",
        gap,
        late,
        committed,
    )
    # The pipeline must have held words, or the checks above prove nothing.
    assert late >= 4 and committed >= 1


@cocotb.test(timeout_time=2, timeout_unit="ms")
@cocotb.parametrize(gap=(1, SHORT, LONG))
async def test_loss_with_queued_beats(dut: Any, gap: int) -> None:
    """Lose the receiver with a full FIFO and a beat waiting, then make room."""
    b = Bench(dut)
    await b.start()
    for room in (0, 1, 2, 3):
        b.read = False
        await b.core(2)
        b.received.clear()
        b.pushed.clear()
        for tag in range(8):
            await b.send(_beats(tag))
        for _ in range(4000):
            await FallingEdge(dut.i_rx_clk)
            if int(b.cdc.pf_valid.value) and not int(b.fifo.o_ready.value):
                break
        else:
            raise AssertionError("no beat is waiting")
        before = len(b.pushed)
        # Make room before the clock returns, so the waiting beat can go on
        # one of its first edges.
        b.ready_low = False
        await b.lose(gap)
        await b.core(room)
        b.read = True
        await b.resume(gap)
        await b.core(200)
        dut._log.info(
            "gap=%d room=%d: %d words written before the loss, %d after, %d received",
            gap,
            room,
            before,
            len(b.pushed) - before,
            len(b.received),
        )
        assert b.ready_low, "RX READY stayed high across loss with a beat waiting"
        assert len(b.received) <= before, "a waiting beat reached the core"
        prior = [
            (word & ((1 << 64) - 1), (1 << (1 + ((word >> 64) & 7))) - 1, word >> 67)
            for _, word in b.pushed[:before]
        ]
        assert b.received == prior[: len(b.received)], (
            "pre-loss receive payload changed"
        )
        await b.linked()
        b.received.clear()
        fresh = _beats(0x90 + room)
        await b.send(fresh)
        await b.core(400)
        assert b.received == fresh


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def test_first_edge_write_after_loss(dut: Any) -> None:
    """Write on the first returning edge, with room, while the loss arrives late.

    The receive clock returns right after the loss and just before a core edge.
    The MAC logic sees clock-OK fall LOSS_PATH_PS after the loss. No word
    written after the loss may reach the core.
    """
    b = Bench(dut, core_ps=X3_CORE_PS)
    await b.start()
    clocks = await _frame_time(b)
    first_edge_writes = 0
    for stop in range(clocks - FRAME // 8 - 6, clocks + 3):
        b.pushed.clear()
        b.received.clear()
        b.ready_low = False
        beats = _beats(stop)
        cocotb.start_soon(b.send(beats))
        await FallingEdge(dut.i_clk)
        for _ in range(stop):
            await RisingEdge(dut.i_rx_clk)
        await FallingEdge(dut.i_rx_clk)
        b.rx_clock.stop()
        dut.i_rx_clk_ok_late.value = 1
        # Loss 200 ps before a core edge, the receive edge 50 ps before it.
        # As in lose(), keep the loss between supervisor samples: a sampled
        # one restarts the whole transceiver.
        await FallingEdge(dut.i_free_clk)
        sample = get_sim_time("ps") + FREE_PS // 2
        while True:
            await RisingEdge(dut.i_clk)
            if abs(get_sim_time("ps") + X3_CORE_PS - 200 - sample) > 500:
                break
        await Timer(X3_CORE_PS - 200, unit="ps")
        lost = int(get_sim_time("ps"))
        dut.i_rx_done.value = 0
        await Timer(100, unit="ps")
        dut.i_rx_done.value = 1
        await Timer(50, unit="ps")
        restart = int(get_sim_time("ps"))
        b.rx_clock.start(start_high=True)
        await Timer(LOSS_PATH_PS - 150, unit="ps")
        dut.i_rx_clk_ok_late.value = 0
        await b.core(60)
        assert b.ready_low, "READY survived the loss"
        before = sum(time <= lost for time, _ in b.pushed)
        after = b.pushed[before:]
        first_edge_writes += bool(after) and after[0][0] == restart
        assert len(b.received) <= before, (
            f"stop {stop}: {len(b.received)} words reached the core and "
            f"{before} were written before the loss"
        )
        assert b.received == beats[: len(b.received)]
        await b.linked()
        b.received.clear()
        fresh = _beats(0x80 + stop)
        await b.send(fresh)
        await b.core(400)
        assert b.received == fresh, "the frame after the loss is not intact"
    dut._log.info("%d stops wrote on the first returning edge", first_edge_writes)
    # The first edge must have written, or the checks above prove nothing.
    assert first_edge_writes >= 4


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def test_tx_handoffs_move_on_tx_edges(dut: Any) -> None:
    """Restart the MAC under traffic and keep every TX decision on a TX clock edge."""
    b = Bench(dut)
    await b.start()
    mac_tx = dut.nic_mac.u_mac.mac_tx
    edge = -1
    moves: dict[str, int] = {}

    async def edges() -> None:
        nonlocal edge
        while True:
            await RisingEdge(dut.i_tx_clk)
            edge = int(get_sim_time("ps"))

    async def watch(name: str, signal: Any) -> None:
        moves[name] = 0
        while True:
            await ValueChange(signal)
            now = int(get_sim_time("ps"))
            assert now == edge, f"{name} moved {now - edge} ps after a TX edge"
            moves[name] += 1

    cocotb.start_soon(edges())
    for name, signal in {
        "isolate": b.cdc.tx_isolate,
        "FIFO valid": b.cdc.t_valid,
        "FIFO pop": b.cdc.t_ready,
        "MAC valid": b.cdc.o_mac_tx_tvalid,
        "MAC ready": mac_tx.s_axis_tready,
        "RAM write": mac_tx.u_frame_memory.i_write_enable,
        "buffer full": mac_tx.buffer_full,
    }.items():
        cocotb.start_soon(watch(name, signal))

    popped = ends = 0

    async def count() -> None:
        nonlocal popped, ends
        memory = mac_tx.u_frame_memory
        while True:
            await RisingEdge(dut.i_tx_clk)
            pop = int(b.cdc.t_valid.value) & int(b.cdc.t_ready.value)
            take = int(mac_tx.s_axis_tvalid.value) & int(mac_tx.s_axis_tready.value)
            write = int(memory.i_write_enable.value)
            assert pop == take == write, f"split beat: {pop=} {take=} {write=}"
            popped += pop
            if take and int(mac_tx.s_axis_tlast.value):
                ends += 1
                full = int(mac_tx.buffer_full.value)
                await Timer(1, unit="ps")
                assert int(mac_tx.buffer_full.value) & ~full, "no flag for a frame end"

    cocotb.start_soon(count())
    restarts = 24
    whole = 0
    for step in range(restarts):
        seen = ends
        sender = cocotb.start_soon(b.send(_beats(step)))
        # Sweep the restart across the handoff of the frame's last beat.
        await Timer(16 * TX_PS + step * (TX_PS // 4 + 37), unit="ps")
        await FallingEdge(dut.i_clk)
        dut.i_restart.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_restart.value = 0
        await RisingEdge(b.cdc.tx_isolate)
        whole += int(ends > seen)
        await First(sender, Timer(4000 * TX_PS, unit="ps"))
        await b.linked()
    dut._log.info("popped=%d whole=%d moves=%s", popped, whole, moves)
    assert 0 < whole < restarts, "the restarts missed the end of the frame"
    assert moves["isolate"] >= 2 * restarts and all(moves.values())
