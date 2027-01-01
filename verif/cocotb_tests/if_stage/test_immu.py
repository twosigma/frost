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

"""Instruction MMU tests, driven through immu_test_harness's registered fetch PC.

The reference helpers compute Sv39 matching, the physical page, permissions,
PMA faults, and the two-word fetch window in Python without reading RTL
state. The directed tests check the visibility rule: a translated result is
visible only while its tag matches the live registered PC and privilege, and
turning translation off or an invalidate clears the tag. Every validity copy
must agree with that visibility rule.
"""

from dataclasses import dataclass
import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer
from cocotb.utils import get_sim_time
from config import pma_cached_limit


CLOCK_PERIOD_NS = 10
FETCH_PAGE_KEYS = int(os.environ.get("FROST_IMMU_KEYS", "2"))
XLEN_MASK = (1 << 64) - 1
VPN_MASK = (1 << 27) - 1
PPN_MASK = (1 << 44) - 1
DDR_CAPACITY_LOG2_BYTES = int(os.environ.get("FROST_DDR_CAPACITY_LOG2_BYTES", "30"))
# riscv_pkg::PbmtAliasBit, and PhysAddrBits, which holds the alias window.
ALIAS_BIT = 32 if DDR_CAPACITY_LOG2_BYTES == 31 else max(30, DDR_CAPACITY_LOG2_BYTES)
PHYS_BITS = max(32, DDR_CAPACITY_LOG2_BYTES + 1, ALIAS_BIT + 1)
PHYS_MASK = (1 << PHYS_BITS) - 1
PHYS_PPN_BITS = PHYS_BITS - 12
# The end of cached memory: the top of DDR, or an RVY build's tag table.
DDR_LIMIT = pma_cached_limit(DDR_CAPACITY_LOG2_BYTES)

DFAULT_NONE = 0
DFAULT_PAGE = 2
DFAULT_ACCESS = 3


@dataclass(frozen=True)
class Leaf:
    """One Sv39 leaf as the page-table walker returns it."""

    vpn: int
    ppn: int
    level: int = 0
    perm_x: int = 1
    perm_u: int = 0
    perm_r: int = 1
    perm_w: int = 0
    perm_d: int = 1
    perm_g: int = 0
    pbmt: int = 0  # Svpbmt field: fetch from an NC or IO page is an access fault


@dataclass(frozen=True)
class Window:
    """Expected IMMU outputs for one two-word fetch window."""

    pa0: int
    pa1: int
    fault0: int = 0
    fault0_page: int = 0
    fault1: int = 0
    fault1_page: int = 0
    line_after_ok: int = 1


def _canonical(va: int) -> bool:
    va &= XLEN_MASK
    sign = (va >> 38) & 1
    high = va >> 39
    return high == (0x1FFFFFF if sign else 0)


def _fetch_pma_ok(address: int) -> bool:
    # Fetch reaches the low BRAM's 128 KiB code region, not the rest of it.
    address &= XLEN_MASK
    return address < 0x0002_0000 or 0x8000_0000 <= address < DDR_LIMIT


def _next_page_va(va: int) -> int:
    page_number = ((va & XLEN_MASK) >> 12) + 1
    return ((page_number & ((1 << 52) - 1)) << 12) & XLEN_MASK


def _page_cross(va: int) -> bool:
    return ((va >> 2) & 0x3FF) == 0x3FF


def _next_word_pa(va: int) -> int:
    return ((va & ~3) + 4) & PHYS_MASK


def _bare_window(va: int) -> Window:
    va &= XLEN_MASK
    next_word = _next_word_pa(va)
    fault0 = int(not _fetch_pma_ok(va))
    word1_va = _next_page_va(va) if _page_cross(va) else va
    fault1 = int(not _fetch_pma_ok(word1_va)) if _page_cross(va) else fault0
    return Window(
        pa0=va & PHYS_MASK,
        pa1=next_word,
        fault0=fault0,
        fault1=fault1,
    )


def _leaf_matches(leaf: Leaf, vpn: int) -> bool:
    vpn &= VPN_MASK
    if leaf.level == 2:
        return (leaf.vpn >> 18) == (vpn >> 18)
    if leaf.level == 1:
        return (leaf.vpn >> 9) == (vpn >> 9)
    return leaf.vpn == vpn


def _materialized_ppn(leaf: Leaf, vpn: int) -> int:
    ppn20 = leaf.ppn & ((1 << PHYS_PPN_BITS) - 1)
    if leaf.level == 2:
        return (ppn20 & ~0x3_FFFF) | (vpn & 0x3_FFFF)
    if leaf.level == 1:
        return (ppn20 & ~0x1FF) | (vpn & 0x1FF)
    return ppn20


def _resolve_word(va: int, leaf: Leaf | None, priv_u: int) -> tuple[int, int, int]:
    """Return (PA, fault, is_page_fault) for one instruction word."""
    va &= XLEN_MASK
    vpn = (va >> 12) & VPN_MASK
    if not _canonical(va):
        return va & PHYS_MASK, 1, 1
    if leaf is None or not _leaf_matches(leaf, vpn):
        raise AssertionError(f"reference has no leaf for VPN 0x{vpn:x}")
    if not leaf.perm_x or leaf.perm_u != priv_u:
        return va & PHYS_MASK, 1, 1
    ppn20 = _materialized_ppn(leaf, vpn)
    physical_page = ppn20 << 12
    if leaf.ppn >> PHYS_PPN_BITS or leaf.pbmt or not _fetch_pma_ok(physical_page):
        return va & PHYS_MASK, 1, 0
    return physical_page | (va & 0xFFF), 0, 0


def _translated_window(
    va: int,
    leaf0: Leaf,
    *,
    priv_u: int = 0,
    leaf1: Leaf | None = None,
    fault1_kind: int | None = None,
) -> Window:
    """Resolve the two-word window independently from the RTL."""
    pa0, fault0, page0 = _resolve_word(va, leaf0, priv_u)
    if not _page_cross(va):
        pa1 = (pa0 & ~0xFFF) | (_next_word_pa(va) & 0xFFF)
        fault1, page1 = fault0, page0
    else:
        va1 = _next_page_va(va)
        if fault1_kind is not None:
            pa1 = va1 & PHYS_MASK
            fault1 = 1
            page1 = int(fault1_kind == DFAULT_PAGE)
        else:
            chosen_leaf = (
                leaf0 if _leaf_matches(leaf0, (va1 >> 12) & VPN_MASK) else leaf1
            )
            pa1, fault1, page1 = _resolve_word(va1, chosen_leaf, priv_u)
    line_after_ok = int(((pa0 >> 5) & 0x7F) != 0x7F or ((pa0 >> 2) & 0x7) == 0x7)
    return Window(pa0, pa1, fault0, page0, fault1, page1, line_after_ok)


def _drive_idle(dut: Any) -> None:
    dut.i_active.value = 0
    dut.i_priv_u.value = 0
    dut.i_tlb_invalidate.value = 0
    dut.i_keep_entries.value = 0
    dut.i_flush_use_va.value = 0
    dut.i_flush_vpn.value = 0
    dut.i_flush_use_asid.value = 0
    dut.i_flush_asid.value = 0
    dut.i_asid.value = 0
    dut.i_walk_resp_perm_g.value = 0
    dut.i_walk_resp_pbmt.value = 0
    dut.i_full_flush.value = 0
    dut.i_pc_update_en.value = 0
    dut.i_pc_d.value = 0
    dut.i_walk_req_ready.value = 0
    dut.i_walk_resp_valid.value = 0
    dut.i_walk_resp_fault_kind.value = DFAULT_NONE
    dut.i_walk_resp_vpn.value = 0
    dut.i_walk_resp_ppn.value = 0
    dut.i_walk_resp_level.value = 0
    dut.i_walk_resp_perm_r.value = 0
    dut.i_walk_resp_perm_w.value = 0
    dut.i_walk_resp_perm_x.value = 0
    dut.i_walk_resp_perm_u.value = 0
    dut.i_walk_resp_perm_d.value = 0


async def _settle() -> None:
    await Timer(1, unit="ns")


async def _cycle(dut: Any) -> None:
    await RisingEdge(dut.i_clk)
    await _settle()


async def _setup(dut: Any) -> None:
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _drive_idle(dut)
    dut.i_rst.value = 1
    await _cycle(dut)
    await _cycle(dut)
    dut.i_rst.value = 0
    await _settle()


async def _move_pc(dut: Any, pc: int) -> None:
    dut.i_pc_d.value = pc & XLEN_MASK
    dut.i_pc_update_en.value = 1
    await _cycle(dut)
    dut.i_pc_update_en.value = 0
    assert int(dut.o_pc.value) == (pc & XLEN_MASK)


def _assert_faults_zero(dut: Any) -> None:
    assert int(dut.o_fault0.value) == 0
    assert int(dut.o_fault0_page.value) == 0
    assert int(dut.o_fault1.value) == 0
    assert int(dut.o_fault1_page.value) == 0


def _assert_invisible(dut: Any) -> None:
    assert int(dut.o_pa_valid.value) == 0
    assert int(dut.o_pa_valid_copy.value) == 0
    _assert_faults_zero(dut)


