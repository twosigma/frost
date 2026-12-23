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

"""Exercise vector streams, coherent stores and maintenance on one X3 cache hierarchy."""

from collections import Counter
from typing import Any

import cocotb

from config import RVY, RVY_TAG_TABLE_BYTES
from testrig import atomics, cmo

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, csr, load, store
from cocotb_tests.integration.test_l0_cached_store_race import FLAG, VALUE
from cocotb_tests.integration.test_rva23_memory import BOOT, FENCE, Machine

LINE = 64
PAGE = 4096
DATA = 0x8200_0000
COPY = 0x8300_0000
COLD = 0x8400_0000
# Loaded beside the racing stores, at L1D set indices that DATA's lines do
# not use.
RACE = 0x8500_0800


def pattern(lines: int, salt: int = 0) -> bytes:
    """Distinguish lines, lanes, and bytes within each lane."""
    return bytes((i * 37 + (i // LINE) * 11 + salt) & 255 for i in range(lines * LINE))


def setup(start: int) -> list[int]:
    """Enable VS, set VL to eight e64 elements and point x10 and x13 at the streams."""
    return (
        literal(10, start)
        + literal(13, COPY)
        + [
            addi(1, 0, 0x600),
            csr(0, 1, 0x300, 2),
            0xC1947057,  # vsetivli zero, 8, e64, m2, tu, mu
        ]
    )


def vle(index: int) -> int:
    """Load one line into register pair v[2*index] with vle64.v."""
    return 0x02057007 | (index << 8)  # vle64.v v[2*index], (x10)


def vse(register: int) -> int:
    """Store one line from register pair v[register] to x13 with vse64.v."""
    return 0x0206F027 | (register << 7)


def vmv_v_i(vd: int, imm: int) -> int:
    """Encode vmv.v.i."""
    return 0x5E003057 | (imm << 15) | (vd << 7)


def vxor_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode an unmasked vxor.vv."""
    return 0x2E000057 | (vs2 << 20) | (vs1 << 15) | (vd << 7)


def stream(count: int, first: int = 0) -> list[int]:
    """Read consecutive lines, leaving each result in a distinct register pair."""
    return [
        op for i in range(first, first + count) for op in (vle(i), addi(10, 10, LINE))
    ]


def save(count: int) -> list[int]:
    """Copy register pairs to a disjoint DDR window with vse64.v for DMA checking."""
    return [
        op for i in range(count) for op in (0x0206F027 | (i << 8), addi(13, 13, LINE))
    ]


async def check_image(s: Machine, addr: int, expected: bytes) -> None:
    """Compare all eight elements of every line via the external coherent port."""
    actual = await s.readback(addr, len(expected))
    for offset in range(0, len(expected), 8):
        got, want = actual[offset : offset + 8], expected[offset : offset + 8]
        assert got == want, (hex(addr + offset), got.hex(), want.hex())


class Combo(Machine):
    """Sample the integrated data prefetcher before each edge, including DMA cycles."""

    def __init__(self, dut: Any) -> None:
        """Use the cpu_top unit build's full visibility."""
        super().__init__(dut)
        tier = dut.cluster_memory.gen_coherent_tier
        self.agent = tier.gen_prefetch.agent
        self.home = tier.home
        self.hits: Counter[str] = Counter()
        self.requests: set[int] = set()

    def sample(self) -> None:
        """Count handshakes, excluding repeated valid cycles under backpressure."""
        a = self.agent
        if a.train_vector.value:
            self.hits["train_vector"] += 1
        if a.pf_req_valid.value and a.pf_req_ready.value:
            self.hits["pf_req_fired"] += 1
            self.requests.add(int(a.pf_req_addr.value))


@cocotb.test()
async def vector_read_l2_prefetch_training_and_age_rearm(dut: Any) -> None:
    """Cross a page, exhaust the hot-hit sample window, then restart on a cold fill."""
    s = Combo(dut)
    start = DATA + 4096 - 12 * LINE
    image = pattern(24)
    cold = pattern(4, 91)
    s.seed(start, image)
    s.seed(COLD, cold)
    body = setup(start) + literal(14, COLD)
    # Sixteen pairs fit at a time. The second group spans the page boundary.
    for count in (8, 16):
        body += stream(count) + save(count)
    # Reuse the last hot line without touching the copy area until after
    # the cold miss. Keep the hot loads together in one instruction line.
    body += [addi(10, 10, -LINE), FENCE]
    body += [addi(0, 0, 0)] * (-len(body) % 16)
    body += [vle(i) for i in range(10)]
    body += [addi(10, 14, 0)] + stream(4, 10) + save(14)
    a, h, hits = s.agent, s.home, s.hits
    expected_age = 0
    cold_refill = False
    rearmed = False

    def watch() -> None:
        nonlocal expected_age, cold_refill, rearmed
        s.sample()
        age = int(a.vector_age_q.value)
        assert age == expected_age, (s.cycle, age, expected_age)
        train = bool(a.train_vector.value)
        refill = bool(a.i_refill.value)
        addr = int(a.i_train_addr.value) & -LINE
        if a.train_hart.value and a.vector_read.value:
            assert train == (age < 8)
            assert bool(a.prefetcher.i_miss_valid.value) == train
            if age == 8 and addr == start + 23 * LINE:
                hits["vector_age_saturated"] += 1
            if rearmed and train and COLD <= addr < COLD + len(cold):
                hits["vector_age_rearmed"] += 1
        if cold_refill:
            assert refill and age == 8, (s.cycle, age, refill)
            rearmed = True
        cold_refill = bool(
            h.o_mem_req_valid.value
            and h.i_mem_req_ready.value
            and not h.o_mem_req_write.value
            and int(h.o_mem_req_addr.value) == COLD
        )
        expected_age = 0 if refill else age + int(train)

    s.watch = watch
    await s.start(body)
    await s.finish(16000)
    s.watch = None
    dut._log.info("24 lines + hot and cold reads: %s", dict(hits))
    assert hits["train_vector"] >= 8 and hits["pf_req_fired"] >= 4
    assert hits["vector_age_saturated"] and hits["vector_age_rearmed"]
    assert any(start <= addr < DATA + 4096 for addr in s.requests)
    assert any(DATA + 4096 <= addr < start + len(image) for addr in s.requests)
    assert any(COLD <= addr < COLD + len(cold) for addr in s.requests)
    await check_image(s, COPY, image + image[-LINE:] * 10 + cold)


@cocotb.test()
async def vector_prefetch_ddr_top_aperture_clamp(dut: Any) -> None:
    """Require the last eight DDR lines on AXI and forbid a carry into the alias."""
    s = Combo(dut)
    pkg = cocotb.packages.riscv_pkg
    base, end = int(pkg.DdrBase.value), int(pkg.DdrLimit.value)
    # An RVY build's tag table takes the end of DDR; its lines are read for tags.
    top = end - RVY_TAG_TABLE_BYTES
    start = top - 8 * LINE
    image = pattern(8)
    s.seed(start, image)
    reads: set[int] = set()

    def watch() -> None:
        s.sample()
        if dut.o_axi_arvalid.value and dut.i_axi_arready.value:
            addr = int(dut.o_axi_araddr.value)
            assert base <= addr < end, f"out-of-aperture AR {addr:#x}"
            reads.add(addr)
            s.hits["ar"] += 1
        if dut.i_axi_rvalid.value:
            assert int(dut.i_axi_rresp.value) < 2, "AXI read error"
            s.hits["r"] += int(dut.o_axi_rready.value)
        if dut.i_axi_bvalid.value:
            assert int(dut.i_axi_bresp.value) < 2, "AXI write error"
            s.hits["b"] += int(dut.o_axi_bready.value)

    s.watch = watch
    await s.start(setup(start) + stream(8) + save(8))
    await s.finish(8000)
    await check_image(s, COPY, image)
    assert set(range(start, top, LINE)) <= reads
    assert top - LINE in s.requests
    assert s.requests <= set(range(start, top, LINE)), sorted(s.requests)
    assert s.hits["r"] == s.hits["ar"] and s.hits["b"]
    dut._log.info("DDR top %#x: %s", top, dict(s.hits))


@cocotb.test()
async def vector_prefetch_stream_ends_with_cached_memory(dut: Any) -> None:
    """Follow a stream that may cross pages up to the last line of cached memory.

    After two page crossings the prefetcher reads ahead into the next page: the
    stream makes them before its last page but one. The prefetcher must read
    ahead into the last page and never past it. In an RVY build the tag
    table follows, and a request for one of its lines stops the machine.
    """
    s = Combo(dut)
    top = int(cocotb.packages.riscv_pkg.DdrLimit.value) - RVY_TAG_TABLE_BYTES
    last_page = top - PAGE
    lines = 3 * PAGE // LINE + 8
    start = top - lines * LINE
    image = pattern(lines)
    s.seed(start, image)
    demand = 0
    ahead: set[int] = set()

    def watch() -> None:
        nonlocal demand
        s.sample()
        a = s.agent
        if a.train_hart.value and a.vector_read.value:
            demand = max(demand, int(a.i_train_addr.value) & -LINE)
        if a.pf_req_valid.value and a.pf_req_ready.value:
            addr = int(a.pf_req_addr.value)
            assert start <= addr < top, (
                f"prefetch of {addr:#x}, memory ends at {top:#x}"
            )
            if demand < last_page:
                ahead.add(addr)

    s.watch = watch
    # x12 ends the stream. v2 accumulates every line, to show each was read.
    body = setup(start) + literal(12, top) + [vmv_v_i(2, 0)]
    loop = [vle(0), addi(10, 10, LINE), vxor_vv(2, 2, 0)]
    loop.append(atomics.branch("bne", 10, 12, -4 * len(loop)).word)
    # Time for a prefetch past the end to reach the home and memory.
    idle = literal(14, 400) + [addi(14, 14, -1)]
    idle.append(atomics.branch("bne", 14, 0, -4).word)
    await s.start(body + loop + idle + [vse(2)])
    await s.finish(40000)
    s.watch = None
    dut._log.info("cached memory ends at %#x: %s", top, dict(s.hits))
    assert demand == top - LINE
    assert any(last_page <= addr < top for addr in ahead), "no read ahead of the page"
    assert top - LINE in s.requests
    assert all(start <= addr < top for addr in s.requests), [
        hex(addr) for addr in sorted(s.requests) if not start <= addr < top
    ]
    folded = bytearray(LINE)
    for offset, byte in enumerate(image):
        folded[offset % LINE] ^= byte
    await check_image(s, COPY, bytes(folded))


@cocotb.test()
async def combo_prefetch_dma_l0store_write_overlap_race(dut: Any) -> None:
    """Keep prefetched lines live across CMOs and race stores and loads against DMA."""
    s = Combo(dut)
    original = pattern(16)
    expected = bytearray(original)
    s.seed(DATA, original)
    race = pattern(16, 57)
    s.seed(RACE, race)
    split = 8 * LINE
    dma_base = DATA + split
    inval, flush = DATA + 4 * LINE, DATA + 6 * LINE
    # Delay line 2 so the prefetches can get ahead of the fence. Keep
    # lines 4 and 6 outstanding through their respective CMO requests.
    # Only delay the first read of each line, allowing other IDs to pass.
    delays = {DATA + 2 * LINE: 100, inval: 360, flush: 780}
    s.read_delay = lambda addr: delays.pop(addr, 12)
    body = setup(DATA) + literal(11, FLAG) + literal(5, VALUE)
    body += [addi(9, 10, 0), addi(6, 10, inval - DATA), addi(7, 10, flush - DATA)]
    body += stream(3) + [FENCE, cmo.cbo("cbo.inval", 6).word]
    body += stream(2, 3) + [cmo.cbo("cbo.flush", 7).word]
    body += stream(3, 5) + [FENCE]
    # Give the hart a private copy of a prefetched DMA destination.
    warm = BOOT + 4 * len(body)
    body += [load(20, 10, 0, 3), FENCE]
    # Follow each store with a load of a line nothing else accesses. Those
    # loads give the L1D grants and lookups of their own to start behind the
    # store writes, so write overlap does not depend on one exact timing.
    body += literal(12, RACE)
    race_loads: dict[int, int] = {}
    for off in range(0, split, LINE):
        body += [store(5, 9, off, 3), load(21, 9, off + 32, 3), load(24, 12, off, 3)]
        race_loads[BOOT + 4 * (len(body) - 1)] = off
        expected[off : off + 8] = VALUE.to_bytes(8, "little")
    # Separate the byte stores so the write buffer cannot combine them
    # with the dword allocations before they reach L0.
    body += [FENCE]
    for off in range(0, split, LINE):
        body += [store(5, 9, off + 3, 0), load(24, 12, split + off, 3)]
        race_loads[BOOT + 4 * (len(body) - 1)] = split + off
        expected[off + 3] = VALUE & 255
    # The flag poll retires only once the stores above are done.
    body += [FENCE]
    poll = BOOT + 4 * len(body)
    # Order subsequent consumers after the last external write response.
    body += [load(14, 11, 0, 2), atomics.branch("beq", 14, 0, -4).word, FENCE]
    after = BOOT + 4 * len(body)
    body += [load(23, 10, 0, 3)]
    body += stream(8, 8) + save(16) + [FENCE]
    scalar = BOOT + 4 * len(body)
    body += [load(22, 9, off, 3) for off in range(0, len(original), 8)]
    body += [addi(10, 9, 0), FENCE] + stream(16) + save(16) + [FENCE]

    hits, h, a = s.hits, s.home, s.agent
    l0, l1d = s.lq.u_l0_cache, s.cache.l1d
    pending: dict[int, int] = {}
    prefetched: set[int] = set()
    maintenance: list[tuple[int, int]] = []
    dma_active = False

    def watch() -> None:
        s.sample()
        if dma_active:
            if (
                l1d.next_grant_q.value
                or l1d.next_store_q.value
                or l1d.next_read_q.value
            ):
                hits["write_overlap"] += 1
            if l0.s_update.value:
                hits["l0_store_update"] += 1
                if int(l0.s_strb.value) == 0x08:
                    hits["l0_byte_update"] += 1
            if (
                l0.i_invalidate_line_valid.value
                and int(l0.i_invalidate_line_addr.value) == dma_base
            ):
                hits["dma_invalidate"] += 1
        # A prefetch identity can be released before its fill returns.
        # Track the memory slot from read acceptance through the response.
        if (
            h.o_mem_req_valid.value
            and h.i_mem_req_ready.value
            and not h.o_mem_req_write.value
        ):
            slot = int(h.o_mem_req_id.value)
            if int(h.fill_prefetch_q.value) >> slot & 1:
                addr = int(h.o_mem_req_addr.value)
                prefetched.add(addr)
                pending[slot] = addr
        if a.i_train_valid.value and int(a.i_train_opcode.value) in (12, 13):
            addr = int(a.i_train_addr.value)
            maintenance.append((int(a.i_train_opcode.value), addr))
            assert addr in pending.values(), (s.cycle, hex(addr), pending)
            hits["cmo_during_prefetch"] += 1
        if h.i_mem_resp_valid.value:
            pending.pop(int(h.i_mem_resp_id.value), None)

    s.watch = watch
    await s.start(body)
    await s.wait_for(lambda: bool(s.retired[warm]), 8000)
    assert s.result(warm, 20) == int.from_bytes(original[split : split + 8], "little")
    # Require actual prefetch reads of all eight lines before issuing DMA.
    # DMA activity itself pauses new prefetches in the cluster.
    targets = set(range(dma_base, DATA + len(original), LINE))
    assert targets <= prefetched, [hex(addr) for addr in targets - prefetched]
    assert hits["train_vector"] >= 8 and hits["pf_req_fired"] >= 4
    # InvalBlock, FlushBlock; an RVY build executes CBO.INVAL as CBO.FLUSH.
    assert maintenance == [(12 if RVY else 13, inval), (12, flush)]
    dma_active = True
    # Rewrite the destinations until the program reaches its flag poll, so the
    # stores and loads above run against DMA traffic whatever the timing.
    for _ in range(8):
        for addr in range(dma_base, DATA + len(original), 32):
            off = addr - DATA
            payload = bytes(b ^ 0xA5 for b in original[off : off + 32])
            await s.dma(addr, int.from_bytes(payload, "little"), strobe=0xFFFF_FFFF)
            expected[off : off + 32] = payload
        if s.retired[poll]:
            break
    else:
        raise AssertionError("the program did not reach its flag poll during DMA")
    dma_active = False
    s.memory[FLAG] = 1
    await s.finish(16000)
    s.watch = None
    dut._log.info("DMA overwrote %d prefetched lines: %s", len(targets), dict(hits))
    got = s.result(after, 23)
    want = int.from_bytes(expected[split : split + 8], "little")
    assert got == want, (
        f"post-DMA load at {dma_base:#x}: got {got:#x}, expected {want:#x}"
    )
    for i, off in enumerate(range(0, len(expected), 8)):
        got = s.result(scalar + 4 * i, 22)
        want = int.from_bytes(expected[off : off + 8], "little")
        assert got == want, (hex(DATA + off), hex(got), hex(want))
    for pc, off in race_loads.items():
        got = s.result(pc, 24)
        want = int.from_bytes(race[off : off + 8], "little")
        assert got == want, (hex(RACE + off), hex(got), hex(want))
    await check_image(
        s, COPY, original[:split] + bytes(expected[split:]) + bytes(expected)
    )
    await check_image(s, DATA, bytes(expected))
    assert hits["write_overlap"] and hits["dma_invalidate"]
    assert 0 < hits["l0_byte_update"] < hits["l0_store_update"]
