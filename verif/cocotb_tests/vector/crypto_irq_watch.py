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

"""Gate younger ECALLs and require traps during both SHA element widths."""

import os
from collections import Counter
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge


class CryptoIrqWatch:
    """Coordinate WFI gates and check accepted traps while crypto executes."""

    GATE_NAMES = ("crypto_ecall_ms", "crypto_ecall_ch", "crypto_ecall_cl")
    # WFI, crypto, four full-width NOPs, then ECALL.
    ECALL_OFFSET = 24
    GATE_CYCLES = 8192

    def __init__(self, dut: Any, symbols: dict[str, tuple[int, int]]) -> None:
        """Resolve the core, the linked WFI gates and crypto transfer state."""
        self.platform = dut.cpu_and_memory_subsystem
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.crypto = self.cpu.gen_vector_unit.u_vec_unit.u_engine.u_crypto_exec
        self.vlen = len(self.crypto.o_wdata)
        self.hits: Counter[tuple[int, str]] = Counter()
        self.sha256_hits: Counter[tuple[int, str]] = Counter()
        self.rob = self.cpu.u_tomasulo.u_rob
        assert all(name in symbols for name in self.GATE_NAMES), (
            "missing crypto ECALL gates"
        )
        self.gates = {
            symbols[name][0]: f6
            for name, f6 in zip(self.GATE_NAMES, (0x2D, 0x2E, 0x2F))
        }
        self.gate_hits: Counter[tuple[int, int]] = Counter()
        self.active_gate: tuple[int, int] | None = None
        self.waking = False
        self.gate_cycles = 0

    def _gate_exception(self) -> None:
        """Wake an older WFI only after its younger ECALL completed exceptionally."""
        cpu, rob = self.cpu, self.rob
        if self.active_gate is None and not int(cpu.rob_head_is_wfi.value):
            return
        head_pc = int(cpu.rob_trap_pc.value)
        if (
            self.active_gate is None
            and int(cpu.head_valid.value)
            and head_pc in self.gates
        ):
            assert int(cpu.rob_head_is_wfi.value), "crypto ECALL gate is not WFI"
            assert not int(cpu.csr_mstatus_mie_direct.value), (
                "WFI gate must mask interrupt traps"
            )
            assert not int(cpu.interrupt_pending.value), "crypto ECALL gate woke early"
            self.gate_cycles += 1
            assert self.gate_cycles <= self.GATE_CYCLES, (
                f"younger ECALL did not complete exceptionally behind WFI: head={int(rob.head_idx.value)} "
                f"next_pc={int(rob.head_next_pc.value):#x} valid={int(rob.rob_valid.value):#x} "
                f"done={int(rob.rob_done.value):#x} exception={int(rob.rob_exception.value):#x}"
            )
            head = int(rob.head_idx.value)
            depth = len(rob.rob_valid)
            distance = self.ECALL_OFFSET // 4
            slot = (head + distance) % depth
            queued = sum(
                1 << ((head + offset) % depth) for offset in range(1, distance + 1)
            )
            # OP-VE gets its scalar/legality completion only at the ROB head.
            # Require its allocation, and complete only the younger scalars.
            scalar_mask = queued & ~(1 << ((head + 1) % depth))
            valid = int(rob.rob_valid.value)
            done = int(rob.rob_done.value)
            if (
                int(rob.head_next_valid.value)
                and int(rob.head_next_pc.value) == head_pc + 4
                and valid & queued == queued
                and done & scalar_mask == scalar_mask
                and int(rob.rob_exception.value) & (1 << slot)
            ):
                assert not int(self.crypto.state.value), (
                    "older crypto operation survived the gate drain"
                )
                assert int(cpu.sq_committed_empty.value) and int(
                    cpu.vec_vmem_quiet.value
                ), "crypto ECALL gate did not drain older memory operations"
                self.active_gate = (head_pc, self.gates[head_pc])
                self.platform.cpu_interrupts.value = Force(0b001)
                self.waking = True
                self.gate_cycles = 0
        if self.active_gate is None:
            return
        self.gate_cycles += 1
        assert self.gate_cycles <= self.GATE_CYCLES, (
            "gated ECALL was not accepted after waking WFI"
        )
        gate_pc, f6 = self.active_gate
        if self.waking and head_pc != gate_pc:
            self.platform.cpu_interrupts.value = Release()
            self.waking = False
        if (
            int(cpu.trap_taken.value)
            and int(cpu.trap_pc_internal.value) == gate_pc + self.ECALL_OFFSET
        ):
            assert int(cpu.trap_cause_internal.value) == 11, (
                "gated ECALL took the wrong exception"
            )
            state = int(self.crypto.state.value)
            insn = int(self.crypto.insn_q.value)
            sew = int(self.crypto.sew_q.value)
            assert (
                state and insn & 0x7F == 0x77 and insn >> 26 == f6 and sew in (2, 3)
            ), "gated ECALL missed its active crypto instruction"
            self.gate_hits[f6, sew] += 1
            cocotb.log.info(
                "Crypto ECALL gate funct6=%#x sew=%d state=%d", f6, sew, state
            )
            self.active_gate = None
            self.gate_cycles = 0

    async def run(self) -> None:
        """Wake prepared ECALL gates and sample accepted trap controls."""
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.rst_self.value):
                self.hits.clear()
                self.sha256_hits.clear()
                self.gate_hits.clear()
                if self.waking:
                    self.platform.cpu_interrupts.value = Release()
                self.active_gate = None
                self.waking = False
                self.gate_cycles = 0
                continue
            self._gate_exception()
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

    @staticmethod
    def expected_sha_cases() -> set[tuple[int, int]]:
        """Return (funct6, sew) pairs enabled by FROST_CRYPTO_IRQ_CASE_MASK."""
        mask = int(os.environ.get("FROST_CRYPTO_IRQ_CASE_MASK", "0x1ff"), 0)
        if not 0 < mask <= 0x1FF:
            raise ValueError(f"invalid FROST_CRYPTO_IRQ_CASE_MASK: {mask:#x}")
        cases: set[tuple[int, int]] = set()
        for bit, case in (
            (3, (0x2D, 3)),
            (4, (0x2E, 3)),
            (5, (0x2F, 3)),
            (6, (0x2D, 2)),
            (7, (0x2E, 2)),
            (8, (0x2F, 2)),
        ):
            if mask & (1 << bit):
                cases.add(case)
        return cases

    def verify(self) -> None:
        """Reject a passing architectural test if the required traps were absent."""
        cocotb.log.info(
            "Crypto trap events VLEN=%d: %s", self.vlen, sorted(self.hits.items())
        )
        cocotb.log.info(
            "SHA-256 trap events VLEN=%d: %s",
            self.vlen,
            sorted(self.sha256_hits.items()),
        )
        expected = self.expected_sha_cases()
        for f6 in (0x2D, 0x2E, 0x2F):
            for sew in (2, 3):
                want = 1 if (f6, sew) in expected else 0
                assert self.gate_hits[f6, sew] == want, (
                    f"unexpected gated ECALL count funct6={f6:#x} sew={sew} "
                    f"(want {want}): {self.gate_hits}"
                )
        assert self.active_gate is None and not self.waking, (
            "crypto ECALL gate did not finish"
        )
        if os.environ.get("FROST_CRYPTO_IRQ_GATES_ONLY") == "1":
            return
        events: tuple[str, ...] = ("interrupt", "exception", "flush")
        if self.vlen == 128:
            events += ("read_gap", "write_gap")
        for f6 in (0x2D, 0x2E, 0x2F):
            if (f6, 3) not in expected:
                continue
            for event in events:
                assert self.hits[f6, event], (
                    f"SHA funct6={f6:#x} missed {event}: {self.hits}"
                )
        for f6 in (0x2D, 0x2E, 0x2F):
            if (f6, 2) not in expected:
                continue
            for event in ("interrupt", "exception", "flush"):
                assert self.sha256_hits[f6, event], (
                    f"SHA-256 funct6={f6:#x} missed {event}: {self.sha256_hits}"
                )
