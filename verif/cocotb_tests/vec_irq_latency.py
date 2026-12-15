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
        self.unit = self.cpu.gen_vector_unit.u_vec_unit
        self.clock = clock
        self.commit = _PackedStruct(self.cpu.rob_commit, COMMIT_FIELDS, "rob_commit")
        symbols = _load_symbol_ranges(
            ["mtrap", "vds_store_access", "vds_load_access"], app_name
        )
        self.handler = symbols["mtrap"]
        self.accesses = [
            symbols[name][0] for name in ("vds_store_access", "vds_load_access")
        ]
        self.retired: list[int] = []
        self.pushes = self.issues = self.completions = 0
        self.samples: list[dict[str, int]] = []

    def _check_pressure(self, phase: int, event: str) -> None:
        # vec_unit reserves two of eight slots for the commit pipeline.
        queued = int(self.unit.count_q.value)
        assert queued == 6 and not int(self.unit.eng_idle.value), (
            f"phase {phase} {event}: expected six queued divides and one executing, got {queued} queued"
        )
        assert self.pushes == phase * 7 and self.completions == (phase - 1) * 7, (
            phase,
            event,
            self.pushes,
            self.completions,
        )

    async def run(self) -> None:
        """Sample settled control and registered retirement once per cycle."""
        cycle = 0
        busy = False
        armed_prev = False
        sample = None
        while True:
            await FallingEdge(self.clock)
            await ReadOnly()
            if int(self.cpu.i_rst.value):
                continue
            cycle += 1
            # Only the seven divides per phase use the arithmetic queue.
            self.pushes += int(self.unit.push.value)
            if busy and int(self.unit.eng_idle.value):
                self.completions += 1
                busy = False
            if int(self.unit.pop.value):
                expected = 0x82882C57 if self.issues % 7 == 0 else 0x83882C57
                assert int(self.unit.e_insn.value) == expected
                assert self.issues == self.completions
                self.issues += 1
            if self.issues > self.completions and not int(self.unit.eng_idle.value):
                busy = True
            packet = int(self.cpu.rob_commit.value)
            pc = self.commit.field(packet, "pc")
            if self.commit.field(packet, "valid") and pc in self.accesses:
                self.retired.append(pc)
                self._check_pressure(len(self.retired), "FIFO retirement")
            armed = bool(int(self.cpu.int_take_armed.value))
            if armed and not armed_prev:
                sample = {"armed": cycle}
                self.samples.append(sample)
            armed_prev = armed
            if sample is None:
                continue
            if int(self.cpu.trap_taken.value) and "trap" not in sample:
                sample["trap"] = cycle - sample["armed"]
            if (
                "trap" in sample
                and self.commit.field(packet, "valid")
                and self.handler[0] <= pc < self.handler[1]
            ):
                if "first" not in sample:
                    self._check_pressure(len(self.samples), "handler retirement")
                    sample["first"] = cycle - sample["armed"]
                if self.commit.field(packet, "is_csr") and "csr" not in sample:
                    self._check_pressure(len(self.samples), "handler CSR retirement")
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
        assert self.retired == self.accesses, self.retired
        assert self.pushes == self.issues == self.completions == 14, (
            self.pushes,
            self.issues,
            self.completions,
        )
        assert len(self.samples) == 2, self.samples
        limit = int(os.environ.get("FROST_VEC_IRQ_LATENCY_LIMIT", "1000000"))
        for sample in self.samples:
            assert all(key in sample for key in ("trap", "first", "csr")), sample
            assert sample["trap"] == 0, sample
            assert sample["first"] <= limit and sample["csr"] <= limit, sample
