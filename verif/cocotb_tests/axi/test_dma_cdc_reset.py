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


"""Check the actual DMA FIFO reset pins and transfers under independent clocks."""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer
from cocotb.utils import get_sim_time

from cocotb_tests.axi.test_soc_ext_plugins import (
    DDR_BASE,
    CoherentLineMemory,
    PackedExtDmaDriver,
)
from cocotb_tests.debug.jtag_dtm import (
    DM_DMCONTROL,
    DMCONTROL_DMACTIVE,
    DMCONTROL_NDMRESET,
    Dtm,
    JtagDriver,
)

WRITE = DDR_BASE + 0x1000
READ = DDR_BASE + 0x2000
STROBE = 0xFFFF_FFFF
FIELDS = {
    "aw": ("id", "addr", "len"),
    "w": ("data", "strb", "last"),
    "b": ("id", "resp"),
    "ar": ("id", "addr", "len"),
    "r": ("id", "data", "resp", "last"),
}


class Crossing:
    """Sample pins and record every beat at the receiving edge of each channel."""

    def __init__(self, dut: Any) -> None:
        """Bind the external DMA port and the coherent line port."""
        self.dut = dut
        self.tier = dut.gen_cached_tier
        self.cdc = self.tier.gen_dma_cdc.dma_cdc
        self.soc = Clock(dut.i_clk, 10, unit="ns")
        self.cpu = Clock(dut.i_cpu_clk, 7, unit="ns")
        self.memory = CoherentLineMemory(dut)
        self.dma = PackedExtDmaDriver(dut)
        self.overlap = [0, 0]
        self.beats: list[dict[str, list[tuple[int, ...]]]] = [
            {name: [] for name in FIELDS} for _ in range(2)
        ]

    def pins(self) -> tuple[int, int]:
        """Check all five FIFO pin pairs, including the reversed B and R channels."""
        src = int(self.dut.rst_core.value)
        dst = int(self.dut.o_cpu_rst.value)
        for name in FIELDS:
            fifo = getattr(self.cdc, name + "_fifo")
            pins = int(fifo.i_rst.value), int(fifo.o_rst.value)
            assert pins == ((dst, src) if name in ("b", "r") else (src, dst)), name
        assert int(self.tier.dma_interconnect.i_rst.value) == src
        assert int(self.tier.gen_ext_dma.gen_port[0].u_slice.i_rst.value) == src
        assert int(self.tier.nic.rst_q.value) == src
        return src, dst

    async def watch(self, side: int) -> None:
        """Use pre-update values, including on the edge that releases reset."""
        clock = self.dut.i_cpu_clk if side else self.dut.i_clk
        prefix = "cdc_dn_" if side else "dn_"

        def pin(field: str) -> int:
            return int(getattr(self.tier, prefix + field).value)

        while True:
            await RisingEdge(clock)
            if all(self.pins()):
                self.overlap[side] += 1
            for name, fields in FIELDS.items():
                if pin(name + "valid") and pin(name + "ready"):
                    self.beats[side][name].append(tuple(pin(name + f) for f in fields))

    async def release(self) -> None:
        """Wait for both clocks to sample reset in the same window before release."""
        for _ in range(64):
            await FallingEdge(self.dut.i_clk)
            if self.pins() != (1, 1):
                assert all(self.overlap), self.overlap
            if self.pins() == (0, 0):
                self.dut._log.info(
                    "Reset overlap sampled on SoC and CPU edges %s", self.overlap
                )
                return
        raise AssertionError("DMA reset did not release")

    async def start(self, *, pending: bool = False) -> None:
        """Assert cold reset with both clocks parked, then start the SoC first."""
        dut = self.dut
        asserted = (
            ("i_rst", "i_ddr_axi_rst")
            if os.environ.get("FROST_RANDOM_START") == "1"
            else ()
        )
        for signal in dut:
            if signal._name.startswith("i_"):
                signal.value = Immediate(int(signal._name in asserted))
        # Let startup events settle before pulsing power-on reset. In a
        # random start leave all internal state exactly as drawn.
        await Timer(1, unit="ps")
        mux = self.tier.dma_interconnect
        if pending:
            dut.rst_core.value = 0
            self.tier.alias_ar_q.value = 1
            mux.gen_port[2].ar.o_ready.value = 1
            await Timer(1, unit="ps")
        dut.i_rst.value = 1
        dut.i_ddr_axi_rst.value = 1
        dut.i_power_on_rst.value = 1
        await Timer(1, unit="ps")
        if pending:
            assert int(self.tier.dn_arvalid.value) and int(mux.ar_sel.value) == 2
            assert not int(self.cdc.ar_fifo.wptr_bin_q.value)
        dut._log.info(
            "First SoC edge resets %s, AR valid/ready %s/%s",
            self.pins(),
            self.tier.dn_arvalid.value,
            self.tier.dn_arready.value,
        )
        assert self.pins() == (1, 1)
        cocotb.start_soon(self.memory.run())
        for side in range(2):
            cocotb.start_soon(self.watch(side))
        self.soc.start(start_high=False)
        await FallingEdge(dut.i_clk)
        for name in ("aw", "w", "ar"):
            fifo = getattr(self.cdc, name + "_fifo")
            assert not int(fifo.wptr_bin_q.value), name
        assert self.overlap == [1, 0]
        await Timer(1300, unit="ps")
        self.cpu.start(start_high=False)
        await ClockCycles(dut.i_clk, 20)
        await FallingEdge(dut.i_clk)
        dut.i_power_on_rst.value = 0
        dut.i_rst.value = 0
        dut.i_ddr_axi_rst.value = 0
        await self.release()
        assert not any(beats for side in self.beats for beats in side.values()), (
            self.beats
        )

    async def send(self, channel: str, **fields: int) -> None:
        """Offer a single channel beat without accepting a response."""
        await FallingEdge(self.dut.i_clk)
        for field, value in fields.items():
            self.dma.set_lane("i_ext_dma_" + channel + field, 0, value)
        self.dma.set_lane("i_ext_dma_" + channel + "valid", 0, 1)
        for _ in range(100):
            await RisingEdge(self.dut.i_clk)
            if self.dma.get_lane("o_ext_dma_" + channel + "ready", 0, 1):
                await FallingEdge(self.dut.i_clk)
                self.dma.set_lane("i_ext_dma_" + channel + "valid", 0, 0)
                return
        raise AssertionError(f"External {channel} timed out")


