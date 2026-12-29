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

"""Reference access stream for vec_order_test's translated element runs."""

from collections import deque
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Field:
    """One naturally aligned halfword, with the value at its issue point."""

    addr: int
    value: int
    store: bool


def attempts(vlen: int) -> deque[tuple[int, deque[Field]]]:
    """Enumerate the faulting prefix and the retry independently of the DUT."""
    result: deque[tuple[int, deque[Field]]] = deque()
    half = vlen // 32
    for boundary in (0x29000, 0x83451000):
        for reverse in (False, True):
            for nf in (1, 2):
                for store in (False, True):
                    for masked in (False, True):
                        # Compare nf, mew, mop, vm, width, vd and opcode. The
                        # scalar base and stride registers are compiler choices.
                        high = ((nf - 1) << 4) | (4 if reverse else 6) | int(not masked)
                        word = high << 25 | 5 << 12 | 8 << 7 | (39 if store else 7)
                        if not reverse:
                            word |= 16 << 20  # v16 supplies the repeated indices.
                        for retry in (False, True):
                            fields: deque[Field] = deque()
                            for lane in range(half - int(masked)):
                                i = lane + half * retry
                                if reverse:
                                    row = half - i - 1
                                elif retry:
                                    row = (-1, 0, -1, -1)[lane % 4]
                                else:
                                    row = (0, 1, 0, 3)[lane % 4]
                                for f in range(nf):
                                    addr = boundary + row * 64 + 30 + 2 * f
                                    value = (
                                        (0x4100, 0x5100)[f] + i
                                        if store
                                        else (0x3200 if retry else 0x1200)
                                        + 2 * (row + half)
                                        + f
                                    )
                                    fields.append(Field(addr, value, store))
                            result.append((word, fields))
    return result


class ElementOrder:
    """Require a reply before any later field can issue or the attempt can finish."""

    def __init__(self, vlen: int) -> None:
        """Build the two physical paths and all sixteen encodings per path."""
        self.expected = attempts(vlen)
        self.pending: tuple[int, Field] | None = None
        self.replies = 0
        self.written = False

    def issue(
        self, rid: int, addr: int, store: bool, size_or_mask: int, data: int
    ) -> None:
        """Match a BRAM pulse (ID zero) or an accepted VMU sector request."""
        assert self.pending is None, ("overlap", self.pending)
        assert self.expected and self.expected[0][1], ("extra field", hex(addr))
        field = self.expected[0][1].popleft()
        cached = field.addr >= 0x80000000
        assert (rid >= 2 if cached else rid == 0) and store == field.store, (
            rid,
            store,
            field,
        )
        assert addr == (field.addr & ~31 if cached else field.addr), (hex(addr), field)
        if cached:
            offset = field.addr % 32
            assert size_or_mask == (3 << offset if store else 0), (size_or_mask, field)
            if store:
                assert data >> (8 * offset) & 65535 == field.value, ("store", field)
        else:
            assert size_or_mask == 1, ("size", field)
        self.pending = rid, field

    def bram_write(self, addr: int, mask: int, data: int) -> None:
        """Check even a scatter overwritten by a later lane at the same address."""
        assert self.pending and self.pending[0] == 0
        field = self.pending[1]
        offset = field.addr % 8
        assert field.store and not self.written, ("unexpected write", field)
        assert addr == field.addr and mask == 3 << offset, (addr, mask, field)
        assert data >> (8 * offset) & 65535 == field.value, ("store", field)
        self.written = True

    def reply(self, rid: int, data: int = 0) -> None:
        """Consume exactly the request that owns this response."""
        assert self.pending and self.pending[0] == rid, ("reply", rid, self.pending)
        field = self.pending[1]
        if not field.store:
            offset = field.addr % (32 if rid else 8)
            assert data >> (8 * offset) & 65535 == field.value, ("load", field)
        elif not rid:
            assert self.written, ("missing write", field)
            self.written = False
        self.pending = None
        self.replies += 1

    def complete(self, word: int) -> None:
        """Do not let a retry hide a missing or duplicated prefix."""
        assert self.pending is None and self.expected, ("completion", self.pending)
        encoding, fields = self.expected.popleft()
        assert not fields, ("missing field", fields[0])
        mask = 0xFFF07FFF if encoding & (1 << 26) else 0xFE007FFF
        assert word & mask == encoding, (hex(word), hex(encoding))

    def sample(self, cpu: Any, head: Any, adapter: Any, soc: Any) -> None:
        """Use the same pre-edge sample as the DMA observer."""
        if head.o_unc_req_valid.value:
            self.issue(
                0,
                int(head.o_unc_req_addr.value),
                bool(head.o_unc_req_write.value),
                int(head.o_unc_req_size.value),
                0,
            )
        if cpu.vec_lc_req_valid.value and cpu.vec_lc_req_ready.value:
            self.issue(
                int(cpu.vec_lc_req_id.value),
                int(cpu.vec_lc_req_addr.value),
                bool(cpu.vec_lc_req_write.value),
                int(cpu.vec_lc_req_mask.value),
                int(cpu.vec_lc_req_data.value),
            )
        if self.pending and not self.pending[0]:
            strobe = int(soc.data_memory_byte_write_enable_registered.value)
            if strobe:
                self.bram_write(
                    int(soc.data_memory_address_registered.value),
                    strobe,
                    int(soc.data_memory_write_data_registered.value),
                )
        if head.i_unc_resp_valid.value:
            self.reply(0, int(adapter.o_read_data.value))
        if cpu.i_ma_line_resp_valid.value and int(cpu.i_ma_line_resp_id.value) >= 2:
            assert not cpu.i_ma_line_resp_error.value
            self.reply(
                int(cpu.i_ma_line_resp_id.value), int(cpu.i_ma_line_resp_data.value)
            )
        if head.o_cdb_done.value:
            self.complete(int(head.insn_q.value))

    def verify(self) -> None:
        """Require both halves of every program case."""
        assert not self.expected and not self.pending, (
            "incomplete",
            len(self.expected),
        )
