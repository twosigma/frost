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

"""Exercise Sv39 with real page tables, S-mode instructions and external AXI.

On the 32-bit map, a 2 MiB leaf maps 0x0040_0000 to 0x8000_0000 (and a 1 GiB
leaf maps 0x4000_0000 to 0x8000_0000). The first MiB below 0x8010_0000 is
unmapped; the DDR window above 0x8010_0000 has no uncached alias. Place the
program and page tables outside those mixed leaves so only data accesses can
generate bus traffic to either half.
"""

import os
from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from encoders.instruction_encode import Funct3, enc_lui, enc_r
from cocotb_tests.mmu.test_ptw_walk_cache import (
    A,
    D,
    R,
    V,
    W,
    X,
    DFAULT_ACCESS,
    DFAULT_NONE,
    DFAULT_PAGE,
    pte,
)

BITS = int(os.environ.get("FROST_TEST_PA_BITS", "32"))
DDR = 0x8010_0000 if BITS == 32 else 1 << (BITS - 1)
ROOT = DDR + 0x30_0000
MIDDLE, TEXT_PT, DATA_PT = ROOT + 0x1000, ROOT + 0x2000, ROOT + 0x3000
PC = 0x4000
TEXT = DDR + (0x20_4000 if BITS == 32 else 0x4000)
DATA = DDR + (0x4000 if BITS == 32 else 0x8000)
VA = 0x0050_4000
BELOW = 0x004F_FFF8
GIGA_VA = 0x4010_4000
GIGA_BELOW = 0x400F_FFF8
DEVICE = 0x4410_4000
VALUE = 0x1234_5678_9ABC_DEF0
(
    FETCH_ACCESS,
    LOAD_ACCESS,
    STORE_ACCESS,
    S_ECALL,
    LOAD_PAGE,
    STORE_PAGE,
) = 1, 5, 7, 9, 13, 15
MRET, ECALL = 0x30200073, 0x00000073


def _put(s: System, addr: int, value: int) -> None:
    for i, byte in enumerate(value.to_bytes(8, "little")):
        s.memory[addr + i] = byte


def _program(
    s: System, va: int, write: bool, warm_va: int | None, body: list[int] | None = None
) -> None:
    # M-mode starts in low Normal memory. Literal loads preserve the full
    # satp.PPN. x1 points at the device registers used by the trap handler.
    for i, literal in enumerate(
        (1 << 62, (8 << 60) | (ROOT >> 12), 1 << 11, va, warm_va or 0)
    ):
        _put(s, 0x200 + 8 * i, literal)
    s.program(
        [
            0x400000B7,  # lui x1, 0x40000
            0x000022B7,  # lui x5, 2
            csr(0, 5, 0x305),  # mtvec
            load(5, 0, 0x200, 3),
            csr(0, 5, 0x30A),  # menvcfg.PBMTE
            load(5, 0, 0x208, 3),
            csr(0, 5, 0x180),  # satp
            0x12000073,  # sfence.vma
            load(5, 0, 0x210, 3),
            csr(0, 5, 0x300),  # mstatus.MPP = S
            load(2, 0, 0x218, 3),
            load(6, 0, 0x220, 3),
            addi(3, 0, 0x5A),
            PC | (7 << 7) | 0x37,  # lui x7, PC >> 12
            addi(5, 7, 0x100 if warm_va is not None else 0),
            csr(0, 5, 0x341),  # mepc
            MRET,
        ]
    )
    # A warm probe accesses warm_va first (either faulting below DDR or retiring
    # an ECALL after a clean load), then returns to the target without changing
    # satp or fencing. Two disjoint mailboxes record both traps.
    s.program(
        [
            csr(5, 0, 0x342, 2),
            store(5, 1, 0x10, 3),  # mcause
            csr(5, 0, 0x341, 2),
            store(5, 1, 0x18, 3),  # mepc
            csr(5, 0, 0x343, 2),
            store(5, 1, 0x20, 3),  # mtval
            store(3, 1, 0x28, 3),  # load result
            addi(1, 1, 0x20),
            csr(0, 7, 0x341),
            MRET,
        ],
        0x2000,
    )
    s.program([load(0, 6, 0, 3), ECALL, 0x6F], TEXT + 0x100)
    s.program(
        body
        if body is not None
        else [store(3, 2, 0, 3) if write else load(3, 2, 0, 3), ECALL, 0x6F],
        TEXT,
    )