def _assert_window(dut: Any, expected: Window) -> None:
    assert int(dut.o_pa_valid.value) == 1
    assert int(dut.o_pa_valid_copy.value) == (1 << len(dut.o_pa_valid_copy)) - 1
    assert int(dut.o_pa0.value) == expected.pa0
    assert int(dut.o_pa1.value) == expected.pa1
    assert int(dut.o_fault0.value) == expected.fault0
    assert int(dut.o_fault0_page.value) == expected.fault0_page
    assert int(dut.o_fault1.value) == expected.fault1
    assert int(dut.o_fault1_page.value) == expected.fault1_page
    assert int(dut.o_line_after_ok.value) == expected.line_after_ok


def _drive_response(
    dut: Any,
    *,
    vpn: int,
    fault_kind: int = DFAULT_NONE,
    ppn: int = 0,
    level: int = 0,
    perm_x: int = 1,
    perm_u: int = 0,
    perm_r: int = 1,
    perm_w: int = 0,
    perm_d: int = 1,
    perm_g: int = 0,
    pbmt: int = 0,
) -> None:
    dut.i_walk_resp_pbmt.value = pbmt
    dut.i_walk_resp_perm_g.value = perm_g
    dut.i_walk_resp_fault_kind.value = fault_kind
    dut.i_walk_resp_vpn.value = vpn & VPN_MASK
    dut.i_walk_resp_ppn.value = ppn & PPN_MASK
    dut.i_walk_resp_level.value = level
    dut.i_walk_resp_perm_r.value = perm_r
    dut.i_walk_resp_perm_w.value = perm_w
    dut.i_walk_resp_perm_x.value = perm_x
    dut.i_walk_resp_perm_u.value = perm_u
    dut.i_walk_resp_perm_d.value = perm_d
    dut.i_walk_resp_valid.value = 1


async def _pulse_response(dut: Any, **response: int) -> None:
    _drive_response(dut, **response)
    await _cycle(dut)
    dut.i_walk_resp_valid.value = 0
    await _settle()


async def _wait_for_request(dut: Any, vpn: int, *, max_cycles: int = 6) -> None:
    for _ in range(max_cycles + 1):
        await _settle()
        if int(dut.o_walk_req_valid.value):
            assert int(dut.o_walk_vpn.value) == (vpn & VPN_MASK)
            return
        await _cycle(dut)
    raise AssertionError(f"no walk request for VPN 0x{vpn:x}")


async def _accept_request(dut: Any, vpn: int) -> None:
    await _wait_for_request(dut, vpn)
    dut.i_walk_req_ready.value = 1
    await _cycle(dut)
    dut.i_walk_req_ready.value = 0


async def _return_leaf(dut: Any, leaf: Leaf) -> None:
    """Answer the outstanding walk with ``leaf``."""
    await _pulse_response(
        dut,
        vpn=leaf.vpn,
        ppn=leaf.ppn,
        level=leaf.level,
        perm_x=leaf.perm_x,
        perm_u=leaf.perm_u,
        perm_r=leaf.perm_r,
        perm_w=leaf.perm_w,
        perm_d=leaf.perm_d,
        perm_g=leaf.perm_g,
        pbmt=leaf.pbmt,
    )


@cocotb.test()
async def test_pbmt_pages_refuse_fetch(dut: Any) -> None:
    """Svpbmt: fetch from an NC or IO page is an instruction access fault.

    The walk response faults the window (not a page fault), and so does the
    ITLB hit after the install: the entry keeps the field. NC and IO leaves
    over DDR (the walker's alias PPN), over the low BRAM code region and a
    2 MiB IO superpage all refuse; a PMA leaf of the same frame fetches.
    """
    await _setup(dut)
    alias = (1 << ALIAS_BIT) >> 12
    cases = (
        (0x0000_6040, Leaf(vpn=0x6, ppn=0x80123 | alias, pbmt=1)),
        (0x0000_7080, Leaf(vpn=0x7, ppn=0x80124 | alias, pbmt=2)),
        (0x0000_8100, Leaf(vpn=0x8, ppn=0x00010, pbmt=1)),
        (0x0060_3000, Leaf(vpn=0x603, ppn=0x80200 | alias, level=1, pbmt=2)),
        (0x0000_9040, Leaf(vpn=0x9, ppn=0x80125)),
    )
    dut.i_active.value = 1
    for pc, leaf in cases:
        await _move_pc(dut, pc)
        await _cycle(dut)
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
        want = _translated_window(pc, leaf)
        _assert_window(dut, want)
        assert int(dut.o_fault0.value) == int(leaf.pbmt != 0), (hex(pc), leaf)
        assert int(dut.o_fault0_page.value) == 0
        # Elsewhere and back: the ITLB hit answers the same.
        await _move_pc(dut, 0x0000_0040)
        await _cycle(dut)
        await _move_pc(dut, pc + 8)
        await _cycle(dut)
        await _settle()
        assert int(dut.o_walk_req_valid.value) == 0, "the ITLB lost the entry"
        _assert_window(dut, _translated_window(pc + 8, leaf))


@cocotb.test()
async def test_no_alias_refusal_keeps_permissions_in_itlb(dut: Any) -> None:
    """A no-alias leaf checks execute and live privilege before its PMA fault."""
    await _setup(dut)
    dut.i_active.value = 1
    for pbmt in (1, 2):
        for execute, user in ((0, 0), (1, 0), (1, 1)):
            pc = 0x20040 + (pbmt * 4 + execute * 2 + user) * 0x1000
            leaf = Leaf(
                vpn=pc >> 12, ppn=0x80100, pbmt=pbmt, perm_x=execute, perm_u=user
            )
            dut.i_priv_u.value = 0
            await _move_pc(dut, pc)
            await _cycle(dut)
            await _accept_request(dut, leaf.vpn)
            await _pulse_response(
                dut,
                vpn=leaf.vpn,
                ppn=leaf.ppn,
                fault_kind=DFAULT_ACCESS,
                pbmt=pbmt,
                perm_x=execute,
                perm_u=user,
            )
            _assert_window(dut, _translated_window(pc, leaf))
            for priv_u in (1, 0):
                dut.i_priv_u.value = priv_u
                await _move_pc(dut, pc + 8)
                await _cycle(dut)
                await _settle()
                assert int(dut.o_walk_req_valid.value) == 0, "no-alias leaf lost"
                _assert_window(dut, _translated_window(pc + 8, leaf, priv_u=priv_u))


@cocotb.test()
async def test_bare_exact_selected_pc_window(dut: Any) -> None:
    """Bare mode passes the PC through with no bubble and exact faults at PMA edges."""
    await _setup(dut)

    cases = (
        0,
        0x0000_0002,
        0x0001_FFFC,
        0x0002_0000,
        0x0003_FFFC,
        0x7FFF_FFFC,
        0xBFFF_FFFC,
        DDR_LIMIT - 4,
        DDR_LIMIT,
        DDR_LIMIT + (1 << 32),
        0x1_0000_1002,
        0xFFFF_FFFF_FFFF_FFFF,
    )
    for pc in cases:
        await _move_pc(dut, pc)
        _assert_window(dut, _bare_window(pc))
        assert int(dut.o_walk_req_valid.value) == 0

        # Holding the PC for another cycle still gives the direct result.
        await _cycle(dut)
        _assert_window(dut, _bare_window(pc))


@cocotb.test()
async def test_sv39_configured_ddr_top_and_out_of_range_leaf(dut: Any) -> None:
    """A top-page translation works; the next physical page faults without alias."""
    await _setup(dut)
    pc = 0x0000_4040
    top_leaf = Leaf(vpn=pc >> 12, ppn=(DDR_LIMIT - 0x1000) >> 12)
    await _move_pc(dut, pc)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, top_leaf.vpn)
    await _return_leaf(dut, top_leaf)
    _assert_window(dut, _translated_window(pc, top_leaf))
    assert int(dut.o_pa0.value) == DDR_LIMIT - 0x1000 + 0x40

    outside_pc = 0x0000_5040
    outside_leaf = Leaf(vpn=outside_pc >> 12, ppn=DDR_LIMIT >> 12)
    await _move_pc(dut, outside_pc)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, outside_leaf.vpn)
    await _return_leaf(dut, outside_leaf)
    _assert_window(dut, _translated_window(outside_pc, outside_leaf))
    assert int(dut.o_fault0.value) == 1
    assert int(dut.o_fault0_page.value) == 0


