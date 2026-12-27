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

"""Exercise the VCU118 peripherals through the CPU AXI port."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, with_timeout

from cocotb_tests.axi.test_soc_axil import Bench


async def _reset(dut: Any) -> Bench:
    b = Bench(dut)
    await b.reset()
    Clock(dut.i_clk_div4, 40, unit="ns").start()
    for _ in range(20):
        await b.step(rst=1)
    for _ in range(20):
        await b.step(rst=0, ddr_status=3)
    return b


@cocotb.test()
async def peripherals(dut: Any) -> None:
    """Check independent NIC windows, SPI wire order and executable SRAM writes."""
    b = await _reset(dut)
    for base, value in ((0x40030000, 0x11223344), (0x40022000, 0x55667788)):
        assert await b.read(base) == 0x4E494301
        await b.write(base + 12, value)
    assert await b.read(0x4003000C) == 0x11223344
    assert await b.read(0x4002200C) == 0x55667788

    boot = 0x40023000
    assert await b.read(boot) == 0x801
    assert await b.read(boot + 4) == 0x46520300
    await b.write(boot, 0x600)
    assert not int(dut.o_spi_cs_n.value)
    assert await b.read(boot) == 0x600
    await b.write(boot, 1, size=0, replicate=True)
    assert await b.read(boot) == 0x601
    await b.write(boot + 1, 7, size=0, replicate=True)
    assert await b.read(boot) == 0x701
    await b.write(boot, 0, size=0, replicate=True)
    assert await b.read(boot) == 0x700
    await b.write(boot + 8, 0x9F00, strb=2)
    await b.write(boot + 12, 0xABCD, size=1, replicate=True)
    assert not (await b.read(boot + 4) & 1)
    await b.write(boot, 0x600)

    async def peer(bits: int, response: int) -> int:
        transmitted = 0
        for index in range(bits):
            dut.i_spi_miso.value = (response >> (bits - index - 1)) & 1
            await RisingEdge(dut.o_spi_sck)
            transmitted = (transmitted << 1) | int(dut.o_spi_mosi.value)
            await FallingEdge(dut.o_spi_sck)
        return transmitted

    for offset, bits, tx, rx, expected in (
        (8, 8, 0x9F, 0xA5, 0xA5),
        (12, 32, 0x12345678, 0x89ABCDEF, 0xEFCDAB89),
    ):
        task = cocotb.start_soon(peer(bits, rx))
        await b.write(boot + offset, tx)
        for _ in range(200):
            if not (await b.read(boot + 4)) & 1:
                break
        else:
            raise AssertionError("SPI transfer did not finish")
        assert await with_timeout(task, 1, "us") == tx
        assert await b.read(boot + offset) == expected
    await b.write(boot, 0x601)
    assert int(dut.o_spi_cs_n.value)

    await b.write(boot + 16, 0x4104)
    await b.write(boot + 17, 0x40, size=0, replicate=True)
    assert await b.read(boot + 16) == 0x4004
    await b.write(boot + 16, 0, size=0, replicate=True)
    assert await b.read(boot + 16) == 0x4000
    await b.write(boot + 20, 0xA5, size=0, replicate=True)
    assert await b.read(boot + 20) == 0
    assert await b.read(boot + 16) == 0x4000
    for word in (0x00000013, 0xABCDEF01, 0x76543210):
        await b.write(boot + 20, word)
        for _ in range(100):
            if not (await b.read(boot + 4)) & 2:
                break
        else:
            raise AssertionError("SRAM programming did not finish")
    assert await b.read(boot + 16) == 0x400C
    for address, word in ((0x4000, 0x13), (0x4004, 0xABCDEF01), (0x4008, 0x76543210)):
        assert await b.read(address) == word


@cocotb.test()
async def peripheral_interrupts(dut: Any) -> None:
    """Deliver all five real source wires through the delegated APLIC."""
    b = await _reset(dut)
    root, child = 0x44000000, 0x44008000
    uart, rj45, dma, qsfp, memerr = (
        0x40001000,
        0x40022000,
        0x40020000,
        0x40030000,
        0x40021000,
    )
    priorities = {1: 5, 2: 3, 3: 1, 4: 3, 5: 2}
    identities = {1: 63, 2: 32, 3: 1, 4: 31, 5: 47}
    active: set[int] = set()
    messages: list[tuple[int, int]] = []

    async def observe() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if int(dut.o_cpu_msi_valid.value):
                level = int(dut.o_cpu_msi_level.value)
                messages.append((level, int(dut.o_cpu_msi_id.value)))

    async def check_direct() -> None:
        bits = sum(1 << source for source in active)
        assert await b.read(child + 0x1D00) == bits  # rectified wires
        assert await b.read(child + 0x1C00) == bits  # pending
        assert await b.read(root + 0x1C00) == 0
        assert int(dut.o_cpu_seip.value) == bool(active)
        assert int(dut.o_cpu_interrupts.value) == 0
        top = 0
        if active:
            priority, source = min((priorities[s], s) for s in active)
            top = (source << 16) | priority
        # A level stays pending through a claim and through R backpressure.
        assert await b.read(child + 0x401C) == top
        assert await b.read(child + 0x4018) == top

    watcher = cocotb.start_soon(observe())
    for source, priority in priorities.items():
        await b.write(root + 4 * source, 0x400)
        await b.write(child + 4 * source, 6)  # active high
        await b.write(child + 0x3000 + 4 * source, priority)
    await b.write(child + 0x1E00, 0x3E)
    await b.write(child + 0x4000, 1)
    await b.write(child, 0x100)
    await check_direct()

    # Refused RX enables set DESC_ERR on each NIC without fetching a ring.
    for base, source in ((qsfp, 4), (rj45, 2)):
        await b.write(base + 0x24, 0)
        await b.write(base + 4, 1)
        assert await b.read(base + 0x40) & 0x10
        await b.write(base + 0x54, 0x10)
        active.add(source)
        await check_direct()
    # Either contributor alone must keep source 2 high.
    await b.step(external_interrupt=1)
    await b.write(rj45 + 0x58, 0x10)
    await check_direct()
    await b.write(rj45 + 0x54, 0x10)
    await b.step(external_interrupt=0)
    await check_direct()
    # A held DDR error is reported once, on acceptance. VCU118 has no
    # ECC reader, so use the memory-error unit's AXI read interrupt.
    await b.write(memerr + 8, 4)
    await b.address("ar", 0x80000000, b.bus_bytes.bit_length() - 1)
    for _ in range(8):
        if int(dut.o_ddr_axi_arvalid.value):
            break
        await b.step()
    assert int(dut.o_ddr_axi_arvalid.value)
    assert int(dut.o_ddr_axi_arid.value) == 1
    await b.step(ddr_axi_arready=1)
    await b.step(
        ddr_axi_arready=0,
        ddr_axi_rid=1,
        ddr_axi_rresp=2,
        ddr_axi_rlast=1,
        ddr_axi_rvalid=1,
    )
    for _ in range(3):
        assert not int(dut.o_ddr_axi_rready.value)
        await b.step()
    reply = await b.step(axi_rready=1)
    assert reply["rvalid"] and reply["rid"] == 1 and reply["rresp"] == 2
    await b.step(axi_rready=0, ddr_axi_rvalid=0)
    assert await b.read(memerr + 4) == 4
    assert await b.read(memerr + 0x18) == 1
    assert await b.read(memerr + 0x30) == 0x104
    active.add(5)
    await check_direct()
    await b.step(uart_tx_ready=1)
    await b.write(uart + 4, 2)
    assert await b.read(uart + 8) == 2
    active.add(1)
    await check_direct()
    # A zero-byte fill raises completion without needing a memory peer.
    await b.write(dma + 12, 0x80000000)
    await b.write(dma + 16, 0)
    await b.write(dma + 20, 5)
    await b.write(dma, 1)
    assert await b.read(dma) == 0xA
    active.add(3)
    await check_direct()
    assert not messages

    # Change mode with all five levels asserted. Program the MSI targets
    # while delivery is disabled, then release them together in ring order.
    await b.write(child, 4)
    for source, identity in identities.items():
        await b.write(child + 0x3000 + 4 * source, identity)
    assert not int(dut.o_cpu_seip.value)
    assert await b.read(child + 0x1C00) == 0x3E
    assert not messages
    await b.write(child, 0x104)
    await b.write(child + 0x3000, 7)  # genmsi marker
    expected = [(1, identities[s]) for s in sorted(active)] + [(1, 7)]
    assert messages == expected
    assert await b.read(child + 0x1C00) == 0
    assert await b.read(child + 0x1D00) == 0x3E

    # Re-arm both NICs after acknowledging only the secondary NIC.
    await b.write(rj45 + 0x40, 0x10)
    await b.write(child + 0x1CDC, 2)
    await b.write(child + 0x1CDC, 4)
    expected.append((1, identities[4]))
    assert messages == expected
    await b.write(qsfp + 0x40, 0x10)
    await b.write(memerr + 4, 4)
    await b.write(dma + 4, 0)
    await b.write(uart + 4, 0)
    assert await b.read(child + 0x1D00) == 0
    await b.write(child, 0x100)
    active.clear()
    await check_direct()
    assert messages == expected
    watcher.cancel()
