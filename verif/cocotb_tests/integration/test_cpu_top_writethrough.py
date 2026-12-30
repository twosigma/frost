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

"""CPU integration checks for private Normal memory with read caching."""

from collections.abc import Callable
from typing import Any
import cocotb
from cocotb_tests.integration.memory_order import SPIN, word
from cocotb_tests.integration.pbmt import (
    FENCE_IORW,
    S_PC,
    enter_supervisor,
    map_page,
    put64,
    retired_pcs,
)
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import (
    System,
    _private_progress,
    addi,
    csr,
    load,
    pointers,
    store,
    trap_program,
    watch_errors,
)
from encoders.instruction_encode import enc_csr, enc_i, enc_j, enc_lui, enc_r


@cocotb.test()
async def link_and_fallthrough_pair_shadow(dut: Any) -> None:
    """Exercise both values of the registered pairing veto across redirects."""
    s = System(dut)
    # A linking jump always blocks a partner. A fall-through branch and
    # an ADDI may issue together. An illegal wrong-path word must not retire.
    s.program(
        [
            enc_j(1, 8),
            0,
            0x00001063,  # bne x0,x0,0
            addi(7, 1, 1),
            enc_j(5, 8),
            0,
            addi(8, 5, 1),
            enc_j(0, 0),
        ]
    )
    await s.reset()
    expected = [s.boot + n for n in (0, 8, 12, 16, 24, 28)]
    retired: list[int] = []
    for _ in range(1000):
        await s.step()
        valid = int(dut.o_debug_commit_valid.value)
        if valid & 1:
            retired.append(int(dut.o_debug_commit_pc.value))
        if valid & 2:
            retired.append(int(dut.o_debug_commit_2_pc.value))
        assert retired == expected[: len(retired)]
        if retired == expected:
            return
    raise AssertionError(f"retired only {retired}")


@cocotb.test()
async def reset_stalled_copy_ld_shadow(dut: Any) -> None:
    """Reset cpu_ooo for one edge while ID holds an ADDI/LD pair."""
    cpu = dut.hart.cpu_inst
    await reset_stalled_pair(
        System(dut), addi(5, 4, 0), lambda: bool(int(cpu.copy_ld_q.value))
    )


async def reset_stalled_pair(s: System, move: int, held: Callable[[], bool]) -> None:
    """Reset for one edge while ID holds move / LD x6,0(x5) and held() is true.

    held() names the state that ID registers beside the pair for the decoded
    queue's shadow. The queue's copies have no reset of their own.
    """
    dut = s.dut
    # The CSR dispatch stalls the frontend with the next pair in ID.
    s.program(
        [
            addi(4, 0, 0x600),
            csr(0, 0, 0x340, 2),  # csrr x0, mscratch
            move,
            load(6, 5, 0, 3),
            0x0000006F,
        ]
    )
    cpu = dut.hart.cpu_inst
    queue = cpu.gen_decoded_queue.u_queue
    await s.reset()
    for _ in range(1000):
        await s.step()
        if held() and not int(queue.i_advance.value):
            break
    else:
        raise AssertionError("no stalled pair reached ID")

    def check_reset_edge() -> None:
        assert int(cpu.rst_self.value) and int(queue.i_rst.value)
        assert held()
        assert not int(queue.i_advance.value) and not int(queue.i_stall_flush.value)
        assert int(queue.i_stall_early.value) or int(queue.i_stall_late.value)
        dut._log.info("Reset stalled pair at cycle %d", s.cycle)

    def check_release_edge() -> None:
        # Both shadows must already match ID before the first recovery edge.
        assert not int(cpu.rst_self.value) and not int(queue.i_rst.value)
        assert not held()
        assert not int(queue.nonempty_q.value)
        producer = int(queue.i_shadow.value)
        announced = int(queue.shadow_next_q.value)
        bypass = int(queue.o_shadow.value)
        assert (announced, bypass) == (producer, producer), (
            f"announced={announced:#x}, bypass={bypass:#x}, ID={producer:#x}"
        )

    # The one-cycle pulse passes through cpu_top's hart copy and then the
    # CPU and decoded queue reset leaves before it reaches their flops.
    dut.i_rst.value = 1
    await s.step()
    assert int(cpu.i_rst.value) and not int(queue.i_rst.value)
    dut.i_rst.value = 0
    await s.step()
    s.before_edge = check_reset_edge
    await s.step()
    s.before_edge = check_release_edge
    await s.step()


def atomic(funct5: int, rd: int, address_reg: int, value_reg: int = 0) -> int:
    """Encode a doubleword AMO, LR or SC."""
    return (
        (funct5 << 27)
        | (value_reg << 20)
        | (address_reg << 15)
        | (3 << 12)
        | (rd << 7)
        | 0x2F
    )


