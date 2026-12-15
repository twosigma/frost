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

"""Check AXI write responses against transfers on strictly earlier edges."""

from dataclasses import dataclass, field, replace
from typing import Any

import pytest


@dataclass(frozen=True)
class WriteEdge:
    """Sample accepted AWID and WLAST and offered BID, with None for absence."""

    aw: int | None
    wlast: bool | None
    bid: int | None
    bready: bool

    @property
    def active(self) -> bool:
        """Return whether a request transferred or a response was offered."""
        return self.aw is not None or self.wlast is not None or self.bid is not None

    @classmethod
    def sample(
        cls, dut: Any, master: str, slave: str, *, implicit_id: int | None = None
    ) -> "WriteEdge":
        """Read settled pins before the clock. The DDR initializers omit BID."""

        def pin(prefix: str, name: str) -> int:
            return int(getattr(dut, prefix + name).value)

        aw = pin(master, "awvalid") and pin(slave, "awready")
        w = pin(master, "wvalid") and pin(slave, "wready")
        bid = None
        if pin(slave, "bvalid"):
            bid = implicit_id if implicit_id is not None else pin(slave, "bid")
        return cls(
            pin(master, "awid") if aw else None,
            bool(pin(master, "wlast")) if w else None,
            bid,
            bool(pin(master, "bready")),
        )


@dataclass
class WriteResponses:
    """Count independent AW, WLAST and B handshakes, including repeated IDs."""

    aw: int = 0
    wlast: int = 0
    b: int = 0
    _ids: list[int] = field(default_factory=list)

    def observe(self, edge: WriteEdge) -> None:
        """Validate every offer before retiring B or granting new credit."""
        if edge.bid is not None:
            assert self.aw > self.b, f"B without prior AW: {self}"
            assert self.wlast > self.b, f"B without prior WLAST: {self}"
            # W has no ID. Only the first N unretired addresses have data,
            # where N is the number of unretired WLAST handshakes.
            assert edge.bid in self._ids[: self.wlast - self.b], (
                f"B for unmatched ID {edge.bid}: {self}"
            )
            if edge.bready:
                self._ids.remove(edge.bid)
                self.b += 1
        if edge.aw is not None:
            self._ids.append(edge.aw)
            self.aw += 1
        if edge.wlast:
            self.wlast += 1


def check_single_write(trace: list[WriteEdge]) -> None:
    """Check one cache or cluster write and replay faulty B offers off the bus."""
    ids = [edge.aw for edge in trace if edge.aw is not None]
    assert len(ids) == 1, trace
    awid = ids[0]
    writes = WriteResponses()
    for edge in trace:
        assert edge.wlast is not False, "expected a single-beat write"
        if edge.aw is not None or edge.wlast:
            # Even the edge supplying the last missing handshake is too soon.
            with pytest.raises(AssertionError, match="B without prior"):
                writes.observe(replace(edge, bid=awid, bready=True))
        if edge.bid is not None:
            with pytest.raises(AssertionError, match="B for unmatched ID"):
                writes.observe(replace(edge, bid=awid ^ 1))
            # A held legal offer must not consume its own credit.
            writes.observe(replace(edge, bready=False))
            assert writes.b == 0
        writes.observe(edge)
    assert writes.aw == writes.wlast == writes.b == 1, writes
    with pytest.raises(AssertionError, match="B without prior AW"):
        writes.observe(WriteEdge(None, None, awid, True))
