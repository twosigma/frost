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

"""Check the LD that takes a paired move's source as its base (MOV_LOAD_STEER).

cpu_ooo recognizes ADD rd,x0,rs / LD rt,offset(rd) in one bundle and gives the
LD rs as its read index, so it does not wait for the move. These programs run
from cached DDR on the coherent hart and check which pairs dispatch steered,
where the LD's base comes from, and every retired value.

A DMA write must also restart a completed steered LD through its entry in the
observation table. The L1D's cut hold stops new observations before the
invalidation compares them, so the port's one-cycle pending observation is
never the one that matches here; lq_coherence_port's own proof covers that
match.
"""

from collections.abc import Callable
from typing import Any, NamedTuple

import cocotb

from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import addi, load
from cocotb_tests.integration.test_cpu_top_writethrough import reset_stalled_pair
from cocotb_tests.integration.test_rva23_memory import BOOT, Machine
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.dispatch.dispatch_interface import unpack_rob_alloc_req
from encoders.instruction_encode import enc_i, enc_r

SECTOR = 0x8200_0040
HELD_LINE = SECTOR + 0x3000
NOP = 0x00000013
VALUE = 0x8877665544332211
NEVER = 10**9
LOW = 0x408  # Write-through memory below DDR, within an LD's reach of x0.


def move(rd: int, rs: int) -> int:
    """Encode ADD rd,x0,rs, which C.MV expands to."""
    return enc_r(0, rs, 0, 0, rd)


class Pair(NamedTuple):
    """One steered dispatch: where its LD's base came from."""

    base: int
    ready: int
    tag: int
    move_tag: int
    load_tag: int


class Steered(Machine):
    """Record paired bases, steered pairs, completions and replays."""

    def __init__(self, dut: Any) -> None:
        """Hold the AXI reads of held_lines until release_reads."""
        super().__init__(dut)
        assert int(self.cpu.MOV_LOAD_STEER.value)
        self.wrapper = self.cpu.u_tomasulo
        self.port = self.wrapper.u_coherence_port
        self.pairs: dict[int, Pair] = {}
        self.bases: dict[int, int] = {}
        self.done: dict[int, int] = {}
        self.replays: list[int] = []
        self.held_lines: set[int] = set()
        self.parked: dict[int, int] = {}
        self.read_delay = self.delay_read
        self.extra: Callable[[], None] | None = None
        self.watch = self.sample

    def sample(self) -> None:
        """Sample one cycle before its edge."""
        cpu, wrapper = self.cpu, self.wrapper
        first = unpack_rob_alloc_req(int(cpu.rob_alloc_req.value))
        second = unpack_rob_alloc_req(int(cpu.rob_alloc_req_2.value))
        if first["alloc_valid"] and second["alloc_valid"]:
            base = self.bases[second["pc"]] = int(cpu.dispatch_base2.value)
            if int(cpu.dispatch_steers_base2.value):
                unit = cpu.u_dispatch
                self.pairs[second["pc"]] = Pair(
                    base,
                    int(unit.int_src1_2_ready.value),
                    int(unit.int_src1_2_tag.value),
                    int(cpu.rat_alloc_rob_tag.value),
                    int(cpu.rat_alloc_rob_tag_2.value),
                )
        for lane in (wrapper.o_cdb, wrapper.o_cdb_2):
            packet = unpack_cdb_broadcast(int(lane.value))
            if packet.valid:
                self.done[packet.tag] = packet.value
        if int(cpu.dbg_trap_taken_raw.value):
            self.replays.append(int(cpu.dbg_trap_pc_internal.value))
        if self.extra:
            self.extra()

    def delay_read(self, addr: int) -> int:
        """Park a read of a held line; System adds the delay to this cycle."""
        if addr not in self.held_lines:
            return 9
        self.parked[addr] = self.cycle + NEVER
        return NEVER

    def release_reads(self, *addresses: int) -> None:
        """Return the parked replies for these lines, and park no later ones."""
        self.held_lines -= set(addresses)
        due = {self.parked.pop(a) for a in addresses if a in self.parked}
        self.reads = [(self.cycle, *r[1:]) if r[0] in due else r for r in self.reads]


def align(body: list[int]) -> None:
    """Start the next instruction on an 8-byte boundary."""
    if len(body) % 2:
        body.append(NOP)


def add_pair(body: list[int], first: int, second: int) -> int:
    """Append an aligned pair and return its second instruction's PC."""
    align(body)
    body += [first, second]
    return BOOT + 4 * (len(body) - 1)


