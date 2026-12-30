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

"""BRAM handover between the CPU's bus writes and the JTAG loader.

A CPU store to low BRAM waits behind a cache writeback whose DDR address,
data or both are stalled when a JTAG write puts the CPU in reset. The loader
must not write the BRAM until that store has landed, however long the DDR
stalls. The loader's hold command is answered no earlier. The CPU's AXI master,
the SoC bus, the BRAM and the loader are the shipping modules with the loader's
default quiet time. The BRAM controller's model strobes as soon as a write
passes the loader's gate, like the generated core.
"""

from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import RVY

HALF_PS = 1500
DDR = 0x8000_0000
WRITEBACK, STORE = 3, 32  # Cache lines use IDs below 32.
COMMAND = 0x7_FFFC  # The window's last word
HOLD, RELEASE = 0x484F4C44, 0x444F4E45
STALL = 4_500  # CPU clocks, past the 4,096 of a fixed 1,024 CPU/4 clock wait


class Bench:
    """Step both clocks and score every write on both BRAM ports."""

    def __init__(self, dut: Any) -> None:
        """Bind the harness."""
        self.dut = dut
        self.bridge = dut.loader.jtag_to_axi_bridge
        self.cycle = 0
        self.port_a: list[tuple[int, int]] = []
        self.port_b: list[tuple[int, int]] = []

    async def step(self, count: int = 1) -> None:
        """Run CPU clocks. CPU/4 rises with every fourth one."""
        dut = self.dut
        for _ in range(count):
            dut.i_clk.value = 0
            if self.cycle % 4 == 2:
                dut.i_clk_div4.value = 0
            await Timer(HALF_PS, unit="ps")
            div4 = self.cycle % 4 == 0
            if int(dut.o_port_b_we.value):
                assert not int(dut.o_port_a_we.value), "both ports write"
                self.port_b.append((self.cycle, int(dut.o_port_b_addr.value)))
            if div4 and int(dut.o_port_a_en.value) and int(dut.o_port_a_we.value):
                assert int(dut.o_soc_rst.value)
                self.port_a.append((self.cycle, int(dut.o_port_a_addr.value)))
            dut.i_clk.value = 1
            if div4:
                dut.i_clk_div4.value = 1
            await Timer(HALF_PS, unit="ps")
            self.cycle += 1

    async def until(self, condition: Any, what: str, limit: int = 200) -> None:
        """Step until a condition holds."""
        for _ in range(limit):
            if condition():
                return
            await self.step()
        raise AssertionError(f"timeout: {what}")

    async def boot(self) -> None:
        """Release the board reset and skip the idle part of the startup delay."""
        dut = self.dut
        for name in ("valid", "write", "addr", "size", "wdata", "wstrb", "id"):
            getattr(dut, f"i_req_{name}").value = 0
        dut.i_clk.value = dut.i_clk_div4.value = dut.i_rst_n.value = 0
        dut.i_ddr_awready.value = dut.i_ddr_wready.value = 1
        self.bridge.send_aw.value = self.bridge.send_w.value = 0
        if RVY:
            dut.i_stall_b.value = 0
        dut.loader.axi_to_bram_controller.early_strobe.value = 1
        await self.step(16)
        dut.i_rst_n.value = 1
        await self.step(16)
        dut.loader.programming_reset_counter.value = 0xFFF0
        await self.until(
            lambda: int(dut.loader.o_programming_rst_n.value), "startup delay"
        )
        if not int(dut.loader.o_image_load_rst_n.value):
            # An earlier test in this simulation left the CPU held.
            await self.jtag(COMMAND, RELEASE)
            await self.until(
                lambda: int(dut.loader.o_image_load_rst_n.value), "release", 1400
            )
        await self.until(lambda: int(dut.o_req_ready.value), "CPU release", 400)

    async def request(
        self, ident: int, address: int, data: int, size: int, *, write: bool = True
    ) -> None:
        """Hand the CPU's AXI master one request."""
        dut = self.dut
        lane = address % 64
        dut.i_req_id.value = ident
        dut.i_req_addr.value = address
        dut.i_req_size.value = size
        dut.i_req_write.value = int(write)
        dut.i_req_wdata.value = data << (8 * lane)
        dut.i_req_wstrb.value = ((1 << (1 << size)) - 1) << lane
        dut.i_req_valid.value = 1
        await Timer(1, unit="ps")
        await self.until(lambda: int(dut.o_req_ready.value), "request ready")
        await self.step()
        dut.i_req_valid.value = 0

    async def read(self, address: int) -> int:
        """Read one doubleword as the CPU."""
        await self.request(STORE + 1, address, 0, 3, write=False)
        dut = self.dut
        await self.until(
            lambda: (
                int(dut.o_resp_valid.value) and int(dut.o_resp_id.value) == STORE + 1
            ),
            "read response",
            # An RVY build clears the BRAM's capability tags after a CPU reset
            # and takes no request until it has.
            200 + (400 if RVY else 0),
        )
        return int(dut.o_resp_rdata.value) >> (8 * (address % 64)) & (1 << 64) - 1

    async def jtag(self, address: int, data: int) -> None:
        """Offer one JTAG write for one CPU/4 clock."""
        while self.cycle % 4 != 1:
            await self.step()
        self.bridge.address.value = address
        self.bridge.data.value = data
        self.bridge.send_aw.value = self.bridge.send_w.value = 1
        await self.step(4)
        self.bridge.send_aw.value = self.bridge.send_w.value = 0