@cocotb.test()
async def test_warm_translation_three_pages(dut: Any) -> None:
    """A three-page rotation needs one capture on each warm ITLB hit."""
    await _setup(dut)
    leaves = (
        Leaf(vpn=0x4, ppn=0x0C),
        Leaf(vpn=0x5, ppn=0x0D),
        Leaf(vpn=0x6, ppn=0x0E),
    )
    pc_a = 0x0000_4040
    pc_a_same_page = 0x0000_4FE2
    pc_b = 0x0000_5040
    pc_c = 0x0000_6040
    await _move_pc(dut, pc_a)
    dut.i_active.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaves[0].vpn)
    await _return_leaf(dut, leaves[0])
    _assert_window(dut, _translated_window(pc_a, leaves[0]))

    # Intra-page PC movement keeps the page translation valid without a bubble.
    await _move_pc(dut, pc_a_same_page)
    _assert_window(dut, _translated_window(pc_a_same_page, leaves[0]))
    assert int(dut.o_line_after_ok.value) == 0

    await _move_pc(dut, pc_b)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaves[1].vpn)
    await _return_leaf(dut, leaves[1])
    _assert_window(dut, _translated_window(pc_b, leaves[1]))

    # Reloading the same PC keeps the tag matching, so there is no bubble.
    await _move_pc(dut, pc_b)
    _assert_window(dut, _translated_window(pc_b, leaves[1]))

    # Walk C, then return to A, so every page the back-to-back moves below
    # visit is already in the ITLB.
    await _move_pc(dut, pc_c)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaves[2].vpn)
    await _return_leaf(dut, leaves[2])
    _assert_window(dut, _translated_window(pc_c, leaves[2]))
    await _move_pc(dut, pc_a)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pc_a, leaves[0]))

    # A -> B -> C on consecutive edges: B's result must never appear once the
    # registered PC holds C, and C resolves a cycle later without a walk.
    dut.i_pc_d.value = pc_b
    dut.i_pc_update_en.value = 1
    await _cycle(dut)
    _assert_invisible(dut)
    dut.i_pc_d.value = pc_c
    await _cycle(dut)
    dut.i_pc_update_en.value = 0
    assert int(dut.o_pc.value) == pc_c
    _assert_invisible(dut)
    assert int(dut.o_walk_req_valid.value) == 0
    await _cycle(dut)
    _assert_window(dut, _translated_window(pc_c, leaves[2]))


@cocotb.test()
async def test_crossing_then_intra_page_retarget(dut: Any) -> None:
    """A same-page retarget uses word 0's page even after word 1 faults."""
    await _setup(dut)
    for successor_ppn, successor_exec in ((0x80000, 1), (0x80000, 0), (0x20, 1)):
        dut.i_active.value = 0
        dut.i_tlb_invalidate.value = 1
        await _cycle(dut)
        dut.i_tlb_invalidate.value = 0
        pc = 0x0080_0FFC
        first = Leaf(vpn=pc >> 12, ppn=0x10)
        second = Leaf(vpn=first.vpn + 1, ppn=successor_ppn, perm_x=successor_exec)
        # An executable DDR successor makes the crossing a split pair, which the
        # second key never holds: the revisit recaptures it.
        split = bool(successor_exec) and successor_ppn >= 0x80000
        await _move_pc(dut, pc)
        dut.i_active.value = 1
        await _cycle(dut)
        await _accept_request(dut, first.vpn)
        await _return_leaf(dut, first)
        await _accept_request(dut, second.vpn)
        await _return_leaf(dut, second)
        _assert_window(dut, _translated_window(pc, first, leaf1=second))

        for offset in (0x40, 0x44, 0xFE2, 0xFFA, 0x20):
            same_page_pc = (pc & ~0xFFF) | offset
            await _move_pc(dut, same_page_pc)
            _assert_window(dut, _translated_window(same_page_pc, first))
            assert int(dut.o_walk_req_valid.value) == 0

        await _move_pc(dut, pc)
        _assert_window(dut, _translated_window(pc, first, leaf1=second))

        # Fetch the second page, then revisit the original crossing.
        second_pc = (second.vpn << 12) | 0x40
        await _move_pc(dut, second_pc)
        _assert_invisible(dut)
        await _cycle(dut)
        _assert_window(dut, _translated_window(second_pc, second))
        await _move_pc(dut, pc)
        if FETCH_PAGE_KEYS == 1 or split:
            _assert_invisible(dut)
            await _cycle(dut)
            _assert_invisible(dut)
            await _cycle(dut)
        _assert_window(dut, _translated_window(pc, first, leaf1=second))
        assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_warm_superpage_crossing_capture_latency(dut: Any) -> None:
    """A warm superpage successor resolves in the page-tag capture cycle."""
    await _setup(dut)
    for level, initial_pc in ((1, 0x0040_1FFC), (2, 0x4000_1FFC)):
        dut.i_active.value = 0
        dut.i_tlb_invalidate.value = 1
        await _cycle(dut)
        dut.i_tlb_invalidate.value = 0
        leaf = Leaf(vpn=initial_pc >> 12, ppn=0x80000, level=level)
        await _move_pc(dut, initial_pc)
        dut.i_active.value = 1
        await _cycle(dut)
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
        _assert_window(dut, _translated_window(initial_pc, leaf))

        for pc in (initial_pc + 0x2000, initial_pc + 0x4000, initial_pc):
            await _move_pc(dut, pc)
            _assert_invisible(dut)
            await _cycle(dut)
            _assert_window(dut, _translated_window(pc, leaf))
            assert int(dut.o_walk_req_valid.value) == 0
            same_page_pc = (pc & ~0xFFF) | 0x40
            await _move_pc(dut, same_page_pc)
            _assert_window(dut, _translated_window(same_page_pc, leaf))


@cocotb.test()
async def test_superpage_successor_pma_fault_and_retarget(dut: Any) -> None:
    """A superpage successor outside BRAM faults only the crossing word."""
    await _setup(dut)
    pc = 0x0041_FFFC
    leaf = Leaf(vpn=pc >> 12, ppn=0, level=1)
    expected = Window(pa0=0x1_FFFC, pa1=0x2_0000, fault1=1)
    await _move_pc(dut, pc)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf.vpn)
    await _return_leaf(dut, leaf)
    _assert_window(dut, expected)

    await _move_pc(dut, 0x0041_F040)
    _assert_window(dut, _translated_window(0x0041_F040, leaf))
    await _move_pc(dut, pc)
    _assert_window(dut, expected)

    # A different page changes the result tag before the warm crossing lookup.
    await _move_pc(dut, 0x0041_E040)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(0x0041_E040, leaf))
    await _move_pc(dut, pc)
    if FETCH_PAGE_KEYS == 1:
        _assert_invisible(dut)
        await _cycle(dut)
    _assert_window(dut, expected)
    assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_sixteen_instruction_pages_resident(dut: Any) -> None:
    """All sixteen installed 4 KiB pages remain resident through a revisit."""
    await _setup(dut)
    leaves = tuple(Leaf(vpn=0x100 + i, ppn=i + 1) for i in range(16))
    for leaf in leaves:
        pc = (leaf.vpn << 12) | 0x40
        await _move_pc(dut, pc)
        dut.i_active.value = 1
        await _cycle(dut)
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
        _assert_window(dut, _translated_window(pc, leaf))
    for leaf in leaves:
        pc = (leaf.vpn << 12) | 0x42
        await _move_pc(dut, pc)
        _assert_invisible(dut)
        await _cycle(dut)
        _assert_window(dut, _translated_window(pc, leaf))
        assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_mode_privilege_and_invalidate_mask_stale_state(dut: Any) -> None:
    """Privilege, mode, and invalidate changes never expose a stale result."""
    await _setup(dut)
    pc = 0x0000_8040
    leaf = Leaf(vpn=pc >> 12, ppn=0x18, perm_u=1)
    await _move_pc(dut, pc)
    dut.i_priv_u.value = 1
    dut.i_active.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaf.vpn)
    await _return_leaf(dut, leaf)
    _assert_window(dut, _translated_window(pc, leaf, priv_u=1))

    # Privilege is part of the tag.  The S-mode retag resolves as a page
    # fault because this leaf is user-only.
    dut.i_priv_u.value = 0
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    expected_s = _translated_window(pc, leaf, priv_u=0)
    _assert_window(dut, expected_s)
    assert expected_s.fault0_page == 1

    # Bare applies at once.  A clock edge in Bare clears the translated tag,
    # so re-entering Sv39 must retag before anything is visible.
    dut.i_active.value = 0
    await _settle()
    _assert_window(dut, _bare_window(pc))
    await _cycle(dut)
    dut.i_active.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, expected_s)

    # An invalidate hides the result in the same cycle.
    dut.i_tlb_invalidate.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    await _settle()
    _assert_invisible(dut)

    # With a walk outstanding, an invalidate in the same cycle as its clean
    # response wins: nothing becomes visible or installs, so the walk is
    # requested again.
    await _cycle(dut)
    await _accept_request(dut, leaf.vpn)
    dut.i_tlb_invalidate.value = 1
    _drive_response(dut, vpn=leaf.vpn, ppn=0x19, perm_u=0)
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    dut.i_walk_resp_valid.value = 0
    await _settle()
    _assert_invisible(dut)
    await _wait_for_request(dut, leaf.vpn)