@cocotb.test()
async def steered_base_and_refusals(dut: Any) -> None:
    """Steer exactly the ADD rd,x0,rs / LD pairs, with every value unchanged."""
    s = Steered(dut)
    words = [SECTOR + 32, 0x1111222233334444, 0x5555666677778888, 0x99AABBCCDDEEFF00]
    words += [SECTOR]
    s.seed(SECTOR, b"".join(word.to_bytes(8, "little") for word in words))
    s.seed(LOW, VALUE.to_bytes(8, "little"))
    body = literal(10, SECTOR) + [addi(16, 0, 8)]
    expected: dict[int, tuple[int, int]] = {}
    steered: dict[int, tuple[int, int]] = {}

    def pair(move_rd: int, move_rs: int, rt: int, dword: int) -> int:
        pc = add_pair(body, move(move_rd, move_rs), load(rt, move_rd, 8 * dword, 3))
        steered[pc] = (move_rs, move_rd)
        expected[pc] = (rt, words[dword])
        return pc

    pair(11, 10, 12, 1)
    pair(13, 10, 10, 0)  # The LD overwrites the move's source.
    pair(14, 13, 14, 2)  # Both write x14.
    own = pair(13, 13, 15, 3)  # A move onto itself.
    # C.MV x11,x10 / C.LD x10,0(x11), in one word, after x10 is ready.
    align(body)
    body += [NOP] * 32
    body += [0x618885AA]
    compressed = BOOT + 4 * (len(body) - 1) + 2
    steered[compressed] = (10, 11)
    expected[compressed] = (10, words[4])
    # Each of these fails one condition, so the second instruction keeps its rs1.
    refused: dict[int, int] = {}
    for first, second, value in (
        (enc_r(0, 16, 10, 0, 20), load(21, 20, 0, 3), words[1]),  # ADD x20,x10,x16
        (addi(20, 10, 0), load(21, 20, 8, 3), words[1]),
        (addi(20, 0, 10), load(21, 20, LOW - 10, 3), VALUE),  # Its rs2 field is 10.
        (enc_r(0, 10, 0, 1, 20), load(21, 20, LOW, 3), VALUE),  # SLL x20,x0,x10
        (enc_r(1, 10, 0, 0, 20), load(21, 20, LOW, 3), VALUE),  # MUL x20,x0,x10
        (move(20, 0), load(21, 20, LOW, 3), VALUE),
        (move(0, 10), load(21, 0, LOW, 3), VALUE),
        (move(20, 12), load(21, 10, 0, 3), words[0]),
        (move(20, 10), load(21, 20, 8, 2), 0x33334444),
        (move(20, 10), enc_i(1, 20, 3, 21), 0),  # SLTIU x21,x20,1
        (move(20, 10), load(0, 20, 8, 3), None),
    ):
        pc = add_pair(body, first, second)
        refused[pc] = second >> 15 & 31
        if value is not None:
            expected[pc] = (21, value)
    await s.start(body)
    await s.finish()

    for pc, (rd, value) in expected.items():
        assert s.result(pc, rd) == value, hex(pc)
    dut._log.info("steered %s", {hex(pc): p for pc, p in s.pairs.items()})
    assert set(s.pairs) == set(steered), [hex(pc) for pc in s.pairs]
    for pc, base in refused.items():
        assert s.bases[pc] == base and len(s.retired[pc]) == 1, hex(pc)
    for pc, (source, destination) in steered.items():
        seen = s.pairs[pc]
        assert seen.base == source, hex(pc)
        waits_for_move = not seen.ready and seen.tag == seen.move_tag
        assert waits_for_move == (source == destination), hex(pc)
    assert not s.pairs[own].ready
    # Both kinds of base occurred: already available, and still pending.
    assert {s.pairs[pc].ready for pc in steered if pc != own} == {0, 1}


@cocotb.test()
async def dma_write_replays_steered_load(dut: Any) -> None:
    """Restart a completed steered LD from its resident observation."""
    s = Steered(dut)
    new = 0x0123456789ABCDEF
    s.seed(SECTOR, VALUE.to_bytes(8, "little"))
    s.held_lines = {HELD_LINE}
    body = literal(10, SECTOR) + literal(15, HELD_LINE) + [load(5, 10, 0, 3)]
    body += [load(6, 15, 0, 3)]  # Holds retirement while its line is held.
    pc = add_pair(body, move(11, 10), load(12, 11, 0, 3))
    body += [addi(13, 12, 0)]
    compares: list[tuple[int, int]] = []

    def watch_compare() -> None:
        if int(s.port.inval_phase_q.value) == 2 and pc in s.pairs:
            tag = s.pairs[pc].load_tag
            resident = int(s.port.obs_valid_q.value) >> tag & 1
            line = int(s.port.obs_line_q[tag].value)
            hit = resident and line == int(s.port.inval_line_q.value)
            compares.append((hit, int(s.port.obs_pend_valid_q.value)))

    s.extra = watch_compare
    await s.start(body)
    await s.wait_for(lambda: pc in s.pairs)
    seen = s.pairs[pc]
    assert seen.base == 10 and seen.tag != seen.move_tag
    await s.wait_for(lambda: s.done.get(seen.load_tag) == VALUE)
    await s.wait_for(lambda: bool(int(s.port.obs_valid_q.value) >> seen.load_tag & 1))
    await s.dma(SECTOR, new, strobe=0xFF)
    # The write is visible, the LD has not retired, and nothing restarted yet.
    assert not s.retired[pc] and not s.retired[pc - 4] and not s.replays
    dut._log.info("compares (resident, pending) %s", compares)
    assert (1, 0) in compares and all(not pending for _, pending in compares)
    s.release_reads(HELD_LINE)
    await s.finish()
    assert s.replays == [pc], [hex(replay) for replay in s.replays]
    assert s.result(pc - 4, 11) == SECTOR
    assert s.result(pc, 12) == new and s.result(pc + 4, 13) == new


@cocotb.test()
async def reset_stalled_steered_pair(dut: Any) -> None:
    """Reset for one edge while ID holds a steered pair and its read index."""
    cpu = dut.hart.cpu_inst
    s = System(dut)
    await reset_stalled_pair(s, move(5, 4), lambda: int(cpu.base2_q.value) == 4)
    assert not int(cpu.base2_q.value)
