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

"""Reference the two machine timer registers from accepted local requests."""

from typing import Any, NamedTuple

MTIME = (0x40000010, 0x4001BFF8)
MTIMECMP = (0x40000018, 0x40014000)
MASK64 = (1 << 64) - 1
MASK32 = (1 << 32) - 1


class Transfer(NamedTuple):
    """One local transfer, with read data at capture or store data in its lane."""

    edge: int
    addr: int
    size: int
    value: int


class TimerModel:
    """Predict both aliases, including tick suppression and registered MTIP."""

    def __init__(self, step: int = 1) -> None:
        """Start observation after reset, before the first timer transaction."""
        self.step = step
        self.history: list[tuple[int, int]] = []
        self.stores: list[Transfer] = []
        self.loads: list[Transfer] = []
        self.time = 0
        self.compare = MASK64
        self.mtip = False
        self.pending: Transfer | None = None

    def sample(self, soc: Any) -> bool:
        """Check pre-edge state, capture this request and apply the previous store."""
        edge = len(self.history)
        now, deadline = int(soc.mtime.value), int(soc.mtimecmp.value)
        if not edge:
            self.time = now
        assert (now, deadline) == (self.time, self.compare), (edge, self.pending)
        self.history.append((now, deadline))
        due = now >= deadline
        registered = self.mtip
        assert int(soc.mtip_comparison.value) == due, (edge, now, deadline)
        assert int(soc.mtip_registered.value) == registered, (edge, now, deadline)
        self.mtip = due

        # A time store suppresses the whole tick, even for a single word.
        # A compare store leaves the tick alone.
        self.time = (now + self.step) & MASK64
        if self.pending:
            _, addr, size, value = self.pending
            shift = 8 * (addr & 7)
            mask = (MASK64 if size == 3 else MASK32) << shift
            if addr & ~7 in MTIME:
                self.time = (now & ~mask) | (value << shift)
            else:
                self.compare = (deadline & ~mask) | (value << shift)
            self.pending = None

        addr = int(soc.local_addr.value)
        if int(soc.local_fire.value) and addr & ~7 in (*MTIME, *MTIMECMP):
            size = int(soc.local_size.value)
            assert size in (2, 3) and addr % (1 << size) == 0
            lane = addr & 7
            mask = MASK64 if size == 3 else MASK32
            if int(soc.local_write.value):
                assert int(soc.local_wstrb.value) == ((1 << (1 << size)) - 1) << lane
                value = (int(soc.local_wdata.value) >> (8 * lane)) & mask
                self.pending = Transfer(edge, addr, size, value)
                self.stores.append(self.pending)
            else:
                assert int(soc.mmio_read_pulse.value)
                full = now if addr & ~7 in MTIME else deadline
                value = (full >> (8 * lane)) & mask
                self.loads.append(Transfer(edge, addr, size, value))
        return registered