def _sv39_prologue() -> list[int]:
    """Enable PBMTE and enter S mode with the root table at 0x80002000."""
    t1, t2 = 6, 7
    prologue = [
        addi(t1, 0, 1),
        enc_i(62, t1, 1, t1),  # menvcfg.PBMTE (bit 62)
        csr(0, t1, 0x30A, 2),
        addi(t1, 0, 8),
        enc_i(60, t1, 1, t1),  # satp.MODE = Sv39
        enc_lui(t2, 0x80),
        addi(t2, t2, 2),  # root PT PPN = 0x80002 (PA 0x8000_2000)
        enc_r(0, t2, t1, 6, t1),
        csr(0, t1, 0x180, 1),
        0x12000073,  # sfence.vma x0, x0
        enc_lui(t1, 2),
        addi(t1, t1, -2048),  # 0x1800 = mstatus.MPP mask
        enc_csr(0x300, t1, 3, 0),
        addi(t1, 0, 1),
        enc_i(11, t1, 1, t1),  # MPP = S (01)
        csr(0, t1, 0x300, 2),
    ]
    s_entry_pc = 0x1000 + 4 * (len(prologue) + 4)
    prologue.extend(
        [
            enc_lui(t1, (s_entry_pc >> 12) & 0xFFFFF),
            addi(t1, t1, s_entry_pc & 0xFFF),
            csr(0, t1, 0x341, 1),  # mepc = S-mode entry
            0x30200073,  # mret
        ]
    )
    return prologue


@cocotb.test()
async def sv39_cached_alias_forward_and_disjoint_hit(dut: Any) -> None:
    """Check forwarding across aliases and an immediate disjoint L0 hit."""
    s = System(dut)
    page = 0x80011000
    root, middle, leaves = 0x80002000, 0x80003000, 0x80004000
    put64(s.memory, root, (middle >> 2) | 1)
    put64(s.memory, root + 8, (0x40000000 >> 2) | 0xC7)  # Device
    put64(s.memory, middle, 0xCF)  # Identity map code
    put64(s.memory, middle + 8, (leaves >> 2) | 1)
    for slot in (1, 2):
        put64(s.memory, leaves + 8 * slot, (page >> 2) | 0xC7)
    put64(s.memory, page + 0x200, 0xBAD)
    put64(s.memory, page + 0x240, 0x1234)
    # An independent cold read holds retirement so the store remains in
    # the SQ through both checks. Warm the translations and both L0 beats.
    s.read_latency[page + 0x400] = 300
    va1, va2, port, data, alias, other = 10, 11, 12, 13, 14, 15
    s.program(
        _sv39_prologue()
        + [
            enc_lui(va1, 0x201),
            enc_lui(va2, 0x202),
            enc_lui(port, 0x40000),
            addi(data, 0, 0x5A),
            load(5, va1, 0x200, 3),
            load(6, va2, 0x240, 3),
            # Serialize after both fills. A read fence would invalidate L0.
            csr(0, 0, 0x100, 2),  # csrr x0, sstatus
            load(7, va1, 0x400, 3),
            store(data, va1, 0x200, 3),
            load(alias, va2, 0x200, 3),
            # Use the forwarded value to form the disjoint load address.
            enc_r(0, alias, va2, 0, 16),
            load(other, 16, 0x240 - 0x5A, 3),
            *([addi(0, 0, 0)] * 8),
            store(alias, port, 8, 3),
            store(other, port, 16, 3),
            enc_j(0, 0),
        ]
    )
    await s.reset()
    backend = dut.hart.cpu_inst.u_tomasulo
    lq = backend.u_lq
    probes, forwards, skips, hits = [], [], [], []
    after_warmup = False

    def observe() -> None:
        nonlocal after_warmup
        assert not dut.hart.cpu_inst.trap_taken.value
        # The younger store may already occupy the SQ when the warmup
        # loads issue. Start sampling at the independent miss.
        if not after_warmup:
            after_warmup = bool(lq.sq_check_payload_en.value) and (
                int(lq.issue_mem_addr.value) == page + 0x400
            )
            return
        if not backend.i_translation_active.value or backend.o_sq_empty.value:
            return
        if lq.sq_check_payload_en.value:
            addr = int(lq.issue_mem_addr.value)
            if addr == page + 0x200:
                assert not lq.sq_exclude_hit.value
            if addr == page + 0x240 and lq.sq_exclude_hit.value:
                skips.append(s.cycle)
        if int(lq.sq_check_addr_q.value) == page + 0x200:
            if lq.o_sq_check_valid.value:
                probes.append(s.cycle)
            if lq.sq_do_forward.value:
                forwards.append(s.cycle)
        if int(lq.sq_check_addr_q.value) == page + 0x240 and lq.o_l0_hit.value:
            hits.append(s.cycle)

    s.before_edge = observe
    assert await s.until_write(0x40000010) == 0x1234
    assert [v for _, a, v in s.effects if a == 0x40000008] == [0x5A]
    assert probes and forwards and probes[0] < forwards[0], (probes, forwards)
    assert skips and hits == [skips[0] + 1], (skips, hits)
    dut._log.info(
        "Alias probe %s, forward %s, disjoint capture %s, hit %s",
        probes,
        forwards,
        skips,
        hits,
    )


