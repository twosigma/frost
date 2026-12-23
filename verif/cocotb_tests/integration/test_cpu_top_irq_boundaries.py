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

"""Exercise interrupt and debug entry across memory and retirement boundaries."""

from collections import Counter
from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.integration.memory_order import SPIN
from cocotb_tests.integration.test_cpu_top import (
    DATA,
    M_SEED,
    MTVEC,
    S_SEED,
    STVEC,
    TrapBench,
    addi,
    load,
    store,
    write_csr,
)
from cocotb_tests.integration.test_cpu_top_interrupts import (
    MRET,
    SRET,
    WFI,
    timer_setup,
)
from cocotb_tests.integration.test_cpu_top_writethrough import atomic
from cocotb_tests.vector.test_vec_unit_offhead import enc_vmv_vx, enc_vse32
from encoders.instruction_encode import enc_lui

AMO_ADDR = 0x5000
PARK = 0x17C00
DRET = 0x7B200073
RESUME = 0x1300
AMOADD = atomic(0, 5, 12, 6)  # amoadd.d x5, x6, (x12)
MTIP = 2
IRQ = 1 << 63
TIMER = IRQ | 7


class BoundaryBench(TrapBench):
    """Watch registered retirement in both slots, including handler return."""

    def __init__(self, dut: Any) -> None:
        """Make instruction fetch fast and keep uncached AMO requests outstanding."""
        super().__init__(dut)
        self.always_ready = True
        self.read_latency[AMO_ADDR] = 32
        self.read_delay = lambda addr: self.read_latency.get(addr, 3)
        self.write_latency = 32
        self.lq = self.cpu.u_tomasulo.u_lq
        self.launches: list[int] = []
        self.program([41, 0], AMO_ADDR)
        self.program([MRET], MTVEC)
        self.program([SRET], STVEC)
        self.program([SPIN], PARK)
        self.program([DRET], RESUME)
        self.setup.append(enc_lui(12, AMO_ADDR >> 12))

    async def machine(self, body: list[int]) -> int:
        """Enable MTIP and place the first pair in one fetch block."""
        self.setup += write_csr(0x304, 128) + write_csr(0x300, 8)
        if len(self.setup) % 2:
            self.setup.append(addi(0, 0, 0))
        return await self.start(body)

    def observe(self) -> None:
        """Count real AMO launches and forbid early, repeated or dual saves."""
        self.retired.extend(self.committed_pcs())
        if self.lq.amo_launch.value:
            assert not self.lq.launching_is_cached.value
            assert int(self.lq.o_mem_read_addr.value) == AMO_ADDR
            self.launches.append(self.cycle)
        t = self.trap
        m, s = bool(t.o_trap_save_m.value), bool(t.o_trap_save_s.value)
        if m or s:
            assert self.trigger and self.saved is None and m != s
            assert not t.o_trap_enter_d.value
            self.saved = (
                "m" if m else "s",
                (
                    int(t.o_trap_cause.value),
                    int(t.o_trap_value.value),
                    int(t.o_trap_pc.value),
                ),
                int(t.o_trap_target.value),
            )

    async def reach(self, condition: Callable[[], bool], event: str) -> None:
        """Bound progress to each directed stimulus or program milestone."""
        for _ in range(1024):
            if condition():
                return
            await self.step()
        raise AssertionError(
            f"missing {event}: retired={self.retired[-12:]} saved={self.saved} effects={self.effects}"
        )

    async def resume(self, address: int) -> None:
        """Hold GO through acceptance and wait for the debug program's DRET."""
        d = self.dut
        assert d.o_dbg_parked.value
        d.i_dbg_go_addr.value = address
        d.i_dbg_go.value = 1
        await self.reach(lambda: bool(d.o_dbg_go_taken.value), "debug GO")
        await self.step()
        d.i_dbg_go.value = 0
        await self.reach(
            lambda: not d.o_debug_mode.value or bool(d.o_dbg_cmd_err.value), "DRET"
        )
        assert not d.o_dbg_cmd_err.value

    async def check_add(self, pc: int, spin: int) -> None:
        """Require one complete read-modify-write, even across entry and return."""
        start = len(self.retired)
        await self.reach(lambda: spin in self.retired[start:], "resumed spin after AMO")
        for _ in range(16):
            await self.step()
        assert self.retired.count(pc) == len(self.launches) == 1
        assert [
            (op, size, cache)
            for _, op, addr, size, cache, _ in self.transactions
            if addr == AMO_ADDR
        ] == [("read", 3, 2), ("write", 3, 2)]
        assert [(addr, data) for _, addr, data in self.effects] == [(AMO_ADDR, 42)]
        assert [addr for _, addr in self.completed_writes] == [AMO_ADDR]
        assert self.reg(5) == 41


