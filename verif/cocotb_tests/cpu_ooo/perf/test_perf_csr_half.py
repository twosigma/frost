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

"""Cycle-exact tests of the performance-counter half select and RV64 CSR state.

The harness feeds the real commit-bus register and aggregator into two scalar csr_file
instances. One returns the aggregator's preselected 32-bit half
(UsePerfCsrHalf); the reference selects the half from the full 64-bit counter.
A third instance enables vector flags. The scalar outputs must match on every
cycle. An independent predictor tracks the raw request, selector, snapshots,
and returned data on both sides of the edge.
"""

import random
from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer
from config import RVY, RVY_HYBRID

from cocotb_tests.directed import CheckedBins
from .csr_state import ADDRESSES, CSR_CASES, FCSR, FFLAGS, FRM, MSCRATCH, CsrState

MPERF_SEL = 0x7C0
MPERF_CTL = 0x7C1
MPERF_DATA = 0xFC0
MPERF_DATAH = 0xFC1
MPERF_COUNT = 0xFC2
MASK32 = (1 << 32) - 1
L1D_MISS_SUM = 119  # cache counter 13
# RV64D needs Zcd to advertise C. Only the purecap build lacks Zcd.
MISA = (
    0x8000_0000_0194_112B
    if RVY and not RVY_HYBRID
    else 0x8000_0000_0094_112F | (int(RVY) << 24)
)


class PerfHistory:
    """Predict the harness's commit and performance counter pipeline from pins."""

    def __init__(self) -> None:
        """Start with an empty request queue and zero event history."""
        self.pins: dict[str, int] = {}
        self.address = self.op = self.value = 0
        self.valid = False
        self.reset()

    def reset(self) -> None:
        """Clear registered state. The commit address captures even on reset."""
        self.selector = self.previous = self.scratch = 0
        self.mux = self.bank = self.data = 0
        self.live_dispatch = self.live_cache = 0
        self.dispatch = self.cache = self.preceding = 0
        self.dispatch_inc = self.cache_inc = self.pending = 0
        self.misses = self.old_misses = self.live_misses = self.miss_inc = 0

    def enabled(self) -> bool:
        """Apply immediate flush to the already registered request."""
        return self.valid and not self.pins.get("flush")

    def written(self, old: int) -> int:
        """Apply CSRRW, CSRRS, CSRRC or a pure read."""
        return (old, self.value, old | self.value, old & ~self.value)[self.op & 3]

    def capture(self) -> int:
        """Predict the pulse at commit, one cycle before capture."""
        return (
            self.written(0) & 1 if self.enabled() and self.address == MPERF_CTL else 0
        )

    def expected(self) -> int | None:
        """Predict all reads exercised by the performance and scratch histories."""
        if not self.enabled():
            return 0
        return {
            MPERF_DATA: self.data & MASK32,
            MPERF_DATAH: self.data >> 32,
            MPERF_SEL: self.selector,
            MPERF_CTL: 0,
            0x340: self.scratch,
            0xC01: self.pins.get("mtime", 0),
            0x7FF: 0,
        }.get(self.address)

    def edge(self) -> None:
        """Advance registers using only their old values and the driven inputs."""
        signal = self.pins
        if signal["rst"]:
            self.reset()
        else:
            # The registered mux sees pre-capture snapshots. All wrapper
            # selectors share one input. The other selected events are quiet.
            if 42 <= self.mux < 106:
                self.data = signal.get("wrapper_data", 0)
            elif self.mux == L1D_MISS_SUM:
                self.data = self.old_misses if self.bank else self.misses
            elif self.mux == 106:
                self.data = self.preceding if self.bank else self.cache
            else:
                self.data = self.dispatch if self.mux == 0 else 0
            self.mux, self.bank = self.selector & 255, self.previous
            self.live_dispatch += self.dispatch_inc
            self.live_cache += self.cache_inc
            self.live_misses = (self.live_misses + self.miss_inc) & MASK64
            self.miss_inc = signal.get("l1d_misses", 0)
            if self.pending:
                self.old_misses, self.misses = self.misses, self.live_misses
                self.dispatch = self.live_dispatch
                self.preceding, self.cache = self.cache, self.live_cache
            self.pending = self.capture()
            self.dispatch_inc = signal.get("dispatch_event", 0)
            self.cache_inc = signal.get("cache_access", 0)
            if self.enabled():
                if self.address == MPERF_SEL:
                    self.selector = self.written(self.selector)
                elif self.address == MPERF_CTL and self.op & 3:
                    self.previous = self.written(0) >> 1 & 1
                elif self.address == 0x340:
                    self.scratch = self.written(self.scratch)
        self.valid = bool(
            signal.get("raw_valid")
            and signal.get("raw_is_csr")
            and not signal.get("raw_exception")
            and not signal.get("flush")
            and not signal["rst"]
        )
        self.address = signal.get("raw_address", 0)
        self.value = signal.get("raw_value", 0)
        self.op = signal.get("raw_op", 0)

    def check(self, d: Any, cycle: int) -> None:
        """Check the address, enable and bank even when the data happens to be zero."""
        want = self.expected()
        context = (cycle, hex(self.address), self.selector, self.mux, self.bank)
        assert int(d.o_commit_address.value) == self.address, context
        assert int(d.o_read_enable.value) == self.enabled(), context
        assert int(d.o_capture.value) == self.capture(), context
        assert int(d.o_selector.value) == self.selector & 255, context
        assert int(d.o_previous.value) == self.previous, context
        assert int(d.o_perf_data.value) == self.data, context
        half = self.data >> (32 if self.address == MPERF_DATAH else 0) & MASK32
        assert int(d.o_perf_half.value) == half, context
        if want is not None:
            assert int(d.o_reference_comb.value) == want, context
            assert int(d.o_candidate_comb.value) == want, context


class CsrPathChecker:
    """Drive raw commit inputs; compare both CSR paths before and after every clock edge."""

    def __init__(self, dut: Any) -> None:
        """Bind the harness and start the diagnostic cycle counter."""
        self.dut = dut
        self.cycles = 0
        self.history = PerfHistory()

    async def step(self, **inputs: int) -> int:
        """Apply inputs, check both paths, clock one edge, and return the pre-edge data."""
        d = self.dut
        d.i_clk.value = 0
        for name, value in inputs.items():
            getattr(d, "i_" + name).value = value
        await Timer(2, unit="ns")
        self.history.pins.update(inputs)
        if self.cycles:  # The first reset edge initializes the shared pipeline.
            self.history.check(d, self.cycles)
        before = int(d.o_reference_comb.value)
        assert int(d.o_candidate_comb.value) == before
        self.history.edge()
        d.i_clk.value = 1
        await Timer(2, unit="ns")
        self.cycles += 1
        # CSR output capture is unconditional, including reset, in both paths.
        assert int(d.o_reference.value) == before
        assert int(d.o_candidate.value) == before
        assert int(d.o_candidate_comb.value) == int(d.o_reference_comb.value)
        self.history.check(d, self.cycles)
        return before

    async def idle(self, count: int = 1, **inputs: int) -> None:
        """Advance with no new valid commit while preserving other inputs."""
        for _ in range(count):
            await self.step(raw_valid=0, **inputs)

    async def access(self, address: int, value: int = 0, op: int = 0) -> int:
        """Launch one raw CSR access (a csrr by default); return its next-cycle read capture."""
        await self.step(
            raw_address=address,
            raw_value=value,
            raw_op=op,
            raw_valid=1,
            raw_is_csr=1,
            raw_exception=0,
        )
        return await self.step(raw_valid=0)


async def setup(dut: Any) -> CsrPathChecker:
    """Reset both CSR implementations and their shared upstream pipeline."""
    for name in (
        "clk",
        "rst",
        "flush",
        "raw_valid",
        "raw_is_csr",
        "raw_exception",
        "raw_address",
        "raw_op",
        "raw_rd",
        "raw_value",
        "wrapper_data",
        "dispatch_event",
        "cache_access",
        "l1d_misses",
        "vec_fp_flags",
        "vec_fp_flags_valid",
        "fp_flags",
        "fp_flags_valid",
        "mtime",
        "hpm_branches",
        "hpm_mispredicts",
        "hpm_events",
        "hpm_translation_events",
        "hpm_refill_events",
        "hpm_instret",
        "mret",
        "sret",
        "trap",
        "trap_to_s",
        "trap_pc",
        "trap_cause",
        "trap_value",
        "interrupts",
        "seip_line",
    ):
        getattr(dut, "i_" + name).value = 0
    s = CsrPathChecker(dut)
    await s.step(rst=1)
    await s.step(rst=1)
    await s.step(rst=0)
    return s


@cocotb.test()
async def test_profiling_sets_misa_x(dut: Any) -> None:
    """A nonzero misa must advertise the custom profiling extension."""
    s = await setup(dut)
    await s.access(MPERF_SEL, 5, op=5)  # csrwi mperfsel, 5
    selector = await s.access(MPERF_SEL)
    count = await s.access(MPERF_COUNT)
    misa = await s.access(0x301)
    cocotb.log.info(f"mperfsel={selector} mperfcount={count} misa={misa:#018x}")
    assert int(dut.o_priv.value) == 3 and selector == 5 and count > selector
    assert misa != 0
    assert misa & (1 << 23), "custom profiling CSRs present with misa.X clear"


@cocotb.test()
async def test_consecutive_halves_use_same_edge_payload_and_address(dut: Any) -> None:
    """Each half read pairs data and address from the same edge, even when both change."""
    s = await setup(dut)
    await s.access(MPERF_SEL, 42, 1)  # Wrapper block has controllable 64-bit data.
    await s.idle(3)
    assert int(dut.o_selector.value) == 42
    for n in range(32):
        word = ((0xA5000000 + n) << 32) | (0x5A00FF00 ^ n)
        await s.step(
            raw_address=MPERF_DATAH if n & 1 else MPERF_DATA,
            raw_valid=1,
            raw_is_csr=1,
            raw_op=0,
            raw_value=0,
            wrapper_data=word,
        )
        assert int(dut.o_perf_data.value) == word
    await s.idle(2)


