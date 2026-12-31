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

"""Head translation, precommit shield, and precise partial-fault descriptors."""

import os
import re
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from cocotb_tests.rvy_pointers import rvy_pointer_operand
from cocotb_tests.vector.memory_ports import edge, put
from cocotb_tests.vector.vector_options import vector_option
from config import RVY_HYBRID, VAL_W, pma_cached_limit
from utils.packed_structs import pack_struct, unpack_struct

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
for _p in (_REPO_ROOT, _VERIF_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fpga.common.zvvm import Profile as ZvvmProfile  # noqa: E402
from models.zvvm_ref import (  # noqa: E402
    TileWalk,
    frost_lambda,
    tile_illegal,
    tile_linear_span_eligible,
    tile_word,
)


def _ddr_capacity_bits() -> int:
    """Use the actual compile definition, including a command-line override."""
    definitions = re.findall(
        r"(?:--?D|\+)FROST_DDR_CAPACITY_LOG2_BYTES=(\d+)",
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
    )
    return int(
        definitions[-1]
        if definitions
        else os.getenv("FROST_DDR_CAPACITY_LOG2_BYTES", "30")
    )


DDR_BITS = _ddr_capacity_bits()
# The tag table occupies the DDR space above the cached limit in an RVY build.
DDR_LIMIT = pma_cached_limit(DDR_BITS)
LAST_DDR_PPN = (DDR_LIMIT >> 12) - 1
# PBMT aliases are above cached DDR. At 2 GiB bit 31 is part of the address.
ALIAS = 0x8001_0000 | (1 << (32 if DDR_BITS == 31 else DDR_BITS))
ALIAS_PPN = ALIAS >> 12

HYBRID_INPUTS = (
    dict(rvy_int_mode=0, rvy_ddc_acc=0, rvy_ddc_settling=0) if RVY_HYBRID else {}
)


FU_COMPLETE_FIELDS = [
    ("valid", 1),
    ("tag", 5),
    ("value", VAL_W),
    ("exception", 1),
    ("exc_cause", 5),
    ("fp_flags", 5),
]


SPLIT_VPN = 0x400
SPLIT_FRAMES = (0x83000, 0x83010)


def split_leaf(vpn: int, fault: bool = False) -> int:
    """Return one of two noncontiguous physical frames for the split load."""
    assert vpn in (SPLIT_VPN, SPLIT_VPN + 1)
    return pack_struct(
        PTW_RESP_FIELDS,
        {
            "vpn": vpn,
            "ppn": SPLIT_FRAMES[vpn - SPLIT_VPN],
            "perm_r": 1,
            "perm_w": 1,
            "perm_d": 1,
            "fault_kind": 2 if fault else 0,
        },
    )


def check_split_descriptor(head: Any, size: int) -> None:
    """Check both frame and conflict ranges for a word span starting at 4088."""
    assert int(head.o_desc_page_offset.value) == 4088
    assert int(head.o_desc_eew_log2.value) == 2
    assert int(head.o_desc_first_elem.value) == 0
    assert int(head.o_desc_last_elem.value) == size // 4 - 1
    assert int(head.o_desc_free_vmt_on_done.value)
    for page, ppn in enumerate(SPLIT_FRAMES):
        assert int(getattr(head, f"o_desc_ppn{page}").value) == ppn
        seg = getattr(head, f"o_desc_seg{page}")
        lo, hi = (127, 127) if page == 0 else (0, (size - 9) // 32)
        assert int(seg.value) == (1 << (len(seg) - 1)) | (ppn << 14) | (lo << 7) | hi


class ReversedPageLoad:
    """Check the head MMU through its attached VMU in the vec_unit bench.

    Only one page walk can be outstanding. Hold the cached data replies
    until both pages have issued and answer in reverse request order.
    """

    def __init__(self, size: int) -> None:
        """Start a translated load of the given number of bytes."""
        self.size = size
        self.walks = 0
        self.leaf: int | None = None
        self.launched = False
        self.replies: list[int] = []

    def observe(self, dut: Any) -> None:
        """Watch accepted walks and the handoff to the retired queue."""
        if dut.o_walk_req_valid.value and dut.i_walk_req_ready.value:
            vpn = int(dut.o_walk_vpn.value)
            assert self.leaf is None and vpn == SPLIT_VPN + self.walks
            self.leaf = split_leaf(vpn)
            self.walks += 1
        head = dut.u_head_mmu
        if head.o_desc_valid.value:
            assert self.walks == 2 and self.leaf is None and not self.launched
            check_split_descriptor(head, self.size)
            self.launched = True

    def respond(self, pending: list[dict[str, int]]) -> dict[str, int]:
        """Release the newest sector first, with its own ID and payload."""
        if self.leaf is not None:
            leaf, self.leaf = self.leaf, None
            return {"i_walk_resp_valid": 1, "i_walk_resp": leaf}
        count = 1 + (self.size - 8 + 31) // 32
        if pending and len(pending) + len(self.replies) == count:
            assert self.launched
            reply = pending.pop()
            self.replies.append(reply["id"])
            return {
                "i_lc_resp_valid": 1,
                "i_lc_resp_id": reply["id"],
                "i_lc_resp_data": reply["data"],
            }
        return {}


@cocotb.test()
async def test_translation_and_commit(dut: Any) -> None:
    """A stalled walk or SQ prevents launch, and Case C stops before page one."""
    vlen = len(dut.i_vrf_read_data)
    for store in (0, 1):
        for fault_page, offset in ((-1, 4088), (0, 4088), (1, 4088), (1, 4094)):
            insn = (
                (1 << 25)
                | (10 << 15)
                | (6 << 12)
                | (8 << 7)
                | (0x27 if store else 0x07)
            )
            put(
                dut,
                **HYBRID_INPUTS,
                clk=0,
                rst=1,
                head_tag=3,
                rob_empty=0,
                head_safe=1,
                head_is_vmem=1,
                head_insn=insn,
                head_vmt_idx=1,
                flush_all=0,
                fatal_stop=0,
                commit_valid=0,
                commit_tag=3,
                commit_exception=0,
                vec_idle=1,
                csr_wb_pending=0,
                sq_committed_empty=0,
                int_take_armed=0,
                vl=4,
                vtype=0x10,
                vstart=0,
                rf_read_data=rvy_pointer_operand(0x00400000 + offset),
                vrf_read_data=(1 << vlen) - 1,
                translate=1,
                eff_priv_u=0,
                sum=0,
                mxr=0,
                pm_mode=0,
                tlb_invalidate=0,
                walk_req_ready=0,
                walk_resp_valid=0,
                walk_resp=0,
                grant=0,
                vmu_done=0,
                vmu_fatal=0,
            )
            await edge(dut)
            await edge(dut)
            put(dut, rst=0)
            walks = 0
            response = None
            launched = False
            shield_previous = False
            completion = None
            commit_at = None
            partial_at = None
            for cycle in range(300):
                put(
                    dut,
                    walk_resp_valid=0,
                    walk_req_ready=cycle % 7 == 0,
                    sq_committed_empty=cycle >= 90,
                    grant=0,
                    commit_valid=0,
                    vmu_done=0,
                )
                if response is not None and cycle == response[0]:
                    _, page, vpn = response
                    put(
                        dut,
                        walk_resp_valid=1,
                        walk_resp=split_leaf(vpn, page == fault_page),
                    )
                    response = None
                if commit_at == cycle:
                    put(dut, commit_valid=1)
                if partial_at is not None and cycle == partial_at + 8:
                    put(dut, vmu_done=1)
                if completion is not None and cycle == completion + 5:
                    put(dut, grant=1)
                    commit_at = cycle + 2 if fault_page < 0 else None
                await Timer(1, unit="ns")
                if int(dut.o_walk_req_valid.value) and cycle % 7 == 0:
                    assert response is None
                    vpn = int(dut.o_walk_vpn.value)
                    page = vpn - 0x400
                    assert page == walks
                    walks += 1
                    response = (cycle + 12, page, vpn)
                valid = int(dut.o_vhead_complete.value) >> (
                    len(dut.o_vhead_complete) - 1
                )
                shield = bool(int(dut.o_vmem_head_shield.value))
                if int(dut.o_desc_valid.value):
                    assert shield, "partial descriptor lacks its interrupt shield"
                if valid:
                    assert shield_previous and shield, (
                        "side effect preceded the registered shield"
                    )
                    assert int(dut.o_vmem_head_fault.value) == int(fault_page >= 0), (
                        "o_vmem_head_fault mismatch on completion"
                    )
                if commit_at == cycle:
                    assert not int(dut.o_vmem_head_fault.value), (
                        "o_vmem_head_fault asserted during non-faulting retirement"
                    )
                if int(dut.o_desc_valid.value):
                    assert cycle >= 90, "descriptor bypassed the older-store drain"
                    assert walks == 2 and response is None, (
                        "access before both page translations"
                    )
                    assert not launched, "duplicate descriptor"
                    launched = True
                    assert not int(dut.o_desc_run_element.value)
                    assert not int(dut.o_desc_run_sector.value)
                    assert int(dut.o_desc_first_elem.value) == 0
                    if fault_page < 0:
                        assert commit_at == cycle
                        check_split_descriptor(dut, 16)
                    else:
                        assert fault_page == 1 and offset == 4088
                        assert int(dut.o_desc_last_elem.value) == 1
                        assert int(dut.o_desc_seg1.value) == 0
                        assert not int(dut.o_desc_free_vmt_on_done.value)
                        partial_at = cycle
                if valid and completion is None:
                    completion = cycle
                    if fault_page >= 0:
                        assert int(dut.o_vmem_fault_vstart_valid.value)
                        expect = 2 if fault_page == 1 and offset == 4088 else 0
                        assert int(dut.o_vmem_fault_vstart.value) == expect
                        assert launched == (expect == 2)
                shield_previous = shield
                if completion is not None and cycle == completion + 8:
                    assert launched == (
                        fault_page < 0 or (fault_page == 1 and offset == 4088)
                    )
                    break
                await edge(dut)
            else:
                raise AssertionError("head translation did not complete")


def _pm_transform(address: int, pm_mode: int, translate: int) -> int:
    """Ssnpm's ignore transformation (riscv_pkg::pm_tval) of a 64-bit address."""
    if pm_mode not in (2, 3):
        return address
    width = 64 - (7 if pm_mode == 2 else 16)
    low = address & ((1 << width) - 1)
    if translate and (low >> (width - 1)) & 1:
        low |= ((1 << 64) - 1) ^ ((1 << width) - 1)
    return low


def _ppn_of(vpn: int) -> int:
    """Map a virtual page to the bench's frame; each page has its own."""
    return 0x83000 + (vpn & 0xFFF)


def _canonical(va: int) -> bool:
    """Sv39: bits 63..38 of a virtual address are all equal."""
    top = (va >> 38) & ((1 << 26) - 1)
    return top in (0, (1 << 26) - 1)


def _frame(leaf: dict[str, int], vpn: int) -> int:
    """Return the 4 KiB frame a leaf maps vpn to (ma_pkg::leaf_ppn)."""
    level = leaf.get("level", 0)
    low = (1 << (9 * level)) - 1
    return (leaf["ppn"] & ~low) | (vpn & low)


def _reuse_walks(elements: list[list[int]], fault_vpns: set[int]) -> list[int]:
    """Predict four round-robin entries with both lookups before either fill."""
    entries: list[int | None] = [None] * 4
    victim = 0
    walks: list[int] = []
    for pages in elements:
        missing = [vpn for vpn in pages if vpn not in entries]
        for vpn in missing:
            walks.append(vpn)
            if vpn in fault_vpns:
                return walks
            entries[victim] = vpn
            victim = (victim + 1) % 4
    return walks


async def _strided_case(
    dut: Any,
    *,
    store: int,
    eew_log2: int,
    base: int,
    stride: int = 0,
    rs2_zero: bool = False,
    vl: int,
    vstart: int = 0,
    mask: int | None = None,
    fault_vpn: int | None = None,
    pm_mode: int = 0,
    eff_priv_u: int = 0,
    indices: list[int] | None = None,
    ieew_log2: int = 0,
    ordered: int = 0,
    vlmul: int = 0,
    nf: int = 1,
    unit: bool = False,
    ff: bool = False,
    irq_at_launch: int | None = None,
    irq_withdraw_cycles: int | None = None,
    irq_after_fault_response: bool = False,
    leaf_of: Any = None,
    invalidate_when: Any = None,
    bus_error_elem: int | None = None,
    bus_error_field: int = 0,
    bus_error_upper: bool = False,
) -> list[int]:
    """Check a strided or indexed instruction and return the VPNs accepted by the walker.

    leaf_of, if given, maps a page number to its walker leaf (fields of
    PTW_RESP_FIELDS other than vpn and fault_kind). invalidate_when, if given,
    is called each cycle with (cycle, dut) and drives translation invalidation;
    an invalidation discards the walk in flight. Without it, the walks must be
    exactly those of the head's reuse table.

    With indices, the instruction is an indexed form whose index group v16
    holds indices at EEW 2**ieew_log2 bytes; eew_log2 is then the data SEW.
    With nf > 1 it is a segment form (unit selects unit-stride addressing):
    each segment of nf fields is one element, and each field gets its own
    descriptor. Each field occupies at least one register from v8 onward.

    For a FOF trim interrupt, delay arming until the faulting walk has
    responded, so the interrupt is taken in HM_RUN_TRIM.
    """
    vlen = len(dut.i_vrf_read_data)
    eew = 1 << eew_log2
    width = (0, 5, 6, 7)[eew_log2]
    vm = 1 if mask is None else 0
    if unit or ff:
        insn = (
            ((nf - 1) << 29)
            | (vm << 25)
            | ((16 if ff else 0) << 20)
            | (10 << 15)
            | (width << 12)
            | (8 << 7)
            | (0x27 if store else 0x07)
        )
        stride = nf * eew
    elif indices is None:
        assert not rs2_zero or stride == 0
        insn = (
            ((nf - 1) << 29)
            | (2 << 26)
            | (vm << 25)
            | ((0 if rs2_zero else 11) << 20)
            | (10 << 15)
            | (width << 12)
            | (8 << 7)
            | (0x27 if store else 0x07)
        )
    else:
        insn = (
            ((nf - 1) << 29)
            | ((3 if ordered else 1) << 26)
            | (vm << 25)
            | (16 << 20)
            | (10 << 15)
            | ((0, 5, 6, 7)[ieew_log2] << 12)
            | (8 << 7)
            | (0x27 if store else 0x07)
        )
    regs = {0: 0, 10: base & ((1 << 64) - 1), 11: stride & ((1 << 64) - 1)}
    # The VRF as the unit reads it: v0 (the mask) and the index group v16...
    vregs = {0: ((1 << vlen) - 1) if mask is None else mask}
    if indices is not None:
        image = b"".join(v.to_bytes(1 << ieew_log2, "little") for v in indices)
        for k in range(8):
            chunk = image[k * vlen // 8 : (k + 1) * vlen // 8]
            vregs[16 + k] = int.from_bytes(chunk.ljust(vlen // 8, b"\0"), "little")
    # Data EEW is SEW here. A fractional group still advances a whole
    # register between fields, including when injecting a late error.
    field_regs = 1 if vlmul & 4 else 1 << vlmul
    # The expected run: active elements in order until the first one whose
    # pages include a faulting one.
    expected = []
    fault = None
    element_pages: list[list[int]] = []
    index_reads: list[int] = []
    expected_reads: list[int] = []
    for i in range(vstart, vl):
        if mask is not None and not (mask >> i) & 1:
            continue
        if indices is not None:
            reg = 16 + i * (8 << ieew_log2) // vlen
            if reg not in expected_reads:
                expected_reads.append(reg)
        ea = base + (i * stride if indices is None else indices[i])
        va = _pm_transform(ea & ((1 << 64) - 1), pm_mode, 1)
        last = _pm_transform((ea + nf * eew - 1) & ((1 << 64) - 1), pm_mode, 1)
        pages = [va >> 12] + ([last >> 12] if (last >> 12) != (va >> 12) else [])
        vpns = [pg & ((1 << 27) - 1) for pg in pages]
        if not _canonical(va):
            fault = (i, va)
            break
        element_pages.append(vpns[:1])
        if fault_vpn is not None and vpns[0] == fault_vpn:
            fault = (i, va)
            break
        if len(pages) == 2 and not _canonical(last):
            fault = (i, (last >> 12) << 12)
            break
        element_pages[-1] = vpns
        if fault_vpn is not None and len(pages) == 2 and vpns[1] == fault_vpn:
            fault = (i, (last >> 12) << 12)
            break
        for f in range(nf):
            fva = (va + f * eew) & ((1 << 64) - 1)
            fpages = [fva >> 12]
            if ((fva + eew - 1) >> 12) != (fva >> 12):
                fpages.append((fva + eew - 1) >> 12)
            expected.append((i, fva, fpages, 8 + f * field_regs))
            if i == bus_error_elem and f == bus_error_field:
                if bus_error_upper:
                    assert fva % 32 + eew > 32
                fault = (i, (fva & ~31) + 32 if bus_error_upper else fva)
                break
        if fault is not None:
            break
    trim = None
    if ff and fault is not None and fault[0] > 0:
        trim, fault = fault[0], None
    put(
        dut,
        **HYBRID_INPUTS,
        clk=0,
        rst=1,
        head_tag=3,
        rob_empty=0,
        head_safe=1,
        head_is_vmem=1,
        head_insn=insn,
        head_vmt_idx=2,
        flush_all=0,
        fatal_stop=0,
        commit_valid=0,
        commit_tag=3,
        commit_exception=0,
        vec_idle=1,
        csr_wb_pending=0,
        sq_committed_empty=0,
        int_take_armed=0,
        vl=vl,
        vtype=(eew_log2 << 3) | vlmul,
        vstart=vstart,
        rf_read_data=0,
        vrf_read_data=((1 << vlen) - 1) if mask is None else mask,
        translate=1,
        eff_priv_u=eff_priv_u,
        sum=0,
        mxr=0,
        pm_mode=pm_mode,
        tlb_invalidate=0,
        walk_req_ready=0,
        walk_resp_valid=0,
        walk_resp=0,
        grant=0,
        vmu_done=0,
        vmu_fatal=0,
    )
    await edge(dut)
    # A previous case leaves its pages in the unit's registers, and the second
    # page's has no reset: poison it, so a descriptor can match only a page
    # translated in this case.
    dut.ppn1_q.value = (1 << len(dut.ppn1_q)) - 1
    await edge(dut)
    put(dut, rst=0)
    launches: list[int] = []
    consumed = 0
    pending_error = False
    errors = 0
    active_last = max(
        (i for i in range(vstart, vl) if mask is None or (mask >> i) & 1),
        default=0,
    )
    # Pages answered without a fault since the last invalidation: every page
    # of a launched field must be among them. And every walk, in order.
    translated: set[int] = set()
    walks: list[int] = []
    invalidations = 0

    def leaf(vpn: int) -> dict[str, int]:
        if leaf_of is not None:
            return dict(leaf_of(vpn))
        return {
            "ppn": _ppn_of(vpn),
            "perm_r": 1,
            "perm_w": 1,
            "perm_d": 1,
            "perm_u": eff_priv_u,
        }

    def frame(vpn: int) -> int:
        return _frame(leaf(vpn), vpn)

    vrf_pending = 0
    dirty = 0
    response = None
    done_at = None
    completion = None
    commit_at = None
    freed = False
    irq_boundary_seen = None
    irq_flushed = False
    fault_response_seen = False
    completed_fields = 0
    for cycle in range(40 * (vl + 4) + 200):
        armed = 0
        if (
            irq_at_launch is not None
            and len(launches) >= irq_at_launch
            and (not irq_after_fault_response or fault_response_seen)
        ):
            if irq_withdraw_cycles is None:
                armed = 0 if irq_flushed else 1
            elif (
                irq_boundary_seen is None
                or cycle < irq_boundary_seen + irq_withdraw_cycles
            ):
                armed = 1
        do_flush = (
            irq_at_launch is not None
            and irq_withdraw_cycles is None
            and irq_boundary_seen is not None
            and cycle == irq_boundary_seen + 2
        )
        put(
            dut,
            walk_resp_valid=0,
            walk_req_ready=cycle % 3 == 0,
            sq_committed_empty=cycle >= 25,
            grant=0,
            commit_valid=0,
            vmu_done=0,
            vmu_run_error=0,
            int_take_armed=armed,
            flush_all=int(do_flush),
            head_safe=0 if (do_flush or irq_flushed) else 1,
            head_is_vmem=0 if irq_flushed else 1,
        )
        if do_flush:
            irq_flushed = True
        invalidate = int(bool(invalidate_when and invalidate_when(cycle, dut)))
        put(dut, tlb_invalidate=invalidate)
        if invalidate:
            response = None
            translated = set()
            invalidations += 1
        # The VRF read port answers the previous cycle's address.
        put(dut, vrf_read_data=vregs.get(vrf_pending, 0))
        # The extra read port reads combinationally.
        await Timer(1, unit="ns")
        read = regs.get(int(dut.o_rf_read_addr.value), 0)
        put(dut, rf_read_data=rvy_pointer_operand(read))
        if int(dut.o_vrf_read_en.value):
            vrf_pending = int(dut.o_vrf_read_addr.value)
            if indices is not None and vrf_pending != 0:
                index_reads.append(vrf_pending)
        else:
            # Only the response cycle carries the requested register.
            vrf_pending = -1
        if response is not None and cycle == response[0]:
            vpn = response[1]
            put(
                dut,
                walk_resp_valid=1,
                walk_resp=pack_struct(
                    PTW_RESP_FIELDS,
                    {
                        "vpn": vpn,
                        **leaf(vpn),
                        "fault_kind": 2 if vpn == fault_vpn else 0,
                    },
                ),
            )
            if vpn != fault_vpn:
                translated.add(vpn)
            else:
                fault_response_seen = True
            response = None
        if done_at == cycle:
            put(
                dut,
                vmu_done=1,
                vmu_run_error=int(pending_error),
                vmu_run_error_upper=int(pending_error and bus_error_upper),
            )
            errors += int(pending_error)
            done_at = None
            completed_fields += 1
        if commit_at == cycle:
            put(dut, commit_valid=1)
        if completion is not None and cycle == completion + 3:
            put(dut, grant=1)
        await Timer(1, unit="ns")
        if int(dut.o_walk_req_valid.value) and cycle % 3 == 0 and not invalidate:
            assert response is None
            response = (cycle + 4, int(dut.o_walk_vpn.value))
            walks.append(int(dut.o_walk_vpn.value))
        if int(dut.o_vmem_vs_dirty.value):
            dirty += 1
        if expected or fault is not None or trim is not None:
            assert not int(dut.o_vmt_range_valid.value), "a run wrote a VMT range"
        if int(dut.o_desc_valid.value):
            assert int(dut.o_vmem_head_shield.value), (
                "element launched without the shield"
            )
            assert cycle >= 25, "element access before older stores drained"
            assert done_at is None, "a second element before the first completed"
            k = consumed
            assert k < len(expected), "launch past the expected elements"
            elem, va, pages, vd = expected[k]
            assert int(dut.o_desc_vd_vs3.value) == vd, (
                int(dut.o_desc_vd_vs3.value),
                vd,
            )
            first = int(dut.o_desc_first_elem.value)
            stride2 = (
                indices is None and not unit and not ff and eew == 4 and stride == 8
            )
            sector = not store and nf == 1 and (ff or stride2) and va % eew == 0
            last = (
                min(active_last, elem + (31 - (va & 31)) // stride) if sector else elem
            )
            assert first == elem and int(dut.o_desc_last_elem.value) == last, (
                first,
                elem,
                int(dut.o_desc_last_elem.value),
                last,
            )
            assert int(dut.o_desc_run_sector.value) == sector
            assert int(dut.o_desc_run_element.value) == (not sector)
            assert int(dut.o_desc_stride2.value) == (sector and stride2)
            consumed += 1
            if sector:
                while consumed < len(expected) and expected[consumed][0] <= last:
                    _, later_va, later_pages, later_vd = expected[consumed]
                    assert later_va // 32 == va // 32 and later_vd == vd
                    assert later_pages == pages
                    consumed += 1
            assert int(dut.o_desc_page_offset.value) == va & 0xFFF
            # Each page was translated in this instruction since the last
            # invalidation: by this element's walk or a copy of an earlier one.
            missing = {p & ((1 << 27) - 1) for p in pages} - translated
            assert not missing, (
                f"element {elem}'s field at {va:#x} launched before its pages "
                f"{sorted(hex(p) for p in missing)} were translated"
            )
            assert int(dut.o_desc_ppn0.value) == frame(pages[0] & ((1 << 27) - 1))
            if len(pages) == 2:
                assert int(dut.o_desc_ppn1.value) == frame(pages[1] & ((1 << 27) - 1))
            assert int(dut.o_desc_is_store.value) == store
            assert not int(dut.o_desc_free_vmt_on_done.value)
            launches.append(last)
            pending_error = elem == bus_error_elem and vd == 8 + (
                bus_error_field * field_regs
            )
            done_at = cycle + 6
        pkt = unpack_struct(FU_COMPLETE_FIELDS, int(dut.o_vhead_complete.value))
        if pkt["valid"] and completion is None:
            completion = cycle
            assert consumed == len(expected), (expected, launches, consumed)
            assert pkt["exception"] == int(fault is not None)
            if fault is None:
                assert not int(dut.o_vmem_fault_vstart_valid.value)
            else:
                # A cached response error is an access fault. The other faults
                # here are injected page faults or noncanonical addresses.
                if errors:
                    assert pkt["exc_cause"] == (7 if store else 5)
                else:
                    assert pkt["exc_cause"] == (15 if store else 13)
                assert int(dut.o_vmem_fault_vstart_valid.value)
                assert int(dut.o_vmem_fault_vstart.value) == fault[0]
                # The completion carries this register as xtval.
                assert int(dut.fault_tval_q.value) == fault[1], (
                    hex(int(dut.fault_tval_q.value)),
                    hex(fault[1]),
                )
                assert pkt["value"] == fault[1], (hex(pkt["value"]), hex(fault[1]))
        if completion is not None and cycle == completion + 3 and fault is None:
            commit_at = cycle + 2
        if int(dut.i_commit_valid.value):
            assert int(dut.o_vl_trim_valid.value) == (trim is not None)
            if trim is not None:
                assert int(dut.o_vl_trim.value) == trim, (
                    int(dut.o_vl_trim.value),
                    trim,
                )
        elif irq_after_fault_response:
            assert not int(dut.o_vl_trim_valid.value), "unretired load trimmed vl"
            assert not int(dut.o_vmem_head_fault.value), (
                "FOF reported a synchronous fault"
            )
        if int(dut.o_zero_vmt_done_valid.value):
            assert commit_at is not None and cycle == commit_at + 1
            assert int(dut.o_zero_vmt_done_idx.value) == 2
            freed = True
        if (
            irq_at_launch is not None
            and armed
            and irq_boundary_seen is None
            and len(launches) >= irq_at_launch
            and not int(dut.o_vmem_head_shield.value)
        ):
            # The shield drops only after all fields of the in-flight segment finish.
            assert completed_fields % nf == 0, (completed_fields, nf)
            assert len(launches) == completed_fields
            last_done_elem = launches[-1]
            assert int(dut.o_vmem_fault_vstart_valid.value) == 1
            assert int(dut.o_vmem_fault_vstart.value) == last_done_elem + 1, (
                int(dut.o_vmem_fault_vstart.value),
                last_done_elem + 1,
            )
            if irq_after_fault_response:
                hm_run_trim = 41  # hm_state_e in vec_head_mmu.sv
                assert int(dut.state_q.value) == hm_run_trim, (
                    "interrupt missed HM_RUN_TRIM"
                )
                assert consumed == len(expected) and last_done_elem + 1 == trim
                assert completion is None
                dut._log.info(
                    "Interrupt in HM_RUN_TRIM at cycle %d after writes to elements %s; "
                    "vstart=%d, vl=%d, no synchronous fault",
                    cycle,
                    launches,
                    trim,
                    vl,
                )
            irq_boundary_seen = cycle
        if (
            irq_flushed
            and irq_boundary_seen is not None
            and cycle >= irq_boundary_seen + 4
        ):
            assert int(dut.o_vmem_head_shield.value) == 0
            assert int(dut.o_vmem_fault_vstart_valid.value) == 0
            assert completion is None, "flushed run must not complete on CDB"
            break
        if completion is not None and cycle == completion + 12:
            break
        await edge(dut)
    else:
        raise AssertionError("strided run did not complete")
    if indices is not None:
        if irq_flushed:
            assert index_reads == expected_reads[: len(index_reads)]
        else:
            assert index_reads == expected_reads, (index_reads, expected_reads)
    model = _reuse_walks(element_pages, {fault_vpn} if fault_vpn is not None else set())
    if not invalidations:
        if irq_flushed:
            assert walks == model[: len(walks)], ([hex(w) for w in walks], model)
        else:
            assert walks == model, ([hex(w) for w in walks], [hex(w) for w in model])
    if irq_at_launch is not None and irq_withdraw_cycles is None:
        assert irq_flushed and irq_boundary_seen is not None
        assert not freed
        assert dirty == (0 if store else len(launches) - errors), (dirty, launches)
        return walks
    if irq_at_launch is not None and irq_withdraw_cycles is not None:
        assert irq_boundary_seen is not None
    assert freed == (fault is None), "the VMT entry is freed exactly at retirement"
    assert dirty == (0 if store else len(launches) - errors), (dirty, launches)
    return walks


@cocotb.test()
async def test_strided_runs(dut: Any) -> None:
    """Strided elements run in order, grouped when eligible, with precise faults."""
    vlen = len(dut.i_vrf_read_data)
    for store in (0, 1):
        # Positive stride with elements straddling pages, then a fault on the
        # third page: the elements before it are performed, vstart is exact.
        await _strided_case(
            dut, store=store, eew_log2=2, base=0x400FFE, stride=0x800, vl=4
        )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FFE,
            stride=0x800,
            vl=4,
            fault_vpn=0x402,
        )
        # Fault in the second page of the first element: nothing is performed.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FFE,
            stride=0x800,
            vl=4,
            fault_vpn=0x401,
        )
        # Negative, zero and misaligned strides, a mask and vstart.
        await _strided_case(
            dut, store=store, eew_log2=3, base=0x402010, stride=-0x1008, vl=3, vlmul=1
        )
        # A nonzero rs2 holding zero mandates one access per active
        # element. FROST emits the same descriptors even with rs2=x0.
        for rs2_zero in (False, True):
            for mask, start in ((None, 0), (0b10111, 1)):
                await _strided_case(
                    dut,
                    store=store,
                    eew_log2=0,
                    base=0x400FFF,
                    stride=0,
                    rs2_zero=rs2_zero,
                    vl=5,
                    mask=mask,
                    vstart=start,
                )
        await _strided_case(
            dut,
            store=store,
            eew_log2=1,
            base=0x400F01,
            stride=0x33,
            vl=min(vlen // 16, 12),
            vstart=2,
            mask=0b101101101101,
        )
        # Pointer masking: a tagged base is translated after masking.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=(0x5A << 57) | 0x400FF0,
            stride=0x10,
            vl=4,
            pm_mode=2,
        )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=(0x1234 << 48) | 0x400FF0,
            stride=0x10,
            vl=4,
            pm_mode=3,
            fault_vpn=0x401,
        )


@cocotb.test()
async def test_indexed_runs(dut: Any) -> None:
    """Read once per active index register and use the right slice for every element."""
    vlen = len(dut.i_vrf_read_data)
    for store in (0, 1):
        for ordered in (0, 1):
            # 8-bit indices under SEW 32, crossing pages and repeating.
            await _strided_case(
                dut,
                store=store,
                eew_log2=2,
                base=0x400F00,
                vl=4,
                indices=[0xFE, 0x10, 0xFE, 0x00],
                ieew_log2=0,
                ordered=ordered,
            )
        # 64-bit indices with a fault on the third element's page.
        await _strided_case(
            dut,
            store=store,
            eew_log2=3,
            base=0x400000,
            vl=4,
            indices=[0x0FFC, 0x1008, 0x2000, 0x10],
            ieew_log2=3,
            fault_vpn=0x402,
            vlmul=1,
        )
        # Touch all three register-offset bits. Skip three whole registers
        # and the first index of the next. Restart inside the first one.
        per = vlen // 64
        count = 8 * per
        await _strided_case(
            dut,
            store=store,
            eew_log2=3,
            base=0x400000,
            vl=count,
            vstart=1,
            mask=sum(1 << i for i in range(count) if not 2 * per <= i <= 5 * per),
            indices=[8 * ((41 * i + 7) % 509) for i in range(count)],
            ieew_log2=3,
            vlmul=3,
        )
        # 16-bit indices crossing a register boundary when VLEN permits.
        n = min(vlen // 16 + 4, 20)
        await _strided_case(
            dut,
            store=store,
            eew_log2=0,
            base=0x400FF0,
            vl=n,
            vstart=1,
            mask=0b1011_0110_1101_1011_0111,
            indices=[(i * 0x123) & 0xFFF for i in range(n)],
            ieew_log2=1,
        )
        # Pointer masking: the tagged base plus the index is masked.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=(0x2A << 57) | 0x400800,
            vl=3,
            indices=[0x7FE, 0x0, 0x804],
            ieew_log2=2,
            pm_mode=2,
        )


async def _check_split_segments(dut: Any, *, ff: bool) -> None:
    """Check a masked restart with a page break in the second field."""
    vlen = len(dut.i_vrf_read_data)
    for eew in range(4):
        size = 1 << eew
        # Two m4 fields use v8..v11 and v12..v15. Start just before
        # each field's third register. Skip a segment on either side
        # of the fault, and leave a prestart mask bit set.
        bad = 2 * (vlen // (8 * size)) + 1
        vl = bad + 3
        start = bad - 2
        mask = 0b101011 << (bad - 3)
        for before in range(size):
            # Field one starts exactly on page 1 or has 'before' bytes
            # left on page 0. Field zero is wholly on page 0.
            va = 0x401000 - before - size
            common: dict[str, Any] = dict(eew_log2=eew, vlmul=2, nf=2, vl=vl, mask=mask)
            for store in (0,) if ff else (0, 1):
                label = f"segment e{8 * size} {store=} {ff=} {bad=} {before=}"
                first: dict[str, Any]
                late: dict[str, Any]
                if ff:
                    # vlseg2e*ff trims to the absolute segment number
                    # for either a translation failure or a late error.
                    first = late = dict(base=va - bad * 2 * size, ff=True)
                else:
                    # The negative stride puts the completed segment
                    # above both pages of the faulting segment.
                    first = dict(base=va + bad * 8192, stride=-8192)
                    # Ordered 16-bit indices. Poison inactive indices
                    # and place the suffix on a separate page.
                    indices = [0x7000] * vl
                    indices[start] = 0x80
                    indices[bad] = va - 0x400000
                    indices[bad + 2] = 0x2020
                    late = dict(base=0x400000, indices=indices, ieew_log2=1, ordered=1)
                try:
                    # A failed precheck launches neither field. A late
                    # error follows the first field and names the first
                    # failing byte of the second. Restart at field zero.
                    await _strided_case(
                        dut,
                        store=store,
                        vstart=start,
                        fault_vpn=0x401,
                        **common,
                        **first,
                    )
                    await _strided_case(
                        dut,
                        store=store,
                        vstart=start,
                        bus_error_elem=bad,
                        bus_error_field=1,
                        bus_error_upper=bool(before),
                        **common,
                        **late,
                    )
                    if not ff:
                        await _strided_case(
                            dut, store=store, vstart=bad, **common, **late
                        )
                except AssertionError as error:
                    raise AssertionError(label) from error


@cocotb.test()
async def test_segment_runs(dut: Any) -> None:
    """Each segment's fields launch one at a time after the segment is translated."""
    for store in (0, 1):
        # Unit-stride segments of three 32-bit fields; segment 1 straddles
        # the page, so its last field starts on the second page.
        await _strided_case(
            dut, store=store, eew_log2=2, base=0x400FEC, vl=4, nf=3, unit=True
        )
        # Strided segments of two 64-bit fields at LMUL 2, a fault on the
        # third page: the first two segments are performed, nothing of the
        # third.
        await _strided_case(
            dut,
            store=store,
            eew_log2=3,
            base=0x400FF8,
            stride=0x808,
            vl=4,
            nf=2,
            vlmul=1,
            fault_vpn=0x402,
        )
        # Indexed segments of eight bytes, masked, from vstart.
        await _strided_case(
            dut,
            store=store,
            eew_log2=0,
            base=0x400F00,
            vl=6,
            vstart=1,
            mask=0b110111,
            indices=[0xFC, 0x00, 0x1F8, 0x80, 0xFF, 0x40],
            ieew_log2=1,
            nf=8,
        )

    await _check_split_segments(dut, ff=False)


@cocotb.test()
async def test_fault_only_first_runs(dut: Any) -> None:
    """A fault past element 0 ends the load with vl trimmed; element 0 traps."""
    # Element 2 straddles into the faulting page: vl becomes 2.
    await _strided_case(
        dut, store=0, eew_log2=2, base=0x401FF6, vl=4, fault_vpn=0x402, ff=True
    )
    # Element 0 faults: an exception as for any load.
    await _strided_case(
        dut, store=0, eew_log2=2, base=0x402000, vl=4, fault_vpn=0x402, ff=True
    )
    # From vstart 3, element 3 faults first: vl becomes 3 with nothing loaded.
    await _strided_case(
        dut,
        store=0,
        eew_log2=3,
        base=0x401FE8,
        vl=6,
        vstart=3,
        fault_vpn=0x402,
        ff=True,
        vlmul=1,
    )
    # Segment form: two-field segments; segment 3 is the first on the page.
    await _strided_case(
        dut, store=0, eew_log2=1, base=0x401FF4, vl=5, nf=2, fault_vpn=0x402, ff=True
    )

    # e16,mf4 has 2/4/8 elements at VLEN 128/256/512. Eight fields
    # occupy v8..v15. Place the last field of the first active segment
    # on the next page. Only absolute index zero takes a trap, even
    # when every previous segment is prestart or masked off.
    vl = len(dut.i_vrf_read_data) // 64
    last = vl - 1
    for first, start in ((0, 0), (last, 0), (last, 1)):
        for late in (False, True):
            await _strided_case(
                dut,
                store=0,
                eew_log2=1,
                vlmul=6,
                nf=8,
                base=0x402000 - 2 * (8 * first + 7),
                vl=vl,
                mask=(1 << first) | start,
                vstart=start,
                ff=True,
                fault_vpn=None if late else 0x402,
                bus_error_elem=first if late else None,
                bus_error_field=7,
            )
    # With no enabled segment, the bad page is never walked and vl stays put.
    await _strided_case(
        dut,
        store=0,
        eew_log2=1,
        vlmul=6,
        nf=8,
        base=0x402000,
        vl=vl,
        mask=0,
        fault_vpn=0x402,
        ff=True,
    )

    await _check_split_segments(dut, ff=True)


@cocotb.test()
async def test_cached_element_errors(dut: Any) -> None:
    """Late errors use the failing field's VA and the absolute restart index."""
    for store in (0, 1):
        # Field 1 of segment 1 starts at base + 12, two bytes before a
        # sector, line or page boundary. Fail each half in turn.
        for base in (0x400012, 0x400032, 0x400FF2):
            for upper in (False, True):
                await _strided_case(
                    dut,
                    store=store,
                    eew_log2=2,
                    base=base,
                    vl=3,
                    indices=[0, 8, 16],
                    ieew_log2=2,
                    nf=2,
                    bus_error_elem=1,
                    bus_error_field=1,
                    bus_error_upper=upper,
                )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400010,
            stride=12,
            vl=4,
            mask=0b1101,
            vstart=1,
            bus_error_elem=2,
        )
    for bad in (0, 1):
        await _strided_case(
            dut,
            store=0,
            eew_log2=2,
            base=0x400FFC,
            vl=3,
            nf=2,
            ff=True,
            bus_error_elem=bad,
            bus_error_field=1,
        )


@cocotb.test()
async def test_cached_sector_runs(dut: Any) -> None:
    """Checked sectors preserve masks, restart indices, page faults and bus faults."""
    vlen = len(dut.i_vrf_read_data)
    # With STRIDE_SPAN an unmasked stride-8 load is a span. A full mask keeps
    # it a run of sectors.
    run_mask = 0xFF if vector_option(dut, "STRIDE_SPAN") else None
    # Every restart point across the largest byte group, including no work.
    for start in range(vlen + 1):
        await _strided_case(
            dut,
            store=0,
            eew_log2=0,
            base=0x400FE0,
            vl=vlen,
            vstart=start,
            vlmul=3,
            ff=True,
        )
    # Exhaust all masks of an eight-element span; masked holes cannot turn
    # into reads of a second page or writes to a masked destination byte.
    for mask in range(256):
        await _strided_case(
            dut,
            store=0,
            eew_log2=0,
            base=0x400FFC,
            vl=8,
            mask=mask,
            fault_vpn=0x401,
            ff=True,
        )
    for eew in range(4):
        for offset in range(0, 32, 1 << eew):
            await _strided_case(
                dut,
                store=0,
                eew_log2=eew,
                base=0x400FE0 + offset,
                vl=min(16, vlen // (1 << eew)),
                vlmul=3,
                ff=True,
            )
        await _strided_case(
            dut,
            store=0,
            eew_log2=eew,
            base=0x401000 - (1 << eew),
            vl=4,
            ff=True,
            fault_vpn=0x401,
        )
    # Both word parities, masked holes and prestart words in stride-8 reads.
    for offset in range(0, 32, 4):
        for start in range(9):
            await _strided_case(
                dut,
                store=0,
                eew_log2=2,
                base=0x400FE0 + offset,
                stride=8,
                vl=8,
                vstart=start,
                mask=0xED,
                vlmul=2,
            )
    for ff, eew, stride in ((True, 0, 1), (False, 2, 8)):
        for base, bad, start in (
            (0x400000, 0, 0),
            (0x40001F if ff else 0x40001C, 1, 0),
            (0x400000, 3, 3),
        ):
            await _strided_case(
                dut,
                store=0,
                eew_log2=eew,
                base=base,
                stride=stride,
                vl=8,
                vstart=start,
                mask=None if ff else run_mask,
                ff=ff,
                vlmul=2,
                bus_error_elem=bad,
            )
    # An interrupt arriving during a group takes at its completed boundary.
    for withdraw in (None, 7):
        await _strided_case(
            dut,
            store=0,
            eew_log2=0,
            base=0x400000,
            vl=64,
            vlmul=3,
            ff=True,
            irq_at_launch=1,
            irq_withdraw_cycles=withdraw,
        )


@cocotb.test()
async def test_stride_span(dut: Any) -> None:
    """A stride-8 word load inside one page is one span; other shapes stay runs.

    Without STRIDE_SPAN every shape is a run.
    """
    span_on = vector_option(dut, "STRIDE_SPAN")
    vlen = len(dut.i_vrf_read_data)
    page = 0x400000
    ppn = _ppn_of(page >> 12)
    vlmax = 8 * (vlen // 32)

    async def run(
        base: int, vl: int, *, stride: int = 8, store: int = 0, **kwargs: Any
    ) -> dict[str, Any]:
        """Execute vlse32.v or vsse32.v v8, (x10), x11 at LMUL 8."""
        vm = int(kwargs.get("mask") is None)
        return await _uncached_case(
            dut,
            insn=(2 << 26)
            | (vm << 25)
            | (11 << 20)
            | (10 << 15)
            | (6 << 12)
            | (8 << 7)
            | (0x27 if store else 0x07),
            base=base,
            vl=vl,
            eew_log2=2,
            store=store,
            stride=stride,
            vlmul=3,
            translate=1,
            **kwargs,
        )

    # Every word position of a sector, one element to a whole register group,
    # and a last element in the last word of the page.
    shapes = [(offset, vl) for offset in range(0, 32, 4) for vl in (1, 2, 5, vlmax)]
    shapes += [(0x1000 - 8 * vl + 4, vl) for vl in (1, 4, vlmax)]
    for offset, vl in shapes:
        res = await run(page + offset, vl)
        where = (hex(offset), vl)
        last_sector = (offset + 8 * (vl - 1)) >> 5
        assert res["exc"] is None and res["walks"] == [page >> 12], where
        assert not res["unc_beats"] and not res["vrf_writes"], where
        if span_on:
            assert res["cached_descs"] == [
                {
                    "first": 0,
                    "last": vl - 1,
                    "ppn0": ppn,
                    "off": offset,
                    "vd": 8,
                    "sector": 0,
                    "stride2": 1,
                    "mask": (1 << vl) - 1,
                }
            ], where
            ((seg0, seg1),) = res["vmt_segs"]
            assert _seg_fields(dut, seg0) == (1, ppn, offset >> 5, last_sector), where
            assert _seg_fields(dut, seg1)[0] == 0, where
        else:
            assert res["vmt_range_writes"] == 0, where
            assert len(res["cached_descs"]) == last_sector - (offset >> 5) + 1, where

    # Every other shape runs at the head, whatever the option.
    ones = (1 << vlen) - 1
    for name, base, kwargs in (
        ("mask", page, {"mask": ones}),
        ("restart", page, {"vstart": 1}),
        ("store", page, {"store": 1}),
        ("stride 4", page, {"stride": 4}),
        ("stride 16", page, {"stride": 16}),
        ("stride 0", page, {"stride": 0}),
        ("stride -8", page + 0x100, {"stride": -8}),
        ("stride 2^32 + 8", page, {"stride": (1 << 32) + 8, "vl": 1}),
        ("halfword base", page + 2, {}),
        ("second page", page + 0x1000 - 8 * 3, {}),
    ):
        res = await run(base, int(kwargs.pop("vl", 4)), **kwargs)
        assert res["exc"] is None and res["cached_descs"], name
        assert res["vmt_range_writes"] == 0, name

    # A device page sends the instruction to one access per element.
    device = {page >> 12: {"ppn": ppn, "pbmt": 2}}
    res = await run(page + 0x40, 4, page_map=device)
    offsets = [beat["addr"] & 0xFFF for beat in res["unc_beats"]]
    assert offsets == [0x40, 0x48, 0x50, 0x58]
    assert not res["cached_descs"] and res["vmt_range_writes"] == 0

    # A page fault names the first element.
    res = await run(page + 0x40, 4, page_map={page >> 12: {"fault_kind": 2}})
    assert res["exc"] == (13, page + 0x40, 1, 0), res["exc"]
    assert not res["cached_descs"] and res["vmt_range_writes"] == 0


@cocotb.test()
async def test_run_interrupt_boundaries(dut: Any) -> None:
    """Armed interrupts drop the shield at element/segment boundaries with exact vstart."""
    for store in (0, 1):
        # Strided: stop after element 0 and flush, and stop then withdraw to resume.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FFE,
            stride=0x800,
            vl=4,
            irq_at_launch=1,
        )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FFE,
            stride=0x800,
            vl=4,
            irq_at_launch=1,
            irq_withdraw_cycles=20,
        )
        # Indexed with nonzero vstart and mask: stop after first active element.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400F00,
            vl=5,
            vstart=1,
            mask=0b11011,
            indices=[0x00, 0x10, 0x20, 0x30, 0x40],
            ieew_log2=1,
            irq_at_launch=1,
        )
        # Segment (nf=3): armed during field 0 of segment 0; finishes fields 0..2
        # under the shield, then drops the shield with vstart = 1 (next segment).
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FEC,
            vl=4,
            nf=3,
            unit=True,
            irq_at_launch=1,
        )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FEC,
            vl=4,
            nf=3,
            unit=True,
            irq_at_launch=1,
            irq_withdraw_cycles=20,
        )
    # Fault-only-first: stop after element 0 before reaching faulting element 2,
    # or withdraw an interrupt between elements so the load can trim at retirement.
    await _strided_case(
        dut,
        store=0,
        eew_log2=2,
        base=0x401FF6,
        vl=4,
        fault_vpn=0x402,
        ff=True,
        irq_at_launch=1,
    )
    await _strided_case(
        dut,
        store=0,
        eew_log2=2,
        base=0x401FF6,
        vl=4,
        fault_vpn=0x402,
        ff=True,
        irq_at_launch=2,
        irq_withdraw_cycles=20,
    )
    # Element 2 straddles the failing page. Arm after the walk's fault
    # response so the interrupt takes here, after successful writes to 0 and 1.
    await _strided_case(
        dut,
        store=0,
        eew_log2=2,
        base=0x401FF6,
        vl=4,
        fault_vpn=0x402,
        ff=True,
        irq_at_launch=2,
        irq_after_fault_response=True,
    )
    # The interrupted head never trimmed vl. Restart at the recorded vstart
    # and retire with vl=2, without relaunching either completed element.
    await _strided_case(
        dut,
        store=0,
        eew_log2=2,
        base=0x401FF6,
        vl=4,
        vstart=2,
        fault_vpn=0x402,
        ff=True,
    )


