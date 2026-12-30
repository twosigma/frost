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
where the LD's base comes from, and every retired value. On a hybrid hart
only integer pointer mode permits steering.

The write buffer must answer a steered LD as it answers an unsteered one: it
forwards a buffered SD, and a younger partial store blocks that hit in the SQ,
in the buffer and in every cycle of the hand-over between them. Stores to cold
lines whose reads are held fill the L1D's store records, so the next stores stay
in the buffer with no signal forced. A store below DDR passes the buffer by, and
the SQ forwards it. Each program runs once as a steered pair and once with a NOP
splitting the pair.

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
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_cpu_top_writethrough import reset_stalled_pair
from cocotb_tests.integration.test_rva23_memory import BOOT, Machine
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.dispatch.dispatch_interface import unpack_rob_alloc_req
from cocotb_tests.tomasulo.store_queue.sq_interface import unpack_sq_forward
from config import RVY_HYBRID
from encoders.instruction_encode import enc_i, enc_r

SECTOR = 0x8200_0040
HELD_LINE = SECTOR + 0x3000
NOP = 0x00000013
VALUE = 0x8877665544332211
NEVER = 10**9
STORED = 0x0123456789ABCDEF
BYTE = 0x6B  # The younger SB's value, at byte 5.
LOW = 0x408  # Write-through memory below DDR, within an LD's reach of x0.
# One cold line for each of the L1D's eight store records.
PRESSURE = tuple(HELD_LINE + 64 * line for line in range(8))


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
async def pair_after_flush(dut: Any) -> None:
    """Refetch a pair after FENCE.I or a switch to capability pointer mode."""
    s = Steered(dut)
    s.seed(SECTOR, VALUE.to_bytes(8, "little"))
    body = literal(10, SECTOR)
    first = add_pair(body, move(11, 10), load(12, 11, 0, 3))
    # FENCE.I keeps integer mode. YMODESWY also flushes younger
    # instructions, then refetches them in capability mode.
    body += [0x5600007B if RVY_HYBRID else 0x0000100F, NOP]
    address = BOOT + 4 * len(body)
    if RVY_HYBRID:
        # AUIPC supplies a tagged code pointer in capability mode.
        body += [0x00000517, 0xF445037B]  # auipc x10,0 / ytagr x6,x10
    second = add_pair(body, move(11, 10), load(12, 11, 0, 3))
    await s.start(body)
    if not RVY_HYBRID:
        await s.finish()
        assert s.pairs[first].base == s.pairs[second].base == 10
        assert s.result(first, 12) == s.result(second, 12) == VALUE
        return

    cpu = s.cpu
    faults: list[tuple[int, int, int]] = []

    def observe() -> None:
        if cpu.dbg_trap_taken_raw.value:
            faults.append(
                (
                    int(cpu.dbg_trap_pc_internal.value),
                    int(cpu.dbg_trap_cause_internal.value),
                    int(cpu.trap_value_internal.value),
                )
            )
        else:
            s.observe()

    s.before_edge = observe
    await s.wait_for(lambda: bool(faults))
    assert s.pairs[first].base == 10
    assert s.result(first, 12) == VALUE
    assert s.result(address + 4, 6) == 1
    # ADD preserves the address and drops the tag. Reusing x10 here
    # would give the load authority its actual base x11 does not have.
    assert s.result(second - 4, 11) == address
    assert s.bases[second] == 11
    assert faults == [(second, 33, address)]
    assert second not in s.retired


class Verdict(NamedTuple):
    """One store-to-load answer for the LD's dword."""

    sq_match: bool
    sq_can_forward: bool
    buffer_match: bool
    buffer_can_forward: bool
    forwarded: int


def watch_checks(s: Steered, address: int) -> tuple[list[int], dict[int, Verdict]]:
    """Record the cycles of the buffer's absorbs and of the answers for address."""
    wrapper = s.wrapper
    buffer = wrapper.gen_store_wbuf.u_wbuf
    absorbs: list[int] = []
    verdicts: dict[int, Verdict] = {}

    def watch() -> None:
        if int(buffer.absorb.value):
            absorbs.append(s.cycle)
        if (
            int(wrapper.sq_check_valid.value)
            and int(wrapper.sq_check_result_ready.value)
            and int(wrapper.sq_check_addr.value) == address
        ):
            sq = unpack_sq_forward(int(wrapper.sq_forward_sq.value))
            held = unpack_sq_forward(int(wrapper.wbuf_forward.value))
            verdicts[s.cycle] = Verdict(
                sq.match,
                sq.can_forward,
                held.match,
                held.can_forward,
                int(wrapper.u_lq.sq_do_forward.value),
            )

    s.extra = watch
    return absorbs, verdicts


def move_and_load(body: list[int], *, steered: bool) -> int:
    """Append MV x11,x10 / LD x12,0(x11) and return the LD's PC.

    A NOP splits the pair unless it is to be steered.
    """
    if steered:
        return add_pair(body, move(11, 10), load(12, 11, 0, 3))
    align(body)
    body += [move(11, 10), NOP, load(12, 11, 0, 3)]
    return BOOT + 4 * (len(body) - 1)