@cocotb.test()
async def single_step_vector_store_before_uncached_amo(dut: Any) -> None:
    """Step VSE32.V with a ready, disjoint AMOADD.D immediately behind it."""
    b = BoundaryBench(dut)
    cpu, r, t = b.cpu, b.rob, b.trap
    lq = b.lq
    vmt = cpu.gen_vector_unit.u_vmt
    b.read_latency[DATA] = 80
    pc = 0x2000
    setup = 0x1200
    b.program([SPIN])
    b.program(
        [
            addi(4, 0, 1),
            0x01F21213,  # slli x4, x4, 31 (DDR)
            enc_lui(12, AMO_ADDR >> 12),
            addi(6, 0, 1),
            *write_csr(0x300, 0x600),  # VS Dirty
            0xC101F057,  # vsetivli zero,3,e32,m1,tu,mu
            enc_vmv_vx(8, 6),
            *write_csr(0x7B1, pc),
            *write_csr(0x7B0, 7),  # dcsr.step, prv=M
            DRET,
        ],
        setup,
    )
    b.program([*write_csr(0x7B0, 3), DRET], RESUME)
    b.program([enc_vse32(8, 4), AMOADD, load(7, 4, 0, 3), SPIN], pc)
    await b.reset(haltreq=True)
    await b.start_with_memory()
    await b.reach(lambda: bool(dut.o_dbg_parked.value), "halt on reset")
    dut.i_dbg_haltreq.value = 0
    await b.resume(setup)
    retire = 0
    waiting: list[int] = []
    vector_blocks = busy = 0

    def sample() -> None:
        nonlocal retire, vector_blocks, busy
        b.observe()
        assert not b.launches, f"c{b.cycle}: AMO issued before debug resume"
        assert not lq.o_mem_read_en.value and not lq.o_amo_mem_write_en.value
        if cpu.step_done_set.value:
            assert not retire and cpu.rob_commit_valid_raw.value
            assert int(r.head_pc.value) == pc and r.head_next_valid.value
            assert int(r.head_next_pc.value) == pc + 4
            retire = b.cycle
        if not cpu.step_done_q.value:
            return
        assert r.head_valid.value and int(r.head_pc.value) == pc + 4
        assert cpu.rob_head_is_amo.value and not cpu.rob_commit_valid_raw.value
        live = int(vmt.retired_q.value) & int(vmt.live_q.value)
        if t.o_trap_enter_d.value:
            assert not live and cpu.vec_vmem_quiet.value
            assert int(t.o_dbg_cause.value) == 4 and int(t.o_trap_pc.value) == pc + 4
            return

        assert live and not cpu.vec_vmem_quiet.value
        assert cpu.trap_drain_wait.value and not cpu.trap_taken.value
        assert lq.i_sq_committed_empty.value and not cpu.atomic_start_hold_q.value
        if b.cycle == retire + 1:
            # The registered head match follows the registered commit.
            assert b.committed_pcs() == [pc]
            return
        match = (
            int(lq.lq_valid.value)
            & int(lq.lq_is_amo.value)
            & int(lq.lq_addr_valid.value)
            & int(lq.rob_head_match_q.value)
        )
        assert match and not (int(lq.lq_issued.value) & match)
        assert cpu.atomic_live_shield_q.value and not cpu.trap_amo_shield.value
        # Track both interlocks separately. Either one can hide a lost guard.
        vector_blocks += bool(
            int(lq.vec_hold_d.value) & int(lq.issue_block_q.value) & match
        )
        busy += bool(
            cpu.u_tomasulo.i_backend_recovery_hold.value and lq.i_mem_bus_busy.value
        )
        waiting.append(b.cycle)

    b.before_edge = sample
    await b.reach(lambda: bool(dut.o_dbg_parked.value), "step entry after vector drain")
    assert b.retired == [pc] and retire
    assert len(waiting) >= 4 and waiting == list(range(retire + 2, b.cycle))
    assert vector_blocks == busy == len(waiting)
    assert int(cpu.csr_dpc.value) == pc + 4 and int(b.file.dcsr_cause.value) == 4
    assert not any(addr == AMO_ADDR for _, _, addr, *_ in b.transactions)
    assert not b.effects
    entry = b.cycle
    await b.resume(RESUME)
    b.before_edge = b.observe
    assert not b.launches
    b.retired.clear()
    await b.check_add(pc + 4, pc + 12)
    assert b.retired[:3] == [pc + 4, pc + 8, pc + 12]
    assert b.reg(7) == (1 << 32) | 1
    dut._log.info(
        "VSE32 retire=%d ready AMO blocked=%d..%d step entry=%d DPC=%#x "
        "resumed AMO launch=%d writes=%s",
        retire,
        waiting[0],
        waiting[-1],
        entry,
        pc + 4,
        b.launches[0],
        b.effects,
    )


