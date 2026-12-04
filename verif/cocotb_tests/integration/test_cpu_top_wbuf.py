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

"""Check the committed write buffer at the cached CPU boundary."""

from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.handle import Force, Release

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import System, addi, load, store
from cocotb_tests.tomasulo.cdb_arbiter.cdb_arbiter_interface import unpack_cdb_broadcast
from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_interface import unpack_commit
from cocotb_tests.tomasulo.store_queue.sq_interface import unpack_sq_forward

# Same page offset, different low tag bits. An unhashed index selects B.
OFFSET = 24
A = 0x80001000 + OFFSET
B = 0x80000000 + OFFSET
OLD = 0x8877665544332211
OTHER = 0x1122334455667788
UPDATED = 0x88776655445A2211
FENCE_RW_RW = 0x0330000F
UART = 0x40000000


class BufferedCPU(System):
    """Run a short cached program with the L1D store credit withheld."""

    def __init__(self, dut: Any) -> None:
        """Keep the real SQ, write buffer, cache and both retirement lanes."""
        super().__init__(dut)
        self.wrapper = dut.hart.cpu_inst.u_tomasulo
        self.wb = self.wrapper.gen_store_wbuf.u_wbuf
        self.absorbed: list[int] = []
        self.drains: list[int] = []
        self.fences: list[int] = []
        self.results: list[tuple[int, int, int]] = []
        self.release = 0

    async def run(
        self, body: list[int], sample: Callable[[], None], stores: int = 1
    ) -> None:
        """Hold past the gather and age limits, then require bounded retirement."""
        for address, value in ((A, OLD), (B, OTHER)):
            self.program([value & 0xFFFFFFFF, value >> 32], address)
        prefix = literal(4, A - OFFSET) + [addi(2, 0, 0x5A), 0x400000B7]  # x1 = UART
        self.program(prefix + body + [0x10500073])  # WFI keeps tags from wrapping.
        await self.reset()
        await self.start_with_memory()
        credit = self.dut.hart.coherent_store_ready

        def observe() -> None:
            if self.wb.absorb.value:
                self.absorbed.append(self.cycle)
            if self.wb.o_drain_write.value:
                assert self.release and int(self.wb.o_write_addr.value) == A
                self.drains.append(self.cycle)
            for lane in (self.wrapper.o_commit_comb, self.wrapper.o_commit_comb_2):
                commit = unpack_commit(int(lane.value))
                if commit["valid"]:
                    assert not commit["exception"]
                    if commit["is_fence"]:
                        self.fences.append(self.cycle)
                    if commit["dest_valid"] and commit["dest_reg"] >= 6:
                        self.results.append(
                            (commit["dest_reg"], commit["tag"], commit["value"])
                        )
            sample()

        self.before_edge = observe
        try:
            for _ in range(500):
                await self.step()
                if self.absorbed and self.cycle == self.absorbed[0]:
                    credit.value = Force(0)
                if (
                    len(self.absorbed) == stores
                    and self.cycle == self.absorbed[-1] + 24
                ):
                    self.release = self.cycle
                    credit.value = Release()
                if self.dut.hart.cpu_inst.wfi_waiting_q.value:
                    break
            else:
                raise AssertionError("program did not reach WFI")
        finally:
            credit.value = Release()
        self.dut._log.info(
            "absorb %s, release %d, drain %s, fence %s, results %s",
            self.absorbed,
            self.release,
            self.drains,
            self.fences,
            self.results,
        )
        assert len(self.absorbed) == stores and self.drains


