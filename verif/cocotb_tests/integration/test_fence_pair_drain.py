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

"""Retire FENCE and FENCE.I behind a borrowed two-sector grant on cpu_top."""

from typing import Any

import cocotb

from cocotb_tests.cache.fence_pair import (
    NEW,
    OLD,
    UPPER,
    X,
    Z,
    PairTrace,
    backing,
    check_word,
    check_words,
    val,
)
from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import addi, load, pointers, store
from config import RVY

FENCE_RW = 0x0330000F
FENCE_I = 0x0000100F
SERIAL_WAIT_SQ = 1
SERIAL_FENCE_I_SYNC = 6
DMA_ID = 3


def program(s: System, fence: int) -> int:
    """Preload all SD operands and leave the lower sector absent until the pair."""
    code = literal(4, X) + literal(5, OLD) + [addi(6, 0, 0x77)]
    code += literal(8, NEW) + [addi(8 + j, 8, j) for j in range(1, 8)]
    code += pointers(4)
    code += [store(5, 4, 32, 3), FENCE_RW]
    # Give the old acquisition time to release and Z time to miss. Place
    # the fence at offset 48 in a 64-byte block so that a younger LD
    # does not get a demand to X ahead of the eight SDs.
    nop = addi(0, 0, 0)
    code += [nop] * (111 - len(code))
    code += [store(6, 4, Z - X, 3)] + [nop] * 47
    # The eight SDs must fill both sectors within the L1D's pair window. The
    # memory station issues its lowest ready entry, not its oldest, so a younger
    # LD can hold up an SD; which SDs depends on where the fetch gaps fall. The
    # two instructions of pointers() move the gaps (an AUIPC and an ADD in their
    # place do the same without RVY) and too many SDs are then held up. With RVY
    # a chain of DIVUs (x25 = 0) in place of the last NOPs therefore holds the
    # first SD's retirement and the LDs' base (YADD x26, x4, x25) until every SD
    # has issued.
    base = 26 if RVY else 4
    divu = (1 << 25) | (6 << 20) | (25 << 15) | (5 << 12) | (25 << 7) | 0x33
    yadd = (3 << 25) | (25 << 20) | (4 << 15) | (26 << 7) | 0x7B
    code += [addi(25, 0, 0)] + [divu] * 3 + [yadd] if RVY else [nop] * 5
    code += [store(8 + j, 4, 8 * j, 3) for j in range(8)]
    fence_pc = s.boot + 4 * len(code)
    code += [fence] + [load(16 + j, base, 8 * j, 3) for j in range(8)]
    code += [addi(24, 0, 1), 0x0000006F]
    s.program(code)
    for block in (X, Z & -64):
        for i, byte in enumerate(backing(block).to_bytes(64, "little")):
            s.memory[block + i] = byte
    return fence_pc


