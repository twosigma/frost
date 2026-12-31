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

"""Check the walk, fill and retirement histories behind real-program verdicts.

The real-program runner creates one observer per boot and samples it at the
CPU edge. The application name selects it, including for registry aliases.
"""

from typing import Any

from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from utils.packed_structs import unpack_struct


def symbol(app: str, name: str) -> int:
    """Use the current BRAM or DDR image, including any linker relaxation."""
    from cocotb_tests import test_real_program as program

    pc = program._load_symbol_address(name, app)
    assert pc is not None, f"{app} is missing {name}"
    return pc


class BusFault:
    """Follow both sectors of the initial failed demand fill through Release."""

    LINE = 0x83000000

    def __init__(self, dut: Any) -> None:
        """Match both home ports and the trap to this boot's load pair."""
        from cocotb_tests.cache.home_order import HomeOrder, Transaction

        top = dut.cpu_and_memory_subsystem.cpu
        self.cpu = top.hart.cpu_inst
        self.home = top.cluster_memory.gen_coherent_tier.home
        self.width = len(self.home.o_mem_req_addr)
        self.order = HomeOrder(self.home, self.width)
        self.first = symbol("ptw_bus_fault_test", "bus_fault_load")
        self.requests: dict[int, Transaction] = {}
        self.reads = self.fills = 0
        self.done = False
        self.traps: list[int] = []
        self.edge = 0

    def sample(self) -> None:
        """Track the GetS pair separately from later reads of the same PTE line."""
        cpu, home = self.cpu, self.home
        self.edge += 1
        if int(cpu.trap_taken.value):
            self.traps.append(int(cpu.trap_cause_internal.value))
            if len(self.traps) == 1:
                assert int(cpu.trap_pc_internal.value) == self.first
        if self.done:
            return
        if int(cpu.csr_file_inst.satp.value):
            # Do not credit a later PTE read for an undrained load.
            assert self.traps == [5] and all(t.u for t in self.requests.values())
            self.done = True
            return
        t = self.order.sample(self.edge)
        if t and t.address & -64 == self.LINE:
            assert t.opcode == 0 and t.address not in self.requests, t
            self.requests[t.address] = t
        if int(home.array_response.value) and int(home.decision_fill.value):
            if int(home.decision_addr.value) & -64 == self.LINE:
                self.fills += 1
        if int(home.o_mem_req_valid.value) and int(home.i_mem_req_ready.value):
            if int(home.o_mem_req_addr.value) == self.LINE:
                assert not int(home.o_mem_req_write.value)
                self.reads += 1
        if int(home.i_c_valid.value) and int(home.o_c_ready.value):
            from cocotb_tests.cache.test_coherence_home import unpack

            _, _, address, status, written = unpack(
                int(home.i_c.value), (9, 6, self.width, 2, 1)
            )
            if address in self.requests:
                assert status == 2 and not written, "Failed sector installed"

    def verify(self) -> str:
        """Both GetS admissions precede either error. A join can skip array lookup."""
        assert self.traps == [5, 5, 7, 5, 7], self.traps
        assert self.done and self.reads == self.fills == 1, (self.reads, self.fills)
        assert self.requests.keys() == {self.LINE, self.LINE + 32}, self.requests
        for t in self.requests.values():
            assert t.error and t.g and t.c and t.u, t
            for peer in self.requests.values():
                assert peer.d < t.g, (peer, t)
        return "both sector errors completed and released, one load-pair trap"


