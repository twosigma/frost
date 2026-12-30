#    Copyright (c) 2026 John Goodacre.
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

"""RVY capability tags of the low block RAM, through the SoC's AXI port.

A capability-width access is one aligned 16-byte beat whose tag travels on the
user bit of its granule's lane. The SoC serves it as two dword cycles on the
data BRAM and keeps one tag for each granule. Every other write of the RAM,
through the bus or through the programming port, clears the tag of the
granule it writes; every CPU reset clears them all; no device takes a
capability-width access.
"""

import os
from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import ReadWrite, RisingEdge, Timer
from cocotb_tests.clock_start import start_clock_low
from config import RVY

CAP = 0x0123_4567_89AB_CDEF_FEDC_BA98_7654_3210
MASK128 = (1 << 128) - 1
BASE = 0x8000
# The lane that gives the CPU a clock of its own (ASYNC_CPU_CLOCK=1).
SPLIT_CLOCK = os.environ.get("FROST_SOC_SPLIT_CLOCK") == "1"


class Bench:
    """Drive the CPU-side AXI port and the programming port, one cycle a step."""

    def __init__(self, dut: Any) -> None:
        """Bind the SoC."""
        self.dut = dut
        self.bus_bytes = len(dut.i_axi_wstrb)
        # The clock of the AXI port: the CPU's, which is i_clk unless split.
        self.clock = dut.i_cpu_clk if SPLIT_CLOCK else dut.i_clk
        self.cycle = 0
        # Programming-port drive, in cycles: (first, last, we, addr, data).
        self.prog: tuple[int, int, int, int, int] | None = None

    async def step(self, **inputs: int) -> dict[str, int]:
        """Sample the bus, then advance its clock and the quarter-rate clock."""
        dut = self.dut
        self.clock.value = 0
        for name, value in inputs.items():
            getattr(dut, "i_" + name).value = value
        # The programming port changes just after a rising i_clk_div4 edge,
        # as registers of that clock do, and its write lands on the next.
        if self.prog is not None:
            first, last, we, addr, data = self.prog
            active = first <= self.cycle <= last
            dut.i_instr_mem_en.value = int(active)
            dut.i_instr_mem_we.value = we if active else 0
            dut.i_instr_mem_addr.value = addr if active else 0
            dut.i_instr_mem_wrdata.value = data if active else 0
            if self.cycle > last:
                self.prog = None
        await Timer(5, unit="ns")
        names = (
            "awready",
            "wready",
            "bvalid",
            "bresp",
            "arready",
            "rvalid",
            "rresp",
            "rdata",
            "ruser",
        )
        result = {name: int(getattr(dut, "o_axi_" + name).value) for name in names}
        if not SPLIT_CLOCK:
            # Sample the actual data RAM pins before the edge, including
            # the fast path that can write on request acceptance.
            x_write = bool(dut.data_memory.i_port_b_byte_write_enable.value)
            y_clear = bool(dut.data_memory.i_port_a_byte_write_enable.value)
        self.clock.value = 1
        if self.cycle % 4 == 0:
            dut.i_clk_div4.value = 1
        elif self.cycle % 4 == 2:
            dut.i_clk_div4.value = 0
        self.cycle += 1
        await Timer(5, unit="ns")
        if not SPLIT_CLOCK:
            tags = dut.gen_bram_window_tags.bram_tags
            assert bool(tags.i_x_write.value) == x_write
            assert bool(tags.i_y_clear.value) == y_clear
        return result

    async def reset(self, *, soc_ns: int | None = None) -> None:
        """Reset and wait for the tag sweep, starting a split SoC clock if requested."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = Immediate(0)
        if soc_ns is not None:
            start_clock_low(
                self.dut, soc_ns, i_rst=1, i_ddr_axi_rst=1, i_power_on_rst=1
            )
        await ReadWrite()
        for _ in range(16):
            await self.step(rst=1, ddr_axi_rst=1, power_on_rst=1)
        await self.step(
            rst=0,
            ddr_axi_rst=0,
            power_on_rst=0,
            axi_awburst=1,
            axi_arburst=1,
            axi_wlast=1,
            axi_awid=(1 << len(self.dut.i_axi_awid)) - 1,
            axi_arid=1,
        )
        await self.sweep()

    async def sweep(self) -> None:
        """Wait for the sweep that follows a reset, and until the bus takes requests.

        The bus also takes them during the reset, before the sweep begins.
        """
        swept = False
        for _ in range(20000):
            await self.step()
            swept = swept or bool(self.sweeping())
            if swept and int(self.dut.local_ready.value):
                return
        raise AssertionError("the tag sweep did not end")

    def sweeping(self) -> int:
        """Return whether the tag store is sweeping."""
        if not RVY:
            return 1
        return int(self.dut.gen_bram_window_tags.bram_tags.o_sweeping.value)

    async def clear_tags(self) -> int:
        """Run the CPU's tag-clear handshake after its reset; return its length.

        The CPU raises the request once nothing it sent before the reset is
        outstanding, holds it until done, and sends nothing until then.
        """
        assert not int(self.dut.o_tag_clear_done.value)
        for cycles in range(40000):
            await self.step(tag_clear_req=1)
            if int(self.dut.o_tag_clear_done.value):
                break
        else:
            raise AssertionError("the tag clear did not complete")
        for _ in range(8):
            await self.step(tag_clear_req=0)
            if not int(self.dut.o_tag_clear_done.value):
                return cycles
        raise AssertionError("done did not fall with the request")

    def prog_write(self, lead: int, addr: int, data: int, we: int = 0xF) -> int:
        """Schedule one programming-port word write; return its landing cycle.

        The port shows the write from the cycle after a rising i_clk_div4 edge
        to the next rising edge, where it lands: four i_clk cycles.
        """
        first = self.cycle + lead
        first += (1 - first) % 4
        self.prog = (first, first + 3, we, addr, data)
        return first + 3

    async def write(
        self,
        addr: int,
        data: int,
        size: int,
        strb: int | None = None,
        user: int = 0,
        status: int = 0,
    ) -> None:
        """One write: AW, then W, then B."""
        lane = addr & (self.bus_bytes - 1)
        for _ in range(200):
            s = await self.step(axi_awvalid=1, axi_awaddr=addr, axi_awsize=size)
            if s["awready"]:
                break
        else:
            raise AssertionError("AW timed out")
        self.dut.i_axi_awvalid.value = 0
        strobe = ((1 << (1 << size)) - 1) if strb is None else strb
        for _ in range(20000):
            s = await self.step(
                axi_wvalid=1,
                axi_wdata=data << (8 * lane),
                axi_wstrb=strobe << lane,
                axi_wuser=user,
            )
            if s["wready"]:
                break
        else:
            raise AssertionError("W timed out")
        self.dut.i_axi_wvalid.value = 0
        self.dut.i_axi_wuser.value = 0
        for _ in range(20000):
            s = await self.step(axi_bready=1)
            if s["bvalid"]:
                assert s["bresp"] == status, f"BRESP {s['bresp']} at {addr:#x}"
                break
        else:
            raise AssertionError("B timed out")
        await self.step(axi_bready=0)

    async def read(self, addr: int, size: int, status: int = 0) -> tuple[int, int]:
        """One read: the addressed bytes and the user bits."""
        lane = addr & (self.bus_bytes - 1)
        for _ in range(20000):
            s = await self.step(axi_arvalid=1, axi_araddr=addr, axi_arsize=size)
            if s["arready"]:
                break
        else:
            raise AssertionError("AR timed out")
        self.dut.i_axi_arvalid.value = 0
        for _ in range(20000):
            s = await self.step(axi_rready=1)
            if s["rvalid"]:
                assert s["rresp"] == status, f"RRESP {s['rresp']} at {addr:#x}"
                break
        else:
            raise AssertionError("R timed out")
        await self.step(axi_rready=0)
        return (s["rdata"] >> (8 * lane)) & ((1 << (8 << size)) - 1), s["ruser"]

    async def cap_store(self, addr: int, value: int, tag: int) -> None:
        """Store a capability: 16 bytes and the tag on the granule's lane."""
        granule = (addr & (self.bus_bytes - 1)) >> 4
        await self.write(addr, value, 4, user=tag << granule)

    async def cap_load(self, addr: int) -> tuple[int, int]:
        """Load a capability: the 16 bytes and the tag."""
        granule = (addr & (self.bus_bytes - 1)) >> 4
        value, user = await self.read(addr, 4)
        assert user & ~(1 << granule) == 0, "a tag on another granule's lane"
        return value, user >> granule


