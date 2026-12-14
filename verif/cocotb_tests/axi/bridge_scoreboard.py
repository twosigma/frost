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

"""Independent AXI-to-line scoreboard for FROST's coherent bridge.

Predict segments from the master's transfers. Keep the bridge's ID ownership
separate from the ingress credit, which may outlive the final AXI read beat
or be released while that beat is still stalled.
"""

from collections import deque
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Burst:
    """One AXI address transfer and the byte ranges covered by its beats."""

    ident: int
    ranges: list[range]
    hint: int
    resp: int
    consumed: int = 0
    debt: int = 0
    failed: bool = False
    assembly: dict[int, int] = field(default_factory=dict)


@dataclass
class Segment:
    """A predicted nonempty write or one line serving one or more R beats."""

    burst: Burst
    line: int
    stores: dict[int, int] = field(default_factory=dict)
    lid: int | None = None
    data: int = 0
    answered: bool = False


class BridgeScoreboard:
    """Check offers and accepted transfers against pre-edge obligations."""

    def __init__(
        self, bus: int, ids: int, region: tuple[int, int], errors: set[int]
    ) -> None:
        """Use the configured number of line IDs per direction."""
        self.bus, self.ids = bus, ids
        self.region, self.errors = region, errors
        self.memory: dict[int, int] = {}
        self.reset()

    def reset(self) -> None:
        """Cancel traffic, retaining the history of ordered byte effects."""
        self.held: dict[str, tuple[int, ...]] = {}
        self.aw: deque[Burst] = deque()
        self.w: deque[tuple[int, int, int]] = deque()
        self.b: deque[Burst] = deque()
        self.r: deque[Segment] = deque()
        self.reads: deque[Segment] = deque()
        self.writes: deque[Segment] = deque()
        self.owned: dict[int, Segment] = {}

    def idle(self) -> bool:
        """Include unpaired traffic, held offers, responses and unissued segments."""
        return not (
            self.held
            or self.aw
            or self.w
            or self.b
            or self.r
            or self.reads
            or self.writes
            or self.owned
        )

    def hold(self, name: str, valid: int, ready: int, packet: tuple[int, ...]) -> None:
        """Preserve the first stalled offer up to and including its acceptance."""
        if name in self.held:
            assert valid, f"{name} withdrawn before READY"
            assert packet == self.held[name], f"{name} changed before READY"
        if valid and not ready:
            self.held[name] = packet
        else:
            self.held.pop(name, None)

    def _address(self, dut: Any, channel: str) -> Burst:
        # Compute exclusive byte limits directly, independently of the
        # stimulus generator and the slave's byte-lane helpers.
        ident, addr, length, size, kind, cache = (
            int(getattr(dut, f"i_axi_{channel}{name}").value)
            for name in ("id", "addr", "len", "size", "burst", "cache")
        )
        count, step = length + 1, 1 << size
        span = count * step
        valid = step <= self.bus and kind != 3
        if kind == 0:
            valid &= count <= 16
        elif kind == 1:
            valid &= (addr // step * step) % 4096 + span <= 4096
        elif kind == 2:
            valid &= count in (2, 4, 8, 16) and addr % step == 0
        base, size_bytes = self.region
        resp = 0 if base <= addr < base + size_bytes else 3
        ranges = []
        start = addr
        for _ in range(count):
            end = (start // step + 1) * step
            ranges.append(range(start, end))
            if kind == 1:
                start = end
            elif kind == 2:
                start = addr // span * span + end % span
        return Burst(
            ident,
            ranges,
            int(not cache & (8 if channel == "aw" else 4)),
            resp if valid else 2,
        )

    def _segment_end(self, burst: Burst, index: int) -> bool:
        # A line-wide bus issues every beat separately, even for FIXED.
        return (
            self.bus == 32
            or index + 1 == len(burst.ranges)
            or burst.ranges[index].start // 32 != burst.ranges[index + 1].start // 32
        )

    def _accept_write_data(self) -> None:
        while self.aw and self.w:
            burst = self.aw[0]
            data, strb, last = self.w.popleft()
            index = burst.consumed
            assert last == (index + 1 == len(burst.ranges)), "bad master WLAST"
            if not burst.resp:
                for addr in burst.ranges[index]:
                    lane = addr % self.bus
                    if (strb >> lane) & 1:
                        burst.assembly[addr] = (data >> (8 * lane)) & 255
                if self._segment_end(burst, index) and burst.assembly:
                    line = burst.ranges[index].start & ~31
                    self.writes.append(Segment(burst, line, burst.assembly))
                    burst.assembly = {}
                    burst.debt += 1
            burst.consumed += 1
            if last:
                self.aw.popleft()

    def _accept_read(self, burst: Burst) -> None:
        if burst.resp:
            # One local error segment covers this entire burst, without a line ID.
            self.r.append(Segment(burst, -1, answered=True))
            return
        for i, lanes in enumerate(burst.ranges):
            if not i or self._segment_end(burst, i - 1):
                seg = Segment(burst, lanes.start & ~31)
                self.r.append(seg)
                self.reads.append(seg)

    def _line(self, dut: Any) -> tuple[int, Segment] | None:
        valid = int(dut.o_line_req_valid.value)
        ready = int(dut.i_line_req_ready.value)
        write = int(dut.o_line_req_write.value)
        addr = int(dut.o_line_req_addr.value)
        lid = int(dut.o_line_req_id.value)
        hint = int(dut.o_line_req_non_alloc.value)
        # On reads the bus carries the independent write register's contents.
        mask = int(dut.o_line_req_wstrb.value) if write else 0
        data = int(dut.o_line_req_wdata.value) if write else 0
        self.hold("line", valid, ready, (write, addr, lid, hint, mask, data))
        if not valid:
            return None
        assert (lid // self.ids) == 1 - write, f"wrong direction for line ID {lid}"
        assert lid not in self.owned, f"line ID {lid} reused before retirement"
        queue = self.writes if write else self.reads
        assert queue, f"unexpected line request write={write} addr={addr:#x}"
        seg = queue[0]
        assert (addr, hint) == (seg.line, seg.burst.hint), (
            f"line address/hint {addr:#x}/{hint}, want {seg.line:#x}/{seg.burst.hint}"
        )
        if write:
            want = sum(1 << (a - addr) for a in seg.stores)
            assert mask == want, f"line {addr:#x} strobes {mask:#x}, want {want:#x}"
            for a, byte in seg.stores.items():
                assert (data >> (8 * (a - addr))) & 255 == byte, f"wrong byte at {a:#x}"
        return (lid, queue.popleft()) if ready else None

    def _response(self, dut: Any) -> None:
        lid = int(dut.i_line_resp_id.value)
        assert lid in self.owned, f"unexpected line response ID {lid}"
        seg = self.owned[lid]
        assert not seg.answered, f"duplicate line response ID {lid}"
        seg.answered = True
        error = seg.line in self.errors
        assert int(dut.i_line_resp_error.value) == error
        if seg.stores:
            seg.burst.debt -= 1
            if error:
                seg.burst.failed = True
            del self.owned[lid]
        elif not error:
            assert int(dut.i_line_resp_rdata.value) == seg.data, f"bad read ID {lid}"

    def _check_axi(self, dut: Any) -> None:
        if int(dut.o_axi_bvalid.value):
            assert self.b, "B before AW"
            burst = self.b[0]
            assert burst.consumed == len(burst.ranges), "B before final W"
            assert not burst.debt, f"B with {burst.debt} unanswered segments"
            assert int(dut.o_axi_bid.value) == burst.ident
            assert int(dut.o_axi_bresp.value) == (2 if burst.failed else burst.resp)
            if int(dut.i_axi_bready.value):
                self.b.popleft()
        if int(dut.o_axi_rvalid.value):
            assert self.r, "R before AR"
            seg = self.r[0]
            assert seg.answered, "R before line response"
            burst = seg.burst
            index = burst.consumed
            last = index + 1 == len(burst.ranges)
            assert int(dut.o_axi_rid.value) == burst.ident
            assert int(dut.o_axi_rlast.value) == last
            code = burst.resp or (2 if seg.line in self.errors else 0)
            assert int(dut.o_axi_rresp.value) == code
            data = int(dut.o_axi_rdata.value)
            if burst.resp:
                assert not data, "local error carried data"
            elif not code:
                for addr in burst.ranges[index]:
                    got = (data >> (8 * (addr % self.bus))) & 255
                    assert got == (seg.data >> (8 * (addr % 32))) & 255, (
                        f"R byte {addr:#x}"
                    )
            if int(dut.i_axi_rready.value):
                burst.consumed += 1
                if seg.lid is None:
                    if last:
                        self.r.popleft()
                elif self._segment_end(burst, index):
                    self.r.popleft()
                    del self.owned[seg.lid]

    def sample(self, dut: Any) -> None:
        """Check all offers before returning IDs or adding this edge's transfers."""
        accepted = self._line(dut)
        self._check_axi(dut)
        if int(dut.i_line_resp_valid.value):
            self._response(dut)
        if accepted is not None:
            lid, seg = accepted
            self.owned[lid] = seg
            seg.lid = lid
            if seg.stores:
                self.memory.update(seg.stores)
            else:
                seg.data = int.from_bytes(
                    bytes(self.memory.get(seg.line + n, 0) for n in range(32)), "little"
                )
        if int(dut.i_axi_awvalid.value) and int(dut.o_axi_awready.value):
            burst = self._address(dut, "aw")
            self.aw.append(burst)
            self.b.append(burst)
        if int(dut.i_axi_wvalid.value) and int(dut.o_axi_wready.value):
            self.w.append(
                (
                    int(dut.i_axi_wdata.value),
                    int(dut.i_axi_wstrb.value),
                    int(dut.i_axi_wlast.value),
                )
            )
        self._accept_write_data()
        if int(dut.i_axi_arvalid.value) and int(dut.o_axi_arready.value):
            self._accept_read(self._address(dut, "ar"))
