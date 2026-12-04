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

"""FROST companions for the RVA23 cached memory properties.

Run ./scripts/frost.py cocotb rva23_cached_memory for all seven tests.
Select one with --testcase and its lowercase extension name, or use
--testcase 'test_byte_.*' for the two directed byte matrices. cpu_top boots
from cached DDR backed by the integration bench's sparse AXI memory. All
instructions use the real fetch path, including the short programs below.
"""

from collections import defaultdict
from collections.abc import Callable
from typing import Any

import cocotb

from config import RVY
from testrig import atomics, cmo, mmu

from cocotb_tests.byte_coverage import Cases
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.integration import rva23_memory as ref
from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import addi, load, store

BOOT = 0x8100_0000
DONE = 0x4000_0000
FENCE = 0x0FF0000F
SPIN = 0x0000006F


class Machine(System):
    """Run one snippet and collect both retirement slots and external effects."""

    def __init__(self, dut: Any) -> None:
        """Use X3's production memory map and coherent DMA port."""
        super().__init__(dut)
        self.boot = BOOT
        self.cpu = dut.hart.cpu_inst
        self.cache = dut.hart.gen_coherent_tier.hart_cache
        self.lq = self.cpu.u_tomasulo.u_lq
        self.retired: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
        self.watch: Callable[[], None] | None = None
        self.dma_accepts: list[int] = []
        self.hold_read: int | None = None
        self.held_read: tuple[int, int, int, int] | None = None

    async def step(self, reset: bool = False) -> None:
        """Optionally delay one AXI read response to place a competing DMA."""
        await super().step(reset)
        if self.hold_read is not None and self.transactions:
            cycle, kind, pa, *_ = self.transactions[-1]
            if cycle == self.cycle and kind == "read" and pa == self.hold_read:
                assert self.held_read is None
                self.held_read = self.reads.pop()

    def release(self) -> None:
        """Return the original bytes and ID of the delayed AXI response."""
        assert self.held_read is not None, self.hold_read
        _, ident, value, status = self.held_read
        self.reads.append((self.cycle, ident, value, status))
        self.hold_read = None
        self.held_read = None

    def observe(self) -> None:
        """Sample before the edge, including cycles spent in DMA helpers."""
        cpu = self.cpu
        if int(cpu.dbg_trap_taken_raw.value):
            # ExcMemReplay restarts a speculative load after an invalidation.
            # It must not become an architectural exception.
            cause = int(cpu.dbg_trap_cause_internal.value)
            assert int(cpu.trap_no_csr.value) and cause == 24, (
                hex(int(cpu.dbg_trap_pc_internal.value)),
                cause,
            )
        for name in ("dbg_commit", "dbg_commit_2"):
            if int(getattr(cpu, name + "_valid").value):
                pc = int(getattr(cpu, name + "_pc").value)
                rd = (
                    int(getattr(cpu, name + "_dest_reg").value)
                    if int(getattr(cpu, name + "_dest_valid").value)
                    else 0
                )
                value = int(getattr(cpu, name + "_value").value)
                self.retired[pc].append((self.cycle, rd, value))
        if int(self.dut.i_coherent_req_valid.value) and int(
            self.dut.o_coherent_req_ready.value
        ):
            self.dma_accepts.append(self.cycle)
        if self.watch:
            self.watch()

    async def start(self, body: list[int]) -> None:
        """Append a completion store and reset without injecting instructions."""
        self.program(body + [0x40000E37, store(0, 28, 0, 3), SPIN])
        await self.reset()
        self.before_edge = self.observe

    async def wait_for(self, event: Callable[[], bool], limit: int = 4000) -> None:
        """Fail a missing witness even if the program reports completion."""
        for _ in range(limit):
            if event():
                return
            await self.step()
        raise AssertionError(
            f"timeout at {self.cycle}, last AXI {self.transactions[-4:]}"
        )

    async def finish(self, limit: int = 4000) -> None:
        """Check the ordered MMIO marker and the cached boot transaction."""
        assert await self.until_write(DONE, limit) == 0
        assert any(
            kind == "read" and pa == BOOT and size == 6 and cache == 15
            for _, kind, pa, size, cache, _ in self.transactions
        )

    def result(self, pc: int, dest: int) -> int:
        """Return a single architectural result from the specified instruction."""
        [(cycle, rd, value)] = self.retired[pc]
        assert rd == dest, (hex(pc), cycle, rd, dest)
        return value

    def seed(self, pa: int, data: bytes | bytearray) -> None:
        """Initialize the non-coherent image before reset."""
        self.memory.update(enumerate(data, pa))

    async def readback(self, pa: int, count: int) -> bytes:
        """Read complete sectors through independent coherent requests."""
        assert pa % 32 == count % 32 == 0
        data = bytearray()
        for addr in range(pa, pa + count, 32):
            data.extend((await self.dma(addr)).to_bytes(32, "little"))
        return bytes(data)