@cocotb.test(skip=not RVY)
async def queued_read_follows_tag_change(dut: Any) -> None:
    """Queue a read after W, then stall the response with its new tag and bytes."""
    b = Bench(dut)
    await b.reset()
    for size, data, expected_tag in ((4, CAP, 1), (0, 0x42, 0)):
        for _ in range(100):
            if (await b.step(axi_awvalid=1, axi_awaddr=BASE, axi_awsize=size))[
                "awready"
            ]:
                break
        else:
            raise AssertionError("AW timed out")
        for _ in range(100):
            s = await b.step(
                axi_awvalid=0,
                axi_wvalid=1,
                axi_wdata=data,
                axi_wstrb=(1 << (1 << size)) - 1,
                axi_wuser=1,
            )
            if s["wready"]:
                break
        else:
            raise AssertionError("W timed out")
        address = response = False
        for _ in range(100):
            s = await b.step(
                axi_wvalid=0,
                axi_bready=1,
                axi_arvalid=int(not address),
                axi_araddr=BASE,
                axi_arsize=4,
            )
            address |= bool(s["arready"])
            if s["bvalid"]:
                assert s["bresp"] == 0
                response = True
            if address and response and s["rvalid"]:
                break
        else:
            raise AssertionError("queued read or write response timed out")
        expected = CAP if size == 4 else (CAP & ~255) | data
        for ready in (0, 0, 1):
            s = await b.step(axi_arvalid=0, axi_rready=ready)
            assert s["rvalid"] and not s["rresp"]
            assert (s["rdata"] & MASK128, s["ruser"]) == (expected, expected_tag)
        await b.step(axi_rready=0)