@cocotb.test()
@cocotb.parametrize(phase=["read", "write", "retire"], halt=[False, True])
async def timer_during_uncached_amo(dut: Any, phase: str, halt: bool) -> None:
    """Race MTIP and optional haltreq against both AMO responses and retirement."""
    b = BoundaryBench(dut)
    pc = await b.machine([AMOADD, SPIN])
    r, t = b.rob, b.trap
    if phase == "read":
        await b.reach(
            lambda: any(a == AMO_ADDR for _, _, a, *_ in b.transactions), "AR"
        )
        assert not b.effects
    elif phase == "write":
        await b.reach(lambda: bool(b.effects), "AW and W")
        assert not b.completed_writes
    else:
        await b.reach(
            lambda: (
                bool(b.cpu.rob_commit_valid_raw.value) and int(r.head_pc.value) == pc
            ),
            "AMO retirement",
        )
    assert r.head_valid.value and int(r.head_pc.value) == pc

    def sample() -> None:
        # Check through the raw retire edge, even if the interrupt takes later.
        if r.head_valid.value and int(r.head_pc.value) == pc:
            assert b.cpu.trap_amo_shield.value and not t.o_trap_taken.value
        b.observe()

    b.before_edge = sample
    b.arm()
    dut.i_interrupts.value = MTIP
    dut.i_dbg_haltreq.value = int(halt)
    if halt:
        await b.reach(lambda: bool(t.o_trap_taken.value), "halt and timer take")
        assert t.d_int_take_ready.value and t.m_int_take_ready.value
        assert t.o_trap_enter_d.value and int(t.o_dbg_cause.value) == 3
        assert int(t.o_trap_pc.value) == pc + 4
        await b.step()  # Sample the registered AMO commit on the entry edge.
        assert b.retired.count(pc) == len(b.completed_writes) == 1
        assert int(b.cpu.csr_dpc.value) == pc + 4 and int(b.file.dcsr_cause.value) == 3
        assert b.saved is None and b.bank("m") == M_SEED and b.bank("s") == S_SEED
        dut.i_dbg_haltreq.value = 0
        await b.resume(RESUME)
    assert await b.wait_for_save(512) == ("m", (TIMER, 0, pc + 4), MTVEC)
    assert b.retired.count(pc) == len(b.completed_writes) == 1
    dut.i_interrupts.value = 0
    await b.check_add(pc, pc + 4)


@cocotb.test()
@cocotb.parametrize(withdraw=[False, True])
async def timer_wake_uncached_amo(dut: Any, withdraw: bool) -> None:
    """Wake WFI, then either take the timer or release the same queued AMO."""
    b = BoundaryBench(dut)
    pc = await b.machine([WFI, AMOADD, SPIN])
    r, t = b.rob, b.trap
    await b.reach(
        lambda: int(r.serial_state.value) == 4 and bool(r.head_next_valid.value),
        "WFI with queued AMO",
    )
    assert int(r.head_pc.value) == pc and int(r.head_next_pc.value) == pc + 4
    assert b.cpu.rob_head_is_wfi.value and not b.cpu.interrupt_pending.value
    b.arm()
    dut.i_interrupts.value = MTIP
    await b.step()
    assert b.committed_pcs() == [pc] and int(r.head_pc.value) == pc + 4
    await b.step()
    assert b.cpu.rob_head_is_amo.value and b.cpu.atomic_start_hold_q.value
    assert t.m_take_armed_q.value and not b.launches and not b.effects
    if withdraw:
        dut.i_interrupts.value = 0
        tag = int(r.head_idx.value)
        for _ in range(64):
            assert not b.saved and not b.cpu.flush_all.value
            assert r.head_valid.value and int(r.head_idx.value) == tag
            if b.launches:
                break
            await b.step()
        assert b.launches, "withdrawal did not release the same AMO"
        assert not t.m_take_armed_q.value and not b.cpu.atomic_start_hold_q.value
    else:
        assert await b.wait_for_save() == ("m", (TIMER, 0, pc + 4), MTVEC)
        assert not b.launches and not b.effects and b.reg(5) == 99
        dut.i_interrupts.value = 0
    await b.check_add(pc + 4, pc + 8)
    assert b.retired.count(pc) == 1
    if withdraw:
        assert b.saved is None and b.bank("m") == M_SEED and b.bank("s") == S_SEED


