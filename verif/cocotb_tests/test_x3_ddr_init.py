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

"""Check the X3 and VCU118 DDR4 initializers.

Every location must be written before an ECC-checked read. Writes cover full
controller words to avoid read-modify-write of uninitialized data, and o_done
must wait for every write response. A refused write must withhold o_done.
The write channels stay idle before i_start and after o_done, when the board
hands them to the CPU.

Run x3_ddr_init or vcu118_ddr_init with test_run_cocotb.py. The same cases
run under x3_ddr_init_two_beats and x3_ddr_init_shallow. Select just the
directed response tests with --testcase 'test_write_response_.*'.
The registry reduces REGION_BYTES for simulation. Each board sets its full map.
"""

import os
import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.axi.write_responses import WriteEdge, WriteResponses

CLOCK_PERIOD_NS = 10

# Registry environment values must match REGION_BYTES, MAX_OUTSTANDING,
# DATA_BITS, and BEATS_PER_BURST. The geometry fallbacks are x3_ddr_init's
# defaults, the X3's single 512-bit beat per controller word.
REGION_BYTES = int(os.environ.get("DDR_INIT_REGION_BYTES", "4096"))
MAX_OUTSTANDING = int(os.environ.get("DDR_INIT_MAX_OUTSTANDING", "16"))
DATA_BITS = int(os.environ.get("DDR_INIT_DATA_BITS", "512"))
BEATS_PER_BURST = int(os.environ.get("DDR_INIT_BEATS_PER_BURST", "1"))

BYTES_PER_BEAT = DATA_BITS // 8
BYTES_PER_BURST = BYTES_PER_BEAT * BEATS_PER_BURST
TOTAL_BURSTS = REGION_BYTES // BYTES_PER_BURST
# The module clamps its cap to the burst count, which is what keeps the cap
# representable in the counters.
OUTSTANDING_CAP = min(MAX_OUTSTANDING, TOTAL_BURSTS)
FULL_STRB = (1 << BYTES_PER_BEAT) - 1
AW_SIZE = (BYTES_PER_BEAT - 1).bit_length()
RESP_OKAY = 0
RESP_DECERR = 3

# Generous: the ideal run is about TOTAL_BURSTS * BEATS_PER_BURST cycles.
RUN_TIMEOUT_CYCLES = 200 * TOTAL_BURSTS + 1000


class Sweep:
    """Predict the registered counts and handoff using only settled bus pins."""

    def __init__(self) -> None:
        """Start with no writes or errors after reset."""
        self.writes = WriteResponses()
        self.beat = 0
        self.started = False
        self.failed = False
        self.done = False

    def sample(self, dut: Any) -> WriteEdge:
        """Check offers against prior edges, then account for this edge."""
        writes = self.writes
        edge = WriteEdge.sample(dut, "o_", "i_", implicit_id=0)
        # The last response takes one more clock to release the board.
        self.done = (
            writes.aw == writes.wlast == writes.b == TOTAL_BURSTS and not self.failed
        )
        # Neither channel may spend a credit returned on this very edge.
        limit = min(TOTAL_BURSTS, writes.b + OUTSTANDING_CAP)
        if int(dut.o_awvalid.value):
            assert writes.aw < limit, f"AW offered beyond limit {limit}: {writes}"
        if int(dut.o_wvalid.value):
            assert writes.wlast < limit, f"W offered beyond limit {limit}: {writes}"
        writes.observe(edge)
        self.started |= bool(int(dut.i_start.value))
        if edge.wlast is not None:
            self.beat = (self.beat + 1) % BEATS_PER_BURST
            assert edge.wlast == (self.beat == 0), f"misplaced WLAST: {writes}"
        if edge.bid is not None and edge.bready:
            self.failed |= int(dut.i_bresp.value) != RESP_OKAY
        return edge

    def check_registered(self, dut: Any) -> None:
        """Compare after the flops settle, independently of the response driver."""
        writes = self.writes
        assert int(dut.aw_q.value) == writes.aw, writes
        assert int(dut.w_q.value) == writes.wlast, writes
        assert int(dut.b_q.value) == writes.b, writes
        assert int(dut.beat_q.value) == self.beat, writes
        assert int(dut.resp_error_q.value) == self.failed, writes
        assert int(dut.o_done.value) == self.done, writes
        assert int(dut.o_busy.value) == (not self.done), writes
        assert int(dut.o_bready.value) == (self.started and not self.done), writes
        if self.done:
            assert not int(dut.o_awvalid.value)
            assert not int(dut.o_wvalid.value)


