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

"""Read performance counters from M-mode programs running on cpu_top.

Only the external CPU and memory interfaces are driven. Internal probes
identify the selector change, home retries and exact reset boundary.
"""

from typing import Any

import cocotb

from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from encoders.instruction_encode import enc_i, enc_j, enc_lui

MCOUNTINHIBIT = 0x320
MHPMEVENT3 = 0x323
MHPMCOUNTER3 = 0xB03
MIP = 0x344
MPERF_SEL = 0x7C0
MPERF_CTL = 0x7C1
MPERF_DATA = 0xFC0
MPERF_DATAH = 0xFC1
MINH, OF, LCOFI = 1 << 62, 1 << 63, 1 << 13
MASK64 = (1 << 64) - 1
MMIO, CACHED = 0x40000000, 0x80000000
FENCE = 0x0FF0000F
CBO_CLEAN = 0x0010A00F  # cbo.clean (x1)
CBO_FLUSH = 0x0020A00F  # cbo.flush (x1)
# Fields of cache_perf_pkg::cache_instance_perf_events_t.
L2_ACCESS = 1 << 11
L2_SLOT_FULL = 1 << 1


class A1SelectorOverflowError(Exception):
    """The inhibited selector's last pulse overflowed HPM3."""


class A2MaintenanceStallError(Exception):
    """Event 125 counted the clean's retry as a demand stall."""


class A3ResetAccessError(Exception):
    """Event 114 retained one access across a two-edge reset."""


@cocotb.test(expect_error=A1SelectorOverflowError)
async def selector_switch_lcofi(dut: Any) -> None:
    """Switch from inhibited CSR serialization to idle slot-2 dispatch."""
    s = System(dut, coherence=True)
    s.program(
        [
            enc_lui(10, MMIO >> 12),
            addi(1, 0, 1),
            enc_i(62, 1, 1, 1),  # slli, MINH
            addi(1, 1, 0x105),
            addi(2, 0, -1),
            addi(3, 0, 0x120),
            enc_lui(4, LCOFI >> 12),
            csr(0, 0, MCOUNTINHIBIT),
            csr(0, 1, MHPMEVENT3),
            csr(0, 2, MHPMCOUNTER3),
            csr(0, 4, MIP, 3),  # clear LCOFIP
            csr(5, 0, MHPMCOUNTER3, 2),
            csr(0, 3, MHPMEVENT3),
            csr(6, 0, MHPMCOUNTER3, 2),
            csr(7, 0, MHPMEVENT3, 2),
            csr(8, 0, MIP, 2),
            csr(0, 0, MHPMEVENT3),  # end the window before dispatching stores
            *(store(reg, 10, 8 * (reg - 5), 3) for reg in range(5, 9)),
            enc_j(0, 0),
        ]
    )
    cpu = dut.hart.cpu_inst
    agg = cpu.gen_perf_counters.perf_counter_aggregator_inst
    csrs = cpu.csr_file_inst
    switch = 0
    pulses: list[int] = []

    def observe() -> None:
        nonlocal switch
        selected = int(cpu.hpm_perf_event_select.value) & 0xFF
        if selected in (5, 32):
            assert int(cpu.csr_priv.value) == 3
            assert not int(cpu.csr_mie.value) & LCOFI
            assert not int(csrs.mcountinhibit_hpm.value) & 1
            assert not int(agg.i_dispatch_fire_2.value)
        if selected == 5 and int(csrs.mhpmevent_write.value) & 1:
            assert int(csrs.mhpmevent.value) & MASK64 == (MINH | 0x105)
            assert not int(csrs.mip_lcofip.value)
            assert int(agg.perf_event_pulse.value) & (1 << 5)
            switch = s.cycle
        if selected == 32 and int(cpu.hpm_perf_event_q.value) & 1:
            pulses.append(s.cycle)

    await s.reset()
    s.before_edge = observe
    await s.until_write(MMIO + 24)
    observed = {addr: value for _, addr, value in s.effects}
    assert switch and observed[MMIO] == MASK64
    count, event, pending = (observed[MMIO + offset] for offset in (8, 16, 24))
    dut._log.info(
        "switch=%d pulses=%s HPM3=%#x mhpmevent3=%#x mip=%#x",
        switch,
        pulses,
        count,
        event,
        pending,
    )
    result = count, event, pending & LCOFI
    if result == (0, OF | 0x120, LCOFI) and pulses == [switch + 1]:
        raise A1SelectorOverflowError("One pulse after the switch set OF and LCOFIP")
    assert result == (MASK64, 0x120, 0)


def measure_cbo(selector: int, setup: list[int], measured: list[int]) -> list[int]:
    """Prepare the cache, settle the selector and report HPM3 after the CBO."""
    return [
        enc_lui(10, MMIO >> 12),
        enc_i(1, 10, 1, 1),  # slli x1, x10, 1 gives the cached address
        addi(2, 0, 0x5A),
        *setup,
        FENCE,
        addi(4, 0, selector),
        csr(0, 4, MHPMEVENT3),
        csr(0, 0, MHPMCOUNTER3),
        *measured,
        FENCE,
        csr(5, 0, MHPMCOUNTER3, 2),
        store(5, 10, 0, 3),
        enc_j(0, 0),
    ]