@cocotb.test(skip=not RVY)
async def capability_store_and_load_keep_the_tag(dut: Any) -> None:
    """Every tag is clear after reset; a store's tag and bytes come back."""
    b = Bench(dut)
    await b.reset()
    for granule in range(8):
        assert (await b.cap_load(BASE + 16 * granule))[1] == 0
    for granule in range(8):
        value = CAP ^ (granule * 0x0101_0101_0101_0101_0101_0101_0101_0101)
        await b.cap_store(BASE + 16 * granule, value, granule & 1)
    for granule in range(8):
        value = CAP ^ (granule * 0x0101_0101_0101_0101_0101_0101_0101_0101)
        assert await b.cap_load(BASE + 16 * granule) == (value, granule & 1)
        # A dword read of either half returns the data and no tag.
        assert await b.read(BASE + 16 * granule + 8, 3) == (value >> 64, 0)
    # A capability store with a clear tag clears a set one.
    await b.cap_store(BASE + 16, ~CAP & MASK128, 0)
    assert await b.cap_load(BASE + 16) == (~CAP & MASK128, 0)
    assert (await b.cap_load(BASE + 48))[1] == 1


@cocotb.test(skip=not RVY)
async def every_other_store_clears_the_tag(dut: Any) -> None:
    """Check that a store of any size at any offset clears its granule's tag and no other."""
    b = Bench(dut)
    await b.reset()
    for size in range(4):
        for offset in range(0, 16, 1 << size):
            await b.cap_store(BASE, CAP, 1)
            await b.cap_store(BASE + 16, CAP, 1)
            await b.cap_store(BASE + 32, CAP, 1)
            data = 0xA5C3_0FF0_1E2D_3C4B & ((1 << (8 << size)) - 1)
            await b.write(BASE + 16 + offset, data, size)
            mask = ((1 << (8 << size)) - 1) << (8 * offset)
            expect = (CAP & ~mask) | (data << (8 * offset))
            assert await b.cap_load(BASE + 16) == (expect, 0), (size, offset)
            assert await b.cap_load(BASE) == (CAP, 1)
            assert await b.cap_load(BASE + 32) == (CAP, 1)
    # A 16-byte store that does not write all 16 bytes sets no tag, and a
    # store with no strobe at all leaves the granule as it was.
    for strb in (0x7FFF, 0xFFFE, 0xFF00, 0x00FF, 0x0100):
        await b.cap_store(BASE + 16, CAP, 1)
        await b.write(BASE + 16, 0, 4, strb=strb, user=1 << 1)
        value, tag = await b.cap_load(BASE + 16)
        assert tag == 0, hex(strb)
        for byte in range(16):
            got = (value >> (8 * byte)) & 0xFF
            assert got == (0 if (strb >> byte) & 1 else (CAP >> (8 * byte)) & 0xFF)
    await b.cap_store(BASE + 16, CAP, 1)
    await b.write(BASE + 16, 0, 4, strb=0, user=1 << 1)
    assert await b.cap_load(BASE + 16) == (CAP, 1)


