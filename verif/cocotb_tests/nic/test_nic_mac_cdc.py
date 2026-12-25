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

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, First, RisingEdge, Timer

CORE_PS = 3104
MAC_PS = 6400
# One RX overflow (slot 0) and one TX drop (slot 4).
EVENT_TOTALS = 1 | (1 << (4 * 64))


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


async def _queue_words(dut: Any, tag: int, count: int) -> None:
    """Leave tagged words at both stalled outputs and count a MAC event each way."""
    await FallingEdge(dut.i_clk)
    dut.s_axis_tx_tvalid.value = dut.s_axis_tx_tlast.value = 1
    dut.s_axis_tx_tkeep.value = 0xFF
    dut.i_tx_csum.value = tag
    for i in range(count):
        dut.s_axis_tx_tdata.value = 0x1000 + tag + i
        await RisingEdge(dut.i_clk)
        assert int(dut.s_axis_tx_tready.value)
        await FallingEdge(dut.i_clk)
    dut.s_axis_tx_tvalid.value = 0

    await FallingEdge(dut.i_rx_clk)
    dut.i_mac_rx_tvalid.value = dut.i_mac_rx_tlast.value = 1
    dut.i_mac_rx_tkeep.value = 0xFF
    dut.i_rx_overflow.value = 1
    for i in range(count):
        dut.i_mac_rx_tdata.value = 0x2000 + tag + i
        await RisingEdge(dut.i_rx_clk)
        assert int(dut.o_mac_rx_tready.value)
        await FallingEdge(dut.i_rx_clk)
        dut.i_rx_overflow.value = 0
    dut.i_mac_rx_tvalid.value = 0
    await FallingEdge(dut.i_tx_clk)
    dut.i_tx_drop.value = 1
    await FallingEdge(dut.i_tx_clk)
    dut.i_tx_drop.value = 0

    await ClockCycles(dut.i_clk, 16, FallingEdge)
    assert int(dut.o_mac_tx_tvalid.value) and int(dut.m_axis_rx_tvalid.value)
    assert int(dut.o_mac_tx_tdata.value) == 0x1000 + tag
    assert int(dut.m_axis_rx_tdata.value) == 0x2000 + tag
    assert int(dut.o_mac_tx_csum_en.value) == tag & 1
    assert int(dut.o_mac_tx_csum_start.value) == tag & 0xFE
    assert int(dut.o_totals.value) == EVENT_TOTALS


async def _check_recovery(dut: Any) -> None:
    """Consume one fresh word each way, then keep any unexpected duplicate visible."""
    assert int(dut.o_ready.value) == 3
    await _queue_words(dut, tag=0x25, count=1)
    await FallingEdge(dut.i_tx_clk)
    dut.i_mac_tx_tready.value = 1
    await RisingEdge(dut.i_tx_clk)
    assert int(dut.o_mac_tx_tvalid.value) and int(dut.o_mac_tx_tlast.value)
    assert int(dut.o_mac_tx_tkeep.value) == 0xFF and not int(dut.o_mac_tx_tuser.value)
    await FallingEdge(dut.i_tx_clk)
    dut.i_mac_tx_tready.value = 0
    await FallingEdge(dut.i_clk)
    dut.m_axis_rx_tready.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.m_axis_rx_tvalid.value) and int(dut.m_axis_rx_tlast.value)
    assert int(dut.m_axis_rx_tkeep.value) == 0xFF
    await FallingEdge(dut.i_clk)
    dut.m_axis_rx_tready.value = 0
    await ClockCycles(dut.i_clk, 16, FallingEdge)
    assert not int(dut.o_mac_tx_tvalid.value) and not int(dut.m_axis_rx_tvalid.value)
    assert int(dut.o_totals.value) == EVENT_TOTALS