@cocotb.test()
@cocotb.parametrize(operation=["clean", "flush"])
async def maintenance_writeback(dut: Any, operation: str) -> None:
    """Event 117 includes each dirty CBO write accepted from a writeback slot."""
    s = System(dut, coherence=True)
    instruction = CBO_CLEAN if operation == "clean" else CBO_FLUSH
    s.program(
        measure_cbo(0x175, [load(3, 1, 0, 3)], [store(2, 1, 0, 3), FENCE, instruction])
    )
    await s.reset()
    count = await s.until_write(MMIO)
    writes = [(addr, value) for _, addr, value in s.effects if addr >= CACHED]
    assert writes == [(CACHED, 0x5A)]
    dut._log.info("cbo.%s writes=%s L2_WRITEBACK=%d", operation, writes, count)
    assert count == 1


@cocotb.test(expect_error=A2MaintenanceStallError)
async def maintenance_retry(dut: Any) -> None:
    """Exclude a clean retrying for a writeback slot from demand stalls."""
    s = System(dut, coherence=True)
    # Four direct-mapped sets. A 1 KiB stride skips both hashed index
    # fields, evicting the two lines unrelated to the clean.
    setup = [
        store(2, 1, 0, 3),
        store(2, 1, 64, 3),
        store(2, 1, 128, 3),
        FENCE,
        load(3, 1, 1024 + 64, 3),
        load(4, 1, 1024 + 128, 3),
    ]
    s.program(measure_cbo(0x17D, setup, [CBO_CLEAN]))
    home = dut.cluster_memory.gen_coherent_tier.home
    held: list[tuple[int, int, int, int]] = []
    retries: list[int] = []
    pulses: list[int] = []

    def delay_responses() -> None:
        # Withhold both AXI B responses until the clean actually retries.
        if not retries:
            held.extend(s.replies)
            s.replies.clear()
        if int(dut.hart.cpu_inst.hpm_perf_event_select.value) & 0xFF != 125:
            return
        if int(dut.cm_l2_perf_events.value) & L2_SLOT_FULL:
            pulses.append(s.cycle)
        if int(home.retry_valid.value) and not int(home.retry_park.value):
            assert int(home.lookup_cmo_q.value) and int(home.perf_maintenance.value)
            assert int(home.decision_addr.value) == CACHED
            assert int(home.array_hit.value) and int(home.fill_free.value)
            assert int(home.wb_sent_q.value) == 0b11 and not int(home.wb_free.value)
            if not retries:
                assert sorted(reply[3] for reply in held) == [CACHED + 64, CACHED + 128]
                s.replies.extend(held)
            retries.append(s.cycle)

    await s.reset()
    s.before_edge = delay_responses
    count = await s.until_write(MMIO, timeout=3000)
    assert retries
    assert any(addr == CACHED and data == 0x5A for _, addr, data in s.effects)
    dut._log.info(
        "clean retries=%s pulses=%s L2_SLOT_FULL_STALL=%d", retries, pulses, count
    )
    if count == len(retries) and pulses == [cycle + 1 for cycle in retries]:
        raise A2MaintenanceStallError("One registered stall per clean retry")
    assert count == 0 and not pulses


@cocotb.test(expect_error=A3ResetAccessError)
async def reset_snapshot(dut: Any) -> None:
    """Reset for two edges immediately after a registered L2 access."""
    s = System(dut, coherence=True)
    s.program(
        [
            enc_lui(1, MMIO >> 12),
            enc_i(1, 1, 1, 1),
            load(2, 1, 0, 3),
            enc_j(0, 0),
        ]
    )
    snapshot_boot = s.boot + 0x100
    s.program(
        [
            addi(1, 0, 114),  # L2_ACCESS
            csr(0, 1, MPERF_SEL),
            csr(0, 1, MPERF_CTL, 5),  # csrrwi x0, mperfctl, 1
            csr(2, 0, MPERF_DATA, 2),
            csr(3, 0, MPERF_DATAH, 2),
            enc_lui(10, MMIO >> 12),
            store(2, 10, 0, 3),
            store(3, 10, 8, 3),
            enc_j(0, 0),
        ],
        snapshot_boot,
    )
    await s.reset()
    for _ in range(2000):
        await s.step()
        if int(dut.cm_l2_perf_events.value) & L2_ACCESS:
            break
    else:
        raise AssertionError("The cached load did not trigger an L2 access")

    # CPU-only reset. Keep the AXI model running and reboot in low BRAM.
    assert not int(dut.l2_perf_events.value) & L2_ACCESS
    dut.i_boot_addr.value = snapshot_boot
    dut.i_rst.value = 1
    await s.step(reset=True)
    await s.step(reset=True)
    dut.i_rst.value = 0
    assert not int(dut.link_events.o_valid.value)
    stale = bool(int(dut.l2_perf_events.value) & L2_ACCESS)

    def check_home_idle() -> None:
        assert not int(dut.cm_l2_perf_events.value)

    s.before_edge = check_home_idle
    high = await s.until_write(MMIO + 8)
    low = next(value for _, addr, value in s.effects if addr == MMIO)
    count = (high << 32) | low
    dut._log.info("invalid link access=%s L2_ACCESS snapshot=%d", stale, count)
    if count == 1 and stale:
        raise A3ResetAccessError("One pre-reset L2 access reached the snapshot")
    assert count == 0
