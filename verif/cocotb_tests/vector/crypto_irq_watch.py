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

"""Require traps during both SHA widths, including gaps between SHA-512 beats."""

from collections import Counter
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge


class CryptoIrqWatch:
    """Observe actual trap acceptance alongside the committed crypto executor."""

    def __init__(self, dut: Any) -> None:
        """Resolve the core and its crypto transfer state."""
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.crypto = self.cpu.gen_vector_unit.u_vec_unit.u_engine.u_crypto_exec
        self.vlen = len(self.crypto.o_wdata)
        self.hits: Counter[tuple[int, str]] = Counter()
        self.sha256_hits: Counter[tuple[int, str]] = Counter()

    async def run(self) -> None:
        """Sample the controls that will be accepted at the next rising edge."""
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.i_rst.value):
                self.hits.clear()
                self.sha256_hits.clear()
                continue
            state = int(self.crypto.state.value)
            insn = int(self.crypto.insn_q.value)
            f6 = insn >> 26
            sew = int(self.crypto.sew_q.value)
            if (
                state == 0
                or insn & 0x7F != 0x77
                or f6 not in (0x2D, 0x2E, 0x2F)
                or sew not in (2, 3)
            ):
                continue
            hits = self.hits if sew == 3 else self.sha256_hits
            if int(self.cpu.flush_all.value):
                hits[f6, "flush"] += 1
            if not int(self.cpu.trap_taken.value):
                continue
            cause = int(self.cpu.trap_cause_internal.value)
            if cause == 11:
                hits[f6, "exception"] += 1
            elif cause == (1 << 63) | 7:
                hits[f6, "interrupt"] += 1
                # word_q becomes 2 only after the first EXTRACT or WRITE.
                # ADDRESS..EXTRACT precede the second operand capture;
                # FORMAT/WRITE precede the second result write.
                if sew == 3 and int(self.crypto.word_q.value) == 2:
                    if state in (4, 5, 6, 7, 8):
                        self.hits[f6, "read_gap"] += 1
                    if state in (12, 13):
                        self.hits[f6, "write_gap"] += 1

    def verify(self) -> None:
        """Reject a passing architectural test if the required traps were absent."""
        cocotb.log.info(
            "Crypto trap events VLEN=%d: %s", self.vlen, sorted(self.hits.items())
        )
        events: tuple[str, ...] = ("interrupt", "exception", "flush")
        if self.vlen == 128:
            events += ("read_gap", "write_gap")
        for f6 in (0x2D, 0x2E, 0x2F):
            for event in events:
                assert self.hits[f6, event], (
                    f"SHA funct6={f6:#x} missed {event}: {self.hits}"
                )
        cocotb.log.info(
            "SHA-256 trap events VLEN=%d: %s",
            self.vlen,
            sorted(self.sha256_hits.items()),
        )
        for f6 in (0x2D, 0x2E, 0x2F):
            for event in ("interrupt", "exception", "flush"):
                assert self.sha256_hits[f6, event], (
                    f"SHA-256 funct6={f6:#x} missed {event}: {self.sha256_hits}"
                )
