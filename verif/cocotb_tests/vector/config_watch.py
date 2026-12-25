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

"""Observe vector configuration across slot 5 contention and branch recovery."""

from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge

from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.dispatch.dispatch_interface import unpack_rob_alloc_req
from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import unpack_fu_complete


class ConfigWatch:
    """Follow the older slot 5 completion and the younger result held in its shim."""

    GATE_NAMES = ("cfg_a", "cfg_branch", "cfg_b", "cfg_target")

    def __init__(self, dut: Any, symbols: dict[str, tuple[int, int]]) -> None:
        """Locate the two configurations in the linked program."""
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.a, self.branch, self.b, self.target = (
            symbols[n][0] for n in self.GATE_NAMES
        )
        self.vl = (
            len(self.cpu.gen_vector_unit.u_vec_unit.u_engine.u_crypto_exec.o_wdata)
            // 16
        )
        self.clear()

    def clear(self) -> None:
        """Discard measurements and coverage from the previous boot."""
        self.denied: list[tuple[int, int]] = []
        self.held = 0
        self.grant = 0
        self.killed = 0
        self.broadcast = 0
        self.retired = 0
        self.installed = 0
        self.reuse = 0

    async def run(self) -> None:
        """Follow the two tags from allocation through selective recovery."""
        c = self.cpu
        fetch = c.if_stage_inst
        t = c.u_tomasulo
        r = t.u_rob
        branch_word = self.branch & ~3
        rob_depth = 1 << len(r.tail_idx)
        branch_tag = rob_depth - 1
        older_tag = branch_tag - 1
        wrap_tags = {self.a: older_tag, self.branch: branch_tag, self.b: 0}
        alloc_ports = (
            (r.alloc_en, c.rob_alloc_req, r.tail_idx),
            (r.alloc_en_2, c.rob_alloc_req_2, r.tail_idx_2),
        )
        allocated: dict[int, int] = {}
        cycle = 0
        tage_masked = False
        while True:
            await FallingEdge(self.hart.i_clk)
            reset = int(self.hart.rst_self.value)
            # F1 supplies two words. Hide tagged predictions only for the
            # branch's fetch window to make random startup and retraining
            # irrelevant to the directed fall-through on slot 2.
            mask_tage = not reset and (
                branch_word - (int(fetch.f1_win_pc.value) & ~3) in (0, 4)
            )
            if mask_tage != tage_masked:
                fetch.f1_tage_cov.value = Force(0) if mask_tage else Release()
                tage_masked = mask_tage
            if reset:
                self.clear()
                allocated.clear()
                cycle = 0
                continue
            cycle += 1
            for enable, request, idx in alloc_ports:
                if not int(enable.value):
                    continue
                req = unpack_rob_alloc_req(int(request.value))
                pc = req["pc"]
                expected_tag = wrap_tags.get(pc)
                if expected_tag is None and pc != self.target:
                    continue
                tag = int(idx.value)
                if expected_tag is not None:
                    assert tag == expected_tag, (
                        f"undecided: wrong ROB placement at PC {pc:#x}: "
                        f"tag {tag}, expected {expected_tag} "
                        f"(startup count modulo {rob_depth})"
                    )
                if pc == self.branch:
                    assert not req["predicted_taken"], (
                        f"undecided: branch at PC {pc:#x} predicted taken, "
                        "expected fall-through to vsetvl"
                    )
                allocated[pc] = tag
            shim = unpack_fu_complete(int(t.vcfg_shim_out.value))
            adapter = unpack_fu_complete(int(t.vcfg_adapter_to_arbiter.value))
            grants = int(t.o_cdb_grant.value)
            b_valid = shim["valid"] and shim["tag"] == 0
            if self.held and not self.killed:
                assert b_valid, "B disappeared from the shim before recovery"
            if adapter["valid"]:
                assert (
                    adapter["tag"] == older_tag
                    and adapter["value"] == self.vl
                    and not self.grant
                )
                if grants & (1 << 5):
                    self.grant = cycle
                else:
                    assert grants.bit_count() == 2
                    self.denied.append((cycle, grants))
                    if b_valid:
                        self.held = cycle
            if int(t.u_muldiv_shim.gen_vcfg.vcfg_kill.value):
                assert b_valid and not self.killed and int(c.flush_en.value)
                assert int(c.flush_tag.value) == branch_tag
                assert allocated == wrap_tags, (
                    f"undecided: expected pre-recovery allocations {wrap_tags}, "
                    f"observed {allocated}"
                )
                self.killed = cycle
            for lane in (t.cdb_bus_qualified, t.cdb_bus_2_qualified):
                msg = unpack_cdb_broadcast(int(lane.value))
                if msg.valid and msg.fu_type == 5:
                    assert not self.broadcast and cycle == self.grant + 1
                    assert (
                        msg.tag == older_tag
                        and msg.value == self.vl
                        and not msg.exception
                    )
                    self.broadcast = cycle
            for valid, address, result, idx in (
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
                assert pc != self.b
                if pc == self.a:
                    assert (
                        not self.retired
                        and self.broadcast
                        and int(idx.value) == older_tag
                    )
                    assert int(result.value) == self.vl
                    self.retired = cycle
                if pc == self.target:
                    assert allocated[pc] == int(idx.value) == 0 and self.killed
                    self.reuse = cycle
            # vcfg_commit_t carries valid, vill, vtype, written, bs, altfmt_a,
            # altfmt_b, keep, vlmax and vl.
            record = int(t.o_vcfg_commit.value)
            if record >> 46:
                assert not self.installed and cycle == self.retired + 1
                assert record == (1 << 46) | (8 << 37) | (self.vl << 16) | self.vl
                self.installed = cycle

    def verify(self) -> None:
        """Require actual two-lane contention with B in the shim across wrap."""
        cocotb.log.info(
            "slot 5 denied (clock, grants)=%s B held=%d A granted=%d B killed=%d A broadcast=%d retired=%d CSR=%d scalar reuse=%d",
            self.denied,
            self.held,
            self.grant,
            self.killed,
            self.broadcast,
            self.retired,
            self.installed,
            self.reuse,
        )
        assert self.held and self.held < self.killed, (
            "undecided: missing slot 5 contention or wrapped shim kill"
        )
        assert (
            self.grant
            and self.broadcast
            and self.retired
            and self.installed
            and self.reuse
        )
