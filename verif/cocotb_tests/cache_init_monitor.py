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


"""Observe cache initialization and the requests offered during it."""

import os
from collections import Counter
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge


class CacheInitMonitor:
    """Count active reset-walk edges at the L2 and observe incoming traffic."""

    def __init__(self, platform: Any, clock: Any) -> None:
        """Start monitoring L2 reset initialization.

        Start before assertion or during held reset, with at least one asserted
        sample before release.
        """
        cluster = platform.cpu.cluster_memory
        home = cluster.gen_coherent_tier.home
        self.array = home.array
        fast = int(self.array.SIM_FAST_MAINT.value)
        if os.environ.get("FROST_EXPECT_HW_CACHE_INIT") == "1":
            assert not fast, "cover: hardware cache initialization is selected"
        self.sets = int(home.CACHE_BYTES.value) // (
            int(home.WAYS.value) * int(home.LINE_BYTES.value)
        )
        self.expected_walk = 1 if fast else self.sets
        self.started = 0
        self.completed = 0
        self.interrupted = 0
        self.home_offers = 0
        self.task = cocotb.start_soon(self._sample(platform, cluster, home, clock))

    def _record(
        self, platform: Any, walk: int, drain: int, offers: Counter[str], status: str
    ) -> None:
        self.home_offers += offers["home_demand"]
        platform._log.info(
            "CACHE_INIT epoch=%d status=%s sets=%d walk=%d drain=%d "
            "hart_demand=%d dma_line=%d home_demand=%d home_accept=%d cpu_axi_address=%d",
            self.started,
            status,
            self.sets,
            walk,
            drain,
            offers["hart_demand"],
            offers["dma_line"],
            offers["home_demand"],
            offers["home_accept"],
            offers["cpu_axi_address"],
        )

    async def _sample(self, platform: Any, cluster: Any, home: Any, clock: Any) -> None:
        active = held = False
        walk = drain = 0
        offers: Counter[str] = Counter()
        while True:
            await RisingEdge(clock)
            reset = bool(int(self.array.i_rst.value))
            if reset and not held:
                if active:
                    self.interrupted += 1
                    self._record(platform, walk, drain, offers, "interrupted")
                self.started += 1
                active = True
                walk = drain = 0
                offers.clear()
            held = reset
            if reset or not active:
                continue
            if not int(self.array.o_init_done.value):
                # coherence_home_array.Init and InitDrain have encodings 0 and 1.
                phase = int(self.array.phase_q.value)
                if phase == 0:
                    assert int(self.array.init_set_q.value) == walk, (
                        f"cover: L2 walk skipped set {walk}"
                    )
                    walk += 1
                    offers["hart_demand"] += int(cluster.i_coherent_d_valid.value)
                    offers["dma_line"] += int(cluster.i_coherent_req_valid.value)
                    normal = int(home.i_d_valid.value)
                    fast = int(home.i_fast_valid.value)
                    offers["home_demand"] += normal + fast
                    offers["home_accept"] += normal * int(
                        home.o_d_ready.value
                    ) + fast * int(home.o_fast_ready.value)
                    offers["cpu_axi_address"] += int(
                        platform.cpu.o_axi_arvalid.value
                    ) + int(platform.cpu.o_axi_awvalid.value)
                    assert not (
                        int(self.array.i_req_valid.value)
                        and int(self.array.o_req_ready.value)
                    ), "L2 accepted a tag lookup during its initialization walk"
                else:
                    assert phase == 1, f"unexpected L2 initialization phase {phase}"
                    drain += 1
            else:
                assert walk == self.expected_walk and drain == 1, (
                    f"cover: L2 initialized {walk}/{self.expected_walk} sets "
                    f"with {drain} drain cycles"
                )
                self.completed += 1
                active = False
                self._record(platform, walk, drain, offers, "complete")

    async def wait_until_done(self, epochs: int, clock: Any) -> None:
        """Let the final walk complete before the next image reload."""
        for _ in range(self.expected_walk + 8):
            if self.completed + self.interrupted == epochs:
                return
            await RisingEdge(clock)
        raise AssertionError(
            f"cover: L2 initialization {epochs} did not settle after "
            f"{self.completed} complete and {self.interrupted} interrupted walks"
        )

    def check(self, epochs: int, *, interrupted: bool = False) -> None:
        """Require every reset and account for its completed or interrupted walk."""
        assert self.started == epochs == self.completed + self.interrupted, (
            f"cover: expected {epochs} L2 resets, saw {self.started} starts, "
            f"{self.completed} completions and {self.interrupted} interruptions"
        )
        assert interrupted or not self.interrupted, "an L2 walk ended in a second reset"
        self.task.cancel()