@cocotb.test()
async def zic64b(dut: Any) -> None:
    """Operate from each sector with distinct dirty and backing guard blocks."""
    block = 0x8200_0040
    src = 0x8200_1000
    for kind, offset in ref.CBO_CASES:
        s = Machine(dut)
        s.seed(block - 64, ref.COLD)
        s.seed(src, ref.DIRTY)
        body = literal(4, block) + literal(5, src)
        for i in range(0, 192, 8):
            body += [load(6, 5, i, 3), store(6, 4, i - 64, 3)]
        # Establish the dirty bytes before INVAL can discard them, even if
        # an erroneous store path happened to leave the cold image intact.
        body.append(FENCE)
        pre = BOOT + 4 * len(body)
        body += [load(8, 4, i, 3) for i in range(0, 64, 8)]
        cbo = cmo.cbo("cbo." + kind, 7).word
        body += [addi(7, 4, offset), FENCE, cbo, FENCE]
        first_load = BOOT + 4 * len(body)
        body += [load(8, 4, i, 3) for i in range(-64, 128, 8)]
        probes = []
        twins = []
        cache = s.cache.l1d

        def watch() -> None:
            if int(cache.o_twin_push.value):
                twins.append(int(cache.o_twin_push_addr.value))
            if int(cache.i_p_valid.value) and int(cache.o_p_ready.value):
                p = unpack(
                    int(cache.i_p.value), (2, 6, 1, len(cache.i_address), 2, 2, 9, 5, 3)
                )
                # Exclude the instruction stream's own snapshot probes.
                if block - 64 <= p[3] < block + 128:
                    probes.append((p[0], p[3]))

        s.watch = watch
        await s.start(body)
        await s.finish()
        # ProbeRead for clean, ProbeInvalidate for flush and invalidate.
        # Capture before the checking DMA reads cause their own probes.
        s.watch = None
        # An RVY build executes CBO.INVAL as CBO.FLUSH.
        effect = "flush" if RVY and kind == "inval" else kind
        assert twins == ([block + 32] if kind == "zero" else [])
        assert [pa for _, pa in s.completed_writes] == (
            [block] if effect in ("clean", "flush") else []
        )
        assert (
            b"".join(s.result(pre + 4 * i, 8).to_bytes(8, "little") for i in range(8))
            == ref.DIRTY[64:128]
        )
        if kind != "zero":
            opcode = int(kind != "clean")
            assert sorted(probes) == [(opcode, block), (opcode, block + 32)], probes
        backing = bytes(s.memory[p] for p in range(block - 64, block + 128))
        loads = b"".join(
            s.result(first_load + 4 * i, 8).to_bytes(8, "little") for i in range(24)
        )
        ref.check_block(effect, loads, backing)
        if kind in ("inval", "flush"):
            ref.challenge_external(17, int(effect == "flush"), bool(s.completed_writes))
        assert await s.readback(block - 64, 192) == loads
        dut._log.info("cbo.%s +%d CPU, DMA and AXI guards checked", kind, offset)