class HartTrace(PairTrace):
    """Check the serializer at decision time and both ROB retirement lanes."""

    def __init__(self, s: System, pc: int, fence: int, reader: bool) -> None:
        """Keep the setup fence separate from the fence under test."""
        d = s.dut
        super().__init__(
            d,
            d.hart.gen_coherent_tier.hart_cache.l1d,
            d.cluster_memory.gen_coherent_tier.home,
            reader,
            DMA_ID,
        )
        self.system = s
        self.rob = d.hart.cpu_inst.u_tomasulo.u_rob
        self.z_id: int | None = None
        self.pc = pc
        self.sync = fence == FENCE_I
        self.loads = 0
        self.log.info("fence PC=%#x marker PC=%#x FENCE.I=%s", pc, pc + 36, self.sync)

    def before_edge(self) -> None:
        """Catch premature retirement throughout setup, drain and sync."""
        s, rob = self.system, self.rob
        ser = rob.rob_serializer_inst
        state = val(ser.serial_state)
        head = val(rob.head_pc) if val(rob.head_valid) else 0
        empty = val(ser.i_sq_committed_empty)
        commit = val(rob.o_commit_valid_raw)
        req, done = val(ser.o_fence_i_sync_req), val(ser.i_fence_i_sync_done)
        self.cycle = s.cycle
        d = s.dut
        if (
            val(d.o_axi_arvalid)
            and val(d.i_axi_arready)
            and val(d.o_axi_araddr) == Z & -64
        ):
            self.z_id = val(d.o_axi_arid)
            self.event("Z read", f"AXI id={self.z_id}")
        if (
            self.z_id is not None
            and val(d.i_axi_rvalid)
            and val(d.o_axi_rready)
            and val(d.i_axi_rid) == self.z_id
        ):
            assert val(d.i_axi_rdata) == backing(Z & -64) and not val(d.i_axi_rresp)
            self.event("Z return", f"AXI id={self.z_id}")
            self.z_id = None
        if val(d.i_coherent_req_valid) and val(d.o_coherent_req_ready):
            assert self.reader and val(d.i_coherent_req_id) == DMA_ID
            self.event("agent")
        self.observe(
            s.cycle,
            f"head={head:#x} state={state} commit={commit} "
            f"i_sq_committed_empty={empty} sync={req}/{done}",
        )
        drained = (
            self.events.get("upper", self.cycle) < self.cycle
            and not val(self.cache.o_pending_store)
            and empty
        )
        if head == self.pc:
            assert val(ser.head_is_fence_i if self.sync else ser.head_is_fence)
            if (
                state == SERIAL_WAIT_SQ
                and val(self.cache.twin_owed)
                and "head waiting" not in self.events
            ):
                assert not empty and val(ser.o_commit_stall)
                self.event("head waiting", f"pc={head:#x}")
            if commit:
                assert drained, "fence committed before both installations and SQ drain"
                assert not self.sync or req and done
                assert val(ser.o_native_fence_commit_event) == self.sync
        assert req == (state == SERIAL_FENCE_I_SYNC)
        if req or val(ser.serial_state_next) == SERIAL_FENCE_I_SYNC:
            assert self.sync and head == self.pc and drained, (
                "unexpected or early FENCE.I sync"
            )
        if req and "sync" not in self.events:
            self.event("sync")
        if req and done and "sync done" not in self.events:
            self.event("sync done")
        # FENCE.I flushes the registered observation bus. Use the raw ROB
        # retirement strobes with the PCs and values that drive o_commit_comb.
        for valid, pc, value in (
            (commit, head, val(rob.head_value_eff)),
            (
                val(rob.o_commit_2_valid_raw),
                val(rob.head_next_pc),
                val(rob.head_next_value_eff),
            ),
        ):
            if not valid:
                continue
            if pc == self.pc:
                assert head == self.pc and drained
                assert "head waiting" in self.events
                assert not self.sync or "sync done" in self.events
                self.event("retired", f"pc={pc:#x}")
            elif self.pc < pc <= self.pc + 32:
                assert "retired" in self.events and pc == self.pc + 4 * (self.loads + 1)
                check_word(X + 8 * self.loads, value)
                self.log.info(
                    "cycle %d retired LD pc=%#x data=%#x", self.cycle, pc, value
                )
                self.loads += 1
            elif pc == self.pc + 36:
                assert self.loads == 8 and value == 1
                self.event("marker", f"pc={pc:#x}")


async def run(dut: Any, fence: int, reader: bool) -> None:
    """Hold only Z's tagged AXI read, leaving fetch and coherent DMA live."""
    s = System(dut)
    s.fast_axi = True
    pc = program(s, fence)
    await s.reset()
    await s.start_with_memory()
    trace = HartTrace(s, pc, fence, reader)
    s.before_edge = trace.before_edge
    dut.i_coherent_req_addr.value = UPPER
    dut.i_coherent_req_id.value = DMA_ID
    dut.i_coherent_req_write.value = 0
    dut.i_coherent_req_wstrb.value = 0
    held = None
    quiet = 0
    while s.cycle < 32768:
        await s.step()
        if trace.events.get("Z read") == s.cycle:
            # System queues the accepted AR at the end of this very step.
            held = s.reads.pop()
            assert held[1] == trace.z_id
        if s.coherent_requests:
            dut.i_coherent_req_valid.value = 0
            assert s.coherent_requests == [(DMA_ID, UPPER)]
        elif reader and "X G" in trace.events:
            dut.i_coherent_req_valid.value = 1
        if trace.release_due() and held:
            s.reads.append((s.cycle + 1, *held[1:]))
            held = None
        assert len(s.coherent_responses) <= int(reader)
        if s.coherent_responses and "DMA data" not in trace.events:
            trace.event("DMA data")
            ident, data, error = s.coherent_responses[0]
            assert ident == DMA_ID and not error
            check_words(UPPER, data)
        if trace.check_drain(not reader or "DMA data" in trace.events):
            if "marker" in trace.events:
                quiet += 1
                if quiet > 32:
                    return
            elif s.cycle - trace.events["drained"] >= 2048:
                trace.timeout("sync, retirement or marker stalled")
    trace.timeout("run limit")


@cocotb.test()
async def fence_pair_drain(dut: Any) -> None:
    """FENCE RW,RW waits for both installations and committed-store drain."""
    for reader in (False, True):
        await run(dut, FENCE_RW, reader)


@cocotb.test()
async def fence_i_pair_drain(dut: Any) -> None:
    """FENCE.I starts sync after drain and retires only once sync completes."""
    for reader in (False, True):
        await run(dut, FENCE_I, reader)