async def _probe(
    dut: Any,
    va: int,
    pa: int,
    expected: int,
    *,
    write: bool = False,
    pbmt: int = 0,
    level: int = 0,
    warm_va: int | None = None,
    warm_pa: int | None = None,
    warm_expected: int = LOAD_ACCESS,
    text_extra: int = 0,
    pointer_extra: int = 0,
    reserved: bool = False,
    leaf_flags: int = V | R | W | A | D,
) -> None:
    assert len(dut.o_axi_araddr) == len(dut.o_axi_awaddr) == BITS
    s = System(dut)
    _program(s, va, write, warm_va)
    _put(s, ROOT, pte(MIDDLE >> 12, V))
    _put(s, MIDDLE, pte(TEXT_PT >> 12, V))
    _put(s, TEXT_PT + 8 * (PC >> 12), pte((TEXT | text_extra) >> 12, V | R | X | A))
    if va >> 12 != PC >> 12:
        if level == 2:
            slot = ROOT + 8 * (va >> 30)
        else:
            slot = MIDDLE + 8 * ((va >> 21) & 511)
            if level == 0:
                _put(s, slot, pte((DATA_PT | pointer_extra) >> 12, V))
                slot = DATA_PT + 8 * ((va >> 12) & 511)
        shift = 12 + 9 * level
        mask = (1 << shift) - 1
        assert (va & mask) == (pa & mask)
        entry = pte((pa & ~mask) >> 12, leaf_flags, pbmt)
        _put(s, slot, entry | (int(reserved) << 54))
    # A truncated out-of-range PPN would find the same sentinel as a valid load.
    _put(s, pa & ((1 << BITS) - 1), VALUE)
    if warm_pa is not None:
        _put(s, warm_pa & ((1 << BITS) - 1), VALUE)

    # Observe the DMMU's resolution as well as the architectural trap and
    # external bus. Warm probes distinguish a resident DTLB hit from a re-walk.
    mmu = dut.hart.cpu_inst.u_tomasulo.u_dmmu
    walks: list[int] = []
    results: list[tuple[int, int, int]] = []

    def sample() -> None:
        if int(mmu.o_walk_req_valid.value) and int(mmu.i_walk_req_ready.value):
            walks.append(int(mmu.o_walk_vpn.value))
        if int(mmu.o_iss_out_valid.value):
            results.append(
                (
                    int(mmu.o_iss_out_fault.value),
                    int(mmu.o_iss_out_addr.value),
                    int(mmu.o_iss_out_is_mmio.value),
                )
            )

    await s.reset()
    s.before_edge = sample
    warm = warm_va is not None
    box = s.device_base + 0x10 + 0x20 * warm
    await s.until_write(box + 24)
    reports = {addr: value for _, addr, value in s.effects}
    cause, epc, tval, result = (reports[box + i] for i in (0, 8, 16, 24))
    # Exclude the boot, trap handler, page walks and instruction fetches.
    # The RX data word, at TEXT + 0x180, occupies a separate cache line.
    bus = [
        (kind, addr, size, cache)
        for _, kind, addr, size, cache, _ in s.transactions
        if not (
            0x200 <= addr <= 0x220
            or 0x1000 <= addr < 0x3000
            or s.device_base <= addr < s.device_base + 0x50
            or ROOT <= addr < ROOT + 0x4000
            or TEXT <= addr < TEXT + 0x140
        )
    ]
    kind_label = {0: "4K", 1: "2M", 2: "1G"}[level]
    dut._log.info(
        f"PA{BITS} {kind_label} {'warm' if warm else 'cold'} "
        f"{'sd' if write else 'ld'} VA={va:#x} PA={pa:#x} PBMT={pbmt} "
        f"text={TEXT | text_extra:#x} pointer_extra={pointer_extra:#x} "
        f"mcause={cause} mepc={epc:#x} mtval={tval:#x} x3={result:#x} "
        "walks=%s DMMU(fault,addr,mmio)=%s AXI=%s",
        [hex(vpn) for vpn in walks],
        [(fault, hex(addr), mmio) for fault, addr, mmio in results],
        [(kind, hex(addr), size, cache) for kind, addr, size, cache in bus],
    )
    reads = {
        a
        for _, kind, a, size, cache, _ in s.transactions
        if kind == "read" and (size, cache) == (6, 15)
    }
    assert {ROOT, MIDDLE, TEXT_PT} <= reads
    expected_bus: list[tuple[str, int, int, int]] = []
    if warm_va is not None:
        if warm_expected == S_ECALL:
            assert warm_pa is not None
            assert [reports[box - 32 + i] for i in (0, 8, 16)] == [
                S_ECALL,
                PC + 0x104,
                0,
            ]
            assert results[0] == (DFAULT_NONE, warm_pa, 0)
            expected_bus.append(("read", warm_pa & ~63, 6, 15))
        else:
            assert [reports[box - 32 + i] for i in (0, 8, 16)] == [
                warm_expected,
                PC + 0x100,
                warm_va,
            ]
            assert results[0] == (DFAULT_ACCESS, warm_va, 0)
        results = results[1:]
    if level > 0:
        if warm_va is not None:
            # PTW refuses an overlapping NC/IO leaf up front without installing
            # it in DTLB, so the second access walks again. A PMA mixed leaf
            # installs on the first walk so the second access hits the DTLB.
            expected_walks = [warm_va >> 12, va >> 12] if pbmt else [warm_va >> 12]
        else:
            expected_walks = [va >> 12]
        assert walks == expected_walks, walks
    if expected == FETCH_ACCESS:
        assert (cause, epc, tval) == (FETCH_ACCESS, PC, PC)
        assert TEXT not in reads and not results and not bus
        return
    assert TEXT in reads
    if level == 0 and va >> 12 != PC >> 12:
        data_pte_line = (DATA_PT + 8 * ((va >> 12) & 511)) & ~63
        assert (data_pte_line in reads) == (pointer_extra == 0)
    assert cause == expected
    if expected == S_ECALL:
        assert epc == PC + 4
        assert result == (0x5A if write else VALUE)
        assert results == [(DFAULT_NONE, pa, int(pa == DEVICE))]
        if pa == DEVICE:
            expected_bus.append(("write" if write else "read", pa, 3, 0))
        else:
            expected_bus.append(("read", pa & ~63, 6, 15))
        assert bus == expected_bus
    else:
        assert (epc, tval) == (PC, va)
        fault_kind = (
            DFAULT_PAGE if expected in (LOAD_PAGE, STORE_PAGE) else DFAULT_ACCESS
        )
        assert results == [(fault_kind, va, 0)]
        assert bus == expected_bus