def _build_sv39_io_order_program(
    *,
    warm_ddr_store_hit: bool,
    overlap_load: bool,
) -> list[int]:
    """Assemble M-mode Sv39+PBMTE setup plus S-mode cached/IO store-load test."""
    t0, t2 = 5, 7
    s0, s1, a0, a1, a2 = 8, 9, 10, 11, 12
    prologue = _sv39_prologue()
    body = [
        enc_lui(a0, 0x200),  # VA 0x0020_0000 -> PA 0x0002_0000 (PBMT=IO)
        enc_lui(a1, 0x201),
        addi(a1, a1, 0x200),  # VA 0x0020_1200 -> PA 0x8001_1200 (cached DDR)
        enc_lui(a2, 0x40000),  # VA 0x4000_0000 -> PA 0x4000_0000 (done port)
        addi(s0, 0, 0x5A),
        enc_lui(s1, 0x12345),
        addi(s1, s1, 0x678),
        enc_i(32, s1, 1, s1),
        enc_i(0x55, s1, 6, s1),  # s1 = 0x1234567800000055
        # Warm both DTLB entries without touching target lines/offsets.
        load(t2, a0, 0x100, 3),  # PA 0x0002_0100
        load(t2, a1, 0x500, 3),  # PA 0x8001_1700
    ]
    if warm_ddr_store_hit:
        # Allocate 0(a1) in L1D Modified state and drain before target sequence.
        body.extend([store(t2, a1, 0, 3), load(t2, a1, 0, 3)])
    body.extend(
        [
            0x0FF0000F,  # fence iorw, iorw: complete warm-up accesses first
            store(0, a2, 0x10, 3),  # warm-up boundary marker at 0x4000_0010
            0x0FF0000F,  # fence iorw, iorw: keep target sequence after marker B
            store(s0, a1, 0, 3),  # sd s0, 0(a1)
            store(s1, a0, 0, 3),  # sd s1, 0(a0)
        ]
    )
    # Independent ALU spacers let sd s0 enqueue into L1D (and let a hit drain
    # sd s1 to BRAM) without serializing memory with a fence before ld t0.
    body.extend([0x0000_0013] * 40)
    body.extend(
        [
            load(t0, a0, 0 if overlap_load else 8, 3),  # ld t0, 0(a0) or 8(a0)
            store(t0, a2, 8, 3),  # observe t0 at 0x4000_0008
            store(0, a2, 0, 3),  # completion marker at 0x4000_0000
            enc_j(0, 0),
        ]
    )
    return prologue + body