class WriteSlave:
    """Record accepted AXI4 write bursts and beats.

    aw_ready_p and w_ready_p are per-cycle acceptance probabilities;
    b_delay is the response delay in cycles. address_waits_for_data holds
    AWREADY low until WVALID appears. AXI permits this, so a master that
    waits for AWREADY before asserting WVALID would deadlock.
    """

    def __init__(  # noqa: D107 - the class docstring covers the arguments
        self,
        dut: Any,
        rng: random.Random,
        aw_ready_p: float = 1.0,
        w_ready_p: float = 1.0,
        b_delay: int = 0,
        address_waits_for_data: bool = False,
        bresp: int = RESP_OKAY,
    ) -> None:
        self._dut = dut
        self._rng = rng
        self._aw_ready_p = aw_ready_p
        self._w_ready_p = w_ready_p
        self._b_delay = b_delay
        self._address_waits_for_data = address_waits_for_data
        self._bresp = bresp
        self.addresses: list[int] = []
        self.beats: list[tuple[int, int, int]] = []  # data, strobe, last
        self.max_outstanding = 0
        self._queued: list[int] = []  # cycles remaining before each response
        self._addresses_accepted = 0
        self._bursts_with_data = 0
        self._responses_sent = 0
        # Last cycle's request-channel state, for the persistence checks.
        self._held: dict[str, tuple[int, ...] | None] = {"aw": None, "w": None}
        self._task = cocotb.start_soon(self._run())

    @property
    def responses_sent(self) -> int:
        """Write responses this slave has returned and seen accepted."""
        return self._responses_sent

    def stop(self) -> None:
        """Stop driving; the next test resets the module from scratch."""
        self._task.cancel()

    def _check_persistence(self, dut: Any) -> None:
        """Require an unaccepted request to be offered again unchanged.

        Without this, a module that gated its own valid with the slave's
        ready would satisfy every handshake these tests count and pass.
        """
        for channel, valid, ready, payload in (
            (
                "aw",
                dut.o_awvalid,
                dut.i_awready,
                (dut.o_awaddr, dut.o_awlen, dut.o_awsize, dut.o_awburst, dut.o_awid),
            ),
            ("w", dut.o_wvalid, dut.i_wready, (dut.o_wdata, dut.o_wstrb, dut.o_wlast)),
        ):
            held = self._held[channel]
            now = tuple(int(signal.value) for signal in payload)
            if held is not None:
                assert int(valid.value), (
                    f"{channel.upper()}VALID dropped before its handshake"
                )
                assert now == held, (
                    f"the {channel.upper()} payload changed while waiting for ready"
                )
            self._held[channel] = (
                now if int(valid.value) and not int(ready.value) else None
            )

    async def _run(self) -> None:
        dut = self._dut
        sweep = Sweep()
        bvalid = 0
        while True:
            await FallingEdge(dut.i_clk)
            aw_ready = 1 if self._rng.random() < self._aw_ready_p else 0
            if self._address_waits_for_data and not int(dut.o_wvalid.value):
                aw_ready = 0
            dut.i_awready.value = aw_ready
            dut.i_wready.value = 1 if self._rng.random() < self._w_ready_p else 0
            # A queued response becomes visible once its delay has run out.
            if not bvalid and self._queued and self._queued[0] <= 0:
                self._queued.pop(0)
                bvalid = 1
            dut.i_bvalid.value = bvalid
            dut.i_bresp.value = self._bresp

            await ReadOnly()
            sweep.sample(dut)
            self._check_persistence(dut)
            aw_fire = int(dut.o_awvalid.value) and int(dut.i_awready.value)
            w_fire = int(dut.o_wvalid.value) and int(dut.i_wready.value)
            w_last = w_fire and int(dut.o_wlast.value)
            b_fire = bvalid and int(dut.o_bready.value)
            if aw_fire:
                self.addresses.append(int(dut.o_awaddr.value))
                assert int(dut.o_awlen.value) == BEATS_PER_BURST - 1, (
                    f"burst length {int(dut.o_awlen.value)} is not "
                    f"{BEATS_PER_BURST - 1} beats"
                )
                assert int(dut.o_awsize.value) == AW_SIZE, (
                    f"burst size {int(dut.o_awsize.value)} does not describe "
                    f"{BYTES_PER_BEAT}-byte beats"
                )
                assert int(dut.o_awburst.value) == 0b01, "bursts must be INCR"
            if w_fire:
                self.beats.append(
                    (
                        int(dut.o_wdata.value),
                        int(dut.o_wstrb.value),
                        int(dut.o_wlast.value),
                    )
                )
            outstanding = len(self.addresses) - self._responses_sent
            self.max_outstanding = max(self.max_outstanding, outstanding)

            await RisingEdge(dut.i_clk)
            self._queued = [max(0, delay - 1) for delay in self._queued]
            # AXI permits a response only after both the address and the
            # burst's entire data have been accepted.
            if aw_fire:
                self._addresses_accepted += 1
            if w_last:
                self._bursts_with_data += 1
            ready_to_respond = min(self._addresses_accepted, self._bursts_with_data)
            while len(self._queued) + self._responses_sent + bvalid < ready_to_respond:
                self._queued.append(self._b_delay)
            if b_fire:
                self._responses_sent += 1
                bvalid = 0
            await ReadOnly()
            sweep.check_registered(dut)


