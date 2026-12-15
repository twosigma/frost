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

"""Track vector line and register service from independent instruction bytes."""

from dataclasses import dataclass, field
from typing import Any

# Line client tuple in the order used by both fixtures.
Request = tuple[int, int, int, int, int]


@dataclass
class Command:
    """A span or one checked sector of a serial instruction."""

    generation: int
    store: bool
    span: bool
    # Sector -> lane -> (absolute VRF byte, architectural byte value).
    sectors: dict[int, dict[int, tuple[int, int]]] = field(default_factory=dict)
    issued: dict[int, tuple[int, int]] = field(default_factory=dict)
    returned: dict[int, int] = field(default_factory=dict)
    errors: set[int] = field(default_factory=set)
    written: set[int] = field(default_factory=set)
    index: int = -1
    finished: bool = False

    def add(self, pa: int, regbyte: int, value: int) -> None:
        """Record the independently computed route for one active byte."""
        lanes = self.sectors.setdefault(pa & ~31, {})
        assert pa & 31 not in lanes
        lanes[pa & 31] = regbyte, value

    def registers(self, width: int) -> set[int]:
        """Return the physical registers occupied by this command."""
        return {
            reg // width for lanes in self.sectors.values() for reg, _ in lanes.values()
        }

    def serviced(self) -> bool:
        """Include all replies, even stores, and all active load writebacks."""
        return self.returned.keys() == self.sectors.keys() and (
            self.store or len(self.written) == sum(map(len, self.sectors.values()))
        )


class Service:
    """A command keeps its identity through its final response and VRF beat."""

    def __init__(self, width: int) -> None:
        """Start with empty contexts and no queued offers."""
        self.width = width
        self.live: dict[int, Command] = {}
        self.history: list[Command] = []
        self.outstanding: dict[int, tuple[Command, int]] = {}
        self.stalled: Request | None = None
        self.written: set[int] = set()
        self.latency: dict[int, int] = {}

    def start(self, cmd: Command, index: int) -> None:
        """Check command admission, including a posted store awaiting its last ack."""
        assert cmd.sectors and cmd.index < 0 and index not in self.live
        assert len(self.live) < 3 and (cmd.span or not self.live)
        for prev in self.live.values():
            if prev.serviced():
                continue
            if prev.store or cmd.store:
                assert not prev.sectors.keys() & cmd.sectors.keys(), (
                    "sector conflict",
                    prev.generation,
                    cmd.generation,
                )
            if not prev.store and not (prev.span and cmd.span and cmd.store):
                assert prev.registers(self.width).isdisjoint(cmd.registers(self.width))
        cmd.index = index
        self.live[index] = cmd
        self.history.append(cmd)

    def offer(
        self, dut: Any, ready: bool, cycle: int, *, cancel: bool = False
    ) -> Request | None:
        """Check every offered packet and transfer it at most once."""
        req: Request | None = None
        if dut.o_lc_req_valid.value:
            req = (
                int(dut.o_lc_req_id.value),
                int(dut.o_lc_req_addr.value),
                int(dut.o_lc_req_write.value),
                int(dut.o_lc_req_data.value),
                int(dut.o_lc_req_mask.value),
            )
        if self.stalled is not None and not cancel:
            assert req == self.stalled, ("changed stalled request", self.stalled, req)
        self.stalled = None if ready or cancel else req
        if req is None:
            return None
        rid, addr, write, data, mask = req
        assert 2 <= rid <= 7 and rid not in self.outstanding
        # VMU issues one command at a time into an ordered payload FIFO.
        # Within that command allow any permutation of its sectors.
        cmd = next(
            (c for c in self.live.values() if c.issued.keys() != c.sectors.keys()), None
        )
        assert cmd and addr in cmd.sectors and addr not in cmd.issued, (
            cycle,
            req,
            self.live,
        )
        assert write == cmd.store
        lanes = cmd.sectors[addr]
        assert mask == (sum(1 << b for b in lanes) if write else 0)
        if write:
            for lane, (_, value) in lanes.items():
                assert (data >> (lane * 8)) & 255 == value, (
                    cmd.generation,
                    hex(addr + lane),
                    data,
                    value,
                )
        if not ready:
            return None
        if write:
            self.written.update(addr + b for b in lanes)
        cmd.issued[addr] = rid, cycle
        self.outstanding[rid] = cmd, addr
        return req

    def response(self, rid: int, data: int, cycle: int, *, error: bool = False) -> None:
        """Attribute a single response to the generation that launched the ID."""
        cmd, addr = self.outstanding.pop(rid)
        assert addr not in cmd.returned
        delay = cycle - cmd.issued[addr][1]
        assert delay >= 1
        self.latency[delay] = self.latency.get(delay, 0) + 1
        if error:
            # A fatal reply consumes the ID but can never satisfy a normal
            # writeback or completion for this command.
            cmd.errors.add(addr)
            return
        if not cmd.store:
            for lane, (_, value) in cmd.sectors[addr].items():
                assert (data >> (8 * lane)) & 255 == value, (
                    cmd.generation,
                    hex(addr),
                    lane,
                    value,
                )
        cmd.returned[addr] = data

    def writeback(self, reg: int, mask: int, data: int) -> None:
        """Require exactly the register slice of one returned sector."""
        base = reg * self.width
        matches = []
        for cmd in self.live.values():
            if cmd.store:
                continue
            for addr in cmd.returned:
                chunk = {
                    pos - base: value
                    for pos, value in cmd.sectors[addr].values()
                    if base <= pos < base + self.width and pos not in cmd.written
                }
                if chunk and mask == sum(1 << b for b in chunk):
                    matches.append((cmd, chunk))
        assert len(matches) == 1, ("unexpected VRF beat", reg, hex(mask), self.live)
        cmd, chunk = matches[0]
        for b, value in chunk.items():
            assert (data >> (8 * b)) & 255 == value
            cmd.written.add(base + b)

    def done(self, index: int, free: bool) -> Command:
        """Consume one fully serviced context exactly once."""
        cmd = self.live.pop(index)
        assert cmd.span == free and cmd.serviced() and not cmd.finished, cmd
        cmd.finished = True
        return cmd

    def drain(self, commands: list[Command]) -> None:
        """Check all generations including commands whose bytes were overwritten."""
        assert not self.live and not self.outstanding and self.stalled is None
        assert len(self.history) == len(commands) and all(c.finished for c in commands)
        assert self.written == {
            addr + b
            for c in commands
            if c.store
            for addr, lanes in c.sectors.items()
            for b in lanes
        }