@cocotb.test()
async def highest_implemented_ppn_bit(dut: Any) -> None:
    """Fetch and read an RX page, then read a separate RW page with the top bit set."""
    await _probe(dut, PC + 0x180, TEXT + 0x180, S_ECALL)
    await _probe(dut, VA, DATA, S_ECALL)


@cocotb.test()
async def s1_cache_refill_preserves_top_ppn_bit(dut: Any) -> None:
    """Evict page 0 from the 16-entry DTLB, refill from S1C, and hit the top PPN bit."""
    assert len(dut.o_axi_araddr) == len(dut.o_axi_awaddr) == BITS
    s = System(dut)
    base_va = 0x0050_0000
    # Straight-line walk across 17 distinct 4 KiB pages chained by x3->x2/x8
    # dependencies so MEM_RS issues them in order, then read page 0 twice
    # (S1C refill, then DTLB hit).
    body = [
        addi(8, 2, 0),  # x8 = base_va (saved page 0 VA)
        enc_lui(4, 1),  # x4 = 0x1000
    ]
    for _ in range(17):
        body.extend(
            [
                load(3, 2, 0, 3),
                enc_r(0, 3, 3, Funct3.XOR, 5),
                enc_r(0, 5, 2, Funct3.ADD_SUB, 2),
                enc_r(0, 4, 2, Funct3.ADD_SUB, 2),
            ]
        )
    body.extend(
        [
            enc_r(0, 3, 3, Funct3.XOR, 5),
            enc_r(0, 5, 8, Funct3.ADD_SUB, 8),
            load(3, 8, 0, 3),  # ld x3, 0(x8): S1C hit + DTLB refill
            enc_r(0, 3, 3, Funct3.XOR, 5),
            enc_r(0, 5, 8, Funct3.ADD_SUB, 8),
            load(3, 8, 0, 3),  # ld x3, 0(x8): DTLB hit after refill
            ECALL,
            0x6F,
        ]
    )
    _program(s, base_va, write=False, warm_va=None, body=body)
    _put(s, ROOT, pte(MIDDLE >> 12, V))
    _put(s, MIDDLE, pte(TEXT_PT >> 12, V))
    _put(s, MIDDLE + 8 * (base_va >> 21), pte(DATA_PT >> 12, V))
    _put(s, TEXT_PT + 8 * (PC >> 12), pte(TEXT >> 12, V | R | X | A))
    for i in range(17):
        page_pa = DATA + i * 0x1000
        _put(
            s,
            DATA_PT + 8 * (((base_va >> 12) & 511) + i),
            pte(page_pa >> 12, V | R | A),
        )
        _put(s, page_pa, VALUE + i)

    mmu = dut.hart.cpu_inst.u_tomasulo.u_dmmu
    dtlb = mmu.u_dtlb
    ppn_bits = BITS - 12
    ppn_mask = (1 << ppn_bits) - 1
    expected_vpn = base_va >> 12
    expected_ppn = DATA >> 12
    assert expected_ppn & (1 << (ppn_bits - 1))
    assert (expected_ppn >> ppn_bits) == 0

    walks: list[int] = []
    results: list[tuple[int, int, int]] = []
    sources: list[tuple[str, int, int]] = []
    refills: list[tuple[int, int]] = []
    installed_slots: list[tuple[int, int, int, int, int, int]] = []
    s1c_refill_pending = 0
    pending_source: tuple[str, int, int] | None = None
    pending_refill_slot: int | None = None

    def sample() -> None:
        nonlocal s1c_refill_pending, pending_source, pending_refill_slot
        if pending_refill_slot is not None:
            slot = pending_refill_slot
            installed_slots.append(
                (
                    slot,
                    (int(dtlb.e_valid.value) >> slot) & 1,
                    int(dtlb.e_vpn[slot].value),
                    int(dtlb.e_level[slot].value),
                    int(dtlb.e_ppn[slot].value),
                    (int(dtlb.e_ppn_hi_nonzero.value) >> slot) & 1,
                )
            )
            pending_refill_slot = None
        if int(mmu.o_iss_out_valid.value):
            assert pending_source is not None
            results.append(
                (
                    int(mmu.o_iss_out_fault.value),
                    int(mmu.o_iss_out_addr.value),
                    int(mmu.o_iss_out_is_mmio.value),
                )
            )
            sources.append(pending_source)
        if int(mmu.o_walk_req_valid.value) and int(mmu.i_walk_req_ready.value):
            walks.append(int(mmu.o_walk_vpn.value))
        if int(mmu.s1c_refill_valid_q.value):
            s1c_refill_pending += 1
        if int(mmu.s1c_refill_fire.value):
            assert int(mmu.dtlb_install_valid.value)
            slot = int(dtlb.repl_ptr_q.value)
            refills.append((int(mmu.s1c_refill_vpn_q.value), slot))
            pending_refill_slot = slot
        if int(mmu.i_flush_all.value):
            pending_source = None
        elif int(mmu.iss_can_bypass.value):
            pending_source = (
                "dtlb_bypass",
                int(mmu.bypass_ppn.value),
                int(mmu.issue_match.value),
            )
        elif int(mmu.s1_move.value):
            if int(mmu.tlb_hit.value) & 1:
                pending_source = (
                    "dtlb_s1",
                    int(mmu.tlb_ppn.value) & ppn_mask,
                    int(dtlb.lowest_match.value) & 0xFFFF,
                )
            elif int(mmu.s1c_hit.value):
                pending_source = ("s1c", int(mmu.s1c_ppn.value), 0)
            elif int(mmu.walk_resp_for_s1.value):
                pending_source = ("walk", int(mmu.walk_ppn.value), 0)
            else:
                pending_source = ("other", 0, 0)
        else:
            pending_source = None

    await s.reset()
    s.before_edge = sample
    box = s.device_base + 0x10
    await s.until_write(box + 24)
    reports = {addr: value for _, addr, value in s.effects}
    cause, epc, _, result = (reports[box + i] for i in (0, 8, 16, 24))
    assert (cause, epc, result) == (S_ECALL, PC + 4 * (len(body) - 2), VALUE)
    assert walks == [expected_vpn + i for i in range(17)], walks
    assert s1c_refill_pending == 1, s1c_refill_pending
    assert len(refills) == 1 and refills[0][0] == expected_vpn, refills
    refill_slot = refills[0][1]
    assert installed_slots == [(refill_slot, 1, expected_vpn, 0, expected_ppn, 0)], (
        installed_slots
    )
    expected_results = [(DFAULT_NONE, DATA + i * 0x1000, 0) for i in range(17)] + [
        (DFAULT_NONE, DATA, 0),
        (DFAULT_NONE, DATA, 0),
    ]
    assert results == expected_results
    assert sources[:17] == [("walk", expected_ppn + i, 0) for i in range(17)], sources
    assert sources[17] == ("s1c", expected_ppn, 0), sources[17]
    assert sources[18] in (
        ("dtlb_bypass", expected_ppn, 1 << refill_slot),
        ("dtlb_s1", expected_ppn, 1 << refill_slot),
    ), sources[18]


