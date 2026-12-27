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

"""Check vector crypto traps at ECALL gates, during execution and under CDB contention."""

import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, RisingEdge

from .vector_options import matrix_profile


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
        read_gaps = 0
        write_gap = False
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.rst_self.value):
                read_gaps = 0
                write_gap = False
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
            # The split reader advances word_q after each address.
            # Delay its high-half interval by the two VRF stages to
            # observe the gap between actual captures. Each pair of
            # write strobes opens and closes the corresponding write gap.
            read_gap = bool(read_gaps & 2)
            high_pending = write_gap
            if self.vlen == 128 and state and sew == 3:
                read_gaps = (read_gaps & 1) << 1 | int(
                    int(self.crypto.word_q.value) == 2
                )
                if self.crypto.o_we.value:
                    write_gap = not write_gap
            else:
                read_gaps = 0
                write_gap = False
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
                if sew == 3 and read_gap:
                    self.hits[f6, "read_gap"] += 1
                if sew == 3 and high_pending:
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


@dataclass
class GrantTrial:
    """Keep speculative attempts separate from the one retired operation."""

    phase: str
    start: int
    tag: int
    denied: int = 0
    grant: int = 0
    registered: int = 0
    winner: int = -1
    last_grant: int = 0
    last_registered: int = 0
    irq: int = 0
    trap: int = 0
    mepc: int = 0
    commit: int = 0
    insertion: int = 0
    pops: int = 0
    reused: bool = False
    wrapped: bool = False
    masks: list[int] = field(default_factory=list)
    writes: list[int] = field(default_factory=list)
    stores: dict[int, int] = field(default_factory=dict)
    reads: dict[int, int] = field(default_factory=dict)


