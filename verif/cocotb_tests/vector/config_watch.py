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
from cocotb.triggers import FallingEdge

from cocotb_tests.tomasulo.fu_shims.fp_shim_interface import unpack_fu_complete
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast


class ConfigWatch:
    """Follow the older slot 5 completion and the younger result held in its shim."""

    GATE_NAMES = ("cfg_a", "cfg_b", "cfg_target")

    def __init__(self, dut: Any, symbols: dict[str, tuple[int, int]]) -> None:
        """Locate the two configurations in the linked program."""
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = self.hart.cpu_inst
        self.a, self.b, self.target = (symbols[n][0] for n in self.GATE_NAMES)
        self.vl = (
            len(self.cpu.gen_vector_unit.u_vec_unit.u_engine.u_crypto_exec.o_wdata)
            // 16
        )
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
        t = c.u_tomasulo
        r = t.u_rob
        branch = (1 << len(r.tail_idx)) - 1
        older = branch - 1
        allocated: dict[int, int] = {}
        cycle = 0
        while True:
            await FallingEdge(self.hart.i_clk)
            if int(self.hart.rst_self.value):
                continue
            cycle += 1
            if int(r.alloc_en.value):
                pc = int(c.dbg_rob_alloc_pc.value)
                if pc in (self.a, self.b, self.target):
                    allocated[pc] = int(r.tail_idx.value)
            shim = unpack_fu_complete(int(t.vcfg_shim_out.value))
            adapter = unpack_fu_complete(int(t.vcfg_adapter_to_arbiter.value))
            grants = int(t.o_cdb_grant.value)
            b_valid = shim["valid"] and shim["tag"] == 0
            if self.held and not self.killed:
                assert b_valid, "B disappeared from the shim before recovery"
            if adapter["valid"]:
                assert (
                    adapter["tag"] == older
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
                assert int(c.flush_tag.value) == branch
                assert allocated == {self.a: older, self.b: 0}, (
                    f"undecided: wrong ROB placement {allocated}"
                )
                self.killed = cycle
            for lane in (t.cdb_bus_qualified, t.cdb_bus_2_qualified):
                msg = unpack_cdb_broadcast(int(lane.value))
                if msg.valid and msg.fu_type == 5:
                    assert not self.broadcast and cycle == self.grant + 1
                    assert (
                        msg.tag == older and msg.value == self.vl and not msg.exception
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
                        not self.retired and self.broadcast and int(idx.value) == older
                    )
                    assert int(result.value) == self.vl
                    self.retired = cycle
                if pc == self.target:
                    assert allocated[pc] == int(idx.value) == 0 and self.killed
                    self.reuse = cycle
            # vcfg_commit_t carries valid, vill, vtype, keep, vlmax and vl.
            record = int(t.o_vcfg_commit.value)
            if record >> 42:
                assert not self.installed and cycle == self.retired + 1
                assert record == (1 << 42) | (8 << 33) | (self.vl << 16) | self.vl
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
