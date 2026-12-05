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


"""Measure interrupt entry and handler retirement during queued vector work."""

import os
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.cpu_structs import COMMIT_FIELDS
from cocotb_tests.test_real_program import _PackedStruct, _load_symbol_ranges


class VectorIrqLatency:
    """Require two timer interrupts and report cycles from arming to each event."""

    def __init__(self, dut: Any, clock: Any, app_name: str | None) -> None:
        """Bind the retirement bus and the handler symbol range."""
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.clock = clock
        self.commit = _PackedStruct(self.cpu.rob_commit, COMMIT_FIELDS, "rob_commit")
        self.handler = _load_symbol_ranges(["mtrap"], app_name)["mtrap"]
        self.samples: list[dict[str, int]] = []

    async def run(self) -> None:
        """Sample settled control and registered retirement once per cycle."""
        cycle = 0
        armed_prev = False
        sample = None
        while True:
            await FallingEdge(self.clock)
            await ReadOnly()
            cycle += 1
            armed = bool(int(self.cpu.int_take_armed.value))
            if armed and not armed_prev:
                sample = {"armed": cycle}
                self.samples.append(sample)
            armed_prev = armed
            if sample is None:
                continue
            if int(self.cpu.trap_taken.value) and "trap" not in sample:
                sample["trap"] = cycle - sample["armed"]
            packet = int(self.cpu.rob_commit.value)
            pc = self.commit.field(packet, "pc")
            if (
                "trap" in sample
                and self.commit.field(packet, "valid")
                and self.handler[0] <= pc < self.handler[1]
            ):
                sample.setdefault("first", cycle - sample["armed"])
                if self.commit.field(packet, "is_csr") and "csr" not in sample:
                    sample["csr"] = cycle - sample["armed"]
                    cocotb.log.info(
                        "VEC_IRQ_LATENCY phase=%d trap=%d first=%d csr=%d",
                        len(self.samples),
                        sample["trap"],
                        sample["first"],
                        sample["csr"],
                    )

    def verify(self) -> None:
        """Require both phases and enforce the selected retirement bound."""
        assert len(self.samples) == 2, self.samples
        limit = int(os.environ.get("FROST_VEC_IRQ_LATENCY_LIMIT", "1000000"))
        for sample in self.samples:
            assert all(key in sample for key in ("trap", "first", "csr")), sample
            assert sample["trap"] == 0, sample
            assert sample["first"] <= limit and sample["csr"] <= limit, sample