@cocotb.test()
@cocotb.parametrize(
    # CPU clocks after which the DDR accepts the address and the data.
    stall=(
        (STALL, 0),
        (0, STALL),
        (STALL, STALL),
        (STALL, 2 * STALL),
        (2 * STALL, STALL),
    )
)
async def test_store_lands_before_loader_writes(
    dut: Any, stall: tuple[int, int]
) -> None:
    """Hold a store behind a stalled writeback and require it to land before JTAG writes."""
    b = Bench(dut)
    await b.boot()
    await b.request(STORE, 0x100, 0x1111_1111_1111_1111, 3)
    await b.step(40)
    assert await b.read(0x100) == 0x1111_1111_1111_1111
    # Each pass loads after a new hold, so an old grant must not carry over.
    for turn, row in enumerate((0x4000, 0x4008)):
        b.port_a.clear()
        b.port_b.clear()
        dut.i_ddr_awready.value = int(not stall[0])
        dut.i_ddr_wready.value = int(not stall[1])
        await b.request(WRITEBACK, DDR + 0x1000 + 64 * turn, 0x55, 6)
        await b.request(STORE, row, 0x2222_2222_2222_2222, 3)
        await b.step(20)
        assert int(dut.o_store_waiting.value) and not b.port_b, "no store is waiting"
        start = b.cycle
        await b.jtag(row, 0xA5A5_0000 + turn)
        for release, ready in sorted(
            ((stall[0], dut.i_ddr_awready), (stall[1], dut.i_ddr_wready)),
            key=lambda item: item[0],
        ):
            if not release:
                continue
            await b.step(max(0, start + release - b.cycle))
            assert int(dut.o_soc_rst.value), "the image load did not hold the CPU"
            assert int(dut.o_store_waiting.value) and not b.port_b
            assert not b.port_a, "the loader wrote while a CPU store was waiting"
            ready.value = 1
        released = b.cycle
        await b.until(lambda: b.port_a, "loader write", 1400)
        assert [address & ~7 for _, address in b.port_b] == [row]
        assert b.port_b[-1][0] < b.port_a[0][0], "the CPU store landed after JTAG"
        dut._log.info(
            "stall=%s store landed %d and JTAG wrote %d CPU clocks after the DDR accepted",
            stall,
            b.port_b[-1][0] - released,
            b.port_a[0][0] - released,
        )
        # The next write of this hold needs no second wait.
        await b.step(40)
        writes = len(b.port_a)
        await b.jtag(row + 4, 0x5A5A_0000 + turn)
        await b.step(40)
        assert len(b.port_a) == writes + 1
        await b.jtag(COMMAND, RELEASE)
        await b.until(lambda: not int(dut.o_soc_rst.value), "end of the hold")
        assert len(b.port_a) == writes + 1, "a command reached the BRAM"
        assert await b.read(row) == (0x5A5A_0000 + turn) << 32 | (0xA5A5_0000 + turn)
        assert len(b.port_b) == 1, "a CPU write followed the JTAG image"


@cocotb.test()
async def test_hold_command_waits_for_stores(dut: Any) -> None:
    """The hold command writes nothing and is answered after the CPU's last store."""
    b = Bench(dut)
    await b.boot()
    dut.i_ddr_awready.value = 0
    await b.request(WRITEBACK, DDR + 0x3000, 0x66, 6)
    await b.request(STORE, 0x6000, 0x4444_4444_4444_4444, 3)
    responses = int(b.bridge.responses.value)
    await b.jtag(COMMAND, HOLD)
    await b.step(STALL)
    assert int(dut.o_soc_rst.value) and not b.port_b
    assert int(b.bridge.responses.value) == responses, "answered before the store"
    if RVY:
        dut.i_stall_b.value = 1
    dut.i_ddr_awready.value = 1
    if RVY:
        # Address and data have left the port. The old write can still
        # reach DDR until the transport consumes its response.
        await b.step(STALL)
        assert not int(dut.o_ddr_load_enable.value)
        assert int(b.bridge.responses.value) == responses
        dut.i_stall_b.value = 0
    await b.until(
        lambda: int(b.bridge.responses.value) > responses, "hold response", 1400
    )
    assert [address & ~7 for _, address in b.port_b] == [0x6000]
    if RVY:
        assert int(dut.o_ddr_load_enable.value)
    await b.jtag(0x6000, 0x5555_5555)
    await b.step(40)
    assert [address for _, address in b.port_a] == [0x6000]
    await b.jtag(COMMAND, RELEASE)
    await b.until(lambda: not int(dut.o_soc_rst.value), "end of the hold")
    assert await b.read(0x6000) == 0x4444_4444_5555_5555


@cocotb.test()
async def test_loader_waits_for_ddr(dut: Any) -> None:
    """With a DDR that never accepts, the loader waits and the CPU stays in reset."""
    b = Bench(dut)
    await b.boot()
    dut.i_ddr_awready.value = 0
    await b.request(WRITEBACK, DDR + 0x2000, 0x77, 6)
    await b.request(STORE, 0x5000, 0x3333, 3)
    await b.jtag(0x5000, 0xC001)
    await b.step(20_000)
    assert not b.port_a and not b.port_b and int(dut.o_soc_rst.value)
    assert not int(dut.loader.gate_open.value)