@cocotb.test()
async def test_walk_backpressure_and_retarget_edge_races(dut: Any) -> None:
    """PC loads neither suppress a live request nor expose an old response."""
    await _setup(dut)
    pc_a = 0x0001_0040
    pc_b = 0x0001_2040
    pc_c = 0x0001_4040
    vpn_a = pc_a >> 12
    vpn_b = pc_b >> 12
    vpn_c = pc_c >> 12
    leaf_a = Leaf(vpn=vpn_a, ppn=0x19)
    leaf_b = Leaf(vpn=vpn_b, ppn=0x1A)
    leaf_c = Leaf(vpn=vpn_c, ppn=0x1B)

    # With request backpressure, retargeting before acceptance replaces A;
    # the first transaction the walker accepts must belong to B.
    await _move_pc(dut, pc_a)
    dut.i_active.value = 1
    await _cycle(dut)
    await _wait_for_request(dut, vpn_a)
    await _move_pc(dut, pc_b)
    _assert_invisible(dut)
    await _cycle(dut)
    await _wait_for_request(dut, vpn_b)
    await _accept_request(dut, vpn_b)

    # B's response and the B -> A PC load share an edge.  The IMMU may install
    # B, but the tag compare after the edge must hide every bit of B's result
    # while the registered PC is A.
    dut.i_pc_d.value = pc_a
    dut.i_pc_update_en.value = 1
    _drive_response(dut, vpn=vpn_b, ppn=leaf_b.ppn)
    await _cycle(dut)
    dut.i_pc_update_en.value = 0
    dut.i_walk_resp_valid.value = 0
    assert int(dut.o_pc.value) == pc_a
    _assert_invisible(dut)
    assert int(dut.o_walk_req_valid.value) == 0

    # The recheck cycle ends on the edge that captures A.  A's walk request
    # must stay asserted while the harness sets up an A -> C PC load for the
    # same edge, which accepts A's walk; that walk is stale once the PC is C.
    await _cycle(dut)
    await _wait_for_request(dut, vpn_a)
    dut.i_pc_d.value = pc_c
    dut.i_pc_update_en.value = 1
    dut.i_walk_req_ready.value = 1
    await _settle()
    assert int(dut.o_walk_req_valid.value) == 1
    assert int(dut.o_walk_vpn.value) == vpn_a
    await _cycle(dut)
    dut.i_pc_update_en.value = 0
    dut.i_walk_req_ready.value = 0
    assert int(dut.o_pc.value) == pc_c
    _assert_invisible(dut)
    assert int(dut.o_walk_req_valid.value) == 0

    # C's tag is captured while A's walk is outstanding, but C cannot request
    # a walk until A's late response arrives and the recheck cycle after it
    # ends.
    await _cycle(dut)
    assert int(dut.o_walk_req_valid.value) == 0

    await _return_leaf(dut, leaf_a)
    _assert_invisible(dut)
    assert int(dut.o_walk_req_valid.value) == 0
    await _wait_for_request(dut, vpn_c, max_cycles=3)
    await _accept_request(dut, vpn_c)
    await _return_leaf(dut, leaf_c)
    _assert_window(dut, _translated_window(pc_c, leaf_c))


@cocotb.test()
async def test_translation_faults_and_refusal_memo(dut: Any) -> None:
    """Check noncanonical, permission, and PMA faults, and the refused-walk memo."""
    await _setup(dut)

    # Non-canonical VAs resolve to an instruction page fault without walking.
    noncanon = 1 << 39
    await _move_pc(dut, noncanon)
    dut.i_active.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(
        dut,
        Window(
            pa0=noncanon & PHYS_MASK,
            pa1=_next_word_pa(noncanon),
            fault0=1,
            fault0_page=1,
            fault1=1,
            fault1_page=1,
            line_after_ok=1,
        ),
    )
    assert int(dut.o_walk_req_valid.value) == 0

    episodes = (
        (0x0001_2040, Leaf(vpn=0x12, ppn=0x20), 0),  # BRAM above the code region
        (0x0001_4040, Leaf(vpn=0x14, ppn=0x50, perm_x=0), 1),
        (0x0001_6040, Leaf(vpn=0x16, ppn=0x51, perm_u=1), 1),
        (0x0001_8040, Leaf(vpn=0x18, ppn=0x40000), 0),
        (0x0001_A040, Leaf(vpn=0x1A, ppn=1 << PHYS_PPN_BITS), 0),
    )
    for pc, leaf, page_kind in episodes:
        await _move_pc(dut, pc)
        _assert_invisible(dut)
        await _cycle(dut)
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
        expected = _translated_window(pc, leaf)
        _assert_window(dut, expected)
        assert expected.fault0 == 1
        assert expected.fault0_page == page_kind
        assert int(dut.o_walk_req_valid.value) == 0

    # A refused walk is memoized.  Revisiting its VPN resolves from the memo
    # without asking again before epoch expiry, a full flush, or an invalidate.
    refused_pc = 0x0001_C040
    other_pc = 0x0001_E040
    refused_vpn = refused_pc >> 12
    other_leaf = Leaf(vpn=other_pc >> 12, ppn=0x1C)
    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    await _accept_request(dut, refused_vpn)
    await _pulse_response(dut, vpn=refused_vpn, fault_kind=DFAULT_PAGE)
    expected_refusal = Window(
        pa0=refused_pc,
        pa1=_next_word_pa(refused_pc),
        fault0=1,
        fault0_page=1,
        fault1=1,
        fault1_page=1,
        line_after_ok=1,
    )
    _assert_window(dut, expected_refusal)

    await _move_pc(dut, other_pc)
    await _cycle(dut)
    await _accept_request(dut, other_leaf.vpn)
    await _return_leaf(dut, other_leaf)
    _assert_window(dut, _translated_window(other_pc, other_leaf))
    await _move_pc(dut, refused_pc)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, expected_refusal)
    assert int(dut.o_walk_req_valid.value) == 0

    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    _assert_invisible(dut)
    await _accept_request(dut, refused_vpn)
    await _pulse_response(dut, vpn=refused_vpn, fault_kind=DFAULT_ACCESS)
    expected_access_refusal = Window(
        pa0=refused_pc,
        pa1=_next_word_pa(refused_pc),
        fault0=1,
        fault1=1,
        line_after_ok=1,
    )
    _assert_window(dut, expected_access_refusal)

    # An access-fault refusal uses the same memo and still reports an access
    # fault, not a page fault, on a later revisit.
    other_noncanon = (1 << 39) | 0x2000
    await _move_pc(dut, other_noncanon)
    await _cycle(dut)
    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    _assert_window(dut, expected_access_refusal)
    assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_cross_page_resolution_and_exact_successor_vpn(dut: Any) -> None:
    """Check page crossings: separate 4 KiB leaves, a refused next page, superpages."""
    await _setup(dut)
    pc = 0x0020_1FFC
    vpn0 = pc >> 12
    vpn1 = vpn0 + 1
    leaf0 = Leaf(vpn=vpn0, ppn=0x10)
    leaf1 = Leaf(vpn=vpn1, ppn=0x80000)

    await _move_pc(dut, pc)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, vpn0)
    await _pulse_response(dut, vpn=vpn0, ppn=leaf0.ppn)
    _assert_invisible(dut)
    await _accept_request(dut, vpn1)
    await _pulse_response(dut, vpn=vpn1, ppn=leaf1.ppn)
    _assert_window(dut, _translated_window(pc, leaf0, leaf1=leaf1))

    # A refusal for the exact next page faults word 1 only.
    pc_refuse = 0x0020_3FFC
    vpn_refuse0 = pc_refuse >> 12
    vpn_refuse1 = vpn_refuse0 + 1
    leaf_refuse0 = Leaf(vpn=vpn_refuse0, ppn=0x11)
    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    await _move_pc(dut, pc_refuse)
    await _cycle(dut)
    await _accept_request(dut, vpn_refuse0)
    await _pulse_response(dut, vpn=vpn_refuse0, ppn=leaf_refuse0.ppn)
    await _accept_request(dut, vpn_refuse1)
    await _pulse_response(dut, vpn=vpn_refuse1, fault_kind=DFAULT_PAGE)
    _assert_window(
        dut,
        _translated_window(
            pc_refuse,
            leaf_refuse0,
            fault1_kind=DFAULT_PAGE,
        ),
    )

    # A 2 MiB interior page crossing derives word 1 from the same leaf and
    # therefore needs no second walk.
    pc_super = 0x0040_1FFC
    vpn_super = pc_super >> 12
    leaf_super = Leaf(vpn=vpn_super, ppn=0x80000, level=1)
    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    await _move_pc(dut, pc_super)
    await _cycle(dut)
    await _accept_request(dut, vpn_super)
    await _pulse_response(
        dut,
        vpn=vpn_super,
        ppn=leaf_super.ppn,
        level=leaf_super.level,
    )
    _assert_window(dut, _translated_window(pc_super, leaf_super))
    assert int(dut.o_walk_req_valid.value) == 0

    # At the end of that superpage the next VPN is outside the leaf, so it
    # needs its own walk.
    pc_super_end = 0x005F_FFFC
    vpn_super_end = pc_super_end >> 12
    next_leaf = Leaf(vpn=vpn_super_end + 1, ppn=0x12)
    await _move_pc(dut, pc_super_end)
    _assert_invisible(dut)
    await _cycle(dut)
    # The installed level-1 leaf covers word 0, so the only walk is for the
    # next VPN.
    await _wait_for_request(dut, vpn_super_end + 1)
    await _accept_request(dut, vpn_super_end + 1)
    await _pulse_response(dut, vpn=next_leaf.vpn, ppn=next_leaf.ppn)
    _assert_window(dut, _translated_window(pc_super_end, leaf_super, leaf1=next_leaf))

    # A 1 GiB interior crossing works like the 2 MiB one: the leaf's aligned PPN
    # supplies the high bits and the VA supplies both lower VPN fields, so no
    # second walk is needed.
    pc_giga = 0x4000_1FFC
    vpn_giga = pc_giga >> 12
    leaf_giga = Leaf(vpn=vpn_giga, ppn=0x80000, level=2)
    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    await _move_pc(dut, pc_giga)
    await _cycle(dut)
    await _accept_request(dut, vpn_giga)
    await _return_leaf(dut, leaf_giga)
    _assert_window(dut, _translated_window(pc_giga, leaf_giga))
    assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_directed_cross_page_sequential_and_straddle_fault(dut: Any) -> None:
    """1. Sequential fetch approaching and crossing a 4 KiB boundary where next page faults."""
    await _setup(dut)
    leaf0 = Leaf(vpn=0x10, ppn=0x80010)
    pc_line_end = 0x0001_0FF8
    pc_straddle = 0x0001_0FFC
    pc_next_page = 0x0001_1000

    # Step to last 8 bytes of page 0
    await _move_pc(dut, pc_line_end)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf0.vpn)
    await _return_leaf(dut, leaf0)
    _assert_window(dut, _translated_window(pc_line_end, leaf0))
    # At 0xFF8, [11:5] == 0x7F and [4:2] == 6 != 7, so after_ok is 0
    assert int(dut.o_line_after_ok.value) == 0

    # Step to 0xFFC (straddles 4 KiB boundary into VPN 0x11)
    await _move_pc(dut, pc_straddle)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, 0x11)
    await _pulse_response(dut, vpn=0x11, fault_kind=DFAULT_PAGE)
    # Word 0 succeeds, word 1 page faults
    _assert_window(dut, _translated_window(pc_straddle, leaf0, fault1_kind=DFAULT_PAGE))
    assert int(dut.o_fault0.value) == 0
    assert int(dut.o_fault1.value) == 1
    assert int(dut.o_fault1_page.value) == 1

    # Sequential step crosses to 0x11000 (next page). Tag must mismatch!
    await _move_pc(dut, pc_next_page)
    _assert_invisible(dut)
    await _cycle(dut)
    # VPN 0x11 was memoized as refused, so it resolves to page fault on word 0
    assert int(dut.o_fault0.value) == 1
    assert int(dut.o_fault0_page.value) == 1