def _idle_inputs(dut: Any) -> None:
    dut.i_rst_n.value = 0
    dut.i_start.value = 0
    dut.i_awready.value = 0
    dut.i_wready.value = 0
    dut.i_bvalid.value = 0
    dut.i_bresp.value = RESP_OKAY


async def _reset(dut: Any) -> Clock:
    clock = Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns")
    clock.start()
    _idle_inputs(dut)
    for _ in range(5):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1
    await FallingEdge(dut.i_clk)
    return clock


async def _cycle(
    dut: Any,
    sweep: Sweep,
    *,
    aw: bool = False,
    w: bool = False,
    b: bool = False,
    error: bool = False,
    reject: str = "",
) -> WriteEdge:
    """Drive READY and B on the falling edge and sample before the rising edge."""
    await FallingEdge(dut.i_clk)
    dut.i_awready.value = int(aw)
    dut.i_wready.value = int(w)
    dut.i_bvalid.value = int(b)
    dut.i_bresp.value = RESP_DECERR if error else RESP_OKAY
    await ReadOnly()
    if reject:
        edge = WriteEdge.sample(dut, "o_", "i_", implicit_id=0)
        assert edge.bid == 0 and edge.bready == sweep.started, edge
        with pytest.raises(AssertionError, match=reject):
            sweep.sample(dut)
        dut._log.info("Rejected %s on %s with prior %s", reject, edge, sweep.writes)
        # Clock the illegal input once. Reset before the RTL checks the
        # resulting counts so only the pre-edge observer decides this case.
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        _idle_inputs(dut)
        await RisingEdge(dut.i_clk)
        return edge
    edge = sweep.sample(dut)
    if b:
        assert edge.bready, "expected the running initializer to accept B"
    await RisingEdge(dut.i_clk)
    await ReadOnly()
    sweep.check_registered(dut)
    return edge


async def _burst(
    dut: Any,
    sweep: Sweep,
    *,
    aw: bool = True,
    w: bool = True,
    b: bool = False,
    reject: str = "",
) -> None:
    """Arrange any AW and B transfers on the edge accepting the last beat."""
    for _ in range(BEATS_PER_BURST - 1 if w else 0):
        await _cycle(dut, sweep)
        edge = await _cycle(dut, sweep, w=True)
        assert edge.wlast is False, edge
    # Allow a registered VALID to rearm, with both READYs low.
    await _cycle(dut, sweep)
    edge = await _cycle(dut, sweep, aw=aw, w=w, b=b, reject=reject)
    assert edge.aw == (0 if aw else None), edge
    assert edge.wlast == (True if w else None), edge