@cocotb.test()
async def test_snapshot_selector_and_previous_cache_bank_phase(dut: Any) -> None:
    """CSR writes drive the selector, the snapshot capture, and the previous-bank select."""
    s = await setup(dut)
    await s.idle(7, dispatch_event=1, cache_access=1)
    await s.idle(2, dispatch_event=0, cache_access=0)
    await s.access(MPERF_CTL, 1, 1)
    await s.idle(3)
    assert await s.access(MPERF_DATA) == 7
    assert await s.access(MPERF_DATAH) == 0
    await s.access(MPERF_SEL, 106, 1)
    await s.idle(3)
    assert await s.access(MPERF_DATA) == 7
    await s.idle(3, dispatch_event=1, cache_access=1)
    await s.idle(2, dispatch_event=0, cache_access=0)
    await s.access(MPERF_CTL, 1, 1)
    await s.idle(3)
    assert await s.access(MPERF_DATA) == 10
    await s.access(MPERF_CTL, 2, 1)
    await s.idle(3)
    assert int(dut.o_previous.value) == 1
    assert await s.access(MPERF_DATA) == 7
    # Back-to-back accesses change the selector and the half address on
    # adjacent cycles. Read data lags the selector (perf README, "CSR
    # interface"), and both paths must return the same value.
    for address, value, op in (
        (MPERF_SEL, 42, 1),
        (MPERF_DATAH, 0, 0),
        (MPERF_SEL, 141, 1),
        (MPERF_DATA, 0, 0),
        (MPERF_CTL, 1, 1),
        (MPERF_DATAH, 0, 0),
    ):
        await s.step(
            raw_address=address,
            raw_value=value,
            raw_op=op,
            raw_valid=1,
            raw_is_csr=1,
            wrapper_data=0xFEDCBA9876543210,
        )
    await s.idle(4)
    assert await s.access(MPERF_DATA) == 0  # Out-of-range selector.


@cocotb.test()
async def test_mperfctl_read_keeps_previous_bank_select(dut: Any) -> None:
    """A read of mperfctl leaves the bank select; only a write sets or clears it."""
    s = await setup(dut)
    await s.access(MPERF_CTL, 2, 1)  # csrrw: select the preceding bank
    await s.idle(3)
    assert int(dut.o_previous.value) == 1
    # A csrr, or a set/clear with rs1 = x0 (dispatch clears op[1:0]): mperfctl
    # reads 0, so a write-back of the read value would clear the select.
    await s.access(MPERF_CTL)
    await s.idle(3)
    assert int(dut.o_previous.value) == 1, "a read of mperfctl cleared the bank select"
    await s.access(MPERF_CTL, 2, 3)  # csrrc with bit 1: a write, so it clears
    await s.idle(3)
    assert int(dut.o_previous.value) == 0


@cocotb.test()
async def test_flush_exception_bubbles_and_reset_keep_current_qualification(
    dut: Any,
) -> None:
    """A captured half cannot revive a killed read; reset does not clear the CSR output."""
    s = await setup(dut)
    await s.access(MPERF_SEL, 42, 1)
    await s.idle(3, wrapper_data=0xA5A5A5A55A5A5A5A)
    await s.step(
        raw_valid=1, raw_is_csr=1, raw_address=MPERF_DATAH, raw_value=0, raw_op=0
    )
    assert int(dut.o_reference_comb.value) == 0xA5A5A5A5
    # Immediate flush after commit capture masks valid before the next edge.
    dut.i_flush.value = 1
    await Timer(1, unit="ns")
    assert int(dut.o_read_enable.value) == 0
    assert int(dut.o_candidate_comb.value) == 0
    assert await s.step(raw_valid=0, flush=1) == 0
    await s.idle(1, flush=0)
    for valid, is_csr, exception in ((0, 1, 0), (1, 0, 0), (1, 1, 1)):
        await s.step(
            raw_valid=valid,
            raw_is_csr=is_csr,
            raw_exception=exception,
            raw_address=MPERF_DATA,
        )
        assert int(dut.o_read_enable.value) == 0
        assert await s.step(raw_valid=0) == 0
    await s.step(raw_valid=1, raw_is_csr=1, raw_exception=0, raw_address=MPERF_DATAH)
    assert await s.step(rst=1, raw_valid=0) == 0xA5A5A5A5
    assert int(dut.o_perf_data.value) == 0
    assert int(dut.o_perf_half.value) == 0
    await s.idle(1, rst=0)
    assert int(dut.o_candidate.value) == 0


@cocotb.test()
async def test_ordinary_csr_and_same_cycle_fp_forwarding_unchanged(dut: Any) -> None:
    """Only the two performance-data arms consume the optional half hint."""
    s = await setup(dut)
    await s.access(0x340, 0x0123456789ABCDEF, 1)  # mscratch
    assert await s.access(0x340) == 0x0123456789ABCDEF
    await s.step(raw_address=0xC01, raw_valid=1, raw_is_csr=1, raw_op=0, raw_value=0)
    assert await s.step(raw_valid=0, mtime=0xDEADBEEF87654321) == 0xDEADBEEF87654321
    await s.access(0x001, 0, 1)  # Clear fflags.
    for flags, expected in ((0b10001, 0b10001), (0b00110, 0b10111)):
        await s.idle(1, fp_flags=flags, fp_flags_valid=1)
        await s.idle(1, fp_flags_valid=0)
        for alias in (0x001, 0x003, 0x001):
            assert await s.access(alias) == expected
    assert await s.access(0x001, 0, 1) == 0b10111
    assert await s.access(0x003) == 0

    # The core excludes simultaneous CSR and FP commits. Exercise the
    # bypass and compare both paths here without prescribing retention.
    await s.step(raw_address=0x001, raw_valid=1, raw_is_csr=1, raw_op=0, raw_value=0)
    assert await s.step(raw_valid=0, fp_flags=0b10001, fp_flags_valid=1) == 0b10001
    await s.idle(1, fp_flags_valid=0)
    await s.access(0x003)
    assert await s.access(0x7FF) == 0


@cocotb.test()
async def test_hpmcounter_5_to_8_access(dut: Any) -> None:
    """HPM counters 5..8 and their event registers read/write exact values."""
    s = await setup(dut)
    test_data = [
        (0xB05, 0xC05, 0x325, 0x1234_5678_ABCD_0005, 5),
        (0xB06, 0xC06, 0x326, 0x2345_6789_BCDE_0006, 6),
        (0xB07, 0xC07, 0x327, 0x3456_789A_CDEF_0007, 7),
        (0xB08, 0xC08, 0x328, 0x4567_89AB_DEF0_0008, 8),
    ]
    for mcounter, ucounter, mevent, val, event_val in test_data:
        # Write machine counter
        await s.access(mcounter, val, 1)
        # Read back via machine CSR
        assert await s.access(mcounter) == val
        # Read back via user alias
        assert await s.access(ucounter) == val
        # Write and read event CSR
        await s.access(mevent, event_val, 1)
        assert await s.access(mevent) == event_val


@cocotb.test()
async def test_random_raw_commit_and_snapshot_histories(dut: Any) -> None:
    """Both paths agree under random back-to-back commits, flushes, resets, and snapshots."""
    s = await setup(dut)
    rng = random.Random(0xC5A32)
    addresses = (
        MPERF_DATA,
        MPERF_DATAH,
        MPERF_SEL,
        MPERF_CTL,
        0x340,
        0x001,
        0x003,
        0xC01,
        0x7FF,
    )
    for _ in range(2048):
        address = rng.choice(addresses)
        value, op = 0, 0
        if address == MPERF_SEL and rng.randrange(3):
            value, op = rng.choice((0, 7, 42, 49, 106, 129, 133, 134, 140, 141, 255)), 1
        elif address == MPERF_CTL and rng.randrange(3):
            value, op = rng.randrange(4), 1
        elif address == 0x340 and rng.randrange(3):
            value, op = rng.getrandbits(64), 1
        await s.step(
            raw_address=address,
            raw_value=value,
            raw_op=op,
            raw_valid=int(rng.random() < 0.8),
            raw_is_csr=int(rng.random() < 0.9),
            raw_exception=int(rng.random() < 0.08),
            flush=int(rng.random() < 0.07),
            rst=int(rng.random() < 0.015),
            wrapper_data=rng.getrandbits(64),
            dispatch_event=rng.randrange(2),
            cache_access=rng.randrange(2),
            fp_flags=rng.randrange(32),
            fp_flags_valid=int(rng.random() < 0.15),
            mtime=rng.getrandbits(64),
        )
    await s.idle(2, rst=0, flush=0)


