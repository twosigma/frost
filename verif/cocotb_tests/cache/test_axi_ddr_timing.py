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

"""Replay independent, absolute-edge DDR schedules through the runtime endpoint."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
import hashlib
import os
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.cache.test_axi_behavioral_memory import (
    FULL_STRB,
    IMAGE,
    LINE_BYTES,
    _aw,
    _b,
    _check_read,
    _start,
    _w,
)

# Fixed vectors, independent of the runner's PRNG and its argument parser.
# (base, jitter, reorder), then phases for R, B, AR, AW, W.
VECTORS = {
    "ordered": ((32, 3, 0), (18192, 42935, 10935, 43472, 28996)),
    "reorder": ((41, 31, 1), (30540, 44607, 8135, 27430, 49253)),
}
PINS = {
    "zero": (0, 0, 0),
    "one": (1, 0, 0),
    "two": (2, 0, 0),
    "eighty": (80, 0, 0),
    "wrap": (1, 1023, 1),
    "maximum": (65521, 7, 1),
}
CHANNELS = ("ar", "aw", "w")
SLOTS = 4
# Each stream can schedule 16 transactions. FROST reserves IDs across R and B.
WRITE_ID_BASE = 16


def _pattern(index: int) -> int:
    return int.from_bytes(bytes([0xA0 + index]) * LINE_BYTES, "little")


@dataclass
class _Response:
    index: int
    issue: int
    due: int
    offer: int | None = None
    transfer: int | None = None


@dataclass
class _Channel:
    # The issue ordinal never wraps. Held offers remain in live until transfer.
    live: list[_Response] = field(default_factory=list)
    held: _Response | None = None
    retired: list[_Response] = field(default_factory=list)

    def present(self, edge: int, ready: bool, reorder: int) -> int | None:
        if self.held is None:
            candidates = self.live if reorder else self.live[:1]
            self.held = next((x for x in candidates if x.due <= edge), None)
            if self.held is not None:
                self.held.offer = edge
        response = self.held
        if response is None:
            return None
        if ready:
            response.transfer = edge
            self.retired.append(response)
            self.live.remove(response)
            self.held = None
        return response.index


@dataclass
class _Schedule:
    case: str
    accepted: dict[str, list[int]] = field(
        default_factory=lambda: {k: [] for k in CHANNELS}
    )
    held: set[str] = field(default_factory=set)
    reads: _Channel = field(default_factory=_Channel)
    writes: _Channel = field(default_factory=_Channel)

    def frames(
        self,
    ) -> Iterator[
        tuple[int, list[int | None], list[bool], bool, int | None, int | None]
    ]:
        """Compute offers from issue times and absolute deadlines, without DUT inputs."""
        if self.case in VECTORS:
            timing, phases = VECTORS[self.case]
            # Isolated pairs, then a full queue. Collisions and stalls are
            # consequences of the pinned vector, never selected from DUT state.
            starts = [90 * i for i in range(8)] + list(range(720, 728))
        else:
            timing = PINS[self.case]
            phases = (65535, 65535, 1, 2, 3)
            starts = list(range(12))
        if self.case == "wrap":
            starts = [0, 10, 11, 12, 20, 22, 24, 800, 801]
        elif self.case == "maximum":
            starts = [0]
        base, jitter, reorder = timing
        state = list(phases)
        waits = [0, 0, 0]
        aw: deque[int] = deque()
        w: deque[int] = deque()
        total = len(starts)
        drained = 0
        for edge in range(70000):
            capacity = (len(self.reads.live), len(aw), len(w))
            write_room = len(self.writes.live) < SLOTS
            requests: list[int | None] = []
            ready = []
            for j, name in enumerate(CHANNELS):
                i = len(self.accepted[name])
                # Also split AW and W explicitly in the no-stall cases.
                skew = int(
                    self.case in ("zero", "one", "two", "eighty")
                    and ((name == "w" and i == 6) or (name == "aw" and i == 9))
                )
                valid = i < total and edge >= starts[i] + skew
                requests.append(i if valid else None)
                stall = self.case in VECTORS and waits[j] < 3 and state[j + 2] % 4 == 0
                waits[j] = waits[j] + 1 if stall else 0
                ready.append(not stall and capacity[j] < SLOTS)
                if valid:
                    if ready[j]:
                        self.accepted[name].append(edge)
                    else:
                        self.held.add(name)
            take = not (
                (self.case == "wrap" and 750 <= edge < 1850)
                or (self.case == "one" and 3 <= edge < 1100)
                or (
                    self.case in ("zero", "two", "eighty")
                    and max(1, base) + 2 <= edge < max(1, base) + 9
                )
            )
            rid = self.reads.present(edge, take, reorder)
            bid = self.writes.present(edge, take, reorder)
            yield edge, requests, ready, take, rid, bid

            if requests[1] is not None and ready[1]:
                aw.append(requests[1])
            if requests[2] is not None and ready[2]:
                w.append(requests[2])
            write = None
            if aw and w and write_room:
                write = aw.popleft()
                assert w.popleft() == write
            read = requests[0] if ready[0] else None
            for channel, index, sample in (
                (self.reads, read, state[0]),
                (self.writes, write, state[1]),
            ):
                if index is not None:
                    delay = base + sample % (jitter + 1) + reorder * (sample // 8192)
                    channel.live.append(_Response(index, edge, edge + max(1, delay)))
            state = [((x * 2) & 65535) | ((x & 0xB400).bit_count() % 2) for x in state]
            if len(self.reads.retired) == len(self.writes.retired) == total:
                drained += 1
                if drained == 5:
                    return
        raise AssertionError("reference schedule failed to drain")

    def coverage(self) -> None:
        """Assert that the fixed schedules actually exercised the intended races."""
        r, b = self.reads.retired, self.writes.retired
        if self.case == "wrap":
            for stream in (r, b):
                assert [x.index for x in stream] == [1, 2, 3, 4, 5, 6, 0, 7, 8]
                assert [x.transfer for x in stream[-4:]] == [1850, 1851, 1852, 1853]
        elif self.case in VECTORS:
            aw, w = self.accepted["aw"], self.accepted["w"]
            assert {x < y for x, y in zip(aw, w)} == {True, False}
            assert any(x > y for x, y in zip(aw, w)) and any(
                x == y for x, y in zip(aw, w)
            )
            assert self.held == set(CHANNELS)
            for stream in (r, b):
                assert ([x.index for x in stream] == list(range(len(stream)))) == (
                    self.case == "ordered"
                )
            pairs = [(x, y) for x in r for y in b if x.issue == y.issue]
            assert any(int(x.transfer or 0) < int(y.transfer or 0) for x, y in pairs)
            assert any(int(x.transfer or 0) > int(y.transfer or 0) for x, y in pairs)
        else:
            for stream in (r, b):
                assert stream[0].transfer == max(
                    1, sum(PINS[self.case][:2]) + 7 * PINS[self.case][2]
                )
                if self.case != "maximum":
                    assert stream[1].transfer == stream[0].transfer + 1
                    assert any(
                        x.transfer != x.offer and y.transfer == (x.transfer or 0) + 1
                        for x, y in zip(stream, stream[1:])
                    )
            assert r[0].transfer == b[0].transfer


def _response_id(
    channel: str, edge: int, expected: int | None, actual: int | None
) -> None:
    assert actual == expected, (
        f"{channel} edge {edge}: expected ID {expected}, got {actual}"
    )


@cocotb.test()
async def runtime_schedule(dut: Any) -> None:
    """Check READY, first offer, held payload, transfer and quiet tail on every edge."""
    case = os.environ["FROST_DDR_CASE"]
    await _start(dut)
    plan = _Schedule(case)
    trace = hashlib.sha256()
    for edge, requests, ready, take, rid, bid in plan.frames():
        ar, aw, w = requests
        dut.i_axi_arvalid.value = int(ar is not None)
        dut.i_axi_arid.value = ar or 0
        dut.i_axi_araddr.value = ((ar or 0) % 2) * LINE_BYTES
        dut.i_axi_awvalid.value = int(aw is not None)
        dut.i_axi_awid.value = WRITE_ID_BASE + (aw or 0)
        dut.i_axi_awaddr.value = (16 + (aw or 0)) * LINE_BYTES
        dut.i_axi_wvalid.value = int(w is not None)
        dut.i_axi_wdata.value = _pattern(w or 0)
        dut.i_axi_wstrb.value = FULL_STRB
        dut.i_axi_rready.value = int(take)
        dut.i_axi_bready.value = int(take)
        await ReadOnly()
        if edge == 0:
            expected = VECTORS[case][0] if case in VECTORS else PINS[case]
            assert (
                tuple(
                    int(getattr(dut, key).value)
                    for key in ("latency", "latency_jitter", "reorder")
                )
                == expected
            )
            assert int(dut.stress.value) == 1
            assert int(dut.max_stall.value) == (3 if case in VECTORS else 0)
            if case in VECTORS:
                assert (
                    tuple(
                        int(getattr(dut, key + "_seed").value)
                        for key in ("rd", "wr", *CHANNELS)
                    )
                    == VECTORS[case][1]
                )
        for j, name in enumerate(CHANNELS):
            observed = int(getattr(dut, f"o_axi_{name}ready").value)
            assert observed == ready[j], (
                f"{name} edge {edge}: READY {observed}, expected {ready[j]}"
            )
            if observed and requests[j] is not None:
                trace.update(f"{edge}:{name}:{requests[j]}\n".encode())
        for ch, index in (("r", rid), ("b", bid)):
            valid = int(getattr(dut, f"o_axi_{ch}valid").value)
            actual = int(getattr(dut, f"o_axi_{ch}id").value) if valid else None
            expected_id = (
                None if index is None else index + (WRITE_ID_BASE if ch == "b" else 0)
            )
            _response_id(ch, edge, expected_id, actual)
            if actual is not None:
                assert int(getattr(dut, f"o_axi_{ch}resp").value) == 0
                trace.update(f"{edge}:{ch}:{actual}:{take}\n".encode())
        if rid is not None:
            assert int(dut.o_axi_rlast.value) == 1
            assert int(dut.o_axi_rdata.value) == (
                IMAGE
                if rid % 2 == 0
                else int.from_bytes(b"\x39" * LINE_BYTES, "little")
            )
        await FallingEdge(dut.i_clk)
    dut._log.info(
        "DDR issue edges %s, R %s, B %s, digest=%s",
        plan.accepted,
        plan.reads.retired,
        plan.writes.retired,
        trace.hexdigest(),
    )
    plan.coverage()
    # Re-read the strobed data through AXI, including immediately selected writes.
    dut.i_axi_rready.value = 0
    dut.i_axi_bready.value = 0
    for index in range(len(plan.writes.retired)):
        await _check_read(dut, (16 + index) * LINE_BYTES, _pattern(index))


@cocotb.test(skip=os.environ.get("FROST_DDR_CASE") != "reorder")
async def write_responses_match_pending_ids(dut: Any) -> None:
    """Drain an overtaking write response while holding its offer stable."""
    await _start(dut)
    writes = ((16 * LINE_BYTES, _pattern(0)), (17 * LINE_BYTES, _pattern(1)))
    for wid, (address, _) in enumerate(writes, start=1):
        await _aw(dut, wid, address)
    for _, data in writes:
        await _w(dut, data, FULL_STRB)

    # With this fixed vector, ID 2 becomes eligible eight edges ahead of ID 1.
    # Hold its offer until after ID 1 is eligible too.
    pending_ids = {1, 2}
    assert await _b(dut, pending_ids, stall_cycles=12) == 2
    assert await _b(dut, pending_ids) == 1
    for address, data in writes:
        await _check_read(dut, address, data)
    assert not int(dut.o_axi_bvalid.value), "Unexpected B after both writes retired"