async def _run_svpbmt_io_store_load_order(
    dut: Any,
    *,
    delay_ddr_miss_cycles: int,
    warm_ddr_store_hit: bool,
    overlap_load: bool,
) -> dict[str, Any]:
    """Run the cached-store, IO-store, IO-load sequence under Sv39 PBMT=IO."""
    root_pt = 0x8000_2000
    l1_pt = 0x8000_3000
    l0_pt = 0x8000_4000
    io_pa = 0x0002_0000
    ddr_pa = 0x8001_1200
    load_pa = io_pa if overlap_load else io_pa + 8
    io_store_value = 0x1234_5678_0000_0055
    io_old_low = 0x0102_0304_0506_0708
    io_old_high = 0xCAFE_BABE_DEAD_BEEF

    s = System(dut)
    s.program(
        _build_sv39_io_order_program(
            warm_ddr_store_hit=warm_ddr_store_hit,
            overlap_load=overlap_load,
        )
    )
    # Sv39 page tables in DDR:
    # - 0x0000_0000..0x001F_FFFF: 2 MiB RWXAD identity leaf for S-mode code
    # - 0x4000_0000..0x7FFF_FFFF: 1 GiB RWAD identity leaf for done reporting
    # - 0x0020_0000: 4 KiB supervisor RWAD PBMT=IO -> PA 0x0002_0000 (a0)
    # - 0x0020_1000: 4 KiB supervisor RWAD PBMT=0  -> PA 0x8001_1000 (a1)
    put64(s.memory, root_pt + 0, ((l1_pt >> 12) << 10) | 0x01)
    put64(s.memory, root_pt + 8, ((0x4000_0000 >> 12) << 10) | 0xC7)
    put64(s.memory, l1_pt + 0, ((0x0000_0000 >> 12) << 10) | 0xCF)
    put64(s.memory, l1_pt + 8, ((l0_pt >> 12) << 10) | 0x01)
    put64(s.memory, l0_pt + 0, (2 << 61) | ((io_pa >> 12) << 10) | 0xC7)
    put64(s.memory, l0_pt + 8, ((0x8001_1000 >> 12) << 10) | 0xC7)
    put64(s.memory, io_pa, io_old_low)
    put64(s.memory, io_pa + 8, io_old_high)
    put64(s.memory, io_pa + 0x100, 0x1111_2222_3333_4444)
    put64(s.memory, 0x8001_1700, 0x5555_6666_7777_8888)
    put64(s.memory, ddr_pa, 0x9999_AAAA_BBBB_CCCC)

    await s.reset()
    hart = dut.hart
    cpu = hart.cpu_inst
    lq = cpu.u_tomasulo.u_lq
    wbuf_count = cpu.u_tomasulo.wbuf_count

    held_ids: set[int] = set()
    held_reads: list[tuple[int, int, int, int]] = []
    ddr_ar_cycles: list[int] = []
    cached_store_acks: list[int] = []
    lq_io_issues: list[tuple[int, int, int, int]] = []
    port_io_events: list[tuple[int, str, int, int]] = []
    in_target_window = False
    release_cycle: int | None = None

    def observe() -> None:
        nonlocal in_target_window, release_cycle
        assert not int(cpu.trap_taken.value), f"Unexpected trap at cycle {s.cycle}"
        if not in_target_window:
            if (
                any(addr == 0x4000_0010 for _, addr in s.completed_writes)
                and int(cpu.sq_committed_empty.value)
                and int(wbuf_count.value) == 0
                and not int(hart.coherent_store_pending.value)
            ):
                in_target_window = True
        if int(dut.o_axi_arvalid.value) and int(dut.i_axi_arready.value):
            ar_addr = int(dut.o_axi_araddr.value)
            if in_target_window and (ar_addr & ~0x3F) == (ddr_pa & ~0x3F):
                ddr_ar_cycles.append(s.cycle)
                if delay_ddr_miss_cycles > 0:
                    held_ids.add(int(dut.o_axi_arid.value))
                    if release_cycle is None:
                        release_cycle = s.cycle + delay_ddr_miss_cycles
        if not in_target_window:
            return
        if int(hart.data_memory_cached_write_done.value):
            cached_store_acks.append(s.cycle)
        pending = int(hart.coherent_store_pending.value)
        uncached_idle = int(
            not int(hart.uncached_write_inflight.value)
            and not int(hart.uncached_read_valid.value)
            and int(hart.uncached_read_request_ready.value)
        )
        if int(lq.o_mem_read_en.value) and int(lq.o_mem_read_addr.value) == load_pa:
            lq_io_issues.append(
                (s.cycle, pending, uncached_idle, int(hart.uncached_read_enable.value))
            )
        if (
            int(hart.uncached_read_enable.value)
            and int(hart.uncached_read_request_ready.value)
            and int(hart.uncached_memory_address.value) == load_pa
        ):
            port_io_events.append((s.cycle, "read", load_pa, pending))
        if (
            int(hart.uncached_write_strb.value) != 0
            and int(hart.uncached_memory_address.value) == io_pa
        ):
            port_io_events.append((s.cycle, "write", io_pa, pending))

    s.before_edge = observe
    done = False
    for _ in range(25000):
        if delay_ddr_miss_cycles > 0:
            if release_cycle is None or s.cycle < release_cycle:
                held_reads.extend(r for r in s.reads if r[1] in held_ids)
                s.reads = [r for r in s.reads if r[1] not in held_ids]
            elif held_reads:
                s.reads.extend(
                    (s.cycle, ident, value, status)
                    for _, ident, value, status in held_reads
                )
                held_reads.clear()
        await s.step()
        if any(addr == 0x4000_0000 for _, addr in s.completed_writes):
            done = True
            break

    assert done, "Program did not complete within 25000 cycles"
    loaded_values = [scalar for _, addr, scalar in s.effects if addr == 0x4000_0008]
    assert loaded_values, "Missing observed load value at 0x4000_0008"
    axi_io_events = [
        (cycle, kind, addr)
        for cycle, kind, addr, _, _, _ in s.transactions
        if addr in (io_pa, load_pa)
    ]
    result = {
        "ddr_ar_cycles": ddr_ar_cycles,
        "cached_store_acks": cached_store_acks,
        "lq_io_issues": lq_io_issues,
        "port_io_events": port_io_events,
        "axi_io_events": axi_io_events,
        "loaded_t0": loaded_values[-1],
        "expected_old_high": io_old_high,
        "expected_store_val": io_store_value,
    }
    dut._log.info(
        "svpbmt_io_order(hit=%s, overlap=%s): %s",
        warm_ddr_store_hit,
        overlap_load,
        result,
    )
    return result


