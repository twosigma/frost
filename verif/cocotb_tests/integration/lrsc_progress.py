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


"""Instruction images and retirement checks shared by the LR/SC loops."""

from collections.abc import Callable
from typing import Any

from cocotb_tests.integration.memory_order import (
    NOP,
    SPIN,
    CoherentTrace,
    Commit,
    Trace,
    atomic,
    put,
    signals,
    word,
)
from cocotb_tests.integration.test_cpu_top import addi, load

BASE = 0x81000140
COLD = 0x814000C0
PAGE = 0x82008000
FORMS = ("short", "long", "compressed", "forward")
ORDERS = ((0, 0), (2, 1), (3, 3))


def bnez(reg: int, offset: int) -> int:
    """Encode a relative BNE against zero."""
    assert -4096 <= offset < 4096 and not offset % 2
    return (
        ((offset >> 12 & 1) << 31)
        | ((offset >> 5 & 63) << 25)
        | (reg << 15)
        | ((offset >> 1 & 15) << 8)
        | ((offset >> 11 & 1) << 7)
        | 0x1063
    )


def sector(addr: int, size: int, value: int) -> int:
    """Keep nonuniform sentinel bytes on both sides of the operand."""
    image = bytearray(range(0x80, 0xA0))
    start = addr % 32
    image[start : start + (1 << size)] = value.to_bytes(1 << size, "little")
    return int.from_bytes(image, "little")


def oldest(queue: Any, name: str, head: int, bits: int) -> int | None:
    """Identify the oldest live queue tag relative to the ROB head."""
    valid, tags = signals(queue, f"{name}_valid {name}_rob_tag_flat")
    mask = (1 << bits) - 1
    live = []
    while valid:
        slot = (valid & -valid).bit_length() - 1
        live.append((tags >> (slot * bits)) & mask)
        valid &= valid - 1
    return min(live, key=lambda tag: (tag - head) & mask, default=None)