@cocotb.test(timeout_time=20, timeout_unit="us")
async def dma_cdc_first_soc_edge(dut: Any) -> None:
    """Block a pending alias read or arbitrary startup traffic on the first edge."""
    assert get_sim_time(unit="ps") == 0
    bus = Crossing(dut)
    await bus.start(pending=os.environ.get("FROST_RANDOM_START") != "1")
    data = bytes(range(32))
    bus.memory.write_bytes(READ, data)
    assert await bus.dma.read_burst(0, 3, READ, 1) == data
    await ClockCycles(dut.i_clk, 32)
    for side in bus.beats:
        assert side == {
            "aw": [],
            "w": [],
            "b": [],
            "ar": [(0x33, READ, 0)],
            "r": [(0x33, int.from_bytes(data, "little"), 0, 1)],
        }
    assert [addr for _, addr, _, _ in bus.memory.requests] == [READ]


@cocotb.test(timeout_time=100, timeout_unit="us")
@cocotb.parametrize(cpu_edges=[4, 5])
async def dma_cdc_swap_stopped_clocks(dut: Any, cpu_edges: int) -> None:
    """Pause the CPU before or at local release while the SoC is still stopped."""
    bus = Crossing(dut)
    await bus.start()
    jtag = JtagDriver(dut)
    jtag.clk = dut.i_cpu_clk
    await jtag.reset()
    await jtag.reset()
    dtm = Dtm(jtag)
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    assert await dtm.read(DM_DMCONTROL) & DMCONTROL_DMACTIVE

    # Leave two beats of a four-beat write outstanding and fill the read FIFO.
    await bus.send("aw", id=5, addr=WRITE, len=3, size=5, burst=1)
    for value in (0xAA, 0xBB):
        await bus.send("w", data=value, strb=STROBE, last=0)
    await bus.send("ar", id=6, addr=READ, len=15, size=5, burst=1)
    for _ in range(500):
        await FallingEdge(dut.i_clk)
        if (
            len(bus.beats[1]["w"]) == 2
            and int(bus.tier.dn_rvalid.value)
            and not int(bus.tier.dn_rready.value)
            and not int(bus.cdc.r_fifo.o_ready.value)
        ):
            break
    else:
        raise AssertionError("Missing partial write or stalled read")
    assert [addr for write, addr, _, _ in bus.memory.requests if write] == [
        WRITE,
        WRITE + 32,
    ]
    bus.soc.stop()
    bus.overlap = [0, 0]
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_NDMRESET)
    assert int(dut.dbg_ndmreset.value) and bus.pins() == (0, 1)
    assert not int(dut.o_cpu_axi_rst.value)
    clear = cocotb.start_soon(dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE))
    await FallingEdge(dut.dbg_ndmreset)
    await ClockCycles(dut.i_cpu_clk, cpu_edges)
    await FallingEdge(dut.i_cpu_clk)
    bus.cpu.stop()
    assert int(dut.gen_clock_resets.ndmreset_reset.b_reset.value) == int(cpu_edges < 5)
    assert bus.pins() == (0, 1)

    # Wait for the two-stage sampler and registered rst_core to assert (up to 4 SoC edges),
    # then run past the unregistered pair release. A fixed delay cannot substitute
    # for a CPU edge while the registered SoC pin is held by core_hold_soc.
    bus.soc.start(start_high=False)
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        if bus.pins() == (1, 1):
            break
    else:
        raise AssertionError(
            f"rst_core did not assert within 4 SoC edges: {bus.pins()}"
        )
    for _ in range(12):
        await FallingEdge(dut.i_clk)
        assert bus.pins() == (1, 1)
    assert int(dut.reset_request_soc.value) == int(cpu_edges < 5)
    assert bus.overlap[0] >= 11 and bus.overlap[1] == 0, bus.overlap
    bus.memory.requests.clear()
    for side in bus.beats:
        for beats in side.values():
            beats.clear()
    await Timer(1300, unit="ps")
    bus.cpu.start(start_high=False)
    await bus.release()
    await clear

    # Reuse both IDs with distinct data. The external port is mux port 3.
    fresh = [bytes([i + 1]) * 32 for i in range(4)]
    data = b"".join(bytes([0x80 + i]) * 32 for i in range(16))
    bus.memory.write_bytes(READ, data)
    await bus.dma.write_burst(0, 5, WRITE, fresh, [STROBE] * 4)
    assert await bus.dma.read_burst(0, 6, READ, 16) == data
    await ClockCycles(dut.i_clk, 64)
    assert bus.memory.read_bytes(WRITE, 128) == b"".join(fresh)
    assert [(write, addr) for write, addr, _, _ in bus.memory.requests] == [
        *[(True, WRITE + i * 32) for i in range(4)],
        *[(False, READ + i * 32) for i in range(16)],
    ]
    for side in bus.beats:
        assert side["aw"] == [(0x35, WRITE, 3)]
        assert side["w"] == [
            (int.from_bytes(beat, "little"), STROBE, int(i == 3))
            for i, beat in enumerate(fresh)
        ]
        assert side["b"] == [(0x35, 0)]
        assert side["ar"] == [(0x36, READ, 15)]
        assert side["r"] == [
            (
                0x36,
                int.from_bytes(data[i * 32 : i * 32 + 32], "little"),
                0,
                int(i == 15),
            )
            for i in range(16)
        ]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_ndmreset_and_sysreset_simultaneous_opposite_edges(dut: Any) -> None:
    """Assert sysreset_q and dbg_ndmreset on opposite phases and recover cleanly."""
    bus = Crossing(dut)
    await bus.start()
    jtag = JtagDriver(dut)
    jtag.clk = dut.i_cpu_clk
    await jtag.reset()
    await jtag.reset()
    dtm = Dtm(jtag)
    await dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
    bus.overlap = [0, 0]
    await FallingEdge(dut.i_clk)
    dut.sysreset_q.value = 1
    await FallingEdge(dut.i_cpu_clk)
    dut.dbg_ndmreset.value = 1
    for _ in range(10):
        await RisingEdge(dut.i_clk)
        if bus.pins() == (1, 1):
            break
    else:
        raise AssertionError(
            "Simultaneous sysreset/ndmreset did not assert both domains"
        )
    await ClockCycles(dut.i_clk, 8)
    await FallingEdge(dut.i_clk)
    dut.sysreset_q.value = 0
    await FallingEdge(dut.i_cpu_clk)
    dut.dbg_ndmreset.value = 0
    await bus.release()
    data = bytes(range(32, 64))
    bus.memory.write_bytes(READ, data)
    assert await bus.dma.read_burst(0, 2, READ, 1) == data