@cocotb.test(skip=BITS == 56)
async def excess_ppn_bits_do_not_wrap(dut: Any) -> None:
    """Reject the first excess PA bit and PPN[43] even when truncation would hit DDR."""
    for bit in sorted({BITS, 55}):
        extra = 1 << bit
        await _probe(dut, VA, DATA, FETCH_ACCESS, text_extra=extra)
        await _probe(dut, VA, DATA, LOAD_ACCESS, pointer_extra=extra)
        await _probe(dut, VA, DATA | extra, LOAD_ACCESS)
        await _probe(dut, VA, DATA | extra, STORE_ACCESS, write=True)


@cocotb.test()
async def first_reserved_pte_bit(dut: Any) -> None:
    """Bit 54 is above PPN[43] and must cause a load page fault."""
    await _probe(dut, VA, DATA, LOAD_PAGE, reserved=True)


@cocotb.test(skip=BITS != 32)
async def mixed_superpage_pma(dut: Any) -> None:
    """Check cached DDR service and unmapped-half faults on warm mixed superpage hits."""
    await _probe(dut, 0x0050_0000, DDR, S_ECALL, level=1, warm_va=BELOW)
    await _probe(dut, VA, DATA, S_ECALL, level=1, write=True)
    for write in (False, True):
        await _probe(
            dut,
            BELOW,
            DDR - 8,
            STORE_ACCESS if write else LOAD_ACCESS,
            write=write,
            level=1,
            warm_va=0x0050_0000,
            warm_pa=DDR,
            warm_expected=S_ECALL,
        )