@cocotb.test()
async def wbuf_last_owner_fence(dut: Any) -> None:
    """Keep the fence at the ROB head through buffer drain and L1D install."""
    s = BufferedCPU(dut)
    rob = s.wrapper.u_rob
    alone = queued = 0

    def sample() -> None:
        nonlocal alone, queued
        if rob.head_valid.value and rob.head_is_fence.value:
            if s.wb.o_count.value or s.wb.i_l1d_store_pending.value:
                assert not rob.commit_en.value and not rob.i_sq_committed_empty.value
            if s.wb.eligible.value and not s.wb.i_l1d_store_ready.value:
                assert int(s.wb.o_count.value) == 1 and not s.wb.inflight_q.value
                assert (
                    not s.wb.i_l1d_store_pending.value
                    and s.wrapper.u_sq.committed_empty_q.value
                )
                if s.wrapper.sq_empty_exact.value:
                    alone += 1
                elif alone:
                    queued += 1
        if not s.fences or s.fences[0] == s.cycle:
            assert not dut.o_axi_awvalid.value and not dut.o_axi_wvalid.value
            assert not (
                s.wrapper.o_sq_mem_write_en.value
                and s.wrapper.o_sq_mem_write_is_mmio.value
            )

    # Delay the younger SQ allocation, then keep it queued under the same hold.
    await s.run(
        [store(2, 4, OFFSET + 2, 0), FENCE_RW_RW]
        + [addi(0, 0, 0)] * 16
        + [store(2, 1, 0, 0), load(7, 4, OFFSET, 3)],
        sample,
    )
    dut._log.info(
        "fence held with SQ empty for %d cycles, UART queued for %d", alone, queued
    )
    assert alone and queued
    assert len(s.fences) == len(s.drains) == len(s.effects) == 1
    cycle, addr, value = s.effects[0]
    assert s.drains[0] < s.fences[0] < cycle and (addr, value) == (UART, 0x5A)
    assert [(rd, data) for rd, _, data in s.results] == [(7, UPDATED)]


@cocotb.test()
async def wbuf_hashed_l0_store(dut: Any) -> None:
    """Drain SB over a warm LD into its hashed L0 dword, not the other page's.

    A plain cached store passes its strobes to the L0 at the drain
    (ENABLE_L0_CACHED_STORE_UPDATE): the deferred verdict updates the warm
    dword, and later loads of it hit with the stored byte. With the update
    disabled the drain clears the dword and the next load refills it.
    """
    s = BufferedCPU(dut)
    lq = s.wrapper.u_lq
    l0 = lq.u_l0_cache
    update = bool(int(s.wrapper.ENABLE_L0_CACHED_STORE_UPDATE.value))
    # The production L0 folds the three lowest tag bits into the dword index.
    index = ((A >> 3) & 511) ^ ((A >> 12) & 7)
    other_index = (B >> 3) & 511
    warm: set[int] = set()
    written = missed = refilled = a_hit = other_hit = False

    def sample() -> None:
        nonlocal written, missed, refilled, a_hit, other_hit
        addr = int(l0.i_lookup_addr.value)
        if lq.cache_fill_valid.value:
            fill = int(l0.i_fill_addr.value)
            if not s.drains:
                warm.add(fill)
            elif fill == A:
                assert (update or missed) and l0.i_fill_valid.value
                assert int(l0.i_fill_data.value) == UPDATED
                refilled = True
        if s.wb.absorb.value:
            assert warm == {A, B} and not l0.i_invalidate_valid.value
            assert l0.valid.value[index] and l0.valid.value[other_index]
        assert l0.i_invalidate_valid.value == s.wb.o_drain_write.value
        if s.wb.o_drain_write.value:
            assert int(s.wb.o_write_byte_en.value) == 4
            assert int(l0.i_store_strb.value) == (4 if update else 0)
            assert not l0.i_invalidate_block.value
            assert int(l0.i_invalidate_addr.value) == A
            assert int(l0.i_invalidate_index_lo.value) == index & 7
            assert (
                lq.sq_check_entry_valid.value
                and addr == A
                and not l0.o_lookup_hit.value
            )
        if s.drains and s.cycle == s.drains[0] + 1:
            assert int(l0.s_index.value) == index
            if update:
                assert l0.s_update.value and not l0.s_clear.value
                assert int(l0.s_strb.value) == 4
            else:
                assert l0.s_clear.value and not l0.s_update.value
            written = True
        if written and lq.sq_can_issue.value:
            if addr == A and update:
                assert l0.valid.value[index]
                if l0.o_lookup_hit.value:
                    assert int(l0.o_lookup_data.value) == UPDATED
                    a_hit = a_hit or bool(lq.o_l0_hit.value)
            elif addr == A and not refilled:
                assert not l0.valid.value[index] and not l0.o_lookup_hit.value
                missed = True
            if addr == B:
                assert lq.o_l0_hit.value and int(l0.o_lookup_data.value) == OTHER
                other_hit = True

    await s.run(
        literal(5, B - OFFSET)
        + [
            load(6, 4, OFFSET, 3),
            load(7, 5, OFFSET, 3),
            FENCE_RW_RW,
            store(2, 4, OFFSET + 2, 0),
            load(8, 5, OFFSET, 3),
            load(9, 4, OFFSET, 3),
            FENCE_RW_RW,
            load(10, 4, OFFSET, 3),
            load(11, 5, OFFSET, 3),
        ],
        sample,
    )
    assert len(s.drains) == 1 and written and other_hit
    assert a_hit and not missed if update else missed and refilled
    assert l0.valid.value[index] and l0.valid.value[other_index]
    assert [data for _, _, data in s.results] == [
        OLD,
        OTHER,
        OTHER,
        UPDATED,
        UPDATED,
        OTHER,
    ]