@cocotb.test()
async def test_directed_page_ping_pong_jump_tag_aliasing(dut: Any) -> None:
    """2. Jump from one page to another and back to the first: tags must never alias."""
    await _setup(dut)
    leaf_a = Leaf(vpn=0x20, ppn=0x80020)
    leaf_b = Leaf(vpn=0x21, ppn=0x80030)

    pc_a1 = 0x0002_0010
    pc_a2 = 0x0002_0020
    pc_b1 = 0x0002_1040
    pc_b2 = 0x0002_1080
    pc_a3 = 0x0002_0060
    pc_a4 = 0x0002_0064

    # Page A: initial walk
    await _move_pc(dut, pc_a1)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf_a.vpn)
    await _return_leaf(dut, leaf_a)
    _assert_window(dut, _translated_window(pc_a1, leaf_a))

    # Page A intra-page step: instant hit
    await _move_pc(dut, pc_a2)
    _assert_window(dut, _translated_window(pc_a2, leaf_a))
    assert int(dut.o_pa0.value) == 0x8002_0020

    # Jump to Page B: tag must not alias Page A
    await _move_pc(dut, pc_b1)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaf_b.vpn)
    await _return_leaf(dut, leaf_b)
    _assert_window(dut, _translated_window(pc_b1, leaf_b))
    assert int(dut.o_pa0.value) == 0x8003_0040

    # Page B intra-page step: instant hit
    await _move_pc(dut, pc_b2)
    _assert_window(dut, _translated_window(pc_b2, leaf_b))
    assert int(dut.o_pa0.value) == 0x8003_0080

    # Jump back to Page A at new offset: must not alias Page B
    await _move_pc(dut, pc_a3)
    if FETCH_PAGE_KEYS == 1:
        _assert_invisible(dut)
        await _cycle(dut)
    _assert_window(dut, _translated_window(pc_a3, leaf_a))
    assert int(dut.o_pa0.value) == 0x8002_0060

    # Page A intra-page step: instant hit again
    await _move_pc(dut, pc_a4)
    _assert_window(dut, _translated_window(pc_a4, leaf_a))
    assert int(dut.o_pa0.value) == 0x8002_0064


@cocotb.test()
async def test_directed_privilege_change_same_vpn_mismatch(dut: Any) -> None:
    """3. Privilege change on identical VPN must invalidate intra-page match."""
    await _setup(dut)
    # Supervisor-only leaf
    leaf_s = Leaf(vpn=0x30, ppn=0x80040, perm_u=0)
    pc = 0x0003_0000

    # S-mode fetch
    await _move_pc(dut, pc)
    dut.i_priv_u.value = 0
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf_s.vpn)
    await _return_leaf(dut, leaf_s)
    _assert_window(dut, _translated_window(pc, leaf_s, priv_u=0))

    # Intra-page step still in S-mode: hit
    await _move_pc(dut, pc + 4)
    _assert_window(dut, _translated_window(pc + 4, leaf_s, priv_u=0))

    # Privilege changes to U-mode: intra-page tag must mismatch immediately
    dut.i_priv_u.value = 1
    await _settle()
    _assert_invisible(dut)

    # Next cycle retags from ITLB; leaf has perm_u=0, so U-mode faults
    await _cycle(dut)
    expected_fault = _translated_window(pc + 4, leaf_s, priv_u=1)
    _assert_window(dut, expected_fault)
    assert expected_fault.fault0_page == 1

    # Switch back to S-mode: invisible immediately, retags to valid
    dut.i_priv_u.value = 0
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pc + 4, leaf_s, priv_u=0))


@cocotb.test()
async def test_directed_sfence_and_satp_intra_page_invalidation(dut: Any) -> None:
    """4. SFENCE.VMA and satp writes between same-page fetches clear the tag."""
    await _setup(dut)
    leaf = Leaf(vpn=0x40, ppn=0x80050)
    pc0 = 0x0004_0100
    pc1 = 0x0004_0104
    pc2 = 0x0004_0108

    # Initial fetch
    await _move_pc(dut, pc0)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf.vpn)
    await _return_leaf(dut, leaf)
    _assert_window(dut, _translated_window(pc0, leaf))

    # Same page hit
    await _move_pc(dut, pc1)
    _assert_window(dut, _translated_window(pc1, leaf))

    # SFENCE.VMA (i_tlb_invalidate) between same-page fetches
    dut.i_tlb_invalidate.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0

    # Step to pc2 on the same page: must NOT bypass via intra-page match
    await _move_pc(dut, pc2)
    _assert_invisible(dut)
    await _cycle(dut)
    # TLB was cleared by sfence, so a walk is requested
    await _accept_request(dut, leaf.vpn)
    await _return_leaf(dut, leaf)
    _assert_window(dut, _translated_window(pc2, leaf))

    # satp write (disable MMU): immediate Bare mode
    dut.i_active.value = 0
    await _settle()
    _assert_window(dut, _bare_window(pc2))

    # Re-enable MMU: tag was cleared in Bare mode, must retag
    await _cycle(dut)
    dut.i_active.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pc2, leaf))


@cocotb.test()
async def test_directed_pte_change_followed_by_sfence(dut: Any) -> None:
    """5. A PTE change followed by sfence.vma updates the tagged translation."""
    await _setup(dut)
    leaf_old = Leaf(vpn=0x50, ppn=0x80060)
    leaf_new = Leaf(vpn=0x50, ppn=0x80070)
    pc = 0x0005_0200

    # Old mapping
    await _move_pc(dut, pc)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, leaf_old.vpn)
    await _return_leaf(dut, leaf_old)
    _assert_window(dut, _translated_window(pc, leaf_old))
    assert int(dut.o_pa0.value) == 0x8006_0200

    # Step within page
    await _move_pc(dut, pc + 4)
    _assert_window(dut, _translated_window(pc + 4, leaf_old))
    assert int(dut.o_pa0.value) == 0x8006_0204

    # PTE updated in memory, followed by SFENCE.VMA
    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0

    # Next fetch on same page must re-walk and receive new PPN
    await _move_pc(dut, pc + 8)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, leaf_new.vpn)
    await _return_leaf(dut, leaf_new)
    _assert_window(dut, _translated_window(pc + 8, leaf_new))
    assert int(dut.o_pa0.value) == 0x8007_0208