@cocotb.test()
@cocotb.parametrize(domain=["tx", "rx"])
async def test_fresh_reset_ack_on_clock_return(dut: Any, domain: str) -> None:
    """Require a fresh generation-1 acknowledgement after hard reset."""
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
        # Leave data in the FIFOs behind the stalled outputs, including
        # checksum entries distinct from the first post-reset frame.
        await _queue_words(dut, tag=0x10, count=8)
        await FallingEdge(clk)
        clock.stop()
        stalled = int(dut.o_mac_tx_tdata.value)
        ok.value = 0
        await ClockCycles(dut.i_clk, 8, FallingEdge)
        assert bit(dut.req) and not bit(dut.gen)
        assert int(dut.o_totals.value) == EVENT_TOTALS
        await _hard_reset(dut)
        assert bit(dut.req) and bit(dut.gen) and not bit(dut.clk_ok)
        assert bit(dut.applied_gen)
        assert not bit(dut.applied_valid), "stale acknowledgement while clock stopped"
        assert not bit(dut.in_reset) and not bit(dut.o_ready)

        async def resume() -> None:
            await Timer(CORE_PS // 2 + (100 if phase == "after" else -100), unit="ps")
            clock.start()

        ok.value = int(phase != "delayed_ok")
        cocotb.start_soon(resume())
        core_edge, mac_edge = RisingEdge(dut.i_clk), RisingEdge(clk)
        core = mac = 0
        dropped = released = fresh = None
        ready = isolated = 0
        while core < 80:
            edge = await First(core_edge, mac_edge)
            core += int(edge is core_edge)
            mac += int(edge is mac_edge)
            await Timer(1, unit="ps")
            if phase == "delayed_ok" and edge is mac_edge and mac == 4:
                ok.value = 1
            req, gen = bit(dut.req), bit(dut.gen)
            valid, applied = bit(dut.applied_valid), bit(dut.applied_gen)
            rst = int(far.o_isolate.value)
            if core <= 3 or (not req and dropped is None) or core == 80:
                dut._log.info(
                    f"{domain} {phase} c{core} m{mac} ok={bit(dut.clk_ok)} "
                    f"req/gen={req}/{gen} valid/gen={valid}/{applied} "
                    f"in_reset={bit(dut.in_reset)} isolate={rst} ready={bit(dut.o_ready)}"
                )
            assert gen and (dropped is None or not req)
            assert int(dut.o_totals.value) == 0, "counter jumped on clock return"
            assert not int(dut.m_axis_rx_tvalid.value), "old RX word"
            # Isolation rises on the second edge of the returning clock. Until
            # then the stalled TX output may only hold the word it stopped on.
            isolated |= rst
            assert isolated or mac < 2, "isolation late on clock return"
            if int(dut.o_mac_tx_tvalid.value):
                assert domain == "tx" and not isolated, "old TX word"
                assert int(dut.o_mac_tx_tdata.value) == stalled, "TX word changed"
            if mac and valid and applied and fresh is None:
                assert mac >= 8
                fresh = mac
            if not req and dropped is None:
                assert fresh is not None, "request dropped before fresh application"
                dropped = mac
            if not int(far.req_arst.value) and released is None:
                released = mac
            if isolated and not rst:
                assert released is not None and mac - released >= 8
            assert not ready or bit(dut.o_ready)
            ready = bit(dut.o_ready)
            if ready:
                assert fresh is not None and not rst and not bit(dut.in_reset)
        assert mac >= 32 and bit(dut.clk_ok) and not int(far.o_isolate.value)
        assert ready and fresh is not None and dropped is not None and dropped >= fresh
        await _check_recovery(dut)


@cocotb.test(timeout_time=20, timeout_unit="us")
async def fault_status_changes_one_bit(dut: Any) -> None:
    """Switch between link faults without a healthy value or two bits changing at once."""
    for signal in dut:
        if signal._name.startswith(("i_", "s_axis_")):
            signal.value = 0
    dut.m_axis_rx_tready.value = 0
    dut.i_tx_clk_ok.value = dut.i_rx_clk_ok.value = 1
    for pin, period in (
        (dut.i_clk, CORE_PS),
        (dut.i_tx_clk, MAC_PS),
        (dut.i_rx_clk, 6210),
    ):
        Clock(pin, period, unit="ps").start(start_high=False)
    await _hard_reset(dut)
    rng = random.Random(13)
    fault = clear = 0  # Bit 0 is Local Fault, bit 1 Remote Fault.
    bits = int(dut.rx_status_q.value) >> 2 & 3
    assert bits == 0
    switches = set()
    for _ in range(600):
        await FallingEdge(dut.i_rx_clk)
        last, fault = fault, rng.choice((fault, 0, 1, 2))
        dut.i_rx_local_fault.value = fault & 1
        dut.i_rx_remote_fault.value = fault >> 1
        await RisingEdge(dut.i_rx_clk)
        await Timer(1, unit="ps")
        old, bits = bits, int(dut.rx_status_q.value) >> 2 & 3
        assert old ^ bits != 3, "both fault bits changed on one clock"
        assert bits & fault == fault, "a present fault is missing"
        clear = 0 if fault else clear + 1
        assert clear < 2 or bits == 0, "a fault outlived its hold"
        if last and fault and last != fault and old == last:
            assert bits == 3
            switches.add((last, fault))
    assert switches == {(1, 2), (2, 1)}


async def _start_pause(dut: Any) -> tuple[Clock, Clock, Clock]:
    """Start independent clocks with the board clock-OK indications held high."""
    for signal in dut:
        if signal._name.startswith(("i_", "s_axis_")):
            signal.value = 0
    dut.m_axis_rx_tready.value = 0
    dut.i_tx_clk_ok.value = dut.i_rx_clk_ok.value = 1
    dut.i_mac_tx_tready.value = dut.i_tx_tick.value = 1
    dut.i_pause_ctrl.value = 3
    dut.i_pause_high_water.value = 3
    dut.i_pause_low_water.value = 1
    dut.i_pause_interval.value = 4
    dut.i_rx_fifo_limit.value = 32
    clocks = (
        Clock(dut.i_clk, CORE_PS, unit="ps"),
        Clock(dut.i_tx_clk, MAC_PS, unit="ps"),
        Clock(dut.i_rx_clk, 6210, unit="ps"),
    )
    for clk in clocks:
        clk.start(start_high=False)
    await _hard_reset(dut)
    await _open(dut)
    return clocks


async def _open(dut: Any) -> None:
    """Replay RX configuration and wait for both grants and the TX level refill."""
    for _ in range(480):
        await FallingEdge(dut.i_clk)
        if int(dut.o_ready.value) == 3 and not dut.o_rx_fifo_limit_busy.value:
            break
    else:
        raise AssertionError("clock recovery did not release both generations")
    dut.i_rx_fifo_limit_wr.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_rx_fifo_limit_wr.value = 0
    for _ in range(360):
        await FallingEdge(dut.i_tx_clk)
        if (
            dut.authorized_rx.value
            and dut.consume.value
            and dut.txc_valid_q.value
            and dut.tx_en_s.value
            and dut.rx_en_s.value
        ):
            return
    raise AssertionError("PAUSE never committed")


async def _interval(dut: Any, quanta: int) -> None:
    from net10g.test_integration import frame_words

    header = bytes.fromhex("0180c200000102aabbccddee88080001")
    for data, ctrl in frame_words(header + quanta.to_bytes(2, "big")):
        await FallingEdge(dut.i_rx_clk)
        dut.i_rx_wire_valid.value = 1
        dut.i_rx_wire_data.value = data
        dut.i_rx_wire_ctrl.value = ctrl
    await FallingEdge(dut.i_rx_clk)
    dut.i_rx_wire_valid.value = 0


@cocotb.test(timeout_time=100, timeout_unit="us")
@cocotb.parametrize(park_core=[True, False])
async def silent_rx_expiry(dut: Any, park_core: bool) -> None:
    """Expire frozen demand and a long received PAUSE locally."""
    core, _, rx = await _start_pause(dut)
    rec = dut.u_recovery
    tx = dut.u_pause_tx
    await FallingEdge(dut.i_rx_clk)
    dut.i_mac_rx_tvalid.value = dut.i_mac_rx_tlast.value = 1
    dut.i_mac_rx_tkeep.value = 255
    await ClockCycles(dut.i_rx_clk, 8, FallingEdge)
    dut.i_mac_rx_tvalid.value = 0
    await _interval(dut, 0xFFFF)
    await ClockCycles(dut.i_tx_clk, 16, FallingEdge)
    assert dut.want_pause.value and dut.o_tx_paused.value and tx.pause_sent_q.value
    assert int(tx.timer_q.value) > 0x7FF00
    if park_core:
        await FallingEdge(dut.i_clk)
        core.stop()
    await FallingEdge(dut.i_rx_clk)
    rx.stop()
    # Leave TX busy and stop word ticks across the expiry edge.
    dut.i_tx_busy.value = 1
    dut.i_tx_tick.value = 0
    first = 0
    releases = 0
    for edge in range(1, 337):
        await FallingEdge(dut.i_tx_clk)
        if dut.o_rx_down_tx.value and not first:
            first = edge
            dut.i_mac_tx_tready.value = 0
        if edge >= 135:
            assert 0 < first <= 134
            assert dut.o_rx_down_tx.value and not dut.o_tx_paused.value
            assert not tx.wait_end_q.value and not tx.pend_pause.value
            assert not tx.i_pause_ev.value and not tx.i_want_pause.value
            assert not tx.i_tx_en.value and not tx.i_rx_en.value
        if edge == 145:
            dut.i_tx_tick.value = 1
            dut.i_tx_busy.value = 0
            dut.i_mac_tx_tready.value = 1
        if (
            first
            and int(tx.gen_q.value) == 1
            and tx.up_ready.value
            and tx.kind_release_q.value
        ):
            releases += 1
    assert releases <= 1 and not tx.pause_sent_q.value
    assert dut.i_rx_clk_ok.value
    if park_core:
        assert rec.trip_tx_q.value
        core.start(start_high=False)
    await ClockCycles(dut.i_clk, 20, FallingEdge)
    assert int(dut.o_ready.value) == 1 and not int(dut.o_link.value) & 128
    assert dut.o_rx_down_tx.value
    rx.start(start_high=False)
    await _open(dut)
    assert not dut.o_tx_paused.value
    await _interval(dut, 0x1234)
    await ClockCycles(dut.i_tx_clk, 12, FallingEdge)
    assert dut.o_tx_paused.value and int(dut.pause_interval_tx.value) == 0x1234


@cocotb.test(timeout_time=150, timeout_unit="us")
@cocotb.parametrize(park_tx=[True, False])
async def cancel_while_closed(dut: Any, park_tx: bool) -> None:
    """Interrupt each command with a parked peer. Only a fresh exchange can open."""
    _, tx, rx = await _start_pause(dut)
    rec = dut.u_recovery
    parked = tx if park_tx else rx
    # Freeze each toggle polarity before the receiving endpoint acknowledges.
    for index, (phase, cleared) in enumerate(((2, 0), (3, 0), (2, 1), (0, 1))):
        if index % 2:
            await _interval(dut, 0)
            await ClockCycles(dut.i_tx_clk, 16)
        await FallingEdge(dut.i_tx_clk)
        tx.stop()
        await _interval(dut, 0xDEAD)
        await _interval(dut, 0xBEEF)
        assert dut.pend_q.value and int(dut.pend_interval_q.value) == 0xBEEF
        box = dut.u_pause_ev_mbx
        assert int(box.request_q.value) == 1 - index % 2
        assert box.request_q.value != box.acknowledge_q.value
        dut.i_rx_clk_ok.value = 0
        await ClockCycles(dut.i_clk, 12, FallingEdge)
        tx.start(start_high=False)
        dut.i_rx_clk_ok.value = 1
        for _ in range(520):
            await FallingEdge(dut.i_clk)
            assert not rec.grant_q.value
            if (
                int(rec.phase_q.value) == phase
                and int(rec.clearing_done_q.value) == cleared
                and rec.fenced.value
            ):
                break
        else:
            raise AssertionError(f"missed command {index}")
        parked.stop()
        dut.i_rst.value = index % 2
        dut.i_restart.value = 1
        await ClockCycles(dut.i_clk, 8, FallingEdge)
        dut.i_rst.value = 0
        await FallingEdge(dut.i_clk)
        dut.i_restart.value = 0
        await ClockCycles(dut.i_clk, 180, FallingEdge)
        assert int(rec.phase_q.value) == 2 and not rec.grant_q.value
        parked.start(start_high=False)
        await _open(dut)
        await ClockCycles(dut.i_tx_clk, 16, FallingEdge)
        assert not dut.o_tx_paused.value and not dut.pend_q.value
        assert not box.request_q.value and not box.acknowledge_q.value


@cocotb.test(timeout_time=40, timeout_unit="us")
async def grant_skew(dut: Any) -> None:
    """Keep a first fresh RX event through delayed TX grant and two level samples."""
    _, tx, _ = await _start_pause(dut)
    rec = dut.u_recovery
    for collide in (True, False):
        dut.i_restart.value = 1
        await ClockCycles(dut.i_clk, 2, FallingEdge)
        dut.i_restart.value = 0
        for _ in range(400):
            await FallingEdge(dut.i_clk)
            if int(dut.o_ready.value) == 3:
                break
        assert int(dut.o_ready.value) == 3
        dut.i_rx_fifo_limit_wr.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_rx_fifo_limit_wr.value = 0
        for _ in range(400):
            await FallingEdge(dut.i_clk)
            assert not rec.grant_q.value and not dut.consume.value
            if (
                rec.fenced.value
                and int(rec.phase_q.value) == 0
                and int(rec.tx_applied.value) == int(rec.rx_applied.value) == 0
            ):
                break
        else:
            raise AssertionError("missing commit edge")
        if collide:
            dut.i_restart.value = 1
            await FallingEdge(dut.i_clk)
            assert not rec.grant_q.value and int(rec.phase_q.value) == 2
            continue
        tx.stop()
        await ClockCycles(dut.i_rx_clk, 6)
        assert rec.grant_q.value and dut.authorized_rx.value
        await _interval(dut, 0x3579)
        await ClockCycles(dut.i_rx_clk, 4)
        assert not dut.consume.value and not dut.o_tx_paused.value
        assert dut.u_pause_ev_mbx.request_q.value
        tx.start(start_high=False)
        held = 0
        accepted = []
        for _ in range(28):
            await FallingEdge(dut.i_tx_clk)
            if dut.pause_ev_tx.value and not dut.consume.value:
                held += 1
                assert not dut.u_pause_ev_mbx.i_dst_ready.value
            if dut.u_pause_tx.i_pause_ev.value:
                assert dut.rx_en_s.value
                accepted.append(int(dut.pause_interval_tx.value))
        assert held and accepted == [0x3579] and dut.o_tx_paused.value
