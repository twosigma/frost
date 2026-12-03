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

from typing import Any


class CaptureServiceMonitor:
    """Observe the actual pause policy and the event carried toward the counters."""

    def __init__(self, dut: Any) -> None:
        """Resolve only the two event-path signals, without walking the hierarchy."""
        cluster = dut.cpu_and_memory_subsystem.cpu.cluster_memory
        self.pause = cluster.gen_coherent_tier.pf_pause
        self.events = cluster.o_l2_write_perf_events
        self.previous: bool | None = None
        self.paused = 0
        self.unpaused = 0

    def sample(self) -> None:
        """Check the event against the preceding policy cycle, including quiet time."""
        observed = bool((int(self.events.value) >> 9) & 1)
        if self.previous is not None:
            assert observed == self.previous, "prefetch pause event lost or shifted"
            self.paused += observed
            self.unpaused += not observed
        self.previous = bool(int(self.pause.value))

    def finish(self) -> None:
        """Require both admission and release of the pause during DMA."""
        assert self.paused > 0 and self.unpaused > 0