@cocotb.test()
@cocotb.parametrize(
    case=(
        "idle",
        "unmatched",
        "aw_only",
        "wlast_only",
        "first_pair",
        "with_wlast",
        "with_aw",
        "duplicate",
    )
)
async def test_write_response_rejected(dut: Any, case: str) -> None:
    """Reject B without a previously accepted, still unacknowledged pair."""
    await _reset(dut)
    dut.i_start.value = int(case != "idle")
    sweep = Sweep()
    if case in ("aw_only", "with_wlast"):
        await _burst(dut, sweep, w=False)
    elif case in ("wlast_only", "with_aw"):
        await _burst(dut, sweep, aw=False)
    elif case == "duplicate":
        await _burst(dut, sweep)
        await _cycle(dut, sweep, b=True)
    # A simultaneous first AW, WLAST and B leaves all three counters equal.
    missing = "WLAST" if case in ("aw_only", "with_wlast") else "AW"
    await _burst(
        dut,
        sweep,
        aw=case in ("first_pair", "with_aw"),
        w=case in ("first_pair", "with_wlast"),
        b=True,
        reject=f"B without prior {missing}",
    )


@cocotb.test()
@cocotb.parametrize(lead=("aw", "wlast"))
async def test_write_response_limits(dut: Any, lead: str) -> None:
    """Fill each channel alone, delay B at capacity, then drain the whole sweep."""
    await _reset(dut)
    dut.i_start.value = 1
    sweep = Sweep()
    for channel in (lead, "wlast" if lead == "aw" else "aw"):
        for _ in range(OUTSTANDING_CAP):
            await _burst(dut, sweep, aw=channel == "aw", w=channel == "wlast")
        for _ in range(5):
            await _cycle(dut, sweep, aw=channel == "aw", w=channel == "wlast")
    assert sweep.writes.aw == sweep.writes.wlast == OUTSTANDING_CAP
    assert sweep.writes.b == 0

    # Return one credit. Each later pair can overlap B for an older burst.
    await _cycle(dut, sweep, b=True)
    for _ in range(TOTAL_BURSTS - OUTSTANDING_CAP):
        await _burst(dut, sweep, b=True)
    for _ in range(OUTSTANDING_CAP - 2):
        await _cycle(dut, sweep, b=True)
    assert sweep.writes.b == TOTAL_BURSTS - 1
    for _ in range(7):
        await _cycle(dut, sweep, aw=True, w=True)
    await _cycle(dut, sweep, b=True)
    for _ in range(4):
        await _cycle(dut, sweep, aw=True, w=True)
    assert sweep.done


@cocotb.test()
async def test_write_response_s00_window(dut: Any) -> None:
    """Backpressure the ECC sweep at eight writes until an older B returns."""
    await _reset(dut)
    dut.i_start.value = 1
    sweep = Sweep()
    # The board initializers allow 16 writes on ID zero. Exercise a peer
    # accepting only eight, also respecting smaller unit configurations.
    window = min(8, OUTSTANDING_CAP)
    for _ in range(window):
        await _burst(dut, sweep)
    for issued in range(window, TOTAL_BURSTS):
        assert sweep.writes.aw == sweep.writes.wlast == sweep.writes.b + window
        for _ in range(2):
            await _cycle(dut, sweep)
            if window < OUTSTANDING_CAP:
                assert int(dut.o_awvalid.value) and int(dut.o_wvalid.value)
                assert int(dut.o_awaddr.value) == issued * BYTES_PER_BURST
        await _cycle(dut, sweep, b=True)
        await _burst(dut, sweep)
    for _ in range(window):
        await _cycle(dut, sweep, b=True)
    await _cycle(dut, sweep)
    assert sweep.done and sweep.writes.b == TOTAL_BURSTS


@cocotb.test()
async def test_write_response_last_error(dut: Any) -> None:
    """Overlap B with the next pair, then refuse only the last write."""
    await _reset(dut)
    dut.i_start.value = 1
    sweep = Sweep()
    for burst in range(TOTAL_BURSTS):
        await _burst(dut, sweep, b=burst > 0)
    await _cycle(dut, sweep, b=True, error=True)
    assert sweep.writes.b == TOTAL_BURSTS
    for _ in range(12):
        await _cycle(dut, sweep, aw=True, w=True)
    assert sweep.failed and not sweep.done


