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

"""Observe quiescence, instruction windows and DMA policy in named captures."""

import os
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
        """Resolve the event, occupancy and retirement signals used by the checks."""
        cluster = dut.cpu_and_memory_subsystem.cpu.cluster_memory
        self.pause = cluster.gen_coherent_tier.pf_pause
        self.events = cluster.o_l2_write_perf_events
        self.previous: bool | None = None
        self.paused = 0
        self.unpaused = 0
        self.require_dma = os.environ.get("FROST_CAPTURE_REQUIRE_DMA") == "1"
        # Only periodic DMA links a timer handler. All images link the same
        # three capture markers, resolved from the loaded image's disassembly.
        self.handler = symbol_code("timer_handler", app_name)
        markers = {
            name: symbol_code(name, app_name)
            for name in ("capture_quiescent", "pair_window_begin", "pair_window_end")
        }
        missing = [name for name, code in markers.items() if not code]
        if missing:
            raise ValueError(f"Missing capture symbols in {app_name} sw.S: {missing}")
        self.quiescent_pc = min(markers["capture_quiescent"])
        self.quiescent_checks = 0
        self.drained = False
        self.wb_valid = cluster.gen_coherent_tier.home.wb_valid_q
        self.window: dict[str, int] | None = None
        self.recent_window: dict[str, int] | None = None
        self.windows: list[dict[str, int]] = []
        self.last_normal = 0
        self.interrupt_start: int | None = None
        self.timer = (
            dut.cpu_and_memory_subsystem.soc.mtip_comparison if self.handler else None
        )
        self.pending_since: int | None = None
        self.begin = min(markers["pair_window_begin"])
        self.end = min(markers["pair_window_end"])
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
        if self.timer is not None:
            if int(self.timer.value):
                if self.pending_since is None:
                    self.pending_since = cycle
            elif self.interrupt_start is None:
                self.pending_since = None
        for valid, address in self.commits:
            if not int(valid.value):
                continue
            pc = int(address.value)
            if pc == self.quiescent_pc:
                assert self.window is None, "quiescence marker inside capture window"
                assert int(self.wb_valid.value) == 0, (
                    "earlier writeback survived quiescence"
                )
                self.quiescent_checks += 1
                self.drained = True
            if self.window is not None:
                self.window["instret"] += 1
            if pc in self.handler:
                if self.interrupt_start is None:
                    self.interrupt_start = self.last_normal
            else:
                if self.interrupt_start is not None:
                    window = (
                        self.window if self.window is not None else self.recent_window
                    )
                    if window is not None:
                        assert self.pending_since is not None
                        window["interrupts"] += 1
                        window["cycles"] += cycle - self.interrupt_start
                        window["request_cycles"] += cycle - self.pending_since
                    self.interrupt_start = None
                    self.pending_since = None
                self.last_normal = cycle
            if pc == self.begin:
                assert self.window is None, "nested capture window"
                assert self.drained, "capture window has no preceding drain"
                self.drained = False
                self.window = {
                    "interrupts": 0,
                    "cycles": 0,
                    "request_cycles": 0,
                    "instret": 0,
                }
            elif pc == self.end:
                assert self.window is not None, "capture end without a begin"
                assert self.window["instret"] > 1, "capture window retired no work"
                self.windows.append(self.window)
                self.recent_window = self.window
                self.window = None

    def finish(self) -> None:
        """Require quiescence and completed windows, plus pause transitions for DMA."""
        assert self.unpaused > 0, "prefetch never unpaused"
        if self.require_dma:
            assert self.paused > 0, "DMA never paused prefetch"
        assert self.quiescent_checks >= len(self.windows) > 0, (
            "no complete capture windows"
        )
        assert self.interrupt_start is None and self.window is None, (
            "incomplete capture"
        )
        print(
            f"CAPTURE_SERVICE paused={self.paused} unpaused={self.unpaused} "
            f"timer_handler={int(bool(self.handler))}",
            flush=True,
        )
        print(f"CAPTURE_QUIESCENT checks={self.quiescent_checks}", flush=True)
        for index, window in enumerate(self.windows):
            print(
                f"CAPTURE_WINDOW window={index} instret={window['instret']}", flush=True
            )
            if not any(w["interrupts"] for w in self.windows):
                continue
            # Bracket with the adjacent normal retirements: this includes
            # entry, every save/restore, mret and return recovery. It also
            # includes any intervening normal stall, giving an upper bound.
            print(
                f"CAPTURE_ISR window={index} interrupts={window['interrupts']} "
                f"cycles={window['cycles']}",
                flush=True,
            )
            print(
                f"CAPTURE_IRQ window={index} interrupts={window['interrupts']} "
                f"cycles={window['request_cycles']}",
                flush=True,
            )
