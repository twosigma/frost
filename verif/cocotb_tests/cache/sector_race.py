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

"""Bound whole-sector versions by home order and local installation edges."""

from collections import Counter
from typing import Any

from cocotb_tests.cache.home_order import HomeOrder, Transaction
from cocotb_tests.cache.test_coherence_cluster import Cluster


class RaceCluster(Cluster):
    """Observe every D, tag decision, G, C, U and ordered head installation."""

    def __init__(self, dut: Any) -> None:
        """Start a separate history for each cold-block trial."""
        super().__init__(dut)
        self.order = HomeOrder(dut.home, self.p)
        self.history: list[Transaction] = []
        self.installs: dict[int, list[int]] = {}
        self.drains: list[int] = []
        self.bins: Counter[str] = Counter()

    async def tick(self, count: int = 1) -> None:
        """Time-stamp the actual edges even inside the CPU and DMA helpers."""
        for _ in range(count):
            if not self.get("i_rst"):
                d = self.order.sample(self.cycle)
                if d:
                    self.history.append(d)
                hart = self.dut.hart
                if int(hart.store_pop.value):
                    sector = int(hart.pending_addr_q.value)
                    self.installs.setdefault(sector, []).append(self.cycle)
                if self.get("o_pending_store"):
                    self.drained = False
                elif not getattr(self, "drained", True):
                    self.drains.append(self.cycle)
                    self.drained = True
            await super().tick()

    async def finish_race(self) -> None:
        """Drain all records, including a possible C/U tail after installation."""
        await self.wait("o_pending_store", 0)
        for _ in range(2000):
            await self.tick()
            if not self.order.live:
                return
        raise AssertionError(f"unreleased transactions: {self.order.live}")

    def participant(self, sector: int, opcode: int) -> Transaction:
        """Require exactly one matching home transaction for this cold sector."""
        matches = [
            t
            for t in self.history
            if t.opcode == opcode and t.covers(sector, self.line)
        ]
        assert len(matches) == 1, (sector, opcode, matches)
        t = matches[0]
        assert t.u is not None and t.g is not None and t.decision is not None, t
        return t

    def order_bin(
        self, label: str, cpu: Transaction, dma: Transaction, install: int | None
    ) -> None:
        """Classify actual admission offsets, independent of the requested delay."""
        assert (
            cpu.decision is not None and cpu.u is not None and dma.decision is not None
        )
        if dma.d < cpu.d:
            phase = "before D"
            # A DMA result can order a follower even before DMA G or U.
            assert dma.decision < cpu.decision, (dma, cpu)
        else:
            assert dma.decision > cpu.u, (cpu, dma)
            if dma.d < cpu.decision:
                phase = "before decision"
            elif install is not None and dma.d <= install:
                phase = "before install"
            elif dma.d <= cpu.u:
                phase = "before Release"
            else:
                phase = "after Release"
        self.bins[f"{label} / DMA {phase}"] += 1

    def images(
        self, sector: int, cpu_value: int, other: int, *, read: bool, label: str
    ) -> set[int]:
        """Predict a read snapshot or final write image without consulting readback."""
        dma = self.participant(sector, 7 if read else 8)
        installs = self.installs[sector]
        assert len(installs) == 1, (sector, installs)
        install = installs[0]
        assert any(edge > install for edge in self.drains), (
            sector,
            install,
            self.drains,
        )
        owners = [
            t
            for t in self.history
            if t.opcode in (1, 10) and t.covers(sector, self.line)
        ]
        assert len(owners) == 1, (sector, owners)
        cpu = owners[0]
        assert cpu.g is not None and cpu.c is not None and cpu.g < install < cpu.c, (
            cpu,
            install,
        )
        self.order_bin(label, cpu, dma, install)
        # Both directed writers need cold ownership. Home admission imposes
        # a total order even if their lifetimes overlap. A read samples the
        # prior image on the earlier side, a write survives on the later side.
        after = dma.d > cpu.d
        if install < dma.d:
            assert after
        if not any(sector & -64 <= a < (sector & -64) + 64 for a in self.memory_reads):
            assert after, ("DMA before zero fill without reading memory", cpu, dma)
        return {cpu_value if after == read else other}

    async def check_images(self, block: int, images: dict[int, set[int]]) -> None:
        """Check both final paths against the same complete, independently legal image."""
        for offset in (0, 32):
            sector = block + offset
            words = [await self.read(sector + i) for i in range(0, 32, 8)]
            actual = sum(word << (64 * i) for i, word in enumerate(words))
            assert actual in images[offset], (hex(sector), hex(actual), images[offset])
            data = await self.dma(sector)
            assert data in images[offset] and data == actual, (
                hex(sector),
                hex(data),
                images[offset],
            )
