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

"""MAC reset generation reuse through the actual clock-OK synchronizers."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, First, RisingEdge, Timer

CORE_PS = 3104
MAC_PS = 6400


async def _hard_reset(dut: Any) -> None:
    # Drive the nic_core_reset_ctrl sequence with DMA idle: one drain
    # cycle, then four soft-reset cycles with restart on the first.
    dut.i_rst.value = 1
    await ClockCycles(dut.i_clk, 8, FallingEdge)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_soft_rst.value = dut.i_restart.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_restart.value = 0
    await ClockCycles(dut.i_clk, 3, FallingEdge)
    dut.i_soft_rst.value = 0
    await ClockCycles(dut.i_clk, 64, FallingEdge)


class _StaleResetAckError(AssertionError):
    """A request dropped before fresh application and the MAC never became ready."""


@cocotb.test(expect_error=_StaleResetAckError)
@cocotb.parametrize(domain=["tx", "rx"])
async def test_stale_reset_ack_on_clock_return(dut: Any, domain: str) -> None:
    """R09: require a fresh generation-1 acknowledgement after hard reset."""
    for signal in dut:
        if signal._name.startswith(("i_", "s_axis_")):
            signal.value = 0
    dut.m_axis_rx_tready.value = 0
    dut.i_tx_clk_ok.value = dut.i_rx_clk_ok.value = 1
    Clock(dut.i_clk, CORE_PS, unit="ps").start(start_high=False)
    tx = Clock(dut.i_tx_clk, MAC_PS, unit="ps")
    rx = Clock(dut.i_rx_clk, MAC_PS, unit="ps")
    tx.start(start_high=False)
    rx.start(start_high=False)
    index = int(domain == "rx")
    clock = (tx, rx)[index]
    clk = getattr(dut, f"i_{domain}_clk")
    ok = getattr(dut, f"i_{domain}_clk_ok")
    far = getattr(dut, f"u_{domain}_reset")

    def bit(signal: Any) -> int:
        return int(signal.value) >> index & 1

    # Compare delayed clock-OK and a first MAC edge just before the first
    # core sample of clock-OK with the same edge just after that sample.
    for phase in ("delayed_ok", "before", "after"):
        await _hard_reset(dut)
        assert int(dut.o_ready.value) == 3 and bit(dut.applied_gen)
        await FallingEdge(clk)
        clock.stop()
        ok.value = 0
        await ClockCycles(dut.i_clk, 8, FallingEdge)
        assert bit(dut.req) and not bit(dut.gen)
        await _hard_reset(dut)
        assert bit(dut.req) and bit(dut.gen) and not bit(dut.clk_ok)
        assert (
            int(far.o_domain_rst.value)
            and bit(dut.applied_gen)
            and bit(dut.applied_valid)
        )
        assert not bit(dut.in_reset) and not bit(dut.o_ready)

        async def resume() -> None:
            await Timer(CORE_PS // 2 + (100 if phase == "after" else -100), unit="ps")
            clock.start()

        ok.value = int(phase != "delayed_ok")
        cocotb.start_soon(resume())
        core_edge, mac_edge = RisingEdge(dut.i_clk), RisingEdge(clk)
        core = mac = 0
        dropped = released = fresh = None
        ready = 0
        while core < 80:
            edge = await First(core_edge, mac_edge)
            core += int(edge is core_edge)
            mac += int(edge is mac_edge)
            await Timer(1, unit="ps")
            if phase == "delayed_ok" and edge is mac_edge and mac == 4:
                ok.value = 1
            req, gen = bit(dut.req), bit(dut.gen)
            valid, applied = bit(dut.applied_valid), bit(dut.applied_gen)
            rst = int(far.o_domain_rst.value)
            if core <= 3 or (not req and dropped is None) or core == 80:
                dut._log.info(
                    f"{domain} {phase} c{core} m{mac} ok={bit(dut.clk_ok)} "
                    f"req/gen={req}/{gen} valid/gen={valid}/{applied} "
                    f"in_reset={bit(dut.in_reset)} rst={rst} ready={bit(dut.o_ready)}"
                )
            assert gen and (dropped is None or not req)
            if mac and valid and applied and fresh is None:
                assert mac >= 8
                fresh = mac
            if not req and dropped is None:
                dropped = mac
            if not int(far.req_arst.value) and released is None:
                released = mac
            if not rst:
                assert released is not None and mac - released >= 8
            assert not ready or bit(dut.o_ready)
            ready = bit(dut.o_ready)
            if ready:
                assert fresh is not None and not rst and not bit(dut.in_reset)
        assert mac >= 32 and bit(dut.clk_ok) and not int(far.o_domain_rst.value)
        if phase == "after" and dropped == 1 and fresh is None and not ready:
            raise _StaleResetAckError(
                f"{domain} request dropped after one edge, READY still low at c{core}"
            )
        assert ready and fresh is not None and dropped is not None and dropped >= fresh