@cocotb.test()
@cocotb.parametrize(cause=[9, 5])
async def delegated_interrupt_during_fetch_stall(dut: Any, cause: int) -> None:
    """Take delegated SEIP or STIP with the first S-mode fetch held on AXI."""
    b = BoundaryBench(dut)
    pc = 0x1800
    enable = 1 << cause
    b.setup += [
        *write_csr(0x303, enable),
        *write_csr(0x304, enable),
        *timer_setup(100),
        *write_csr(0x306, 2),  # mcounteren.TM permits stimecmp writes in S.
        *write_csr(0x341, pc),
        *write_csr(0x300, 0x802),  # MPP=S, SIE=1
    ]
    if cause == 5:
        b.program([*write_csr(0x14D, 200), SRET], STVEC)
    b.program([addi(5, 5, 1), SPIN], pc)
    await b.start([MRET])
    await b.reach(
        lambda: bool(dut.o_axi_arvalid.value) and int(dut.o_axi_araddr.value) == pc,
        "S-mode fetch",
    )
    assert int(dut.o_axi_arprot.value) & 4
    assert int(b.cpu.csr_priv.value) == 1 and b.cpu.csr_sstatus_sie_direct.value
    b.ar_stalls = 24
    await b.step()
    assert "ar" in b.held and not b.rob.head_valid.value
    b.arm(m=(*M_SEED[:2], pc))
    if cause == 9:
        dut.i_seip.value = 1
    else:
        dut.i_mtime.value = 100
    assert await b.wait_for_save(24) == ("s", (IRQ | cause, 0, pc), STVEC)
    assert "ar" in b.held and pc not in b.retired
    assert b.reg(5) == 99 and int(b.cpu.csr_mstatus.value) & (1 << 8)
    dut.i_seip.value = 0
    b.ar_stalls = None
    await b.reach(lambda: bool(b.trap.o_sret_taken.value), "SRET")
    assert int(b.trap.o_trap_target.value) == pc
    assert pc not in b.retired and not b.cpu.csr_s_pending.value
    await b.reach(lambda: pc + 4 in b.retired, "SRET and resumed spin")
    assert b.retired.count(pc) == 1 and b.reg(5) == 100
    assert int(b.cpu.csr_priv.value) == 1 and b.cpu.csr_sstatus_sie_direct.value


@cocotb.test()
async def timer_at_full_l1d_store_buffer(dut: Any) -> None:
    """Delay cold fills so all eight records and the fence hold retirement."""
    b = BoundaryBench(dut)
    l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
    offsets = range(0, 10 * 64, 64)
    b.read_latency[DATA] = 256
    body = []
    for i, off in enumerate(offsets):
        body += [addi(7, 0, 70 + i), store(7, 10, off, 3)]
    body += [
        0x0FF0000F,
        *(load(13 + i, 10, off, 3) for i, off in enumerate(offsets)),
        SPIN,
    ]
    pc = await b.machine(body)
    fence = pc + 8 * len(offsets)
    spin = pc + 4 * (len(body) - 1)
    installs: Counter[tuple[int, int, int]] = Counter()
    counts: set[int] = set()
    held = 0

    def sample() -> None:
        nonlocal held
        count = int(l1d.store_count.value)
        if l1d.store_pop.value:
            installs[
                int(l1d.pending_addr_q.value),
                int(l1d.pending_mask_q.value),
                int(l1d.pending_data_q.value) & ((1 << 64) - 1),
            ] += 1
        if b.trigger and not b.saved:
            counts.add(count)
            if count:
                assert not b.trap.o_trap_save_m.value
            if b.trap.m_take_armed_q.value and count:
                assert (
                    b.rob.i_commit_hold.value and not b.cpu.rob_commit_valid_raw.value
                )
                held += 1
        b.observe()

    b.before_edge = sample
    await b.reach(
        lambda: (
            int(l1d.store_count.value) == 8
            and b.rob.head_valid.value
            and int(b.rob.head_pc.value) == fence
        ),
        "full L1D and fence",
    )
    assert not l1d.o_store_ready.value and not b.cpu.sq_committed_empty_trap.value
    b.arm()
    dut.i_interrupts.value = MTIP
    assert await b.wait_for_save(1024) == ("m", (TIMER, 0, fence), MTVEC)
    dut.i_interrupts.value = 0
    expected = Counter((DATA + off, 0xFF, 70 + i) for i, off in enumerate(offsets))
    assert held and counts == set(range(9)), (held, counts)
    assert installs == expected and not l1d.store_count.value
    assert b.retired[-2 * len(offsets) :] == list(range(pc, fence, 4))
    await b.reach(lambda: spin in b.retired, "post-MRET readback")
    assert installs == expected and b.retired.count(fence) == 1
    assert all(b.reg(13 + i) == 70 + i for i, _ in enumerate(offsets))
    dut._log.info("L1D drain counts=%s held cycles=%d", sorted(counts), held)