@cocotb.test(skip=not RVY)
async def only_the_window_takes_a_capability_access(dut: Any) -> None:
    """Check that a capability-width access outside the low RAM, or misaligned, is an error."""
    b = Bench(dut)
    await b.reset()
    window = 1 << len(dut.gen_bram_window_tags.bram_tags.i_x_granule) + 4
    await b.cap_store(window - 16, CAP, 1)
    assert await b.cap_load(window - 16) == (CAP, 1)
    # Just past the RAM, the MMIO window, the APLIC and the IMSIC.
    for addr in (window, 0x4000_0000, 0x4000_0040, 0x0C00_0000, 0x2400_0000):
        await b.write(addr, CAP, 4, user=1, status=3)
        _, user = await b.read(addr, 4, status=3)
        assert user == 0
    # Misaligned inside the window: refused, and nothing is written.
    await b.cap_store(BASE, CAP, 1)
    await b.cap_store(BASE + 16, CAP, 1)
    await b.write(BASE + 8, 0, 4, user=0xF, status=3)
    _, user = await b.read(BASE + 8, 4, status=3)
    assert user == 0
    assert await b.cap_load(BASE) == (CAP, 1)
    assert await b.cap_load(BASE + 16) == (CAP, 1)
    # The user bits of any other read or write mean nothing.
    await b.write(BASE + 64, 0x55, 3, user=0xF)
    assert await b.read(BASE + 64, 3) == (0x55, 0)
    value, tag = await b.cap_load(BASE + 64)
    assert (value & ((1 << 64) - 1), tag) == (0x55, 0)


@cocotb.test(skip=not RVY)
async def programming_port_write_clears_the_tag(dut: Any) -> None:
    """Check that a word written through the programming port clears its granule's tag."""
    b = Bench(dut)
    await b.reset()
    for word in range(4):
        for granule in range(3):
            await b.cap_store(BASE + 16 * granule, CAP, 1)
        land = b.prog_write(2, BASE + 16 + 4 * word, 0xDEAD_0000 + word)
        while b.cycle <= land + 1:
            await b.step()
        expect = (CAP & ~(0xFFFF_FFFF << (32 * word))) | (
            (0xDEAD_0000 + word) << (32 * word)
        )
        assert await b.cap_load(BASE + 16) == (expect, 0), word
        assert await b.cap_load(BASE) == (CAP, 1)
        assert await b.cap_load(BASE + 32) == (CAP, 1)


