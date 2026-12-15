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

"""AXI channel conservation, full payloads, stalls, and reset cancellation."""

import random
from collections import deque
from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadWrite, RisingEdge, Timer, with_timeout

from cocotb_tests.axi.streams import Streams, Trace

FIELDS = {
    "aw": "id addr len size burst lock cache prot qos region user".split(),
    "w": "data strb last user".split(),
    "b": "id resp user".split(),
    "ar": "id addr len size burst lock cache prot qos region user".split(),
    "r": "id data resp last user".split(),
}
SIDES = ("src", "dst")


class Channel:
    """Expose the two directions of an AXI channel as producer and consumer pins."""

    def __init__(self, dut: Any, name: str) -> None:
        """Resolve the pins and the FIFO for this channel."""
        self.name = name
        self.tx, self.rx = SIDES if name in ("aw", "w", "ar") else SIDES[::-1]
        self.tx_clk = getattr(dut, f"i_{self.tx}_clk")
        self.rx_clk = getattr(dut, f"i_{self.rx}_clk")
        self.tx_valid = getattr(dut, f"i_{self.tx}_{name}valid")
        self.tx_ready = getattr(dut, f"o_{self.tx}_{name}ready")
        self.rx_valid = getattr(dut, f"o_{self.rx}_{name}valid")
        self.rx_ready = getattr(dut, f"i_{self.rx}_{name}ready")
        self.tx_fields = [getattr(dut, f"i_{self.tx}_{name}{f}") for f in FIELDS[name]]
        self.rx_fields = [getattr(dut, f"o_{self.rx}_{name}{f}") for f in FIELDS[name]]
        self.fifo = getattr(getattr(dut, "crossing", dut), f"{name}_fifo")

    def drive(self, data: tuple[int, ...]) -> None:
        """Drive all producer payload fields."""
        for signal, value in zip(self.tx_fields, data, strict=True):
            signal.value = value

    def sample(self) -> tuple[int, ...]:
        """Read all consumer payload fields."""
        return tuple(int(signal.value) for signal in self.rx_fields)

    def payload(self, rng: random.Random) -> tuple[int, ...]:
        """Fill every channel field at its actual pin width."""
        return tuple(rng.getrandbits(len(signal)) for signal in self.tx_fields)


async def _reset(dut: Any) -> None:
    dut.i_src_rst.value = 1
    dut.i_dst_rst.value = 1
    for channel in FIELDS:
        src, dst = ("src", "dst") if channel in ("aw", "w", "ar") else ("dst", "src")
        getattr(dut, f"i_{src}_{channel}valid").value = 0
        getattr(dut, f"i_{dst}_{channel}ready").value = 0
    await Timer(250, unit="ns")
    await FallingEdge(dut.i_src_clk)
    dut.i_src_rst.value = 0
    await FallingEdge(dut.i_dst_clk)
    dut.i_dst_rst.value = 0


async def _channel_test(dut: Any, name: str, count: int, seed: int) -> None:
    streams = Streams(f"cdc/{name}/{count}/{seed}", seed)
    rng = streams.rng("data")
    stalls = streams.rng("sink")
    trace = Trace(f"cdc/{name}")
    channel = Channel(dut, name)
    expected: deque[tuple[int, ...]] = deque()

    async def send() -> None:
        for _ in range(count):
            data = channel.payload(rng)
            trace.request(data)
            await FallingEdge(channel.tx_clk)
            channel.tx_valid.value = 1
            channel.drive(data)
            while True:
                await RisingEdge(channel.tx_clk)
                if int(channel.tx_ready.value):
                    expected.append(data)
                    break
            await FallingEdge(channel.tx_clk)
            channel.tx_valid.value = 0

    async def receive() -> None:
        held = None
        received = 0
        cycles = 0
        while received < count:
            await FallingEdge(channel.rx_clk)
            # Long stalls fill the RAM and its output skid.
            ready = cycles % 97 >= 31 and stalls.randrange(3) != 0
            cycles += 1
            channel.rx_ready.value = ready
            await RisingEdge(channel.rx_clk)
            valid = int(channel.rx_valid.value)
            data = channel.sample()
            if held is not None:
                assert valid and data == held
            held = data if valid and not ready else None
            if valid and ready:
                assert expected and expected.popleft() == data, name
                trace.transfer(cycles, name, data)
                received += 1

    sender = cocotb.start_soon(send())
    await with_timeout(receive(), 200, "us")
    await sender
    assert not expected
    trace.report()