class Loop:
    """Place SC at a chosen PC and check each attempt up through loop exit."""

    def __init__(
        self,
        s: Any,
        addr: int = BASE,
        size: int = 3,
        form: str = "short",
        order: tuple[int, int] = (0, 0),
        sc: int = PAGE,
        train_at: int | None = None,
    ) -> None:
        """Emit the physical instruction image and initialize a full sector."""
        self.addr, self.size, self.sc = addr, size, sc
        self.branch, self.exit = sc + 4, sc + 8
        self.form = form
        assert form in (*FORMS, "seventeen", "mul")
        assert addr % (1 << size) == 0 and size in (2, 3)
        put(s, addr & ~31, sector(addr, size, 8), 32)
        padding = [NOP] * 12
        if form == "short":
            padding = []
        elif form == "forward":
            padding[:2] = [bnez(7, 8), NOP]
        elif form == "mul":
            padding = [0x027282B3]  # mul t0,t0,t2
        elif form == "seventeen":
            padding.append(NOP)
        compressed = form == "compressed"
        self.lr = sc - 4 * (2 + len(padding)) + 2 * compressed
        self.forward = self.lr + 8 if form == "forward" else None
        if train_at is not None:
            assert self.forward is not None
            # Only the training pass branches to the setup stub. The measured
            # pass falls through this extra base-I branch with a2 cleared.
            padding[2] = bnez(12, train_at - self.forward - 8)
        put(s, self.lr, atomic(2, 5, 10, 0, size, order[0]), 4)
        if compressed:
            put(s, self.lr + 4, 0x0285, 2)  # c.addi t0,1
        else:
            put(s, self.lr + 4, addi(5, 5, 1), 4)
        s.program(padding, sc - 4 * len(padding))
        s.program(
            [
                atomic(3, 6, 10, 5, size, order[1]),
                bnez(6, self.lr - self.branch),
                load(28, 11, 0, 3),
                SPIN,
            ],
            sc,
        )
        # Walk the emitted bytes, including the halfword-aligned arithmetic.
        pc = self.lr
        self.image = []
        while pc < self.exit:
            length = 4 if word(s, pc, 2) & 3 == 3 else 2
            self.image.append(word(s, pc, length))
            pc += length
        assert pc == self.exit and len(self.image) == {
            "short": 4,
            "mul": 5,
            "seventeen": 17,
        }.get(form, 16)
        assert self.image[0] == 0x100502AF | size << 12 | order[0] << 25
        assert self.image[-2] == 0x1855032F | size << 12 | order[1] << 25
        assert self.image[1] == (0x285 if compressed else 0x128293)
        assert self.image[2:-2] == padding
        branch = self.image[-1]
        assert branch & 0x1FFF07F == 0x31063
        delta = (
            (-(branch >> 31) << 12)
            | ((branch >> 7 & 1) << 11)
            | ((branch >> 25 & 63) << 5)
            | ((branch >> 8 & 15) << 1)
        )
        assert self.branch + delta == self.lr
        self.loads: list[Commit] = []
        self.results: list[Commit] = []
        self.branches: list[Commit] = []
        self.winner: Commit | None = None
        self.exited: Commit | None = None
        self.launches: dict[int, int] = {}
        self.sq_tags: dict[int, int] = {}
        self.states: list[int] = []
        self.replace = self.slots = self.drain = self.selected = 0
        self.extra: Callable[[], None] | None = None
        self.cursor = 0

    def observe(self, t: Trace) -> None:
        """Track queue owners and require the retiring LR/SC pair to match them."""
        lq, sq, c, n = t.lq, t.sq, t.cache, t.s.cycle
        head = int(t.cpu.head_tag.value)
        bits = len(t.cpu.head_tag)
        valid, known, cond = signals(sq, "sq_valid sq_addr_valid sq_is_sc")
        live = valid & known & cond
        while live:
            i = (live & -live).bit_length() - 1
            tag = int(sq.sq_rob_tag[i].value)
            assert (int(sq.sq_address[i].value), int(sq.sq_size[i].value)) == (
                self.addr,
                self.size,
            )
            self.sq_tags[tag] = n
            live &= live - 1
        if int(lq.o_mem_read_en.value) and int(lq.sq_check_is_lr_q.value):
            tag, address, size = signals(
                lq, "sq_check_rob_tag_q o_mem_read_addr o_mem_read_size"
            )
            assert (address, size) == (self.addr, self.size)
            self.launches[tag] = n
        replace, slots, parked, held, reservation = signals(
            lq,
            "coherent_stage_replace cs_valid coherent_parked_q coh_launch_hold_q o_reservation_valid",
        )
        drain, selected, retry = signals(
            c, "drain_q atomic_sc_selected rd_atomic_retry_q"
        )
        self.replace += replace
        self.slots |= slots
        self.drain += drain
        self.selected += selected
        if signals(c, "operation_q phase_q array_valid selected_kind_q") == (
            0,
            2,
            1,
            1,
        ):
            self.states.append(
                int(c.array_state.value) if int(c.array_hit.value) else 0
            )
        t.history.append(
            f"{n} head/LQ/SQ={head}/{oldest(lq, 'lq', head, bits)}/{oldest(sq, 'sq', head, bits)} "
            f"replace={replace} slots={slots:x} parked={parked:x} hold={held} "
            f"reservation={reservation} drain={drain} selected={selected} retry={retry:x}"
        )
        for r in t.commits[self.cursor :]:
            if r.pc == self.lr:
                assert (
                    r.rd == 5
                    and len(self.loads) == len(self.results)
                    and not self.winner
                )
                assert self.launches.pop(r.tag) <= n
                self.loads.append(r)
            elif r.pc == self.sc:
                assert r.rd == 6 and len(self.loads) == len(self.results) + 1
                assert self.sq_tags.pop(r.tag) <= n
                self.results.append(r)
                if r.value == 0:
                    assert self.winner is None
                    self.winner = r
            elif r.pc == self.branch and self.results:
                self.branches.append(r)
                assert len(self.branches) == len(self.results)
            elif r.pc == self.exit and self.loads:
                assert self.winner and self.branches[-1].cycle >= self.winner.cycle
                assert n <= self.winner.cycle + 1024 and r.rd == 28 and r.value == 0
                self.exited = r
        self.cursor = len(t.commits)
        if self.extra:
            self.extra()

    def attach(self, t: Trace) -> None:
        """Trace from release, before any LR can issue."""
        t.monitor = lambda: self.observe(t)

    @property
    def value(self) -> int:
        """Return the expected installed operand, truncated to its width."""
        return (self.loads[-1].value + 1) % (1 << (8 << self.size))

    def check_cached(self, t: CoherentTrace) -> None:
        """Require exactly one matching installed write and its completion."""
        assert self.winner and self.exited and len(t.installs) == len(t.done) == 1
        update = t.installs[0]
        assert update.tag == t.done[0][1] == self.winner.tag
        assert update.addr == self.addr and update.cycle < t.done[0][0]
        assert update.mask == ((1 << (1 << self.size)) - 1) << (self.addr % 32)
        assert update.image == sector(self.addr, self.size, self.value)
        assert all(
            (addr, size) == (self.addr, self.size) for _, _, addr, size in t.selections
        )

    async def finish(self, t: CoherentTrace, deadline: int) -> None:
        """Score completion before stopping traffic and check the taken exit path."""
        while not (self.winner and t.done):
            await t.tick(deadline, "SC retirement and completion")
        while not self.exited:
            await t.tick(self.winner.cycle + 1024, "loop exit")
        self.check_cached(t)