class Drain:
    """Check store bytes in the L1D array before the corresponding CSR retires."""

    def __init__(self, dut: Any) -> None:
        """Resolve the two write loops and the second SUM write separately."""
        hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.cpu = hart.cpu_inst
        self.rob = self.cpu.u_tomasulo.u_rob
        self.l1d = hart.gen_coherent_tier.hart_cache.l1d
        self.base = symbol("satp_drain_test", "ddr_slots")
        self.pcs = {
            symbol("satp_drain_test", "drain_" + name): name
            for name in ("satp", "toggle", "restore")
        }
        self.waited: set[str] = set()
        self.installed: set[int] = set()
        self.updating: set[int] = set()
        self.writes = 0
        self.write = self.flush = ""

    def _installation(self) -> None:
        cache, array = self.l1d, self.l1d.array
        if int(cache.store_pop.value):
            # UpdateWait ends after the array's registered write.
            assert int(array.o_update_done.value)
            self.installed.update(self.updating)
            self.updating.clear()
        if not (int(array.i_update_valid.value) and int(array.o_update_ready.value)):
            return
        address = int(array.i_update_addr.value)
        if (
            int(array.i_update_state.value) != 3
            or not self.base <= address < self.base + 512
        ):
            return
        mask, data = int(array.i_update_mask.value), int(array.i_update_data.value)
        # A grant can include unchanged bytes of the sector. Count only
        # the two new payloads for this iteration, also for merged writes.
        pair = self.writes if self.writes < 32 else (self.writes - 32) // 2
        prefix = 0xA5A5 if self.writes < 32 else 0x5A5A
        for index in (2 * pair, 2 * pair + 1):
            offset = self.base + 8 * index - address
            if 0 <= offset < 32 and (mask >> offset) & 255 == 255:
                if (data >> (8 * offset)) & ((1 << 64) - 1) == (prefix << 48) + index:
                    self.updating.add(index)

    def sample(self) -> None:
        """Retirement, CSR write and pipeline flush occur on successive edges."""
        cpu, rob = self.cpu, self.rob
        if self.flush:
            assert int(cpu.flush_all.value) and int(cpu.flush_pipeline.value), (
                self.flush
            )
            if self.flush == "satp":
                assert int(cpu.tlb_invalidate.value) and not int(
                    cpu.csr_file_inst.satp.value
                )
        if self.write:
            assert int(cpu.csr_commit_fire.value)
            address = 0x180 if self.write == "satp" else 0x300
            assert int(cpu.csr_file_inst.i_csr_address.value) == address
        self.flush, self.write = self.write, ""
        if int(rob.o_commit_2_valid_raw.value):
            assert int(rob.head_next_pc.value) not in self.pcs
        pc = int(rob.head_pc.value)
        if int(rob.head_valid.value) and pc in self.pcs:
            kind = self.pcs[pc]
            empty = int(cpu.sq_committed_empty.value)
            if (
                not empty and int(rob.serial_state.value) == 7
            ):  # SERIAL_CSR_TRANSLATION_DRAIN
                self.waited.add(kind)
            if int(rob.o_commit_valid_raw.value):
                assert empty, f"{kind} retired with committed stores"
                n = self.writes
                expected = "satp" if n < 32 else ("restore" if n % 2 else "toggle")
                assert kind == expected, (kind, n)
                if kind == "satp":
                    assert not int(cpu.csr_file_inst.satp.value)
                if kind != "restore":
                    i = 2 * n if n < 32 else n - 32
                    assert self.installed == {i, i + 1}, (kind, i, self.installed)
                    self.installed.clear()
                self.writes += 1
                self.write = kind
        self._installation()

    def verify(self) -> str:
        """Require actual waiting on each store-following CSR kind."""
        assert self.writes == 96 and not self.write and not self.flush, self.writes
        assert {"satp", "toggle"} <= self.waited, self.waited
        return "64 pairs installed, satp and SUM waited, 96 CSR flushes"


def chase_indices() -> list[int]:
    """Recreate the fixed Sattolo permutation without reading guest memory."""
    links = list(range(4096))
    state = 42
    for i in range(4095, 0, -1):
        state = (6364136223846793005 * state + 1442695040888963407) % (1 << 64)
        j = (state >> 33) % i
        links[i], links[j] = links[j], links[i]
    index = 0
    result = []
    for _ in links:
        index = links[index]
        result.append(index)
    assert len(set(result)) == 4096 and result[-1] == 0
    return result


