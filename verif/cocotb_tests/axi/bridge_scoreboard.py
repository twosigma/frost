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

"""Predict both ordered line streams and AXI results from incoming handshakes."""

from collections import deque
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.axi.axi_models import (
    DECERR,
    LINE_BYTES,
    OKAY,
    SLVERR,
    beat_addresses,
    burst_is_legal,
)


@dataclass
class _Burst:
    ident: int
    addresses: list[int]
    size: int
    non_alloc: int
    code: int
    cursor: int = 0
    unanswered: int = 0
    write_error: bool = False
    merged: dict[int, int] = field(default_factory=dict)
    # A read beat becomes eligible only after its segment's response.
    results: dict[int, tuple[int, dict[int, int]]] = field(default_factory=dict)

    def extent(self, index: int) -> range:
        start = self.addresses[index]
        return range(start, (start | ((1 << self.size) - 1)) + 1)


@dataclass
class _Segment:
    owner: _Burst
    address: int
    indices: range
    data: dict[int, int] = field(default_factory=dict)
    error: bool = False


class BridgeScoreboard:
    """Track AXI inputs, the line IDs bound at issue, and replies in both directions."""

    def __init__(
        self, dut: Any, bus: int, region: tuple[int, int], error_lines: set[int]
    ) -> None:
        """Start an independent byte image, seeded by the fixture before traffic."""
        self.dut = dut
        self.bus = bus
        self.region = region
        self.error_lines = error_lines
        self.image: dict[int, int] = {}
        self._reset()
        cocotb.start_soon(self._run())

    def _reset(self) -> None:
        self.aw: deque[_Burst] = deque()
        self.w: deque[tuple[int, int, int]] = deque()
        self.b: deque[_Burst] = deque()
        self.r: deque[_Burst] = deque()
        self.lines: dict[bool, deque[_Segment]] = {True: deque(), False: deque()}
        self.live: dict[int, _Segment] = {}
        self.held: tuple[int, ...] | None = None

    def busy(self) -> bool:
        """Include both halves of a split write and work yet to leave the bridge."""
        return bool(
            self.aw
            or self.w
            or self.b
            or self.r
            or any(self.lines.values())
            or self.live
            or self.held
        )

    def _address(self, ch: str) -> _Burst:
        addr, length, size, kind, ident, cache = (
            int(getattr(self.dut, f"i_axi_{ch}{name}").value)
            for name in ("addr", "len", "size", "burst", "id", "cache")
        )
        code = OKAY
        if not burst_is_legal(addr, length, size, kind, self.bus):
            code = SLVERR
        elif not self.region[0] <= addr < sum(self.region):
            code = DECERR
        return _Burst(
            ident,
            beat_addresses(addr, length, size, kind),
            size,
            int(not (cache & (8 if ch == "aw" else 4))),
            code,
        )

    def _ends_run(self, txn: _Burst, n: int) -> bool:
        return (
            self.bus == LINE_BYTES
            or n + 1 == len(txn.addresses)
            or txn.addresses[n] // LINE_BYTES != txn.addresses[n + 1] // LINE_BYTES
        )

    def _requests(self) -> None:
        d = self.dut
        if int(d.i_axi_arvalid.value) and int(d.o_axi_arready.value):
            txn = self._address("ar")
            self.r.append(txn)
            if txn.code == OKAY:
                start = 0
                for n, addr in enumerate(txn.addresses):
                    if self._ends_run(txn, n):
                        self.lines[False].append(
                            _Segment(txn, addr & -LINE_BYTES, range(start, n + 1))
                        )
                        start = n + 1
        if int(d.i_axi_awvalid.value) and int(d.o_axi_awready.value):
            txn = self._address("aw")
            self.aw.append(txn)
            self.b.append(txn)
        if int(d.i_axi_wvalid.value) and int(d.o_axi_wready.value):
            self.w.append(
                (
                    int(d.i_axi_wdata.value),
                    int(d.i_axi_wstrb.value),
                    int(d.i_axi_wlast.value),
                )
            )
        while self.aw and self.w:
            data, strb, last = self.w.popleft()
            txn = self.aw[0]
            n = txn.cursor
            txn.cursor += 1
            assert last == (txn.cursor == len(txn.addresses))
            if last:
                self.aw.popleft()
            if txn.code != OKAY:
                continue
            # Byte addresses, including repeats, determine last-writer wins.
            # Discard stray lanes only for the bridge's robustness contract.
            for a in txn.extent(n):
                lane = a % self.bus
                if strb & (1 << lane):
                    txn.merged[a] = (data >> (8 * lane)) & 255
            if self._ends_run(txn, n) and txn.merged:
                self.lines[True].append(
                    _Segment(txn, txn.addresses[n] & -LINE_BYTES, range(0), txn.merged)
                )
                txn.unanswered += 1
                txn.merged = {}

    def _line(self) -> None:
        d = self.dut
        if not int(d.o_line_req_valid.value):
            assert self.held is None, "line offer withdrawn"
            return
        write = bool(d.o_line_req_write.value)
        ident = int(d.o_line_req_id.value)
        address = int(d.o_line_req_addr.value)
        non_alloc = int(d.o_line_req_non_alloc.value)
        mask = int(d.o_line_req_wstrb.value) if write else 0
        data = int(d.o_line_req_wdata.value) if write else 0
        payload = (write, ident, address, non_alloc, mask, data)
        if self.held is not None:
            assert payload == self.held, "stalled line changed"
        assert self.lines[write], f"extra line write={write} at {address:#x}"
        seg = self.lines[write][0]
        assert (address, non_alloc) == (seg.address, seg.owner.non_alloc), (
            f"line write={write} got {address:#x}, expected {seg.address:#x}"
        )
        assert ident not in self.live, f"line ID {ident} reused"
        assert ident >> (len(d.o_line_req_id) - 1) == int(not write)
        if write:
            expected = sum(1 << (a - seg.address) for a in seg.data)
            assert mask == expected, (
                f"line {address:#x} mask {mask:#x} != {expected:#x}"
            )
            for a, byte in seg.data.items():
                assert (data >> (8 * (a - seg.address))) & 255 == byte, hex(a)
        if not int(d.i_line_req_ready.value):
            self.held = payload
            return
        self.held = None
        self.live[ident] = self.lines[write].popleft()
        seg.error = seg.address in self.error_lines
        if write:
            self.image.update(seg.data)
        else:
            # Same-sector effects serialize in line acceptance order, even
            # when the home subsequently grants other sectors first.
            seg.data = {
                a: self.image.get(a, 0)
                for n in seg.indices
                for a in seg.owner.extent(n)
            }

    def _line_reply(self) -> None:
        d = self.dut
        if not int(d.i_line_resp_valid.value):
            return
        ident = int(d.i_line_resp_id.value)
        assert ident in self.live, f"unsolicited line reply {ident}"
        seg = self.live.pop(ident)
        assert int(d.i_line_resp_error.value) == seg.error
        if seg.indices:
            for n in seg.indices:
                seg.owner.results[n] = (SLVERR if seg.error else OKAY, seg.data)
        else:
            seg.owner.unanswered -= 1
            seg.owner.write_error |= seg.error

    def _responses(self) -> None:
        d = self.dut
        if int(d.o_axi_bvalid.value):
            assert self.b, "B without AW"
            txn = self.b[0]
            assert txn.cursor == len(txn.addresses), "B before final W"
            assert txn.unanswered == 0, f"B before {txn.unanswered} line replies"
            assert int(d.o_axi_bid.value) == txn.ident, "B outside AW order"
            assert int(d.o_axi_bresp.value) == (SLVERR if txn.write_error else txn.code)
            if int(d.i_axi_bready.value):
                self.b.popleft()
        if int(d.o_axi_rvalid.value):
            assert self.r, "R without AR"
            txn = self.r[0]
            n = txn.cursor
            last = n + 1 == len(txn.addresses)
            assert int(d.o_axi_rid.value) == txn.ident, "R outside AR order"
            assert int(d.o_axi_rlast.value) == last, f"wrong RLAST at beat {n}"
            data = int(d.o_axi_rdata.value)
            code = txn.code
            if code == OKAY:
                assert n in txn.results, f"R beat {n} before its line reply"
                code, image = txn.results[n]
                if code == OKAY:
                    for a in txn.extent(n):
                        assert (data >> (8 * (a % self.bus))) & 255 == image[a], hex(a)
            else:
                assert data == 0, "nonzero data on local error"
            assert int(d.o_axi_rresp.value) == code, f"wrong RRESP at beat {n}"
            if int(d.i_axi_rready.value):
                txn.cursor += 1
                if last:
                    self.r.popleft()

    async def _run(self) -> None:
        while True:
            await FallingEdge(self.dut.i_clk)
            await ReadOnly()
            if int(self.dut.i_rst.value):
                self._reset()
                continue
            # No response may borrow a prerequisite from this edge.
            self._responses()
            self._line_reply()
            self._line()
            self._requests()
