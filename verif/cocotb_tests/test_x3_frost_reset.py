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

"""Exercise X3 release and restart with independent clock and calibration loss."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.x3_board import (
    CHANNELS,
    COUNT,
    DIV,
    GTY,
    HOLD_CYCLES,
    ON_OFF,
    PERIOD_PS,
    POLL,
    STATUS,
    WORDS,
    Sample,
    X3Board,
)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_cold_handoff(dut: Any) -> None:
    """Positive control for sweep accounting, polling and the S01 write peer."""
    b = X3Board(dut)
    await b.boot()
    await b.loader_write("JAW")
    b.stall.clear()
    await b.advance(2 * POLL)
    assert not b.j.busy.value and b.accepted.count("JB") == 1
    assert b.polls >= 2 and b.cpu.i_ecc_present.value
    dut._log.info(
        "div=%d scrub=%s B=%s ECC reads=%s polls=%d JTAG=%s",
        DIV,
        b.addresses,
        b.responses,
        b.reads,
        b.polls,
        [ch for ch in b.accepted if ch.startswith("J")],
    )


async def _interrupt(
    b: X3Board, form: str, *, ready: bool = False
) -> tuple[Sample, list[Sample], tuple[int, ...]]:
    """Interrupt the source and count reset samples in the recipient domains."""
    assert b.sample().fabric and b.d.mem_ok.value and b.sample().calibrated
    counts = b.reset_counts()
    before = b.edges()
    if form == "stopped":
        await Timer(4 * PERIOD_PS, unit="ps")
    await b.supervisor(False)
    await b.calibration(False)
    fall = b.sample()
    assert not fall.fabric and not fall.core
    if form == "running":
        for _ in range(68):
            sample = await b.tick()
            assert not sample.fabric and not sample.core
    elif form == "stopped":
        await Timer(80, unit="ns")
        assert b.edges()[2] - before[2] >= 26
    else:
        assert form == "between"
        await Timer(PERIOD_PS // 8, unit="ps")
    assert not b.accepted and not b.dut.cpu_clock_locked.value
    if form != "running":
        assert b.sample() == fall
    await b.supervisor(True)
    if form == "stopped":
        await Timer(4 * PERIOD_PS, unit="ps")
    if form != "running":
        assert b.edges()[:2] == before[:2], "unexpected edge during source pulse"
    # GTY lock cannot actually rise in a gap. Its supervisor's good
    # indication returns there, but o_locked still waits for two edges.
    b.stall.clear()
    if ready:
        await b.calibration(True)
    resumed = []
    lock = []
    for _ in range(12):
        lock.append(bool(b.dut.cpu_clock_locked.value))
        resumed.append(await b.tick())
    assert lock[:3] == [not GTY, not GTY, True]
    # Count the raw stimulus separately from the visible reset. The
    # fabric is free to extend reset after the source is good again.
    while not all(s.fabric for s in resumed[-4:]):
        resumed.append(await b.tick())
    assert bool(b.d.mem_ok.value) == bool(b.dut.mem_ok_synced.value) == ready
    low = tuple(end - start for end, start in zip(b.reset_counts(), counts))
    assert low[0] >= (68 if form == "running" else 0) + 2 * GTY
    if form == "stopped":
        assert low[2] >= 26
    if not ready:
        assert not b.accepted
    return fall, resumed, low


async def _in_sweep(b: X3Board) -> None:
    """Stop with exactly one acknowledged word and both next offers pending."""
    await b.prepare()
    await b.calibration(True)
    for _ in range(12):
        await b.tick()
        if b.b:
            break
    b.stall.update(("AW", "W"))
    await b.tick()
    assert b.addresses == b.responses == [0] and b.beats == 1
    assert b.sample().valid == ("AW", "W") and b.init.o_busy.value
    assert int(b.d.S00_AXI_awaddr.value) == 64 and not b.d.jtag_aresetn.value


async def _rejoin(dut: Any, form: str, phase: int, booted: bool) -> None:
    b = X3Board(dut)
    if booted:
        await b.boot()
        # Polling starts when the consumer leaves reset. Stall the
        # next STATUS before setting up the independent loader write.
        b.stall.add("R")
        await b.loader_write("JAW")
        for _ in range(2 * POLL):
            await b.tick()
            if b.r == STATUS:
                break
        assert b.r == STATUS and b.ecc.addr_done_q.value and b.polls > 0
    else:
        await _in_sweep(b)
    await b.align(phase)
    if booted:
        assert b.j.awvalid.value and not b.j.awready.value and b.cpu.i_rst_n.value
    fall, resumed, low = await _interrupt(b, form)
    early_loader = fall.loader or any(
        s.loader and (not s.fabric or s.busy) for s in resumed
    )
    old_core = any(s.core for s in resumed)
    stale = [s.valid for s in resumed if s.fabric and s.valid]
    old_poll = bool(b.ecc.addr_done_q.value)
    await b.calibration(True)
    early = False
    for _ in range(64):
        if b.responses != WORDS and (
            b.cpu.i_rst_n.value or b.d.jtag_aresetn.value or b.init.o_done.value
        ):
            early = True
        await b.tick()
    trace = (
        f"div={DIV} {form} phase={phase} booted={booted} "
        f"low(cpu,/4,ui,init,reader,loader,overlap)={low} JTAG@fall={int(fall.loader)} "
        f"resume(core,cal,JTAG)={[(int(s.core), int(s.calibrated), int(s.loader)) for s in resumed[:4]]} "
        f"stale={stale[:2]} pending poll={int(old_poll)} AW={b.addresses} B={b.responses} "
        f"early={int(early)} polls={b.polls} S01={[ch for ch in b.accepted if ch.startswith('J')]}"
    )
    dut._log.info(trace)
    fresh = b.addresses == b.responses == WORDS and b.beats == 4
    released = b.cpu.i_rst_n.value and b.d.jtag_aresetn.value
    old_jtag = any(ch.startswith("J") for ch in b.accepted)
    assert fresh and released and b.polls and not old_poll, trace
    assert not early_loader and not early and not old_core, trace
    assert not stale and not old_jtag and not any(s.calibrated for s in resumed), trace


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(phase=(0, 1, 2, 3))
async def test_running_sweep_restart(dut: Any, phase: int) -> None:
    """Running clocks let the interrupted initializer sample reset."""
    await _rejoin(dut, "running", phase, False)


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(form=("stopped", "between"), phase=(0, 1, 2, 3))
async def test_interrupted_sweep(dut: Any, form: str, phase: int) -> None:
    """A fresh sweep must start at zero after the source returns."""
    await _rejoin(dut, form, phase, False)


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(form=("running", "stopped", "between"), phase=(0, 1, 2, 3))
async def test_booted_restart(dut: Any, form: str, phase: int) -> None:
    """Interrupt a stalled loader and an ECC poll with the CPU released."""
    await _rejoin(dut, form, phase, True)


async def _stall(b: X3Board, channel: str) -> None:
    """Withhold only the requested READY and prove the offer was stalled."""
    if channel in ("AW", "W"):
        await b.prepare()
        b.stall.add(channel)
        await b.calibration(True)
        await b.advance(12)
        assert (len(b.aw), b.w) == ((0, 4) if channel == "AW" else (4, 0))
        assert not b.responses and not b.b
    elif channel == "AR":
        await b.boot()
        b.stall.add("AR")
        await b.advance(2 * POLL)
        assert int(b.d.ECC_AXI_araddr.value) == STATUS and b.r is None
    else:
        await b.boot()
        await b.loader_write(channel)
        # Start the isolated loader stall check in a fresh inter-poll gap.
        for _ in range(2 * POLL):
            await b.tick()
            if b.polls == 2:
                break
        assert b.polls == 2
    await b.align(0)
    assert b.sample().valid == (channel,)
    ready = (
        b.d.S00_AXI_awready,
        b.d.S00_AXI_wready,
        b.d.ECC_AXI_arready,
        b.j.awready,
        b.j.wready,
    )
    assert [name for name, pin in zip(CHANNELS, ready) if not pin.value] == [channel]
    count = len(b.accepted)
    await b.advance(4)
    assert b.phase == 0
    assert b.sample().valid == (channel,) and channel not in b.accepted[count:]


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(channel=CHANNELS, form=("between", "stopped", "running"))
async def test_axi_reset(dut: Any, channel: str, form: str) -> None:
    """Check the reset interval and the first edge with READY high on each port."""
    b = X3Board(dut)
    await _stall(b, channel)
    fall, resumed, low = await _interrupt(b, form, ready=True)
    # IHI 0022H A3.1.2 permits a new VALID to rise *after* the first
    # rising edge with ARESETn high. It cannot already be sampled there.
    first = next(
        i
        for i, s in enumerate(resumed)
        if s.fabric and (not channel.startswith("J") or i % 4 == 0)
    )
    during = set(fall.valid)
    for s in resumed[:first]:
        if not s.fabric:
            during.update(s.valid)
    old = channel in resumed[first].valid
    assert (channel in resumed[first].taken) == old, (
        "READY must be high on the first active edge"
    )
    await b.advance(32)
    # A response must be earned by a complete new request. In particular
    # never pair a resumed half-write with a half discarded at reset.
    assert len(b.responses) <= min(len(b.addresses), b.beats)
    assert "JB" not in b.accepted
    # The source returned at phase zero. Count overlapping CPU/4 edges
    # after that point, excluding any edges during a long source pulse.
    overlap = sum(not s.fabric and not s.loader for s in resumed[::4])
    trace = (
        f"div={DIV} {channel} {form} VALID@reset={sorted(during)} "
        f"low(cpu,/4,ui,init,reader,loader,overlap)={low} returning overlap={overlap} "
        f"first active edge={first + 1} VALID={resumed[first].valid} "
        f"old accepted={old} post={b.accepted[:10]}"
    )
    dut._log.info(trace)
    assert not during and not old, trace
    assert overlap >= 16 and min(low) >= 16, trace
    assert low[0] == low[3] == low[4], trace
    assert b.responses == b.addresses == WORDS and b.polls


async def _dip(dut: Any, width: int, phase: int) -> None:
    b = X3Board(dut)
    await b.boot()
    # Skip only the long idle part of the startup delay. The observer
    # clocks the real two-stage sampler and the terminal count in the
    # subsystem, with the BRAM loader idle throughout.
    probe = b.cpu.programming
    await b.advance(8)
    assert probe.rst_n_div4.value and not probe.programming_reset_n.value
    assert len(probe.programming_reset_counter) == 16
    probe.programming_reset_counter.value = 0xFFFE
    await b.advance(8)
    await b.align(phase)
    assert probe.programming_reset_n.value
    raw, core, sampled, effective = [], [], [], []
    for edge in range(width + 40):
        if edge in (0, width):
            await b.calibration(edge == width)
        assert b.phase == (phase + edge) % 4
        raw.append(int(b.d.mem_ok.value))
        slow = b.phase == 0
        timer = bool(probe.programming_reset_n.value)
        s = await b.tick()
        assert s.fabric and not s.busy and s.loader
        core.append(int(s.core))
        effective.append(int(s.core and timer))
        if slow:
            sampled.append(int(s.core))
    assert raw == [0] * width + [1] * 40
    assert core[-1] and sampled[-1] and b.responses == WORDS
    # Measure the input itself before checking the timer's contribution.
    # A second pulse cannot extend the first one retroactively.
    start = core.index(0)
    count = core.index(1, start) - start
    divided = sampled.count(0)
    assert not probe.programming_reset_n.value
    end = next(
        (n for n in range(start, len(effective)) if effective[n]), len(effective)
    )
    slow_low = sum((phase + n) % 4 == 0 for n in range(start, end))
    trace = (
        f"div={DIV} phase={phase} mem_ok low={width} "
        f"i_rst_n={''.join(map(str, core[: width + HOLD_CYCLES + 6]))} "
        f"low(main,/4)={count}/{divided} timer restarted={bool(divided)} "
        f"first combined reset={end - start}/{slow_low} loader stayed released"
    )
    dut._log.info(trace)
    assert count == core.count(0) == width - 1 + HOLD_CYCLES and divided >= 5, trace
    assert end - start >= HOLD_CYCLES and slow_low >= 5, trace


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(width=(1, 2, 3, 4), phase=(0, 1, 2, 3))
async def test_short_calibration_dip(dut: Any, width: int, phase: int) -> None:
    """Check both domains before the subsystem's programming timer can intervene."""
    await _dip(dut, width, phase)


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(phase=(0, 1, 2, 3))
async def test_long_calibration_dip(dut: Any, phase: int) -> None:
    """The minimum-length pulse must span five CPU/4 edges."""
    await _dip(dut, 20, phase)


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(phase=(0, 1, 2, 3))
async def test_calibration_bounce(dut: Any, phase: int) -> None:
    """Revoke the last pending release and restart the full interval."""
    b = X3Board(dut)
    await b.boot()
    await b.align(phase)
    good = HOLD_CYCLES
    for ready, cycles in ((False, 1), (True, HOLD_CYCLES - 1), (False, 1), (True, 32)):
        await b.calibration(ready)
        for _ in range(cycles):
            s = await b.tick()
            assert s.fabric and s.loader and not s.busy
            good = good + 1 if s.calibrated else 0
            assert bool(b.cpu.i_rst_n.value) == (good >= HOLD_CYCLES)
    assert b.cpu.i_rst_n.value and b.responses == WORDS


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_repeated_ui_reset_with_running_clocks(dut: Any) -> None:
    """A second UI pulse restarts the fabric hold while the CPU clocks run."""
    b = X3Board(dut)
    await b.boot()
    quiet = Sample(False, False, False, True, False, ())
    await b.pulse_ui_reset(running=True)
    for _ in range(32):
        assert await b.tick() == quiet
    assert not b.d.cpu_aresetn.value
    await b.pulse_ui_reset(running=True)
    start = b.edges()[1]
    while b.edges()[1] - start < 16:
        assert await b.tick() == quiet
        assert not b.d.sys_reset.value
    assert not b.d.cpu_aresetn.value
    for _ in range(4):
        if b.d.cpu_aresetn.value:
            break
        assert await b.tick() == quiet
    assert b.d.cpu_aresetn.value
    for _ in range(128):
        if b.responses != WORDS:
            assert not (b.cpu.i_rst_n.value or b.d.jtag_aresetn.value)
        await b.tick()
    assert b.addresses == b.responses == WORDS and b.beats == 4
    assert b.cpu.i_rst_n.value and b.d.jtag_aresetn.value
    assert b.reads[:3] == [ON_OFF, STATUS, COUNT]