@cocotb.test()
async def independent_channels(dut: Any) -> None:
    """All five channels preserve their payloads at three clock ratios."""
    for index, (src_period, dst_period) in enumerate(((10, 10), (6, 17), (17, 6))):
        dut.i_src_clk.value = 0
        dut.i_dst_clk.value = 0
        a = Clock(dut.i_src_clk, src_period, unit="ns").start()
        await Timer(3, unit="ns")
        b = Clock(dut.i_dst_clk, dst_period, unit="ns").start()
        await _reset(dut)
        tasks = [
            cocotb.start_soon(_channel_test(dut, ch, 300, index * 17 + number))
            for number, ch in enumerate(FIELDS)
        ]
        for task in tasks:
            await task
        # Reset cancels queued words before traffic in the next epoch.
        for channel in FIELDS:
            src, dst = (
                ("src", "dst") if channel in ("aw", "w", "ar") else ("dst", "src")
            )
            getattr(dut, f"i_{dst}_{channel}ready").value = 0
            getattr(dut, f"i_{src}_{channel}valid").value = 1
        await Timer(200, unit="ns")
        await _reset(dut)
        tasks = [
            cocotb.start_soon(_channel_test(dut, ch, 50, index * 31 + number))
            for number, ch in enumerate(FIELDS)
        ]
        for task in tasks:
            await task
        a.cancel()
        b.cancel()


