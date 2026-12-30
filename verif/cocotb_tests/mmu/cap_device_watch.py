#    Copyright (c) 2026 John Goodacre.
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

"""Watch capability-width accesses that the data MMU refuses on a device page.

FROST_CAP_DEVICE_WATCH=1 starts this watch in the real-program bench, for the
directed program devcap. A capability-width access may not use a device page.
The refusal has one verdict for each source of the leaf; this watch looks at
the S1 4 KiB cache's, with the DTLB missing. It fails a run unless both a load
and a store were refused that way, and fails on any refused access that the
MMU marks as a device access and on any capability-width request that the hart
sends to the device quadrant.
"""

from collections import Counter
from typing import Any

from cocotb.triggers import FallingEdge

DEVICE_QUADRANT = 1


class CapDeviceWatch:
    """Count the refusals and the requests that must not follow them."""

    def __init__(self, dut: Any) -> None:
        """Resolve the data MMU and the hart's uncached port."""
        hart = dut.cpu_and_memory_subsystem.cpu.hart
        mmu = hart.cpu_inst.u_tomasulo.u_dmmu
        self.clk = mmu.i_clk
        self.rst_n = mmu.i_rst_n
        self.s1_valid = mmu.s1_valid_q
        self.s1_move = mmu.s1_move
        self.s1_no_device = mmu.s1_no_device
        self.tlb_hit = mmu.tlb_hit
        self.s1c_hit = mmu.s1c_hit
        self.s1c_way_hit = mmu.s1c_way_hit
        self.s1c_way_device = mmu.s1c_way_device
        self.out_fault = mmu.o_iss_out_fault
        self.out_mmio = mmu.o_iss_out_is_mmio
        self.out_store = mmu.o_iss_out_needs_sq
        self.address = hart.cpu_uncached_addr_xlen
        self.read = hart.uncached_read_enable
        self.read_cap = hart.uncached_read_cap
        self.write = hart.uncached_write_strb
        self.write_cap = hart.uncached_write_cap
        self.counts: Counter[str] = Counter()

    def clear(self) -> None:
        """Start the counts of a new run."""
        self.counts.clear()

    async def run(self) -> None:
        """Sample every cycle; S2 holds the result a cycle after S1 resolves."""
        resolved = False
        while True:
            await FallingEdge(self.clk)
            if not int(self.rst_n.value):
                resolved = False
                continue
            if resolved and int(self.out_fault.value):
                kind = "store" if int(self.out_store.value) else "load"
                self.counts[f"refused_{kind}"] += 1
                if int(self.out_mmio.value):
                    self.counts["refused_as_device"] += 1
            resolved = bool(
                int(self.s1_valid.value)
                and int(self.s1_move.value)
                and int(self.s1_no_device.value)
                and not int(self.tlb_hit.value) & 1
                and int(self.s1c_hit.value)
                and int(self.s1c_way_hit.value) & int(self.s1c_way_device.value)
            )
            capability = (int(self.read.value) and int(self.read_cap.value)) or (
                int(self.write.value) and int(self.write_cap.value)
            )
            if capability and int(self.address.value) >> 30 == DEVICE_QUADRANT:
                self.counts["device_requests"] += 1

    def verify(self, log: Any, run_number: int) -> None:
        """Log this run's counts and check them."""
        names = (
            "refused_load",
            "refused_store",
            "refused_as_device",
            "device_requests",
        )
        summary = " ".join(f"{name}={self.counts[name]}" for name in names)
        log.info(f"CAP_DEVICE_WATCH run {run_number}: {summary}")
        assert self.counts["refused_load"] and self.counts["refused_store"], (
            f"the S1 cache did not refuse both a load and a store: {summary}"
        )
        assert not self.counts["refused_as_device"], summary
        assert not self.counts["device_requests"], summary
