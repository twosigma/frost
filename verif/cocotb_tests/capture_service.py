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

"""Check the cluster's registered pause observation during explicit DMA captures."""

from collections.abc import Callable
from typing import Any


class CaptureServiceMonitor:
    """Observe the actual pause policy and the event carried toward the counters."""

    def __init__(
        self,
        dut: Any,
        app_name: str | None,
        symbol_code: Callable[..., dict[int, tuple[int, int]]],
    ) -> None:
        """Resolve only the two event-path signals, without walking the hierarchy."""
        cluster = dut.cpu_and_memory_subsystem.cpu.cluster_memory
        self.pause = cluster.gen_coherent_tier.pf_pause
        self.events = cluster.o_l2_write_perf_events
        self.previous: bool | None = None
        self.paused = 0
        self.unpaused = 0
        self.handler = symbol_code("timer_handler", app_name)
        self.window: dict[str, int] | None = None
        self.recent_window: dict[str, int] | None = None
        self.windows: list[dict[str, int]] = []
        self.last_normal = 0
        self.interrupt_start: int | None = None
        if self.handler:
            self.begin = min(symbol_code("pair_window_begin", app_name))
            self.end = min(symbol_code("pair_window_end", app_name))
            cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
            self.commits = (
                (cpu.dbg_commit_valid, cpu.dbg_commit_pc),
                (cpu.dbg_commit_2_valid, cpu.dbg_commit_2_pc),
            )

    def sample(self, cycle: int) -> None:
        """Check the event against the preceding policy cycle, including quiet time."""
        observed = bool((int(self.events.value) >> 9) & 1)
        if self.previous is not None:
            assert observed == self.previous, "prefetch pause event lost or shifted"
            self.paused += observed
            self.unpaused += not observed
        self.previous = bool(int(self.pause.value))
        if not self.handler:
            return
        for valid, address in self.commits:
            if not int(valid.value):
                continue
            pc = int(address.value)
            if pc in self.handler:
                if self.interrupt_start is None:
                    self.interrupt_start = self.last_normal
            else:
                if self.interrupt_start is not None:
                    window = (
                        self.window if self.window is not None else self.recent_window
                    )
                    if window is not None:
                        window["interrupts"] += 1
                        window["cycles"] += cycle - self.interrupt_start
                    self.interrupt_start = None
                self.last_normal = cycle
            if pc == self.begin:
                assert self.window is None
                self.window = {"interrupts": 0, "cycles": 0}
            elif pc == self.end:
                assert self.window is not None
                self.windows.append(self.window)
                self.recent_window = self.window
                self.window = None

    def finish(self) -> None:
        """Require both admission and release of the pause during DMA."""
        assert self.paused > 0 and self.unpaused > 0
        assert self.interrupt_start is None and self.window is None
        for index, window in enumerate(self.windows):
            # Bracket with the adjacent normal retirements: this includes
            # entry, every save/restore, mret and return recovery. It also
            # includes any intervening normal stall, giving an upper bound.
            print(
                f"CAPTURE_ISR window={index} interrupts={window['interrupts']} "
                f"cycles={window['cycles']}",
                flush=True,
            )