@cocotb.test()
async def test_directed_straddle_instruction_fault_xtval(dut: Any) -> None:
    """6. Instruction fault on second half of straddling instruction reports fault1."""
    await _setup(dut)
    leaf0 = Leaf(vpn=0x60, ppn=0x80080)
    pc_straddle_page = 0x0006_0FFC

    # Word 0 valid, word 1 page fault
    await _move_pc(dut, pc_straddle_page)
    dut.i_active.value = 1
    await _cycle(dut)
    await _accept_request(dut, 0x60)
    await _pulse_response(dut, vpn=0x60, ppn=leaf0.ppn)
    await _accept_request(dut, 0x61)
    await _pulse_response(dut, vpn=0x61, fault_kind=DFAULT_PAGE)

    expected_page = _translated_window(pc_straddle_page, leaf0, fault1_kind=DFAULT_PAGE)
    _assert_window(dut, expected_page)
    assert int(dut.o_fault0.value) == 0
    assert int(dut.o_fault0_page.value) == 0
    assert int(dut.o_fault1.value) == 1
    assert int(dut.o_fault1_page.value) == 1
    # Check that word 1 target address is the start of the faulting next page (xtval)
    assert int(dut.o_pa1.value) & ~0xFFF == _next_page_va(pc_straddle_page) & PHYS_MASK

    # Test word 1 access fault (PMA violation)
    dut.i_tlb_invalidate.value = 1
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    await _move_pc(dut, pc_straddle_page)
    await _cycle(dut)
    await _accept_request(dut, 0x60)
    await _pulse_response(dut, vpn=0x60, ppn=leaf0.ppn)
    await _accept_request(dut, 0x61)
    await _pulse_response(dut, vpn=0x61, fault_kind=DFAULT_ACCESS)

    expected_access = _translated_window(
        pc_straddle_page, leaf0, fault1_kind=DFAULT_ACCESS
    )
    _assert_window(dut, expected_access)
    assert int(dut.o_fault0.value) == 0
    assert int(dut.o_fault1.value) == 1
    assert int(dut.o_fault1_page.value) == 0


@cocotb.test()
async def test_full_flush_clears_refusal_memo(dut: Any) -> None:
    """Svvptc: a refused walk's memo does not outlive a trap, xRET or fence flush.

    Software may map a page (an invalid-to-valid PTE store) in a fault handler
    and return without sfence.vma. The refetch after the flush walks again
    and sees the new leaf instead of the memoized fault.
    """
    await _setup(dut)
    dut.i_active.value = 1
    refused_pc = 0x0007_0040
    refused_vpn = refused_pc >> 12
    handler_pc = 0x0007_2040
    handler_leaf = Leaf(vpn=handler_pc >> 12, ppn=0x1C)
    expected_refusal = Window(
        pa0=refused_pc,
        pa1=_next_word_pa(refused_pc),
        fault0=1,
        fault0_page=1,
        fault1=1,
        fault1_page=1,
        line_after_ok=1,
    )

    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    await _accept_request(dut, refused_vpn)
    await _pulse_response(dut, vpn=refused_vpn, fault_kind=DFAULT_PAGE)
    _assert_window(dut, expected_refusal)

    # The fault traps: the flush retargets fetch to the handler.
    dut.i_full_flush.value = 1
    await _move_pc(dut, handler_pc)
    dut.i_full_flush.value = 0
    await _cycle(dut)
    await _accept_request(dut, handler_leaf.vpn)
    await _return_leaf(dut, handler_leaf)
    _assert_window(dut, _translated_window(handler_pc, handler_leaf))

    # The handler maps the page and returns without sfence.vma.
    mapped = Leaf(vpn=refused_vpn, ppn=0x80090)
    dut.i_full_flush.value = 1
    await _move_pc(dut, refused_pc)
    dut.i_full_flush.value = 0
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, refused_vpn)
    await _return_leaf(dut, mapped)
    _assert_window(dut, _translated_window(refused_pc, mapped))

    # A walk accepted before a flush may have read the PTE before the stores
    # the flush ordered. Its fault reaches the live key but not the memo.
    late_pc = 0x0007_4040
    late_vpn = late_pc >> 12
    await _move_pc(dut, late_pc)
    await _cycle(dut)
    await _accept_request(dut, late_vpn)
    dut.i_full_flush.value = 1
    await _cycle(dut)
    dut.i_full_flush.value = 0
    await _pulse_response(dut, vpn=late_vpn, fault_kind=DFAULT_PAGE)
    await _move_pc(dut, handler_pc)
    await _cycle(dut)
    _assert_window(dut, _translated_window(handler_pc, handler_leaf))
    await _move_pc(dut, late_pc)
    _assert_invisible(dut)
    await _cycle(dut)
    late_leaf = Leaf(vpn=late_vpn, ppn=0x800A0)
    await _accept_request(dut, late_vpn)
    await _return_leaf(dut, late_leaf)
    _assert_window(dut, _translated_window(late_pc, late_leaf))


@cocotb.test()
async def test_wrong_path_refusal_expires_without_full_flush(dut: Any) -> None:
    """A speculative invalid PTE expires even if execution never takes a trap."""
    await _setup(dut)
    dut.i_active.value = 1
    refused_pc = 0x0008_0040
    live_pc = 0x0008_2040
    live_leaf = Leaf(vpn=live_pc >> 12, ppn=0x80020)
    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    await _accept_request(dut, refused_pc >> 12)
    await _pulse_response(dut, vpn=refused_pc >> 12, fault_kind=DFAULT_PAGE)
    assert int(dut.o_fault0.value) == 1

    # Branch recovery changes the fetch PC without a full pipeline flush.
    # Another hart can now publish an invalid-to-valid PTE store. Continue
    # unrelated execution for longer than both negative-cache lifetimes.
    await _move_pc(dut, live_pc)
    await _cycle(dut)
    await _accept_request(dut, live_leaf.vpn)
    await _return_leaf(dut, live_leaf)
    for _ in range(130):
        await _cycle(dut)
        _assert_window(dut, _translated_window(live_pc, live_leaf))
        assert int(dut.o_walk_req_valid.value) == 0

    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    mapped = Leaf(vpn=refused_pc >> 12, ppn=0x80030)
    await _accept_request(dut, mapped.vpn)
    await _return_leaf(dut, mapped)
    _assert_window(dut, _translated_window(refused_pc, mapped))


@cocotb.test()
async def test_held_refusal_expires_without_pc_change(dut: Any) -> None:
    """A refused registered result cannot keep an invalid PTE indefinitely."""
    await _setup(dut)
    dut.i_active.value = 1
    pc = 0x0009_0040
    await _move_pc(dut, pc)
    await _cycle(dut)
    await _accept_request(dut, pc >> 12)
    await _pulse_response(dut, vpn=pc >> 12, fault_kind=DFAULT_PAGE)
    assert int(dut.o_fault0.value) == 1
    await _wait_for_request(dut, pc >> 12, max_cycles=130)
    _assert_invisible(dut)
    mapped = Leaf(vpn=pc >> 12, ppn=0x80040)
    await _accept_request(dut, mapped.vpn)
    await _return_leaf(dut, mapped)
    _assert_window(dut, _translated_window(pc, mapped))


@cocotb.test()
async def test_full_flush_drops_coincident_refusal(dut: Any) -> None:
    """A fault arriving on a flush edge cannot become a retained fetch result."""
    await _setup(dut)
    dut.i_active.value = 1
    for pc in (0x000A_0040, 0x000B_0FFC):
        dut.i_tlb_invalidate.value = 1
        await _cycle(dut)
        dut.i_tlb_invalidate.value = 0
        await _move_pc(dut, pc)
        await _cycle(dut)
        first = Leaf(vpn=pc >> 12, ppn=0x80050)
        await _accept_request(dut, first.vpn)
        if _page_cross(pc):
            await _return_leaf(dut, first)
            fault_vpn = first.vpn + 1
            await _accept_request(dut, fault_vpn)
        else:
            fault_vpn = first.vpn
        dut.i_full_flush.value = 1
        await _pulse_response(dut, vpn=fault_vpn, fault_kind=DFAULT_PAGE)
        _assert_invisible(dut)
        dut.i_full_flush.value = 0
        await _cycle(dut)
        await _accept_request(dut, fault_vpn)
        mapped = Leaf(vpn=fault_vpn, ppn=0x80060)
        await _return_leaf(dut, mapped)
        if _page_cross(pc):
            _assert_window(dut, _translated_window(pc, first, leaf1=mapped))
        else:
            _assert_window(dut, _translated_window(pc, mapped))


@cocotb.test()
async def test_expiring_refusal_retries_a_coincident_clean_retarget(dut: Any) -> None:
    """Expiry takes priority over a new capture and retries it within one clock."""
    await _setup(dut)
    epoch_origin_ns = int(get_sim_time(unit="ns")) - 1
    dut.i_active.value = 1
    clean_pc = 0x000D_0040
    clean = Leaf(vpn=clean_pc >> 12, ppn=0x80070)
    await _move_pc(dut, clean_pc)
    await _cycle(dut)
    await _accept_request(dut, clean.vpn)
    await _return_leaf(dut, clean)
    # Displace the clean key so the return below always tests capture.
    await _move_pc(dut, 1 << 39)
    await _cycle(dut)
    refused_pc = 0x000C_0040
    await _move_pc(dut, refused_pc)
    await _cycle(dut)
    await _accept_request(dut, refused_pc >> 12)
    await _pulse_response(dut, vpn=refused_pc >> 12, fault_kind=DFAULT_PAGE)
    assert int(dut.o_fault0.value) == 1

    # Use only the external reset/clock schedule to align the new capture
    # with the documented 64-clock epoch boundary. PC capture precedes IMMU
    # result capture by one clock.
    while (
        (int(get_sim_time(unit="ns")) - epoch_origin_ns) // CLOCK_PERIOD_NS
    ) % 64 != 62:
        await _cycle(dut)
    await _move_pc(dut, clean_pc)
    await _cycle(dut)
    _assert_invisible(dut)
    assert int(dut.o_walk_req_valid.value) == 0
    await _cycle(dut)
    _assert_window(dut, _translated_window(clean_pc, clean))
    assert int(dut.o_walk_req_valid.value) == 0