async def load_beside_write_buffer(dut: Any, *, steered: bool, partial: bool) -> None:
    """Keep an SD in the write buffer, then load its dword through MV/LD.

    A divide chain follows the SD. partial adds an SB behind the chain, so the
    LD checks while the SB is in the SQ and again after the buffer takes it.
    Without the SB the chain supplies the LD's base.
    """
    s = Steered(dut)
    buffer = s.wrapper.gen_store_wbuf.u_wbuf
    s.seed(SECTOR, VALUE.to_bytes(8, "little"))
    s.held_lines = set(PRESSURE)
    body = literal(14, HELD_LINE) + literal(13, SECTOR) + literal(5, STORED)
    body += literal(17, VALUE) + [addi(18, 0, 3), addi(6, 0, BYTE)]
    if partial:
        body += literal(10, SECTOR)
    body += [store(5, 14, 64 * line, 3) for line in range(len(PRESSURE))]
    body += [store(5, 13, 0, 3)]  # No record is free for this one.
    body += [enc_r(1, 18, 17, 5, 17)] * 6  # DIVU x17,x17,x18
    if partial:
        body += [store(6, 13, 5, 0)]
    else:  # x10 = SECTOR, after the chain.
        body += [enc_r(0, 0, 17, 7, 19), enc_r(0, 19, 13, 0, 10)]
    pc = move_and_load(body, steered=steered)
    body += [addi(13, 12, 0)]
    stores = len(PRESSURE) + 1 + partial
    absorbs, verdicts = watch_checks(s, SECTOR)
    await s.start(body)
    await s.wait_for(lambda: len(absorbs) == stores)
    if partial:
        for _ in range(40):
            await s.step()
        assert not any(v.forwarded for v in verdicts.values()), verdicts
        # In the SQ, the SB hides the buffer's full hit.
        taken = absorbs[-1]
        held = verdicts[taken]
        assert held.sq_match and not held.sq_can_forward and held.buffer_can_forward
        # The LD is checked in every cycle of the hand-over. The SQ keeps the SB
        # until its buffer entry is valid, and then that entry blocks the LD.
        after = [verdicts[taken + n] for n in range(1, 30)]
        assert all(v.buffer_match and not v.buffer_can_forward for v in after), after
        assert after[0].sq_match and not after[-1].sq_match, after
        assert not s.retired[pc] and int(buffer.o_count.value) == 2
        expected = STORED & ~(0xFF << 40) | BYTE << 40
    else:
        await s.wait_for(lambda: bool(s.retired[pc]))
        # Memory holds VALUE: these bytes can only come from the buffer.
        assert int(buffer.o_count.value) == 1
        assert any(
            not v.sq_match and v.buffer_can_forward and v.forwarded
            for v in verdicts.values()
        ), verdicts
        expected = STORED
    assert (pc in s.pairs) == steered, [hex(key) for key in s.pairs]
    if steered:
        seen = s.pairs[pc]
        assert seen.base == 10 and (seen.ready or seen.tag != seen.move_tag)
    dut._log.info(
        "steered %d partial %d: absorb %s, %d checks, %s",
        steered,
        partial,
        absorbs,
        len(verdicts),
        sorted(set(verdicts.values())),
    )
    s.release_reads(*PRESSURE)
    await s.finish()
    assert s.result(pc, 12) == expected and s.result(pc + 4, 13) == expected
    assert len(absorbs) == stores and not s.replays


@cocotb.test()
async def write_buffer_forwards_to_steered_load(dut: Any) -> None:
    """Give a steered LD a buffered SD's bytes, as an unsteered LD gets them."""
    for steered in (False, True):
        await load_beside_write_buffer(dut, steered=steered, partial=False)


@cocotb.test()
async def partial_store_blocks_steered_load(dut: Any) -> None:
    """Block a steered LD on a younger SB although the buffer could supply it."""
    for steered in (False, True):
        await load_beside_write_buffer(dut, steered=steered, partial=True)


@cocotb.test()
async def low_store_forwards_to_steered_load(dut: Any) -> None:
    """Give a steered LD an SD's bytes from the SQ when the buffer takes no copy."""
    for steered in (False, True):
        s = Steered(dut)
        s.seed(LOW, VALUE.to_bytes(8, "little"))
        body = literal(10, LOW) + literal(5, STORED) + [store(5, 10, 0, 3)]
        pc = move_and_load(body, steered=steered)
        absorbs, verdicts = watch_checks(s, LOW)
        await s.start(body)
        await s.finish()
        assert (pc in s.pairs) == steered, [hex(key) for key in s.pairs]
        assert not absorbs and not any(v.buffer_match for v in verdicts.values())
        assert any(v.sq_can_forward and v.forwarded for v in verdicts.values()), (
            verdicts
        )
        assert [value for _, pa, value in s.effects if pa == LOW] == [STORED]
        assert s.result(pc, 12) == STORED and not s.replays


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