@cocotb.test()
async def test_hpm_event_selection_inhibit_and_aliases(dut: Any) -> None:
    """Counter selection, inhibition and aliases agree with supplied event counts."""
    s = await setup(dut)
    await s.access(0x320, (1 << 64) - 1, 1)
    assert await s.access(0x320) == 0x7FD
    await s.access(0x320, 0, 1)
    await s.idle(4, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, hpm_branches=0, hpm_mispredicts=0, hpm_events=0)
    for n in range(3, 9):
        assert await s.access(0xB00 + n) == 0
        await s.access(0x320 + n, n, 1)
        assert await s.access(0x320 + n) == n
    await s.idle(5, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, hpm_branches=0, hpm_mispredicts=0, hpm_events=0)
    for n in range(3, 9):
        expected = 10 if n == 3 else 5
        assert await s.access(0xB00 + n) == expected
        assert await s.access(0xC00 + n) == expected
    for blocked in range(3, 9):
        await s.access(0x320, 1 << blocked, 1)
        assert await s.access(0x320) == 1 << blocked
        before = [await s.access(0xB00 + n) for n in range(3, 9)]
        await s.idle(3, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
        await s.idle(3, hpm_branches=0, hpm_mispredicts=0, hpm_events=0)
        for n in range(3, 9):
            delta = 0 if n == blocked else (6 if n == 3 else 3)
            assert await s.access(0xB00 + n) == before[n - 3] + delta
    await s.access(0x320, 0, 1)
    for n in range(3, 9):
        await s.access(0x320 + n, n + 1, 1)
        assert await s.access(0x320 + n) == 0
        await s.access(0xB00 + n, 0xFFFF_FFFF_FFFF_FFFE, 1)
    await s.idle(4, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, hpm_branches=0, hpm_mispredicts=0, hpm_events=0)
    for n in range(3, 9):
        assert await s.access(0xC00 + n) == 0xFFFF_FFFF_FFFF_FFFE
        await s.access(0x320 + n, n, 1)
    await s.idle(3, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, hpm_branches=0, hpm_mispredicts=0, hpm_events=0)
    for n in range(3, 9):
        assert await s.access(0xC00 + n) == (4 if n == 3 else 1)


@cocotb.test()
async def test_hpm_translation_event_selectors(dut: Any) -> None:
    """Selectors 16, 17 and 18 count walker busy cycles and TLB invalidates."""
    s = await setup(dut)
    off = dict(
        hpm_branches=0, hpm_mispredicts=0, hpm_events=0, hpm_translation_events=0
    )
    for counter, selector in ((8, 16), (7, 17), (4, 18)):
        await s.access(0x320 + counter, selector, 1)
        assert await s.access(0x320 + counter) == selector
        await s.access(0xB00 + counter, 0, 1)
    # The fixed events no longer reach the reselected counters.
    await s.idle(4, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, **off)
    for counter in (8, 7, 4):
        assert await s.access(0xB00 + counter) == 0
    # Walker busy for five cycles, two SFENCE.VMA invalidate starts.
    await s.idle(5, hpm_translation_events=1)
    await s.idle(1, hpm_translation_events=2)
    await s.idle(1, hpm_translation_events=0)
    await s.idle(1, hpm_translation_events=2)
    await s.idle(3, **off)
    assert await s.access(0xB08) == 5
    assert await s.access(0xB07) == 2
    assert await s.access(0xB04) == 0
    # Every satp access, a read included, requests one CSR invalidate.
    await s.access(0x180, 0, 1)
    await s.access(0x180)
    await s.idle(3)
    assert await s.access(0xB04) == 2
    # An sstatus SUM toggle is not a translation invalidate.
    await s.access(0x100, 1 << 18, 2)
    await s.access(0x100, 1 << 18, 3)
    await s.idle(3)
    assert await s.access(0xB04) == 2
    # An MPRV change is.
    await s.access(0x300, 1 << 17, 2)
    await s.access(0x300, 1 << 17, 3)
    await s.idle(3)
    assert await s.access(0xB04) == 4
    # Translation selectors are counter-specific: elsewhere they disable.
    # Counters 9 and 10 own the selectors 9 and 10, so the translation events
    # never alias a counter number.
    for counter in (3, 5, 6, 9, 10):
        for selector in (16, 17, 18):
            await s.access(0x320 + counter, selector, 1)
            assert await s.access(0x320 + counter) == 0
    await s.access(0x328, 9, 1)
    assert await s.access(0x328) == 0
    await s.access(0x328, 10, 1)
    assert await s.access(0x328) == 0
    # Counter 8 keeps accepting only its own number and its translation selector.
    for selector in (17, 18):
        await s.access(0x328, selector, 1)
        assert await s.access(0x328) == 0
    # Restoring the fixed selector restores the fixed event.
    await s.access(0x328, 8, 1)
    await s.access(0xB08, 0, 1)
    await s.idle(3, hpm_events=8, hpm_translation_events=1)
    await s.idle(3, **off)
    assert await s.access(0xB08) == 3


@cocotb.test()
async def test_hpm_cache_refill_event_selectors(dut: Any) -> None:
    """Selectors 19, 20 and 21 count L1I refills and L2 demand and prefetch misses."""
    s = await setup(dut)
    off = dict(hpm_branches=0, hpm_mispredicts=0, hpm_events=0, hpm_refill_events=0)
    # (counter, selector, refill input bit)
    refill = ((3, 19, 0), (6, 20, 1), (5, 21, 2))
    for counter, selector, _ in refill:
        await s.access(0x320 + counter, selector, 1)
        assert await s.access(0x320 + counter) == selector
        await s.access(0xB00 + counter, 0, 1)
    # The fixed events no longer reach the reselected counters.
    await s.idle(4, hpm_branches=2, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, **off)
    for counter, _, _ in refill:
        assert await s.access(0xB00 + counter) == 0
    # Each refill input reaches only its own counter, one count per cycle:
    # input k raises 3 + k events, and the counters keep their counts.
    for k, (_, _, bit) in enumerate(refill):
        await s.idle(3 + k, hpm_refill_events=1 << bit)
        await s.idle(3, **off)
        for j, (other, _, _) in enumerate(refill):
            assert await s.access(0xB00 + other) == (3 + j if j <= k else 0), (k, other)
    # All three at once, beside the fixed events on the other counters.
    for counter, _, _ in refill:
        await s.access(0xB00 + counter, 0, 1)
    await s.idle(7, hpm_refill_events=7, hpm_mispredicts=1, hpm_events=15)
    await s.idle(3, **off)
    for counter, _, _ in refill:
        assert await s.access(0xB00 + counter) == 7
    # The refill selectors are counter-specific: elsewhere they disable.
    for counter in (4, 7, 8, 9, 10):
        for selector in (19, 20, 21):
            await s.access(0x320 + counter, selector, 1)
            assert await s.access(0x320 + counter) == 0
    for counter, selector, _ in refill:
        for other in (19, 20, 21):
            if other != selector:
                await s.access(0x320 + counter, other, 1)
                assert await s.access(0x320 + counter) == 0
    # Restoring the fixed selector restores the fixed event.
    await s.access(0x323, 3, 1)
    await s.access(0xB03, 0, 1)
    await s.idle(3, hpm_branches=2, hpm_refill_events=1)
    await s.idle(3, **off)
    assert await s.access(0xB03) == 6
    # Sscofpmf: a refill event wraps its counter, sets OF and raises LCOFIP.
    for counter, selector, bit in refill:
        await s.access(0x320 + counter, selector, 1)
        await s.access(0xB00 + counter, MASK64 - 1, 1)
        await s.idle(2, hpm_refill_events=1 << bit)
        await s.idle(3, **off)
        assert await s.access(0xB00 + counter) == 0
        assert await s.access(0x320 + counter) == OF | selector
        assert await s.access(SCOUNTOVF) == 1 << counter
        assert await s.access(MIP) & LCOF
        await s.access(MIP, LCOF, 3)
        await s.access(0x320 + counter, 0, 1)


@cocotb.test()
async def test_hpm_profiling_event_codes(dut: Any) -> None:
    """Codes 0x100 + index count the aggregator's routed profiling pulses."""
    s = await setup(dut)
    # Dispatch fire (index 0) on counter 3, L1I access (index 106) on counter 8.
    codes = ((3, 0x100, "dispatch_event"), (8, 0x100 + 106, "cache_access"))
    for counter, code, _ in codes:
        await s.access(0x320 + counter, code, 1)
        assert await s.access(0x320 + counter) == code
        await s.access(0xB00 + counter, 0, 1)
    # Each pulse adds one per cycle to its own counter only, after the
    # source's increment register, the aggregator's routing register and the
    # CSR stage; drain those before reading.
    for k, (counter, _, name) in enumerate(codes):
        await s.idle(5 + k, **{name: 1})
        await s.idle(6, **{name: 0})
        for j, (other, _, _) in enumerate(codes):
            assert await s.access(0xB00 + other) == (5 + j if j <= k else 0), (k, other)
    # MINH stops the count in M-mode; OF wraps like the fixed events.
    await s.access(0x323, MINH | 0x100, 1)
    await s.access(0xB03, 0, 1)
    await s.idle(4, dispatch_event=1)
    await s.idle(6, dispatch_event=0)
    assert await s.access(0xB03) == 0
    await s.access(0x323, 0x100, 1)
    await s.access(0xB03, MASK64 - 1, 1)
    await s.idle(2, dispatch_event=1)
    await s.idle(6, dispatch_event=0)
    assert await s.access(0xB03) == 0
    assert await s.access(0x323) == OF | 0x100
    assert await s.access(MIP) & LCOF
    await s.access(MIP, LCOF, 3)
    # Non-selectable codes (a sum, the multi-increment L1D access, reserved,
    # an unrouted L2 event, past the last index) select zero.
    for code in (
        0x100 + 67,
        0x100 + 110,
        0x100 + 12,
        0x100 + 137,
        0x100 + 141,
        0x1FF,
        0x200,
    ):
        await s.access(0x323, code, 1)
        assert await s.access(0x323) == 0, hex(code)
    await s.access(0x323, 0, 1)
    await s.access(0x328, 0, 1)


async def switch_to_l1i(
    s: CsrPathChecker, old: int, *, inhibited: bool
) -> tuple[int, int]:
    """Pulse dispatch at W-1 and commit an HPM3 switch to idle L1I access at W."""
    dut = s.dut
    await s.access(0x323, old, 1)
    await s.access(0x320, int(inhibited) << 3, 1)
    assert await s.access(0x320) == int(inhibited) << 3
    assert await s.access(0xB03) == 0

    # The raw commit and the two event sources register on the same edge.
    await s.step(
        raw_valid=1,
        raw_is_csr=1,
        raw_address=0x323,
        raw_op=1,
        raw_value=0x16A,
        dispatch_event=1,
        cache_access=0,
    )
    agg = dut.u_perf
    sampled = int(agg.i_hpm_perf_event_select.value) & 0xFF
    assert int(agg.perf_event_pulse.value) & (1 | (1 << 106)) == 1
    assert await s.step(raw_valid=0, dispatch_event=0) == old  # W
    selected = int(agg.i_hpm_perf_event_select.value) & 0xFF
    routed = int(agg.o_hpm_perf_event_q.value) & 1
    await s.idle()  # W+1, CSR samples the routed pulse.
    # Launch a read of the read-only alias at W+2. Its data is the value
    # just after that edge, captured before W+3 by step().
    await s.step(raw_valid=1, raw_address=0xC03, raw_op=0, raw_value=0)
    early = await s.step(raw_valid=0)
    assert await s.access(0x323) == 0x16A
    if inhibited:
        await s.access(0x320, 0, 1)
    late = await s.access(0xB03)
    dut._log.info(
        "HPM3 %#x -> 0x16a inhibit=%d W-1 dispatch=1 L1I=0 "
        "W index=%d routed=%d W+1 index=%d W+2 count=%d later CSR=%d",
        old,
        inhibited,
        sampled,
        routed,
        selected,
        early,
        late,
    )
    return early, late


@cocotb.test()
async def cache_hpm_selector_boundary(dut: Any) -> None:
    """Count only L1I events after switching from disabled or dispatch."""
    counts = []
    for old in (0, 0x100):
        s = await setup(dut)
        counts.append(await switch_to_l1i(s, old, inhibited=False))
    assert counts == [(0, 0), (0, 0)]


@cocotb.test()
async def cache_hpm_selector_boundary_inhibited(dut: Any) -> None:
    """Hold mcountinhibit through the switch, then count a real L1I access."""
    for old in (0, 0x100):
        s = await setup(dut)
        assert await switch_to_l1i(s, old, inhibited=True) == (0, 0)
        await s.idle(cache_access=1)
        await s.idle(4, cache_access=0)
        assert await s.access(0xB03) == 1


@cocotb.test()
async def test_hpm_profiling_selector_boundary(dut: Any) -> None:
    """Only a pulse routed for the current event can increment its counter."""
    s = await setup(dut)
    dispatch, l1i = 0x100, 0x100 + 106
    await s.access(0x328, dispatch, 1)  # HPM8 keeps counting through HPM3 writes.
    for old, new, expected in (
        (0, dispatch, 1),  # The inactive mux also points at index zero.
        (3, dispatch, 1),
        (MINH | dispatch, l1i, 1),
        (dispatch, l1i, 1),
        (OF | dispatch, dispatch, 2),  # Clearing OF preserves the route.
    ):
        await s.access(0x323, old, 1)
        await s.access(0xB03, 0, 1)
        await s.access(0xB08, 0, 1)
        # The aggregator routes this dispatch on the selector write edge.
        await s.step(
            raw_valid=1,
            raw_is_csr=1,
            raw_address=0x323,
            raw_op=1,
            raw_value=new,
            dispatch_event=1,
        )
        # The first pulse routed with the new index must count immediately.
        await s.idle(dispatch_event=int(new == dispatch), cache_access=int(new == l1i))
        await s.idle(4, dispatch_event=0, cache_access=0)
        assert await s.access(0xB03) == expected, (old, new)
        assert await s.access(0xB08) == 1 + int(new == dispatch)


@cocotb.test()
async def test_hpm_cache_refill_events_take_cycle_privilege(dut: Any) -> None:
    """Refill events filter by the privilege of their cycle, counter 3's included."""
    s = await setup(dut)
    for priv in (3, 1, 0):
        await enter_priv(s, priv)
        for counter, selector, bit in ((3, 19, 0), (6, 20, 1), (5, 21, 2)):
            for inh, inh_priv in ((0, None), (MINH, 3), (SINH, 1), (UINH, 0)):
                await s.access(0x320 + counter, inh | selector, 1)
                await s.access(0xB00 + counter, 0, 1)
                await s.idle(4, hpm_refill_events=1 << bit)
                await s.idle(3, hpm_refill_events=0)
                expected = 0 if inh_priv == priv else 4
                assert await s.access(0xB00 + counter) == expected, (priv, counter, inh)
            await s.access(0x320 + counter, 0, 1)
    # Across SRET (S to U) a refill in the first U cycle counts as U, where a
    # retirement in that cycle would count as S.
    for inhibit, expected in ((MINH | UINH, 0), (MINH | SINH, 1)):
        await enter_priv(s, 3)
        await s.access(0x323, inhibit | 19, 1)
        await s.access(0xB03, 0, 1)
        await enter_priv(s, 1)
        await s.step(raw_valid=0, sret=1, hpm_refill_events=0)
        assert int(dut.o_priv.value) == 0
        await s.step(raw_valid=0, sret=0, hpm_refill_events=1)
        await s.idle(3, hpm_refill_events=0)
        assert await s.access(0xC03) == expected, (inhibit, expected)


@cocotb.test()
async def test_hpm_privilege_enable_masks(dut: Any) -> None:
    """M bypasses counter enables, S needs mcounteren and U needs both masks."""
    s = await setup(dut)
    for priv, mcounteren, scounteren, expected in (
        (3, 0, 0, 0),
        (1, 0x7FF, 0, 0),
        (1, 7, 0x7FF, 0x7F8),
        (0, 0x7FF, 0x555, 0x2AA),
        (0, 0x2AA, 0x7FF, 0x555),
    ):
        await s.idle(trap=1)
        await s.idle(3, trap=0)
        await s.access(0x306, mcounteren, 1)
        await s.access(0x106, scounteren, 1)
        if priv != 3:
            await s.access(0x300, priv << 11, 1)
            await s.idle(mret=1)
            await s.idle(3, mret=0)
        assert int(dut.o_counter_blocked.value) == expected


@cocotb.test()
async def test_hpm_event_identity_and_pending_writes(dut: Any) -> None:
    """Distinct events, RMW writes and inhibit/selector edges preserve exact counts."""
    s = await setup(dut)
    off = dict(hpm_branches=0, hpm_mispredicts=0, hpm_events=0, hpm_refill_events=0)
    cases = [(n, n) for n in range(3, 9)] + [(3, 19), (6, 20), (5, 21)]
    for n, selector in cases:
        for counter in range(3, 9):
            await s.access(0x320 + counter, selector if counter == n else counter, 1)
        on = dict(off)
        if selector >= 19:
            on["hpm_refill_events"] = 1 << (selector - 19)
        elif n == 3:
            on["hpm_branches"] = 2
        elif n == 4:
            on["hpm_mispredicts"] = 1
        else:
            on["hpm_events"] = 1 << (n - 5)
        increment = 2 if selector == 3 else 1
        for counter in range(3, 9):
            await s.access(0xB00 + counter, 0, 1)
        await s.idle(n, **on)
        await s.idle(3, **off)
        for counter in range(3, 9):
            assert await s.access(0xB00 + counter) == (
                n * increment if counter == n else 0
            )

        # A counter write replaces a nonzero pending increment.
        await s.idle(2, **on)
        await s.access(0xB00 + n, 0x40, 1)
        await s.idle(1, **off)
        assert await s.access(0xB00 + n) == 0x40
        await s.access(0xB00 + n, 3, 2)
        assert await s.access(0xB00 + n) == 0x43
        await s.access(0xB00 + n, 0x41, 3)
        assert await s.access(0xB00 + n) == 2

        for control, stop_value, stop_op, start_value, start_op in (
            (0x320, 1 << n, 2, 1 << n, 3),
            (0x320 + n, 0, 1, selector, 1),
        ):
            await s.access(0xB00 + n, 0, 1)
            await s.idle(2, **on)
            await s.access(control, stop_value, stop_op)
            await s.idle(3, **off)
            assert await s.access(0xB00 + n) == 4 * increment
            await s.idle(5, **on)
            assert await s.access(0xB00 + n) == 4 * increment
            await s.access(control, start_value, start_op)
            await s.idle(1, **on)
            await s.idle(3, **off)
            assert await s.access(0xB00 + n) == 5 * increment


# Sscofpmf (privileged spec, "Count Overflow and Mode-Based Filtering").
MIP, SIP, MIE, SIE, MIDELEG, MVIP = 0x344, 0x144, 0x304, 0x104, 0x303, 0x309
MTOPI, STOPI, SCOUNTOVF, MCOUNTEREN = 0xFB0, 0xDB0, 0xDA0, 0x306
OF, MINH, SINH, UINH = 1 << 63, 1 << 62, 1 << 61, 1 << 60
LCOF = 1 << 13
MASK64 = (1 << 64) - 1
EVENTS_OFF = dict(hpm_branches=0, hpm_mispredicts=0, hpm_events=0, hpm_instret=0)


def event_on(n: int) -> dict[str, int]:
    """Return inputs that raise only counter n's event (counter 9 counts every cycle)."""
    on = dict(EVENTS_OFF)
    if n == 3:
        on["hpm_branches"] = 2
    elif n == 4:
        on["hpm_mispredicts"] = 1
    elif 5 <= n <= 8:
        on["hpm_events"] = 1 << (n - 5)
    elif n == 10:
        on["hpm_instret"] = 1
    return on


def event_increment(n: int) -> int:
    """Return the per-cycle increment event_on(n) supplies."""
    return 2 if n == 3 else 1


async def enter_priv(s: CsrPathChecker, priv: int) -> None:
    """Trap to M, then MRET to priv through mstatus.MPP."""
    await s.idle(trap=1)
    await s.idle(3, trap=0)
    if priv != 3:
        await s.access(0x300, priv << 11, 1)
        await s.idle(mret=1)
        await s.idle(3, mret=0)
    assert int(s.dut.o_priv.value) == priv


@cocotb.test()
async def test_sscofpmf_event_fields_warl(dut: Any) -> None:
    """OF and MINH/SINH/UINH are writable; VSINH, VUINH, WPRI and other selectors read 0."""
    s = await setup(dut)
    for n in range(3, 11):
        await s.access(0x320 + n, MASK64, 1)
        assert await s.access(0x320 + n) == OF | MINH | SINH | UINH
        await s.access(0x320 + n, (0xF << 56) | n, 1)
        assert await s.access(0x320 + n) == n
        await s.access(0x320 + n, OF | SINH | n, 1)
        assert await s.access(0x320 + n) == OF | SINH | n
        await s.access(0x320 + n, (1 << 40) | n, 1)
        assert await s.access(0x320 + n) == 0
        await s.access(0x320 + n, 0, 1)
    # The counters above 10 and their selectors stay read-only zero.
    await s.access(0x32B, MASK64, 1)
    assert await s.access(0x32B) == 0
    await s.access(0xB0B, MASK64, 1)
    assert await s.access(0xB0B) == 0


@cocotb.test()
async def test_sscofpmf_wrap_sets_of_and_lcofip(dut: Any) -> None:
    """A wrap sets OF and raises LCOFIP only from OF=0; writes never overflow."""
    s = await setup(dut)
    for n in (3, 4, 5, 6, 7, 8, 10):
        on, inc = event_on(n), event_increment(n)
        await s.access(0x320 + n, n, 1)
        await s.access(0xB00 + n, MASK64 - 1, 1)
        await s.idle(2, **on)
        await s.idle(3, **EVENTS_OFF)
        assert await s.access(0xB00 + n) == (MASK64 - 1 + 2 * inc) & MASK64
        assert await s.access(0x320 + n) == OF | n
        assert await s.access(MIP) & LCOF
        assert await s.access(SCOUNTOVF) == 1 << n
        # Software clears LCOFIP; a second wrap with OF set raises nothing.
        await s.access(MIP, LCOF, 3)
        assert not await s.access(MIP) & LCOF
        await s.access(0xB00 + n, MASK64 - 1, 1)
        await s.idle(2, **on)
        await s.idle(3, **EVENTS_OFF)
        assert not await s.access(MIP) & LCOF
        assert await s.access(0x320 + n) == OF | n
        # Clearing OF re-arms the counter and clears its scountovf bit.
        await s.access(0x320 + n, n, 1)
        assert await s.access(SCOUNTOVF) == 0
        await s.access(0x320 + n, 0, 1)
    # Counter 9 counts cycles.
    await s.access(0x329, 9, 1)
    await s.access(0xB09, MASK64 - 19, 1)
    await s.idle(30)
    assert await s.access(0xB09) < 40
    assert await s.access(0x329) == OF | 9
    assert await s.access(MIP) & LCOF
    await s.access(0x329, 0, 1)
    await s.access(MIP, LCOF, 3)
    # Counter writes never overflow, even from all ones to zero.
    await s.access(0x324, 4, 1)
    await s.access(0xB04, MASK64, 1)
    await s.access(0xB04, 0, 1)
    await s.idle(3)
    assert await s.access(0x324) == 4
    assert not await s.access(MIP) & LCOF


@cocotb.test()
async def test_sscofpmf_mode_filtering(dut: Any) -> None:
    """Each xINH bit stops counting in its privilege only, for retire and cycle events."""
    s = await setup(dut)
    for priv in (3, 1, 0):
        await enter_priv(s, priv)
        for n in (3, 5, 10):
            on, inc = event_on(n), event_increment(n)
            for inh, inh_priv in ((0, None), (MINH, 3), (SINH, 1), (UINH, 0)):
                await s.access(0x320 + n, inh | n, 1)
                await s.access(0xB00 + n, 0, 1)
                await s.idle(4, **on)
                await s.idle(3, **EVENTS_OFF)
                expected = 0 if inh_priv == priv else 4 * inc
                assert await s.access(0xB00 + n) == expected, (priv, n, inh)
            await s.access(0x320 + n, 0, 1)


@cocotb.test()
async def test_sscofpmf_sret_retirement_uses_previous_privilege(dut: Any) -> None:
    """Count SRET in S and following retirements in U across the delayed input."""
    s = await setup(dut)
    for inhibit, expected in ((MINH | UINH, 1), (MINH | SINH, 2)):
        await enter_priv(s, 3)
        await s.access(0x32A, inhibit | 10, 1)
        await s.access(0xB0A, 0, 1)
        await enter_priv(s, 1)
        # The core reports SRET's retirement one cycle after the return
        # changes privilege. A following U pair arrives one cycle later.
        await s.step(raw_valid=0, sret=1, hpm_instret=0)
        assert int(dut.o_priv.value) == 0
        await s.step(raw_valid=0, sret=0, hpm_instret=1)
        await s.step(raw_valid=0, hpm_instret=2)
        await s.idle(3, hpm_instret=0)
        assert await s.access(0xC0A) == expected, (inhibit, expected)


@cocotb.test()
async def test_sscofpmf_scountovf_counter_enable_mask(dut: Any) -> None:
    """M reads every scountovf bit; S reads only those mcounteren enables."""
    s = await setup(dut)
    await s.access(0x326, OF | 6, 1)
    await s.access(0x32A, OF | 10, 1)
    await s.access(MCOUNTEREN, 0x7FF & ~(1 << 6), 1)
    assert await s.access(SCOUNTOVF) == (1 << 6) | (1 << 10)
    await enter_priv(s, 1)
    assert await s.access(SCOUNTOVF) == 1 << 10
    await s.access(MCOUNTEREN, 0, 1)
    assert await s.access(SCOUNTOVF) == 0
    await s.access(MCOUNTEREN, 0x7FF, 1)
    assert await s.access(SCOUNTOVF) == (1 << 6) | (1 << 10)
    # scountovf is read-only: a write leaves the OF bits.
    await s.access(SCOUNTOVF, 0, 1)
    assert await s.access(SCOUNTOVF) == (1 << 6) | (1 << 10)


@cocotb.test()
async def test_sscofpmf_lcofi_delegation_and_topi(dut: Any) -> None:
    """LCOFI uses mideleg/mie/mip bit 13, the sip/sie aliases, and the lowest topi priority."""
    s = await setup(dut)
    await s.access(MIDELEG, MASK64, 1)
    assert await s.access(MIDELEG) == 0x2222
    await s.access(MIDELEG, 0, 1)
    await s.access(MIE, LCOF, 1)
    assert int(dut.o_mie.value) & LCOF
    await s.access(MIP, LCOF, 2)
    assert await s.access(MIP) & LCOF
    assert await s.access(MTOPI) == 0x000D_0001
    assert await s.access(STOPI) == 0
    assert await s.access(SIP) == 0 and await s.access(SIE) == 0
    await s.access(SIP, 0, 1)  # Not delegated: no effect.
    assert int(dut.o_lcof_pending.value) == 1
    await s.access(MIDELEG, LCOF, 1)
    assert int(dut.o_mideleg_lcof.value) == 1
    assert await s.access(SIP) == LCOF and await s.access(SIE) == LCOF
    assert await s.access(MTOPI) == 0
    assert await s.access(STOPI) == 0x000D_0001
    # SSI outranks LCOFI in both files.
    await s.access(MIP, 1 << 1, 2)
    await s.access(MIE, LCOF | (1 << 1), 1)
    assert await s.access(MTOPI) == 0x0001_0001
    assert await s.access(STOPI) == 0x000D_0001
    await s.access(MIDELEG, LCOF | (1 << 1), 1)
    assert await s.access(STOPI) == 0x0001_0001
    await s.access(MIP, 1 << 1, 3)
    # S clears LCOFIP through sip, and LCOFIE through sie, while delegated.
    await s.access(SIP, LCOF, 3)
    assert int(dut.o_lcof_pending.value) == 0
    await s.access(SIP, LCOF, 2)
    assert int(dut.o_lcof_pending.value) == 1
    await s.access(SIE, 0, 1)
    assert not int(dut.o_mie.value) & LCOF
    # mvien bit 13 is read-only zero, so mvip bit 13 reads zero and its
    # writes leave LCOFIP alone.
    assert not await s.access(MVIP) & LCOF
    await s.access(MVIP, 0, 1)
    assert int(dut.o_lcof_pending.value) == 1
    # A hardware set wins over a coincident software clear. The event stages
    # on edge t, wraps the counter on edge t+1, and its registered request
    # sets LCOFIP on edge t+2, where the mip clear launched at t+1 commits.
    for clear_delay, expected in ((0, 1), (1, 0)):
        await s.access(MIP, LCOF, 3)
        await s.access(0x325, 5, 1)
        await s.access(0xB05, MASK64, 1)
        await s.step(raw_valid=0, hpm_events=1)
        await s.idle(clear_delay, hpm_events=0)
        await s.step(
            raw_address=MIP,
            raw_value=LCOF,
            raw_op=3,
            raw_valid=1,
            raw_is_csr=1,
            hpm_events=0,
        )
        await s.idle(3)
        assert int(dut.o_lcof_pending.value) == expected, clear_delay
    await s.access(0x325, 0, 1)


@cocotb.test()
async def test_pbmte_readback_and_rmw(dut: Any) -> None:
    """Keep PBMTE writable without disturbing the CBO controls or senvcfg."""
    s = await setup(dut)
    menvcfg, senvcfg = 0x30A, 0x10A
    pbmte = 1 << 62
    cbo = 0xD1
    # With RVY both registers also read their Y bit (bit 9): read-only one, or
    # in the hybrid build a writable bit that is zero from reset.
    y = (1 << 9) if RVY and not RVY_HYBRID else 0
    assert await s.access(menvcfg) == y
    await s.access(menvcfg, pbmte | cbo, 1)
    assert await s.access(menvcfg) == pbmte | cbo | y
    await s.access(menvcfg, pbmte, 3)
    assert await s.access(menvcfg) == cbo | y
    await s.access(menvcfg, pbmte, 2)
    assert await s.access(menvcfg) == pbmte | cbo | y
    await s.access(senvcfg, pbmte | cbo, 1)
    assert await s.access(senvcfg) == cbo | y
    assert await s.access(menvcfg) == pbmte | cbo | y
    await s.step(rst=1, raw_valid=0)
    await s.step(rst=0)
    assert await s.access(menvcfg) == y


@cocotb.test()
async def test_fp_csr_flag_edges(dut: Any) -> None:
    """Cross Zicsr operands with flags one edge before, on and after commit.

    The CPU serializes scalar FP with CSR retirement and waits for vector
    flags before accessing fflags/fcsr. For these two aliases the on-edge
    case probes the raw scalar read bypass only. A write modifies stored
    state, while the old value forwarded to rd includes the pending flags.
    frm and mscratch can legally coincide with vector completion.
    """
    s = await setup(dut)
    cases = list(product(CSR_CASES, (0, 8), ("before", "on", "after", "inactive")))
    bins = CheckedBins("flag edges", cases)
    bins.rng.shuffle(cases)
    for key in cases:
        (address, op, field), rd, when = key
        state = CsrState(flags=0x11, rounding=2, scratch=bins.rng.getrandbits(64))
        await s.access(FCSR, state.read(FCSR), 1)
        await s.access(MSCRATCH, state.scratch, 1)
        # Predecoded at this boundary. The compressed suite independently
        # checks these fields through CPU dispatch and delayed rd writeback.
        registers = {0: 0, 1: 0, 3: 1, 4: MASK64, 31: bins.rng.getrandbits(64)}
        operand = field if op & 4 else registers[field]
        intent = (op & 3) == 1 or field != 0
        vector = address in (FRM, MSCRATCH)
        flags = 8
        if key == ((FRM, 1, 31), rd, "on"):
            operand = 3
        await s.step(
            raw_valid=1,
            raw_is_csr=1,
            raw_address=address,
            raw_op=op if intent else op & 4,
            raw_value=operand,
            raw_rd=rd,
            fp_flags=flags,
            fp_flags_valid=int(when == "before"),
            vec_fp_flags=flags,
            vec_fp_flags_valid=0,
        )
        if when == "before":
            state.flags |= flags
        assert (
            int(dut.o_read_enable.value) and int(dut.o_commit_address.value) == address
        )
        bins.accept(key)
        expected = state.apply(address, op, operand)
        old = await s.step(
            raw_valid=0,
            raw_rd=0,
            fp_flags_valid=int(when == "on" and not vector),
            vec_fp_flags_valid=int(when == "on" and vector),
        )
        if when == "on":
            if vector:
                state.flags |= flags
            else:
                expected |= flags
        assert old == expected == int(dut.o_vector.value), (key, old, expected)
        assert int(dut.o_rd_we.value) == bool(rd), key
        if rd:
            assert (
                int(dut.o_rd.value) == rd and int(dut.o_rd_value.value) == expected
            ), key
        await s.idle(fp_flags_valid=int(when == "after"), vec_fp_flags_valid=0)
        assert not int(dut.o_rd_we.value), key
        if when == "after":
            state.flags |= flags
        await s.idle(fp_flags_valid=0)
        actual = {}
        for alias in ADDRESSES:
            scalar = await s.access(alias)
            actual[alias] = int(dut.o_vector.value)
            # Disabled vector extension is a negative control.
            extra = flags if vector and when == "on" and alias in (FFLAGS, FCSR) else 0
            assert scalar == state.read(alias) & ~extra, (key, alias, scalar)
        if key == ((FRM, 1, 31), rd, "on"):
            assert (actual[FFLAGS], actual[FCSR]) == (0x19, 0x79)
        bins.check(key, actual, {a: state.read(a) for a in ADDRESSES})
    bins.finish()


async def _read_halves(s: CsrPathChecker, high_first: bool) -> int:
    """Reassemble two adjacent registered reads without a bubble."""
    first, second = (
        (MPERF_DATAH, MPERF_DATA) if high_first else (MPERF_DATA, MPERF_DATAH)
    )
    await s.step(raw_valid=1, raw_address=first, raw_is_csr=1, raw_value=0, raw_op=0)
    a = await s.step(raw_address=second)
    b = await s.step(raw_valid=0)
    return a << 32 | b if high_first else b << 32 | a


@cocotb.test()
async def test_counter_edge_carries(dut: Any) -> None:
    """Count coincident branch retirements and outstanding L1D misses.

    RV64 HPM3 is writable and read whole. The profiling sum is read-only
    and has low/high snapshot CSRs. Seed its live register once, then use
    real event inputs, snapshot triggers, selection and read latency.
    """
    s = await setup(dut)
    controls = {
        "select": (MPERF_SEL, L1D_MISS_SUM),
        "snapshot": (MPERF_CTL, 1),
        "inhibit": (0x320, 8),
        "resume": (0x320, 0),
        "deselect": (0x323, 0),
        "flush": (MPERF_CTL, 1),
    }
    cases = list(product((32, 64), (0, 1, 2), controls, (False, True)))
    bins = CheckedBins("counter carries", cases)
    bins.rng.shuffle(cases)
    for key in cases:
        width, count, control, high_first = key
        start = (1 << width) - 1
        await s.access(0x320, 8 if control == "resume" else 0, 1)
        await s.access(0x323, 3, 1)
        await s.access(MIP, LCOF, 3)
        await s.access(0xB03, start, 1)
        await s.access(MPERF_SEL, 0 if control == "select" else L1D_MISS_SUM, 1)
        dut.u_perf.perf_cache_live[13].value = start
        s.history.live_misses = start
        await s.access(MPERF_CTL, 1, 1)
        await s.idle(3)
        assert int(dut.u_perf.perf_cache_live[13].value) == start
        address, data = controls[control]
        await s.step(
            raw_valid=1, raw_is_csr=1, raw_address=address, raw_value=data, raw_op=1
        )
        assert (
            int(dut.o_read_enable.value) and int(dut.o_commit_address.value) == address
        )
        bins.accept(key)
        # Flush masks the queued capture, but neither independent event.
        await s.step(
            raw_valid=0,
            flush=int(control == "flush"),
            hpm_branches=count,
            l1d_misses=count,
        )
        await s.idle(flush=0, hpm_branches=1, l1d_misses=1)
        await s.idle(3, hpm_branches=0, l1d_misses=0)
        # The follow-up pulse distinguishes a change effective too early
        # or too late, and must be outside the original snapshot.
        at_edge = count if control != "resume" else 0
        later = int(control not in ("deselect", "inhibit"))
        total = start + at_edge + later
        overflow = total > MASK64
        assert await s.access(0xB03) == total & MASK64, key
        assert await s.access(0x323) == (0 if control == "deselect" else 3) | (
            OF if overflow else 0
        ), key
        assert bool(await s.access(MIP) & LCOF) == overflow, key
        assert await s.access(0x320) == (8 if control == "inhibit" else 0)
        snapshot = (start + (count if control == "snapshot" else 0)) & MASK64
        assert await _read_halves(s, high_first) == snapshot, key
        await s.access(MPERF_CTL, 1, 1)
        # The capture reaches the read mux between these two requests.
        # Each read returns the selected half of its own generation.
        updated = (start + count + 1) & MASK64
        transition = await _read_halves(s, high_first)
        upper, lower = (snapshot, updated) if high_first else (updated, snapshot)
        assert transition == (upper & ~MASK32) | (lower & MASK32), key
        current = await _read_halves(s, high_first)
        await s.access(MPERF_CTL, 2, 1)
        await s.idle(3)
        previous = await _read_halves(s, not high_first)
        bins.check(key, (current, previous), (updated, snapshot))
    bins.finish()


@cocotb.test()
async def test_rv64_csr_reset_image(dut: Any) -> None:
    """Read reset state through the commit mux with idle interrupt and IMSIC inputs.

    Drive the CSR file directly. Privilege, Debug Mode and FS/VS checks
    happen before this interface. Some values are FROST reset choices.
    The vector copy here enables the unit without advertising V in misa.
    """
    s = await setup(dut)
    assert int(dut.o_priv.value) == 3
    # One deasserted edge in setup and one request edge before each read.
    assert await s.access(0xB00) == 2
    assert await s.access(0xC00) == 4
    zeros = (
        FFLAGS,
        FRM,
        FCSR,
        0x104,
        0x105,
        0x10A,
        *range(0x10C, 0x110),
        *range(0x140, 0x145),
        0x150,
        0x151,
        0x15C,
        0x180,
        *range(0x302, 0x306),
        0x308,
        0x309,
        0x30A,
        *range(0x30C, 0x310),
        0x320,
        *range(0x323, 0x345),
        0x350,
        0x351,
        0x35C,
        *range(0x7B1, 0x7B5),
        MPERF_SEL,
        MPERF_CTL,
        *range(0xB02, 0xB20),
        *range(0xC01, 0xC20),
        0xDA0,
        0xDB0,
        *range(0xF11, 0xF16),
        0xFB0,
        MPERF_DATA,
        MPERF_DATAH,
    )
    expected = {
        **dict.fromkeys(zeros, 0),
        0x100: (2 << 32) | (1 << 13),  # UXL, FS Initial
        0x106: 0x7FF,
        0x10A: (1 << 9) if RVY and not RVY_HYBRID else 0,
        0x14D: (1 << 64) - 1,
        0x300: (10 << 32) | (1 << 13),  # SXL, UXL, FS Initial
        0x301: MISA,
        0x306: 0x7FF,
        0x30A: (1 << 9) if RVY and not RVY_HYBRID else 0,
        0x7B0: 0x4000_0013,  # xdebugver, mprven, prv
        MPERF_COUNT: 141,
    }
    for address, value in expected.items():
        observed = await s.access(address)
        assert observed == value, (hex(address), hex(observed), hex(value))
        assert int(dut.o_vector.value) == value, hex(address)
    # VLEN=256. Reset vill=1, vl=vstart=vxrm=vxsat=0.
    for address, value in (
        (0x008, 0),
        (0x009, 0),
        (0x00A, 0),
        (0x00F, 0),
        (0xC20, 0),
        (0xC21, 1 << 63),
        (0xC22, 32),
    ):
        await s.access(address)
        assert int(dut.o_vector.value) == value, hex(address)


@cocotb.test()
async def test_rv64_csr_write_masks(dut: Any) -> None:
    """Check the complete old and new values for replace, set and clear.

    Use dissimilar patterns to catch both lost bits and aliasing between
    addresses. Only reach CSRs implemented as read/write at the ROB.
    """
    s = await setup(dut)
    ones = (1 << 64) - 1
    # At reset, no interrupts are delegated and STCE is clear.
    masks = {
        0x104: 0,
        0x105: ones ^ 2,
        0x106: 0x7FF,
        **dict.fromkeys(range(0x10C, 0x110), 0),
        0x140: ones,
        0x141: ones ^ 1,
        0x142: ones,
        0x143: ones,
        0x144: 0,
        0x14D: ones,
        0x302: 0xB3FF | (0x1F << 32 if RVY else 0),
        0x303: 0x2222,
        0x304: 0x2AAA,
        0x305: ones ^ 2,
        0x306: 0x7FF,
        0x308: 0,
        0x309: 0x222,
        0x30C: (0xDC << 56) | (int(RVY) << 3),  # mstateen0.TIDC
        **dict.fromkeys(range(0x30D, 0x310), 1 << 63),
        0x320: 0x7FD,
        0x340: ones,
        0x341: ones ^ 1,
        0x342: ones,
        0x343: ones,
        0x344: 0x2222,
        0x7B1: ones ^ 1,
        0x7B2: ones,
        0x7B3: ones,
    }
    saved = {}
    for address, mask in masks.items():
        current = await s.access(address)
        pattern = address * 0x0010_0200_4008_0100 & ones
        for op, operand in ((1, ones), (1, 0), (2, ones), (3, pattern), (1, pattern)):
            old = await s.access(address, operand, op)
            assert old == current, (hex(address), op, hex(old), hex(current))
            current = (operand, current | operand, current & ~operand)[op - 1] & mask
            actual = await s.access(address)
            assert actual == current, (hex(address), op, hex(actual), hex(current))
        saved[address] = current
    # mip/mvip share interrupt state. Delegation also changes sie/sip.
    for address, expected in saved.items():
        if address not in (SIE, SIP, MVIP):
            assert await s.access(address) == expected, hex(address)


@cocotb.test()
async def test_rv64_csr_warl_fields(dut: Any) -> None:
    """Exercise reserved encodings with nonzero prior state and fixed fields."""
    s = await setup(dut)
    ones = (1 << 64) - 1
    svyrg = (7 << 59) if RVY else 0
    envcfg_y = (1 << 9) if RVY else 0
    pmm_present = not RVY or RVY_HYBRID
    for value in (0, ones):
        await s.access(0x301, value, 1)
        assert await s.access(0x301) == MISA
    for field in (3, 2, 1, 0):
        # Interrupt vectors keep BASE and bit 0 of MODE.
        for address in (0x305, 0x105):
            base = 0xFFFF_FFFC_8000_0004
            await s.access(address, base | field, 1)
            assert await s.access(address) == base | (field & 1)
        # Both MPP and dcsr.prv map the reserved 10 to U.
        prv = 0 if field == 2 else field
        await s.access(0x7B0, (ones ^ 3) | field, 1)
        assert await s.access(0x7B0) == 0x4000_B014 | prv
        await s.access(0x300, (ones ^ (3 << 11)) | (field << 11), 1)
        m = (1 << 63) | svyrg | (10 << 32) | 0x7E61AA | (prv << 11)
        assert await s.access(0x300) == m
        assert int(dut.o_vector.value) == m | (3 << 9)
        assert await s.access(0x100) == (1 << 63) | svyrg | (2 << 32) | 0xC6122
        # Clearing sstatus must preserve the M-only bits, including MPRV.
        await s.access(0x100, 0, 1)
        assert await s.access(0x300) == (10 << 32) | 0x720088 | (prv << 11)
        assert int(dut.o_vector.value) == int(dut.o_reference.value)
        # CBIE=10 stores 00. PMM=01 retains the previous supported mode.
        for address, fixed in ((0x30A, 3 << 62), (0x10A, 0)):
            expected = fixed | envcfg_y | 0xC1 | ((0 if field == 2 else field) << 4)
            await s.access(address, (ones ^ 0x30) | (field << 4), 1)
            if address == 0x10A and pmm_present:
                expected |= 3 << 32
            assert await s.access(address) == expected, hex(address)
    read_only_y = envcfg_y if not RVY_HYBRID else 0
    for pmm in (0, 2, 3):
        expected = ((pmm if pmm_present else 0) << 32) | read_only_y
        await s.access(0x10A, (pmm << 32) | 0xC1, 1)
        assert await s.access(0x10A) == expected | 0xC1
        await s.access(0x10A, 1 << 32, 1)
        assert await s.access(0x10A) == expected
    for address in (0x350, 0x150):
        for selector in (0, 0x70, 0xFF, 0x100, 0x1FE, 0x1FF, 0x200, 1 << 63):
            await s.access(address, selector, 1)
            assert await s.access(address) == min(selector, 0x1FF)
    # Unsupported satp.MODE leaves both ASID and PPN intact.
    sv39 = (8 << 60) | ((1 << 53) - 1)
    await s.access(0x180, (8 << 60) | ((1 << 60) - 1), 1)
    for mode in range(1, 16):
        if mode != 8:
            assert await s.access(0x180, mode << 60, 1) == sv39
            assert await s.access(0x180) == sv39
    await s.access(0x180, 0, 1)
    assert await s.access(0x180) == 0


@cocotb.test()
async def test_rv64_hpm_zero_pairs(dut: Any) -> None:
    """Probe every hardwired pair, including addresses between the endpoints."""
    s = await setup(dut)
    await s.access(0x320, MASK64, 1)
    for n in range(3, 11):
        await s.access(0x320 + n, n, 1)
        await s.access(0xB00 + n, (n << 48) | n, 1)
    for n in range(11, 32):
        # Selector and counter writes must neither stick nor alias the low bank.
        for address in (0x320 + n, 0xB00 + n):
            assert await s.access(address, MASK64, 1) == 0, hex(address)
            assert await s.access(address) == 0, hex(address)
        assert await s.access(0xC00 + n) == 0, n
    for n in range(3, 11):
        assert await s.access(0x320 + n) == n
        assert await s.access(0xB00 + n) == (n << 48) | n
        assert await s.access(0xC00 + n) == (n << 48) | n
    assert await s.access(SCOUNTOVF) == 0
    assert not await s.access(MIP) & LCOF


@cocotb.test()
async def test_rv64_extension_status_fields(dut: Any) -> None:
    """Cross FS and VS states through both status views, including a clean SD."""
    s = await setup(dut)
    for source, fs, vs in product((0x300, 0x100), range(4), range(4)):
        await s.access(source, (fs << 13) | (vs << 9), 1)
        for address, xlen in ((0x300, 10), (0x100, 2)):
            base = (xlen << 32) | (fs << 13)
            scalar = base | (int(fs == 3) << 63)
            vector = base | (vs << 9) | (int(fs == 3 or vs == 3) << 63)
            assert await s.access(address) == scalar, (source, address, fs, vs)
            assert int(dut.o_vector.value) == vector, (source, address, fs, vs)


@cocotb.test()
async def test_sscofpmf_wrap_during_write(dut: Any) -> None:
    """Check the pending bit and both OF shadows after a write on the wrapping edge."""
    s = await setup(dut)
    # Counts 5 and 6 can sample a single event each on the same edge.
    # Flip OF on 5 in both directions while 6 independently requests or
    # suppresses an interrupt. Also replace count 5 instead of its event.
    for old5 in (0, OF):
        for old6 in (0, OF):
            for replace_count in (False, True):
                context = (old5, old6, replace_count)
                await s.access(0x325, old5 | 5, 1)
                await s.access(0x326, old6 | 6, 1)
                await s.access(0xB05, MASK64, 1)
                await s.access(0xB06, MASK64, 1)
                await s.access(MIP, LCOF, 3)
                new5 = old5 if replace_count else old5 ^ OF
                # Raw writes take one cycle to reach the CSR file. The two
                # event inputs also take one cycle to reach the adders.
                await s.step(
                    raw_valid=1,
                    raw_is_csr=1,
                    raw_address=0xB05 if replace_count else 0x325,
                    raw_op=1,
                    raw_value=17 if replace_count else new5 | 5,
                    hpm_events=3,
                )
                await s.idle(1, hpm_events=0)
                assert not int(dut.o_lcof_pending.value), context
                await s.idle()
                request5 = not replace_count and not old5
                pending = request5 or not old6
                assert int(dut.o_lcof_pending.value) == pending, context
                assert await s.access(0xB05) == (17 if replace_count else 0), context
                assert await s.access(0xB06) == 0, context
                assert await s.access(0x325) == new5 | 5, context
                assert await s.access(0x326) == OF | 6, context
                assert await s.access(SCOUNTOVF) == (1 << 6) | (bool(new5) << 5), (
                    context
                )
                assert bool(await s.access(MIP) & LCOF) == pending, context


def _topi(sources: int) -> int:
    """AIA 4.1.1, 4.1.2.2 and 4.1.4.2 with fixed interrupt priorities."""
    for cause in (11, 3, 7, 9, 1, 5, 13):
        if sources & (1 << cause):
            return (cause << 16) | 1
    return 0


@cocotb.test()
async def test_top_interrupt_partitions(dut: Any) -> None:
    """Cross all pending sets with every delegation at both global enables."""
    s = await setup(dut)
    await s.access(MIE, 0x2AAA, 1)
    for delegated, pending in product(range(16), range(128)):
        # Software sets the four delegatable sources. The machine lines
        # are {MEIP, MTIP, MSIP} at the CSR port.
        delegation = sum(
            ((delegated >> i) & 1) << code for i, code in enumerate((1, 5, 9, 13))
        )
        bits = sum(
            ((pending >> i) & 1) << code
            for i, code in enumerate((1, 5, 9, 13, 3, 7, 11))
        )
        if pending == 0:
            await s.access(MIDELEG, delegation, 1)
        await s.idle(interrupts=pending >> 4)
        await s.access(MIP, bits, 1)
        for global_ie in (0, 0xA):
            await s.access(0x300, global_ie, 1)
            case = f"{bits=:#x} {delegation=:#x} {global_ie=:#x}"
            assert await s.access(MTOPI) == _topi(bits & ~delegation), case
            assert await s.access(STOPI) == _topi(bits & delegation), case


@cocotb.test()
async def test_interrupt_alias_history(dut: Any) -> None:
    """Mix Zicsr operations with changing SEIP and unsigned Sstc comparisons."""
    s = await setup(dut)
    rng = random.Random(0x51A5)
    enables = pending = delegated = 0
    sti, sei, ssi = 1 << 5, 1 << 9, 1 << 1
    # Freeze time at and across both sides of the signed boundary. Poll
    # STIP because Sstc allows propagation delay in either direction.
    times = (0, (1 << 63) - 1, 1 << 63, MASK64)
    for index, (stce, now, compare, external) in enumerate(
        product((0, 1), times, times, (0, sei))
    ):
        await s.idle(mtime=now, seip_line=int(bool(external)))
        await s.access(0x14D, compare, 1)
        await s.access(0x30A, stce << 63, 1)
        timer = int(now >= compare) << 5
        case = f"{index=} {stce=} {now=:#x} {compare=:#x} {external=:#x}"
        for _ in range(16):
            if await s.access(MIP) & sti == (timer if stce else pending & sti):
                break
        else:
            raise AssertionError(f"STIP failed to settle with {case}")
        for addr in rng.sample((MIE, SIE, MIP, MVIP, SIP, MIDELEG), 6):
            op = rng.choice((0, 1, 2, 3, 5, 6, 7))
            operand = rng.getrandbits(5 if op & 4 else 64)
            if op in (6, 7) and not operand:
                op = 0
            # External SEIP is visible on reads but absent from the RMW base.
            writable = ssi | sei | (0 if stce else sti)
            base, mask = {
                MIE: (enables, 0x2AAA),
                SIE: (enables, delegated),
                MIP: (pending, writable | LCOF),
                MVIP: (pending, writable),
                SIP: (pending, delegated & (ssi | LCOF)),
                MIDELEG: (delegated, 0x2222),
            }[addr]
            visible = (pending & ~sti | timer) if stce else pending
            old = {
                MIP: visible | external,
                SIP: (visible | external) & delegated,
            }.get(addr, base & mask)
            context = f"{case} {addr=:#x} {op=} {operand=:#x} {base=:#x}"
            assert await s.access(addr, operand, op) == old, context
            result = (base, operand, base | operand, base & ~operand)[op & 3]
            new = (base & ~mask) | (result & mask)
            if addr == MIDELEG:
                delegated = new
            elif addr in (MIE, SIE):
                enables = new
            else:
                pending = new
            visible = (pending & ~sti | timer) if stce else pending
            live = (visible | external) & enables
            assert await s.access(MIP) == visible | external, context
            assert await s.access(MVIP) == pending & writable, context
            assert await s.access(SIP) == (visible | external) & delegated, context
            assert await s.access(SIE) == enables & delegated, context
            assert await s.access(MIE) == enables, context
            assert await s.access(MTOPI) == _topi(live & ~delegated), context
            assert await s.access(STOPI) == _topi(live & delegated), context


@cocotb.test()
async def test_data_translation_edges(dut: Any) -> None:
    """All data-mode copies sample the privilege and satp before the edge."""
    s = await setup(dut)

    def check(active: bool) -> None:
        expected = (1 << len(dut.o_data_modes)) - 1 if active else 0
        assert int(dut.o_data_modes.value) == expected, s.cycles

    check(False)
    # MPRV with MPP=S makes data accesses use supervisor privilege.
    await s.access(0x300, (1 << 17) | (1 << 11), 1)
    await s.access(0x180, 8 << 60, 1)
    check(False)
    await s.idle()
    check(True)
    await s.access(0x300, 1 << 11, 1)
    check(True)
    await s.idle()
    check(False)
    await s.idle(mret=1)
    check(False)
    await s.idle(mret=0)
    check(True)
    await s.idle(trap=1, trap_to_s=0, trap_cause=2)
    check(True)
    await s.idle(trap=0)
    check(False)


@cocotb.test()
async def test_nested_privilege_history(dut: Any) -> None:
    """Check both trap banks across MRET, delegated faults, IRQs and SRET.

    The harness supplies resolved entries as the trap unit would. The
    reference updates the two privilege stacks per Privileged ISA 2.1.1.6.1.
    Compare the full scalar status on the pins even when the current mode
    cannot read mstatus.
    """
    s = await setup(dut)
    rng = random.Random(0xB007)
    mprv = 1 << 17
    mpp = 3 << 11
    spp = 1 << 8
    mie, mpie, sie, spie = 8, 128, 2, 32
    irq_flag = 1 << 63
    saved = {0x100: (0, 0, 0), 0x300: (0, 0, 0)}

    def check(priv: int, status: int) -> None:
        context = f"cycle {s.cycles} expected priv={priv} mstatus={status:#x}"
        assert int(dut.o_priv.value) == priv, context
        assert int(dut.o_mstatus.value) == status, context

    async def check_bank(bank: int) -> None:
        for offset, expected in enumerate(saved[bank], start=0x41):
            assert await s.access(bank + offset) == expected, (
                s.cycles,
                hex(bank + offset),
                hex(expected),
            )

    async def enter(bank: int, cause: int, value: int) -> None:
        pc = rng.randrange(0x1000, 0x10000, 2)
        if cause == 3:
            value = pc
        saved[bank] = (pc, cause, value)
        await s.idle(
            trap=1,
            trap_to_s=int(bank == 0x100),
            trap_pc=pc,
            trap_cause=cause,
            trap_value=value,
        )
        await s.idle(trap=0, trap_to_s=0, interrupts=0)

    for origin, flags, machine_irq in product((0, 1), range(16), (3, 7, 11)):
        # Return below M with arbitrary old stack bits. Vary SUM/MXR and
        # FS as sentinels for damage to fields outside the active stack.
        status = (10 << 32) | (rng.getrandbits(2) << 18) | (rng.randrange(3) << 13)
        status |= (origin << 11) | (rng.getrandbits(1) << 8) | mprv
        status |= sum(
            bit for i, bit in enumerate((mie, mpie, sie, spie)) if flags & (1 << i)
        )
        cause, value = rng.choice(
            ((2, 0x3000_2073), (8 + origin, 0), (13, rng.getrandbits(64)))
        )
        await s.access(0x302, 1 << cause, 1)
        await s.access(MIE, 1 << machine_irq, 1)
        await s.access(0x300, status, 1)
        check(3, status)
        await s.idle(mret=1)
        await s.idle(mret=0)
        status = (status & ~(mprv | mpp | mie)) | mpie | (mie if status & mpie else 0)
        check(origin, status)

        await enter(0x100, cause, value)
        status = (
            (status & ~(spie | sie | spp))
            | (spie if status & sie else 0)
            | (origin << 8)
        )
        check(1, status)
        await check_bank(0x100)
        # A machine interrupt preempts the supervisor before SRET.
        await s.idle(interrupts={3: 1, 7: 2, 11: 4}[machine_irq])
        await enter(0x300, irq_flag | machine_irq, 0)
        status = (
            (status & ~(mpie | mie | mpp)) | (mpie if status & mie else 0) | (1 << 11)
        )
        check(3, status)
        await check_bank(0x300)
        await check_bank(0x100)

        # M may execute SRET directly. In that case it also has to
        # clear MPRV and leave MPP, MIE and MPIE alone.
        await s.access(0x300, mprv, 2)
        status |= mprv
        if rng.getrandbits(1):
            await s.idle(mret=1)
            await s.idle(mret=0)
            status = (
                (status & ~(mprv | mpp | mie)) | mpie | (mie if status & mpie else 0)
            )
            check(1, status)
        await s.idle(sret=1)
        await s.idle(sret=0)
        status = (status & ~(mprv | spp | sie)) | spie | (sie if status & spie else 0)
        check(origin, status)

        # Use a nondelegated breakpoint to return to M for the next trial.
        await enter(0x300, 3, 0)
        status = (
            (status & ~(mpie | mie | mpp))
            | (mpie if status & mie else 0)
            | (origin << 11)
        )
        check(3, status)
        await check_bank(0x300)
        await check_bank(0x100)


@cocotb.test()
async def test_inhibit_fixed_counters_and_hpm_shadows(dut: Any) -> None:
    """Inhibit the two fixed counters independently of HPM cycles and retirements."""
    s = await setup(dut)
    frozen = 0x7FD
    seeds = {0: MASK64 - 1, 2: MASK64 - 2, 9: MASK64 - 3, 10: MASK64 - 4}
    await s.access(0x320, frozen, 1)
    # Neither enable register is a counting control. M can still read all
    # the shadows. CY and IR have no corresponding overflow interrupts.
    await s.access(MCOUNTEREN, 0, 1)
    await s.access(0x106, 0, 1)
    for enable in range(16):
        active = sum(((enable >> i) & 1) << n for i, n in enumerate(seeds))
        for n, initial in seeds.items():
            await s.access(0xB00 + n, initial, 1)
        await s.access(0x329, 9, 1)
        await s.access(0x32A, 10, 1)
        await s.access(MIP, LCOF, 3)
        await s.access(0x320, frozen ^ active, 1)
        start = s.cycles
        counts = (2, 0, 1, 2)
        for count in counts:
            await s.idle(hpm_instret=count)
        # The instruction setting inhibit counts under the preceding
        # controls. Supply its retirement on the commit edge.
        await s.step(
            raw_address=0x320,
            raw_op=1,
            raw_value=frozen,
            raw_valid=1,
            raw_is_csr=1,
            hpm_instret=0,
        )
        await s.idle(hpm_instret=1)
        elapsed = s.cycles - start
        await s.idle(3, hpm_instret=0, mtime=MASK64 - enable)
        assert await s.access(0xC01) == MASK64 - enable
        for n, initial in seeds.items():
            delta = elapsed if n in (0, 9) else sum(counts) + 1
            value = (initial + (delta if active & (1 << n) else 0)) & MASK64
            assert await s.access(0xB00 + n) == value, (active, n)
            assert await s.access(0xC00 + n) == value, (active, n)
        # Every enabled counter wrapped. Only HPM9 and HPM10 contribute.
        wraps = active & 0x600
        assert await s.access(SCOUNTOVF) == wraps, active
        assert bool(await s.access(MIP) & LCOF) == bool(wraps), active


@cocotb.test()
async def test_mixed_hpm_overflow_history(dut: Any) -> None:
    """Compare mixed event bursts in M, S and U against unsigned reference sums."""
    s = await setup(dut)
    rng = random.Random(0xC0F13)
    counters = (3, 4, 5, 6, 7, 8, 10)
    for trial, (priv, mode) in enumerate(((3, MINH), (1, SINH), (0, UINH)) * 32):
        # Program all controls in M. HPM9 stays deselected so elapsed
        # setup and observation cycles cannot raise an unrelated overflow.
        machine, supervisor = rng.getrandbits(11), rng.getrandbits(11)
        inhibit = rng.getrandbits(11) & 0x7FD
        await s.access(MCOUNTEREN, machine, 1)
        await s.access(0x106, supervisor, 1)
        await s.access(0x320, inhibit, 1)
        await s.access(MIP, LCOF, 3)
        controls = {n: n | (rng.getrandbits(4) << 60) for n in counters}
        totals = {n: MASK64 - rng.randrange(6) for n in counters}
        for n in counters:
            await s.access(0x320 + n, controls[n], 1)
            await s.access(0xB00 + n, totals[n], 1)
        assert not await s.access(MIP) & LCOF, trial
        await enter_priv(s, priv)
        for _ in range(8):
            retired = rng.randrange(3)
            branches = rng.randrange(retired + 1)
            misses = rng.randrange(min(branches, 1) + 1)
            pulses = rng.getrandbits(4)
            await s.idle(
                hpm_branches=branches,
                hpm_mispredicts=misses,
                hpm_events=pulses,
                hpm_instret=retired,
            )
            events = tuple(pulses >> i & 1 for i in range(4))
            increments = (branches, misses, *events, retired)
            for n, inc in zip(counters, increments, strict=True):
                if not (inhibit & (1 << n) or controls[n] & mode):
                    totals[n] += inc
        await s.idle(3, **EVENTS_OFF)
        wrapped = sum(1 << n for n in counters if totals[n] > MASK64)
        old_of = sum(1 << n for n in counters if controls[n] & OF)
        visible = {3: 0x7FF, 1: machine, 0: machine & supervisor}[priv]
        assert int(dut.o_counter_blocked.value) == 0x7FF ^ visible, trial
        for n in counters:
            if visible & (1 << n):
                assert await s.access(0xC00 + n) == totals[n] & MASK64, (trial, n)
        if priv == 1:
            assert await s.access(SCOUNTOVF) == (old_of | wrapped) & machine, trial
        await enter_priv(s, 3)
        assert await s.access(SCOUNTOVF) == old_of | wrapped, trial
        assert bool(await s.access(MIP) & LCOF) == bool(wrapped & ~old_of), trial
        for n in counters:
            assert await s.access(0xB00 + n) == totals[n] & MASK64, (trial, n)
            flags = OF if totals[n] > MASK64 else 0
            assert await s.access(0x320 + n) == controls[n] | flags, (trial, n)