async def _slow_crossing_refusals(dut: Any, fault_kind: int) -> None:
    """Refuse both pages with walks longer than the negative-cache lifetime."""
    await _setup(dut)
    dut.i_active.value = 1
    pc = 0x000E_3FFC
    await _move_pc(dut, pc)
    await _cycle(dut)
    for _ in range(4):
        for _ in range(8):
            if int(dut.o_walk_req_valid.value):
                break
            await _cycle(dut)
        else:
            raise AssertionError("unresolved crossing fetch stopped requesting walks")
        vpn = int(dut.o_walk_vpn.value)
        dut.i_walk_req_ready.value = 1
        await _cycle(dut)
        dut.i_walk_req_ready.value = 0
        for _ in range(80):
            await _cycle(dut)
        await _pulse_response(dut, vpn=vpn, fault_kind=fault_kind)
        if int(dut.o_pa_valid.value):
            assert int(dut.o_fault0.value) == 1
            assert int(dut.o_fault0_page.value) == int(fault_kind == DFAULT_PAGE)
            assert int(dut.o_fault1.value) == 1
            assert int(dut.o_fault1_page.value) == int(fault_kind == DFAULT_PAGE)
            assert int(dut.o_pa0.value) == pc & PHYS_MASK
            assert int(dut.o_pa1.value) == _next_page_va(pc) & PHYS_MASK
            assert int(dut.o_walk_req_valid.value) == 0
            return
    raise AssertionError(
        "refusals expired alternately without exposing the first-word fault"
    )


@cocotb.test()
async def test_crossing_page_fault_completes_after_slow_walk(dut: Any) -> None:
    """Two invalid pages cannot livelock as their fault memos expire."""
    await _slow_crossing_refusals(dut, DFAULT_PAGE)


@cocotb.test()
async def test_crossing_access_fault_completes_after_slow_walk(dut: Any) -> None:
    """Two slow PTE bus failures must still expose the first-word access fault."""
    await _slow_crossing_refusals(dut, DFAULT_ACCESS)


async def _crossing_refusal_on_expiry(dut: Any, fault_kind: int) -> None:
    """Check a warm neighbor cannot discard the first page's response."""
    await _setup(dut)
    epoch_origin_ns = int(get_sim_time(unit="ns")) - 1
    dut.i_active.value = 1
    pc = 0x000F_3FFC
    neighbor_pc = _next_page_va(pc)
    neighbor = Leaf(vpn=neighbor_pc >> 12, ppn=0x80080, perm_x=0)
    await _move_pc(dut, neighbor_pc)
    await _cycle(dut)
    await _accept_request(dut, neighbor.vpn)
    await _return_leaf(dut, neighbor)
    _assert_window(dut, _translated_window(neighbor_pc, neighbor))

    await _move_pc(dut, pc)
    await _cycle(dut)
    await _accept_request(dut, pc >> 12)
    for _ in range(80):
        await _cycle(dut)
    # Align solely from the external reset and clock schedule. The first
    # word is missing while the warm neighbor supplies a partial fault.
    while (
        (int(get_sim_time(unit="ns")) - epoch_origin_ns) // CLOCK_PERIOD_NS
    ) % 64 != 63:
        await _cycle(dut)
    await _pulse_response(dut, vpn=pc >> 12, fault_kind=fault_kind)
    _assert_window(
        dut,
        Window(
            pa0=pc & PHYS_MASK,
            pa1=neighbor_pc & PHYS_MASK,
            fault0=1,
            fault0_page=int(fault_kind == DFAULT_PAGE),
            fault1=1,
            fault1_page=1,
        ),
    )
    assert int(dut.o_walk_req_valid.value) == 0


@cocotb.test()
async def test_crossing_page_fault_completes_on_expiry_edge(dut: Any) -> None:
    """A first-page refusal survives expiry when the neighbor faults in the TLB."""
    await _crossing_refusal_on_expiry(dut, DFAULT_PAGE)


@cocotb.test()
async def test_crossing_access_fault_completes_on_expiry_edge(dut: Any) -> None:
    """An access-fault response survives expiry beside a warm permission fault."""
    await _crossing_refusal_on_expiry(dut, DFAULT_ACCESS)


async def _asid_switch(dut: Any, asid: int, *, flush_asid: int | None = None) -> None:
    """Change satp.ASID the way the CSR file does: the value plus a changed pulse.

    With flush_asid the pulse also flushes that ASID's non-global entries.
    """
    dut.i_asid.value = asid
    dut.i_tlb_invalidate.value = 1
    dut.i_keep_entries.value = int(flush_asid is None)
    if flush_asid is not None:
        dut.i_flush_use_asid.value = 1
        dut.i_flush_asid.value = flush_asid
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    dut.i_keep_entries.value = 0
    dut.i_flush_use_asid.value = 0
    dut.i_flush_asid.value = 0
    await _settle()


async def _fetch_page(dut: Any, pc: int, leaf: Leaf) -> bool:
    """Fetch pc; return True when the ITLB held the page (no walk requested)."""
    await _move_pc(dut, pc)
    await _cycle(dut)
    if int(dut.o_walk_req_valid.value):
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
        _assert_window(dut, _translated_window(pc, leaf))
        return False
    _assert_window(dut, _translated_window(pc, leaf))
    return True


@cocotb.test()
async def test_asid_switch_keeps_address_spaces_apart(dut: Any) -> None:
    """Two ASIDs map one VA to two pages; each keeps its entry across a switch."""
    await _setup(dut)
    dut.i_active.value = 1
    leaf_one = Leaf(vpn=0x40, ppn=0x80050)
    leaf_two = Leaf(vpn=0x40, ppn=0x80060)
    leaf_glob = Leaf(vpn=0x41, ppn=0x80070, perm_g=1)
    pc, pc_glob = 0x0004_0100, 0x0004_1100
    await _asid_switch(dut, 1)
    assert not await _fetch_page(dut, pc, leaf_one)
    assert not await _fetch_page(dut, pc_glob, leaf_glob)
    await _asid_switch(dut, 2)
    # The same VA under the other ASID walks; the global page does not.
    assert not await _fetch_page(dut, pc + 4, leaf_two)
    assert await _fetch_page(dut, pc_glob + 4, leaf_glob)
    await _asid_switch(dut, 1)
    assert await _fetch_page(dut, pc + 8, leaf_one)
    await _asid_switch(dut, 2)
    assert await _fetch_page(dut, pc + 12, leaf_two)
    if FETCH_PAGE_KEYS == 2:
        # Exercise the implicit invalidation alone. A change masks the old
        # window immediately. After that edge the first capture must hit
        # the translation for the new ASID, without walking or waiting.
        for asid, leaf in ((1, leaf_one), (2, leaf_two)):
            dut.i_asid.value = asid
            await _settle()
            _assert_invisible(dut)
            await _cycle(dut)
            _assert_invisible(dut)
            await _cycle(dut)
            assert not int(dut.o_walk_req_valid.value)
            _assert_window(dut, _translated_window(pc + 12, leaf))
    # Flush ASID 2: its entry goes, ASID 1's and the global page stay.
    await _asid_switch(dut, 2, flush_asid=2)
    assert not await _fetch_page(dut, pc + 16, leaf_two)
    assert await _fetch_page(dut, pc_glob + 8, leaf_glob)
    await _asid_switch(dut, 1)
    assert await _fetch_page(dut, pc + 20, leaf_one)


@cocotb.test()
async def test_materialized_range_selective_fences(dut: Any) -> None:
    """Fetch entries for adjacent pages obey each page and ASID filter."""
    await _setup(dut)
    dut.i_active.value = 1
    entries = [(1, Leaf(vpn=0x400 + i, ppn=0x80000 + i)) for i in range(8)]
    entries += [(2, Leaf(vpn=0x400 + i, ppn=0x81000 + i)) for i in range(4)]
    entries += [(1, Leaf(vpn=0x408, ppn=0x82008, perm_g=1))]
    entries += [(1, Leaf(vpn=0x500 + i, ppn=0x83000 + i)) for i in range(3)]
    for vpn, asid in ((0x402, None), (0x402, 1), (0x408, 1), (0x500, None)):
        dut.i_tlb_invalidate.value = 1
        await _cycle(dut)
        dut.i_tlb_invalidate.value = 0
        for owner, leaf in entries:
            await _asid_switch(dut, owner)
            assert not await _fetch_page(dut, (leaf.vpn << 12) | 0x100, leaf)
        dut.i_tlb_invalidate.value = 1
        dut.i_flush_use_va.value = 1
        dut.i_flush_vpn.value = vpn
        dut.i_flush_use_asid.value = int(asid is not None)
        dut.i_flush_asid.value = asid or 0
        await _cycle(dut)
        dut.i_tlb_invalidate.value = 0
        dut.i_flush_use_va.value = 0
        dut.i_flush_use_asid.value = 0

        def survives(item: tuple[int, Leaf]) -> bool:
            owner, leaf = item
            return leaf.vpn != vpn or (
                asid is not None and (owner != asid or bool(leaf.perm_g))
            )

        hits = 0
        for owner, leaf in sorted(entries, key=survives, reverse=True):
            await _asid_switch(dut, owner)
            hit = await _fetch_page(dut, (leaf.vpn << 12) | 0x100, leaf)
            assert hit == survives((owner, leaf)), (vpn, asid, owner, leaf, hit)
            hits += hit
        dut._log.info(
            "ITLB survivors vpn=%#x asid=%s: %d/%d", vpn, asid, hits, len(entries)
        )