@cocotb.test(timeout_time=10, timeout_unit="us")
@cocotb.parametrize(point=("stalled", "split", "final_b"), reset=(False, True))
async def test_sweep_recalibration(dut: Any, point: str, reset: bool) -> None:
    """Compare silent loss of work with a signaled controller reset during a sweep."""
    b = X3Board(dut)
    await b.prepare()
    if point != "final_b":
        b.stall.add("W")
        if point == "stalled":
            b.stall.add("AW")
    await b.calibration(True)
    if point == "final_b":
        for _ in range(16):
            await b.tick()
            if len(b.responses) == 3:
                break
        assert b.responses == WORDS[:-1] and list(b.b) == [192]
        # Present the last reply, then lose it before the handshake edge.
        await b.calibration(True)
        assert b.d.S00_AXI_bvalid.value and b.d.S00_AXI_bready.value
    else:
        await b.advance(12)
        assert b.d.S00_AXI_wvalid.value and not b.d.S00_AXI_wready.value
        assert list(b.aw) == ([] if point == "stalled" else WORDS)
        assert not b.beats
    assert b.init.started_q.value and not b.init.o_done.value
    await b.calibration(False, lose_pending=not reset)
    if reset:
        await b.pulse_ui_reset()
    b.stall.clear()
    assert not b.b and not b.aw
    await b.advance(24)
    assert not b.dut.mem_ok_synced.value
    assert bool(b.d.cpu_aresetn.value) == (not reset)
    assert not b.cpu.i_rst_n.value and not b.d.jtag_aresetn.value
    assert bool(b.d.S00_AXI_wvalid.value) == (not reset and point != "final_b")
    await b.calibration(True)
    for _ in range(128):
        if b.responses != WORDS:
            assert (
                not b.init.o_done.value
                and not b.cpu.i_rst_n.value
                and not b.d.jtag_aresetn.value
            )
        await b.tick()
    if reset or point == "stalled":
        assert b.addresses == b.responses == WORDS and b.beats == 4
        assert b.cpu.i_rst_n.value and b.d.jtag_aresetn.value and b.polls
    else:
        assert b.responses == (WORDS[:-1] if point == "final_b" else [])
        assert not b.init.o_done.value and not b.reads
    dut._log.info(
        "%s recalibrated UI reset=%s AW=%s W=%d B=%s done=%d",
        point,
        reset,
        b.addresses,
        b.beats,
        b.responses,
        int(b.init.o_done.value),
    )