async def _run_to_done(dut: Any) -> int:
    """Start the module and wait for o_done; returns the cycles it took."""
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 1
    for cycle in range(RUN_TIMEOUT_CYCLES):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        if int(dut.o_done.value):
            return cycle
    raise AssertionError(f"o_done never asserted within {RUN_TIMEOUT_CYCLES} cycles")


def _check_coverage(slave: WriteSlave) -> None:
    """Every burst of the region, once, in order, with every byte written."""
    expected = [i * BYTES_PER_BURST for i in range(TOTAL_BURSTS)]
    if slave.addresses != expected:
        mismatch = next(
            (i for i, (a, e) in enumerate(zip(slave.addresses, expected)) if a != e),
            min(len(slave.addresses), len(expected)),
        )
        raise AssertionError(
            f"the region was not covered once in order: {len(slave.addresses)} "
            f"bursts of {TOTAL_BURSTS}, first difference at burst {mismatch}"
        )
    assert len(slave.beats) == TOTAL_BURSTS * BEATS_PER_BURST, (
        f"{len(slave.beats)} beats for {TOTAL_BURSTS} bursts of {BEATS_PER_BURST}"
    )
    for index, (data, strobe, last) in enumerate(slave.beats):
        assert strobe == FULL_STRB, (
            f"beat {index} wrote strobe 0x{strobe:x}, not the full "
            f"0x{FULL_STRB:x}: the controller would read the array to "
            f"recompute its check code"
        )
        assert data == 0, f"beat {index} wrote 0x{data:x}, not zero"
        expected_last = (index % BEATS_PER_BURST) == BEATS_PER_BURST - 1
        assert bool(last) == expected_last, f"beat {index} marked last={last}"


@cocotb.test()
async def test_covers_region_once(dut: Any) -> None:
    """Against an always-ready slave, the whole region is written once."""
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(1))
    await _run_to_done(dut)
    _check_coverage(slave)
    assert slave.responses_sent == TOTAL_BURSTS, (
        f"o_done asserted with {TOTAL_BURSTS - slave.responses_sent} writes "
        f"still unacknowledged"
    )
    assert not int(dut.o_busy.value), "o_busy is still set at o_done"
    slave.stop()


@cocotb.test()
async def test_covers_region_under_backpressure(dut: Any) -> None:
    """Stalled channels and delayed responses change nothing but the time."""
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(7), aw_ready_p=0.4, w_ready_p=0.35, b_delay=6)
    await _run_to_done(dut)
    _check_coverage(slave)
    assert slave.responses_sent == TOTAL_BURSTS, "o_done with writes unacknowledged"
    assert slave.max_outstanding <= OUTSTANDING_CAP, (
        f"{slave.max_outstanding} writes were outstanding, above the "
        f"{OUTSTANDING_CAP} the module allows"
    )
    slave.stop()


@cocotb.test()
async def test_idle_before_start(dut: Any) -> None:
    """Nothing is driven until calibration is reported."""
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(3))
    for _ in range(50):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_awvalid.value), "a write address before i_start"
        assert not int(dut.o_wvalid.value), "write data before i_start"
    assert int(dut.o_busy.value), "o_busy dropped before the region was written"
    assert not slave.addresses, "the slave saw a burst before i_start"
    slave.stop()


@cocotb.test()
async def test_quiet_after_done(dut: Any) -> None:
    """After o_done the write channels stay idle: the board hands them back."""
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(11))
    await _run_to_done(dut)
    bursts_at_done = len(slave.addresses)
    for _ in range(200):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_awvalid.value), "a write address after o_done"
        assert not int(dut.o_wvalid.value), "write data after o_done"
        assert int(dut.o_done.value), "o_done did not stay set"
    assert len(slave.addresses) == bursts_at_done, "a burst was issued after o_done"
    slave.stop()


@cocotb.test()
async def test_starts_with_the_default_outstanding_cap(dut: Any) -> None:
    """The outstanding cap must not truncate to zero and block startup.

    The burst count sets the counter width. For a small region, an
    unclamped cap can truncate to zero and hold both request valids low.
    """
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(23))
    await _run_to_done(dut)
    _check_coverage(slave)
    slave.stop()