class GrantWatch:
    """Time MTIP from real slot 6 competition and score the handler and restart."""

    GATE_NAMES = ("grant_op", "grant_handler")
    SWEEP = (
        "deny",
        "grant",
        "registered",
        "request",
        "retire",
        "commit",
        "write",
        "last",
    )
    PHASES = ("warm", "warm", "measure") + SWEEP * 2

    def __init__(self, dut: Any, symbols: dict[str, tuple[int, int]]) -> None:
        """Use the group models with the program's v16, v8 and v24 images."""
        from cocotb_tests.vector.test_vec_ghash_group import zvkg
        from cocotb_tests.vector.test_vec_sha2_group import model as sha, pack

        self.platform = dut.cpu_and_memory_subsystem
        self.hart = self.platform.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.vec = self.cpu.gen_vector_unit.u_vec_unit
        self.crypto = self.vec.u_engine.u_crypto_exec
        self.vlen = len(self.crypto.o_wdata)
        self.pc, self.handler = (symbols[n][0] for n in self.GATE_NAMES)
        f6 = int(os.environ["FROST_CRYPTO_IRQ_GRANT"])
        self.word = (f6 << 26) | 0x028C2877
        self.sew = 32 if f6 == 0x2C else 64
        self.old = pack([5] * 4, self.sew)
        if self.sew == 32:
            self.result = zvkg(
                self.old, pack([3] * 4, 32), pack(list(range(4)), 32), False
            )
        else:
            op = {0x2D: "MS", 0x2E: "CH", 0x2F: "CL"}[f6]
            self.result = pack(sha(op, 64, [5] * 4, [3] * 4, list(range(4))), 64)
        self.trial: GrantTrial | None
        self.clear()

    def clear(self) -> None:
        """Restart the sweep and measure its timing on the new boot."""
        self.index = 0
        self.delay = 0
        self.write_delay = 0
        self.trial = None

    def check(self, q: GrantTrial) -> None:
        """Verify each committed write and consumer, including the split high half."""
        cocotb.log.info(
            "slot 6 pc=%#x VLEN=%d %s tag=%d X_OUT=%d denials=%d grant=%d CDB=%d "
            "MTIP=%d trap=%d mepc=%#x winner=%d commit=%d VIQ=%d writes=%s enables=%s read=%#x reused=%s",
            self.pc,
            self.vlen,
            q.phase,
            q.tag,
            q.start,
            q.denied,
            q.grant,
            q.registered,
            q.irq,
            q.trap,
            q.mepc,
            q.winner,
            q.commit,
            q.insertion,
            q.writes,
            q.masks,
            q.reads.get(self.pc + 4, 0),
            q.reused,
        )
        assert q.irq and q.trap and q.mepc in (self.pc, self.pc + 4, self.pc + 8)
        assert q.commit and q.pops == 1
        assert q.reused and q.wrapped, f"undecided: no tag reuse after commit {q}"
        image = self.old if q.mepc == self.pc else self.result
        assert (q.commit < q.trap) == (q.mepc > self.pc)
        assert q.stores == {0x81000000: self.result, 0x81000040: image}
        assert len(q.writes) == (2 if self.vlen == 128 and self.sew == 64 else 1)

        def scalar(value: int) -> int:
            mask = (1 << self.sew) - 1
            sign = 1 << (self.sew - 1)
            return (((value & mask) ^ sign) - sign) & ((1 << 64) - 1)

        assert q.reads[self.pc + 4] == scalar(self.result)
        vt = matrix_profile(self.vlen).expected_vtype(25 if self.sew == 64 else 17)
        values = [q.mepc, 4, vt, 0, scalar(image)]
        if self.vlen == 128 and self.sew == 64:
            values.append(scalar(image >> 128))
        assert [
            q.reads[self.handler + 16 + 4 * i] for i in range(len(values))
        ] == values
        if q.phase == "measure":
            self.delay = q.grant - q.start
            self.write_delay = q.writes[0] - q.grant
        if q.phase in self.SWEEP:
            assert q.denied > 0, f"undecided: no contested X_OUT {q}"
            assert q.trap == q.irq + 2, f"undecided: unexpected trap timing {q}"
            if q.phase == "deny":
                assert q.denied >= 3, f"undecided: trap missed denial {q}"
            elif q.phase == "grant":
                assert q.grant == q.trap, f"undecided: trap missed grant {q}"
            elif q.phase == "registered":
                assert q.registered == q.trap, (
                    f"undecided: trap missed registered result {q}"
                )
            elif q.phase == "request":
                assert q.irq == q.grant
            elif q.phase == "retire":
                assert q.irq == q.commit
            elif q.phase == "commit":
                assert q.irq == q.commit + 1
            elif q.phase == "write":
                assert q.trap == q.writes[0], f"undecided: missed first write {q}"
            else:
                assert q.irq == q.writes[0], f"undecided: MTIP missed write {q}"
                if len(q.writes) > 1:
                    assert q.trap == q.writes[-1], f"undecided: missed high write {q}"

    def inject(self, q: GrantTrial, now: int) -> bool:
        """MTIP is latched and armed before it is accepted two clocks later."""
        if q.irq:
            return False
        if q.phase == "deny":
            return True
        if q.phase in ("grant", "registered"):
            return now == q.start + self.delay - (2 if q.phase == "grant" else 1)
        if not q.grant:
            return False
        offset = {
            "request": 0,
            "retire": 1,
            "commit": 2,
            "write": self.write_delay - 2,
            "last": self.write_delay,
        }
        return now == q.grant + offset.get(q.phase, 4)

    def observe(self, q: GrantTrial, now: int) -> None:
        """Observe actual pre-edge handshakes on both retirement and write ports."""
        c, v, crypto = self.cpu, self.vec, self.crypto
        r = c.u_tomasulo.u_rob
        if int(c.trap_taken.value):
            assert (
                q.irq
                and not q.trap
                and int(c.trap_cause_internal.value) == (1 << 63) | 7
            )
            q.trap = now
            q.mepc = int(c.trap_pc_internal.value)
            if not q.commit:
                # Preserve the sweep's original timestamps, but discard the
                # squashed attempt's ownership of a current or pending result.
                q.last_grant = 0
                q.last_registered = 0
        for valid, address, result, tag in (
            (c.dbg_commit_valid, c.dbg_commit_pc, c.dbg_commit_value, r.head_idx),
            (
                c.dbg_commit_2_valid,
                c.dbg_commit_2_pc,
                c.dbg_commit_2_value,
                r.head_next_idx,
            ),
        ):
            if not int(valid.value):
                continue
            pc = int(address.value)
            if pc == self.pc:
                assert not q.commit, "crypto operation committed twice"
                assert q.last_registered, (
                    "crypto commit has no registered completion for the current attempt"
                )
                assert int(tag.value) == q.winner
                q.commit = now
            elif q.commit:
                q.reused |= int(tag.value) == q.tag
                q.wrapped |= int(tag.value) == q.winner
            if pc == self.pc + 4 or self.handler + 16 <= pc <= self.handler + 36:
                assert pc not in q.reads
                q.reads[pc] = int(result.value)
        if q.commit and now == q.commit + 1:
            assert (
                int(v.varith_commit_only.value)
                and int(v.i_commit_tag.value) == q.winner
            )
        if q.commit and now == q.commit + 2:
            assert int(v.push.value)
            q.insertion = now
        if int(v.pop.value) and int(v.e_insn.value) == self.word:
            assert q.commit
            q.pops += 1
        if int(crypto.o_we.value):
            assert q.commit and q.pops == 1
            offset = len(q.writes) * self.vlen
            width = min(self.vlen, self.sew * 4)
            assert int(crypto.o_waddr.value) == 16 + len(q.writes)
            assert int(crypto.o_wbe.value) == (1 << (width // 8)) - 1
            assert int(crypto.o_wdata.value) & (
                (1 << width) - 1
            ) == self.result >> offset & ((1 << width) - 1)
            q.masks.append(int(crypto.o_wbe.value))
            q.writes.append(now)
        if int(v.o_lc_req_valid.value) and int(v.i_lc_req_ready.value):
            addr = int(v.o_lc_req_addr.value)
            assert addr not in q.stores and int(v.o_lc_req_write.value)
            assert int(v.o_lc_req_mask.value) == (1 << (self.sew // 2)) - 1
            q.stores[addr] = int(v.o_lc_req_data.value) & ((1 << (self.sew * 4)) - 1)

    async def run(self) -> None:
        """Keep the timer asserted through the accepting edge, including on replay."""
        from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import (
            unpack_cdb_broadcast,
        )

        c, v = self.cpu, self.vec
        t = c.u_tomasulo
        now = 0
        forced = False
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.rst_self.value):
                if forced:
                    self.platform.cpu_interrupts.value = Release()
                    forced = False
                self.clear()
                now = 0
                continue
            now += 1
            q = self.trial
            if int(v.xs.value) == 3:  # X_OUT, held until grant or flush
                assert (
                    int(v.xi.value) == self.word
                    and int(t.u_rob.head_pc.value) == self.pc
                )
                tag = int(v.vtox_tag_q.value)
                if q is None or q.commit:
                    if q:
                        self.check(q)
                    q = GrantTrial(self.PHASES[self.index], now, tag)
                    self.trial = q
                    self.index += 1
                if int(v.i_grant.value):
                    q.winner = tag
                    q.last_grant = now
                    q.last_registered = 0
                if not q.trap:
                    assert tag == q.tag
                    grants = int(t.o_cdb_grant.value)
                    if int(v.i_grant.value):
                        assert grants & 64
                        q.grant = now
                    else:
                        assert grants.bit_count() == 2 and not grants & 64
                        q.denied += 1
            if not q:
                continue
            if q.last_grant and now == q.last_grant + 1:
                for lane in (t.cdb_bus_qualified, t.cdb_bus_2_qualified):
                    msg = unpack_cdb_broadcast(int(lane.value))
                    if msg.valid and msg.fu_type == 6 and msg.tag == q.winner:
                        assert not msg.exception and msg.value == self.word
                        q.last_registered = now
                        if q.last_grant == q.grant:
                            q.registered = now
            self.observe(q, now)
            if self.inject(q, now):
                self.platform.cpu_interrupts.value = Force(2)
                forced = True
                q.irq = now
            if q.trap == now:
                await RisingEdge(self.hart.i_clk)
                self.platform.cpu_interrupts.value = Release()
                forced = False

    def verify(self) -> None:
        """Every directed interrupt must have executed and returned."""
        assert self.trial and self.index == len(self.PHASES)
        self.check(self.trial)