@cocotb.test()
async def wbuf_partial_sq_priority(dut: Any) -> None:
    """Block LD on a younger SB even when a buffered SD could supply it."""
    for size, expected in ((0, 0x88776B554433225A), (3, 0x00006B000000005A)):
        s = BufferedCPU(dut)
        w = s.wrapper
        dual = buffer_only = 0
        tags: set[int] = set()
        results: list[tuple[int, int, int]] = []

        def sample() -> None:
            nonlocal dual, buffer_only
            for lane in (w.o_cdb, w.o_cdb_2):
                packet = unpack_cdb_broadcast(int(lane.value))
                if packet.valid:
                    results.append((s.cycle, packet.tag, packet.value))
            if not (
                w.sq_check_valid.value
                and w.u_lq.sq_check_phase2.value
                and int(w.sq_check_addr.value) == A
            ):
                return
            sq = unpack_sq_forward(int(w.sq_forward_sq.value))
            wb = unpack_sq_forward(int(w.wbuf_forward.value))
            if not wb.match or s.release:
                return
            tags.add(int(w.sq_check_rob_tag.value))
            selected = unpack_sq_forward(int(w.sq_forward.value))
            if sq.match and len(s.absorbed) == 1:
                assert not sq.can_forward
                # The capture coincident with absorption always blocks. Count
                # a later match on the resident entry, including forwardable SD.
                if not s.wb.absorb_done_q.value:
                    assert wb.can_forward == (size == 3)
                    dual += 1
            elif not sq.match and len(s.absorbed) == 2:
                assert w.sq_empty_exact.value and not wb.can_forward
                buffer_only += 1
            else:
                return
            assert selected.match and not selected.can_forward
            assert not w.u_lq.sq_can_issue.value and not w.u_lq.sq_do_forward.value

        # A cold independent miss delays retirement of the younger SB.
        # With SD in the buffer, reversing priority would forward just 0x5a.
        await s.run(
            [
                addi(3, 0, 0x6B),
                store(2, 4, OFFSET, size),
                load(6, 4, 384, 3),
                store(3, 4, OFFSET + 5, 0),
                load(7, 4, OFFSET, 3),
                FENCE_RW_RW,
            ],
            sample,
            stores=2,
        )
        dut._log.info("dual match %d cycles, buffer only %d", dual, buffer_only)
        assert dual and buffer_only and len(tags) == 1
        tag = tags.pop()
        cdb = [(cycle, value) for cycle, t, value in results if t == tag]
        assert len(cdb) == 1 and cdb[0][0] > s.release and cdb[0][1] == expected
        assert [result for result in s.results if result[0] == 7] == [
            (7, tag, expected)
        ]