async def _reader_recalibration(dut: Any, lost: bool) -> None:
    """Pause an accepted status read after one poll, then restore the slave."""
    b = X3Board(dut)
    await b.boot()
    b.stall.add("R")
    for _ in range(2 * POLL):
        await b.tick()
        if b.r == STATUS:
            break
    assert b.polls == 1 and b.r == STATUS and b.ecc.addr_done_q.value
    assert b.reads == [ON_OFF, STATUS, COUNT, STATUS]
    await b.calibration(False)
    start = b.reset_counts()
    if lost:
        await b.pulse_ui_reset()
    assert b.r == (None if lost else STATUS)
    await b.advance(24)
    assert not b.cpu.i_rst_n.value
    assert bool(b.d.jtag_aresetn.value) == (not lost)
    assert bool(b.d.cpu_aresetn.value) == bool(b.init.o_done.value) == (not lost)
    reads, polls = len(b.reads), b.polls
    await b.calibration(True)
    if not lost:
        # A late reply remains live indefinitely. Hold it beyond eight poll
        # periods after calibration returns to catch abandonment or replay.
        for _ in range(8 * POLL):
            assert b.d.ECC_AXI_arready.value and b.d.jtag_aresetn.value
            assert b.ecc.addr_done_q.value and not b.d.ECC_AXI_arvalid.value
            await b.tick()
        assert b.r == STATUS and len(b.reads) == reads and b.polls == polls
    b.stall.clear()
    for _ in range(8 * POLL):
        if b.responses != WORDS:
            assert (
                not b.cpu.i_rst_n.value and not b.d.jtag_aresetn.value and not b.reads
            )
        sample = await b.tick()
        assert bool(b.d.ECC_AXI_arready.value) == sample.fabric
    low = tuple(end - old for end, old in zip(b.reset_counts(), start))
    if lost:
        assert min(low) >= 16 and low[0] == low[3] == low[4], low
    else:
        assert not any(low), low
    assert b.cpu.i_rst_n.value and b.d.jtag_aresetn.value
    assert b.addresses == b.responses == WORDS and b.beats == 4
    assert b.polls > polls
    if lost:
        assert b.reads[:3] == [ON_OFF, STATUS, COUNT]
    else:
        assert b.reads[reads] == COUNT
    dut._log.info(
        "STATUS R lost=%s after %d clocks new AR=%d polls=%d->%d",
        lost,
        8 * POLL,
        len(b.reads) - reads,
        polls,
        b.polls,
    )


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_retained_poll(dut: Any) -> None:
    """A response retained through calibration loss lets the reader keep polling."""
    await _reader_recalibration(dut, False)


