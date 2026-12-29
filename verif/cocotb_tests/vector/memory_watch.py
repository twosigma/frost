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

"""Observe fence drains and simultaneous vector/SoC-DMA line traffic."""

from collections import deque
from dataclasses import dataclass, field
import os
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

from cocotb_tests.test_real_program import cpu_clock
from cocotb_tests.vector.element_order import ElementOrder
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import unpack_commit

SRC, DST, COPY = 0x83400000, 0x83410000, 0x83420000
OLD_XOR = 0x1122334455667788


@dataclass
class Owner:
    """An allocation survives retirement until all sectors and VRF bytes finish."""

    tag: int
    store: bool
    killed: bool = False
    retired: bool = False
    phase: str = ""
    base: int = 0
    unissued: set[int] = field(default_factory=set)
    pending: set[int] = field(default_factory=set)
    returned: dict[int, int] = field(default_factory=dict)
    written: set[int] = field(default_factory=set)


@dataclass
class Access:
    """A complete client interval and its position in home order."""

    phase: str
    addr: int
    write: bool
    data: int
    start: int
    owner: Owner | None = None
    home: int = -1
    end: int = -1


def ordered(first: Access, second: Access) -> bool:
    """Order disjoint intervals by completion and resolve overlap at home."""
    assert first.end >= first.start and second.end >= second.start
    assert first.home >= 0 and second.home >= 0 and first.home != second.home
    if first.end < second.start:
        assert first.home < second.home
        return True
    if second.end < first.start:
        assert second.home < first.home
        return False
    return first.home < second.home


