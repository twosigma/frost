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

"""Opt-in memory-service hypotheses, constrained by independent captures.

The DDR endpoint is an open-row, first-come first-served abstraction. Refresh
uses the generated configuration's cadence and blackout; it does not reproduce
an undocumented controller's refresh postponement or read/write batching.
The fixed components are fitted to occupied-slot counters, never throughput.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any

import frost_perf_model as model


@dataclass(frozen=True)
class ServiceParameters:
    """All durations are CPU cycles, and the address is the DDR-port offset."""

    read_fixed: float
    write_fixed: float
    row_activate: float
    row_precharge: float
    refresh_interval: float
    refresh_busy: float
    read_to_write: float
    write_to_read_same_group: float
    write_to_read_other_group: float
    burst: float

    def __post_init__(self) -> None:
        """Reject a malformed hypothesis before accepting any transactions."""
        if any(not math.isfinite(v) or v < 0 for v in self.__dict__.values()):
            raise ValueError("service durations must be finite and nonnegative")
        if self.refresh_interval <= self.refresh_busy or self.burst <= 0:
            raise ValueError("invalid refresh interval or burst duration")


class Ddr4Service(model.SingleChannelDdrController):
    """Eight banks, one shared data bus and an explicit periodic refresh hold.

    A bank is selected by offset bits 8:6, its group by bit 6, and its row
    starts at bit 16 (ROW_COLUMN_BANK). The constant component includes the
    column and interface pipeline. Row changes, refresh and direction changes
    add service explicitly; none is charged a second time in the fitted mean.
    Queue slots, IDs and response arbitration retain the behavioral endpoint.
    """

    def __init__(self, loop: Any, config: Any) -> None:
        """Create a cold controller from explicitly supplied service parameters."""
        super().__init__(loop, config)
        self.parameters = ServiceParameters(**config.service)
        self.rows: list[int | None] = [None] * 8
        self.bank_ready = [0.0] * 8
        self.bus_ready = 0.0
        self.last_write: bool | None = None
        self.last_group = 0
        self.refresh_at = self.parameters.refresh_interval
        self.refresh_until = 0.0
        self._transaction: Any = None
        self.read_histogram: Counter = Counter()

    def submit(self, transaction: Any) -> bool:
        """Change bank and bus state only after the shared slot checks pass."""
        self._transaction = transaction
        return super().submit(transaction)

    def _sample_latency(self, is_write: bool = False) -> int:
        tx, p = self._transaction, self.parameters
        bank, row = (tx.address >> 6) & 7, tx.address >> 16
        now = float(self.loop.cycle)
        start = max(now, self.bank_ready[bank], self.refresh_until)
        # Refresh is mandatory at the configured cadence. An idle interval may
        # include many completed refreshes; account for the last one only.
        if start >= self.refresh_at:
            last = math.floor(start / p.refresh_interval) * p.refresh_interval
            self.refresh_at = last + p.refresh_interval
            self.refresh_until = last + p.refresh_busy
            start = max(start, self.refresh_until)
            self.rows = [None] * 8
            self.stats["refresh_events"] += 1
        if self.rows[bank] != row:
            if self.rows[bank] is not None:
                start += p.row_precharge
                self.stats["row_conflicts"] += 1
            else:
                self.stats["closed_rows"] += 1
            start += p.row_activate
        else:
            self.stats["row_hits"] += 1
        turn = 0.0
        if self.last_write is not None and self.last_write != tx.is_write:
            turn = (
                p.read_to_write
                if tx.is_write
                else p.write_to_read_same_group
                if bank % 2 == self.last_group
                else p.write_to_read_other_group
            )
            self.stats["direction_changes"] += 1
        start = max(start, self.bus_ready + turn)
        if start + p.burst >= self.refresh_at:
            start = self.refresh_at + p.refresh_busy + p.row_activate
            self.refresh_until = self.refresh_at + p.refresh_busy
            self.refresh_at += p.refresh_interval
            self.rows = [None] * 8
            self.stats["refresh_events"] += 1
        self.rows[bank] = row
        self.bus_ready = start + p.burst
        self.bank_ready[bank] = self.bus_ready
        self.last_write, self.last_group = tx.is_write, bank % 2
        fixed = p.write_fixed if tx.is_write else p.read_fixed
        latency = max(1, math.ceil(fixed + self.bus_ready - now))
        self.stats["write_service_sum" if tx.is_write else "read_service_sum"] += (
            latency
        )
        self.stats[
            "write_service_samples" if tx.is_write else "read_service_samples"
        ] += 1
        if not tx.is_write:
            self.read_histogram[latency] += 1
        return latency


class CoherentDma:
    """Replay the capture engine's single outstanding 32-byte transfer.

    Read completion consumes G; write completion also waits for C/U. Activity
    pauses new prefetch offers through seven idle home edges. Already offered
    prefetches and observations continue, as in coherence_prefetch_agent.sv.
    This adapter is restricted to capture buffers disjoint from CPU buffers;
    it does not implement invalidating probes for arbitrary DMA sharing.
    """

    def __init__(self, memory: Any, schedule: dict[str, Any]) -> None:
        """Arm the programmed start/period without generating a duty multiplier."""
        if (
            schedule["kind"] not in {"fill", "copy"}
            or schedule["bytes"] <= 0
            or schedule["bytes"] % 32
            or schedule["dst"] % 32
            or (schedule["kind"] == "copy" and schedule["src"] % 32)
            or schedule["start"] < 0
            or schedule.get("period", 1) <= 0
            or schedule.get("line_bytes", 32) != 32
            or schedule.get("inflight", 1) != 1
        ):
            raise ValueError("DMA capture requires aligned sectors and one identity")
        self.memory, self.loop, self.schedule = memory, memory.loop, schedule
        self.clock = memory.config.l2_clock_cycles
        self.origin = self.loop.cycle
        self.next_start = self.origin + schedule["start"]
        self.active = False
        self.outstanding = False
        self.enabled = True
        self.phase = "read" if schedule["kind"] == "copy" else "write"
        self.offset = 0
        self.quiet_until = self.origin
        self.stats: Counter = Counter()
        memory.prefetcher.dma_pause = self.paused
        self.loop.at(self.next_start, self._start)

    def paused(self) -> bool:
        """Expose the source activity/quiet register to prefetch selection."""
        return self.active or self.outstanding or self.loop.cycle < self.quiet_until

    def _start(self) -> None:
        if not self.enabled:
            return
        if self.active or self.outstanding:
            self.stats["missed_periods"] += 1
            return
        self.active = True
        self.offset = 0
        self.phase = "read" if self.schedule["kind"] == "copy" else "write"
        self.stats["bursts"] += 1
        self._offer()

    def _offer(self) -> None:
        if not self.enabled and not self.outstanding:
            self.active = False
            self.quiet_until = self.loop.cycle + 7 * self.clock
            return
        write = self.phase == "write"
        address = self.schedule["dst" if write else "src"] + self.offset
        ident = ("dma", self.stats["accepted"])

        def returned(ok: bool) -> None:
            if not ok:
                raise RuntimeError("DMA request failed")
            # The endpoint consumes G, sends completion and waits for U on a
            # write. The existing transport represents C/U by its configured
            # release span; that abstraction remains a validation limitation.
            self.loop.after(
                self.memory.config.coherence_release_cycles if write else 0,
                lambda: self._complete(ident),
            )

        request = model.Request(address, write, "dma", ident, returned, bytes_size=32)
        if self.memory.l2.submit(request):
            self.outstanding = True
            self.stats["accepted"] += 1
        else:
            self.stats["backpressure"] += 1
            self.loop.after(self.clock, self._offer)

    def _complete(self, ident: Any) -> None:
        if self.phase == "read":
            self.loop.after(
                self.memory.config.coherence_release_cycles,
                lambda: self.memory.l2.release_request(ident),
            )
        else:
            self.memory.l2.release_request(ident)
        self.outstanding = False
        self.stats["completed"] += 1
        if self.schedule["kind"] == "copy" and self.phase == "read":
            self.phase = "write"
        else:
            self.phase = "read" if self.schedule["kind"] == "copy" else "write"
            self.offset += 32
        if self.offset >= self.schedule["bytes"] or not self.enabled:
            self.active = False
            self.quiet_until = self.loop.cycle + 7 * self.clock
            if self.enabled and "period" in self.schedule:
                self.next_start += self.schedule["period"]
                self.loop.at(max(self.loop.cycle + 1, self.next_start), self._start)
        else:
            self.loop.after(self.clock, self._offer)

    def stop(self) -> None:
        """Stop offering new sectors, then let the accepted identity drain."""
        self.enabled = False
        if not self.outstanding:
            self.active = False
            self.quiet_until = self.loop.cycle + 7 * self.clock
