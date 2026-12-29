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


"""Control transfer metadata from program bytes and architectural successors."""

from collections import Counter
from typing import Any

from cocotb_tests.if_stage.rvc_spec import expand


def _links(word: int) -> tuple[bool, bool]:
    # FROST pushes x1 and x5, but only x1 is a return source. The x1 to
    # x5 coroutine form both pops and pushes.
    op = word & 127
    rd = word >> 7 & 31
    call = op in (0x67, 0x6F) and rd in (1, 5)
    pop = op == 0x67 and rd in (0, 5) and word >> 15 == 1
    return call, pop


def _direct_target(pc: int, word: int) -> int:
    # Instruction bit numbers, from the lowest encoded displacement bit
    # (bit one) through the sign bit of the B or J immediate.
    positions: tuple[int, ...]
    if word & 127 == 0x63:
        positions = (*range(8, 12), *range(25, 31), 7, 31)
    else:
        positions = (*range(21, 31), 20, *range(12, 20), 31)
    sign = 1 << len(positions)
    delta = sum(((word >> bit) & 1) << i for i, bit in enumerate(positions, 1))
    return pc + (delta ^ sign) - sign


def _expanded(insn: int) -> int:
    if insn & 3 == 3:
        return insn
    word = expand(insn & 65535)
    assert word is not None, hex(insn)
    return word


def direction(
    pc: int, insn: int, successor: int, regs: dict[int, int]
) -> tuple[int, bool, bool] | None:
    """Return the bimodal index, condition and whether both successors coincide."""
    word = _expanded(insn)
    if word & 127 != 0x63:
        return None
    a = regs[word >> 15 & 31]
    b = regs[word >> 20 & 31]
    # Flipping both sign bits maps signed order to unsigned order.
    sign = 1 << 63
    taken = {
        0: a == b,
        1: a != b,
        4: (a ^ sign) < (b ^ sign),
        5: (a ^ sign) >= (b ^ sign),
        6: a < b,
        7: a >= b,
    }[word >> 12 & 7]
    sequential = pc + (4 if insn & 3 == 3 else 2)
    target = _direct_target(pc, word)
    assert successor == (target if taken else sequential), hex(pc)
    return (pc >> 1) & 1023, taken, target == sequential


class Targets:
    """Check the retired stack and the payloads presented to the fast BTB."""

    def __init__(self, cpu: Any, boot: int, image: bytes) -> None:
        """Start with an empty stack and the bytes of the boot program."""
        self.stack = cpu.gen_full_flush_ras.u_ras_flush_checkpoint
        self.fetch = cpu.if_stage_inst
        self.boot = boot
        self.image = image
        self.links: list[int] = []
        self.successors: set[tuple[int, int]] = set()
        self.counts: Counter[str] = Counter()

    def before_retirement(self, cycle: int) -> None:
        """Check the state after the preceding cycle's registered commits."""
        assert int(self.stack.ret_valid_count.value) == len(self.links), cycle
        if self.links:
            assert int(self.stack.ret_top.value) == self.links[-1], cycle

    def retire(self, pc: int, insn: int, successor: int) -> None:
        """Apply one reference instruction in program order."""
        call, pop = _links(_expanded(insn))
        self.successors.add((pc, successor))
        link = pc + (4 if insn & 3 == 3 else 2)
        if call and pop:
            self.counts["swap"] += 1
            if self.links:
                self.links[-1] = link
        elif call:
            self.counts["push"] += 1
            self.counts["overflow"] += len(self.links) == 16
            self.links = (self.links + [link])[-16:]
        elif pop:
            self.counts["pop"] += 1
            self.counts["empty_pop"] += not self.links
            if self.links:
                self.links.pop()

    def check_update(self, cycle: int) -> None:
        """Check the target, size and link hints of every emitted update."""
        fetch = self.fetch
        early = bool(int(fetch.btb_early_update_active_q.value))
        if not int(fetch.btb_update_q.value):
            assert not early, cycle
            return
        pc = int(fetch.btb_update_pc_q.value)
        pos = pc - self.boot
        assert 0 <= pos <= len(self.image) - 2 and pc % 2 == 0, (cycle, hex(pc))
        raw = int.from_bytes(self.image[pos : pos + 4], "little")
        word = _expanded(raw)
        op = word & 127
        compressed = raw & 3 != 3
        where = f"cycle {cycle} BTB update at {pc:#x}, instruction {word:#010x}"
        assert op in (0x63, 0x67, 0x6F), where
        assert int(fetch.btb_update_compressed_q.value) == compressed, where
        assert int(fetch.btb_update_jump_q.value) == (op != 0x63), where
        assert (
            int(fetch.btb_update_call_q.value),
            int(fetch.btb_update_return_q.value),
        ) == _links(word), where
        target = int(fetch.btb_update_target_q.value)
        taken = int(fetch.btb_update_taken_q.value)
        assert taken or op == 0x63, where
        assert target % 2 == 0, where
        if op != 0x67:
            assert target == _direct_target(pc, word), (where, hex(target))
        # Early recovery can train a younger, subsequently discarded path.
        # Only late updates must describe a retired PC and successor.
        if not early:
            successor = target if taken else pc + (2 if compressed else 4)
            assert (pc, successor) in self.successors, (where, hex(successor))
        self.counts["btb_early" if early else "btb_late"] += 1
        self.counts["btb_indirect" if op == 0x67 else "btb_direct"] += 1