@cocotb.test()
async def svpbmt_io_load_respects_older_io_store_behind_missed_cached_store(
    dut: Any,
) -> None:
    """Disjoint PBMT=IO load must not pass an older IO store held behind a missed cached store."""
    res = await _run_svpbmt_io_store_load_order(
        dut,
        delay_ddr_miss_cycles=150,
        warm_ddr_store_hit=False,
        overlap_load=False,
    )
    assert res["ddr_ar_cycles"], "Expected first store sd s0,0(a1) to miss L1D"
    assert res["cached_store_acks"], "Expected enqueue acknowledgement for first store"
    assert res["lq_io_issues"], "Expected ld t0,8(a0) to issue from load queue"
    issue_cycle, pending_at_issue, uncached_idle_at_issue, _ = res["lq_io_issues"][0]
    assert pending_at_issue == 1, (
        f"Precondition failed: cached store was not pending when load issued: {res}"
    )
    assert uncached_idle_at_issue == 1, (
        f"Precondition failed: uncached path was not idle when load issued: {res}"
    )
    assert issue_cycle > res["cached_store_acks"][0], (
        f"Precondition failed: expected load issue after store_ack: {res}"
    )
    port_kinds = [kind for _, kind, _, _ in res["port_io_events"]]
    axi_kinds = [kind for _, kind, _ in res["axi_io_events"]]
    assert port_kinds == ["write", "read"], (
        f"IO load passed older IO store at local-memory port: {res}"
    )
    assert axi_kinds == ["write", "read"], (
        f"IO load passed older IO store on AXI bus: {res}"
    )
    assert res["loaded_t0"] == res["expected_old_high"]


@cocotb.test()
async def svpbmt_io_load_orders_after_io_store_when_cached_store_hits(
    dut: Any,
) -> None:
    """Control: with the cached store hitting L1D, the IO store writes before the IO read."""
    res = await _run_svpbmt_io_store_load_order(
        dut,
        delay_ddr_miss_cycles=0,
        warm_ddr_store_hit=True,
        overlap_load=False,
    )
    assert not res["ddr_ar_cycles"], (
        f"Hit control expected zero L1D miss AR traffic during sequence: {res}"
    )
    assert res["port_io_events"] and res["axi_io_events"], res
    assert [kind for _, kind, _, _ in res["port_io_events"]] == ["write", "read"], res
    assert [kind for _, kind, _ in res["axi_io_events"]] == ["write", "read"], res
    assert res["loaded_t0"] == res["expected_old_high"]


@cocotb.test()
async def svpbmt_overlapping_io_load_respects_older_io_store(dut: Any) -> None:
    """Control: an overlapping IO load observes the older IO store (wait or forward)."""
    res = await _run_svpbmt_io_store_load_order(
        dut,
        delay_ddr_miss_cycles=150,
        warm_ddr_store_hit=False,
        overlap_load=True,
    )
    assert res["ddr_ar_cycles"], "Expected first store sd s0,0(a1) to miss L1D"
    port_kinds = [kind for _, kind, _, _ in res["port_io_events"]]
    # Either SQ forwarding avoids an external read or the read waits until after the write.
    assert port_kinds in (["write"], ["write", "read"]), (
        f"Overlapping IO load must not read stale bytes before IO store writes: {res}"
    )
    assert res["loaded_t0"] == res["expected_store_val"], (
        f"Overlapping IO load missed older IO store value: {res}"
    )


def _bram_mapping(s: System, pbmt: int) -> list[int]:
    """Map x4 (VA 0x200000) to a writable, dirty Sv39 leaf at PA 0x18000."""
    root, l1, l0 = 0x80002000, 0x80003000, 0x80004000
    for addr, pte in (
        (root, (l1 >> 2) | 1),
        (l1 + 8, (l0 >> 2) | 1),
        (l0, (pbmt << 61) | (0x18 << 10) | 0xC7),  # D, A, W, R, V
    ):
        put64(s.memory, addr, pte)
    return [
        *literal(11, 1 << 62),
        csr(0, 11, 0x30A),  # menvcfg.PBMTE
        *literal(11, (8 << 60) | (root >> 12)),
        csr(0, 11, 0x180),
        0x12000073,  # sfence.vma
        *literal(11, 0x20800),
        csr(0, 11, 0x300),  # MPRV=1, MPP=S
        *literal(4, 0x200000),
    ]


@cocotb.test()
@cocotb.parametrize(pbmt=[1, 2])
async def retired_pbmt_store_error(dut: Any, pbmt: int) -> None:
    """Require a late SW failure to stop the hart before a post-fence marker."""
    s = System(dut)
    s.allow_fatal = True
    s.error_writes.add(0x18000)
    setup = _bram_mapping(s, pbmt) + [addi(6, 0, 0x5A)]
    body = [store(6, 4, 0, 2), 0x0FF0000F, csr(0, 0, 0x300)]
    pc = trap_program(s, setup + body) + 4 * len(setup)
    await s.reset()
    retired: list[int] = []

    def observe() -> None:
        valid = int(dut.o_debug_commit_valid.value)
        if (valid & 1 and dut.o_debug_commit_pc.value == pc) or (
            valid & 2 and dut.o_debug_commit_2_pc.value == pc
        ):
            retired.append(s.cycle)

    s.before_edge = observe
    for _ in range(4000):
        await s.step()
        if s.completed_writes == [(s.cycle, 0x18000)]:
            assert dut.i_axi_bresp.value == 2
        if dut.o_fatal_error.value:
            break
        assert all(addr == 0x18000 for _, addr, _ in s.effects), s.effects
    else:
        raise AssertionError("No fatal stop after a retired store failed")

    [(response, addr)] = s.completed_writes
    assert addr == 0x18000 and dut.o_fatal_addr.value == addr
    assert len(retired) == 1 and retired[0] < response <= s.cycle
    dut._log.info(
        "PBMT=%d SW PC=%#x PA=%#x retired=%d SLVERR=%d fatal=%d",
        pbmt,
        pc,
        addr,
        retired[0],
        response,
        s.cycle,
    )
    for _ in range(200):
        await s.step()
        assert dut.o_fatal_error.value and dut.o_fatal_addr.value == addr
    assert [(pa, value) for _, pa, value in s.effects] == [(addr, 0x5A)]
    writes = [(pa, size) for _, kind, pa, size, *_ in s.transactions if kind == "write"]
    assert writes == [(addr, 2)]