def _uncached_fields(
    insn: int,
    *,
    regs: dict[int, int],
    vl: int,
    vstart: int,
    eew: int,
    mask: int,
    indices: list[int] | None,
    translate: int,
    pm_mode: int,
    page_map: dict[int, dict[str, int]] | None,
    vlenb: int,
    cached_tier: bool,
) -> list[tuple[int, int]]:
    """Return (physical address, PBMT bit) of each uncached field, in beat order.

    Elements run in order, and the fields of a segment in field order. Each
    field's virtual address picks its leaf. The leaf's level gives the frame and
    its PBMT field gives the bit; Bare addresses have no type. A field with no
    type in DDR goes to the VMU only with the cached tier enabled. The
    beats through the first fault are a prefix of the list.
    """
    mop = (insn >> 26) & 3
    umop = (insn >> 20) & 0x1F
    nf = ((insn >> 29) & 7) + 1
    if mop == 0 and umop == 0x08:  # Whole registers: nf counts registers.
        vl, nf = nf * vlenb // eew, 1
    elif mop == 0 and umop == 0x0B:  # vlm.v and vsm.v transfer vl bits.
        vl = (vl + 7) // 8
    base = regs.get((insn >> 15) & 0x1F, 0)
    fields = []
    for i in range(vstart, vl):
        if not (insn >> 25) & 1 and not (mask >> i) & 1:
            continue
        if mop == 0:
            offset = i * nf * eew
        elif mop == 2:
            offset = i * regs.get((insn >> 20) & 0x1F, 0)
        else:
            assert indices is not None
            offset = indices[i]
        for f in range(nf):
            va = _pm_transform((base + offset + f * eew) & M64, pm_mode, translate)
            pa, pbmt = va, 0
            if translate:
                vpn = (va >> 12) & VPN_MASK
                leaf = (page_map or {}).get(vpn, {"ppn": _ppn_of(vpn)})
                pa = (_frame({"ppn": 0} | leaf, vpn) << 12) | (va & 0xFFF)
                pbmt = int(leaf.get("pbmt", 0) != 0)
            # Only the configured DDR window is cacheable.
            if not cached_tier or pbmt or not 0x8000_0000 <= pa < DDR_LIMIT:
                fields.append((pa, pbmt))
    return fields