@cocotb.test()
async def za64rs(dut: Any) -> None:
    """Watch the reservation itself around a one-byte DMA write, without SC."""
    base = 0x8200_0000
    for width, offset in ref.RESERVATIONS:
        s = Machine(dut)
        s.seed(base, ref.COLD)
        body = literal(4, base)
        lr = BOOT + 4 * len(body)
        await s.start(body + [atomics.lr(5, 4, width).word, SPIN])
        await s.wait_for(lambda: bool(s.retired[lr]))
        assert s.result(lr, 5) == int.from_bytes(ref.COLD[:width], "little")
        held: list[bool] = []
        cuts = []
        lq = s.lq

        def watch() -> None:
            assert not int(lq.i_sc_clear_reservation.value)
            if int(lq.coh_reservation_inval.value):
                assert int(lq.i_coh_inval_addr.value) == base
                cuts.append(len(held))
            valid = bool(lq.o_reservation_valid.value)
            if valid:
                assert int(lq.o_reservation_addr.value) == base
                assert 1 << int(lq.o_reservation_size.value) == width
            held.append(valid)

        s.watch = watch
        await s.step()
        lane = offset % 32
        await s.dma(base + offset - lane, 0xED << (8 * lane), strobe=1 << lane)
        await s.step()
        s.watch = None
        ref.check_reservation(offset, held, cuts)
        if offset in (31, 64):
            ref.challenge_external(14, offset, held[-1])
        expected = bytearray(ref.COLD[:96])
        expected[offset] = 0xED
        assert await s.readback(base, 96) == expected
        dut._log.info(
            "LR%d DMA +%d held=%s cancellation edges=%s",
            width * 8,
            offset,
            held[-1],
            cuts,
        )


@cocotb.test()
async def ziccrse(dut: Any) -> None:
    """Force a real retry in a four-instruction constrained LR/SC loop."""
    for width, pa in ref.LRSC_CASES:
        s = Machine(dut)
        sector, lane = pa & -32, pa % 32
        seed = bytearray(ref.DIRTY[:32])
        s.seed(sector, seed)
        body = literal(4, pa)
        # Put LR and ADDI at the end of the first 64-byte AXI line. Delay the
        # next AXI beat until DMA has invalidated the live reservation.
        body += [addi(0, 0, 0)] * (14 - len(body))
        lr_pc = BOOT + 56
        sc_pc = BOOT + 64
        body += [
            atomics.lr(5, 4, width, aq=1).word,
            addi(7, 5, 1),
            atomics.sc(6, 7, 4, width, rl=1).word,
            atomics.branch("bne", 6, 0, -12).word,
            load(8, 4, 0, 2 if width == 4 else 3),
        ]
        s.hold_read = sc_pc
        await s.start(body)
        await s.wait_for(
            lambda: s.held_read is not None and bool(s.lq.o_reservation_valid.value)
        )
        assert int(s.lq.o_reservation_addr.value) == pa
        await s.dma(sector, 0x59 << (8 * lane), strobe=1 << lane)
        assert not int(s.lq.o_reservation_valid.value)
        assert not s.retired[sc_pc]
        stop = s.cycle
        s.release()
        await s.finish(ref.PROGRESS_LIMIT)
        before = int.from_bytes(seed[lane : lane + width], "little")
        seed[lane] = 0x59
        after = int.from_bytes(seed[lane : lane + width], "little")
        assert all(rd == 5 for _, rd, _ in s.retired[lr_pc])
        assert all(rd == 6 for _, rd, _ in s.retired[sc_pc])
        lrs = [value for _, _, value in s.retired[lr_pc]]
        scs = [value for _, _, value in s.retired[sc_pc]]
        elapsed = s.retired[sc_pc][-1][0] - stop
        data = await s.readback(sector, 32)
        final = int.from_bytes(data[lane : lane + width], "little")
        ref.check_progress(width, before, after, lrs, scs, elapsed, final)
        seed[lane : lane + width] = final.to_bytes(width, "little")
        assert data == seed
        assert s.result(sc_pc + 8, 8) == ref.extend(final, width)
        dut._log.info(
            "LR/SC%d %#x retries=%d progress=%d cycles",
            width * 8,
            pa,
            len(scs) - 1,
            elapsed,
        )