@cocotb.test()
@cocotb.parametrize(attribute=["NC", "IO"], response=["SLVERR", "DECERR"])
async def rejected_pbmt_store_is_reported(
    dut: Any, attribute: str, response: str
) -> None:
    """Require a rejected S-mode SD to stop the hart before FENCE and LD retire."""
    s = System(dut)
    s.allow_fatal = True
    pa, old, new = 0x20000, 0x39, 0x5A
    map_page(s.memory, pa, attribute)
    put64(s.memory, pa, old)
    s.error_writes.add(pa)
    s.error_status = {"SLVERR": 2, "DECERR": 3}[response]
    s.program([addi(5, 0, new), *enter_supervisor()])
    s.program([store(5, 10, 0, 3), FENCE_IORW, load(6, 10, 0, 3), SPIN], S_PC)
    await s.reset()

    adapter = dut.hart.uncached_adapter
    buffered: list[int] = []
    commits: list[tuple[int, int]] = []

    def observe() -> None:
        if commits:
            assert not dut.o_debug_commit_valid.value
        commits.extend((s.cycle, pc) for pc in retired_pcs(dut))
        if adapter.i_write_enable.value and adapter.o_write_ready.value:
            assert adapter.i_write_addr.value == pa
            buffered.append(int(adapter.i_write_buffered.value))
        if s.b and dut.o_axi_bready.value:
            assert dut.i_axi_bresp.value == s.error_status
        assert not adapter.o_write_done.value

    s.before_edge = observe
    for _ in range(4000):
        await s.step()
        if dut.o_fatal_error.value:
            break
    else:
        raise AssertionError(f"No fatal stop after {response}: {commits=} {s.effects=}")

    [(rejected, addr)] = s.completed_writes
    assert addr == pa and dut.o_fatal_addr.value == pa
    assert [pc for _, pc in commits] == [S_PC] and commits[0][0] < rejected
    dut._log.info(
        f"{attribute} SD PA={pa:#x} retired={commits[0][0]} {buffered=} "
        f"{response}={rejected} fatal={s.cycle}"
    )
    for _ in range(200):
        await s.step()
        assert dut.o_fatal_error.value and dut.o_fatal_addr.value == pa
        assert not dut.o_debug_commit_valid.value
    assert buffered == [1]
    assert [(a, v) for _, a, v in s.effects] == [(pa, new)]
    assert s.write_masks == [0xFF] and word(s, pa) == old
    assert [
        (kind, addr, size)
        for _, kind, addr, size, *_ in s.transactions
        if kind == "write" or addr == pa
    ] == [("write", pa, 3)]