@cocotb.test(timeout_time=10, timeout_unit="us")
async def test_reader_recalibration(dut: Any) -> None:
    """Lose STATUS R to a controller reset and require a fresh sweep and poll."""
    await _reader_recalibration(dut, True)


DRAIN = 16  # CPU clocks, set where tests/Makefile binds the loader
COMMAND = 0x7_FFFC  # The BRAM window's last word
RELEASE = 0x444F4E45


class _Loader:
    """Offer writes at the generated bridge and score the BRAM programming port."""

    def __init__(self, dut: Any) -> None:
        """Connect to the loader bound to the subsystem stub."""
        self.b = X3Board(dut)
        self.p = self.b.cpu.programming
        self.bridge = self.p.jtag_to_axi_bridge
        self.controller = self.p.axi_to_bram_controller
        self.held = 0
        self.writes: list[tuple[int, int]] = []

    async def boot(self, early: bool = False) -> None:
        """Boot the board and run the CPU with no image load in progress.

        With ``early`` the controller strobes the BRAM before it accepts a write,
        as the generated core does.
        """
        for pin in (
            self.bridge.send_aw,
            self.bridge.send_w,
            self.bridge.stall_b,
            self.bridge.send_ar,
            self.bridge.stall_r,
            self.controller.stall_aw,
            self.controller.stall_w,
            self.controller.write_response,
        ):
            pin.value = 0
        self.controller.early_strobe.value = int(early)
        await self.b.boot()
        self.b.follow_loader = True
        assert int(self.p.DRAIN_CYCLES.value) == DRAIN
        await self.release()
        if not self.p.o_image_load_rst_n.value:
            # An earlier test in this simulation left the CPU held.
            await self.finish()
        assert self.p.o_image_load_rst_n.value and not self.p.i_core_rst.value

    async def release(self) -> None:
        """Wait for the board reset, then skip the idle part of the startup delay."""
        for _ in range(1024):
            if self.p.rst_n_div4.value:
                break
            await self.b.tick()
        assert self.p.rst_n_div4.value and not self.p.programming_reset_n.value
        self.p.programming_reset_counter.value = 0xFFFE
        await self.advance(4)
        assert self.p.programming_reset_n.value

    async def advance(self, count: int) -> None:
        """Run CPU/4 clocks and sample the BRAM port before each of their edges."""
        for _ in range(count):
            await self.b.align(0)
            self.held = self.held + 1 if self.p.i_core_rst.value else 0
            if int(self.p.o_mem_we.value):
                assert 4 * self.held > DRAIN, (
                    f"BRAM write {self.held} CPU/4 clocks into reset"
                )
                assert self.p.o_mem_en.value and int(self.p.o_mem_we.value) == 15
                self.writes.append(
                    (int(self.p.o_mem_addr.value), int(self.p.o_mem_wrdata.value))
                )
            await self.b.tick()
        await self.b.align(0)

    async def finish(self) -> None:
        """Send the release command and require the CPU to leave reset."""
        await self.offer("AD", COMMAND, RELEASE)
        await self.advance(2 * DRAIN)
        assert self.p.o_image_load_rst_n.value and not self.p.i_core_rst.value
        assert not self.p.gate_open.value

    async def offer(
        self, channels: str, address: int, data: int, strobes: int = 15
    ) -> None:
        """Offer the write address, the write data or both, for one clock."""
        self.bridge.address.value = address
        self.bridge.data.value = data
        self.bridge.strobes.value = strobes
        self.bridge.send_aw.value = int("A" in channels)
        self.bridge.send_w.value = int("D" in channels)
        await self.advance(1)
        self.bridge.send_aw.value = self.bridge.send_w.value = 0

    async def accepted(self) -> None:
        """Wait for the clock that accepts the offer. The next one may follow it."""
        for _ in range(4 * DRAIN):
            if self.bridge.m_axi_awready.value and self.bridge.m_axi_wready.value:
                return
            await self.advance(1)
        raise AssertionError("the write was not accepted")

    def assert_held(self) -> None:
        """Require the CPU in reset and the BRAM still handed over."""
        assert self.p.gate_open.value and self.p.i_core_rst.value
        assert not self.p.o_image_load_rst_n.value


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(first=("A", "D", "AD"), stall=("", "A", "D"))
async def test_loader_holds_cpu(dut: Any, first: str, stall: str) -> None:
    """Reset the CPU and wait for its stores before one BRAM write, in any AXI order."""
    load = _Loader(dut)
    await load.boot()
    responses = int(load.bridge.responses.value)
    load.controller.stall_aw.value = int(stall == "A")
    load.controller.stall_w.value = int(stall == "D")
    await load.offer(first, 0x1234, 0xCAFE0001)
    await load.advance(2 * DRAIN)
    assert load.p.i_core_rst.value and load.p.gate_open.value
    if first != "AD":
        assert not load.writes, "half a write reached the BRAM"
        await load.offer("D" if first == "A" else "A", 0x1234, 0xCAFE0001)
        await load.advance(8)
    assert bool(load.writes) == (not stall)
    load.controller.stall_aw.value = load.controller.stall_w.value = 0
    await load.advance(8)
    # The CPU is still held, so the next write needs no second wait.
    await load.offer("AD", 0x1238, 0xCAFE0002)
    await load.advance(8)
    assert load.writes == [(0x1234, 0xCAFE0001), (0x1238, 0xCAFE0002)]
    assert int(load.bridge.responses.value) == responses + 2
    assert load.p.i_core_rst.value


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(delay=range(10))
async def test_loader_release(dut: Any, delay: int) -> None:
    """A write offered around the release must find the CPU held or hold it afresh."""
    load = _Loader(dut)
    await load.boot()
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    assert load.writes == [(0x40, 1)]
    await load.offer("AD", COMMAND, RELEASE)
    await load.advance(delay)
    await load.offer("AD", 0x44, 2)
    await load.advance(3 * DRAIN)
    assert load.writes == [(0x40, 1), (0x44, 2)]
    # The last write was not the release command, so the CPU stays in reset.
    assert not load.p.o_image_load_rst_n.value and load.p.i_core_rst.value
    await load.finish()
    assert load.writes == [(0x40, 1), (0x44, 2)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(stall=("A", "D"))
async def test_release_waits_for_its_write(dut: Any, stall: str) -> None:
    """A release command that the BRAM controller stalls does not end the hold early."""
    load = _Loader(dut)
    await load.boot()
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    pin = load.controller.stall_aw if stall == "A" else load.controller.stall_w
    pin.value = 1
    await load.offer("AD", COMMAND, RELEASE)
    await load.advance(3 * DRAIN)
    assert not load.p.o_image_load_rst_n.value and load.p.gate_open.value
    pin.value = 0
    await load.advance(2 * DRAIN)
    assert load.p.o_image_load_rst_n.value and not load.p.i_core_rst.value
    assert load.writes == [(0x40, 1)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(early=(False, True))
async def test_release_waits_for_its_response(dut: Any, early: bool) -> None:
    """The release command holds the CPU until its response has been accepted."""
    load = _Loader(dut)
    await load.boot(early)
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    responses = int(load.bridge.responses.value)
    load.bridge.stall_b.value = 1
    await load.offer("AD", COMMAND, RELEASE)
    await load.advance(2)
    for _ in range(4 * DRAIN):
        assert load.bridge.m_axi_bvalid.value
        load.assert_held()
        await load.advance(1)
    assert int(load.bridge.responses.value) == responses
    load.bridge.stall_b.value = 0
    await load.advance(1)
    # The response is accepted. The gate closes first, then the CPU may start.
    assert int(load.bridge.responses.value) == responses + 1
    load.assert_held()
    await load.advance(1)
    assert not load.p.gate_open.value and not load.p.o_image_load_rst_n.value
    await load.advance(1)
    assert load.p.o_image_load_rst_n.value
    await load.advance(2 * DRAIN)
    assert not load.p.i_core_rst.value and load.writes == [(0x40, 1)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(held=(False, True))
async def test_jtag_read_preserves_image_hold(dut: Any, held: bool) -> None:
    """Complete an AXI read of the command address with either reset state."""
    load = _Loader(dut)
    await load.boot()
    if held:
        await load.offer("AD", 0x40, 1)
        await load.advance(2 * DRAIN)
        load.assert_held()
    writes = load.writes.copy()
    bridge = load.bridge
    completed = int(bridge.read_responses.value)
    bridge.address.value = COMMAND
    bridge.stall_r.value = 1
    bridge.send_ar.value = 1
    await load.advance(1)
    bridge.send_ar.value = 0
    for _ in range(4):
        await load.advance(1)
        assert bool(load.p.o_image_load_rst_n.value) == (not held), (
            "JTAG read changed image load reset"
        )
    assert bridge.m_axi_rvalid.value and not bridge.m_axi_arvalid.value
    assert int(bridge.m_axi_rdata.value) == int(bridge.m_axi_rresp.value) == 0
    assert int(bridge.read_responses.value) == completed
    bridge.stall_r.value = 0
    await load.advance(2 * DRAIN)
    assert int(bridge.read_responses.value) == completed + 1
    assert bool(load.p.o_image_load_rst_n.value) == (not held)
    assert load.writes == writes
    if held:
        await load.finish()


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(early=(False, True), response=(1, 2, 3))
async def test_failed_release_keeps_hold(dut: Any, early: bool, response: int) -> None:
    """An EXOKAY, SLVERR, or DECERR response to a valid key must leave the CPU held."""
    load = _Loader(dut)
    await load.boot(early)
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    responses = int(load.bridge.responses.value)
    load.bridge.stall_b.value = 1
    load.controller.write_response.value = response
    await load.offer("AD", COMMAND, RELEASE)
    await load.advance(8)
    assert load.bridge.m_axi_bvalid.value
    assert int(load.bridge.m_axi_bresp.value) == response
    load.bridge.stall_b.value = 0
    await load.advance(2 * DRAIN)
    assert int(load.bridge.responses.value) == responses + 1
    assert not load.p.o_image_load_rst_n.value, "failed key released the CPU"
    load.assert_held()
    load.controller.write_response.value = 0
    await load.finish()
    assert load.writes == [(0x40, 1)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(early=(False, True), gap=(0, 1))
async def test_write_without_strobes_cancels_release(
    dut: Any, early: bool, gap: int
) -> None:
    """A write without byte enables right behind the release command keeps the hold.

    It is offered ``gap`` clocks after the first clock that AXI allows, while the
    gate is still open. The CPU then needs a new release command.
    """
    load = _Loader(dut)
    await load.boot(early)
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    for address, data in ((COMMAND, RELEASE), (0x44, 2)):
        responses = int(load.bridge.responses.value)
        await load.offer("AD", COMMAND, RELEASE)
        await load.accepted()
        await load.advance(gap)
        await load.offer("AD", address, data, strobes=0)
        released = False
        authorized = False
        for _ in range(3 * DRAIN):
            load.assert_held()
            released |= bool(load.p.release_q.value)
            authorized |= bool(load.p.release_auth_q.value)
            await load.advance(1)
        assert released == (early and gap == 1)
        assert not authorized, "release authorization rose despite cancelling write"
        assert not load.p.release_q.value
        assert int(load.bridge.responses.value) == responses + 2
    await load.finish()
    assert load.writes == [(0x40, 1)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(early=(False, True))
async def test_addresses_above_the_image(dut: Any, early: bool) -> None:
    """All 32 address bits count: no alias of the image or of the release command."""
    load = _Loader(dut)
    await load.boot(early)
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    responses = int(load.bridge.responses.value)
    for bit in range(18, 32):
        for address, data in ((0x44, bit), (COMMAND, RELEASE)):
            await load.offer("AD", address ^ 1 << bit, data)
            await load.advance(8)
            load.assert_held()
    assert int(load.bridge.responses.value) == responses + 2 * 14
    # The command address without bit 18 is the image's last word.
    assert load.writes == [(0x40, 1), (0x3_FFFC, RELEASE)]
    await load.finish()


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(clocks=range(1, 7))
async def test_release_cut_off(dut: Any, clocks: int) -> None:
    """A board reset during the release command leaves the CPU released or held."""
    load = _Loader(dut)
    b, p = load.b, load.p
    await load.boot()
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    await load.offer("AD", COMMAND, RELEASE)
    await load.advance(clocks)
    released = bool(p.o_image_load_rst_n.value)
    assert released == (clocks > 4)
    await b.supervisor(False)
    await Timer(4 * PERIOD_PS, unit="ps")
    await b.supervisor(True)
    await load.release()
    await load.advance(4 * DRAIN)
    assert bool(p.o_image_load_rst_n.value) == released
    assert bool(p.i_core_rst.value) != released
    if not released:
        await load.finish()
    assert load.writes == [(0x40, 1)]


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(stage=("A", "D", "strobe"), phase=(0, 1, 2, 3))
async def test_loader_clock_stop(dut: Any, stage: str, phase: int) -> None:
    """Board reset during a clock stop blocks unsampled strobes from reaching BRAM."""
    load = _Loader(dut)
    b, p, controller = load.b, load.p, load.controller
    await load.boot()
    # Open the gate with one complete write. Then stop with one half held
    # by the controller, or with its write strobe high.
    await load.offer("AD", 0x40, 1)
    await load.advance(2 * DRAIN)
    assert load.writes == [(0x40, 1)] and p.gate_open.value
    if stage == "strobe":
        await load.offer("AD", 0x80, 2)
        for _ in range(16):
            if p.o_mem_en.value:
                break
            await b.tick()
        assert p.o_mem_en.value and int(p.o_mem_we.value) == 15
    else:
        await load.offer(stage, 0x80, 2)
        await load.advance(3)
        await b.tick()
        assert (controller.aw_held if stage == "A" else controller.w_held).value
    await b.align(phase)
    edges = b.edges()[:2]
    await Timer(4 * PERIOD_PS, unit="ps")
    await b.supervisor(False)
    assert not p.programming_reset_n.value and not p.gate_open.value
    assert not p.o_mem_en.value and not int(p.o_mem_we.value)
    await Timer(4 * PERIOD_PS, unit="ps")
    await b.supervisor(True)
    assert b.edges()[:2] == edges
    assert bool(controller.strobe.value) == (stage == "strobe")
    for _ in range(64):
        assert not p.o_mem_en.value and not int(p.o_mem_we.value)
        await b.tick()
    # The interrupted half must not pair with a write of the next image.
    await load.release()
    assert load.writes == [(0x40, 1)]
    await load.offer("AD", 0xC0, 3)
    await load.advance(3 * DRAIN)
    assert load.writes == [(0x40, 1), (0xC0, 3)]


def _clear_reset_subset(load: _Loader, early_cleared: frozenset[str]) -> None:
    """Model skewed async reset arrival by clearing only the early-arriving subset."""
    p, bridge = load.p, load.bridge
    if "active" in early_cleared:
        p.aw_taken_q.value = 0
        p.w_taken_q.value = 0
        bridge.awvalid.value = 0
        bridge.wvalid.value = 0
    if "gate" in early_cleared:
        p.gate_open.value = 0
    if "release" in early_cleared:
        p.release_q.value = 0
    if "auth" in early_cleared:
        p.release_auth_q.value = 0


@cocotb.test(timeout_time=500, timeout_unit="us")
async def test_reset_during_write_after_key_keeps_hold(dut: Any) -> None:
    """A skewed reset during a write right after a key must keep the hold in every order.

    At E the release key's B completes and a full image write to 0x40 is offered
    for E+1. At E+1 the early controller strobes memory and at E+2 it accepts
    AW/W. Before E+3 an asynchronous reset arrives at the hold flop's inputs in
    every subset/order. The CPU must stay in reset through startup until a fresh
    release key is sent.
    """
    sources = ("active", "gate", "release", "auth")
    load = _Loader(dut)
    b, p = load.b, load.p
    await load.boot(early=True)

    # Sweep all 16 early-arrival subsets of (active, gate, release, auth) before
    # edge E+3. On the repaired RTL release_q and release_auth_q are already 0
    # by E+3, so 4 distinct active/gate combinations are exercised here (and on
    # unfixed RTL the active+gate-early subsets lose the hold); the formal proof
    # in tests/test_image_load_hold.py covers skewed reset arrival at E+1 and E+2.
    for mask in range(1 << len(sources)):
        early_cleared = frozenset(
            name for bit, name in enumerate(sources) if mask & (1 << bit)
        )
        load.writes.clear()
        await load.offer("AD", COMMAND, 0x484F4C44)
        await load.advance(2 * DRAIN)
        load.assert_held()
        responses = int(load.bridge.responses.value)

        # Send the release key and wait until its AW/W are accepted (one clock
        # before its B handshake at edge E).
        await load.offer("AD", COMMAND, RELEASE)
        await load.accepted()
        await load.advance(1)
        assert load.bridge.m_axi_bvalid.value and load.bridge.m_axi_bready.value

        # Edge E: accept key B and offer the next full image write for E+1.
        await load.offer("AD", 0x40, 0x11223344)
        # Edge E+1: early controller strobes memory; Edge E+2: accepts AW/W.
        await load.advance(2)
        assert load.writes == [(0x40, 0x11223344)]
        assert int(load.bridge.responses.value) == responses + 1
        assert p.gate_open.value and p.aw_taken_q.value and p.w_taken_q.value
        assert not p.o_image_load_rst_n.value

        # Skewed reset arrives before E+3: clear only the early-arriving inputs,
        # sample edge E+3, then apply full board reset and restart.
        _clear_reset_subset(load, early_cleared)
        await Timer(1, unit="ps")
        await load.advance(1)
        await b.supervisor(False)
        await Timer(4 * PERIOD_PS, unit="ps")
        await b.supervisor(True)
        await load.release()
        await load.advance(4 * DRAIN)
        assert not p.o_image_load_rst_n.value, (
            f"hold lost with early reset arrivals {sorted(early_cleared)}"
        )
        assert p.i_core_rst.value
        assert load.writes == [(0x40, 0x11223344)]
        await load.finish()


@cocotb.test(timeout_time=60, timeout_unit="us")
@cocotb.parametrize(channels=("A", "D"), beside_b=(True, False))
async def test_reset_during_half_write_after_key_keeps_hold(
    dut: Any, channels: str, beside_b: bool
) -> None:
    """A single write half offered beside or right after key B cancels release across reset."""
    load = _Loader(dut)
    b, p = load.b, load.p
    await load.boot(early=False)
    await load.offer("AD", COMMAND, 0x484F4C44)
    await load.advance(2 * DRAIN)
    load.assert_held()

    await load.offer("AD", COMMAND, RELEASE)
    await load.accepted()
    if beside_b:
        # Offer on the accept clock so VALID stays high through the key's B edge.
        await load.offer(channels, 0x40, 0x11223344)
        await load.advance(1)
        assert load.bridge.m_axi_bvalid.value and load.bridge.m_axi_bready.value
        assert bool(load.bridge.m_axi_awvalid.value) == ("A" in channels)
        assert bool(load.bridge.m_axi_wvalid.value) == ("D" in channels)
        await load.advance(2)
    else:
        # Advance to the key's B edge and offer on that edge so VALID arrives at B+1.
        await load.advance(2)
        assert load.bridge.m_axi_bvalid.value and load.bridge.m_axi_bready.value
        await load.offer(channels, 0x40, 0x11223344)
        await load.advance(1)
    assert bool(p.aw_taken_q.value) == ("A" in channels)
    assert bool(p.w_taken_q.value) == ("D" in channels)
    assert not p.o_image_load_rst_n.value

    # Clear active and gate early while leaving release and auth late.
    _clear_reset_subset(load, frozenset(("active", "gate")))
    await Timer(1, unit="ps")
    await load.advance(1)
    await b.supervisor(False)
    await Timer(4 * PERIOD_PS, unit="ps")
    await b.supervisor(True)
    await load.release()
    await load.advance(4 * DRAIN)
    assert not p.o_image_load_rst_n.value
    assert p.i_core_rst.value
    await load.finish()


@cocotb.test(timeout_time=30, timeout_unit="us")
async def restart_on_last_fabric_hold_edge(dut: Any) -> None:
    """Reassert UI reset between the last divided edge and fabric release."""
    b = X3Board(dut)
    await b.boot()
    quiet = Sample(False, False, False, True, False, ())
    # The controller retains calibration. Stop both CPU clocks for each
    # pulse, even when only one further main edge would release the bus.
    await b.pulse_ui_reset()
    for returning in (0, 1, 2, 3):
        before = b.edges()[1]
        for _ in range(64):
            assert await b.tick() == quiet
            if b.edges()[1] == before + 16:
                break
        assert b.edges()[1] == before + 16
        assert b.sample() == quiet
        for edge in range(returning):
            assert await b.tick() == quiet
            assert bool(b.d.cpu_aresetn.value) == (edge == 2)
        assert not b.accepted and not b.d.sys_reset.value
        if returning < 3:
            await b.pulse_ui_reset()
    assert b.sample() == Sample(True, False, False, True, False, ())
    await b.advance(128)
    assert b.addresses == b.responses == WORDS and b.beats == 4
    assert b.cpu.i_rst_n.value and b.d.jtag_aresetn.value
    assert b.reads[:3] == [ON_OFF, STATUS, COUNT]