@cocotb.test()
async def ziccif(dut: Any) -> None:
    """Race an aligned instruction refill with a complete four-byte replacement."""
    old = addi(10, 0, 0x135)
    new = atomics.alu_imm("xori", 11, 9, 0x6CA).word
    replacements = (new, old, new, old)
    for offset in ref.FETCH_OFFSETS:
        s = Machine(dut)
        target = 0x8300_0000 + offset
        sector, lane = target & -32, target % 32
        s.program([old, atomics.jalr(0, 1, 0).word], target)
        call = atomics.jalr(1, 4, 0).word
        body = literal(4, target) + [0x40000937, addi(9, 0, 0x517), call]
        # Each replacement has two fresh calls. The first races the writer,
        # the second follows DMA completion and another FENCE.I. A Device
        # read gives the DMA time to finish. Check the actual order below.
        for _ in replacements:
            body += [
                atomics.FENCE_I.word,
                call,
                load(17, 18, 0, 3),
                atomics.FENCE_I.word,
                call,
            ]
        cache = s.cache
        cpu = s.cpu
        fills = []
        pending = {}
        decoded = []
        fences = []

        def request() -> bool:
            return (
                bool(cache.if_req_valid.value)
                and bool(cache.if_req_ready.value)
                and int(cache.if_req_addr.value) == sector
            )

        def watch() -> None:
            if request():
                pending[int(cache.if_req_id.value)] = s.cycle
            if (
                int(cache.if_resp_valid.value)
                and int(cache.if_resp_id.value) in pending
            ):
                start = pending.pop(int(cache.if_resp_id.value))
                assert not int(cache.if_resp_error.value)
                word = (int(cache.if_resp_data.value) >> (8 * lane)) & 0xFFFF_FFFF
                fills.append((start, s.cycle, word))
            if (
                int(cpu.dbg_rob_alloc_valid.value)
                and int(cpu.dbg_rob_alloc_pc.value) == target
            ):
                assert int(cpu.dbg_id_pc.value) == target
                decoded.append(int(cpu.dbg_id_instr.value))
            if int(cpu.o_fence_i_flush.value):
                fences.append(s.cycle)

        s.watch = watch
        await s.start(body)
        completed = []
        for i, word in enumerate(replacements):
            await s.wait_for(lambda: len(s.retired[target]) == 2 * i + 1)
            await s.wait_for(request)
            # Vary the phase relative to the I-side ReadOnceIF request.
            for _ in range(i):
                await s.step()
            await s.dma(sector, word << (8 * lane), strobe=15 << lane)
            completed.append(s.cycle)
        await s.finish()
        results = s.retired[target]
        assert (
            len(fills) == len(decoded) == len(results) == 1 + 2 * len(replacements)
        ), (fills, decoded, results)
        accepted = s.dma_accepts
        assert len(fences) == 2 * len(replacements) and len(accepted) == len(
            replacements
        )
        for i, ((start, end, fill), instruction, (commit, rd, value)) in enumerate(
            zip(fills, decoded, results, strict=True)
        ):
            assert start < end < commit
            if i == 0:
                published = old
            elif i % 2:
                assert fences[i - 1] < start <= accepted[i // 2] < end
                published = None
            else:
                assert completed[i // 2 - 1] < fences[i - 1] < start
                published = replacements[i // 2 - 1]
            ref.check_fetch(fill, instruction, rd, value, published)
        dut._log.info("fetch %#x DMA cycles=%s fills=%s", target, accepted, fills)


def remapped_amo(
    s: Machine, op: str, width: int, pa: int, previous: int, order: int
) -> tuple[list[int], int, int]:
    """Warm two Sv39 translations, change one leaf, and access both aliases."""
    root, middle, leaves = 0x8400_0000, 0x8400_1000, 0x8400_2000
    offset = pa % 4096
    va = 0x200000 + offset
    s.seed(previous, ref.COLD[:width])
    for address, pte in (
        (root, mmu.make_pte(middle, 1)),
        (middle + 8, mmu.make_pte(leaves, 1)),
        (leaves, mmu.make_pte(previous, 0xC7)),
        (leaves + 8, mmu.make_pte(pa, 0xC7)),
    ):
        s.seed(address, pte.to_bytes(8, "little"))

    size = 2 if width == 4 else 3
    # MPRV with MPP=S translates data through the production DTLB and walker.
    # Return to physical addressing for the PTE store and completion marker.
    translated = mmu.csrw("mstatus", 9).word
    physical = mmu.csrw("mstatus", 0).word
    body = literal(4, va) + literal(5, va + 4096) + literal(7, ref.OPERAND)
    body += literal(9, mmu.MSTATUS_MPRV | mmu.MSTATUS_MPP_S)
    body += literal(10, mmu.make_satp(0, root))
    body += literal(11, leaves) + literal(12, mmu.make_pte(pa, 0xC7))
    body += [mmu.csrw("satp", 10).word, mmu.sfence_vma().word, translated]
    warm_pc = BOOT + 4 * len(body)
    body += [
        load(13, 4, 0, size),
        load(14, 5, 0, size),
        physical,
        store(12, 11, 0, 3),
        mmu.sfence_vma(4).word,
        translated,
    ]
    # Gate the checking loads behind a Device response released only after
    # DMA completion, whichever operation the home serialized first.
    body += [0x40000937]  # x18 = DONE
    pc = BOOT + 4 * len(body)
    body += [
        atomics.amo(op, 6, 7, 4, width, aq=order >> 1, rl=order & 1).word,
        physical,
        load(17, 18, 0, 3),
        FENCE,
        translated,
        load(15, 5, 0, size),
        load(16, 4, 0, size),
        physical,
    ]
    return body, warm_pc, pc


@cocotb.test()
async def ziccamoa(dut: Any) -> None:
    """Score W and D AMOs racing DMA at both ends after ordered Sv39 remaps."""
    writer_orders: set[tuple[str, int, int, bool]] = set()
    for op, width, pa, order in ref.AMO_CASES:
        s = Machine(dut)
        sector, lane = pa & -32, pa % 32
        seed = bytearray(ref.DIRTY[:32])
        s.seed(sector, seed)
        initial = int.from_bytes(seed[lane : lane + width], "little")
        # Preserve the page offset while swapping the first and last frames.
        previous = ref.opposite_frame(pa)
        body, warm_pc, pc = remapped_amo(s, op, width, pa, previous, order)
        s.hold_read = DONE
        cache = s.cache
        reads = []
        writes = []
        completions = []
        mask = (1 << (8 * width)) - 1

        def amo_read() -> bool:
            return bool(cache.i_read_valid.value) and int(cache.i_read_kind.value) == 2

        def watch() -> None:
            if amo_read():
                assert int(cache.i_address.value) == pa
                assert 1 << int(cache.i_read_size.value) == width
                reads.append(s.cycle)
            if int(cache.i_write_atomic.value):
                assert int(cache.i_address.value) == pa
                assert int(cache.i_write_mask.value) == ((1 << width) - 1) << (pa % 8)
                data = int(cache.i_write_data.value) >> (8 * (pa % 8))
                writes.append((s.cycle, data & mask))
            if int(cache.l1d.atomic_done_q.value):
                # Check the merged sector on completion even when DMA will
                # overwrite the AMO before either checking load can read it.
                assert int(cache.o_write_done.value)
                image = int(cache.l1d.image_q.value).to_bytes(32, "little")
                completions.append((s.cycle, image))

        s.watch = watch
        await s.start(body)
        await s.wait_for(amo_read)
        # Race either the request or its tagged response. In the latter
        # case the AMO owns the sector but has yet to supply the new value.
        if order & 2:
            ident = int(cache.i_read_id.value)
            await s.step()
            await s.wait_for(
                lambda: (
                    bool(cache.o_read_valid.value)
                    and int(cache.o_read_id.value) == ident
                )
            )
            assert int(cache.o_atomic_live.value)
        dma_read = None
        if order & 1:
            await s.dma(
                sector,
                (ref.COMPETITOR & mask) << (8 * lane),
                strobe=((1 << width) - 1) << lane,
            )
        else:
            observed = (await s.dma(sector)).to_bytes(32, "little")
            dma_read = int.from_bytes(observed[lane : lane + width], "little")
            assert (
                observed[:lane] == seed[:lane]
                and observed[lane + width :] == seed[lane + width :]
            )
        await s.wait_for(lambda: s.held_read is not None)
        s.release()
        await s.finish()
        s.watch = None
        [(write_cycle, installed)] = writes
        [(done_cycle, merged)] = completions
        [accepted] = s.dma_accepts
        assert len(reads) == 1 and reads[0] <= accepted < write_cycle < done_cycle
        assert (
            merged
            == seed[:lane] + installed.to_bytes(width, "little") + seed[lane + width :]
        )
        prior_value = int.from_bytes(ref.COLD[:width], "little")
        assert s.result(warm_pc, 13) == ref.extend(prior_value, width)
        assert s.result(warm_pc + 4, 14) == ref.extend(initial, width)
        old = s.result(pc, 6)
        data = await s.readback(sector, 32)
        final = int.from_bytes(data[lane : lane + width], "little")
        ref.check_amo(op, width, initial, old, installed, final, dma_read)
        if dma_read is None:
            writer_orders.add((op, width, pa, old == ref.extend(initial, width)))
        seed[lane : lane + width] = final.to_bytes(width, "little")
        assert data == seed
        prior_frame = await s.readback(previous & -32, 32)
        assert prior_frame[lane : lane + width] == ref.COLD[:width]
        assert (
            s.result(pc + 20, 15) == s.result(pc + 24, 16) == ref.extend(final, width)
        )
        dut._log.info(
            "%s%d order=%d %#x DMA=%s old=%#x installed=%#x final=%#x",
            op,
            width * 8,
            order,
            pa,
            "write" if dma_read is None else "read",
            old,
            installed,
            final,
        )

    # Either serial order is legal on a given race. Require the pair of
    # writer phases to exercise both orders for each operation and address.
    expected = {
        (op, width, pa, amo_first)
        for op, width, pa, _ in ref.AMO_CASES
        for amo_first in (False, True)
    }
    assert writer_orders == expected, expected - writer_orders


class AtomicEffects:
    """Observe atomic writes at launch and array acceptance, including no-ops."""

    def __init__(self, machine: Machine) -> None:
        """Attach before reset release and keep observing through DMA readback."""
        self.machine = machine
        self.launches: list[tuple[int, int, int, int]] = []
        self.installs: list[tuple[int, int, int, bytes]] = []
        self.cycles: list[int] = []
        self.reservations: set[tuple[int, int]] = set()
        self.cuts = 0
        machine.watch = self.sample

    def sample(self) -> None:
        """Check active lanes even when a later retry writes the same address."""
        s = self.machine
        c = s.cache.l1d
        if s.lq.o_reservation_valid.value:
            self.reservations.add(
                (
                    int(s.lq.o_reservation_addr.value),
                    1 << int(s.lq.o_reservation_size.value),
                )
            )
        self.cuts += int(s.lq.coh_reservation_inval.value)
        if c.i_write_atomic.value and c.i_write_mask.value:
            self.cycles.append(s.cycle)
            self.launches.append(
                (
                    int(c.i_write_tag.value),
                    int(c.i_address.value),
                    int(c.i_write_mask.value),
                    int(c.i_write_data.value),
                )
            )
        if c.array.update_fire.value and int(c.operation_q.value) == 5:  # AtomicWriteOp
            addr = int(c.atomic_addr_q.value)
            mask = int(c.atomic_mask_q.value)
            assert int(c.array.i_update_addr.value) // 32 == addr // 32
            assert int(c.array.i_update_mask.value) & mask == mask
            self.installs.append(
                (
                    int(c.atomic_tag_q.value),
                    addr,
                    mask,
                    int(c.array.i_update_data.value).to_bytes(32, "little"),
                )
            )

    def check(self, writes: list[tuple[int, int, int, bytes]]) -> None:
        """Compare both ports with the straight-line program's ordered updates."""
        assert len(self.launches) == len(self.installs) == len(writes), (
            self.launches,
            self.installs,
            writes,
        )
        for launch, install, (pc, addr, width, sector) in zip(
            self.launches, self.installs, writes
        ):
            tag = ((pc - BOOT) // 4) % 32
            mask = (1 << width) - 1
            assert launch[:3] == (tag, addr, mask << (addr % 8)), (launch, pc)
            lane = addr % 32
            beat = launch[3].to_bytes(8, "little")
            assert beat[addr % 8 : addr % 8 + width] == sector[lane : lane + width]
            assert install == (tag, addr, mask << lane, sector), (install, pc, sector)


@cocotb.test()
async def test_byte_reservation_reuse(dut: Any) -> None:
    """Cross LR and SC order bits with address changes, stores and coherent cuts."""
    cases = Cases(
        dut,
        "reservation",
        (
            (width, lane, delta, lr_order, sc_order, event)
            for width, lane in ((4, 0), (4, 4), (8, 0))
            for delta in (0, 4, 8, 32, 64)
            if delta != 4 or width == 4
            for lr_order in range(4)
            for sc_order in range(4)
            for event in ("none", "store", "snoop", "sibling")
            if event != "sibling" or delta == 0
        ),
    )
    base = 0x82000140
    wins = 0
    for key in cases.order:
        width, lane, delta, lr_order, sc_order, event = key
        s = Machine(dut)
        effects = AtomicEffects(s)
        image = bytearray(cases.rng.randbytes(96))
        s.seed(base, image)
        address = base + lane
        target = base + (lane ^ delta)
        size = 2 if width == 4 else 3
        change = 32 if event == "sibling" else 0
        byte = image[change] ^ 255
        body = literal(4, address) + [
            addi(9, 4, target - address),
            addi(7, 0, -103),
            addi(10, 0, 251),
            addi(11, 0, 79),
            addi(12, 0, byte),
        ]
        dma = event in ("snoop", "sibling")
        if dma:
            # Stop fetch at the SC, leaving no instruction between LR and SC.
            body += [addi(0, 0, 0)] * (15 - len(body))
            s.hold_read = BOOT + 64
        lr_pc = BOOT + 4 * len(body)
        lr = atomics.lr(5, 4, width, lr_order >> 1, lr_order & 1).word
        body.append(lr)
        if event == "store":
            body.append(store(12, 4, -lane, 0))
        sc_pc = BOOT + 4 * len(body)
        body += [
            atomics.sc(6, 7, 9, width, sc_order >> 1, sc_order & 1).word,
            # Neither success nor failure may leave the original LR usable.
            atomics.sc(13, 10, 4, width).word,
            lr,
            atomics.sc(14, 11, 4, width, sc_order >> 1, sc_order & 1).word,
            load(15, 4, 0, size),
        ]
        await s.start(body)
        if dma:
            await s.wait_for(lambda: s.held_read is not None and bool(s.retired[lr_pc]))
            assert s.lq.o_reservation_valid.value
            await s.dma(base + change, byte)
            assert not s.retired[sc_pc]
            assert bool(s.lq.o_reservation_valid.value) == (event == "sibling"), key
            s.release()
        await s.finish()
        assert effects.reservations == {(address, width)}, key
        assert effects.cuts == int(event == "snoop"), key
        old = int.from_bytes(image[lane : lane + width], "little")
        assert s.result(lr_pc, 5) == ref.extend(old, width), key
        status = s.result(sc_pc, 6)
        cases.accept(key)
        # This implementation matches exact PA and width, and cancels on
        # any write to the reserved 32-byte sector. A quiescent retry wins.
        allowed = {1} if delta or event in ("store", "snoop") else {0}
        assert status in allowed and s.result(sc_pc + 4, 13) == 1, (key, status)
        writes = []
        if event != "none":
            image[change] = byte
        if status == 0:
            wins += 1
            image[lane : lane + width] = (-103).to_bytes(width, "little", signed=True)
            writes.append((sc_pc, address, width, bytes(image[:32])))
        prior = int.from_bytes(image[lane : lane + width], "little")
        assert s.result(sc_pc + 8, 5) == ref.extend(prior, width), key
        assert s.result(sc_pc + 12, 14) == 0, key
        image[lane : lane + width] = (79).to_bytes(width, "little")
        writes.append((sc_pc + 12, address, width, bytes(image[:32])))
        assert s.result(sc_pc + 16, 15) == 79, key
        assert not s.lq.o_reservation_valid.value
        assert await s.readback(base, len(image)) == image, key
        effects.check(writes)
        cases.check(key)
        if len(cases.checked) % 120 == 0:
            dut._log.info("LR/SC scenarios checked=%d", len(cases.checked))
    assert wins == 96
    dut._log.info(
        "SC first successes=%d failed reuses=%d retries=%d",
        wins,
        len(cases.checked),
        len(cases.checked),
    )
    cases.finish(720)


@cocotb.test()
async def test_byte_amo_relations(dut: Any) -> None:
    """Hold a dependent observation behind a stall while DMA contends for the AMO."""
    cases = Cases(
        dut,
        "AMO",
        (
            (op, width, lane, relation)
            for op in ref.AMO_OPS
            for width, lane in ((4, 0), (4, 4), (8, 0))
            for relation in ("equal", "lt", "gt", "plus", "minus", "max", "min")
        ),
    )
    base = 0x82000140
    for key in cases.order:
        op, width, lane, relation = key
        s = Machine(dut)
        effects = AtomicEffects(s)
        address = base + lane
        sign = 1 << (8 * width - 1)
        mask = 2 * sign - 1
        equal = cases.rng.randrange(sign, mask)
        old, operand = {
            "equal": (equal, equal),
            "lt": (sign, sign - 1),
            "gt": (sign - 1, sign),
            "plus": (mask, 1),
            "minus": (0, mask),
            "max": (sign - 1, 1),
            "min": (sign, mask),
        }[relation]
        data = bytearray(cases.rng.randbytes(32))
        data[lane : lane + width] = old.to_bytes(width, "little")
        s.seed(base, data)
        arg = operand | (cases.rng.getrandbits(32) << 32 if width == 4 else 0)
        body = literal(4, address) + literal(7, arg) + [0x40000937]  # x18 = DONE
        pc = BOOT + 4 * len(body)
        body += [
            atomics.amo(op, 6, 7, 4, width, aq=1, rl=1).word,
            load(17, 18, 0, 3),
            FENCE,
            load(8, 4, -lane, 3),
        ]
        new = ref.amo_result(op, width, old, operand)
        data[lane : lane + width] = new.to_bytes(width, "little")
        s.hold_read = DONE
        await s.start(body)
        c = s.cache
        await s.wait_for(
            lambda: bool(c.i_read_valid.value) and int(c.i_read_kind.value) == 2
        )
        assert (
            int(c.i_address.value) == address and 1 << int(c.i_read_size.value) == width
        )
        ident = int(c.i_read_id.value)
        await s.step()
        await s.wait_for(
            lambda: bool(c.o_read_valid.value) and int(c.o_read_id.value) == ident
        )
        # Start DMA after the AMO has acquired the sector and before it
        # presents any write. The snapshot must see the new generation.
        assert c.o_atomic_live.value and not effects.launches
        snapshot = await s.dma(base)
        assert len(s.dma_accepts) == 1 and s.dma_accepts[0] < effects.cycles[0], key
        cases.accept(key)
        assert snapshot.to_bytes(32, "little") == data, key
        await s.wait_for(lambda: s.held_read is not None)
        for _ in range(cases.rng.randint(3, 9)):
            await s.step()
            assert not s.retired[pc + 12]
        s.release()
        await s.finish()
        assert s.result(pc, 6) == ref.extend(old, width), key
        assert s.result(pc + 12, 8) == int.from_bytes(data[:8], "little"), key
        assert await s.readback(base, 32) == data, key
        effects.check([(pc, address, width, bytes(data))])
        cases.check(key)
    cases.finish(189)