@cocotb.test()
async def io_bram_byte_read(dut: Any) -> None:
    """Check the address, width and Device attributes of two IO reads in one dword."""
    s = System(dut)
    s.memory[0x18003] = 0xA5
    s.memory[0x18006] = 0xFE
    s.memory[0x18007] = 0xCA
    body = _bram_mapping(s, 2)
    body += [
        load(5, 4, 3, 4),  # LBU
        load(6, 4, 6, 5),  # LHU on the same page
        csr(0, 0, 0x300),
        store(5, 1, 0x28, 0),
        store(6, 1, 0x30, 1),
    ]
    trap_program(s, body)
    await s.reset()
    mmu = dut.hart.cpu_inst.u_tomasulo
    adapter = dut.hart.uncached_adapter
    mmio: list[int] = []
    accepted: list[tuple[int, int, int]] = []

    def observe() -> None:
        if mmu.dmmu_out_valid.value and int(mmu.dmmu_out_addr.value) in (
            0x18003,
            0x18006,
        ):
            mmio.append(int(mmu.dmmu_out_is_mmio.value))
        if adapter.i_read_enable.value and adapter.o_read_ready.value:
            accepted.append(
                (
                    int(adapter.i_read_addr.value),
                    int(adapter.i_read_size.value),
                    int(adapter.i_read_device.value),
                )
            )

    s.before_edge = observe
    assert await s.until_write(0x40000028) == 0xA5
    assert await s.until_write(0x40000030) == 0xCAFE
    assert mmio == [1, 1]
    reads = [
        (addr, size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if kind == "read" and addr & ~7 == 0x18000
    ]
    for addr, size, cache in reads:
        dut._log.info("IO ARADDR=%#x ARSIZE=%d ARCACHE=%#x", addr, size, cache)
    assert accepted == [(0x18003, 0, 1), (0x18006, 1, 1)]
    assert reads == [(0x18003, 0, 0), (0x18006, 1, 0)]


@cocotb.test()
async def debug_slice_last_byte_is_precise(dut: Any) -> None:
    """Check a precise store fault at the last debug byte and a fill on the next page."""
    s = System(dut)
    pkg = cocotb.packages.riscv_pkg
    last = int(pkg.DebugSliceBase.value) + int(pkg.DebugSliceBytes.value) - 1
    next_page = (last & ~0xFFF) + 0x1000
    # Split the address between LUI x4 and the signed 12-bit load/store offset.
    upper = (last + 0x800) & ~0xFFF
    offset = last - upper
    body = [
        next_page | 0x237,
        load(6, 4, 3, 4),
        upper | 0x237,
        load(5, 4, offset, 4),
        store(5, 4, offset, 0),
    ]
    fault_pc = trap_program(s, body) + 4 * (len(body) - 1)
    s.memory[last] = 0xA5
    s.error_writes.add(last)
    await s.reset()
    assert await s.until_write(0x40000020) == last
    values = {addr: value for _, addr, value in s.effects}
    assert values[last] == 0xA5
    assert values[0x40000010] == 7 and values[0x40000018] == fault_pc
    assert 0x40000008 not in values
    assert not int(dut.o_fatal_error.value)
    assert any(
        (kind, addr, size, cache) == ("read", next_page, 3, 14)
        for _, kind, addr, size, cache, _ in s.transactions
    )
    assert [
        (kind, size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if addr == last
    ] == [("read", 0, 2), ("write", 0, 2)]


@cocotb.test()
async def device_read_waits_for_buffered_store(dut: Any) -> None:
    """Check that a parked MMIO load leaves the device untouched until drain."""
    s = System(dut)
    s.program(
        [
            0x400000B7,  # x1 = device base
            0x00109213,  # slli x4, x1, 1 (cached DDR)
            addi(6, 0, 0x5A),
            # Fill all four L1D store slots with distinct cold blocks. The
            # fifth store stays buffered while the LQ presents the read.
            store(6, 4, 0, 3),
            store(6, 4, 64, 3),
            store(6, 4, 128, 3),
            store(6, 4, 192, 3),
            store(6, 4, 256, 3),
            load(7, 1, 4, 4),  # destructive byte read
            store(7, 1, 8, 0),
            0x0000006F,
        ]
    )
    await s.reset()
    cpu = dut.hart.cpu_inst
    wrapper = cpu.u_tomasulo
    buffered_cycles = 0
    parked = 0
    accepts = 0

    def observe() -> None:
        nonlocal buffered_cycles, parked, accepts
        buffered = int(wrapper.wbuf_count.value)
        if buffered:
            buffered_cycles += 1
            assert not cpu.sq_committed_empty.value
            assert not cpu.o_mmio_read_pulse.value
            assert s.pops == 0
            parked += int(cpu.lq_device_request_pending.value)
        if cpu.o_mmio_read_pulse.value:
            assert not buffered and cpu.sq_committed_empty.value
            assert int(cpu.o_mmio_load_addr.value) == s.device_base + 4
            accepts += 1

    s.before_edge = observe
    assert await s.until_write(s.device_base + 8) == 0xA5
    assert buffered_cycles, "cached stores never reached the write buffer"
    assert parked, f"device request missed all {buffered_cycles} buffered cycles"
    assert accepts == s.pops == 1


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def normal_load_error_is_precise_and_does_not_fill_l0(
    dut: Any, status: int
) -> None:
    """Report a widened Normal-read fault against the requesting load."""
    s = System(dut)
    body = [0x00005237] + pointers(4)
    pc = trap_program(s, body + [load(5, 4, 3, 4)]) + 4 * len(body)
    s.error_reads.add(0x5000)
    await s.reset()
    errors = watch_errors(s, status)
    await s.until_write(0x40000020)
    assert errors == [("R", status)]
    assert [
        (size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if kind == "read" and addr == 0x5000
    ] == [(3, 14)]
    values = {a: v for _, a, v in s.effects}
    assert values[0x40000010] == 5 and values[0x40000018] == pc
    assert values[0x40000020] == 0x5003
    assert not int(dut.o_fatal_error.value)
    assert 0x40000008 not in values


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def normal_sc_and_amo_b_errors_remain_precise(dut: Any, status: int) -> None:
    """SC and AMO stay in the ROB until B even in the write-through region."""
    for kind in (3, 0):
        s = System(dut)
        body = [0x00005237, addi(6, 0, 1)] + pointers(4)
        if kind == 3:
            body += [atomic(2, 5, 4)]
        body += [atomic(kind, 7, 4, 6)]
        pc = trap_program(s, body) + 4 * (len(body) - 1)
        s.error_writes.add(0x5000)
        await s.reset()
        errors = watch_errors(s, status)
        await s.until_write(0x40000020)
        assert errors == [("B", status)]
        values = {a: v for _, a, v in s.effects}
        assert values[0x40000010] == 7 and values[0x40000018] == pc
        assert values[0x40000020] == 0x5000
        assert not int(dut.o_fatal_error.value)
        assert 0x40000008 not in values
        assert sum(a == 0x5000 for _, a, _ in s.effects) == 1


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def retired_normal_store_failure_stops_at_fence(dut: Any, status: int) -> None:
    """Make a late Normal-store failure fatal without releasing FENCE."""
    s = System(dut)
    s.allow_fatal = True
    s.program(
        [
            0x400000B7,
            0x00005237,
        ]
        + pointers(1, 4)
        + [
            addi(6, 0, 0x5A),
            store(6, 4, 3, 0),
            0x0FF0000F,
            store(6, 1, 8, 0),
            0x0000006F,
        ]
    )
    s.error_writes.add(0x5003)
    await s.reset()
    await s.start_with_memory()
    errors = watch_errors(s, status)
    retired: list[int] = []
    for _ in range(4000):
        await s.step()
        valid = int(dut.o_debug_commit_valid.value)
        if valid & 1:
            retired.append(int(dut.o_debug_commit_pc.value))
        if valid & 2:
            retired.append(int(dut.o_debug_commit_2_pc.value))
        if valid:
            assert not errors, "retirement reached or followed the bad B response"
        if int(dut.o_fatal_error.value):
            break
    before_fence = 4 + len(pointers(1, 4))  # through SB
    assert retired == [s.boot + 4 * i for i in range(before_fence)]
    assert errors == [("B", status)]
    assert int(dut.o_fatal_error.value)
    for _ in range(200):
        assert int(dut.o_fatal_error.value) and int(dut.o_fatal_addr.value) == 0x5003
        assert not dut.o_debug_commit_valid.value
        await s.step()
    assert sum(a == 0x5003 for _, a, _ in s.effects) == 1
    assert all(a != 0x40000008 for _, a, _ in s.effects)


@cocotb.test()
async def fence_i_observes_modified_normal_instruction(dut: Any) -> None:
    """Warm a line, rewrite its instruction, fence.i and execute the new code."""
    s = System(dut)
    # Function at 0x1200 returns x7=1. Replace its first ADDI with x7=2.
    s.program([addi(7, 0, 1), 0x00008067], 0x1200)
    s.memory.update(
        {0x5000 + n: b for n, b in enumerate(addi(7, 0, 2).to_bytes(4, "little"))}
    )
    s.program(
        [
            0x40000437,
            0x00001237,
            addi(4, 4, 0x200),
        ]
        + pointers(8, 4)
        + [
            (4 << 15) | (1 << 7) | 0x67,
            store(7, 8, 0x10, 3),
            0x000052B7,
        ]
        + pointers(5)
        + [
            load(6, 5, 0, 2),
            store(6, 4, 0, 2),
            0x0000100F,
            (4 << 15) | (1 << 7) | 0x67,
            store(7, 8, 0x18, 3),
            addi(6, 0, 1),
            store(6, 8, 8, 0),
            0x0000006F,
        ]
    )
    await s.reset()
    assert await s.until_write(0x40000008) == 1
    values = {a: v for _, a, v in s.effects}
    assert values[0x40000010] == 1 and values[0x40000018] == 2
    assert sum(kind == "read" and a == 0x1200 for _, kind, a, *_ in s.transactions) >= 2


@cocotb.test()
async def late_normal_write_error_stops_an_unfenced_alu_loop(dut: Any) -> None:
    """Fatal control stops both retirement lanes without relying on a fence."""
    s = System(dut)
    s.allow_fatal = True
    s.program(
        [
            0x00005237,
        ]
        + pointers(4)
        + [
            addi(6, 0, 0x5A),
            store(6, 4, 3, 0),
            addi(7, 0, 0),
            addi(7, 7, 1),
            addi(8, 8, 1),
            0xFF9FF06F,  # JAL x0,-8: repeat the independent ALU operations.
        ]
    )
    s.error_writes.add(0x5003)
    await s.reset()
    for _ in range(4000):
        await s.step()
        if int(dut.o_fatal_error.value):
            break
    assert int(dut.o_fatal_error.value)
    assert int(dut.o_fatal_addr.value) == 0x5003
    for cycle in range(200):
        await s.step()
        assert int(dut.o_fatal_error.value)
        if cycle > 3:
            assert not int(dut.o_commit_valid.value)
            assert not int(dut.o_debug_commit_valid.value)
    assert sum(a == 0x5003 for _, a, _ in s.effects) == 1


@cocotb.test()
async def lrsc_private_bram_retry(dut: Any) -> None:
    """Check private LR/SC with the Normal read cache enabled."""
    await _private_progress(dut)
