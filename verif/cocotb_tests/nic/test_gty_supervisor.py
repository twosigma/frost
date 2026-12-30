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

"""Exercise both production supervisors at the synchronized decision edge."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer


async def tick(d: Any, count: int = 1) -> None:
    """Settle after the supervisor decision, checking its pre-edge inputs."""
    for _ in range(count):
        await RisingEdge(d.i_clk)
        locked = bool(d.pll_lock.value and d.tx_done.value and d.rx_done.value)
        await Timer(1, unit="ps")
        if d.sig_permit_q.value:
            assert locked, "RUN granted without synchronized PLL and both helpers"
        await FallingEdge(d.i_clk)


async def until(d: Any, pin: Any, value: int = 1) -> None:
    """Bound every setup wait and fail a missing precondition."""
    for _ in range(80):
        if int(pin.value) == value:
            return
        await tick(d)
    raise AssertionError(f"{pin} never reached {value}")


async def boot(d: Any) -> None:
    """Use PHY_RESET so the same sequence works from any prior RUN state."""
    for name in ("power_good", "tx_active", "rx_active", "phy_reset", "block_lock"):
        getattr(d, "i_" + name).value = 1
    for name in ("tx_done", "rx_done", "rx_pcs_done", "pma_loopback", "pll_lock"):
        getattr(d, "i_" + name).value = 0
    Clock(d.i_clk, 8000, unit="ps").start(start_high=False)
    Clock(d.i_rx_clk, 6290, unit="ps").start(start_high=False)
    await tick(d, 4)
    await until(d, d.o_reset_all)
    await tick(d, 4)
    d.i_phy_reset.value = 0
    await until(d, d.o_reset_all, 0)
    # RX low before TX recovery cannot complete a full reset.
    d.i_rx_done.value = 1
    await tick(d, 3)
    d.i_tx_done.value = 1
    await tick(d, 4)
    assert not d.seen_rx_low_q.value
    d.i_rx_done.value = 0
    await tick(d, 4)
    assert d.seen_tx_low_q.value and d.seen_rx_low_q.value
    d.i_rx_done.value = d.i_rx_pcs_done.value = 1
    await tick(d, 4)
    assert not d.sig_permit_q.value and not d.o_rx_signal_ok.value
    # Healthy lock on the very last eligible sample beats timeout.
    await until(d, d.timer_q, 30)
    d.i_pll_lock.value = 1
    await tick(d, 2)
    assert int(d.timer_q.value) == 32 and d.pll_lock.value
    await tick(d)
    assert d.sig_permit_q.value
    await tick(d, 12)
    assert d.o_rx_signal_ok.value and d.o_tx_clk_ok.value and d.o_rx_clk_ok.value


async def pcs_retry(d: Any) -> None:
    """Drive a fresh low and high on the raw PCS completion."""
    await until(d, d.o_rx_pcs_reset)
    d.i_rx_pcs_done.value = 0
    await tick(d)
    assert d.o_rx_pcs_reset.value and d.o_rx_clk_ok.value
    await tick(d)
    assert not d.o_rx_pcs_reset.value
    await tick(d, 2)
    d.i_rx_pcs_done.value = 1
    await until(d, d.sig_permit_q)


@cocotb.test()
@cocotb.parametrize(collision=("completion", "drain", "both", "settle"))
async def change_recovery(dut: Any, collision: str) -> None:
    """Reconsider the pending reset when the loopback or PHY request changes."""
    d = dut
    await boot(d)
    full = collision in ("both", "settle")
    if collision == "settle":
        d.i_pma_loopback.value = 1
        await until(d, d.sig_permit_q, 0)
        await until(d, d.timer_q, 6)
        # Cross the PHY request just as the loopback output changes.
        d.i_phy_reset.value = 1
        await tick(d, 2)
        assert d.o_pma_loopback.value and not d.timer_q.value
    else:
        d.i_block_lock.value = 0
        await until(d, d.sig_permit_q, 0)
        assert int(d.retries_q.value) == 1
        d.i_block_lock.value = 1
        if collision == "completion":
            await until(d, d.o_rx_pcs_reset)
            d.i_rx_pcs_done.value = 0
            await tick(d, 5)
            d.i_rx_pcs_done.value = 1
        else:
            await until(d, d.timer_q, 5)
            d.i_phy_reset.value = int(full)
        d.i_pma_loopback.value = 1
        await tick(d, 2)
        assert d.loop_change.value
        if collision == "completion":
            assert d.complete.value and not d.unexpected.value
        else:
            assert int(d.timer_q.value) == 7

    assert bool(d.phy_reset.value) == full
    d.i_phy_reset.value = 0
    # A new action needs a fresh eight-cycle drain. Only a receive reset
    # waits two more cycles for the loopback pins to settle.
    for n in range(13):
        await tick(d)
        assert not d.sig_permit_q.value and not d.o_rx_signal_ok.value
        assert not d.o_rx_pcs_reset.value
        assert bool(d.o_reset_all.value) == (full and n in (8, 9))
        assert bool(d.o_reset_rx_datapath.value) == (not full and n in (10, 11))
        if not full:
            assert d.o_tx_clk_ok.value
        if n >= 8:
            assert d.o_pma_loopback.value
    # Require a fresh completion, including TX first for a full reset.
    d.i_tx_done.value = int(not full)
    d.i_rx_done.value = 0
    await tick(d, 4)
    d.i_tx_done.value = 1
    await tick(d, 4)
    assert not d.sig_permit_q.value
    d.i_rx_done.value = 1
    await until(d, d.sig_permit_q)
    await tick(d, 12)
    assert d.o_rx_signal_ok.value and d.o_tx_clk_ok.value and d.o_rx_clk_ok.value


@cocotb.test()
@cocotb.parametrize(attempt=(1, 10), offset=(-1, 0, 1))
async def retry_boundary(dut: Any, attempt: int, offset: int) -> None:
    """Recover one sample before, at or just after the eighth miss."""
    d = dut
    await boot(d)
    d.i_block_lock.value = 0
    for _ in range(attempt - 1):
        await pcs_retry(d)
    assert int(d.retries_q.value) == attempt - 1
    await until(d, d.lock_timer_q, 5 + offset)
    d.i_block_lock.value = 1
    await tick(d, 2)
    if offset == 0:
        assert d.lock_due.value and d.block_lock.value
    await tick(d)
    pcs, rx = [], []
    for n in range(16):
        assert not d.o_reset_all.value and d.o_tx_clk_ok.value
        if offset <= 0:
            assert d.sig_permit_q.value and d.o_rx_clk_ok.value
            assert not d.lock_timer_q.value and not d.retries_q.value
        if d.o_rx_pcs_reset.value:
            pcs.append(n + offset)
        if d.o_reset_rx_datapath.value:
            rx.append(n + offset)
        await tick(d)
    assert pcs == ([8, 9] if offset == 1 and attempt == 1 else [])
    assert rx == ([10, 11] if offset == 1 and attempt == 10 else [])
    if offset <= 0:
        d.i_block_lock.value = 0
        await tick(d, 9)
        assert d.sig_permit_q.value and d.lock_due.value
        await tick(d)
        assert not d.sig_permit_q.value
        await pcs_retry(d)


@cocotb.test()
@cocotb.parametrize(offset=(0, 6, 8))
async def pll_before_wait(dut: Any, offset: int) -> None:
    """Lose lock for one decision during drain, loopback settle or RX reset."""
    d = dut
    await boot(d)
    d.i_pma_loopback.value = 1
    await until(d, d.sig_permit_q, 0)
    await tick(d, offset)
    d.i_pll_lock.value = 0
    await tick(d)
    d.i_pll_lock.value = 1
    await tick(d)
    assert d.unexpected.value
    assert bool(d.o_reset_rx_datapath.value) == (offset == 8)
    # A two-edge pulse already on the pins must finish. Allow a further
    # decision and eight full drain edges, well before the 32-edge timeout.
    for n in range(11):
        await tick(d)
        assert not d.sig_permit_q.value
        assert bool(d.o_reset_rx_datapath.value) == (offset == 8 and n == 0)
        if d.o_reset_all.value:
            assert n == (10 if offset == 8 else 8)
            assert not d.o_tx_clk_ok.value and not d.o_rx_clk_ok.value
            return
    raise AssertionError("transient PLL loss failed to restart both directions")


@cocotb.test()
@cocotb.parametrize(pcs=(True, False), persistent=(True, False))
async def pll_collision(dut: Any, pcs: bool, persistent: bool) -> None:
    """Loss on an otherwise successful RX-only completion wins immediately."""
    d = dut
    await boot(d)
    if pcs:
        d.i_block_lock.value = 0
        pulse, done = d.o_rx_pcs_reset, d.i_rx_pcs_done
    else:
        d.i_pma_loopback.value = 1
        pulse, done = d.o_reset_rx_datapath, d.i_rx_done
    await until(d, pulse)
    done.value = 0
    await tick(d, 5)
    done.value = 1
    d.i_pll_lock.value = 0
    await tick(d)
    d.i_pll_lock.value = int(not persistent)
    await tick(d)
    assert d.complete.value and d.unexpected.value
    for n in range(9):
        await tick(d)
        assert not d.sig_permit_q.value and not d.o_rx_signal_ok.value
        assert bool(d.o_reset_all.value) == (n == 8)
    await tick(d, 3)
    d.i_tx_done.value = d.i_rx_done.value = 0
    await tick(d, 4)
    d.i_tx_done.value = 1
    await tick(d, 4)
    d.i_rx_done.value = 1
    d.i_pll_lock.value = 0
    # Already unlocked for the persistent case. Wait with both done high.
    if persistent:
        await tick(d, 4)
        assert d.tx_done.value and d.rx_done.value and not d.pll_lock.value
        await until(d, d.o_reset_all)