@cocotb.test(skip=BITS != 32)
@cocotb.parametrize(write=[False, True])
async def mixed_superpage_controls(dut: Any, write: bool) -> None:
    """Unmapped bytes and NC/IO 4 KiB mappings of the same DDR byte must fault."""
    cause = STORE_ACCESS if write else LOAD_ACCESS
    for pbmt in (0, 1, 2):
        await _probe(dut, BELOW, DDR - 8, cause, level=1, pbmt=pbmt, write=write)
        if pbmt:
            await _probe(dut, VA, DATA, cause, pbmt=pbmt, write=write)


@cocotb.test(skip=BITS != 32)
@cocotb.parametrize(write=[False, True])
async def generic_device_and_disabled_alias(dut: Any, write: bool) -> None:
    """Device 1 stays MMIO while the default map's bit-30 alias is unmapped."""
    for pbmt in (0, 1, 2):
        await _probe(dut, VA, DEVICE, S_ECALL, level=1, pbmt=pbmt, write=write)
        await _probe(
            dut,
            VA,
            DATA | (1 << 30),
            STORE_ACCESS if write else LOAD_ACCESS,
            pbmt=pbmt,
            write=write,
        )


@cocotb.test(skip=BITS != 32)
@cocotb.parametrize(pbmt=[1, 2], write=[False, True], warm=[False, True])
async def mixed_superpage_no_alias(
    dut: Any, pbmt: int, write: bool, warm: bool
) -> None:
    """Refuse an NC or IO superpage overlapping DDR on cold and follow-up walks."""
    await _probe(
        dut,
        VA,
        DATA,
        STORE_ACCESS if write else LOAD_ACCESS,
        write=write,
        pbmt=pbmt,
        level=1,
        warm_va=BELOW if warm else None,
    )


@cocotb.test(skip=BITS != 32)
async def mixed_giga_superpage_and_perm_priority(dut: Any) -> None:
    """Check 1 GiB DDR-overlap refusal/warm-PMA service and permission fault priority."""
    await _probe(dut, 0x4010_0000, DDR, S_ECALL, level=2, warm_va=GIGA_BELOW)
    await _probe(
        dut,
        0x4050_4000,
        DDR + 0x40_4000,
        S_ECALL,
        level=2,
        warm_va=0x4020_4000,
        warm_pa=DDR + 0x10_4000,
        warm_expected=S_ECALL,
    )
    for pbmt in (1, 2):
        for warm_va in (None, GIGA_BELOW):
            await _probe(
                dut,
                GIGA_VA,
                DATA,
                LOAD_ACCESS,
                pbmt=pbmt,
                level=2,
                warm_va=warm_va,
            )
    # Page-permission faults must beat the walker's no-alias access refusal.
    await _probe(
        dut,
        VA,
        DATA,
        STORE_PAGE,
        write=True,
        pbmt=1,
        level=1,
        leaf_flags=V | R | A,
    )
