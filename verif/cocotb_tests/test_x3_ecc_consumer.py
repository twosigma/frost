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

"""Exercise accepted reports at the real memory error registers."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.test_x3_ecc_reader import (
    CE_CNT,
    CE_FFA_HI,
    CE_FFA_LO,
    CTRL_BASE,
    ECC_ON_OFF,
    ECC_STATUS,
    RESP_DECERR,
    RESP_EXOKAY,
    RESP_OKAY,
    RESP_SLVERR,
    UE_FFA_HI,
    UE_FFA_LO,
    Reports,
    _start,
    failing_address_register,
)

CE = 0x81234000
UE = 0x82345680


async def cycle(dut: Any, reset: bool = False) -> None:
    """Advance from falling edge to falling edge."""
    dut.i_consumer_rst.value = int(reset)
    await FallingEdge(dut.i_clk)


async def read(
    dut: Any, addr: int, data: int, *, hold: bool = False, response: int = RESP_OKAY
) -> None:
    """Stall both presentation and response, including a reset on a stalled offer."""
    for _ in range(12):
        if dut.o_arvalid.value:
            break
        await cycle(dut, hold)
    assert dut.o_arvalid.value and int(dut.o_araddr.value) == CTRL_BASE + addr
    await cycle(dut, hold)
    assert dut.o_arvalid.value and int(dut.o_araddr.value) == CTRL_BASE + addr
    dut.i_arready.value = 1
    await cycle(dut, hold)
    dut.i_arready.value = 0
    assert not dut.o_arvalid.value and dut.o_rready.value
    await cycle(dut, hold)
    dut.i_rdata.value = data
    dut.i_rresp.value = response
    dut.i_rvalid.value = 1
    await cycle(dut, hold)
    dut.i_rvalid.value = 0


async def capture(dut: Any, ce: bool) -> None:
    """Interrupt a capture between repeated halves."""
    value = failing_address_register(CE if ce else UE, 1)
    for repeat in (False, True):
        await read(dut, CE_FFA_HI if ce else UE_FFA_HI, value >> 32, hold=repeat)
        await read(dut, CE_FFA_LO if ce else UE_FFA_LO, value & 0xFFFF_FFFF)


async def write(dut: Any, addr: int, order: str, *, response: int = RESP_OKAY) -> None:
    """Take both halves before several cycles of reset and a delayed B."""
    assert dut.o_awvalid.value and dut.o_wvalid.value
    assert int(dut.o_awaddr.value) == CTRL_BASE + addr
    assert int(dut.o_wdata.value) == (2 if addr == ECC_STATUS else 1)
    dut.i_awready.value = int(order != "w")
    dut.i_wready.value = int(order != "aw")
    await cycle(dut, True)
    assert bool(dut.o_wvalid.value) == (order == "aw")
    assert bool(dut.o_awvalid.value) == (order == "w")
    dut.i_awready.value = dut.i_wready.value = 1
    await cycle(dut)
    dut.i_awready.value = dut.i_wready.value = 0
    for _ in range(7):
        assert not (dut.o_awvalid.value or dut.o_wvalid.value)
        await cycle(dut, True)
    dut.i_bvalid.value = 1
    dut.i_bresp.value = response
    await cycle(dut, True)
    dut.i_bvalid.value = 0


async def mmio(dut: Any, addr: int) -> int:
    """Read a register pair without advancing the clock."""
    dut.i_rd_offset.value = addr
    await Timer(1, unit="ps")
    return int(dut.o_rd_pair.value)


async def boot(dut: Any) -> Reports:
    """Read CAPS while the consumer is held."""
    dut.i_wr_en.value = 0
    dut.i_wr_offset.value = dut.i_wr_data.value = dut.i_rd_offset.value = 0
    await _start(dut)
    reports = Reports(dut)
    await read(dut, ECC_ON_OFF, 1, hold=True)
    for _ in range(24):
        await cycle(dut, True)
        assert dut.o_active.value and not dut.o_arvalid.value
    assert await mmio(dut, 16) == 0
    return reports


@cocotb.test()
@cocotb.parametrize(
    order=("aw", "w", "both"),
    failure=(
        (None, RESP_OKAY),
        (ECC_STATUS, RESP_EXOKAY),
        (ECC_STATUS, RESP_SLVERR),
        (ECC_STATUS, RESP_DECERR),
        (CE_CNT, RESP_EXOKAY),
        (CE_CNT, RESP_SLVERR),
        (CE_CNT, RESP_DECERR),
    ),
)
async def test_maintenance(
    dut: Any, order: str, failure: tuple[int | None, int]
) -> None:
    """A write can take effect even if B is delayed or reports failure."""
    fail, response = failure
    reports = await boot(dut)
    await cycle(dut)
    await read(dut, ECC_STATUS, 3, hold=True)
    await read(dut, CE_CNT, 128)
    await capture(dut, True)
    await write(
        dut, ECC_STATUS, order, response=response if fail == ECC_STATUS else RESP_OKAY
    )
    if fail != ECC_STATUS:
        await capture(dut, False)
        await write(
            dut, CE_CNT, order, response=response if fail == CE_CNT else RESP_OKAY
        )
    for _ in range(12):
        await cycle(dut, True)
        assert await mmio(dut, 16) == 0 and reports.polls == 0
    # Simultaneous STATUS clear loses to the accepted report.
    dut.i_wr_en.value = 1
    dut.i_wr_offset.value = 4
    dut.i_wr_data.value = 63
    await cycle(dut)
    assert await mmio(dut, 16) == (1 << 32) + 128
    assert (await mmio(dut, 0)) >> 32 == (19 if fail == ECC_STATUS else 51)
    assert await mmio(dut, 32) == CE
    assert await mmio(dut, 40) == (0 if fail == ECC_STATUS else UE)
    assert await mmio(dut, 56) == int(fail is None)
    dut.i_wr_en.value = 0
    if fail is None:
        await cycle(dut)
        assert dut.o_arvalid.value
        await read(dut, ECC_STATUS, 1)
        await read(dut, CE_CNT, 1)
        await cycle(dut)
        assert await mmio(dut, 16) == (1 << 32) + 128
        assert reports.polls == 2
    else:
        for _ in range(20):
            await cycle(dut)
            assert not (
                dut.o_active.value or dut.o_arvalid.value or dut.o_awvalid.value
            )
        assert reports.polls == 0
    assert reports.ue_count == 1 and reports.ce_total == 128


@cocotb.test()
@cocotb.parametrize(response=(RESP_EXOKAY, RESP_SLVERR, RESP_DECERR))
async def test_sticky_and_rearm(dut: Any, response: int) -> None:
    """Each boot accepts sticky UE once, even across a suppressed high sample."""
    reports = await boot(dut)
    for count, expected in ((127, 127), (127, 0)):
        await read(dut, ECC_STATUS, 1)
        await read(dut, CE_CNT, count)
        await capture(dut, False)
        await cycle(dut)
        assert await mmio(dut, 16) == (1 << 32) + expected
        assert not dut.o_irq.value
        dut.i_wr_en.value = 1
        dut.i_wr_offset.value = 8
        dut.i_wr_data.value = 63
        await cycle(dut)
        assert dut.o_irq.value
        dut.i_wr_offset.value = 4
        await cycle(dut)
        assert not dut.o_irq.value
        dut.i_wr_en.value = 0
        await read(dut, ECC_STATUS, 1)
        await read(dut, CE_CNT, count)
        await cycle(dut, True)
        await cycle(dut)
        assert await mmio(dut, 16) == 0
    assert reports.ue_count == 2
    await read(dut, ECC_STATUS, 0)
    await read(dut, CE_CNT, 1)
    await cycle(dut)
    await read(dut, ECC_STATUS, 1)
    await read(dut, CE_CNT, 2)
    await capture(dut, False)
    await cycle(dut)
    assert reports.ue_count == 3
    await read(dut, ECC_STATUS, 1)
    await read(dut, CE_CNT, 0, hold=True, response=response)
    await cycle(dut)
    assert await mmio(dut, 16) == 1 << 32 and await mmio(dut, 40) == 0
    assert await mmio(dut, 56) == 0
    assert reports.ue_count == 4 and not dut.o_active.value
    await RisingEdge(dut.i_clk)