@cocotb.test()
async def test_alternating_crossing_windows(dut: Any) -> None:
    """Alternate a halfword-aligned crossing with its noncontiguous successor."""
    await _setup(dut)
    first = Leaf(vpn=0x80, ppn=0x80051)
    second = Leaf(vpn=0x81, ppn=0x80037)
    crossing = (first.vpn << 12) | 0xFFE
    target = (second.vpn << 12) | 0x42
    await _move_pc(dut, crossing)
    dut.i_active.value = 1
    await _cycle(dut)
    for leaf in (first, second):
        await _accept_request(dut, leaf.vpn)
        await _return_leaf(dut, leaf)
    pair = _translated_window(crossing, first, leaf1=second)
    _assert_window(dut, pair)
    assert await _fetch_page(dut, target, second)

    start = int(get_sim_time(unit="ns"))
    for _ in range(8):
        for pc, expected, delay in (
            (crossing, pair, 2),
            (target, _translated_window(target, second), 1),
        ):
            await _move_pc(dut, pc)
            if FETCH_PAGE_KEYS == 1:
                for _ in range(delay):
                    _assert_invisible(dut)
                    assert not int(dut.o_walk_req_valid.value)
                    await _cycle(dut)
            _assert_window(dut, expected)
            assert not int(dut.o_walk_req_valid.value)
    clocks = (int(get_sim_time(unit="ns")) - start) // CLOCK_PERIOD_NS
    dut._log.info("16 alternating windows in %d clocks", clocks)
    assert clocks == (40 if FETCH_PAGE_KEYS == 1 else 16)

    # Same two pages, different starting parcel. Even a warm pair must
    # recapture the exact window. It can then serve an intra-page offset.
    await _move_pc(dut, crossing - 2)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(crossing - 2, first, leaf1=second))
    await _move_pc(dut, crossing - 4)
    _assert_window(dut, _translated_window(crossing - 4, first))


@cocotb.test()
async def test_fetch_bank_collision(dut: Any) -> None:
    """A partial VPN match cannot replay another page's address or fault."""
    await _setup(dut)
    dut.i_active.value = 1
    a = Leaf(vpn=0x80, ppn=0x80012)
    b = Leaf(vpn=0x81, ppn=0x80025)
    denied = Leaf(vpn=0x88, ppn=0x80031, perm_x=0)
    pa, pb, pc = ((leaf.vpn << 12) | 0x42 for leaf in (a, b, denied))
    for addr, leaf in ((pa, a), (pb, b)):
        assert not await _fetch_page(dut, addr, leaf)
    assert await _fetch_page(dut, pa, a)

    # Replace the most recently used page with an alias of its bank.
    await _move_pc(dut, pc)
    _assert_invisible(dut)
    await _cycle(dut)
    await _accept_request(dut, denied.vpn)
    await _return_leaf(dut, denied)
    _assert_window(dut, _translated_window(pc, denied))
    # The faulting primary presents its VA, outside DDR. The second key is
    # eligible only in the primary's tier, so B (in DDR) recaptures.
    await _move_pc(dut, pb)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pb, b))

    # Both aliases remain in the ITLB. Neither may reuse the other's key.
    for addr, leaf in ((pa, a), (pc, denied), (pa, a)):
        await _move_pc(dut, addr)
        _assert_invisible(dut)
        await _cycle(dut)
        assert not int(dut.o_walk_req_valid.value)
        _assert_window(dut, _translated_window(addr, leaf))


@cocotb.test()
async def test_two_key_replacement_and_invalidation(dut: Any) -> None:
    """Check recency, privilege changes and both full and filtered invalidations."""
    await _setup(dut)
    dut.i_active.value = 1
    await _asid_switch(dut, 7)
    a, b, c = (Leaf(vpn=vpn, ppn=0x80000 + vpn) for vpn in (0x40, 0x42, 0x44))
    pa, pb, pc = (leaf.vpn << 12 for leaf in (a, b, c))
    assert not await _fetch_page(dut, pa, a)
    assert not await _fetch_page(dut, pb, b)
    assert await _fetch_page(dut, pa, a)
    assert not await _fetch_page(dut, pc, c)
    await _move_pc(dut, pa)
    if FETCH_PAGE_KEYS == 1:
        _assert_invisible(dut)
        await _cycle(dut)
    _assert_window(dut, _translated_window(pa, a))
    await _move_pc(dut, pb)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pb, b))

    # A privilege transition must also discard the other key. Re-enter S
    # at A and require a fresh ITLB verdict on both pages.
    dut.i_priv_u.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pb, b, priv_u=1))
    await _move_pc(dut, pa)
    dut.i_priv_u.value = 0
    await _settle()
    for addr, leaf in ((pa, a), (pb, b)):
        if addr == pb:
            await _move_pc(dut, addr)
        _assert_invisible(dut)
        await _cycle(dut)
        _assert_window(dut, _translated_window(addr, leaf))

    # SFENCE.VMA and SINVAL.VMA share the same VA and ASID filter.
    # Invalidate saved A, retain B only in the ITLB, and remap A.
    dut.i_flush_use_va.value = 1
    dut.i_flush_vpn.value = a.vpn
    await _asid_switch(dut, 7, flush_asid=7)
    dut.i_flush_use_va.value = 0
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pb, b))
    replacement = Leaf(vpn=a.vpn, ppn=0x80095)
    assert not await _fetch_page(dut, pa, replacement)

    dut.i_full_flush.value = 1
    await _cycle(dut)
    dut.i_full_flush.value = 0
    _assert_invisible(dut)
    await _move_pc(dut, pb)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(pb, b))
    dut.i_tlb_invalidate.value = 1
    await _settle()
    _assert_invisible(dut)
    await _cycle(dut)
    dut.i_tlb_invalidate.value = 0
    assert not await _fetch_page(dut, pa, a)
    assert not await _fetch_page(dut, pb, b)


@cocotb.test()
async def test_saved_fault_expiry_and_retarget(dut: Any) -> None:
    """Replay a leaf fault, expire it in the other slot and keep the clean key."""
    await _setup(dut)
    dut.i_active.value = 1
    denied = Leaf(vpn=0x120, ppn=0x80080, perm_x=0)
    clean = Leaf(vpn=0x121, ppn=0x80081)
    a = (denied.vpn << 12) | 0x42
    b = (clean.vpn << 12) | 0x60
    assert not await _fetch_page(dut, a, denied)
    assert not await _fetch_page(dut, b, clean)
    # The denial presents its VA, outside DDR, while the clean page is in
    # DDR. The second key is eligible only in the primary's tier, so each
    # change between them recaptures from the ITLB and the fault replay.
    await _move_pc(dut, a)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(a, denied))
    await _move_pc(dut, b)
    _assert_invisible(dut)
    await _cycle(dut)
    for _ in range(65):
        _assert_window(dut, _translated_window(b, clean))
        await _cycle(dut)
    await _move_pc(dut, a)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(dut, _translated_window(a, denied))
    assert not int(dut.o_walk_req_valid.value)

    # A new ASID must see neither the saved clean window nor the denial.
    await _asid_switch(dut, 3)
    _assert_invisible(dut)
    assert not await _fetch_page(dut, b, Leaf(vpn=clean.vpn, ppn=0x80091))
    assert not await _fetch_page(dut, a, Leaf(vpn=denied.vpn, ppn=0x80090))


@cocotb.test()
async def test_distinct_split_windows_require_reload(dut: Any) -> None:
    """Changing between two split pairs must break continuous PA validity."""
    await _setup(dut)
    for vpn, ppn in ((0x130, 0x10), (0x133, 0x12)):
        await _move_pc(dut, (vpn << 12) | 0xFFC)
        dut.i_active.value = 1
        await _cycle(dut)
        first = Leaf(vpn=vpn, ppn=ppn)
        second = Leaf(vpn=vpn + 1, ppn=0x80000 + vpn)
        for leaf in (first, second):
            await _accept_request(dut, leaf.vpn)
            await _return_leaf(dut, leaf)
        _assert_window(
            dut, _translated_window((vpn << 12) | 0xFFC, first, leaf1=second)
        )
    await _move_pc(dut, 0x130FFC)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_invisible(dut)
    await _cycle(dut)
    _assert_window(
        dut,
        _translated_window(
            0x130FFC, Leaf(vpn=0x130, ppn=0x10), leaf1=Leaf(vpn=0x131, ppn=0x80130)
        ),
    )
    assert not int(dut.o_walk_req_valid.value)
