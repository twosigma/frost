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

"""Edge-based ownership and response checking for tagged component line ports."""

from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import wraps
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge


@dataclass
class Transfer:
    """One generation of a port ID, retained even after the ID is reused."""

    ident: int
    address: int
    write: bool
    start: int
    finish: int = 0
    data: int = 0
    error: bool = False


class LinePort:
    """Check all traffic, including pulses between driver calls."""

    def __init__(self, dut: Any, port: str) -> None:
        """Begin continuous sampling before the first transfer."""
        self.dut = dut
        self.port = port
        self.cycle = 0
        self.live: dict[int, Transfer] = {}
        self.history: list[Transfer] = []
        self.cancelled: list[Transfer] = []
        self.completed: list[Transfer] = []
        self.expect_errors: set[int] = set()
        self.check_data: dict[int, int] = {}
        self.collect = False
        self.pending: dict[int, list[Transfer]] = {}
        self.task = cocotb.start_soon(self.run())

    async def run(self) -> None:
        """Retire before inserting fires so zero-cycle/stray replies fail."""
        dut, p = self.dut, self.port
        valid = getattr(dut, f"i_{p}_req_valid")
        ready = getattr(dut, f"o_{p}_req_ready")
        resp = getattr(dut, f"o_{p}_resp_valid")
        error = getattr(dut, f"o_{p}_resp_error", None)
        while True:
            await RisingEdge(dut.i_clk)
            self.cycle += 1
            if dut.i_rst.value:
                assert not self.live, (p, "reset with outstanding requests", self.live)
                continue
            if resp.value:
                rid = int(getattr(dut, f"o_{p}_resp_id").value)
                assert rid in self.live, (p, self.cycle, "unowned response", rid)
                op = self.live.pop(rid)
                op.finish = self.cycle
                op.data = int(getattr(dut, f"o_{p}_resp_rdata").value)
                op.error = error is not None and bool(error.value)
                assert op.error == (rid in self.expect_errors), (p, op)
                self.expect_errors.discard(rid)
                if rid in self.check_data:
                    assert op.data == self.check_data.pop(rid), (p, op)
                self.completed.append(op)
                if self.collect:
                    self.pending.setdefault(rid, []).append(op)
            if valid.value and ready.value:
                rid = int(getattr(dut, f"i_{p}_req_id").value)
                assert rid not in self.live, (p, self.cycle, "ID reused", rid)
                addr = int(getattr(dut, f"i_{p}_req_addr").value)
                write = bool(getattr(dut, f"i_{p}_req_write").value)
                assert addr % 32 == 0, (p, addr)
                if p == "up" and write:
                    assert int(dut.i_up_req_wstrb.value) != 0xFFFFFFFF, (
                        "probed CPU full write"
                    )
                self.live[rid] = Transfer(rid, addr, write, self.cycle)
                self.history.append(self.live[rid])

    async def take(self, rid: int, timeout: int) -> Transfer:
        """Consume the oldest collected generation of this ID once."""
        for _ in range(timeout):
            if self.pending.get(rid):
                return self.pending[rid].pop(0)
            await FallingEdge(self.dut.i_clk)
        raise AssertionError(f"{self.port}: no response for ID {rid}")

    def reset_with_reads(self, ids: set[int]) -> None:
        """Cancel only the directed, held reads when memory resets with the port."""
        assert set(self.live) == ids and not self.dut.i_rst.value
        assert all(not op.write for op in self.live.values())
        self.cancelled.extend(self.live.values())
        self.live.clear()

    def check_empty(self) -> None:
        """Reject dropped requests and unconsumed results."""
        assert not self.live and not any(self.pending.values()), (
            self.port,
            self.live,
            self.pending,
        )
        assert len(self.history) == len(self.completed) + len(self.cancelled)
        assert not self.expect_errors and not self.check_data


ports: dict[str, LinePort] = {}


def drained(
    test: Callable[[Any], Awaitable[None]],
) -> Callable[[Any], Coroutine[Any, Any, None]]:
    """Keep monitoring each test through a quiet tail, even after collectors stop."""

    @wraps(test)
    async def checked(dut: Any) -> None:
        ports.clear()
        await test(dut)
        if not ports:  # Geometry excluded this case before clock startup.
            return
        for _ in range(8):
            await FallingEdge(dut.i_clk)
        for port in ports.values():
            port.check_empty()
            port.task.cancel()

    return checked