async def _uncached_case(
    dut: Any,
    *,
    insn: int,
    base: int,
    vl: int,
    eew_log2: int,
    store: int,
    stride: int = 0,
    rs2_zero: bool = False,
    vstart: int = 0,
    vill: bool = False,
    vlmul: int = 0,
    vsew_log2: int | None = None,
    mask: int | None = None,
    indices: list[int] | None = None,
    ieew_log2: int = 0,
    translate: int = 0,
    page_map: dict[int, dict[str, int]] | None = None,
    eff_priv_u: int = 0,
    sum_enabled: int = 0,
    mxr: int = 0,
    pm_mode: int = 0,
    bus_err_beat: int | None = None,
    port_ready_mod: int = 1,
    irq_at_beat: int | None = None,
    irq_withdraw_cycles: int | None = None,
    store_vregs: dict[int, int] | None = None,
    read_fn: Any = None,
    observe: Any = None,
    reset_head: bool = True,
    older_until: int = 0,
) -> dict[str, Any]:
    """Run one vector memory instruction through cached and/or uncached ports.

    With reset_head=False the instruction follows the previous retirement.
    older_until delays shared walks behind an older vector store.
    observe, if given, is called with the cycle number after every edge.
    """
    vlen = len(dut.i_vrf_read_data)
    sew_code = eew_log2 if vsew_log2 is None else vsew_log2
    regs = {0: 0, 10: base & ((1 << 64) - 1), 11: stride & ((1 << 64) - 1)}
    vregs: dict[int, int] = {0: ((1 << vlen) - 1) if mask is None else mask}
    if indices is not None:
        image = b"".join(v.to_bytes(1 << ieew_log2, "little") for v in indices)
        for k in range(8):
            chunk = image[k * vlen // 8 : (k + 1) * vlen // 8]
            vregs[16 + k] = int.from_bytes(chunk.ljust(vlen // 8, b"\0"), "little")
    if store_vregs:
        vregs.update(store_vregs)
    put(
        dut,
        **HYBRID_INPUTS,
        clk=0,
        rst=int(reset_head),
        head_tag=3,
        rob_empty=0,
        head_safe=1,
        head_is_vmem=1,
        head_insn=insn,
        head_vmt_idx=2,
        flush_all=0,
        fatal_stop=0,
        commit_valid=0,
        commit_tag=3,
        commit_exception=0,
        vec_idle=1,
        csr_wb_pending=0,
        sq_committed_empty=0,
        int_take_armed=0,
        vl=vl,
        vtype=0x100 if vill else (sew_code << 3) | vlmul,
        vstart=vstart,
        rf_read_data=0,
        vrf_read_data=vregs[0],
        translate=translate,
        eff_priv_u=eff_priv_u,
        sum=sum_enabled,
        mxr=mxr,
        pm_mode=pm_mode,
        tlb_invalidate=0,
        walk_req_ready=1,
        walk_resp_valid=0,
        walk_resp=0,
        grant=0,
        vmu_done=0,
        vmu_fatal=0,
        vmu_run_error=0,
        unc_port_ready=1,
        unc_resp_valid=0,
        unc_resp_data=0,
        unc_resp_error=0,
    )
    if reset_head:
        await edge(dut)
        await edge(dut)
    put(dut, rst=0)

    unc_beats: list[dict[str, int]] = []
    cached_descs: list[dict[str, int]] = []
    desc_ppn1: list[int] = []
    vmt_segs: list[tuple[int, int]] = []
    walks: list[int] = []
    vrf_writes: list[dict[str, int]] = []
    events: list[str] = []
    grant_stalls = 0
    vrf_reads: list[int] = []
    vrf_pending = 0
    shield_prev = False
    bus_hold_prev = False
    port_rdy_prev = False
    mop = (insn >> 26) & 0x3
    umop = (insn >> 20) & 0x1F
    is_whole_or_mask = mop == 0 and umop in (0x08, 0x0B)
    nf = 1 if is_whole_or_mask else (((insn >> 29) & 0x7) + 1)
    mask_bits = ((1 << vlen) - 1) if mask is None else mask
    active_elems = [
        elem
        for elem in range(vstart, vl)
        if ((insn >> 25) & 1) or ((mask_bits >> elem) & 1)
    ]
    # Indexed forms move SEW data; the others move their own EEW.
    unc_fields = _uncached_fields(
        insn,
        regs=regs,
        vl=vl,
        vstart=vstart,
        eew=1 << (sew_code if mop & 1 else eew_log2),
        mask=mask_bits,
        indices=indices,
        translate=translate,
        pm_mode=pm_mode,
        page_map=page_map,
        vlenb=vlen // 8,
        cached_tier=vector_option(dut, "CACHED_TIER_EN"),
    )
    walk_resp_at: tuple[int, int] | None = None
    vmu_done_at: int | None = None
    unc_resp_at: tuple[int, int, int] | None = None
    completion: int | None = None
    commit_at: int | None = None
    freed = False
    dirty = 0
    vl_trim: int | None = None
    irq_boundary_seen: int | None = None
    irq_flushed = False
    exc_info: tuple[int, int, int, int] | None = None
    vmt_range_writes = 0
    response_cycles: list[int] = []
    fault_cycle: int | None = None

    for cycle in range(2500):
        armed = 0
        if irq_at_beat is not None and len(unc_beats) >= irq_at_beat:
            if irq_withdraw_cycles is None:
                armed = 0 if irq_flushed else 1
            elif (
                irq_boundary_seen is None
                or cycle < irq_boundary_seen + irq_withdraw_cycles
            ):
                armed = 1
        do_flush = (
            irq_at_beat is not None
            and irq_withdraw_cycles is None
            and irq_boundary_seen is not None
            and cycle == irq_boundary_seen + 2
        )
        can_grant = bus_hold_prev and unc_resp_at is None
        port_rdy = int(can_grant and cycle % port_ready_mod == 0)
        put(
            dut,
            walk_resp_valid=0,
            sq_committed_empty=int(cycle >= 20),
            older_vec_store_busy=int(cycle < older_until),
            grant=0,
            commit_valid=0,
            vmu_done=0,
            unc_port_ready=port_rdy,
            unc_resp_valid=0,
            unc_resp_data=0,
            unc_resp_error=0,
            int_take_armed=armed,
            flush_all=int(do_flush),
            head_safe=0 if (do_flush or irq_flushed) else 1,
            head_is_vmem=int(
                not irq_flushed and (completion is None or cycle <= completion + 2)
            ),
            vrf_read_data=vregs.get(vrf_pending, 0),
        )
        if do_flush:
            irq_flushed = True
        await Timer(1, unit="ns")
        read = regs.get(int(dut.o_rf_read_addr.value), 0)
        put(dut, rf_read_data=rvy_pointer_operand(read))
        if int(dut.o_vrf_read_en.value):
            vrf_pending = int(dut.o_vrf_read_addr.value)
            vrf_reads.append(vrf_pending)
        if walk_resp_at is not None and cycle == walk_resp_at[0]:
            vpn = walk_resp_at[1]
            info = (page_map or {}).get(
                vpn,
                {
                    "ppn": 0x83000 + (vpn & 0xFFF),
                    "perm_r": 1,
                    "perm_w": 1,
                    "perm_d": 1,
                    "perm_u": eff_priv_u,
                },
            )
            fields = {
                "vpn": vpn,
                "ppn": info.get("ppn", 0),
                "level": info.get("level", 0),
                "pbmt": info.get("pbmt", 0),
                "perm_r": info.get("perm_r", 1),
                "perm_w": info.get("perm_w", 1),
                "perm_x": info.get("perm_x", 0),
                "perm_u": info.get("perm_u", 0),
                "perm_d": info.get("perm_d", 1),
                "fault_kind": info.get("fault_kind", 0),
            }
            put(dut, walk_resp_valid=1, walk_resp=pack_struct(PTW_RESP_FIELDS, fields))
            response_cycles.append(cycle)
            walk_resp_at = None
        if vmu_done_at == cycle:
            put(dut, vmu_done=1)
            events.append("cached_done")
            vmu_done_at = None
        if unc_resp_at is not None and cycle == unc_resp_at[0]:
            put(
                dut,
                unc_resp_valid=1,
                unc_resp_data=unc_resp_at[1],
                unc_resp_error=unc_resp_at[2],
            )
            unc_resp_at = None
        if commit_at == cycle:
            put(dut, commit_valid=1)
        if completion is not None and cycle == completion + 2:
            put(dut, grant=1)
        await Timer(1, unit="ns")

        if fault_cycle is None and int(dut.fault_vstart_en_q.value):
            fault_cycle = cycle
        if int(dut.o_walk_req_valid.value):
            assert cycle >= older_until
            assert walk_resp_at is None
            walk_resp_at = (cycle + 2, int(dut.o_walk_vpn.value))
            walks.append(int(dut.o_walk_vpn.value))
        if int(dut.o_vmt_range_valid.value):
            vmt_range_writes += 1
            vmt_segs.append(
                (int(dut.o_vmt_range_seg0.value), int(dut.o_vmt_range_seg1.value))
            )
        if int(dut.o_vmem_vs_dirty.value):
            dirty += 1
        shield = bool(int(dut.o_vmem_head_shield.value))
        bus_hold = bool(int(dut.o_unc_bus_hold.value))
        if bus_hold and can_grant and not port_rdy and not port_rdy_prev:
            grant_stalls += 1

        if int(dut.o_desc_valid.value):
            assert shield, "cached desc without shield"
            assert not bus_hold, "uncached bus hold asserted during cached desc"
            assert cycle >= 20, "cached desc before SQ drain"
            assert int(dut.o_desc_is_store.value) == store
            assert int(dut.o_desc_eew_log2.value) == eew_log2
            events.append("desc")
            cached_descs.append(
                {
                    "first": int(dut.o_desc_first_elem.value),
                    "last": int(dut.o_desc_last_elem.value),
                    "ppn0": int(dut.o_desc_ppn0.value),
                    "off": int(dut.o_desc_page_offset.value),
                    "vd": int(dut.o_desc_vd_vs3.value),
                    "sector": int(dut.o_desc_run_sector.value),
                    "stride2": int(dut.o_desc_stride2.value),
                    "mask": int(dut.o_desc_active_mask.value),
                }
            )
            desc_ppn1.append(int(dut.o_desc_ppn1.value))
            vmu_done_at = cycle + 3

        if int(dut.o_unc_req_valid.value):
            assert shield and shield_prev, "uncached beat lacked settled head shield"
            assert bus_hold and bus_hold_prev, "uncached beat lacked prior bus hold"
            assert port_rdy_prev, "uncached beat launched without prior port_ready"
            assert cycle >= 20, "uncached beat bypassed SQ drain"
            assert unc_resp_at is None, "overlapping uncached beat"
            assert not int(dut.o_desc_valid.value), "uncached beat overlapped VMU desc"
            events.append("unc")
            beat_idx = len(unc_beats)
            addr = int(dut.o_unc_req_addr.value)
            write = int(dut.o_unc_req_write.value)
            size = int(dut.o_unc_req_size.value)
            wdata = int(dut.o_unc_req_wdata.value)
            wstrb = int(dut.o_unc_req_wstrb.value)
            pbmt = int(dut.o_unc_req_pbmt.value)
            assert write == store
            # The beat must be the next expected field: its address, and the bit
            # of the leaf that translated the field's virtual address. Two pages
            # can map one frame, so the address alone does not give the bit.
            assert beat_idx < len(unc_fields), (beat_idx, hex(addr))
            assert (addr, pbmt) == unc_fields[beat_idx], (
                beat_idx,
                hex(addr),
                pbmt,
                unc_fields[beat_idx],
            )
            unc_beats.append(
                {
                    "addr": addr,
                    "write": write,
                    "size": size,
                    "wdata": wdata,
                    "wstrb": wstrb,
                    "pbmt": pbmt,
                }
            )
            rdata = 0 if write else (read_fn(addr, beat_idx) if read_fn else 0)
            err = int(bus_err_beat is not None and beat_idx == bus_err_beat)
            unc_resp_at = (cycle + 3, rdata, err)

        if int(dut.o_vrf_write_en.value):
            assert not store, "VRF write on store"
            events.append("write")
            vrf_writes.append(
                {
                    "addr": int(dut.o_vrf_write_addr.value),
                    "data": int(dut.o_vrf_write_data.value),
                    "be": int(dut.o_vrf_write_be.value),
                }
            )

        if int(dut.o_cdb_done.value):
            events.append("complete")
        if int(dut.o_retire_vload.value):
            events.append("retire")
        pkt = unpack_struct(FU_COMPLETE_FIELDS, int(dut.o_vhead_complete.value))
        if pkt["valid"]:
            assert int(dut.o_vmem_head_fault.value) == int(pkt["exception"]), (
                "o_vmem_head_fault mismatch on completion"
            )
        if pkt["valid"] and completion is None:
            events.append("publish")
            completion = cycle
            if pkt["exception"]:
                vs_en = int(dut.o_vmem_fault_vstart_valid.value)
                vs_val = int(dut.o_vmem_fault_vstart.value)
                exc_info = (pkt["exc_cause"], pkt["value"], vs_en, vs_val)
            else:
                commit_at = cycle + 4
        if int(dut.i_commit_valid.value):
            assert not int(dut.o_vmem_head_fault.value), (
                "o_vmem_head_fault asserted during non-faulting retirement"
            )
        if int(dut.i_commit_valid.value) and int(dut.o_vl_trim_valid.value):
            vl_trim = int(dut.o_vl_trim.value)
        if int(dut.o_zero_vmt_done_valid.value):
            freed = True

        if (
            irq_at_beat is not None
            and irq_boundary_seen is None
            and len(unc_beats) >= irq_at_beat
            and not shield
        ):
            assert len(unc_beats) % nf == 0, (len(unc_beats), nf)
            last_beat_elem = active_elems[(len(unc_beats) // nf) - 1]
            assert int(dut.o_vmem_fault_vstart_valid.value) == 1
            assert int(dut.o_vmem_fault_vstart.value) == last_beat_elem + 1, (
                int(dut.o_vmem_fault_vstart.value),
                last_beat_elem + 1,
            )
            irq_boundary_seen = cycle
        if (
            irq_flushed
            and irq_boundary_seen is not None
            and cycle >= irq_boundary_seen + 4
        ):
            assert not shield
            assert int(dut.o_vmem_fault_vstart_valid.value) == 0
            assert completion is None
            break
        if completion is not None and cycle == completion + 8:
            break
        shield_prev = shield
        bus_hold_prev = bus_hold
        port_rdy_prev = bool(port_rdy)
        await edge(dut)
        if observe is not None:
            observe(cycle)
    else:
        raise AssertionError("uncached case did not complete")

    return {
        "unc_beats": unc_beats,
        "cached_descs": cached_descs,
        "desc_ppn1": desc_ppn1,
        "vmt_segs": vmt_segs,
        "walks": walks,
        "completion": completion,
        "vrf_reads": vrf_reads,
        "vrf_writes": vrf_writes,
        "events": events,
        "grant_stalls": grant_stalls,
        "exc": exc_info,
        "freed": freed,
        "dirty": dirty,
        "vl_trim": vl_trim,
        "vmt_range_writes": vmt_range_writes,
        "irq_boundary_seen": irq_boundary_seen,
        "fault_latency": (
            fault_cycle - response_cycles[-1]
            if fault_cycle is not None and response_cycles
            else None
        ),
    }


@cocotb.test()
async def test_walk_fault_cause_and_latency(dut: Any) -> None:
    """Registered walker faults keep their priority and take one decision edge."""
    # Invalid PTEs, A=0, reserved PBMT and misaligned superpages are rejected
    # by the walker itself. Its registered DFAULT_PAGE is authoritative even
    # if the remaining payload would otherwise select access fault.
    page_faults = [
        {"fault_kind": 2, "ppn": 1 << 30},
        {"fault_kind": 2, "level": 1, "ppn": 0x83001},
        {"fault_kind": 2, "pbmt": 3},
        {"perm_r": 0, "perm_w": 0, "perm_x": 0},
        {"perm_u": 1},  # S without SUM
        {"perm_r": 0, "perm_w": 0, "ppn": 1 << 30},
        {"fault_kind": 3, "pbmt": 1, "perm_r": 0, "perm_w": 0},
        {"fault_kind": 3, "pbmt": 2, "perm_r": 0, "perm_w": 0},
    ]
    access_faults = [
        {"fault_kind": 3, "perm_r": 0, "perm_w": 0},
        {"ppn": 1 << 30},
        {"fault_kind": 3, "pbmt": 1},
        {"fault_kind": 3, "pbmt": 2},
    ]
    for store in (0, 1):
        insn = (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | (0x27 if store else 7)
        cases = [(leaf, 15 if store else 13) for leaf in page_faults]
        cases += [(leaf, 7 if store else 5) for leaf in access_faults]
        if store:
            cases.append(({"perm_d": 0}, 15))
        # Both pages, including a straddling element and a nonzero vstart.
        for fault_page, base, fault_elem, tval, partial in (
            (0, 0x400FF4, 1, 0x400FF8, False),
            (1, 0x400FF4, 3, 0x401000, True),
            (1, 0x400FFA, 1, 0x401000, False),
        ):
            for leaf, cause in cases:
                res = await _uncached_case(
                    dut,
                    insn=insn,
                    base=base,
                    vl=4,
                    vstart=1,
                    eew_log2=2,
                    store=store,
                    translate=1,
                    page_map={0x400 + fault_page: {"ppn": 0x83000, **leaf}},
                )
                assert res["exc"] == (cause, tval, 1, fault_elem), (leaf, res)
                assert res["fault_latency"] == 1, (leaf, res["fault_latency"])
                assert not res["unc_beats"]
                assert bool(res["cached_descs"]) == partial
                if partial:
                    assert res["cached_descs"][0]["last"] == fault_elem - 1

        # U/S, SUM, MXR and D controls also exercise non-faulting responses.
        for leaf, user, sum_enabled, mxr, expected_cause in (
            ({"perm_u": 0}, 1, 0, 0, 15 if store else 13),
            ({"perm_u": 1}, 1, 0, 0, None),
            ({"perm_u": 1}, 0, 1, 0, None),
            ({"perm_r": 0, "perm_x": 1}, 0, 0, 0, None if store else 13),
            ({"perm_r": 0, "perm_x": 1}, 0, 0, 1, None),
            ({"perm_d": 0}, 0, 0, 0, 15 if store else None),
        ):
            res = await _uncached_case(
                dut,
                insn=insn,
                base=0x400000,
                vl=2,
                eew_log2=2,
                store=store,
                translate=1,
                eff_priv_u=user,
                sum_enabled=sum_enabled,
                mxr=mxr,
                page_map={0x400: {"ppn": 0x83000, **leaf}},
            )
            assert res["exc"] == (
                None if expected_cause is None else (expected_cause, 0x400000, 1, 0)
            )
            assert bool(res["cached_descs"]) == (expected_cause is None)
            assert not res["unc_beats"]
            if expected_cause is not None:
                assert res["fault_latency"] == 1


@cocotb.test()
async def test_uncached_all_forms_and_widths(dut: Any) -> None:
    """Every vector load/store form executes in element order on low BRAM and MMIO."""
    vlen = len(dut.i_vrf_read_data)
    vlenb = vlen // 8
    # 1. Unit-stride load & store to low BRAM across EEW 8/16/32/64 (span fallback).
    for eew_log2, width in ((0, 0), (1, 5), (2, 6), (3, 7)):
        eew = 1 << eew_log2
        vle = (1 << 25) | (10 << 15) | (width << 12) | (8 << 7) | 0x07
        vse = (1 << 25) | (10 << 15) | (width << 12) | (8 << 7) | 0x27
        res = await _uncached_case(
            dut,
            insn=vle,
            base=0x18000,
            vl=4,
            eew_log2=eew_log2,
            store=0,
            port_ready_mod=3,
            read_fn=lambda a, k: 0x88776655_44332211 ^ (k * 0x01010101_01010101),
        )
        assert res["exc"] is None and res["freed"] and res["vmt_range_writes"] == 0
        assert [b["addr"] for b in res["unc_beats"]] == [
            0x18000 + i * eew for i in range(4)
        ]
        assert all(b["size"] == eew_log2 for b in res["unc_beats"])
        assert len(res["vrf_writes"]) == 4 and res["dirty"] == 4

        pat = int.from_bytes(bytes(range(0x10, 0x10 + vlenb)), "little")
        res_s = await _uncached_case(
            dut,
            insn=vse,
            base=0x40000008,
            vl=3,
            eew_log2=eew_log2,
            store=1,
            port_ready_mod=3,
            store_vregs={8: pat},
        )
        assert res_s["exc"] is None and res_s["freed"] and res_s["dirty"] == 0
        assert [b["addr"] for b in res_s["unc_beats"]] == [
            0x40000008 + i * eew for i in range(3)
        ]
        # Verify sub-dword lane replication on MMIO (e.g. FIFO1 at 0x4000000C).
        if eew == 4:
            w1 = int.from_bytes(bytes(range(0x14, 0x18)), "little")
            assert res_s["unc_beats"][1]["addr"] == 0x4000000C
            assert res_s["unc_beats"][1]["wstrb"] == 0xF0
            assert res_s["unc_beats"][1]["wdata"] == ((w1 << 32) | w1)

    # 2. Whole-register vl1re32.v and vs1r.v on low BRAM.
    vl1re32 = (1 << 25) | (0x08 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    res_w = await _uncached_case(
        dut, insn=vl1re32, base=0x18040, vl=0, eew_log2=2, store=0
    )
    assert res_w["exc"] is None and len(res_w["unc_beats"]) == vlenb // 4
    vs1r = (1 << 25) | (0x08 << 20) | (10 << 15) | (0 << 12) | (8 << 7) | 0x27
    res_ws = await _uncached_case(
        dut, insn=vs1r, base=0x18041, vl=0, eew_log2=0, store=1
    )
    assert res_ws["exc"] is None and len(res_ws["unc_beats"]) == vlenb

    # Under vill, vl is zero. Whole-register transfers use the encoded EEW
    # and register count even at the last element. At and beyond the reserved
    # restart limit FROST completes without issuing a walk or data access.
    for nr, log2_bytes, store in ((1, 2, 0), (2, 0, 1), (4, 1, 0), (8, 3, 0)):
        size = 1 << log2_bytes
        evl = nr * vlenb // size
        width = (0, 5, 6, 7)[log2_bytes]
        # vl<n>re<eew>.v v8, (a0) or vs2r.v v8, (a0)
        insn = ((nr - 1) << 29) | 0x02850407 | (width << 12) | (store << 5)
        for start in (evl, evl + 1, evl - 1):
            empty = start >= evl
            res = await _uncached_case(
                dut,
                insn=insn,
                base=0x400000 if empty else 0x18000,
                vl=0,
                vill=True,
                vstart=start,
                eew_log2=log2_bytes,
                store=store,
                translate=int(empty),
            )
            where = (hex(insn), vlen, start, evl)
            assert not res["walks"] and not res["cached_descs"], where
            assert res["exc"] is None and res["freed"], where
            assert res["vl_trim"] is None, where
            beats = res["unc_beats"]
            writes = res["vrf_writes"]
            if empty:
                assert not beats and not writes and not res["dirty"], where
                continue
            assert len(beats) == 1 and beats[0]["size"] == log2_bytes, where
            assert beats[0]["addr"] == 0x18000 + nr * vlenb - size, where
            if not store:
                assert len(writes) == 1 and writes[0]["addr"] == 8 + nr - 1, where
                assert writes[0]["be"] == ((1 << size) - 1) << (vlenb - size), where

    # 3. Mask vlm.v and vsm.v on low BRAM.
    vlm = (1 << 25) | (0x0B << 20) | (10 << 15) | (0 << 12) | (8 << 7) | 0x07
    vsm = (1 << 25) | (0x0B << 20) | (10 << 15) | (0 << 12) | (8 << 7) | 0x27
    res_m = await _uncached_case(
        dut, insn=vlm, base=0x18003, vl=17, eew_log2=0, store=0
    )
    assert res_m["exc"] is None and len(res_m["unc_beats"]) == 3
    res_ms = await _uncached_case(
        dut, insn=vsm, base=0x18003, vl=17, eew_log2=0, store=1
    )
    assert res_ms["exc"] is None and len(res_ms["unc_beats"]) == 3

    # 4. Strided stride-0 read of a side-effecting device register (FIFO0) in exact order.
    vlse32 = (
        (2 << 26) | (1 << 25) | (11 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    )
    res_st = await _uncached_case(
        dut,
        insn=vlse32,
        base=0x40000008,
        stride=0,
        vl=4,
        eew_log2=2,
        store=0,
        read_fn=lambda a, k: 0xA0000000 + k,
    )
    assert (
        res_st["exc"] is None
        and [b["addr"] for b in res_st["unc_beats"]] == [0x40000008] * 4
    )
    assert len(res_st["vrf_writes"]) == 4

    # 5. Indexed ordered & unordered mixing cached DDR, low BRAM, and MMIO in one op.
    for ordered in (0, 1):
        vlxei = (
            ((3 if ordered else 1) << 26)
            | (1 << 25)
            | (16 << 20)
            | (10 << 15)
            | (7 << 12)
            | (8 << 7)
            | 0x07
        )
        res_ix = await _uncached_case(
            dut,
            insn=vlxei,
            base=0,
            vl=4,
            eew_log2=2,
            store=0,
            indices=[0x80001000, 0x00018010, 0x40000008, 0x80001004],
            ieew_log2=3,
        )
        assert res_ix["exc"] is None and res_ix["freed"]
        assert [d["first"] for d in res_ix["cached_descs"]] == [0, 3]
        assert [b["addr"] for b in res_ix["unc_beats"]] == [0x00018010, 0x40000008]

    # 6. Segment crossing Sv39 cached Page 0 -> uncached Page 1 (aligned).
    vlseg4 = (3 << 29) | (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    res_seg = await _uncached_case(
        dut,
        insn=vlseg4,
        base=0x400FF8,
        vl=1,
        eew_log2=2,
        store=0,
        translate=1,
        page_map={
            0x400: {"ppn": 0x83000},
            0x401: {"ppn": 0x00019},  # low BRAM
        },
    )
    assert res_seg["exc"] is None and res_seg["freed"]
    assert [d["vd"] for d in res_seg["cached_descs"]] == [8, 9]
    assert [b["addr"] for b in res_seg["unc_beats"]] == [0x19000, 0x19004]
    assert [w["addr"] for w in res_seg["vrf_writes"]] == [10, 11]


@cocotb.test()
async def test_sector_candidates_stay_exact_on_uncached(dut: Any) -> None:
    """Eligible FF and stride-two forms keep exact accesses on device/NC/IO pages."""
    common = (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    for insn, step in ((common | (16 << 20), 4), (common | (2 << 26) | (11 << 20), 8)):
        for base, translate, pbmt, pa in (
            (0x18000, 0, 0, 0x18000),
            (0x40000008, 0, 0, 0x40000008),
            (0x400000, 1, 1, ALIAS),
            (0x400000, 1, 2, ALIAS),
        ):
            for vstart in range(5):
                for mask in (0, 1, 5, 15):
                    res = await _uncached_case(
                        dut,
                        insn=insn,
                        base=base,
                        stride=step,
                        vl=4,
                        eew_log2=2,
                        store=0,
                        vstart=vstart,
                        mask=mask,
                        translate=translate,
                        page_map={0x400: {"ppn": ALIAS_PPN, "pbmt": pbmt}},
                        port_ready_mod=3,
                    )
                    elements = [e for e in range(vstart, 4) if mask >> e & 1]
                    assert res["exc"] is None and res["freed"]
                    assert res["cached_descs"] == []
                    assert [b["addr"] for b in res["unc_beats"]] == [
                        pa + e * step for e in elements
                    ]
                    assert all(b["size"] == 2 for b in res["unc_beats"])
                    assert len(res["vrf_writes"]) == len(elements)


@cocotb.test()
async def test_line_stride_read_routing(dut: Any) -> None:
    """Only cached reads of consecutive L2 lines can reach the VMU to train it."""
    # vlse32.v with four elements, one per line, including a stalled device port.
    insn = (2 << 26) | (1 << 25) | (11 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 7
    for base, pbmt, pa in (
        (0x80010000, 0, 0x80010000),
        (0x18000, 0, 0x18000),
        (0x40000008, 0, 0x40000008),
        (0x400000, 1, ALIAS),
        (0x400000, 2, ALIAS),
    ):
        res = await _uncached_case(
            dut,
            insn=insn,
            base=base,
            stride=64,
            vl=4,
            eew_log2=2,
            store=0,
            translate=int(bool(pbmt)),
            page_map={0x400: {"ppn": ALIAS_PPN, "pbmt": pbmt}},
            port_ready_mod=3,
        )
        assert res["exc"] is None and res["freed"]
        if pa == 0x80010000:
            assert len(res["cached_descs"]) == 4 and not res["unc_beats"]
        else:
            assert not res["cached_descs"]
            assert [(b["addr"], b["size"]) for b in res["unc_beats"]] == [
                (pa + 64 * i, 2) for i in range(4)
            ]


@cocotb.test()
async def test_checked_stride_to_svpbmt_io(dut: Any) -> None:
    """Finish a masked stride-eight sector before exact accesses to the IO page."""
    mask = 0b1010_1011  # Cached 0, 1, 3 then IO 5, 7.
    res = await _uncached_case(
        dut,
        insn=(2 << 26) | (11 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07,
        base=0x400FE0,
        stride=8,
        vl=8,
        vlmul=1,  # e32,m2 holds eight words even at VLEN 128.
        eew_log2=2,
        store=0,
        mask=mask,
        translate=1,
        page_map={0x400: {"ppn": 0x83000}, 0x401: {"ppn": ALIAS_PPN, "pbmt": 2}},
        port_ready_mod=11,
        read_fn=lambda addr, _: addr,
    )
    assert res["exc"] is None and res["freed"] and res["grant_stalls"] > 0
    assert res["events"] == [
        "desc",
        "cached_done",
        "unc",
        "write",
        "unc",
        "write",
        "publish",
        "complete",
        "retire",
    ]
    assert res["cached_descs"] == [
        dict(
            first=0,
            last=3,
            ppn0=0x83000,
            off=0xFE0,
            vd=8,
            sector=1,
            stride2=1,
            mask=mask,
        )
    ]
    assert [(b["addr"], b["size"]) for b in res["unc_beats"]] == [
        (ALIAS + 0x8, 2),
        (ALIAS + 0x18, 2),
    ]
    for i, wr in zip((5, 7), res["vrf_writes"], strict=True):
        reg, byte = divmod(i * 4, len(dut.i_vrf_read_data) // 8)
        assert wr["addr"] == 8 + reg and wr["be"] == 0xF << byte
        assert (wr["data"] >> (8 * byte)) & 0xFFFFFFFF == (
            ALIAS + (i - 4) * 8
        ) & 0xFFFFFFFF


@cocotb.test()
async def test_segment_beats_follow_their_page_type(dut: Any) -> None:
    """Give each field of a page-crossing segment the type of its own page."""
    # vlseg3e32.v and vsseg3e32.v. Field 0 of segment 0 ends one low BRAM page.
    # Its other fields and all of segment 1 are on the next page, which has a
    # different type.
    for store, opcode in ((0, 0x07), (1, 0x27)):
        insn = (2 << 29) | (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | opcode
        for first, second in ((0, 1), (1, 0), (0, 2), (2, 0), (1, 2)):
            res = await _uncached_case(
                dut,
                insn=insn,
                base=0x400FFC,
                vl=2,
                eew_log2=2,
                store=store,
                translate=1,
                page_map={
                    0x400: {"ppn": 0x00018, "pbmt": first},
                    0x401: {"ppn": 0x0001A, "pbmt": second},
                },
            )
            where = (store, first, second)
            assert res["exc"] is None and res["freed"], (where, res["exc"])
            assert [(b["addr"], b["size"], b["pbmt"]) for b in res["unc_beats"]] == [
                (0x18FFC, 2, int(first != 0)),
                *((0x1A000 + 4 * i, 2, int(second != 0)) for i in range(5)),
            ], where


@cocotb.test()
async def test_shared_frame_pages_keep_their_own_type(dut: Any) -> None:
    """Give each field its own page's type when two pages map one frame."""
    # vlseg3e32.v and vsseg3e32.v. Field 0 of segment 0 ends a PMA page, and the
    # other five fields are on the next page, which is NC. Both pages map frame
    # 0x18, so a beat's physical page does not give its type.
    for store, opcode in ((0, 0x07), (1, 0x27)):
        insn = (2 << 29) | (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | opcode
        res = await _uncached_case(
            dut,
            insn=insn,
            base=0x400FFC,
            vl=2,
            eew_log2=2,
            store=store,
            translate=1,
            page_map={0x400: {"ppn": 0x00018}, 0x401: {"ppn": 0x00018, "pbmt": 1}},
        )
        assert res["exc"] is None and res["freed"], (store, res["exc"])
        assert [(b["addr"], b["pbmt"]) for b in res["unc_beats"]] == [
            (0x18FFC, 0),
            *((0x18000 + 4 * i, 1) for i in range(5)),
        ], store


@cocotb.test()
async def test_superpage_beats_take_the_leaf_type(dut: Any) -> None:
    """Type a beat by its superpage leaf, at an offset into the superpage."""
    # vle32.v and vse32.v of one word, 0x18000 bytes into a 2 MiB and then a
    # 1 GiB leaf with frame 0, so the beat's frame is not the leaf's. The leaf
    # is NC, then PMA as the control.
    for store, opcode in ((0, 0x07), (1, 0x27)):
        insn = (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | opcode
        for level, base in ((1, 0x418000), (2, 0x40018000)):
            for pbmt in (1, 0):
                res = await _uncached_case(
                    dut,
                    insn=insn,
                    base=base,
                    vl=1,
                    eew_log2=2,
                    store=store,
                    translate=1,
                    page_map={base >> 12: {"ppn": 0, "level": level, "pbmt": pbmt}},
                )
                where = (store, level, pbmt)
                assert res["exc"] is None and res["freed"], (where, res["exc"])
                assert [(b["addr"], b["pbmt"]) for b in res["unc_beats"]] == [
                    (0x18000, pbmt)
                ], where


@cocotb.test()
async def test_segment_device_replay(dut: Any) -> None:
    """Distinguish a failed precheck from an error after a device transfer."""
    store_word = 0x22056427  # vsseg2e32.v v8,(a0)
    ff_word = 0x23056407  # vlseg2e32ff.v v8,(a0)
    for store, word in ((1, store_word), (0, ff_word)):
        # Field zero maps to a device. A walk fault or missing permission
        # on field one must prevent even the first device request.
        for denied in (
            {"fault_kind": 2},
            {"perm_w": 0} if store else {"perm_r": 0, "perm_w": 0, "perm_x": 1},
        ):
            run = await _uncached_case(
                dut,
                insn=word,
                base=0x400FFC,
                vl=1,
                eew_log2=2,
                store=store,
                translate=1,
                page_map={0x400: {"ppn": 0x40024}, 0x401: {"ppn": 0x40025, **denied}},
            )
            assert not run["unc_beats"] and not run["cached_descs"], run
            assert run["walks"] == [0x400, 0x401]
            assert run["exc"] == (15 if store else 13, 0x401000, 1, 0), run

        # Both fields have the same alignment. Only the second touches
        # a device page here. The first, cached field must also stay idle.
        run = await _uncached_case(
            dut,
            insn=word,
            base=0x400FFA,
            vl=1,
            eew_log2=2,
            store=store,
            translate=1,
            page_map={0x400: {"ppn": 0x83000}, 0x401: {"ppn": 0x40024}},
        )
        assert not run["unc_beats"] and not run["cached_descs"], run
        assert run["walks"] == [0x400, 0x401]
        assert run["exc"] == (6 if store else 4, 0x400FFA, 1, 0), run

    # Model an external AXI4-Lite FIFO followed by a register that fails
    # once. Each invocation starts from the supplied architectural state.
    # An accepted field remains observable across those invocations.
    fifo = 0x40024008

    async def push(start: int, error: int | None) -> dict[str, Any]:
        return await _uncached_case(
            dut,
            insn=store_word,
            base=fifo,
            vl=1,
            vstart=start,
            eew_log2=2,
            store=1,
            store_vregs={8: 0x11223344, 9: 0x55667788},
            bus_err_beat=error,
        )

    first = await push(0, 1)
    assert first["exc"] == (7, fifo + 4, 1, 0), first
    retry = await push(first["exc"][3], None)
    assert retry["exc"] is None and retry["freed"], retry
    for attempt in (first, retry):
        beats = attempt["unc_beats"]
        assert [b["addr"] for b in beats] == [fifo, fifo + 4]
        assert beats[0]["wstrb"] == 0x0F
        assert beats[0]["wdata"] & 0xFFFFFFFF == 0x11223344

    # Segment one pops the FIFO before the next field returns an error.
    # Continuing from the trimmed length reads the same address again.
    popped: list[int] = []

    def read(addr: int, _beat: int) -> int:
        if addr == fifo:
            popped.append(addr)
            return len(popped)
        return 0

    ff = await _uncached_case(
        dut,
        insn=ff_word,
        base=fifo - 8,
        vl=2,
        eew_log2=2,
        store=0,
        bus_err_beat=3,
        read_fn=read,
    )
    assert ff["exc"] is None and ff["vl_trim"] == 1 and ff["freed"], ff
    assert popped == [fifo]
    rest = await _uncached_case(
        dut,
        insn=ff_word,
        base=fifo - 8 + 8 * ff["vl_trim"],
        vl=2 - ff["vl_trim"],
        eew_log2=2,
        store=0,
        read_fn=read,
    )
    assert rest["exc"] is None and rest["vl_trim"] is None and rest["freed"], rest
    assert popped == [fifo, fifo]


@cocotb.test()
async def test_uncached_faults_svpbmt_and_irq(dut: Any) -> None:
    """Alignment, PMA, Svpbmt, bus-error, FoF trim, and mid-run IRQ on uncached ops."""
    vle32 = (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    vse32 = (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | 0x27
    vle32ff = (1 << 25) | (0x10 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07

    # 1. Misaligned low BRAM & MMIO raise cause 4 / 6 with zero uncached beats.
    for insn, st, want_cause in ((vle32, 0, 4), (vse32, 1, 6)):
        for addr in (0x18002, 0x4000000A):
            res = await _uncached_case(
                dut, insn=insn, base=addr, vl=4, eew_log2=2, store=st
            )
            assert res["unc_beats"] == []
            assert res["exc"] == (want_cause, addr, 1, 0), res["exc"]

    # 2. Bare access to unmapped PA and to Svpbmt alias window -> access fault (5/7).
    for addr in (0x00040000, 0x40040000, DDR_LIMIT):
        res = await _uncached_case(
            dut, insn=vle32, base=addr, vl=2, eew_log2=2, store=0
        )
        assert res["unc_beats"] == []
        assert res["exc"] == (5, addr, 1, 0), res["exc"]

    # 3. Svpbmt NC DDR alias: aligned succeeds on uncached port; misaligned -> access fault (5);
    #    U-mode permission failure -> page fault (13).
    alias_map = {0x400: {"ppn": ALIAS_PPN, "pbmt": 1, "perm_u": 0}}
    res_nc = await _uncached_case(
        dut,
        insn=vle32,
        base=0x400000,
        vl=2,
        eew_log2=2,
        store=0,
        translate=1,
        page_map=alias_map,
    )
    assert res_nc["exc"] is None and [b["addr"] for b in res_nc["unc_beats"]] == [
        ALIAS,
        ALIAS + 0x4,
    ]
    res_nc_ma = await _uncached_case(
        dut,
        insn=vle32,
        base=0x400002,
        vl=2,
        eew_log2=2,
        store=0,
        translate=1,
        page_map=alias_map,
    )
    assert res_nc_ma["unc_beats"] == [] and res_nc_ma["exc"] == (5, 0x400002, 1, 0)
    res_nc_perm = await _uncached_case(
        dut,
        insn=vle32,
        base=0x400000,
        vl=2,
        eew_log2=2,
        store=0,
        translate=1,
        eff_priv_u=1,
        page_map=alias_map,
    )
    assert res_nc_perm["unc_beats"] == [] and res_nc_perm["exc"] == (13, 0x400000, 1, 0)

    # 4. Mixed cached Page 0 -> uncached Page 1 misaligned straddle:
    #    Page-0 elements complete via VMU, straddling element 2 traps cause 4 with vstart=2.
    res_mix = await _uncached_case(
        dut,
        insn=vle32,
        base=0x400FF6,
        vl=4,
        eew_log2=2,
        store=0,
        translate=1,
        page_map={0x400: {"ppn": 0x83000}, 0x401: {"ppn": 0x00018}},
    )
    assert [d["first"] for d in res_mix["cached_descs"]] == [0, 1]
    assert res_mix["unc_beats"] == []
    assert res_mix["exc"] == (4, 0x400FFE, 1, 2), res_mix["exc"]

    # Alignment rejects the whole segment before the first transfer.
    # Check the segment base even when the crossing field comes later.
    # Only an access fault on the alias reports the second page here.
    cached, bram = {"ppn": 0x83000}, {"ppn": 0x00018}
    for st, opcode in enumerate((0x07, 0x27)):
        for log, fields, crossing, offset, start in (
            (1, 8, 7, 1, 1),
            (2, 2, 1, 2, 0),
            (2, 3, 0, 3, 0),
            (3, 4, 2, 5, 1),
        ):
            insn = (
                ((fields - 1) << 29)
                | (1 << 25)
                | (10 << 15)
                | ((4 + log) << 12)
                | (8 << 7)
                | opcode
            )
            field = 0x401000 - offset
            segment = field - (crossing << log)
            for page0, page1, cause, tval in (
                (cached, bram, 4 + 2 * st, segment),
                (bram, cached, 4 + 2 * st, segment),
                (cached, alias_map[0x400], 5 + 2 * st, 0x401000),
            ):
                split = await _uncached_case(
                    dut,
                    insn=insn,
                    base=segment - ((start * fields) << log),
                    vl=start + 1,
                    vstart=start,
                    eew_log2=log,
                    store=st,
                    translate=1,
                    page_map={0x400: page0, 0x401: page1},
                )
                assert not split["cached_descs"] and not split["unc_beats"]
                assert not split["vrf_writes"]
                assert split["exc"] == (cause, tval, 1, start), split["exc"]

    # 5. Bus error on uncached element 1: precise load/store access fault, no VRF write;
    #    and FoF trims vl=1 without trapping.
    res_lerr = await _uncached_case(
        dut, insn=vle32, base=0x40000008, vl=3, eew_log2=2, store=0, bus_err_beat=1
    )
    assert len(res_lerr["unc_beats"]) == 2 and len(res_lerr["vrf_writes"]) == 1
    assert res_lerr["exc"] == (5, 0x4000000C, 1, 1), res_lerr["exc"]
    res_serr = await _uncached_case(
        dut, insn=vse32, base=0x40000008, vl=3, eew_log2=2, store=1, bus_err_beat=1
    )
    assert len(res_serr["unc_beats"]) == 2
    assert res_serr["exc"] == (7, 0x4000000C, 1, 1), res_serr["exc"]
    res_fof = await _uncached_case(
        dut, insn=vle32ff, base=0x40000008, vl=4, eew_log2=2, store=0, bus_err_beat=2
    )
    assert res_fof["exc"] is None and res_fof["vl_trim"] == 2
    assert len(res_fof["unc_beats"]) == 3 and len(res_fof["vrf_writes"]) == 2

    # 6. Mid-run interrupt on uncached unit-stride (span fallback) and segment:
    #    flush and withdraw, checking exact vstart == last_beat_elem + 1.
    res_irq_stop = await _uncached_case(
        dut,
        insn=vle32,
        base=0x40000008,
        vl=4,
        eew_log2=2,
        store=0,
        port_ready_mod=3,
        irq_at_beat=2,
    )
    assert res_irq_stop["irq_boundary_seen"] is not None
    assert len(res_irq_stop["unc_beats"]) == 2 and len(res_irq_stop["vrf_writes"]) == 2
    vlseg2 = (1 << 29) | (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    res_irq_seg = await _uncached_case(
        dut,
        insn=vlseg2,
        base=0x40000008,
        vl=3,
        eew_log2=2,
        store=0,
        port_ready_mod=3,
        irq_at_beat=1,
    )
    assert res_irq_seg["irq_boundary_seen"] is not None
    assert len(res_irq_seg["unc_beats"]) == 2 and len(res_irq_seg["vrf_writes"]) == 2
    res_irq_res = await _uncached_case(
        dut,
        insn=vle32,
        base=0x40000008,
        vl=4,
        eew_log2=2,
        store=0,
        irq_at_beat=2,
        irq_withdraw_cycles=15,
    )
    assert res_irq_res["exc"] is None and res_irq_res["freed"]
    assert len(res_irq_res["unc_beats"]) == 4 and len(res_irq_res["vrf_writes"]) == 4


def _reuse_entries(dut: Any) -> list[tuple[int, int, int] | None]:
    """Read (page, normalized frame, load/store rights) for each live entry."""
    table = dut.u_page_reuse

    def item(port: Any, index: int) -> int:
        width = len(port) // 4
        return (int(port.value) >> (width * index)) & ((1 << width) - 1)

    return [
        (item(table.o_vpn, i), item(table.o_frame, i), item(table.o_permission, i))
        if item(table.o_valid, i)
        else None
        for i in range(4)
    ]


@cocotb.test()
async def test_reuse_fills_normalized_pages(dut: Any) -> None:
    """Successful cached walks fill normalized 4 KiB pages; NC and EVAL leaves never do."""
    # vlse32.v v8, (x10), x11: one element on each of pages 0x400..0x403. Pages
    # 0x400, 0x401 and 0x403 are one 2 MiB leaf, whose 4 KiB frames differ;
    # page 0x402 is an Svpbmt NC alias evaluated in HM_WALK_EVAL_P0.
    vlse32 = (
        (2 << 26) | (1 << 25) | (11 << 20) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
    )
    super_leaf = {"ppn": 0x83200, "level": 1}
    page_map = {
        0x400: super_leaf,
        0x401: super_leaf,
        0x402: {"ppn": ALIAS_PPN, "pbmt": 1},
        0x403: super_leaf,
    }
    seen: dict[int, int] = {}

    def observe(cycle: int) -> None:
        for entry in _reuse_entries(dut):
            if entry is None:
                continue
            vpn, ppn, permission = entry
            assert permission == 3, (cycle, entry)
            assert seen.setdefault(vpn, ppn) == ppn, (cycle, entry, seen)

    res = await _uncached_case(
        dut,
        insn=vlse32,
        base=0x400FF0,
        stride=0x1000,
        vl=4,
        eew_log2=2,
        store=0,
        translate=1,
        page_map=page_map,
        observe=observe,
    )
    assert res["exc"] is None and res["freed"], res
    assert [d["ppn0"] for d in res["cached_descs"]] == [0x83200, 0x83201, 0x83203]
    assert [b["addr"] for b in res["unc_beats"]] == [ALIAS + 0xFF0]
    assert seen == {0x400: 0x83200, 0x401: 0x83201, 0x403: 0x83203}, seen
    assert _reuse_entries(dut) == [
        (0x400, 0x83200, 3),
        (0x401, 0x83201, 3),
        (0x403, 0x83203, 3),
        None,
    ]


# hm_state_e values the reuse races aim at
_CHECK_P0, _WALK_WAIT_P0, _CHECK_P1, _WALK_WAIT_P1, _RUN_ARM = 11, 13, 14, 16, 34
_WALK_REQ_P1, _WALK_EVAL_P0, _WALK_EVAL_P1 = 15, 47, 48


@cocotb.test()
async def test_reuse_walk_patterns(dut: Any) -> None:
    """Every index width, one through five pages walk exactly as the table predicts."""
    vlen = len(dut.i_vrf_read_data)
    for store in (0, 1):
        # One page: only the first element walks. With STRIDE_SPAN a full
        # mask keeps the load a run.
        masked = not store and vector_option(dut, "STRIDE_SPAN")
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400100,
            stride=8,
            vl=min(vlen // 32, 8),
            mask=0xFF if masked else None,
        )
        for ieew_log2, width in ((0, 1), (1, 2), (2, 4), (3, 8)):
            mask = (1 << (8 * width)) - 1
            # Two pages alternating: both stay in the table.
            await _strided_case(
                dut,
                store=store,
                eew_log2=2,
                base=0x400000,
                vl=6,
                indices=[
                    (0x010 + 0x1000 * (i % 2) * (width > 1)) & mask for i in range(6)
                ],
                ieew_log2=ieew_log2,
            )
            # Three pages in turn share the first three translations.
            if width > 1:
                await _strided_case(
                    dut,
                    store=store,
                    eew_log2=2,
                    base=0x400000,
                    vl=6,
                    indices=[(0x020 + 0x1000 * (i % 3)) & mask for i in range(6)],
                    ieew_log2=ieew_log2,
                )
        # Page 0 of element 2 evicts the entry its page 1 needs; page 1 uses
        # the copy it looked up as page 0 resolved. The next case interleaves
        # repeated hits on a hot page with walks on surrounding pages.
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x3FF000,
            vl=4,
            indices=[0x1FFE, 0x3FFE, 0x0FFE, 0x1FF0],
            ieew_log2=2,
        )
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400000,
            vl=8,
            indices=[0x10, 0x1010, 0x20, 0x2010, 0x30, 0x3010, 0x40, 0x1020],
            ieew_log2=2,
        )
        # Segments of two 32-bit fields straddling pages, strided.
        await _strided_case(
            dut, store=store, eew_log2=2, base=0x400FF8, stride=0x10, vl=4, nf=2
        )


@cocotb.test()
async def test_reuse_superpages_and_canonical(dut: Any) -> None:
    """Superpage frames are per 4 KiB page; canonicality is checked before any hit."""
    # A 2 MiB leaf: each 4 KiB page of it walks once and gets its own frame.
    super_leaf = {"ppn": 0x83200, "level": 1, "perm_r": 1, "perm_w": 1, "perm_d": 1}
    for store in (0, 1):
        await _strided_case(
            dut,
            store=store,
            eew_log2=2,
            base=0x400FF0,
            stride=0x808,
            vl=6,
            leaf_of=lambda vpn: super_leaf,
        )
    # vluxei64 with x10 = 0: element 0 maps page 0x4000000 (canonical, at the
    # top of the address space). Element 1's second page, 0x40_0000_0000, has
    # the same 27-bit page number but is noncanonical: a page fault on page 1,
    # with xtval its base, even though the table holds the number.
    high = (1 << 64) - (1 << 38)
    for store in (0, 1):
        await _strided_case(
            dut,
            store=store,
            eew_log2=3,
            base=0,
            vl=2,
            indices=[high + 0x10, 0x3F_FFFF_FFFC],
            ieew_log2=3,
            vlmul=1,
        )
        # A noncanonical first page with a page number in the table faults
        # on page 0.
        await _strided_case(
            dut,
            store=store,
            eew_log2=3,
            base=0,
            vl=2,
            indices=[high + 0x10, 0x40_0000_0010],
            ieew_log2=3,
            vlmul=1,
        )


@cocotb.test()
async def test_reuse_invalidation_races(dut: Any) -> None:
    """Invalidation at each phase discards reused and checked verdicts before admission."""
    races = {
        # Page 0's check holding a hit: the hit is dropped and page 0 walks.
        "check_p0_hit": lambda st, d: (
            st == _CHECK_P0 and int(d.u_page_reuse.res_hit_q.value) & 1
        ),
        # Page 0's walk in flight: the walk is discarded and reissued.
        "wait_p0": lambda st, d: st == _WALK_WAIT_P0,
        # After page 0 took a hit: both pages walk again.
        "check_p1": lambda st, d: st == _CHECK_P1,
        "request_p1": lambda st, d: st == _WALK_REQ_P1,
        "wait_p1": lambda st, d: st == _WALK_WAIT_P1,
        # Before the element arms.
        "arm": lambda st, d: st == _RUN_ARM and int(d.run_started_q.value),
    }
    for name, race in races.items():
        for store in (0, 1):
            seen: list[int] = []

            def when(
                cycle: int, d: Any, race: Any = race, seen: list[int] = seen
            ) -> bool:
                if len(seen) < 2 and race(int(d.state_q.value), d):
                    seen.append(cycle)
                    return True
                return False

            # Elements straddle pages 0x400/0x401 and 0x401/0x402 and reuse
            # 0x401; every launch checks its frames and that its pages were
            # answered since the last invalidation.
            walks = await _strided_case(
                dut,
                store=store,
                eew_log2=2,
                base=0x400FFE,
                stride=0x800,
                vl=4,
                invalidate_when=when,
            )
            assert seen, f"race {name} never occurred"
            if name == "request_p1":
                # Cancel each of the first two second-page requests before
                # acceptance. Each retry must recheck the first page before
                # asking for the second, even if both frames are unchanged.
                assert len(seen) == 2
                assert walks[:4] == [0x400, 0x400, 0x400, 0x401], walks


# Ssnpm pointer masking: pm_mode 2 ignores the top 7 address bits (PMLEN 7) and
# pm_mode 3 the top 16. The bench tags every pointer in those bits, so a head
# that used an unmasked address would translate, classify or report the tag.
PM_TAGS = {2: (7, 0x5A), 3: (16, 0xBEEF)}
M64 = (1 << 64) - 1
VPN_MASK = (1 << 27) - 1
VLE32 = (1 << 25) | (10 << 15) | (6 << 12) | (8 << 7) | 0x07
VSE32 = VLE32 | 0x20
VLE32FF = VLE32 | (0x10 << 20)
VLSE32 = VLE32 | (2 << 26) | (11 << 20)
VLSEG3E32 = VLE32 | (2 << 29)


@cocotb.test()
async def test_invalidate_during_leaf_check(dut: Any) -> None:
    """A mapping change during PMA evaluation discards every stale frame."""
    for split, span in ((False, False), (True, False), (True, True)):
        pages = {0x400: {"ppn": 0x83000}, 0x401: {"ppn": 0x18}}
        if not split:
            pages[0x400] = {"ppn": 0x18}
        target = _WALK_EVAL_P1 if split else _WALK_EVAL_P0
        invalidated = False

        def remap(_cycle: int) -> None:
            nonlocal invalidated
            pulse = not invalidated and int(dut.state_q.value) == target
            if pulse:
                invalidated = True
                # A span retries just the second walk. A run repeats both.
                if not span:
                    pages[0x400] = {"ppn": 0x84000}
                pages[0x401] = {"ppn": 0x85000}
            put(dut, tlb_invalidate=int(pulse))

        result = await _uncached_case(
            dut,
            insn=VLE32 if span else VLSE32,
            base=0x400FFE if split else 0x400100,
            stride=12,
            vl=1,
            eew_log2=2,
            store=0,
            translate=1,
            page_map=pages,
            observe=remap,
        )
        assert invalidated and result["exc"] is None, result
        # A regular span hands its range to the VMU. A completed run
        # releases its own VMT entry at retirement.
        assert result["vmt_range_writes"] == int(span)
        assert result["freed"] == (not span)
        retry = [0x400, 0x401] if split else [0x400]
        assert result["walks"] == ([0x400, 0x401, 0x401] if span else retry * 2)
        assert result["unc_beats"] == []
        assert [d["ppn0"] for d in result["cached_descs"]] == [
            0x83000 if span else 0x84000
        ]
        if split:
            assert result["desc_ppn1"] == [0x85000]


@cocotb.test()
async def test_segment_switches_ports_within_element(dut: Any) -> None:
    """A page crossing can change the port between fields of one element."""
    for store in (0, 1):
        for frames in ((0x18, 0x83000), (0x83000, 0x18), None):
            # The Bare case crosses between two consecutive uncached pages.
            result = await _uncached_case(
                dut,
                insn=VLSEG3E32 | (store << 5),
                base=0x400FFC if frames else 0x18FFC,
                vl=1,
                eew_log2=2,
                store=store,
                translate=int(frames is not None),
                page_map=(
                    {0x400: {"ppn": frames[0]}, 0x401: {"ppn": frames[1]}}
                    if frames
                    else None
                ),
                port_ready_mod=5,
            )
            assert result["exc"] is None and result["freed"], result
            cached = ["desc", "cached_done"]
            uncached = ["unc"] if store else ["unc", "write"]
            first, second = frames or (0x18, 0x19)
            expected_events = []
            descriptors = []
            beats = []
            for field, ppn, off in ((8, first, 0xFFC), (9, second, 0), (10, second, 4)):
                if ppn == 0x83000:
                    expected_events.extend(cached)
                    descriptors.append((field, ppn, off))
                else:
                    expected_events.extend(uncached)
                    beats.append((ppn << 12) + off)
            assert result["events"] == expected_events + ["publish", "complete"] + (
                [] if store else ["retire"]
            )
            assert [
                (d["vd"], d["ppn0"], d["off"]) for d in result["cached_descs"]
            ] == descriptors
            assert [b["addr"] for b in result["unc_beats"]] == beats


@cocotb.test()
async def test_straddle_fault_priority_and_trim(dut: Any) -> None:
    """Report the second page for an alias or a hole, and trim a later FoF fault."""
    # Two words finish on the first page. Word 2 straddles the boundary.
    for leaf in ({"ppn": ALIAS_PPN, "pbmt": 1}, {"ppn": 0x40}):
        for insn in (VLE32, VSE32, VLE32FF):
            store = int(insn == VSE32)
            result = await _uncached_case(
                dut,
                insn=insn,
                base=0x400FF6,
                vl=4,
                eew_log2=2,
                store=store,
                translate=1,
                page_map={0x400: {"ppn": 0x83000}, 0x401: leaf},
            )
            assert result["unc_beats"] == [] and result["vrf_writes"] == []
            if insn == VLE32FF:
                assert result["exc"] is None and result["vl_trim"] == 2, result
                assert result["freed"]
            else:
                assert result["exc"] == (7 if store else 5, 0x401000, 1, 2), result
            assert [(d["first"], d["last"]) for d in result["cached_descs"]] == (
                [(0, 1)]
                if leaf["ppn"] == 0x40 and insn != VLE32FF
                else [(0, 0), (1, 1)]
            ), result

    # With no complete word on page zero there is no prefix to issue.
    result = await _uncached_case(
        dut,
        insn=VLE32,
        base=0x400FFE,
        vl=2,
        eew_log2=2,
        store=0,
        translate=1,
        page_map={0x400: {"ppn": 0x83000}, 0x401: {"ppn": 0x40}},
    )
    assert result["exc"] == (5, 0x401000, 1, 0), result
    assert result["unc_beats"] == [] and result["cached_descs"] == []
    assert result["vmt_range_writes"] == 0


@cocotb.test()
async def test_first_active_fof_fault_at_restart(dut: Any) -> None:
    """At nonzero vstart even the first active fault trims without issuing a beat."""
    for base, pages in (
        (0x18002, None),
        (0x400002, {0x400: {"ppn": 0x18}}),
        (0x400000, {0x400: {"ppn": 0x40}}),
        (0x400FFA, {0x400: {"ppn": 0x83000}, 0x401: {"ppn": 0x40}}),
        (DDR_LIMIT - 6, None),
        ((1 << 38) - 6, {(1 << 26) - 1: {"ppn": 0x83000}}),
    ):
        result = await _uncached_case(
            dut,
            insn=VLE32FF,
            base=base,
            vl=3,
            vstart=1,
            eew_log2=2,
            store=0,
            translate=int(pages is not None),
            page_map=pages,
        )
        assert result["exc"] is None and result["vl_trim"] == 1, (hex(base), result)
        assert result["freed"] and result["vrf_writes"] == []
        assert result["cached_descs"] == [] and result["unc_beats"] == []


def _tagged(address: int, pm_mode: int) -> int:
    """Return address with pm_mode's tag in the top PMLEN bits; kept bits stay."""
    pmlen, tag = PM_TAGS[pm_mode]
    return (tag << (64 - pmlen)) | (address & ((1 << (64 - pmlen)) - 1))


def _seg_fields(dut: Any, seg: int) -> tuple[int, int, int, int]:
    """Split a packed vmt_seg_t into (valid, ppn, first sector, last sector)."""
    width = len(dut.o_vmt_range_seg0)
    return (
        seg >> (width - 1),
        (seg >> 14) & ((1 << (width - 15)) - 1),
        (seg >> 7) & 0x7F,
        seg & 0x7F,
    )


async def _span_case(
    dut: Any,
    name: str,
    *,
    pm_mode: int,
    store: int,
    translate: int,
    raw: int,
    leaves: dict[int, dict[str, int]] | None = None,
    walks: list[int],
    exc: tuple[str, int, int] | None,
    descs: list[tuple[int, int, int, int]],
    ppn1: int | None = None,
    segs: list[tuple[int, int | None]],
) -> None:
    """Run a tagged vle32.v or vse32.v in U mode and check every translated output.

    raw is the untagged address whose kept bits the tag leaves in place. exc is
    None or (kind, xtval, vstart) with kind page or access; descs lists the
    launched (first, last, ppn0, offset); segs lists the VMT ranges written as
    (segment 0 ppn, segment 1 ppn or None for an unused second segment).
    """
    ptr = _tagged(raw, pm_mode)
    res = await _uncached_case(
        dut,
        insn=VSE32 if store else VLE32,
        base=ptr,
        vl=4,
        eew_log2=2,
        store=store,
        translate=translate,
        eff_priv_u=1,
        pm_mode=pm_mode,
        page_map=leaves,
    )
    where = (name, pm_mode, store, hex(ptr))
    assert res["walks"] == walks, (where, [hex(w) for w in res["walks"]])
    if exc is None:
        assert res["exc"] is None, (where, res["exc"])
    else:
        kind, tval, vstart = exc
        cause = {"page": 13, "access": 5}[kind] + 2 * store
        assert res["exc"] == (cause, tval, 1, vstart), (
            where,
            res["exc"],
            (cause, hex(tval), 1, vstart),
        )
    got = [(d["first"], d["last"], d["ppn0"], d["off"]) for d in res["cached_descs"]]
    assert got == descs, (where, got, descs)
    if ppn1 is not None:
        assert res["desc_ppn1"] == [ppn1], (where, res["desc_ppn1"], ppn1)
    assert len(res["vmt_segs"]) == len(segs), (where, res["vmt_segs"])
    for (seg0, seg1), (want0, want1) in zip(res["vmt_segs"], segs, strict=True):
        f0, f1 = _seg_fields(dut, seg0), _seg_fields(dut, seg1)
        assert f0[0] == 1 and f0[1] == want0, (where, f0, hex(want0))
        assert f1[0] == int(want1 is not None), (where, f1)
        if want1 is not None:
            assert f1[1] == want1 and f1[2] == 0, (where, f1, hex(want1))
    assert not res["unc_beats"] and not res["vrf_writes"], where


@cocotb.test()
async def test_unit_stride_pm_span_and_straddle(dut: Any) -> None:
    """Tagged U-mode unit-stride spans split, translate and fault at masked addresses."""
    for pm_mode, (pmlen, _) in PM_TAGS.items():
        sign = 1 << (63 - pmlen)
        for store in (0, 1):
            # Sv39, both halves: the kept sign bit extends over the tag, so
            # the low-half and upper-half pointers reach the same pages.
            for half, va in (("lo", 0x400000), ("up", 0xFFFFFFFFC0400000)):
                a = (va >> 12) & VPN_MASK
                b = (a + 1) & VPN_MASK
                invalid = {"fault_kind": 2, "perm_u": 1}
                supervisor = {"ppn": _ppn_of(b), "perm_u": 0}
                assert _pm_transform(_tagged(va + 0xFF4, pm_mode), pm_mode, 1) == (
                    va + 0xFF4
                ), "tag strip"
                common: dict[str, Any] = {
                    "pm_mode": pm_mode,
                    "store": store,
                    "translate": 1,
                }
                # (a) One page: translated through the masked page number.
                await _span_case(
                    dut,
                    f"{half} single page",
                    **common,
                    raw=va + 0x100,
                    walks=[a],
                    exc=None,
                    descs=[(0, 3, _ppn_of(a), 0x100)],
                    segs=[(_ppn_of(a), None)],
                )
                # (b) Two pages and both succeed: both frames reach the
                # descriptor and both VMT segments.
                await _span_case(
                    dut,
                    f"{half} straddle",
                    **common,
                    raw=va + 0xFF4,
                    walks=[a, b],
                    exc=None,
                    descs=[(0, 3, _ppn_of(a), 0xFF4)],
                    ppn1=_ppn_of(b),
                    segs=[(_ppn_of(a), _ppn_of(b))],
                )
                # Page 0 succeeds and page 1 faults on element 3: elements
                # 0..2 launch alone and xtval is the masked element address.
                await _span_case(
                    dut,
                    f"{half} page 1 invalid",
                    **common,
                    raw=va + 0xFF4,
                    leaves={b: invalid},
                    walks=[a, b],
                    exc=("page", va + 0x1000, 3),
                    descs=[(0, 2, _ppn_of(a), 0xFF4)],
                    segs=[(_ppn_of(a), None)],
                )
                # Element 1 straddles the boundary: xtval is the page base.
                await _span_case(
                    dut,
                    f"{half} page 1 supervisor-only, straddling element",
                    **common,
                    raw=va + 0xFFA,
                    leaves={b: supervisor},
                    walks=[a, b],
                    exc=("page", va + 0x1000, 1),
                    descs=[(0, 0, _ppn_of(a), 0xFFA)],
                    segs=[(_ppn_of(a), None)],
                )
                if store:
                    continue
                # No element is wholly on page 0: no partial launch, and
                # the first page-1 element is the one that straddles.
                await _span_case(
                    dut,
                    f"{half} page 1 invalid, no partial",
                    **common,
                    raw=va + 0xFFE,
                    leaves={b: invalid},
                    walks=[a, b],
                    exc=("page", va + 0x1000, 0),
                    descs=[],
                    segs=[],
                )
                await _span_case(
                    dut,
                    f"{half} page 0 invalid",
                    **common,
                    raw=va + 0xFF4,
                    leaves={a: invalid},
                    walks=[a],
                    exc=("page", va + 0xFF4, 0),
                    descs=[],
                    segs=[],
                )
            # (c) Pointers whose unmasked bits are not a canonical Sv39 address
            # fault with the transformed address, before any walk.
            nonc = [
                ("bit 41", 1 << 41),
                ("kept sign bit", sign),
                ("bits 47:39", 0x1FF << 39),
            ]
            if pm_mode == 2:
                nonc.append(("bits 56:48", 0x1FF << 48))
            for label, bits in nonc[:1] if store else nonc:
                raw = bits | 0x400100
                want = _pm_transform(_tagged(raw, pm_mode), pm_mode, 1)
                await _span_case(
                    dut,
                    f"non-canonical {label}",
                    pm_mode=pm_mode,
                    store=store,
                    translate=1,
                    raw=raw,
                    walks=[],
                    exc=("page", want, 0),
                    descs=[],
                    segs=[],
                )
            if store:
                continue
            # Bare: no translation; the tag is zero-extended away and the
            # masked address picks cached DDR or a fault.
            common = {
                "pm_mode": pm_mode,
                "store": store,
                "translate": 0,
                "walks": [],
            }
            await _span_case(
                dut,
                "bare single page",
                **common,
                raw=0x83000100,
                exc=None,
                descs=[(0, 3, 0x83000, 0x100)],
                segs=[(0x83000, None)],
            )
            await _span_case(
                dut,
                "bare straddle",
                **common,
                raw=0x83000FF4,
                exc=None,
                descs=[(0, 3, 0x83000, 0xFF4)],
                ppn1=0x83001,
                segs=[(0x83000, 0x83001)],
            )
            await _span_case(
                dut,
                "bare page 1 beyond DDR",
                **common,
                raw=DDR_LIMIT - 12,
                exc=("access", DDR_LIMIT, 3),
                descs=[(0, 2, LAST_DDR_PPN, 0xFF4)],
                segs=[(LAST_DDR_PPN, None)],
            )
            # The kept top bit is a zero here, not a sign: xtval keeps it
            # as bit 63-PMLEN with zeros above.
            await _span_case(
                dut,
                "bare zero extension",
                **common,
                raw=sign | 0x83000100,
                exc=("access", sign | 0x83000100, 0),
                descs=[],
                segs=[],
            )


@cocotb.test()
async def test_ff_trim_with_pointer_masking(dut: Any) -> None:
    """Tagged fault-only-first loads trim vl at, or trap on, the masked address."""
    for pm_mode, (pmlen, _) in PM_TAGS.items():
        sign = 1 << (63 - pmlen)
        for half, va in (("lo", 0x401FF6), ("up", 0xFFFFFFFFC0401FF6)):
            nxt = ((va >> 12) + 1) & VPN_MASK
            common: dict[str, Any] = {"store": 0, "eew_log2": 2, "vl": 4, "ff": True}
            common |= {"pm_mode": pm_mode, "eff_priv_u": 1, "fault_vpn": nxt}
            # Element 2 straddles into the faulting page: elements 0 and 1
            # run at their masked addresses and vl becomes 2 without a trap.
            await _strided_case(dut, base=_tagged(va, pm_mode), **common)
            # Element 0 faults on its own page: a precise exception whose
            # xtval is the masked element address (sign-extended in the upper
            # half), not the tagged pointer.
            await _strided_case(
                dut, base=_tagged((va & ~0xFFF) + 0x1010, pm_mode), **common
            )
        # Element 2 is the first with a noncanonical masked address: the
        # trim needs no walker fault.
        await _strided_case(
            dut,
            store=0,
            eew_log2=2,
            base=_tagged(0x3FFFFFFFF8, pm_mode),
            vl=4,
            ff=True,
            pm_mode=pm_mode,
            eff_priv_u=1,
        )
        # Bare: elements 0 and 1 are the last words of cached DDR and element
        # 2 starts beyond it, so the sector launches for 0..1 and vl becomes 2.
        res = await _uncached_case(
            dut,
            insn=VLE32FF,
            base=_tagged(DDR_LIMIT - 8, pm_mode),
            vl=4,
            eew_log2=2,
            store=0,
            eff_priv_u=1,
            pm_mode=pm_mode,
        )
        spans = [(d["first"], d["last"], d["ppn0"]) for d in res["cached_descs"]]
        assert res["exc"] is None and res["vl_trim"] == 2, (pm_mode, res["exc"])
        assert spans == [(0, 1, LAST_DDR_PPN)] and not res["unc_beats"], (
            pm_mode,
            spans,
        )
        # Bare element 0: beyond DDR, and a kept top bit that zero-extends.
        for raw in (DDR_LIMIT + 16, sign | 0x83000100):
            res = await _uncached_case(
                dut,
                insn=VLE32FF,
                base=_tagged(raw, pm_mode),
                vl=4,
                eew_log2=2,
                store=0,
                eff_priv_u=1,
                pm_mode=pm_mode,
            )
            assert res["exc"] == (5, raw, 1, 0) and res["vl_trim"] is None, (
                pm_mode,
                hex(raw),
                res["exc"],
            )
            assert not res["cached_descs"] and not res["unc_beats"]


@cocotb.test()
async def test_uncached_fallback_with_pointer_masking(dut: Any) -> None:
    """Tagged U-mode accesses reach uncached pages at the masked, translated address."""
    pat = int.from_bytes(
        bytes(range(0x10, 0x10 + len(dut.i_vrf_read_data) // 8)), "little"
    )
    for pm_mode in PM_TAGS:
        common: dict[str, Any] = {
            "eff_priv_u": 1,
            "pm_mode": pm_mode,
            "port_ready_mod": 3,
        }
        # Bare unit-stride: low BRAM and MMIO take the span fallback; the tag
        # is gone before the PMA check and the beats carry the masked address.
        res = await _uncached_case(
            dut,
            insn=VLE32,
            base=_tagged(0x18000, pm_mode),
            vl=4,
            eew_log2=2,
            store=0,
            **common,
        )
        assert res["exc"] is None and res["freed"] and not res["cached_descs"]
        assert [b["addr"] for b in res["unc_beats"]] == [
            0x18000 + 4 * i for i in range(4)
        ]
        res = await _uncached_case(
            dut,
            insn=VSE32,
            base=_tagged(0x40000008, pm_mode),
            vl=3,
            eew_log2=2,
            store=1,
            store_vregs={8: pat},
            **common,
        )
        assert res["exc"] is None and res["freed"]
        assert [b["addr"] for b in res["unc_beats"]] == [
            0x40000008 + 4 * i for i in range(3)
        ]
        # Bare strided load: element addresses accumulate on the tagged base.
        res = await _uncached_case(
            dut,
            insn=VLSE32,
            base=_tagged(0x18000, pm_mode),
            stride=8,
            vl=4,
            eew_log2=2,
            store=0,
            **common,
        )
        assert res["exc"] is None and res["freed"]
        assert [b["addr"] for b in res["unc_beats"]] == [
            0x18000 + 8 * i for i in range(4)
        ]
        # Bare faults in the run: a misaligned MMIO element, and element 2 one
        # word past low BRAM. xtval is the masked address and vstart the element.
        res = await _uncached_case(
            dut,
            insn=VLE32,
            base=_tagged(0x4000000A, pm_mode),
            vl=4,
            eew_log2=2,
            store=0,
            **common,
        )
        assert res["exc"] == (4, 0x4000000A, 1, 0) and not res["unc_beats"], res["exc"]
        res = await _uncached_case(
            dut,
            insn=VLE32,
            base=_tagged(0x3FFF8, pm_mode),
            vl=4,
            eew_log2=2,
            store=0,
            **common,
        )
        assert res["exc"] == (5, 0x40000, 1, 2), res["exc"]
        assert [b["addr"] for b in res["unc_beats"]] == [0x3FFF8, 0x3FFFC]
        assert len(res["vrf_writes"]) == 2
        # Sv39 Svpbmt NC page: the beats use the leaf's frame and the masked
        # page offset; page 1 faults at element 2 (the store runs the same way).
        for half, va in (("lo", 0x400000), ("up", 0xFFFFFFFFC0400000)):
            a = (va >> 12) & VPN_MASK
            b = (a + 1) & VPN_MASK
            nc = {"ppn": ALIAS_PPN, "pbmt": 1, "perm_u": 1}
            invalid = {"fault_kind": 2, "perm_u": 1}
            res = await _uncached_case(
                dut,
                insn=VLE32,
                base=_tagged(va + 0x10, pm_mode),
                vl=4,
                eew_log2=2,
                store=0,
                translate=1,
                page_map={a: nc},
                **common,
            )
            where = (half, pm_mode)
            assert res["exc"] is None and res["freed"], (where, res["exc"])
            assert [b_["addr"] for b_ in res["unc_beats"]] == [
                ALIAS + 0x10 + 4 * i for i in range(4)
            ], where
            assert set(res["walks"]) == {a}, (where, res["walks"])
            for insn, store, cause, extra in (
                (VLE32, 0, 13, {}),
                (VSE32, 1, 15, {"store_vregs": {8: pat}}),
                (VLSE32, 0, 13, {"stride": 0x800}),
            ):
                base = va + (0x10 if insn == VLSE32 else 0xFF8)
                res = await _uncached_case(
                    dut,
                    insn=insn,
                    base=_tagged(base, pm_mode),
                    vl=4,
                    eew_log2=2,
                    store=store,
                    translate=1,
                    page_map={a: nc, b: invalid},
                    **extra,
                    **common,
                )
                first = base + (0x800 if insn == VLSE32 else 4) * 2
                step = 0x800 if insn == VLSE32 else 4
                assert res["exc"] == (cause, first, 1, 2), (where, insn, res["exc"])
                assert [x["addr"] for x in res["unc_beats"]] == [
                    ALIAS + ((base + step * i) & 0xFFF) for i in range(2)
                ], (where, insn, res["unc_beats"])
                assert set(res["walks"]) == {a, b}, (where, insn, res["walks"])


@cocotb.test()
async def test_pm_tagged_irq_resume(dut: Any) -> None:
    """An interrupt between tagged elements restarts at vstart with the same tagged rs1."""
    for pm_mode in PM_TAGS:
        for half, va in (("lo", 0x400FFE), ("up", 0xFFFFFFFFC0400FFE)):
            run: dict[str, Any] = {
                "store": 0,
                "eew_log2": 2,
                "vl": 4,
                "pm_mode": pm_mode,
            }
            run |= {"eff_priv_u": 1, "base": _tagged(va, pm_mode), "stride": 0x800}
            # Strided: element 0 completes, the armed interrupt stops the run
            # with vstart 1 and a flush follows. The trap return restarts the
            # instruction with that vstart and the unchanged tagged base.
            await _strided_case(dut, irq_at_launch=1, **run)
            await _strided_case(dut, vstart=1, **run)
            if half == "lo":
                # The same stop with the interrupt withdrawn resumes in place.
                await _strided_case(dut, irq_at_launch=1, irq_withdraw_cycles=20, **run)
        # Unit-stride segments of three words: the interrupt waits for the
        # segment, so vstart is the next segment.
        seg: dict[str, Any] = {
            "store": 0,
            "eew_log2": 2,
            "vl": 4,
            "pm_mode": pm_mode,
            "nf": 3,
        }
        seg |= {"eff_priv_u": 1, "unit": True, "base": _tagged(0x400FEC, pm_mode)}
        await _strided_case(dut, irq_at_launch=1, **seg)
        await _strided_case(dut, vstart=1, **seg)
        # Unit-stride on uncached pages (the span fallback runs each element):
        # stop after two beats, restart at vstart 2 with the same pointer, and
        # withdraw the interrupt instead. Bare MMIO, then an NC page through Sv39.
        upper = 0xFFFFFFFFC0400000
        nc = {(upper >> 12) & VPN_MASK: {"ppn": ALIAS_PPN, "pbmt": 1, "perm_u": 1}}
        pages: list[tuple[int, int, dict[str, Any]]] = [
            (0x40000008, 0x40000008, {}),
            (upper, ALIAS, {"translate": 1, "page_map": nc}),
        ]
        for base, pa, kw in pages:
            common: dict[str, Any] = {
                "eff_priv_u": 1,
                "pm_mode": pm_mode,
                "insn": VLE32,
                "vl": 4,
            }
            common |= {"eew_log2": 2, "store": 0, "base": _tagged(base, pm_mode)}
            res = await _uncached_case(
                dut, irq_at_beat=2, port_ready_mod=3, **kw, **common
            )
            where = (pm_mode, hex(base))
            assert res["irq_boundary_seen"] is not None, where
            assert [b["addr"] for b in res["unc_beats"]] == [pa, pa + 4], where
            res = await _uncached_case(dut, vstart=2, **kw, **common)
            assert res["exc"] is None and res["freed"], (where, res["exc"])
            assert [b["addr"] for b in res["unc_beats"]] == [pa + 8, pa + 12], where
            assert len(res["vrf_writes"]) == 2, where
            res = await _uncached_case(
                dut, irq_at_beat=2, irq_withdraw_cycles=15, **kw, **common
            )
            assert res["exc"] is None and res["freed"], (where, res["exc"])
            assert [b["addr"] for b in res["unc_beats"]] == [
                pa + 4 * i for i in range(4)
            ]


def _zvvm_tile_enabled(vlen: int) -> bool:
    """Return True when FROST_VECTOR_ZVVM_TILE=1 is active in this build."""
    return ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    ).tile


def _tile_read_word(addr: int) -> int:
    """Return an uncached test word with distinct bytes in each bus lane."""
    return 0x3D26_1AF8_E705_B94C ^ ((addr & 0xFF) * 0x0101_0101_0101_0101)


async def _tile_case(
    dut: Any,
    *,
    insn: int,
    base: int,
    rs2_val: int = 0,
    vl: int,
    vtype: int,
    vstart: int = 0,
    mask: int | None = None,
    store_vregs: dict[int, int] | None = None,
    translate: int = 0,
    eff_priv_u: int = 0,
    pm_mode: int = 0,
    page_map: dict[int, dict[str, int]] | None = None,
    prepare_enable: int = 1,
    irq_at_elem: int | None = None,
    irq_withdraw_cycles: int | None = None,
    invalidate_at_elem: int | None = None,
    bus_error_elem: int | None = None,
    bus_error_upper: bool = False,
    unc_error_elem: int | None = None,
    max_cycles: int = 4000,
) -> dict[str, Any]:
    """Run one Zvvm tile instruction on vec_head_mmu and log every side effect."""
    vlen = len(dut.i_vrf_read_data)
    rs1_field = (insn >> 15) & 0x1F
    rs2_field = (insn >> 20) & 0x1F
    regs = {
        0: 0,
        rs1_field: 0 if rs1_field == 0 else (base & ((1 << 64) - 1)),
        rs2_field: 0 if rs2_field == 0 else (rs2_val & ((1 << 64) - 1)),
    }
    vregs = {0: ((1 << vlen) - 1) if mask is None else mask}
    if store_vregs:
        vregs.update(store_vregs)
    pages = page_map or {}

    put(
        dut,
        **HYBRID_INPUTS,
        clk=0,
        rst=1,
        head_tag=3,
        rob_empty=0,
        head_safe=1,
        head_is_vmem=1,
        head_insn=insn,
        head_vmt_idx=1,
        flush_all=0,
        fatal_stop=0,
        commit_valid=0,
        commit_tag=3,
        commit_exception=0,
        vec_idle=1,
        prepare_enable=prepare_enable,
        span_admit=1,
        older_vec_store_busy=0,
        vcfg_commit_valid=0,
        vl_trim_pending=0,
        flush_en=0,
        csr_wb_pending=0,
        sq_committed_empty=1,
        int_take_armed=0,
        vl=vl,
        vtype=vtype,
        vstart=vstart,
        rf_read_data=0,
        vrf_read_grant=1,
        vrf_read_data=0,
        translate=translate,
        eff_priv_u=eff_priv_u,
        sum=0,
        mxr=0,
        pm_mode=pm_mode,
        tlb_invalidate=0,
        walk_req_ready=1,
        walk_resp_valid=0,
        walk_resp=0,
        grant=1,
        vmu_done=0,
        vmu_fatal=0,
        vmu_run_error=0,
        vmu_run_error_upper=0,
        unc_port_ready=1,
        unc_resp_valid=0,
        unc_resp_data=0,
        unc_resp_error=0,
    )
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)

    rf_pending: int | None = None
    vrf_pending: int | None = None
    walk_resp_due: tuple[int, int] | None = None
    vmu_done_due: tuple[int, bool, bool] | None = None
    unc_resp_due: tuple[int, int, bool] | None = None
    commit_at: int | None = None
    flush_at: int | None = None
    irq_armed = False
    irq_at_cycle: int | None = None
    irq_boundary_vstart: int | None = None
    invalidated = False

    cached_descs: list[dict[str, int]] = []
    unc_beats: list[dict[str, int]] = []
    vrf_writes: list[dict[str, int]] = []
    vmt_segs: list[tuple[int, int]] = []
    walks: list[int] = []
    ordered_accesses: list[tuple[str, int]] = []
    exc: tuple[int, int, int, int] | None = None
    freed = False
    retired = False
    completed = False
    elem_count = 0

    for cycle in range(max_cycles):
        put(
            dut,
            rf_read_data=rvy_pointer_operand(regs.get(rf_pending, 0))
            if rf_pending is not None
            else 0,
            vrf_read_data=vregs.get(vrf_pending, 0) if vrf_pending is not None else 0,
            walk_resp_valid=0,
            walk_resp=0,
            vmu_done=0,
            vmu_run_error=0,
            vmu_run_error_upper=0,
            unc_resp_valid=0,
            unc_resp_data=0,
            unc_resp_error=0,
            commit_valid=0,
            flush_all=0,
            tlb_invalidate=0,
            int_take_armed=int(irq_armed),
        )
        if walk_resp_due is not None and cycle == walk_resp_due[0]:
            vpn = walk_resp_due[1]
            leaf = pages.get(vpn, {"ppn": _ppn_of(vpn)})
            fields = {
                "vpn": vpn,
                "ppn": leaf.get("ppn", _ppn_of(vpn)),
                "level": leaf.get("level", 0),
                "pbmt": leaf.get("pbmt", 0),
                "perm_r": leaf.get("perm_r", 1),
                "perm_w": leaf.get("perm_w", 1),
                "perm_u": leaf.get("perm_u", eff_priv_u),
                "perm_a": leaf.get("perm_a", 1),
                "perm_d": leaf.get("perm_d", 1),
                "fault_kind": leaf.get("fault_kind", 0),
            }
            put(dut, walk_resp_valid=1, walk_resp=pack_struct(PTW_RESP_FIELDS, fields))
            walk_resp_due = None
        if vmu_done_due is not None and cycle == vmu_done_due[0]:
            _, err, upper = vmu_done_due
            put(
                dut,
                vmu_done=1,
                vmu_run_error=int(err),
                vmu_run_error_upper=int(upper),
            )
            vmu_done_due = None
        if unc_resp_due is not None and cycle == unc_resp_due[0]:
            _, rdata, err = unc_resp_due
            put(dut, unc_resp_valid=1, unc_resp_data=rdata, unc_resp_error=int(err))
            unc_resp_due = None
        if (
            invalidate_at_elem is not None
            and not invalidated
            and elem_count == invalidate_at_elem
        ):
            put(dut, tlb_invalidate=1)
            invalidated = True
        if (
            irq_at_cycle is not None
            and irq_withdraw_cycles is not None
            and cycle >= irq_at_cycle + irq_withdraw_cycles
        ):
            irq_armed = False
            put(dut, int_take_armed=0)
        if commit_at == cycle:
            put(dut, commit_valid=1)
            retired = True
        if flush_at == cycle:
            put(dut, flush_all=1)

        await Timer(1, unit="ns")

        rf_pending = (
            int(dut.o_rf_read_addr.value) if int(dut.o_rf_read_en.value) else None
        )
        vrf_pending = (
            int(dut.o_vrf_read_addr.value) if int(dut.o_vrf_read_en.value) else None
        )
        if int(dut.o_walk_req_valid.value):
            vpn = int(dut.o_walk_vpn.value)
            walks.append(vpn)
            walk_resp_due = (cycle + 2, vpn)
        if int(dut.o_vmt_range_valid.value):
            vmt_segs.append(
                (int(dut.o_vmt_range_seg0.value), int(dut.o_vmt_range_seg1.value))
            )
        if int(dut.o_zero_vmt_done_valid.value):
            freed = True
        if int(dut.o_desc_valid.value):
            desc = {
                "ppn0": int(dut.o_desc_ppn0.value),
                "ppn1": int(dut.o_desc_ppn1.value),
                "off": int(dut.o_desc_page_offset.value),
                "first": int(dut.o_desc_first_elem.value),
                "last": int(dut.o_desc_last_elem.value),
                "eew_log2": int(dut.o_desc_eew_log2.value),
                "run_element": int(dut.o_desc_run_element.value),
                "run_sector": int(dut.o_desc_run_sector.value),
                "stride2": int(dut.o_desc_stride2.value),
                "active_mask": int(dut.o_desc_active_mask.value),
                "is_store": int(dut.o_desc_is_store.value),
                "vd_vs3": int(dut.o_desc_vd_vs3.value),
                "free_vmt": int(dut.o_desc_free_vmt_on_done.value),
                "seg0": int(dut.o_desc_seg0.value),
                "seg1": int(dut.o_desc_seg1.value),
                "retired_edge": int(commit_at == cycle),
            }
            cached_descs.append(desc)
            ordered_accesses.append(("cached", len(cached_descs) - 1))
            if desc["run_element"] or desc["run_sector"]:
                err = bus_error_elem is not None and elem_count == bus_error_elem
                vmu_done_due = (cycle + 2, err, bus_error_upper if err else False)
                elem_count += 1
                if irq_at_elem is not None and elem_count == irq_at_elem:
                    irq_armed = True
                    irq_at_cycle = cycle
            else:
                freed = True
        if int(dut.o_unc_req_valid.value):
            addr = int(dut.o_unc_req_addr.value)
            beat = {
                "addr": addr,
                "write": int(dut.o_unc_req_write.value),
                "size": int(dut.o_unc_req_size.value),
                "pbmt": int(dut.o_unc_req_pbmt.value),
                "wdata": int(dut.o_unc_req_wdata.value),
                "wstrb": int(dut.o_unc_req_wstrb.value),
            }
            unc_beats.append(beat)
            ordered_accesses.append(("uncached", len(unc_beats) - 1))
            err = unc_error_elem is not None and elem_count == unc_error_elem
            rdata = _tile_read_word(addr)
            unc_resp_due = (cycle + 2, rdata, err)
            elem_count += 1
            if irq_at_elem is not None and elem_count == irq_at_elem:
                irq_armed = True
                irq_at_cycle = cycle
        if int(dut.o_vrf_write_en.value):
            vrf_writes.append(
                {
                    "addr": int(dut.o_vrf_write_addr.value),
                    "data": int(dut.o_vrf_write_data.value),
                    "be": int(dut.o_vrf_write_be.value),
                }
            )
        if (
            irq_armed
            and irq_withdraw_cycles is None
            and irq_boundary_vstart is None
            and not int(dut.o_vmem_head_shield.value)
            and int(dut.o_vmem_fault_vstart_valid.value)
        ):
            irq_boundary_vstart = int(dut.o_vmem_fault_vstart.value)
            flush_at = cycle + 1

        comp = unpack_struct(FU_COMPLETE_FIELDS, int(dut.o_vhead_complete.value))
        if comp["valid"] and not completed:
            completed = True
            if comp["exception"]:
                exc = (
                    comp["exc_cause"],
                    comp["value"],
                    int(dut.o_vmem_fault_vstart_valid.value),
                    int(dut.o_vmem_fault_vstart.value),
                )
                flush_at = cycle + 2
            else:
                commit_at = cycle + 2

        await edge(dut)
        if flush_at == cycle:
            break
        if retired and cycle >= (commit_at or 0) + 2:
            break
    else:
        raise AssertionError(
            f"tile case timed out: insn={insn:#010x} vl={vl} vtype={vtype:#x}"
        )

    return {
        "cached_descs": cached_descs,
        "unc_beats": unc_beats,
        "vrf_writes": vrf_writes,
        "vmt_segs": vmt_segs,
        "walks": walks,
        "ordered_accesses": ordered_accesses,
        "exc": exc,
        "freed": freed,
        "retired": retired,
        "irq_boundary_vstart": irq_boundary_vstart,
    }


@cocotb.test()
async def test_zvvm_tile_legality_and_off_trap(dut: Any) -> None:
    """Verify exact Zvvm tile legality boundaries on vec_head_mmu when TILE=1."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        # When TILE=0, instr_decoder rejects mew=1 before vec_head_mmu.
        return
    base = 0x8300_0000

    # Masked v0 store (0x10b57027) is legal; masked v0 load (0x10b57007) traps.
    res_st_v0 = await _tile_case(
        dut, insn=0x10B5_7027, base=base, rs2_val=8, vl=4, vtype=0x10, mask=0xA
    )
    assert res_st_v0["exc"] is None and res_st_v0["retired"]
    assert len(res_st_v0["cached_descs"]) == 2

    res_ld_v0 = await _tile_case(
        dut, insn=0x10B5_7007, base=base, rs2_val=8, vl=4, vtype=0x10, mask=0xA
    )
    assert res_ld_v0["exc"] is not None and res_ld_v0["exc"][:3] == (2, 0x10B5_7007, 0)
    assert not res_ld_v0["cached_descs"]

    # Directed legality boundaries across SEW, LMUL, override, vl, vd, vill.
    cases = [
        # (store, trans, ov, vm, rs2, vd, vill, vsew, vlmul, vl)
        (False, False, 0, 1, 11, 2, 1, 2, 0, 4),  # vill=1 -> trap
        (False, False, 0, 1, 11, 2, 0, 2, 7, 4),  # fractional LMUL -> trap
        (False, False, 2, 1, 11, 2, 0, 2, 0, 4),  # SEW=32 bad override=2 -> trap
        (False, False, 1, 1, 11, 2, 0, 2, 0, 4),  # SEW=32 legal override=1
        (False, False, 3, 1, 11, 2, 0, 0, 0, 4),  # SEW=8 legal override=3 (lam=4)
        (False, False, 1, 1, 11, 2, 0, 0, 0, 4),  # SEW=8 bad override=1 -> trap
        (False, False, 0, 1, 11, 2, 0, 0, 0, 3),  # SEW=8 vl%4!=0 -> trap
        (False, False, 0, 1, 11, 3, 0, 2, 1, 4),  # m2 misaligned vd=3 -> trap
        (False, False, 0, 1, 11, 2, 0, 2, 1, 0),  # vl=0 legal zero-active
        (False, False, 0, 1, 0, 2, 0, 2, 0, 4),  # rs2=x0 colliding with unit-stride
        (False, False, 0, 1, 8, 2, 0, 2, 0, 4),  # rs2=x8 colliding with whole-reg
        (False, False, 0, 1, 11, 2, 0, 2, 0, 4),  # rs2=x11 colliding with mask
        (False, False, 0, 1, 16, 2, 0, 2, 0, 4),  # rs2=x16 colliding with FOF
    ]
    if vlen == 512:
        # The override occupies the ordinary nf field. e8,m8 still needs
        # eight aligned registers even with rs2=x8 and a nonzero override.
        cases.extend(
            [
                (False, False, 3, 1, 8, 24, 0, 0, 3, 32),
                (False, False, 3, 1, 8, 28, 0, 0, 3, 32),
                (True, False, 3, 1, 8, 20, 0, 0, 3, 32),
                (True, False, 3, 1, 8, 16, 0, 0, 3, 511),
            ]
        )
    for store, tr, ov, vm, rs2, vd, vill, vsew, vlmul, vl in cases:
        insn = tile_word(store, tr, ov, vm, rs2, 10, vd)
        vtype = (vill << 8) | (vsew << 3) | vlmul
        want_ill = tile_illegal(vlen, store, ov, vm, vd, vill, vsew, vlmul, vl)
        res = await _tile_case(dut, insn=insn, base=base, rs2_val=4, vl=vl, vtype=vtype)
        if want_ill:
            assert res["exc"] is not None and res["exc"][:3] == (2, insn, 0), (
                hex(insn),
                hex(vtype),
                vl,
                res,
            )
            assert not res["cached_descs"] and not res["unc_beats"]
        else:
            assert res["exc"] is None and res["retired"], (
                hex(insn),
                hex(vtype),
                vl,
                res,
            )
            if vl == 0:
                assert res["freed"] and not res["cached_descs"]


@cocotb.test()
async def test_zvvm_tile_linear_spans_and_redirects(dut: Any) -> None:
    """Exercise all 3 linear-span forms, prepare_enable=0 fallback, and span-exit redirects."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return

    epr32 = vlen // 32
    span_lmul = min(epr32, 8)
    base = 0x8300_0040

    # 1. All 3 linear-span forms (loads and stores, 1-page & 2-page Bare DDR):
    #    (a) vmtl/vmts m1 with natural LD (rs2=x0 and explicit LD=lam)
    #    (b) vmttl/vmtts e32/m1 with arbitrary LD (including LD=8 and LD=2^62)
    #    (c) vmttl/vmtts e32 with 4, 8 or 16 rows and LMUL up to 8 VL=VLMAX LD=m
    span_specs = [
        # (store, tr, vsew, vlmul, vl, rs2, rs2_val, addr)
        (False, False, 0, 0, vlen // 8, 0, 0, base),
        (True, False, 1, 0, vlen // 16, 11, 2, base),
        (False, False, 2, 0, epr32, 11, 1, 0x8300_0FF8),  # 2-page Bare DDR
        (True, False, 3, 0, vlen // 64, 0, 0, 0x8300_0FF8),
        (True, True, 2, 0, epr32, 11, 5, base),  # m1 transpose ignores LD.
        (False, True, 2, 0, epr32, 11, 8, base),  # STRIDE_SPAN=1 must NOT set stride2!
        (
            True,
            True,
            2,
            0,
            epr32,
            11,
            1 << 62,
            base,
        ),  # LD=2^62 -> still linear for vmttl m1
        (False, True, 3, 0, vlen // 64, 11, 7, 0x8300_0FF8),
        (
            False,
            True,
            2,
            2 if vlen == 128 else 3,
            epr32 * span_lmul,
            11,
            epr32,
            0x8300_0FE0,
        ),  # Full transposed load across a page boundary.
        (
            True,
            True,
            2,
            2 if vlen == 128 else 3,
            epr32 * span_lmul,
            0,
            0,
            0x8300_0000,
        ),  # rs2=x0 natural LD=m -> linear span
    ]
    for store, tr, vsew, vlmul, vl, rs2, rs2_val, addr in span_specs:
        sew = 8 << vsew
        lam = frost_lambda(sew)
        lmul = 1 << vlmul
        m = (vlen // sew) // lam
        lines = vl // (lam * lmul)
        ld = (lam * lmul if not tr else m) if (rs2 == 0 or rs2_val == 0) else rs2_val
        assert tile_linear_span_eligible(not tr, lam, lmul, ld, lines, m)
        insn = tile_word(store, tr, 0, 1, rs2, 10, 8)
        vtype = (vsew << 3) | vlmul
        res = await _tile_case(
            dut,
            insn=insn,
            base=addr,
            rs2_val=rs2_val,
            vl=vl,
            vtype=vtype,
            prepare_enable=1,
        )
        assert res["exc"] is None and res["retired"], (hex(insn), hex(addr), res)
        assert len(res["cached_descs"]) == 1, (hex(insn), len(res["cached_descs"]))
        d = res["cached_descs"][0]
        assert d["run_element"] == 0 and d["run_sector"] == 0 and d["stride2"] == 0, d
        assert d["first"] == 0 and d["last"] == vl - 1 and d["free_vmt"] == 1, d
        assert d["retired_edge"] == 1, "linear span must launch only at retirement"
        assert d["ppn0"] == (addr >> 12) and d["off"] == (addr & 0xFFF), d
        last_page = (addr + vl * (sew // 8) - 1) >> 12
        if tr and lmul == span_lmul and not store:
            assert last_page == (addr >> 12) + 1
        if last_page != addr >> 12:
            assert d["ppn1"] == last_page, d
        assert len(res["vmt_segs"]) == 1

    # 2. prepare_enable=0 forces element-run fallback even on a linear-shaped tile.
    res_no_prep = await _tile_case(
        dut,
        insn=tile_word(False, False, 0, 1, 0, 10, 8),
        base=base,
        vl=4,
        vtype=0x10,
        prepare_enable=0,
    )
    assert res_no_prep["exc"] is None and res_no_prep["retired"]
    assert len(res_no_prep["cached_descs"]) == 4
    assert all(
        d["run_element"] == 1 and d["stride2"] == 0 for d in res_no_prep["cached_descs"]
    )
    assert not res_no_prep["vmt_segs"]

    # 3. Span-exit redirects to HM_TILE_RESTART (Bare & Sv39, P0 & P1, uncached & fault).
    va0 = 0x0040_0000
    vpn0 = (va0 >> 12) & VPN_MASK
    vpn1 = (vpn0 + 1) & VPN_MASK
    lin_ld = tile_word(False, False, 0, 1, 0, 10, 8)  # vmtl.v v8, (a0), x0
    lin_st = tile_word(True, False, 0, 1, 0, 10, 8)  # vmts.v v8, (a0), x0

    # P0 Bare uncached (BRAM 0x0001_0000): redirects and runs 4 uncached beats.
    res_p0_unc = await _tile_case(
        dut, insn=lin_ld, base=0x0001_0000, vl=4, vtype=0x10, prepare_enable=1
    )
    assert res_p0_unc["exc"] is None and res_p0_unc["retired"]
    assert not res_p0_unc["cached_descs"] and not res_p0_unc["vmt_segs"]
    assert [b["addr"] for b in res_p0_unc["unc_beats"]] == [
        0x0001_0000 + 4 * i for i in range(4)
    ]

    # P0 Bare fault (unmapped 0x2000_0000): redirects and faults at i=0.
    res_p0_flt = await _tile_case(
        dut, insn=lin_ld, base=0x2000_0000, vl=4, vtype=0x10, prepare_enable=1
    )
    assert res_p0_flt["exc"] == (5, 0x2000_0000, 1, 0)
    assert not res_p0_flt["cached_descs"] and not res_p0_flt["vmt_segs"]

    # P0 Sv39 non-canonical: redirects and faults at i=0 with cause=13.
    nc_va = 0x0000_0040_0000_0000
    res_p0_nc = await _tile_case(
        dut, insn=lin_ld, base=nc_va, vl=4, vtype=0x10, translate=1, prepare_enable=1
    )
    assert res_p0_nc["exc"] == (13, nc_va, 1, 0)

    # P0 Sv39 walk fault: redirects and faults at i=0 with cause=13.
    res_p0_wf = await _tile_case(
        dut,
        insn=lin_ld,
        base=va0,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"fault_kind": 2}},
        prepare_enable=1,
    )
    assert res_p0_wf["exc"] == (13, va0, 1, 0)

    # P0 Sv39 eval uncached (Svpbmt NC): redirects and runs 4 NC beats.
    res_p0_evu = await _tile_case(
        dut,
        insn=lin_ld,
        base=va0,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"ppn": ALIAS_PPN, "pbmt": 1}},
        prepare_enable=1,
    )
    assert res_p0_evu["exc"] is None and res_p0_evu["retired"]
    assert [b["addr"] for b in res_p0_evu["unc_beats"]] == [
        ALIAS + 4 * i for i in range(4)
    ]

    # P0 Sv39 eval access fault (valid leaf to unmapped PPN 0x20000): faults at i=0 cause=5.
    res_p0_evf = await _tile_case(
        dut,
        insn=lin_ld,
        base=va0,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"ppn": 0x20000}},
        prepare_enable=1,
    )
    assert res_p0_evf["exc"] == (5, va0, 1, 0)

    # The last two words of DDR succeed. The third word faults on page one.
    res_p1_bflt = await _tile_case(
        dut, insn=lin_ld, base=DDR_LIMIT - 8, vl=4, vtype=0x10, prepare_enable=1
    )
    assert not res_p1_bflt["vmt_segs"], "never-partial: no VMT write on P1 redirect"
    assert len(res_p1_bflt["cached_descs"]) == 2
    assert [d["off"] for d in res_p1_bflt["cached_descs"]] == [0xFF8, 0xFFC]
    assert res_p1_bflt["exc"] == (5, DDR_LIMIT, 1, 2)

    # A transposed span restarts at element zero. The first three
    # successful reads target distinct register rows before page 1 faults.
    end = DDR_LIMIT
    start = end - 3 * 4 * epr32
    split = await _tile_case(
        dut,
        insn=tile_word(False, True, 0, 1, 11, 10, 8),
        base=start,
        rs2_val=epr32,
        vl=4 * epr32,
        vtype=0x12,
        prepare_enable=1,
    )
    assert not split["vmt_segs"] and not split["retired"]
    assert split["exc"] == (5, end, 1, 3)
    assert [(d["off"], d["first"]) for d in split["cached_descs"]] == [
        ((start + 4 * epr32 * i) & 0xFFF, epr32 * i) for i in range(3)
    ]

    # P1 Sv39 non-canonical (0x0000_003F_FFFF_FFF8 -> P1=0x0000_0040_0000_0000): i=0,1 ok, i=2 faults!
    top_lo_va = 0x0000_003F_FFFF_FFF8
    top_vpn = (top_lo_va >> 12) & VPN_MASK
    res_p1_nc = await _tile_case(
        dut,
        insn=lin_ld,
        base=top_lo_va,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={top_vpn: {"ppn": 0x83000}},
        prepare_enable=1,
    )
    assert len(res_p1_nc["cached_descs"]) == 2
    assert res_p1_nc["exc"] == (13, 0x0000_0040_0000_0000, 1, 2)

    # P1 Sv39 walk fault, eval uncached (mixed cached P0 + NC P1), and eval access fault:
    res_p1_wf = await _tile_case(
        dut,
        insn=lin_st,
        base=va0 + 0xFF8,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"ppn": 0x83000}, vpn1: {"fault_kind": 2}},
        prepare_enable=1,
    )
    assert len(res_p1_wf["cached_descs"]) == 2
    assert res_p1_wf["exc"] == (15, va0 + 0x1000, 1, 2)

    res_p1_evu = await _tile_case(
        dut,
        insn=lin_ld,
        base=va0 + 0xFF8,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"ppn": 0x83000}, vpn1: {"ppn": ALIAS_PPN, "pbmt": 1}},
        prepare_enable=1,
    )
    assert res_p1_evu["exc"] is None and res_p1_evu["retired"]
    assert [d["off"] for d in res_p1_evu["cached_descs"]] == [0xFF8, 0xFFC]
    assert [b["addr"] for b in res_p1_evu["unc_beats"]] == [ALIAS, ALIAS + 0x4]

    res_p1_evf = await _tile_case(
        dut,
        insn=lin_ld,
        base=va0 + 0xFF8,
        vl=4,
        vtype=0x10,
        translate=1,
        page_map={vpn0: {"ppn": 0x83000}, vpn1: {"ppn": 0x20000}},
        prepare_enable=1,
    )
    assert len(res_p1_evf["cached_descs"]) == 2
    assert res_p1_evf["exc"] == (5, va0 + 0x1000, 1, 2)

    # Named Case 5: split-page vmttl.v e32,m4 at full VL and natural LD
    # where P0 is cached DDR and P1 faults -> redirects via HM_TILE_RESTART,
    # executes i=0,1,2, then faults at i=3 (offset 3*LD*4) with exact vstart=3!
    m_e32 = epr32
    vl_case5 = 4 * m_e32
    base_case5 = va0 + 0x1000 - 3 * m_e32 * 4
    res_c5 = await _tile_case(
        dut,
        insn=tile_word(False, True, 0, 1, 11, 10, 8),
        base=base_case5,
        rs2_val=m_e32,
        vl=vl_case5,
        vtype=0x12,  # e32, m4
        translate=1,
        page_map={vpn0: {"ppn": 0x83000}, vpn1: {"fault_kind": 2}},
        prepare_enable=1,
    )
    assert not res_c5["vmt_segs"]
    assert res_c5["exc"] == (13, va0 + 0x1000, 1, 3), res_c5["exc"]
    assert [(d["off"], d["first"]) for d in res_c5["cached_descs"]] == [
        ((base_case5 + i * m_e32 * 4) & 0xFFF, i * epr32) for i in range(3)
    ], res_c5["cached_descs"]


@cocotb.test()
async def test_zvvm_tile_walk_and_named_cases(dut: Any) -> None:
    """Check named cases and element-by-element TileWalk oracle across geometries."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return

    base = 0x8300_0100
    all_ones = (1 << vlen) - 1

    # Named Case 1: 0x12b57107 (vmtl.v v2, (a0), a1) e32/m2/VL8/LD8
    # Named Case 2: vmtl.v v8 at e32/m2/VL4/LD5 -> [(0,0),(4,epr),(20,1),(24,epr+1)]
    # Named Case 3: LD = 2^62 at SEW = 32 (zero-test BEFORE shift -> ld_bytes = 0)
    # Named Case 4: masked v0 store 0x10b57027
    named = [
        # (desc, insn, sew, lmul, vl, rs2_val, mask, vstart, addr)
        ("case1_raw", 0x12B5_7107, 32, 2, 8, 8, None, 0, base),
        (
            "case2_vmtl_m2_ld5",
            tile_word(False, False, 0, 1, 11, 10, 8),
            32,
            2,
            4,
            5,
            None,
            0,
            base,
        ),
        (
            "case3_ld2p62_vmtl_m1",
            tile_word(False, False, 0, 1, 11, 10, 8),
            32,
            1,
            4,
            1 << 62,
            None,
            0,
            base,
        ),
        (
            "case3_ld2p62_vmttl_m2",
            tile_word(False, True, 0, 1, 11, 10, 8),
            32,
            2,
            4,
            1 << 62,
            None,
            0,
            base,
        ),
        ("case4_masked_v0_st", 0x10B5_7027, 32, 1, 4, 8, 0b1011, 0, base),
        (
            "e8_m2_vmtl_ld5",
            tile_word(False, False, 0, 1, 11, 10, 8),
            8,
            2,
            16,
            5,
            None,
            0,
            base,
        ),
        (
            "e8_m1_vmttl_nat",
            tile_word(False, True, 0, 1, 0, 10, 8),
            8,
            1,
            8,
            0,
            None,
            0,
            base,
        ),
        (
            "vmtts_mask_last_in_line",
            tile_word(True, True, 0, 0, 11, 10, 8),
            32,
            2,
            vlen // 16,
            11,
            all_ones ^ (1 << (vlen // 32 - 1)),
            0,
            base,
        ),
        (
            "e16_m2_vmtts_vstart",
            tile_word(True, True, 0, 1, 11, 10, 8),
            16,
            2,
            8,
            7,
            None,
            3,
            base,
        ),
        (
            "e64_m2_vmtl_masked_unc",
            tile_word(False, False, 0, 0, 11, 10, 8),
            64,
            2,
            4,
            3,
            0b1010,
            0,
            0x0001_0000,
        ),
        (
            "e32_m2_vmts_unc_store",
            tile_word(True, False, 0, 1, 11, 10, 8),
            32,
            2,
            4,
            5,
            None,
            0,
            0x0001_0000,
        ),
    ]

    # Reach every row of the last register at e8,m8. At VLEN 512 the
    # flat descriptor index is nine bits and the length needs ten.
    for transpose in (False, True):
        named.append(
            (
                f"full_e8_m8_{transpose}",
                tile_word(False, transpose, 0, 1, 11, 10, 24),
                8,
                8,
                vlen,
                37,
                None,
                0,
                base,
            )
        )
    for name, insn, sew, lmul, vl, rs2_val, mask, vstart, addr in named:
        tr = bool((insn >> 26) & 1)
        store = bool((insn >> 5) & 1)
        vd = (insn >> 7) & 0x1F
        rs2_field = (insn >> 20) & 0x1F
        eew_log2 = {8: 0, 16: 1, 32: 2, 64: 3}[sew]
        lmul_code = {1: 0, 2: 1, 4: 2, 8: 3}[lmul]
        vtype = (eew_log2 << 3) | lmul_code
        eff_rs2 = 0 if rs2_field == 0 else rs2_val
        res = await _tile_case(
            dut,
            insn=insn,
            base=addr,
            rs2_val=rs2_val,
            vl=vl,
            vtype=vtype,
            vstart=vstart,
            mask=mask,
            # A full e8,m8 walk at VLEN 512 visits 512 elements in order.
            max_cycles=max(4000, 16 * vl),
            prepare_enable=1,
        )
        assert res["exc"] is None and res["retired"], (name, res)
        walk = TileWalk(vlen, sew, lmul, not tr, addr, eff_rs2)
        expected: list[tuple[int, int]] = []
        for i in range(vl):
            if i >= vstart and (mask is None or ((mask >> i) & 1)):
                expected.append((walk.addr, walk.reg_elem()))
            walk.advance()
        if name == "case2_vmtl_m2_ld5" and vlen == 256:
            assert [(a - base, r) for a, r in expected] == [
                (0, 0),
                (4, 8),
                (20, 1),
                (24, 9),
            ]
        # Verify exact ordered element access count and coordinates against TileWalk.
        is_unc = addr < 0x40000
        if is_unc:
            assert not res["cached_descs"], name
            assert len(res["unc_beats"]) == len(expected), (name, res["unc_beats"])
            for beat, (exp_addr, exp_reg) in zip(
                res["unc_beats"], expected, strict=True
            ):
                assert beat["addr"] == exp_addr, (
                    name,
                    hex(beat["addr"]),
                    hex(exp_addr),
                )
                assert beat["write"] == int(store) and beat["size"] == eew_log2, name
            if not store:
                epr = vlen // sew
                assert len(res["vrf_writes"]) == len(expected), name
                for wr, (_, exp_reg) in zip(res["vrf_writes"], expected, strict=True):
                    exp_vreg = vd + (exp_reg // epr)
                    exp_lane = exp_reg % epr
                    exp_be = ((1 << (1 << eew_log2)) - 1) << (exp_lane << eew_log2)
                    assert wr["addr"] == exp_vreg and wr["be"] == exp_be, (
                        name,
                        wr,
                        exp_vreg,
                        hex(exp_be),
                    )
        else:
            assert not res["unc_beats"], name
            assert len(res["cached_descs"]) == len(expected), (
                name,
                len(res["cached_descs"]),
                len(expected),
            )
            for desc, (exp_addr, exp_reg) in zip(
                res["cached_descs"], expected, strict=True
            ):
                assert desc["run_element"] == 1 and desc["run_sector"] == 0, (
                    name,
                    desc,
                )
                assert desc["stride2"] == 0, (name, desc)
                assert desc["active_mask"] == all_ones, (name, desc)
                assert desc["first"] == exp_reg and desc["last"] == exp_reg, (
                    name,
                    desc["first"],
                    desc["last"],
                    exp_reg,
                )
                assert desc["ppn0"] == (exp_addr >> 12) and desc["off"] == (
                    exp_addr & 0xFFF
                ), (name, desc, hex(exp_addr))
                assert desc["vd_vs3"] == vd and desc["is_store"] == int(store), name


async def _check_uncached_tile_restart(dut: Any, sew: int, store: bool) -> None:
    """Fault a masked transposed m8 tile, then check the retried suffix."""
    vlen = len(dut.i_vrf_read_data)
    size = 1 << sew
    lam = frost_lambda(8 * size)
    columns = 8 * lam
    lines = vlen // (8 * size * lam)
    # vl is a whole number of lines. Leave one tail line when possible.
    vl = max(2, lines - 1) * columns
    last = vl - columns
    ld = lines + 1
    base = 0x10000
    vd = 0 if store else 24

    # v0 supplies both predicate and store data. Leave bit zero and all
    # tail bits set. Neither prestart nor tail may issue, even with ta,ma.
    fault = last + lam + 1
    active = [1, columns // 2 + 1, columns - 1, last, fault, vl - 1]
    mask = 1 | sum(1 << i for i in active) | ((1 << vlen) - (1 << vl))
    regs = {
        r: int.from_bytes(bytes((31 * r + b) & 255 for b in range(vlen // 8)), "little")
        for r in range(1, 8)
    }
    regs[0] = mask

    # Mask and vstart count elements in walk order. Memory runs down
    # columns, while each register contributes lambda lanes per line.
    def address(i: int) -> int:
        line, col = divmod(i, columns)
        return base + (col * ld + line) * size

    split = active.index(fault)
    for retry in (False, True):
        start = fault if retry else 1
        label = f"transposed e{8 * size} store={store} start={start}"
        res = await _tile_case(
            dut,
            insn=tile_word(store, True, 0, 0, 11, 10, vd),
            base=base,
            rs2_val=ld,
            vl=vl,
            vtype=0xC3 | (sew << 3),
            vstart=start,
            mask=mask,
            store_vregs=regs if store else None,
            unc_error_elem=None if retry else split,
        )
        exc = None if retry else (7 if store else 5, address(fault), 1, fault)
        assert res["exc"] == exc and res["retired"] == retry, (label, res)
        assert not res["cached_descs"] and not res["walks"], label
        attempted = active[split:] if retry else active[: split + 1]
        beats, writes = res["unc_beats"], res["vrf_writes"]
        assert len(beats) == len(attempted), (label, beats)
        completed = len(attempted) - int(not retry)
        assert len(writes) == (0 if store else completed), (label, writes)
        for j, i in enumerate(attempted):
            addr = address(i)
            line, col = divmod(i, columns)
            reg, lane = divmod(col, lam)
            offset = (line * lam + lane) * size
            beat = beats[j]
            assert (beat["addr"], beat["size"], beat["write"]) == (addr, sew, store), (
                label,
                i,
                beat,
            )
            enables = (1 << size) - 1
            bits = (1 << (8 * size)) - 1
            if store:
                assert beat["wstrb"] == enables << (addr % 8), (label, i, beat)
                want = (regs[reg] >> (8 * offset)) & bits
                got = (beat["wdata"] >> (8 * (addr % 8))) & bits
                assert got == want, (label, "store payload", i, got, want)
            elif j < completed:
                wr = writes[j]
                assert wr["addr"] == vd + reg and wr["be"] == enables << offset, (
                    label,
                    i,
                    wr,
                )
                want = (_tile_read_word(addr) >> (8 * (addr % 8))) & bits
                got = (wr["data"] >> (8 * offset)) & bits
                assert got == want, (label, "load payload", i, got, want)


@cocotb.test()
async def test_zvvm_tile_pm_reuse_irq_and_bus_errors(dut: Any) -> None:
    """Verify Ssnpm tags, reuse-table hits/invalidation, mid-tile IRQ resume, and bus errors."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return

    va0 = 0x0040_0000
    vpn0 = (va0 >> 12) & VPN_MASK
    vpn1 = (vpn0 + 1) & VPN_MASK
    page_map = {
        vpn0: {"ppn": 0x83000, "perm_u": 1},
        vpn1: {"ppn": 0x83001, "perm_u": 1},
    }

    # 1. Ssnpm PMM7 & PMM16 on linear span and tag-carry fallback.
    lin_ld = tile_word(False, False, 0, 1, 0, 10, 8)
    for pm_mode in PM_TAGS:
        # Normal tagged linear span succeeds in 1 descriptor.
        res_pm = await _tile_case(
            dut,
            insn=lin_ld,
            base=_tagged(va0 + 0x20, pm_mode),
            vl=4,
            vtype=0x10,
            translate=1,
            eff_priv_u=1,
            pm_mode=pm_mode,
            page_map=page_map,
            prepare_enable=1,
        )
        assert res_pm["exc"] is None and res_pm["retired"]
        assert len(res_pm["cached_descs"]) == 1
        assert res_pm["cached_descs"][0]["run_element"] == 0
        assert res_pm["walks"] == [vpn0]

        # Tag-carry wrap: raw address 0x0000_FFFF_FFFF_FFF8 with PMM16 (48-bit) or
        # 0x007F_FFFF_FFFF_FFF8 with PMM7 (57-bit) carries across the kept-bit boundary,
        # forcing element-run fallback and faulting at masked canonical VA on element 2.
        pmlen = PM_TAGS[pm_mode][0]
        raw_wrap = (1 << (64 - pmlen)) - 8
        wrap_va = _pm_transform(raw_wrap, pm_mode, 1)
        wrap_vpn = (wrap_va >> 12) & VPN_MASK
        res_wrap = await _tile_case(
            dut,
            insn=lin_ld,
            base=_tagged(raw_wrap, pm_mode),
            vl=4,
            vtype=0x10,
            translate=1,
            eff_priv_u=1,
            pm_mode=pm_mode,
            page_map={
                wrap_vpn: {"ppn": 0x83000, "perm_u": 1},
                0: {"fault_kind": 2, "perm_u": 1},
            },
            prepare_enable=1,
        )
        assert len(res_wrap["cached_descs"]) == 2
        assert all(d["run_element"] == 1 for d in res_wrap["cached_descs"])
        assert res_wrap["exc"] == (13, 0, 1, 2), (pm_mode, res_wrap["exc"])

    # 2. Reuse hits across an 8-element non-linear tile on 1 page -> only 1 walk!
    #    With i_tlb_invalidate at element 3 -> exactly 2 walks!
    run_ld = tile_word(False, False, 0, 1, 11, 10, 8)
    res_reuse = await _tile_case(
        dut,
        insn=run_ld,
        base=va0,
        rs2_val=5,
        vl=8,
        vtype=0x11,  # e32, m2
        translate=1,
        eff_priv_u=1,
        page_map=page_map,
    )
    assert res_reuse["exc"] is None and res_reuse["retired"]
    assert len(res_reuse["cached_descs"]) == 8
    assert res_reuse["walks"] == [vpn0], res_reuse["walks"]

    res_inv = await _tile_case(
        dut,
        insn=run_ld,
        base=va0,
        rs2_val=5,
        vl=8,
        vtype=0x11,
        translate=1,
        eff_priv_u=1,
        page_map=page_map,
        invalidate_at_elem=3,
    )
    assert res_inv["exc"] is None and res_inv["retired"]
    assert len(res_inv["cached_descs"]) == 8
    assert len(res_inv["walks"]) >= 2, res_inv["walks"]

    # 3. Mid-tile interrupt after 2 elements -> save vstart=2 -> resume at vstart=2 -> done.
    res_irq = await _tile_case(
        dut,
        insn=run_ld,
        base=0x8300_0200,
        rs2_val=5,
        vl=6,
        vtype=0x11,
        irq_at_elem=2,
    )
    assert res_irq["irq_boundary_vstart"] == 2, res_irq
    assert len(res_irq["cached_descs"]) == 2
    res_resume = await _tile_case(
        dut,
        insn=run_ld,
        base=0x8300_0200,
        rs2_val=5,
        vl=6,
        vtype=0x11,
        vstart=2,
    )
    assert res_resume["exc"] is None and res_resume["retired"]
    assert len(res_resume["cached_descs"]) == 4

    # Withdrawn interrupt resumes in place and completes all 6 elements.
    res_withdraw = await _tile_case(
        dut,
        insn=run_ld,
        base=0x8300_0200,
        rs2_val=5,
        vl=6,
        vtype=0x11,
        irq_at_elem=2,
        irq_withdraw_cycles=12,
    )
    assert res_withdraw["exc"] is None and res_withdraw["retired"]
    assert len(res_withdraw["cached_descs"]) == 6

    # 4. Cached and uncached bus errors mid-tile report exact vstart & tval and stop.
    res_berr = await _tile_case(
        dut,
        insn=run_ld,
        base=0x8300_0200,
        rs2_val=5,
        vl=6,
        vtype=0x11,
        bus_error_elem=2,
    )
    walk = TileWalk(vlen, 32, 2, True, 0x8300_0200, 5)
    walk.advance()
    walk.advance()
    assert res_berr["exc"] == (5, walk.addr, 1, 2), res_berr["exc"]
    assert len(res_berr["cached_descs"]) == 3  # elements 0, 1, 2 attempted; 3..5 not

    if vlen == 512:
        # Restart on the last byte of row 15. The first issued beat is
        # element 511, even though the rs2 field aliases a whole transfer.
        for store in (False, True):
            base = 0x8300_0F00
            last = base + 15 * 35 + 31
            res = await _tile_case(
                dut,
                insn=tile_word(store, False, 3, 1, 8, 10, 24),
                base=base,
                rs2_val=35,
                vl=512,
                vtype=3,
                vstart=511,
                bus_error_elem=0,
            )
            assert res["exc"] == (7 if store else 5, last, 1, 511), res
            (desc,) = res["cached_descs"]
            assert desc["first"] == desc["last"] == 511
            assert desc["run_element"] and not res["vmt_segs"]

    res_uerr = await _tile_case(
        dut,
        insn=tile_word(True, False, 0, 1, 11, 10, 8),
        base=0x0001_0000,
        rs2_val=5,
        vl=6,
        vtype=0x11,
        unc_error_elem=2,
    )
    walk_u = TileWalk(vlen, 32, 2, True, 0x0001_0000, 5)
    walk_u.advance()
    walk_u.advance()
    assert res_uerr["exc"] == (7, walk_u.addr, 1, 2), res_uerr["exc"]
    assert len(res_uerr["unc_beats"]) == 3

    for sew in range(4):
        for store in (False, True):
            await _check_uncached_tile_restart(dut, sew, store)


@cocotb.test()
async def test_zvvm_tile_fault_and_resume_at_each_element(dut: Any) -> None:
    """Fault each row in turn, then restart against a different mapping.

    Use one e32 element per row and a page-sized leading dimension so
    every position can be the first faulty translation. Make interrupt
    withdrawal and entry exercise the same element boundaries.
    """
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return
    rows = vlen // 32
    va = 0x400000
    vpn = va >> 12
    for store in (False, True):
        args: dict[str, Any] = dict(
            insn=tile_word(store, False, 0, 1, 11, 10, 8),
            base=va,
            rs2_val=1024,
            vl=rows,
            vtype=0x10,
            translate=1,
            eff_priv_u=1,
        )
        pages = {vpn + i: {"ppn": 0x83000 + i, "perm_u": 1} for i in range(rows)}
        other = {vpn + i: {"ppn": 0x84000 + i, "perm_u": 1} for i in range(rows)}
        for stop in range(rows):
            bad = {**pages, vpn + stop: {"fault_kind": 2}}
            fault = await _tile_case(dut, page_map=bad, **args)
            assert fault["exc"] == (15 if store else 13, va + 4096 * stop, 1, stop)
            assert not fault["retired"] and not fault["unc_beats"]
            expected = [(0x83000 + i, i) for i in range(stop)]
            assert [(d["ppn0"], d["first"]) for d in fault["cached_descs"]] == expected

            resumed = await _tile_case(dut, page_map=other, vstart=stop, **args)
            assert resumed["retired"] and resumed["exc"] is None
            assert [(d["ppn0"], d["first"]) for d in resumed["cached_descs"]] == [
                (0x84000 + i, i) for i in range(stop, rows)
            ]
            if stop:
                irq = await _tile_case(dut, page_map=pages, irq_at_elem=stop, **args)
                assert irq["irq_boundary_vstart"] == stop and not irq["retired"]
                assert [
                    (d["ppn0"], d["first"]) for d in irq["cached_descs"]
                ] == expected
                withdrawn = await _tile_case(
                    dut,
                    page_map=pages,
                    irq_at_elem=stop,
                    irq_withdraw_cycles=12,
                    **args,
                )
                assert withdrawn["retired"] and withdrawn["exc"] is None
                assert [(d["ppn0"], d["first"]) for d in withdrawn["cached_descs"]] == [
                    (0x83000 + i, i) for i in range(rows)
                ]


@cocotb.test()
async def test_zvvm_tile_elements_across_pages(dut: Any) -> None:
    """Check both halves of split tile elements and fault each page in turn."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return
    va, vpn = 0x400000, 0x400
    checked = 0
    splits = [(s, n) for s in (1, 2, 3) for n in range(1, 1 << s)]
    for store in (False, True):
        for tr in (False, True):
            for sew, off in splits:
                nbytes = 1 << sew
                # One line of the walk is lambda * LMUL elements long. Page-sized
                # leading dimension: the transposed walk steps by it in a line.
                lam = 2 if sew == 1 else 1
                lm = 4 if tr else 1
                vl = min(vlen * lm // (8 * nbytes), 4 if not tr else lam * lm)
                base = va + 0x1000 - off
                walk = TileWalk(vlen, 8 * nbytes, lm, not tr, base, 4096 // nbytes)
                addrs = []
                for _ in range(vl):
                    addrs.append(walk.addr)
                    walk.advance()
                straddle = [a for a in addrs if (a >> 12) != ((a + nbytes - 1) >> 12)]
                assert straddle, (sew, off, tr, [hex(a) for a in addrs])
                pages = {
                    vpn + i: {"ppn": 0x83000 + 2 * i, "perm_u": 1} for i in range(12)
                }
                args: dict[str, Any] = dict(
                    insn=tile_word(store, tr, 0, 1, 11, 10, 8),
                    base=base,
                    rs2_val=4096 // nbytes,
                    vl=vl,
                    vtype=(sew << 3) | {1: 0, 4: 2}[lm],
                    translate=1,
                    eff_priv_u=1,
                )
                good = await _tile_case(dut, page_map=pages, **args)
                assert good["retired"] and good["exc"] is None, good["exc"]
                assert len(good["cached_descs"]) == vl
                for a, d in zip(addrs, good["cached_descs"], strict=True):
                    p0 = (a >> 12) - vpn
                    seg0 = _seg_fields(dut, d["seg0"])
                    seg1 = _seg_fields(dut, d["seg1"])
                    assert seg0[:2] == (1, 0x83000 + 2 * p0), (hex(a), seg0)
                    if a in straddle:
                        assert seg1 == (1, 0x83000 + 2 * (p0 + 1), 0, 0), (hex(a), seg1)
                    else:
                        assert seg1[0] == 0, (hex(a), seg1)
                touched = sorted(
                    {(a >> 12) for a in addrs} | {(a + nbytes - 1) >> 12 for a in addrs}
                )
                for page in touched:
                    bad = {**pages, page: {"fault_kind": 2}}
                    first = next(
                        i
                        for i, a in enumerate(addrs)
                        if page in (a >> 12, (a + nbytes - 1) >> 12)
                    )
                    tval = addrs[first] if (addrs[first] >> 12) == page else page << 12
                    res = await _tile_case(dut, page_map=bad, **args)
                    want = (15 if store else 13, tval, 1, first)
                    assert res["exc"] == want, (
                        store,
                        tr,
                        sew,
                        off,
                        hex(page),
                        res["exc"],
                        want,
                    )
                    assert not res["retired"] and len(res["cached_descs"]) == first
                    checked += 1
    dut._log.info("%d faulting pages checked", checked)
    assert checked == {128: 196, 256: 224, 512: 224}[vlen]


@cocotb.test()
async def test_mask_and_whole_store_restart(dut: Any) -> None:
    """Restart byte stores with the skipped prefix on an unmapped page."""
    vlenb = len(dut.i_vrf_read_data) // 8
    data = bytes(range(0x20, 0x20 + 2 * vlenb))
    regs = {
        8: int.from_bytes(data[:vlenb], "little"),
        9: int.from_bytes(data[vlenb:], "little"),
    }
    # vsm.v v8,(a0) has three bytes at vl=17. vs2r.v v8,(a0) uses both
    # registers even at vl=0. The last two bytes start on the next page.
    for insn, vl, evl in ((0x02B50427, 17, 3), (0x22850427, 0, 2 * vlenb)):
        start = evl - 2
        for restart, error in ((start, None), (start, 1), (evl, None)):
            res = await _uncached_case(
                dut,
                insn=insn,
                base=0x401000 - start,
                vl=vl,
                vlmul=1,
                vstart=restart,
                eew_log2=0,
                store=1,
                store_vregs=regs,
                translate=1,
                page_map={0x400: {"fault_kind": 2}, 0x401: {"ppn": 0x18}},
                bus_err_beat=error,
                port_ready_mod=3,
            )
            where = (hex(insn), restart, error)
            assert not res["cached_descs"] and not res["vrf_writes"], where
            if error is None:
                assert res["exc"] is None and res["freed"], (where, res["exc"])
            else:
                assert res["exc"] == (7, 0x401001, 1, start + 1), (where, res["exc"])
            if restart == evl:
                # The whole-register case is reserved. FROST treats it as empty.
                assert not res["unc_beats"] and not res["walks"], where
                continue
            assert set(res["walks"]) == {0x401}, (where, res["walks"])
            assert len(res["unc_beats"]) == 2, where
            for lane, beat in enumerate(res["unc_beats"]):
                assert beat["addr"] == 0x18000 + lane and beat["size"] == 0, where
                assert beat["wstrb"] == 1 << lane, where
                assert (beat["wdata"] >> (8 * lane)) & 0xFF == data[start + lane], where


async def _retained_span(
    dut: Any,
    *,
    reset: bool = False,
    store: int = 0,
    frame: int = 0x83000,
    rights: dict[str, int] | None = None,
    address: int = 0x400100,
    **controls: Any,
) -> dict[str, Any]:
    """Send a second head command without disturbing the translation context."""
    return await _uncached_case(
        dut,
        insn=VSE32 if store else VLE32,
        base=address,
        vl=4,
        eew_log2=2,
        store=store,
        translate=1,
        reset_head=reset,
        page_map={0x400: {"ppn": frame} | (rights or {})},
        **controls,
    )


@cocotb.test()
async def test_retained_translation(dut: Any) -> None:
    """Use both rights between instructions, while a miss still waits for stores."""
    for store in (0, 1):
        first = await _retained_span(dut, reset=True, store=store, older_until=40)
        assert first["walks"] == [0x400]
        assert _reuse_entries(dut)[0] == (0x400, 0x83000, 3)
        second = await _retained_span(dut, store=1 - store, older_until=40)
        assert second["walks"] == [] and second["completion"] < 40
        assert [d["ppn0"] for d in second["cached_descs"]] == [0x83000]

    # A dirty-bit or write-permission miss takes the guarded route. A
    # subsequent successful walk for the same VPN leaves one translation.
    for field in ("perm_d", "perm_w"):
        first = await _retained_span(dut, reset=True, rights={field: 0})
        assert first["walks"] == [0x400]
        assert _reuse_entries(dut)[0] == (0x400, 0x83000, 1)
        retry = await _retained_span(dut, store=1, older_until=40)
        assert retry["walks"] == [0x400] and retry["exc"] is None
        assert [e for e in _reuse_entries(dut) if e] == [(0x400, 0x83000, 3)]

    # Neither execute-only nor user mappings can grant a new right.
    for flags, leaf in (
        ({"mxr": 1}, {"perm_x": 1, "perm_r": 0, "perm_w": 0}),
        ({"sum_enabled": 1}, {"perm_u": 1, "perm_w": 0}),
    ):
        load = await _retained_span(dut, reset=True, rights=leaf, **flags)
        assert load["exc"] is None and load["walks"] == [0x400]
        again = await _retained_span(dut, reset=False, rights=leaf, **flags)
        assert again["walks"] == []
        denied = await _retained_span(dut, rights=leaf)
        assert denied["walks"] == [0x400] and denied["exc"] == (13, 0x400100, 1, 0)
        assert not any(_reuse_entries(dut))

    # Both pages of a split span, including the P1 lookup after a P0 hit.
    for reset in (True, False):
        span = await _retained_span(dut, reset=reset, address=0x400FF8)
        assert span["walks"] == ([0x400, 0x401] if reset else [])
        assert span["desc_ppn1"] == [0x83401]
    put(dut, head_is_vmem=0, older_vec_store_busy=0)


@cocotb.test()
async def test_indexed_segments_after_index_reload(dut: Any) -> None:
    """Reload indices across retirement or report the first unavailable page."""
    cached = vector_option(dut, "CACHED_TIER_EN")
    per = len(dut.i_vrf_read_data) // 32
    vl = 4 * per
    first = 3 * per
    active = (first, first + 2, vl - 1)
    mask = sum(1 << i for i in active)
    indexed = (3 << 26) | (16 << 20) | (10 << 15) | (6 << 12)
    for pbmt in (0, 2):
        pages = {
            0x400: {"ppn": 0x83000},
            0x401: {"ppn": 0x18, "pbmt": pbmt},
            0x402: {"ppn": 0x83200},
        }
        if not cached:
            # BRAM answers the first access. The port rejects absent DDR.
            pages[0x400] = {"ppn": 0x19, "pbmt": pbmt}
        # vloxei32.v v16, (a0), v16, v0.t at e32,m4. Only v19 is active.
        indices = [0] * vl
        for i, offset in zip(active, (0x80, 0x2080, 0x84), strict=True):
            indices[i] = offset
        load = await _uncached_case(
            dut,
            insn=indexed | (16 << 7) | 0x07,
            base=0x400000,
            vl=vl,
            vlmul=2,
            mask=mask,
            eew_log2=2,
            indices=indices,
            ieew_log2=2,
            translate=1,
            page_map=pages,
            store=0,
            read_fn=lambda addr, _: addr,
            bus_err_beat=None if cached else 1,
        )
        assert load["vrf_reads"] == [0, 19]
        assert load["walks"] == [0x400, 0x402]
        if not cached:
            assert load["exc"] == (5, 0x402080, 1, first + 2)
            assert not load["cached_descs"] and not any(_reuse_entries(dut))
            assert [(b["addr"], b["pbmt"]) for b in load["unc_beats"]] == [
                (0x19080, int(pbmt != 0)),
                (0x83200080, 0),
            ]
            (wr,) = load["vrf_writes"]
            assert (wr["addr"], wr["be"], wr["data"] & 0xFFFFFFFF) == (19, 15, 0x19080)
            continue
        assert load["freed"] and load["exc"] is None
        assert [d["off"] for d in load["cached_descs"]] == [0x80, 0x80, 0x84]

        # Model the cached load result, then vsoxseg2ei32.v v8, (a0), v16, v0.t.
        # Cross into the uncached page and back with opposite field numbers.
        for i, offset in zip(active, (0xFFC, 0x1FFC, 0x1008), strict=True):
            indices[i] = offset
        store = await _uncached_case(
            dut,
            insn=(1 << 29) | indexed | (8 << 7) | 0x27,
            base=0x400000,
            vl=vl,
            vlmul=2,
            mask=mask,
            eew_log2=2,
            indices=indices,
            ieew_log2=2,
            translate=1,
            page_map=pages,
            store=1,
            store_vregs={
                r: sum((r * 256 + i) << (32 * i) for i in range(per)) for r in (11, 15)
            },
            reset_head=False,
            port_ready_mod=7,
        )
        assert store["freed"] and store["exc"] is None and not store["dirty"]
        assert [r for r in store["vrf_reads"] if r >= 16] == [19]
        assert store["walks"] == [0x401] * 3
        assert store["grant_stalls"] > 0
        assert [e for e in store["events"] if e in ("desc", "unc")] == [
            "desc",
            "unc",
            "unc",
            "desc",
            "unc",
            "unc",
        ]
        assert [
            (d["first"], d["vd"], d["ppn0"], d["off"]) for d in store["cached_descs"]
        ] == [(first, 8, 0x83000, 0xFFC), (first + 2, 12, 0x83200, 0)]
        assert [
            (b["addr"], b["wstrb"], b["wdata"], b["pbmt"]) for b in store["unc_beats"]
        ] == [
            (addr, strobe, (r * 256 + lane) * 0x100000001, int(pbmt != 0))
            for addr, strobe, r, lane in (
                (0x18000, 0x0F, 15, 0),
                (0x18FFC, 0xF0, 11, 2),
                (0x18008, 0x0F, 11, per - 1),
                (0x1800C, 0xF0, 15, per - 1),
            )
        ]


@cocotb.test()
async def test_split_store_evicts_retained_second_page(dut: Any) -> None:
    """Keep the second page's own store rights when the first page evicts it."""
    for writable in (1, 0):
        pages = {0x401: {"ppn": 0x83123, "perm_w": writable}}
        for vpn in range(0x401, 0x405):
            warm = await _uncached_case(
                dut,
                reset_head=vpn == 0x401,
                insn=VLE32,
                base=vpn << 12,
                vl=4,
                eew_log2=2,
                store=0,
                translate=1,
                page_map=pages,
            )
            assert warm["walks"] == [vpn] and warm["exc"] is None
        assert _reuse_entries(dut)[0] == (0x401, 0x83123, 1 + 2 * writable)

        # The page-0 walk wraps the replacement pointer. The page-1
        # snapshot must survive with exactly the rights the load saved.
        span = await _uncached_case(
            dut,
            reset_head=False,
            insn=VSE32,
            base=0x400FF8,
            vl=4,
            eew_log2=2,
            store=1,
            translate=1,
            page_map=pages,
            older_until=40,
        )
        assert not span["unc_beats"]
        assert len(span["cached_descs"]) == 1
        desc = span["cached_descs"][0]
        assert (desc["ppn0"], desc["off"], desc["first"]) == (0x83400, 0xFF8, 0)
        if writable:
            assert span["walks"] == [0x400] and span["exc"] is None
            assert desc["last"] == 3 and span["desc_ppn1"] == [0x83123]
            assert _reuse_entries(dut)[0] == (0x400, 0x83400, 3)
            continue

        assert span["walks"] == [0x400, 0x401]
        assert desc["last"] == 1 and span["exc"] == (15, 0x401000, 1, 2)
        assert not any(_reuse_entries(dut))

        # Remap the faulting page to IO in low BRAM and resume at element 2.
        put(dut, head_is_vmem=0, tlb_invalidate=1, flush_all=1)
        await edge(dut)
        put(dut, tlb_invalidate=0, flush_all=0)
        resumed = await _uncached_case(
            dut,
            reset_head=False,
            insn=VSE32,
            base=0x400FF8,
            vl=4,
            vstart=2,
            eew_log2=2,
            store=1,
            translate=1,
            page_map={0x401: {"ppn": 0x18, "pbmt": 2}},
            port_ready_mod=5,
            store_vregs={8: 0xAABBCCDD_11223344_00000000_00000000},
        )
        assert resumed["exc"] is None and not resumed["cached_descs"]
        assert set(resumed["walks"]) == {0x401} and not any(_reuse_entries(dut))
        beats = resumed["unc_beats"]
        assert [(b["addr"], b["wstrb"], b["pbmt"]) for b in beats] == [
            (0x18000, 0x0F, 1),
            (0x18004, 0xF0, 1),
        ]
        assert beats[0]["wdata"] & 0xFFFFFFFF == 0x11223344
        assert beats[1]["wdata"] >> 32 == 0xAABBCCDD


@cocotb.test()
async def test_retained_clear(dut: Any) -> None:
    """A one-cycle change between commands cannot resurrect the old frame."""
    for signal, value in (
        ("tlb_invalidate", 1),
        ("translate", 0),
        ("eff_priv_u", 1),
        ("mxr", 1),
        ("sum", 1),
        ("pm_mode", 2),
        ("pm_mode", 3),
        ("flush_all", 1),
        ("rst", 1),
        ("fatal_stop", 1),
        ("vmu_fatal", 1),
    ):
        await _retained_span(dut, reset=True)
        assert _reuse_entries(dut)[0] == (0x400, 0x83000, 3)
        put(dut, head_is_vmem=0, **{signal: value})
        await edge(dut)
        assert not any(_reuse_entries(dut)), signal
        put(dut, **{signal: int(signal == "translate")})
        if signal in ("fatal_stop", "vmu_fatal"):
            continue
        for _ in range(3):
            await edge(dut)
        remap = await _retained_span(dut, frame=0x83100)
        assert remap["walks"] == [0x400], signal
        assert [d["ppn0"] for d in remap["cached_descs"]] == [0x83100], signal
    put(dut, rst=1)
    await edge(dut)


@cocotb.test()
async def test_retained_attributes_and_trim(dut: Any) -> None:
    """Only normal cached slices survive. A suppressed first-fault trap drops them."""
    for level, ppn, frame in (
        (0, 0x83123, 0x83123),
        (1, 0x83200, 0x83200),
        (2, 0x80000, 0x80400),
    ):
        for reset in (True, False):
            span = await _retained_span(
                dut, reset=reset, frame=ppn, rights={"level": level}
            )
            assert span["walks"] == ([0x400] if reset else [])
            assert [d["ppn0"] for d in span["cached_descs"]] == [frame]
    for pbmt, frame in ((0, 0x00010), (1, ALIAS_PPN), (2, ALIAS_PPN)):
        for reset in (True, False):
            unc = await _retained_span(
                dut, reset=reset, frame=frame, rights={"pbmt": pbmt}
            )
            assert unc["unc_beats"] and unc["walks"] and not any(_reuse_entries(dut))
    for fault in (2, 3):
        # A published fault drops earlier translations as well.
        await _retained_span(dut, reset=True, address=0x401100)
        assert _reuse_entries(dut)[0] == (0x401, 0x83401, 3)
        bad = await _retained_span(dut, rights={"fault_kind": fault})
        assert bad["walks"] == [0x400]
        assert bad["exc"] is not None and not any(_reuse_entries(dut))
    first = await _retained_span(dut, reset=True)
    assert first["walks"] == [0x400]
    trim = await _uncached_case(
        dut,
        reset_head=False,
        insn=VLE32FF,
        base=0x400FF8,
        vl=4,
        eew_log2=2,
        store=0,
        translate=1,
        page_map={0x401: {"fault_kind": 2}},
    )
    assert trim["walks"] == [0x401]
    assert trim["vl_trim"] == 2 and trim["exc"] is None
    assert not any(_reuse_entries(dut))


@cocotb.test()
async def test_zvvm_tile_masked_column_faults(dut: Any) -> None:
    """Keep inactive columns off the bus and preserve load bytes under ta,ma."""
    vlen = len(dut.i_vrf_read_data)
    if not _zvvm_tile_enabled(vlen):
        return

    # An e16 C tile with lambda=2 has two columns per register.
    # Each row starts three halfwords before an inaccessible page.
    side = vlen // 32
    lmul = side // 2
    vtype = 0xC8 | (lmul.bit_length() - 1)  # e16, ta, ma
    pages = {}
    for row in range(side):
        pages[0x400 + 2 * row] = {"ppn": 0x10 + row}
        pages[0x401 + 2 * row] = {"fault_kind": 2}
    columns = sum(7 << (row * side) for row in range(side))
    regs = {
        8: int.from_bytes(bytes(range(vlen // 8)), "little"),
        9: int.from_bytes(bytes(range(128, 128 + vlen // 8)), "little"),
    }

    # Enable the bad column first in a tail row, then in the first body row.
    # In the short case, bit zero is also set but precedes vstart.
    full = side * side
    cases = (
        (full, 0, columns, False),
        (side, 1, columns | (8 << side), False),
        (full, 0, columns | 8, True),
    )
    for store in (False, True):
        for vl, start, mask, expose in cases:
            label = f"{store=} {vl=} {start=} {expose=}"
            res = await _tile_case(
                dut,
                insn=tile_word(store, False, 2, 0, 11, 10, 8),
                base=0x400FFA,
                rs2_val=4096,  # LD in halfwords
                vl=vl,
                vtype=vtype,
                vstart=start,
                mask=mask,
                store_vregs=regs if store else None,
                translate=1,
                page_map=pages,
            )
            fault = (15 if store else 13, 0x401000, 1, 3) if expose else None
            assert res["exc"] == fault, (label, res["exc"])
            assert res["retired"] == (not expose) and not res["cached_descs"], label

            # Check the full ordered list, including the successful prefix
            # of the faulting instruction. No additional VRF bytes may change.
            rows = 1 if expose else vl // side
            active = [(r, c) for r in range(rows) for c in range(3)][start:]
            beats, writes = res["unc_beats"], res["vrf_writes"]
            assert len(beats) == len(active), (label, beats)
            assert len(writes) == (0 if store else len(active)), (label, writes)
            for i, (r, c) in enumerate(active):
                addr = 0x10FFA + 4096 * r + 2 * c
                reg, offset = 8 + c // 2, 4 * r + 2 * (c % 2)
                beat = beats[i]
                transfer = (beat["addr"], beat["size"], beat["write"])
                assert transfer == (addr, 1, store), (label, i, beat)
                lane = addr % 8
                if store:
                    assert beat["wstrb"] == 3 << lane, (label, i, beat)
                    got = beat["wdata"] >> (8 * lane)
                    want = regs[reg] >> (8 * offset)
                else:
                    wr = writes[i]
                    assert (wr["addr"], wr["be"]) == (reg, 3 << offset), (label, i, wr)
                    got = wr["data"] >> (8 * offset)
                    want = _tile_read_word(addr) >> (8 * lane)
                assert got & 0xFFFF == want & 0xFFFF, (label, i, got, want)