@cocotb.test(skip=not RVY)
async def programming_port_write_beside_a_capability_access(dut: Any) -> None:
    """Check that a tag is never left on, or returned with, bytes the other port wrote."""
    b = Bench(dut)
    await b.reset()
    word = 0x5EED_F00D
    kept = cleared = 0
    for target in range(4):
        # (cycles from now to the programming write, cycles to the access)
        for lead, gap in [(n, 0) for n in range(16)] + [(0, n) for n in range(1, 16)]:
            # A store while the programming port writes one word of its granule.
            await b.cap_store(BASE, ~CAP & MASK128, 0)
            land = b.prog_write(lead, BASE + 4 * target, word)
            for _ in range(gap):
                await b.step()
            await b.cap_store(BASE, CAP, 1)
            while b.cycle <= land + 1:
                await b.step()
            value, tag = await b.cap_load(BASE)
            if tag:
                assert value == CAP, (target, lead, gap, hex(value))
                kept += 1
            else:
                cleared += 1
            # A load while it writes.
            await b.cap_store(BASE, CAP, 1)
            land = b.prog_write(lead, BASE + 4 * target, word)
            for _ in range(gap):
                await b.step()
            value, tag = await b.cap_load(BASE)
            if tag:
                assert value == CAP, (target, lead, gap, hex(value))
            while b.cycle <= land + 1:
                await b.step()
            assert (await b.cap_load(BASE))[1] == 0
    assert kept and cleared, (kept, cleared)


@cocotb.test(skip=not RVY)
async def cpu_reset_clears_every_tag(dut: Any) -> None:
    """Check that a reset of the CPU alone sweeps the store; the bus waits for the sweep."""
    b = Bench(dut)
    await b.reset()
    window = 1 << len(dut.gen_bram_window_tags.bram_tags.i_x_granule) + 4
    places = (0, 16, BASE, BASE + 16, window - 16)
    for addr in places:
        await b.cap_store(addr, CAP, 1)
        assert await b.cap_load(addr) == (CAP, 1)
    for _ in range(4):
        await b.step(rst=1)
    for _ in range(16):
        await b.step(rst=0)
        if b.sweeping():
            break
    assert b.sweeping() and not int(dut.local_ready.value)
    # The first request after the reset waits for the sweep; data survives.
    for addr in places:
        assert await b.cap_load(addr) == (CAP, 0)
    assert int(dut.local_ready.value) or int(dut.local_state_q.value) != 0

    # A reset in each cycle around a store, with the store's data arriving
    # before, with or after it.
    late = 0
    for w_delay in (0, 1, 2, 6):
        for delay in range(0, 8):
            await b.cap_store(BASE, ~CAP & MASK128, 0)
            for _ in range(200):
                s = await b.step(axi_awvalid=1, axi_awaddr=BASE, axi_awsize=4)
                if s["awready"]:
                    break
            dut.i_axi_awvalid.value = 0
            start = b.cycle
            reset_at = start + delay
            sent = False
            for _ in range(20000):
                send = not sent and b.cycle >= start + w_delay
                s = await b.step(
                    rst=int(reset_at <= b.cycle < reset_at + 4),
                    axi_wvalid=int(send),
                    axi_wdata=CAP << (8 * (BASE & 63)),
                    axi_wstrb=0xFFFF << (BASE & 63),
                    axi_wuser=(1 << ((BASE & 63) >> 4)) if send else 0,
                    axi_bready=1,
                )
                sent = sent or (send and bool(s["wready"]))
                if s["bvalid"]:
                    break
            else:
                raise AssertionError("the store did not complete")
            done_at = b.cycle
            swept = not int(dut.gen_bram_window_tags.bram_tags.o_sweeping.value)
            dut.i_axi_bready.value = 0
            dut.i_axi_wvalid.value = 0
            dut.i_axi_wuser.value = 0
            while b.cycle < reset_at + 8:
                await b.step(rst=int(reset_at <= b.cycle < reset_at + 4))
            late += int(done_at > reset_at + 4 and swept)
            # Every transaction from before the reset has completed: the CPU
            # asks for the clear, and reads only after done. The store's tag
            # is gone whether it executed before the reset, during the sweep
            # that follows it, or after that sweep.
            await b.clear_tags()
            assert await b.cap_load(BASE) == (CAP, 0), (w_delay, delay)
    dut._log.info(f"stores accepted after the reset's own sweep: {late}")
    assert late, "no case held a store through the reset's sweep"

    # The local bus takes nothing from the request to done.
    await b.cap_store(BASE, CAP, 1)
    for _ in range(4):
        await b.step(rst=1)
    await b.step(rst=0)
    await b.sweep()
    assert await b.cap_load(BASE) == (CAP, 0)
    await b.cap_store(BASE, CAP, 1)
    for _ in range(3):
        await b.step(tag_clear_req=1)
    for _ in range(200):
        s = await b.step(axi_arvalid=1, axi_araddr=BASE, axi_arsize=4)
        if s["arready"]:
            break
    dut.i_axi_arvalid.value = 0
    answered = None
    for cycle in range(40000):
        s = await b.step(axi_rready=1)
        if int(dut.o_tag_clear_done.value) and answered is None:
            answered = cycle
        if s["rvalid"]:
            assert answered is not None and cycle > answered
            assert s["ruser"] == 0 and s["rresp"] == 0
            break
    else:
        raise AssertionError("the read did not complete")
    await b.step(axi_rready=0, tag_clear_req=0)


