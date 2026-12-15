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

"""Shared line-client and home scoreboard for an allocating vector store."""

from typing import Any

A = 0x8000_0000
X = A + 448
COLD = [X + n for n in (0x80000, 0x100000, 0x180000, 0x240000)]
IMAGE = bytes(i & 255 for i in range(480)) + b"\xa5" * 32
SECTORS = range(A, X + 1, 32)


def expected(addr: int, size: int) -> int:
    """Return the reference bytes of the stored span and its trailing sentinel."""
    return int.from_bytes(IMAGE[addr - A : addr - A + size], "little")


class StoreWatch:
    """Follow transactions through selection, retry, way claim, write and reply."""

    def __init__(self, home: Any, client: Any, phase: int | None) -> None:
        """None selects the control run with no withheld responses."""
        self.home = home
        self.client = client
        self.phase = phase
        self.accepted: dict[int, tuple[int, int]] = {}
        self.live: dict[int, int] = {}
        self.answered: set[int] = set()
        self.updates: dict[int, int] = {}
        self.tid: int | None = None
        self.dispatches: list[int] = []
        self.attempts: list[tuple[int, int, int]] = []
        self.retry = 0
        self.winners: list[tuple[int, int, int]] = []
        self.pins = 0

    def accept(self, cycle: int, rid: int, addr: int, data: int, mask: int) -> None:
        """Check sector data and the request ID before granting it a credit."""
        assert addr in SECTORS and addr not in self.accepted and rid not in self.live
        assert data == expected(addr, 32) and mask == 0xFFFF_FFFF
        self.accepted[addr] = (cycle, rid)
        self.live[rid] = addr

    def answer(self, rid: int, error: int) -> None:
        """Return the credit exactly once."""
        assert not error and rid in self.live
        self.answered.add(self.live.pop(rid))

    def sample(self, cycle: int) -> None:
        """Sample before the rising edge. The array selects one edge before Reply."""
        h = self.home
        if (
            int(h.work_valid.value)
            and int(h.run.value)
            and int(h.work_addr.value) == X
            and X not in self.updates
        ):
            tid = int(h.work_tid.value)
            if self.tid is None:
                self.tid = tid
            assert self.tid == tid
            self.dispatches.append(cycle)
        if (
            int(h.array_response.value)
            and int(h.run.value)
            and int(h.decision_engine.value)
        ):
            addr = int(h.decision_addr.value)
            tid = int(h.decision_tid.value)
            way = int(h.array_way.value)
            if int(h.decision_fill.value) and (addr == X or addr in COLD):
                self.winners.append((cycle, tid, way))
            if addr == X and int(h.decision_opcode.value) == 8:  # DMAWrite
                assert self.tid == tid
                assert not (
                    int(h.engine_non_alloc.value) >> int(h.array_token.value) & 1
                )
                self.attempts.append((cycle, self.pins, way))
                if self.pins == 15 and not int(h.array_hit.value):
                    assert not int(h.array_available.value)
                    assert int(h.retry_valid.value) and not int(h.retry_park.value)
                    if not self.retry:
                        self.retry = cycle
        if int(h.array.selecting.value):
            self.pins = int(h.array_exclude.value)
        array = h.array
        if (
            int(array.update_fire.value)
            and int(array.i_update_token.value) < len(h.engine_idle)
            and int(array.i_update_has_data.value)
        ):
            addr = int(array.i_update_addr.value)
            if addr in SECTORS:
                assert addr not in self.updates, f"duplicate update {addr:#x}"
                offset = addr & 32
                assert int(array.i_update_mask.value) == 0xFFFF_FFFF << offset
                data = (int(array.i_update_data.value) >> (8 * offset)) & (
                    (1 << 256) - 1
                )
                assert data == expected(addr, 32)
                self.updates[addr] = cycle

    def drained(self) -> bool:
        """All requests have returned and released both home and client slots."""
        return (
            not self.live
            and len(self.answered) == 15
            and not int(self.client.occupied_q.value)
            and not int(self.client.count_q.value)
            and not int(self.home.completions.live.value)
            and not int(self.home.completions.pin_valid_q.value)
            and not int(self.home.fill_live_q.value)
        )

    def verify(self) -> None:
        """Demand a retry of the same ID before that ID receives service."""
        self.home._log.info(
            "phase=%s X tid=%s dispatch=%s attempts (cycle,excluded,way)=%s "
            "fill winners (cycle,tid,way)=%s X update=%s answers=%d arrivals=%s",
            self.phase,
            self.tid,
            self.dispatches[:12],
            self.attempts[:12],
            self.winners[:12],
            self.updates.get(X),
            len(self.answered),
            list(self.accepted.values()),
        )
        assert self.drained()
        assert set(self.accepted) == set(self.updates) == self.answered == set(SECTORS)
        if self.phase is not None:
            assert self.retry and any(t > self.retry for t in self.dispatches), (
                "undecided: no fully pinned X miss followed by same-tid redispatch"
            )
            claims = [
                t for t, tid, _ in self.winners if tid == self.tid and t > self.retry
            ]
            assert len(claims) == 1 and self.retry < claims[0] < self.updates[X]