def pattern(offset: int, xor: int = 0) -> int:
    """Independent 32-byte program sector."""
    return sum(
        ((0x6B5A493827160000 + offset // 8 + i) ^ xor) << (64 * i) for i in range(4)
    )


def check_quiet(
    quiet: bool, live: bool, sync: bool, fence: bool, stall: bool, commit: bool
) -> None:
    """Compare pre-edge pins with retirement history, including the last live edge."""
    assert quiet == (not live), f"vector quiet={quiet} with retired work={live}"
    if live:
        assert not sync, "cache synchronization passed live vector memory"
        if fence:
            assert stall and not commit, "fence passed live vector memory"


class VectorMemoryWatch:
    """Check whole-register transfers, DMA races and translated vector fields."""

    def __init__(self, dut: Any) -> None:
        """Bind explicit paths only, sampling before rising-edge updates settle."""
        self.dut = dut
        top = dut.cpu_and_memory_subsystem
        self.cpu = top.cpu.hart.cpu_inst
        self.adapter = top.cpu.hart.uncached_adapter
        self.soc = top.soc
        self.rob = self.cpu.u_tomasulo.u_rob
        self.serializer = self.rob.rob_serializer_inst
        self.dma = top.soc.gen_cached_tier.dma_engine.engine
        self.home = top.cpu.cluster_memory.gen_coherent_tier.home
        self.unit = self.cpu.gen_vector_unit.u_vec_unit
        self.vmt = self.cpu.gen_vector_unit.u_vmt
        self.length = len(self.unit.vmu_xw_data)  # eight registers in bytes
        self.check_waits = os.environ.get("FROST_VEC_ORDER_CHECK_WAITS", "1") != "0"
        self.clear()

    def clear(self) -> None:
        """Build separate instruction and DMA sequences from the C program."""
        self.cycle = 0
        self.elements = ElementOrder(self.length)
        self.table: dict[int, Owner] = {}
        self.vector: dict[int, Access] = {}
        self.device: dict[int, Access] = {}
        self.history: dict[tuple[str, bool, int, bool], Access] = {}
        self.program: deque[tuple[str, int, bool]] = deque()
        self.transfers: deque[tuple[str, int, bool]] = deque()

        def group(phase: str, src: int, dst: int, length: int) -> None:
            for off in range(0, length, self.length):
                self.program.extend(
                    ((phase, src + off, False), (phase, dst + off, True))
                )

        def dma(phase: str, src: int, dst: int, length: int) -> None:
            for off in range(0, length, 32):
                self.transfers.extend(
                    ((phase, src + off, False), (phase, dst + off, True))
                )

        group("fetch", SRC, DST, self.length)
        group("walk", SRC, 0x83432000, self.length)
        group("doorbell", SRC, DST, self.length)
        dma("doorbell", DST + self.length - 32, COPY, 32)
        for phase, src, dst in (
            ("same", SRC, DST),
            ("separate", SRC, COPY),
            ("reader", DST, COPY),
            ("reverse", SRC, DST),
            ("writers", COPY, DST),
        ):
            n = self.length if phase == "reverse" else 4096
            group(phase, src, dst, n)
            dma(
                phase,
                DST if phase == "reverse" else SRC,
                COPY if phase == "reverse" else DST,
                n,
            )
        group("final", DST, COPY, 4096)
        self.count = dict(
            vector_req=0,
            vector_resp=0,
            dma_read=0,
            dma_write=0,
            dma_resp=0,
            overlap=0,
            shared=0,
            separate=0,
            fence=0,
            fence_i=0,
            sfence=0,
        )
        for vector_kind in ("load", "store"):
            for dma_kind in ("read", "write"):
                self.count[f"{vector_kind}_dma_{dma_kind}"] = 0
                self.count[f"{vector_kind}_dma_{dma_kind}_shared"] = 0

    def retirement(self) -> None:
        """Mirror speculative tag lifetime and the raw retirement handoff."""
        v, u, s = self.vmt, self.unit, self.serializer
        live = any(e.retired for e in self.table.values())
        committing = bool(self.rob.o_commit_valid_raw.value)
        if live or self.table or not self.cpu.vec_vmem_quiet.value:
            kind = (
                "sfence"
                if s.head_is_sfence.value
                else "fence_i"
                if s.head_is_fence_i.value
                else "fence"
                if s.head_is_fence.value
                else None
            )
            if live and kind:
                self.count[kind] += 1
            if self.check_waits:
                check_quiet(
                    bool(self.cpu.vec_vmem_quiet.value),
                    live,
                    bool(s.o_fence_i_sync_req.value),
                    kind is not None,
                    bool(s.o_commit_stall.value),
                    committing,
                )
        if not self.table and not v.i_alloc_valid.value:
            return
        idx = next((i for i in range(4) if i not in self.table), -1)
        head = int(v.i_head_tag.value)
        if committing:
            packet = unpack_commit(int(self.cpu.rob_commit_comb.value))
            assert packet["valid"] and packet["tag"] == head
            for e in self.table.values():
                if e.retired or e.killed or e.tag != packet["tag"]:
                    continue
                e.retired = True
                e.phase, e.base, store = self.program.popleft()
                assert store == e.store and not packet["exception"]
                e.unissued = set(range(e.base, e.base + self.length, 32))
        for i, e in list(self.table.items()):
            if e.killed:
                del self.table[i]
            elif not e.retired:
                e.killed = bool(
                    v.i_flush_all.value
                    or (
                        v.i_flush_en.value
                        and (e.tag - head) % 32 > (int(v.i_flush_tag.value) - head) % 32
                    )
                )
        if v.i_alloc_valid.value:
            assert idx >= 0 and int(v.o_alloc_idx.value) == idx
            insn = int(u.i_alloc_insn.value)
            assert insn & 127 in (7, 39)
            self.table[idx] = Owner(int(u.i_alloc_tag.value), insn & 127 == 39)

    def accept(
        self, rid: int, addr: int, write: bool, data: int, mask: int, vector: bool
    ) -> None:
        """Claim exactly one predicted sector before recording its data."""
        port = self.vector if vector else self.device
        assert rid not in port and addr % 32 == 0
        owner = None
        if vector:
            assert 2 <= rid <= 7
            matches = [
                e
                for e in self.table.values()
                if e.retired and e.store == write and addr in e.unissued
            ]
            assert len(matches) == 1, (self.cycle, rid, hex(addr), write, self.table)
            owner = matches[0]
            owner.unissued.remove(addr)
            owner.pending.add(rid)
            phase = owner.phase
            self.count["vector_req"] += 1
        else:
            phase, expected, store = self.transfers.popleft()
            assert rid == (2 if store else 1)
            assert (addr, write) == (expected, store), (
                phase,
                hex(addr),
                hex(expected),
                write,
            )
            self.count["dma_write" if write else "dma_read"] += 1
        if write or vector:
            assert mask == (0xFFFFFFFF if write else 0)
        key = (phase, vector, addr, write)
        assert key not in self.history, key
        port[rid] = self.history[key] = Access(
            phase, addr, write, data, self.cycle, owner
        )

    def response(self, rid: int, data: int, vector: bool) -> None:
        """Capture the actual reply, even on a final or adjacent response edge."""
        port = self.vector if vector else self.device
        op = port.pop(rid)
        assert op.start <= op.home <= self.cycle, (rid, op)
        op.end = self.cycle
        if not op.write:
            op.data = data
        if op.owner:
            e = op.owner
            e.pending.remove(rid)
            if not op.write:
                for i, b in enumerate(data.to_bytes(32, "little")):
                    e.returned[op.addr - e.base + i] = b
        self.count["vector_resp" if vector else "dma_resp"] += 1

    def finish(self) -> None:
        """Require every enabled byte of the eight destination registers."""
        u = self.unit
        if u.vmu_xw_en.value:
            size = self.length // 8
            off = (int(u.vmu_xw_addr.value) - 8) * size
            data = int(u.vmu_xw_data.value)
            mask = int(u.vmu_xw_be.value)
            assert 0 <= off < self.length and mask
            for i in range(size):
                if mask >> i & 1:
                    pos = off + i
                    owners = [
                        e
                        for e in self.table.values()
                        if pos in e.returned and pos not in e.written
                    ]
                    assert len(owners) == 1, (self.cycle, pos, owners)
                    assert data >> (8 * i) & 255 == owners[0].returned[pos]
                    owners[0].written.add(pos)
        done = int(u.o_vmt_done_mask.value)
        for i in range(4):
            if done >> i & 1:
                e = self.table.pop(i)
                assert e.retired and not e.pending and not e.unissued, (self.cycle, e)
                assert e.store or len(e.written) == self.length, (self.cycle, e)

    async def run(self) -> None:
        """Use one pre-update sample for retirement and all transfers."""
        c, d, h = self.cpu, self.dma, self.home
        while True:
            await RisingEdge(cpu_clock(self.dut))
            if int(c.rst_self.value):
                if self.cycle:
                    self.clear()
                continue
            self.cycle += 1
            # The scalar comparison after the last DMA readback drains all
            # owners before the first translated element run.
            if not (self.program or self.table or self.device or self.transfers):
                assert not d.i_dma_resp_valid.value and not d.o_dma_req_valid.value
                self.elements.sample(c, self.unit.u_head_mmu, self.adapter, self.soc)
                continue
            self.retirement()
            # The home reports its admission one cycle later. Both line
            # clients use DMARead/Write. src distinguishes hart from device.
            if h.o_accepted.value and int(h.o_accepted_opcode.value) in (7, 8):
                q = int(h.o_accepted_q.value)
                assert q >> 7 in (0, 2) and (q >> 5) & 3 == 3 and not q & 1
                addr = int(h.o_accepted_addr.value)
                port = self.vector if q >> 7 == 0 else self.device
                ops = [op for op in port.values() if op.addr == addr and op.home < 0]
                assert len(ops) == 1, (self.cycle, q, hex(addr), port)
                op = ops[0]
                assert op.write == (int(h.o_accepted_opcode.value) == 8)
                if port is self.vector:
                    assert self.vector[q >> 1 & 15] is op
                op.home = self.cycle - 1
            if c.i_ma_line_resp_valid.value and int(c.i_ma_line_resp_id.value) >= 2:
                assert not c.i_ma_line_resp_error.value
                self.response(
                    int(c.i_ma_line_resp_id.value),
                    int(c.i_ma_line_resp_data.value),
                    True,
                )
            if c.vec_lc_req_valid.value and c.vec_lc_req_ready.value:
                self.accept(
                    int(c.vec_lc_req_id.value),
                    int(c.vec_lc_req_addr.value),
                    bool(c.vec_lc_req_write.value),
                    int(c.vec_lc_req_data.value),
                    int(c.vec_lc_req_mask.value),
                    True,
                )
            if d.i_dma_resp_valid.value:
                assert not d.i_dma_resp_error.value
                self.response(
                    int(d.i_dma_resp_id.value), int(d.i_dma_resp_rdata.value), False
                )
            if d.o_dma_req_valid.value and d.i_dma_req_ready.value:
                self.accept(
                    int(d.o_dma_req_id.value),
                    int(d.o_dma_req_addr.value),
                    bool(d.o_dma_req_write.value),
                    int(d.o_dma_req_wdata.value),
                    int(d.o_dma_req_wstrb.value),
                    False,
                )
            self.finish()
            if self.vector and self.device:
                self.count["overlap"] += 1
                v = {op.addr for op in self.vector.values()}
                dma = {op.addr for op in self.device.values()}
                self.count["shared"] += bool(v & dma)
                self.count["separate"] += any(a != b for a in v for b in dma)
                for write, vector_kind in enumerate(("load", "store")):
                    va = {op.addr for op in self.vector.values() if op.write == write}
                    for dma_write, dma_kind in enumerate(("read", "write")):
                        da = {
                            op.addr
                            for op in self.device.values()
                            if op.write == dma_write
                        }
                        key = f"{vector_kind}_dma_{dma_kind}"
                        self.count[key] += bool(va and da)
                        self.count[key + "_shared"] += bool(va & da)

    def check_images(self) -> None:
        """Require exact data for each client operation, including overwritten versions."""

        def get(phase: str, vector: bool, addr: int, write: bool) -> Access:
            return self.history[phase, vector, addr, write]

        # The three fence cases also move eight complete registers. Check
        # every sector, including bytes outside the instruction or PTE used.
        doorbell = get("doorbell", False, DST + self.length - 32, False)
        last = pattern(self.length - 32)
        assert doorbell.data == last and get("doorbell", False, COPY, True).data == last
        pte = (0x83441000 >> 2) | 0xC7
        for offset in range(0, self.length, 32):
            code = [0x0000001300000013] * 4
            if offset == self.length - 32:
                code[-1] = 0x0000806702A00513
            for phase, dst, data in (
                ("fetch", DST, sum(word << (64 * i) for i, word in enumerate(code))),
                ("walk", 0x83432000, sum(pte << (64 * i) for i in range(4))),
                ("doorbell", DST, pattern(offset)),
            ):
                assert get(phase, True, SRC + offset, False).data == data
                store = get(phase, True, dst + offset, True)
                assert store.data == data
                if phase == "doorbell":
                    assert store.end < doorbell.start

        races = {"reader": 0, "reverse": 0, "writers": 0}

        def precedes(a: Access, b: Access) -> bool:
            if max(a.start, b.start) < min(a.end, b.end):
                races[a.phase] += 1
            return ordered(a, b)

        for offset in range(0, 4096, 32):
            new, old = pattern(offset), pattern(offset, OLD_XOR)
            src, dst, copy = SRC + offset, DST + offset, COPY + offset
            for phase in ("same", "separate", "reader", "writers"):
                assert get(phase, False, src, False).data == new
                assert get(phase, False, dst, True).data == new
            for phase in ("same", "separate"):
                assert get(phase, True, src, False).data == new
                assert (
                    get(phase, True, dst if phase == "same" else copy, True).data == new
                )
            rd = get("reader", True, dst, False)
            wr = get("reader", False, dst, True)
            expected = new if precedes(wr, rd) else old
            assert rd.data == expected == get("reader", True, copy, True).data, (rd, wr)
            if offset < self.length:
                rd = get("reverse", False, dst, False)
                wr = get("reverse", True, dst, True)
                assert get("reverse", True, src, False).data == wr.data == new
                expected = new if precedes(wr, rd) else 0
                assert rd.data == expected == get("reverse", False, copy, True).data, (
                    rd,
                    wr,
                )
            vec = get("writers", True, dst, True)
            dma = get("writers", False, dst, True)
            assert get("writers", True, copy, False).data == vec.data == old
            final = get("final", True, dst, False)
            assert final.start > max(vec.end, dma.end)
            expected = new if precedes(vec, dma) else old
            assert final.data == expected == get("final", True, copy, True).data, (
                final,
                vec,
                dma,
            )

        cocotb.log.info("Overlapping sectors by phase %s", races)
        assert all(races.values()), f"missing shared-sector overlap in {races}"

    def verify(self) -> None:
        """Require exercised ordering waits, concurrency, and balanced completions."""
        cocotb.log.info("Vector/DMA evidence: %s", self.count)
        assert not self.vector and not self.device, "unfinished coherent requests"
        assert not self.table and not self.program and not self.transfers
        self.check_images()
        self.elements.verify()
        cocotb.log.info("Matched %d translated vector fields", self.elements.replies)
        assert self.count["vector_req"] == self.count["vector_resp"] > 0
        assert (
            self.count["dma_read"] + self.count["dma_write"] == self.count["dma_resp"]
        )
        kinds = [
            "overlap",
            "shared",
            "separate",
            "load_dma_write_shared",
            "store_dma_read_shared",
        ]
        kinds += [f"{v}_dma_{d}" for v in ("load", "store") for d in ("read", "write")]
        if self.check_waits:
            kinds += ["fence", "fence_i", "sfence"]
        for kind in kinds:
            assert self.count[kind] > 0, f"did not exercise {kind}"