@cocotb.test()
async def test_address_may_wait_for_data(dut: Any) -> None:
    """A slave that holds AWREADY until it sees WVALID must still be served.

    AXI allows that ordering, so write data may not wait on the address
    handshake. If it did, both sides would wait for the other and no burst
    would ever be issued.
    """
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(31), address_waits_for_data=True, b_delay=2)
    await _run_to_done(dut)
    _check_coverage(slave)
    assert slave.responses_sent == TOTAL_BURSTS, "o_done with writes unacknowledged"
    slave.stop()


@cocotb.test()
async def test_requests_do_not_wait_for_ready(dut: Any) -> None:
    """Both request channels must assert valid while ready stays low.

    Gating valid with ready never leaves a request waiting, so the
    persistence check alone cannot detect it.
    """
    await _reset(dut)
    dut.i_awready.value = 0
    dut.i_wready.value = 0
    dut.i_bvalid.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 1

    # Give the module a few cycles to latch i_start before checking.
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    for cycle in range(40):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_awvalid.value), (
            f"no write address offered at cycle {cycle} with AWREADY held low"
        )
        assert int(dut.o_wvalid.value), (
            f"no write data offered at cycle {cycle} with WREADY held low"
        )
        assert int(dut.o_busy.value) and not int(dut.o_done.value), (
            "the module reported done without writing anything"
        )


@cocotb.test()
async def test_a_refused_write_never_completes(dut: Any) -> None:
    """A response other than OKAY must withhold done for good.

    The memory controller answers OKAY unconditionally, but the interconnect
    between it and this module answers a request it cannot route with DECERR,
    and that write did not happen. Reporting done then would release the board
    onto memory that was never fully written.
    """
    await _reset(dut)
    slave = WriteSlave(dut, random.Random(41), bresp=RESP_DECERR)
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 1
    # Long enough that an unrefused run of this region would have finished
    # several times over.
    for _ in range(RUN_TIMEOUT_CYCLES // 4):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_done.value), "done was reported after a refused write"
        assert int(dut.o_busy.value), "busy dropped after a refused write"
    slave.stop()


@cocotb.test()
@cocotb.parametrize(pulse=("between_edges", "stopped_clock", "mid_sweep"))
async def test_async_restart(dut: Any, pulse: str) -> None:
    """A clockless reset drops DONE or outstanding work and restarts at zero."""
    clock = await _reset(dut)
    slave = WriteSlave(dut, random.Random(53), b_delay=12)
    if pulse == "mid_sweep":
        dut.i_start.value = 1
        for _ in range(32):
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            if (
                slave.addresses
                and not slave.responses_sent
                and int(dut.o_awvalid.value)
                and int(dut.o_wvalid.value)
            ):
                break
        else:
            raise AssertionError("did not reach an outstanding write with both VALIDs")
    else:
        await _run_to_done(dut)
        _check_coverage(slave)
        assert slave.responses_sent == TOTAL_BURSTS

    await FallingEdge(dut.i_clk)
    slave.stop()
    if pulse == "stopped_clock":
        clock.stop()
    await Timer(1, unit="ns")
    _idle_inputs(dut)
    await Timer(1 if pulse != "stopped_clock" else 100, unit="ns")
    assert not int(dut.i_clk.value)
    assert int(dut.o_busy.value)
    for name in (
        "o_done",
        "o_awvalid",
        "o_wvalid",
        "o_bready",
        "aw_q",
        "w_q",
        "b_q",
        "addr_q",
        "beat_q",
        "resp_error_q",
        "started_q",
    ):
        assert int(getattr(dut, name).value) == 0, name
    dut.i_rst_n.value = 1
    if pulse == "stopped_clock":
        clock.start(start_high=False)
    fresh = WriteSlave(
        dut, random.Random(59), aw_ready_p=0.65, w_ready_p=0.5, b_delay=4
    )
    await _run_to_done(dut)
    _check_coverage(fresh)
    assert fresh.responses_sent == TOTAL_BURSTS
    fresh.stop()