class ClearRequester:
    """The CPU's side of the tag clear, on its own clock (cpu_axi_master TAG_CLEAR)."""

    def __init__(self, dut: Any) -> None:
        """Start outside a reset epoch's clear."""
        self.dut = dut
        self.outstanding = 0  # transactions of the CPU without their response
        self.request = 0
        self.cleared = False
        self.clears = 0

    async def run(self) -> None:
        """Ask once per reset, with nothing owed and the last answer gone."""
        dut = self.dut
        while True:
            await RisingEdge(dut.i_cpu_clk)
            if int(dut.o_cpu_rst.value) or int(dut.o_cpu_axi_rst.value):
                self.request, self.cleared = 0, False
            elif not self.cleared:
                done = int(dut.o_tag_clear_done.value)
                if self.request and done:
                    self.request, self.cleared = 0, True
                    self.clears += 1
                elif not self.request and not done and not self.outstanding:
                    self.request = 1
            dut.i_tag_clear_req.value = self.request


@cocotb.test(skip=not (RVY and SPLIT_CLOCK))
@cocotb.parametrize(soc_ns=[3, 7, 10, 31])
async def split_clock_resets_clear_every_tag(dut: Any, soc_ns: int) -> None:
    """No tag outlives a reset with separate CPU and SoC clocks.

    A second reset lands in each phase of the first one's sweep and clear, so
    a request or an answer from before it can still be in a synchroniser when
    the sides leave reset. The CPU then reads only after its own clear. The
    CPU's clock period is a bench step, 10 ns.
    """
    b = Bench(dut)
    await b.reset(soc_ns=soc_ns)
    cpu = ClearRequester(dut)
    cocotb.start_soon(cpu.run())
    sweeping = dut.gen_bram_window_tags.bram_tags.o_sweeping
    rows = 1 << len(dut.gen_bram_window_tags.bram_tags.sweep_q)
    window = 1 << len(dut.gen_bram_window_tags.bram_tags.i_x_granule) + 4
    places = (0, BASE, window - 16)

    async def cleared() -> None:
        for _ in range(40000):
            if cpu.cleared:
                return
            await b.step()
        raise AssertionError("the tag clear did not complete")

    async def pulse(cycles: int) -> None:
        for _ in range(cycles):
            await b.step(rst=1)
        await b.step(rst=0)

    # CPU cycles from the first reset to the second: none, then around the
    # release, the request, the end of each sweep and the answer.
    sweep = rows * soc_ns // 10
    gaps = [0, *range(1, 41, 3), sweep // 2, *range(sweep, sweep + 60, 5)]
    gaps += range(2 * sweep, 2 * sweep + 60, 7)
    seen = set()
    for index, gap in enumerate(gaps):
        await cleared()
        for addr in places:
            await b.cap_store(addr, CAP, 1)
            assert await b.cap_load(addr) == (CAP, 1)
        await pulse(1 + index % 3)
        if gap:
            for _ in range(gap):
                await b.step()
            seen.add((cpu.request, int(sweeping.value), int(cpu.cleared)))
            await pulse(1 + index % 2)
        # Both sides are in reset before the CPU can count itself cleared.
        for _ in range(60):
            await b.step()
        await cleared()
        for addr in places:
            assert await b.cap_load(addr) == (CAP, 0), (hex(addr), gap, soc_ns)
    dut._log.info(f"second reset met (request, sweeping, cleared): {sorted(seen)}")
    assert cpu.clears >= len(gaps)
    # During a request's sweep, before a request, and after the clear.
    assert {(1, 1, 0), (0, 0, 1)} <= seen, seen


@cocotb.test(skip=not RVY)
async def store_before_a_reset_lands_before_an_image(dut: Any) -> None:
    """Check that a write the bus took before a CPU reset is done before the reset ends.

    An image loader writes the RAM through the programming port while the CPU
    is held in reset. A write still owed then would overwrite the image after
    the reset. No tag of the old program is left anywhere, nor one that its
    last store carried.
    """
    b = Bench(dut)
    await b.reset()
    window = 1 << len(dut.gen_bram_window_tags.bram_tags.i_x_granule) + 4
    others = (0, BASE - 16, BASE + 16, window - 16)
    lane = BASE & (b.bus_bytes - 1)
    in_reset = 0
    for size, strobe, user in ((4, 0xFFFF, 1 << (lane >> 4)), (3, 0xFF, 0)):
        for w_delay in (0, 2):
            for delay in range(-2, 8):
                for addr in others:
                    await b.cap_store(addr, CAP, 1)
                start = b.cycle + 4
                taken = sent = False
                bound = 0
                # The reset is held until the image is written.
                for _ in range(400):
                    in_flight = b.cycle >= start
                    held = b.cycle >= start + delay
                    s = await b.step(
                        rst=int(held),
                        axi_awvalid=int(in_flight and not taken),
                        axi_awaddr=BASE,
                        axi_awsize=size,
                        axi_wvalid=int(b.cycle >= start + w_delay and not sent),
                        axi_wdata=CAP << (8 * lane),
                        axi_wstrb=strobe << lane,
                        axi_wuser=user,
                        axi_bready=1,
                    )
                    # Sampled before the edge that takes each beat.
                    if in_flight and s["awready"]:
                        taken = True
                    if b.cycle - 1 >= start + w_delay and s["wready"]:
                        sent = True
                    if s["bvalid"]:
                        break
                    bound += 1
                else:
                    raise AssertionError(
                        f"owed through the reset: {size} {w_delay} {delay}"
                    )
                in_reset += int(held)
                await b.step(rst=1, axi_bready=0, axi_wuser=0)
                assert not b.sweeping()
                image = [0x1357_0000 + 16 * (delay + 2) + word for word in range(4)]
                for word, data in enumerate(image):
                    land = b.prog_write(2, BASE + 4 * word, data)
                    while b.cycle <= land + 1:
                        await b.step(rst=1)
                await b.step(rst=0)
                await b.sweep()
                await b.clear_tags()
                expect = sum(data << (32 * word) for word, data in enumerate(image))
                assert await b.cap_load(BASE) == (expect, 0), (size, w_delay, delay)
                for addr in others:
                    assert await b.cap_load(addr) == (CAP, 0), hex(addr)
    assert in_reset