@cocotb.test(timeout_time=100, timeout_unit="us")
async def test_asymmetric_slow_cpu_release_no_deadlock(dut: Any) -> None:
    """Fast SoC releasing before slow CPU still releases CPU in bounded edges."""
    bus = Crossing(dut)
    bus.soc = Clock(dut.i_clk, 4, unit="ns")
    bus.cpu = Clock(dut.i_cpu_clk, 20, unit="ns")
    await bus.start()
    bus.overlap = [0, 0]
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    await ClockCycles(dut.i_cpu_clk, 3)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    saw_soc_released_first = False
    for _ in range(40):
        await RisingEdge(dut.i_clk)
        src, dst = bus.pins()
        if src == 0 and dst == 1:
            saw_soc_released_first = True
            break
        if src == 0 and dst == 0:
            break
    if saw_soc_released_first:
        for edge in range(1, 13):
            await RisingEdge(dut.i_cpu_clk)
            await Timer(1, unit="ps")
            if bus.pins() == (0, 0):
                break
        else:
            raise AssertionError("CPU reset deadlocked after SoC released first")
    else:
        await bus.release()
    data = bytes(range(64, 96))
    bus.memory.write_bytes(READ, data)
    assert await bus.dma.read_burst(0, 4, READ, 1) == data


@cocotb.test(timeout_time=60, timeout_unit="us")
async def test_por_outlives_i_rst_no_x_or_hang(dut: Any) -> None:
    """Hold i_power_on_rst high past i_rst deassertion and verify clean recovery."""
    bus = Crossing(dut)
    await bus.start()
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    dut.i_power_on_rst.value = 1
    await ClockCycles(dut.i_clk, 6)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await ClockCycles(dut.i_clk, 8)
    assert bus.pins() == (1, 1)
    assert not int(dut.reset_hold_soc.value)
    assert not int(dut.gen_clock_resets.reset_hold_cpu.value)
    await FallingEdge(dut.i_clk)
    dut.i_power_on_rst.value = 0
    bus.overlap = [0, 0]
    await bus.release()
    data = bytes(range(96, 128))
    bus.memory.write_bytes(READ, data)
    assert await bus.dma.read_burst(0, 7, READ, 1) == data