@cocotb.test()
async def empty_read_latency(dut: Any) -> None:
    """Line and narrow reads expose request and response transport delays."""
    from cocotb.utils import get_sim_time

    for cpu_period in (3000, 1300, 7000):
        soc_period = 3000
        dut.i_src_clk.value = 0
        dut.i_dst_clk.value = 0
        soc_clock = Clock(dut.i_dst_clk, soc_period, unit="ps").start()
        await Timer(700, unit="ps")
        cpu_clock = Clock(dut.i_src_clk, cpu_period, unit="ps").start()
        for kind, address, size in (
            ("line", 0x80000000, (len(dut.i_src_wdata) // 8).bit_length() - 1),
            ("uncached", 0x40000000, 3),
        ):
            await _reset(dut)
            dut.i_dst_arready.value = 1
            dut.i_src_rready.value = 1
            await FallingEdge(dut.i_src_clk)
            dut.i_src_araddr.value = address
            dut.i_src_arsize.value = size
            dut.i_src_arlen.value = 0
            dut.i_src_arvalid.value = 1
            await RisingEdge(dut.i_src_clk)
            assert int(dut.o_src_arready.value)
            request_start = get_sim_time(unit="ps")
            await FallingEdge(dut.i_src_clk)
            dut.i_src_arvalid.value = 0
            while True:
                await RisingEdge(dut.i_dst_clk)
                if int(dut.o_dst_arvalid.value):
                    break
            request_end = get_sim_time(unit="ps")
            assert int(dut.o_dst_araddr.value) == address
            await FallingEdge(dut.i_dst_clk)
            dut.i_dst_rdata.value = address
            dut.i_dst_rvalid.value = 1
            dut.i_dst_rlast.value = 1
            await RisingEdge(dut.i_dst_clk)
            assert int(dut.o_dst_rready.value)
            response_start = get_sim_time(unit="ps")
            await FallingEdge(dut.i_dst_clk)
            dut.i_dst_rvalid.value = 0
            while True:
                await RisingEdge(dut.i_src_clk)
                if int(dut.o_src_rvalid.value):
                    break
            response_end = get_sim_time(unit="ps")
            assert int(dut.o_src_rdata.value) == address
            outward = request_end - request_start
            inward = response_end - response_start
            assert 4 * soc_period <= outward <= 5 * soc_period
            assert 4 * cpu_period <= inward <= 5 * cpu_period
            dut._log.info(
                "CDC_LATENCY kind=%s cpu_ps=%s soc_ps=%s request_ps=%s response_ps=%s "
                "soc_cycles=%.6f cpu_cycles=%.6f",
                kind,
                cpu_period,
                soc_period,
                outward,
                inward,
                outward / soc_period,
                inward / cpu_period,
            )
        soc_clock.cancel()
        cpu_clock.cancel()


class _WrapStream:
    """Drive a gapless stream and check every offer through the drain."""

    PULSES = 8
    PULSE_PERIOD = 13

    def __init__(self, channel: Channel, rng: random.Random, stalled: bool) -> None:
        """Prepare enough beats for repeated wraps at depth four."""
        self.channel = channel
        self.data = [channel.payload(rng) for _ in range(96)]
        self.stalled = stalled
        self.drain = False
        self.sent = self.received = self.pulses = 0
        self.full_waits = 0
        self.back_to_back = False

    async def send(self) -> None:
        """Advance the producer only on an accepting clock edge."""
        channel = self.channel
        await FallingEdge(channel.tx_clk)
        channel.tx_valid.value = 1
        channel.drive(self.data[0])
        accepted_last = False
        while self.sent < len(self.data):
            await RisingEdge(channel.tx_clk)
            accepted = bool(int(channel.tx_ready.value))
            if accepted:
                self.back_to_back |= accepted_last
                self.sent += 1
                assert self.sent - self.received <= 6, (
                    f"{channel.name}: accepted a seventh outstanding beat"
                )
                # Replace the payload just after the accepting edge. Keep
                # VALID high throughout the stream, including at full.
                await ReadWrite()
                if self.sent < len(self.data):
                    channel.drive(self.data[self.sent])
                else:
                    channel.tx_valid.value = 0
            elif self.sent == 6 and self.received == 0:
                self.full_waits += 1
            accepted_last = accepted

    async def receive(self) -> None:
        """Check offers and keep sampling through the post-drain window."""
        channel = self.channel
        held = None
        drain_cycle = 0
        while True:
            await FallingEdge(channel.rx_clk)
            pulsing = (
                self.stalled
                and self.drain
                and drain_cycle < (self.PULSES * self.PULSE_PERIOD)
            )
            if pulsing:
                drain_cycle += 1
                ready = drain_cycle % self.PULSE_PERIOD == 0
            else:
                ready = not self.stalled or self.drain
            channel.rx_ready.value = ready
            await RisingEdge(channel.rx_clk)
            valid = bool(int(channel.rx_valid.value))
            data = channel.sample() if valid else None
            if held is not None:
                assert data == held, f"{channel.name}: output changed while stalled"
            held = data if not ready else None
            if pulsing and ready:
                assert valid, (
                    f"{channel.name}: no beat at READY pulse {self.pulses + 1}"
                )
                self.pulses += 1
            if valid:
                assert self.received < self.sent, (
                    f"{channel.name}: extra VALID after {self.received} deliveries"
                )
                assert data == self.data[self.received], (
                    f"{channel.name}: payload mismatch on beat {self.received}: {data}"
                )
                self.received += int(ready)


@cocotb.test()
async def axi_cdc_full_wrap_each_channel(dut: Any) -> None:
    """Fill each FIFO and its skid, then drain gapless traffic through wraps."""
    assert int(dut.DEPTH.value) == 4
    channels = {name: Channel(dut, name) for name in FIELDS}
    rng = random.Random(2800)
    for src_period, dst_period in ((6, 17), (17, 6), (10, 10)):
        src_clock = Clock(dut.i_src_clk, src_period, unit="ns").start()
        await Timer(3, unit="ns")
        dst_clock = Clock(dut.i_dst_clk, dst_period, unit="ns").start()
        period = max(src_period, dst_period)
        for stalled in (*FIELDS, "all"):
            await _reset(dut)
            streams = [
                _WrapStream(channel, rng, stalled in (name, "all"))
                for name, channel in channels.items()
            ]
            senders = [cocotb.start_soon(stream.send()) for stream in streams]
            receivers = [cocotb.start_soon(stream.receive()) for stream in streams]
            await Timer(24 * period, unit="ns")
            before = [stream.received for stream in streams]
            await Timer(8 * period, unit="ns")
            for stream, count_before in zip(streams, before, strict=True):
                name = stream.channel.name
                assert stream.back_to_back, (
                    f"cover: {name} missed adjacent input pushes"
                )
                if stream.stalled:
                    assert stream.sent == 6 and stream.received == count_before == 0, (
                        f"cover: {name} did not fill to six outstanding beats"
                    )
                    assert stream.full_waits >= 8 and not int(
                        stream.channel.tx_ready.value
                    ), f"cover: {name} did not hold off the offered seventh beat"
                    assert int(stream.channel.tx_valid.value)
                    assert int(stream.channel.rx_valid.value)
                else:
                    assert stream.received > count_before, (
                        f"{name} did not progress while {stalled} was full"
                    )

            for stream in streams:
                stream.drain = True
            for sender in senders:
                await with_timeout(sender, 20, "us")
            for _ in range(32):
                if all(stream.received == len(stream.data) for stream in streams):
                    break
                await Timer(period, unit="ns")
            else:
                raise AssertionError(
                    f"did not drain all channels after stalling {stalled}"
                )
            # Each receiver keeps checking every edge with READY high.
            await Timer(16 * period, unit="ns")
            assert all(
                stream.pulses == stream.PULSES for stream in streams if stream.stalled
            ), "cover: missing one-cycle READY pulses"
            dut._log.info(
                "CDC_FULL width=%d clocks=%d/%d ns stall=%s outstanding=6 "
                "seventh=held pulses=%d delivered=%d/channel",
                len(dut.i_src_wdata),
                src_period,
                dst_period,
                stalled,
                _WrapStream.PULSES,
                len(streams[0].data),
            )
            for receiver in receivers:
                receiver.cancel()
        src_clock.cancel()
        dst_clock.cancel()


# Stopping the directed clocks between steps lets the reset land at a
# particular FIFO edge in both directions, including the RAM-to-skid edge.
STAGES = {
    "ram_read": (1, 0, 0),
    "skid_arrival": (0, 1, 0),
    "stalled_head": (0, 0, 1),
}


async def step_clocks(dut: Any, sides: tuple[str, ...] = SIDES) -> None:
    """Advance just the selected clocks one cycle."""
    clocks = [getattr(dut, f"i_{side}_clk") for side in sides]
    for clock in clocks:
        clock.value = 1
    await Timer(2, unit="ns")
    for clock in clocks:
        clock.value = 0
    await Timer(2, unit="ns")


def quiet_inputs(channels: list[Channel], ready: int = 0) -> None:
    """Withdraw producer offers and set all consumer READY inputs."""
    for ch in channels:
        ch.tx_valid.value = 0
        ch.rx_ready.value = ready


def _fifo_stage(channel: Channel) -> tuple[int, int, int]:
    fifo = channel.fifo
    return (
        int(fifo.rd_issue.value),
        int(fifo.rd_issued_q.value),
        int(fifo.skid_valid_q.value),
    )


async def queue_old_beats(dut: Any, channels: list[Channel], stage: str) -> None:
    """Accept one beat per channel and reach the requested pre-reset stage."""
    rng = random.Random(91)
    old = [ch.payload(rng) for ch in channels]
    for ch, data in zip(channels, old, strict=True):
        ch.tx_valid.value = 1
        ch.drive(data)
        ch.rx_ready.value = 0
    await Timer(1, unit="ns")
    assert all(int(ch.tx_ready.value) for ch in channels), "cover: old input acceptance"
    await step_clocks(dut)
    quiet_inputs(channels)
    await Timer(1, unit="ns")
    for _ in range(8):
        if all(_fifo_stage(ch) == STAGES[stage] for ch in channels):
            break
        await step_clocks(dut)
    else:
        actual = {ch.name: _fifo_stage(ch) for ch in channels}
        raise AssertionError(
            f"cover: {stage} was not reached by every channel: {actual}"
        )
    if stage == "stalled_head":
        for ch, data in zip(channels, old, strict=True):
            assert int(ch.rx_valid.value) and not int(ch.rx_ready.value)
            assert ch.sample() == data
        await step_clocks(dut)
        assert all(_fifo_stage(ch) == STAGES[stage] for ch in channels), (
            "cover: no stalled head at the assertion edge"
        )


def assert_held_gates(channels: list[Channel], held: tuple[str, ...] = SIDES) -> None:
    """Check READY and VALID gates on the physical domains held in reset."""
    for ch in channels:
        if ch.tx in held:
            assert not int(ch.tx_ready.value), f"{ch.name}: READY while {ch.tx} is held"
        if ch.rx in held:
            assert not int(ch.rx_valid.value), f"{ch.name}: VALID while {ch.rx} is held"


def assert_empty(channels: list[Channel]) -> None:
    """Reject pending data on every channel, even without a handshake."""
    for ch in channels:
        assert not int(ch.rx_valid.value), f"{ch.name}: old or extra VALID after reset"


async def overlap_inputs(
    dut: Any, channels: list[Channel], clocked: tuple[str, ...] = SIDES
) -> None:
    """Drive VALID and READY high and check the gates across reset edges."""
    for ch in channels:
        ch.tx_valid.value = 1
        ch.rx_ready.value = 1
    await Timer(1, unit="ns")
    for _ in range(4):
        assert_held_gates(channels)
        await step_clocks(dut, clocked)
    assert_held_gates(channels)


async def queue_before_second_pulse(
    dut: Any, channels: list[Channel], side: str
) -> None:
    """Queue one beat from each producer that has already left reset."""
    rng = random.Random(638)
    producers = [ch for ch in channels if ch.tx == side]
    for ch in producers:
        ch.drive(ch.payload(rng))
        ch.tx_valid.value = 1
    await Timer(1, unit="ns")
    assert all(int(ch.tx_ready.value) for ch in producers), (
        "cover: producers on the released side did not enqueue before the second pulse"
    )
    await step_clocks(dut, (side,))
    quiet_inputs(channels, ready=1)
    await Timer(1, unit="ns")


async def check_fresh_beats(dut: Any, channels: list[Channel]) -> None:
    """Deliver exactly one fresh beat per channel and keep listening for extras."""
    for _ in range(8):
        assert_empty(channels)
        await step_clocks(dut)

    rng = random.Random(912)
    fresh = [ch.payload(rng) for ch in channels]
    for ch, data in zip(channels, fresh, strict=True):
        ch.tx_valid.value = 1
        ch.drive(data)
    await Timer(1, unit="ns")
    assert all(int(ch.tx_ready.value) for ch in channels), "fresh inputs were blocked"
    await step_clocks(dut)
    quiet_inputs(channels, ready=1)
    await Timer(1, unit="ns")

    seen: set[str] = set()
    for _ in range(16):
        for ch, data in zip(channels, fresh, strict=True):
            if int(ch.rx_valid.value):
                assert ch.name not in seen, f"{ch.name}: duplicate fresh beat"
                assert ch.sample() == data, f"{ch.name}: old or incorrect fresh beat"
                seen.add(ch.name)
        await step_clocks(dut)
    assert seen == set(FIELDS), f"missing fresh beats on {set(FIELDS) - seen}"


@cocotb.test()
async def axi_cdc_reset_each_side(dut: Any) -> None:
    """Flush all five FIFOs at each read stage with both reset orders."""
    channels = [Channel(dut, name) for name in FIELDS]
    resets = {"src": dut.i_src_rst, "dst": dut.i_dst_rst}
    dut.i_src_clk.value = 0
    dut.i_dst_clk.value = 0
    for stage, assert_first, release_first, repeat in product(
        STAGES, SIDES, SIDES, (False, True)
    ):
        quiet_inputs(channels)
        for reset in resets.values():
            reset.value = 1
        await Timer(1, unit="ns")
        await step_clocks(dut)
        for reset in resets.values():
            reset.value = 0
        await Timer(1, unit="ns")
        await queue_old_beats(dut, channels, stage)

        # Quiesce both owners while getting to overlap. Only the asserted
        # domain is gated during the stagger.
        resets[assert_first].value = 1
        await Timer(1, unit="ns")
        assert_held_gates(channels, (assert_first,))
        await step_clocks(dut)
        for reset in resets.values():
            reset.value = 1
        await overlap_inputs(dut, channels)
        quiet_inputs(channels, ready=1)
        peer = SIDES[1 - SIDES.index(release_first)]

        for pulse in range(1 + repeat):
            resets[release_first].value = 0
            await Timer(1, unit="ns")
            assert not int(resets[release_first].value) and int(resets[peer].value), (
                "cover: staggered release"
            )
            for _ in range(6):
                assert_empty(channels)
                assert_held_gates(channels, (peer,))
                await step_clocks(dut)
            if repeat and pulse == 0:
                await queue_before_second_pulse(dut, channels, release_first)
                resets[release_first].value = 1
                await overlap_inputs(dut, channels)
                quiet_inputs(channels, ready=1)

        resets[peer].value = 0
        await Timer(1, unit="ns")
        await check_fresh_beats(dut, channels)
        dut._log.info(
            "CDC_RESET stage=%s assert_first=%s release_first=%s second_pulse=%d "
            "fresh=1/channel",
            stage,
            assert_first,
            release_first,
            repeat,
        )