class Resident:
    """Observe the unchanged timed loops at retirement, including both slots."""

    WINDOWS = (0x100, 0x110, 0x200, 0x210)
    SWEEP = frozenset(range(0x20400, 0x22400, 0x200))

    def __init__(self, dut: Any) -> None:
        """Locate load PCs rather than inferring work from a final zero index."""
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.rob = self.cpu.u_tomasulo.u_rob
        self.chase = symbol("mmu_resident", "timed_chase_load")
        self.scan = symbol("mmu_resident", "timed_scan_load")
        self.sweep_pcs = (
            symbol("mmu_resident", "chase_sweep_load"),
            symbol("mmu_resident", "scan_sweep_load"),
        )
        self.sweep_loads = 0
        self.indices = chase_indices()
        self.swept: set[int] = set()
        self.outstanding = 0
        self.marker = self.windows = self.count = 0

    def _window(self, marker: int) -> None:
        if self.marker:
            assert not marker
            wanted = 4096 if self.marker < 0x200 else 1024
            assert self.count == wanted, (self.marker, self.count)
            self.windows += 1
        else:
            assert marker == self.WINDOWS[self.windows], (marker, self.windows)
            assert self.sweep_loads == (16 if marker & 16 else 0), self.sweep_loads
            # The skipped loop can still start speculative reads. Only the
            # swept trials must have walked every page before timing starts.
            # Count distinct translations independently of speculation and
            # issue order. The retirement check counts exact loop trips.
            if marker & 16:
                assert self.swept == self.SWEEP, (
                    f"Missing walks: {self.SWEEP - self.swept}"
                )
            self.swept.clear()
            self.sweep_loads = self.outstanding = 0
        self.marker, self.count = marker, 0

    def sample(self) -> None:
        """Require 16 distinct successful superpage walks before each swept window."""
        w = self.cpu.u_ptw
        if int(w.i_req_valid.value) and int(w.o_req_ready.value):
            vpn = int(w.i_req_vpn.value)
            if not self.marker and self.windows in (1, 3) and vpn in self.SWEEP:
                assert not self.outstanding
                assert int(w.i_root_ppn.value) == 0x82000
                self.outstanding = vpn
        if self.outstanding and int(w.o_resp_valid.value):
            resp = unpack_struct(PTW_RESP_FIELDS, int(w.o_resp.value))
            assert resp["vpn"] == self.outstanding and not resp["fault_kind"], resp
            assert resp["ppn"] == 0x82600 and resp["level"] == 1, resp
            self.swept.add(self.outstanding)
            self.outstanding = 0
        marker = int(self.cpu.csr_file_inst.sscratch.value)
        if marker != self.marker:
            self._window(marker)
        r = self.rob
        for valid, pc, value in (
            (r.o_commit_valid_raw, r.head_pc, r.head_value_eff),
            (r.o_commit_2_valid_raw, r.head_next_pc, r.head_next_value_eff),
        ):
            if not int(valid.value):
                continue
            if int(pc.value) in self.sweep_pcs:
                assert not marker and int(pc.value) == self.sweep_pcs[self.windows // 2]
                self.sweep_loads += 1
            elif int(pc.value) == self.chase:
                got = int(value.value) & ((1 << 64) - 1)
                assert 0 < marker < 0x200 and got == self.indices[self.count], (
                    marker,
                    self.count,
                    got,
                )
                self.count += 1
            elif int(pc.value) == self.scan:
                assert marker >= 0x200
                self.count += 1

    def verify(self) -> str:
        """Reject missing or truncated measurements."""
        assert self.windows == 4 and not self.marker and not self.outstanding
        return "8192 chase indices, 2048 scan loads and two 16-page sweeps"


class Coherence:
    """Bind each S7 retirement to a miss, PTE reads and a dirty probe reply."""

    # Independent of UART and of the addresses presented to the walker.
    PAGES = (12, 5, 7, 8, 9, 11, 13)
    CHILDREN = (0x83002000, 0x83006000, 0x8300A000)

    def __init__(self, dut: Any) -> None:
        """Track only the two loads of each target VA, excluding fillers."""
        top = dut.cpu_and_memory_subsystem.cpu
        self.cpu = top.hart.cpu_inst
        self.cluster = top.cluster_memory
        self.final_pc = symbol("ptw_coherence_test", "coherence_final_load")
        self.index = 0
        self.final = False
        self.tag: int | None = None
        self.read: tuple[int, int] | None = None
        self.history: list[tuple[int, int, int]] = []
        self.walk = self.dirty = self.answered = self.translated = False

    def _probe(self, child: int, leaf: int) -> None:
        cluster = self.cluster
        if int(cluster.i_coherent_r_valid.value) and int(
            cluster.o_coherent_r_ready.value
        ):
            from cocotb_tests.cache.coherence_oracle import CTAG_BITS, unpack

            r = unpack(
                int(cluster.i_coherent_r.value),
                (2, 6, 1, 1, 32, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
            )
            if r[4] == child & -32:
                # ProbeData carries the whole dirty sector, possibly from
                # a matching PutM absorbed by the probe.
                assert r[0] == 1 and r[7] and not r[13], r
                assert (r[8] >> (8 * (child & 31))) & ((1 << 64) - 1) == leaf
                self.dirty = True

    def sample(self) -> None:
        """Check S3 and S7 separately even when their PA and value agree."""
        if self.index == len(self.PAGES):
            return
        cpu = self.cpu
        d, w, rob = cpu.u_tomasulo.u_dmmu, cpu.u_ptw, cpu.u_tomasulo.u_rob
        page = self.PAGES[self.index]
        region = 0x20 + self.index
        va = region << 21 | page << 12
        if int(d.i_active.value) and int(d.i_iss_valid.value):
            if (int(d.i_iss_base.value) + int(d.i_iss_offset.value)) == va:
                assert self.tag is None and not int(d.iss_can_bypass.value)
                self.tag = int(d.i_iss_rob_tag.value)
        if self.tag is None:
            return
        old = 0x83200000 if self.index == 6 else 0x83400000
        pa = (0x83400000 if self.final else old) + (page << 12)
        table = self.CHILDREN[self.index % 3]
        child = table + 8 * page
        leaf = (pa >> 2) | 0xC7
        if int(w.i_req_valid.value) and int(w.o_req_ready.value):
            assert not self.walk and int(w.i_req_vpn.value) == va >> 12
            assert int(w.i_root_ppn.value) == 0x83000
            self.walk = True
        if int(w.o_line_req_valid.value) and int(w.i_line_req_ready.value):
            assert self.walk and self.read is None
            self.read = (int(w.level_q.value), int(w.pte_pa.value))
            assert int(w.o_line_req_addr.value) == self.read[1] & -32
        if self.read == (0, child):
            self._probe(child, leaf)
        if int(w.i_line_resp_valid.value):
            assert self.read and not int(w.i_line_resp_error.value)
            self.history.append((*self.read, int(w.pte_live.value)))
            self.read = None
        if int(w.o_resp_valid.value):
            resp = unpack_struct(PTW_RESP_FIELDS, int(w.o_resp.value))
            assert self.walk and not self.answered and not resp["fault_kind"], resp
            assert resp["vpn"] == va >> 12 and self.read is None
            pmd = 0x83001000 + 8 * region
            if self.final:
                assert self.history[-2:] == [
                    (1, pmd, (table >> 2) | 1),
                    (0, child, leaf),
                ], self.history
                assert self.dirty, f"No dirty PTE reply for {child:#x}"
                assert resp["level"] == 0 and resp["ppn"] == pa >> 12
            else:
                assert self.history[-1] == (1, pmd, (old >> 2) | 0xC7)
                assert resp["level"] == 1 and resp["ppn"] == old >> 12
            self.answered = True
        if int(d.o_iss_out_valid.value) and int(d.o_iss_out_rob_tag.value) == self.tag:
            assert self.answered and not int(d.o_iss_out_fault.value)
            assert int(d.o_iss_out_addr.value) == pa
            self.translated = True
        for valid, tag, pc in (
            (rob.o_commit_valid_raw, rob.head_idx, rob.head_pc),
            (rob.o_commit_2_valid_raw, rob.head_next_idx, rob.head_next_pc),
        ):
            if int(valid.value) and int(tag.value) == self.tag:
                assert (
                    self.translated and (int(pc.value) == self.final_pc) == self.final
                )
                self.index += int(self.final)
                self.final = not self.final
                self.tag = None
                self.history.clear()
                self.walk = self.dirty = self.answered = self.translated = False

    def verify(self) -> str:
        """Require every configured publication and its final load."""
        assert self.index == len(self.PAGES), f"Only {self.index} completed walks"
        return "7 baseline superpages and 7 final walks through dirty child PTEs"


class Recovery:
    """Keep wrong-path, discard and replacement events within one delay trial."""

    BAD, GOOD = 0x8000, 0x8200
    FENCE_SYNC = 6  # riscv_pkg::SERIAL_FENCE_I_SYNC

    def __init__(self, dut: Any) -> None:
        """Observe the marked recovery passes after training each branch."""
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.marker = 0
        self.trials = 0
        self.covered = [0, 0]
        self._start()

    def _start(self) -> None:
        self.fence = bool(self.marker & 0x20)
        self.wrong_tag = self.good_tag = -1
        self.walk = self.line = 0
        self.leaf_read = False
        self.killed = self.discarded_read = self.poison = False
        self.drained = self.late_fault = False
        self.replacing = self.answered = self.translated = self.retired = False

    def _finish(self) -> None:
        assert not self.line and not self.walk, (self.marker, self.walk, self.line)
        assert not self.answered or self.retired, (
            f"Missing replacement retirement at {self.marker:#x}"
        )
        if self.retired:
            self.covered[int(self.fence)] += 1
        self.trials += 1

    def _walker(self, w: Any, sync: bool) -> None:
        if int(w.i_req_valid.value) and int(w.o_req_ready.value):
            assert not self.line and not self.walk
            self.walk = int(w.i_req_vpn.value)
            assert (
                self.walk in (self.BAD, self.GOOD)
                and int(w.i_root_ppn.value) == 0x81400
            )
            self.poison = self.leaf_read = False
            if self.walk == self.GOOD:
                self.replacing = self.drained and (self.fence or self.late_fault)
        if int(w.o_line_req_valid.value) and int(w.i_line_req_ready.value):
            assert self.walk and not self.line and not self.poison
            self.line = int(w.pte_pa.value)
            assert self.line in (0x81400000, 0x81401000 + (self.walk >> 9) * 8)
        if int(w.i_discard.value) and self.walk:
            # Only SFENCE with the killed load's line still outstanding
            # qualifies. MPRV changes also assert i_discard.
            self.poison = True
            if self.walk == self.BAD and self.killed and self.line and sync:
                assert self.fence
                self.discarded_read = True
            if not self.line:
                self.walk = 0
        if int(w.i_line_resp_valid.value):
            assert self.line and not int(w.i_line_resp_error.value)
            if not self.poison and self.line != 0x81400000:
                expected = 0 if self.walk == self.BAD else (0x81800000 >> 2) | 0xCF
                assert int(w.pte_live.value) == expected, (self.marker, self.line)
                self.leaf_read = True
            if self.walk == self.BAD and self.killed:
                if self.fence:
                    if self.poison and self.discarded_read:
                        self.drained = True
                else:
                    self.drained = True
            self.line = 0
            if self.poison:
                self.walk = 0
        if int(w.o_resp_valid.value):
            resp = unpack_struct(PTW_RESP_FIELDS, int(w.o_resp.value))
            assert self.walk and not self.poison and not self.line, (self.marker, resp)
            assert self.leaf_read and resp["vpn"] == self.walk, resp
            if self.walk == self.BAD:
                assert resp["fault_kind"] == 2, resp
                self.late_fault = self.killed and self.drained
            else:
                assert (
                    not resp["fault_kind"]
                    and resp["ppn"] == 0x81800
                    and resp["level"] == 1
                ), resp
                self.answered = self.replacing
            self.walk = 0

    def sample(self) -> None:
        """Distinguish branch kills from SFENCE poisoning the walker."""
        cpu = self.cpu
        marker = int(cpu.csr_file_inst.sscratch.value)
        if marker != self.marker:
            if self.marker:
                self._finish()
            self.marker = marker
            if marker:
                assert marker == 0x100 + self.trials
                self._start()
        if not marker:
            return
        d, r = cpu.u_tomasulo.u_dmmu, cpu.u_tomasulo.u_rob
        if (
            int(d.i_active.value)
            and int(d.i_iss_valid.value)
            and not int(d.iss_killed.value)
        ):
            va = int(d.i_iss_base.value) + int(d.i_iss_offset.value)
            if va == (self.BAD << 12) + 24:
                self.wrong_tag = int(d.i_iss_rob_tag.value)
            if va == (self.GOOD << 12) + 24:
                self.good_tag = int(d.i_iss_rob_tag.value)
        if self.walk == self.BAD and self.wrong_tag >= 0 and int(r.i_flush_en.value):
            # The speculative LD follows the branch, SUB and ADD.
            if (self.wrong_tag - int(r.i_flush_tag.value)) % (
                1 << len(r.head_idx)
            ) == 3:
                self.killed = True
        self._walker(cpu.u_ptw, int(r.serial_state.value) == self.FENCE_SYNC)
        if self.killed and int(d.o_iss_out_valid.value):
            assert not int(d.o_iss_out_fault.value), (
                "Killed fault reached the data pipeline"
            )
        if self.answered and int(d.o_iss_out_valid.value):
            assert int(d.o_iss_out_rob_tag.value) == self.good_tag
            assert (
                not int(d.o_iss_out_fault.value)
                and int(d.o_iss_out_addr.value) == 0x81800018
            )
            self.translated = True
        if self.translated and not self.retired:
            for valid, tag, value in (
                (r.o_commit_valid_raw, r.head_idx, r.head_value_eff),
                (r.o_commit_2_valid_raw, r.head_next_idx, r.head_next_value_eff),
            ):
                if int(valid.value) and int(tag.value) == self.good_tag:
                    assert int(value.value) & ((1 << 64) - 1) == 0x55AA1234
                    self.retired = True

    def verify(self) -> str:
        """Require both overlaps across the full delay sweep."""
        assert not self.marker and self.trials == 128, self.trials
        assert all(self.covered), f"Missing branch/SFENCE histories: {self.covered}"
        return (
            f"Complete recoveries: branch={self.covered[0]}, SFENCE={self.covered[1]}"
        )


WATCHES: dict[str, type[BusFault | Drain | Coherence | Recovery | Resident]] = {
    "ptw_recovery_test": Recovery,
    "ptw_bus_fault_test": BusFault,
    "ptw_coherence_test": Coherence,
    "satp_drain_test": Drain,
    "mmu_resident": Resident,
}
