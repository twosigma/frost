#    Copyright (c) 2026 John Goodacre.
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

"""RVY: the vector head's capability check of every access, against a model.

The model lists an instruction's active elements and fields in order and finds
the first that its authority refuses: rs1's capability, or ddc in Integer
Pointer Mode. The bench turns every descriptor and uncached beat back into
element byte addresses and requires exactly those of the elements ahead of the
refused one (a segment as a whole), then the fault or the trim the model names.
A tile load or store walks its elements line by line (models.zvvm_ref.TileWalk);
vstart and the mask count them in that order, and a descriptor names their
places in the register group.

A case may bring a page table. The model then translates every byte it allows,
and the bench follows both ends of each element to their frames. Instructions
that run without a reset between them share the translations the head keeps.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import product
import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from cocotb_tests.vector.test_vec_head_mmu import FU_COMPLETE_FIELDS
from cocotb_tests.vector.test_vec_vmu import edge, put
from cocotb_tests.vector.vector_options import matrix_profile, vector_option
from config import RVY, RVY_HYBRID
from models.rvy_cap_model import AP_LO, AP_R, AP_W, CT_BIT, ROOT_META, decode, pack
from models.zvvm_ref import (
    TileWalk,
    frost_lambda,
    tile_linear_span_eligible,
    tile_word,
)
from utils.packed_structs import pack_struct, unpack_struct

MASK64 = (1 << 64) - 1
VPN_MASK = (1 << 27) - 1
CAUSE_LOAD, CAUSE_STORE = 17, 18  # ExcCodeCheriLoadFault, ExcCodeCheriStoreFault
ACCESS_LOAD, ACCESS_STORE = 5, 7  # load and store access faults
PAGE_LOAD, PAGE_STORE = 13, 15  # load and store page faults
PM_MODES = {0: 0, 7: 2, 16: 3}  # PMLEN: senvcfg.PMM
DDR = 0x8000_0000
LOW_RAM = 0x2_0000
PTR = 10  # the base register of every case; x11 holds the stride or leading dimension


@dataclass(frozen=True)
class Authority:
    """An authorising capability as the check sees it."""

    base: int
    top: int
    tag: bool = True
    sealed: bool = False
    read: bool = True
    write: bool = True

    def allows(self, first: int, last: int, store: bool, translate: bool) -> bool:
        """Say whether bytes first to last (unwrapped) may be accessed."""
        if not self.tag or self.sealed or not (self.write if store else self.read):
            return False
        if self.base == 0 and self.top >= 1 << 64:
            return True
        # Past the end of the address space, or of the masked one (last < first).
        if last > MASK64 or last < first or first < self.base or last >= self.top:
            return False
        return not translate or all(
            (v >> 38) in (0, MASK64 >> 38) for v in (first, last)
        )


def bounded(address: int, a: Authority) -> int | None:
    """Encode the authority at an address, or return None if it cannot be."""
    if a.base == 0 and a.top >= 1 << 64:
        meta = ROOT_META
    else:
        if not 0 <= a.top - a.base < 4096:
            return None
        meta = ROOT_META & ~((1 << 27) - 1)
        meta |= (1 << 26) | ((a.top >> 3 & 0x1FF) << 17) | ((a.top & 7) << 14)
        meta |= ((a.base >> 3 & 0x7FF) << 3) | (a.base & 7)
        d = decode(address, meta)
        if d.malformed or (d.base, d.top) != (a.base, a.top):
            return None
    meta |= int(a.sealed) << CT_BIT
    for allowed, bit in ((a.read, AP_R), (a.write, AP_W)):
        if not allowed:
            # Without R or W the capability permissions that need them go too.
            meta &= ~((1 << (AP_LO + bit)) | (0b11100001 << AP_LO))
    if decode(address, meta).malformed:
        return None
    return pack(address, meta, a.tag)


@dataclass(frozen=True)
class Page:
    """A leaf of the page table: its frame, and which of r, w, x, u and d are set."""

    frame: int
    rights: str = "rwd"


@dataclass(frozen=True)
class Case:
    """One instruction, its operands, its authority and its environment."""

    form: str  # unit, whole, mask, strided, indexed, ff, tile
    authority: Authority
    base: int = DDR
    store: bool = False
    eew: int = 0
    nf: int = 1
    vl: int = 4
    vstart: int = 0
    mask: int | None = None
    stride: int = 0
    indices: tuple[int, ...] = ()
    ieew: int = 0
    vlmul: int = 0
    translate: bool = False
    int_mode: bool = False
    prepare: str = ""  # "", "drain" or "admit"
    invalidate: bool = False
    pmlen: int = 0  # pointer masking, in Integer Pointer Mode only
    transpose: bool = False  # a tile whose lines hold elements `leading` apart
    leading: int = 0  # a tile's leading dimension in elements; 0: the natural one
    pages: Mapping[int, Page] | None = None  # None: each page is its own frame
    mxr: bool = False
    sum: bool = False
    user: bool = False  # the access has the rights of U-mode

    def physical(self, va: int) -> int:
        """Translate the address of a byte that may be accessed."""
        if self.pages is None:
            return va
        return self.pages[va >> 12 & VPN_MASK].frame << 12 | va & 0xFFF

    def mapped(self, va: int) -> bool:
        """Say whether the page of an address allows the access."""
        if self.pages is None:
            return True
        rights = self.pages[va >> 12 & VPN_MASK].rights
        reachable = self.user or self.sum if "u" in rights else not self.user
        if self.store:
            return reachable and "w" in rights and "d" in rights
        return reachable and ("r" in rights or (self.mxr and "x" in rights))

    def masked(self, va: int) -> int:
        """Apply the ignore transformation to one address."""
        if not self.pmlen:
            return va
        width = 64 - self.pmlen
        va &= (1 << width) - 1
        if self.translate and va >> (width - 1):
            va |= MASK64 & ~((1 << width) - 1)
        return va

    def insn(self) -> int:
        """Encode the instruction with data v8, base x10, stride x11, index v16."""
        if self.form == "tile":
            unmasked = int(self.mask is None)
            rs2 = 11 if self.leading else 0
            return tile_word(self.store, self.transpose, 0, unmasked, rs2, PTR, 8)
        width = (0, 5, 6, 7)
        mop, umop, w = {
            "unit": (0, 0, width[self.eew]),
            "whole": (0, 8, width[self.eew]),
            "mask": (0, 11, 0),
            "ff": (0, 16, width[self.eew]),
            "strided": (2, 11, width[self.eew]),
            "indexed": (3, 16, width[self.ieew]),
        }[self.form]
        return (
            ((self.nf - 1) << 29)
            | (mop << 26)
            | (int(self.mask is None) << 25)
            | (umop << 20)
            | (PTR << 15)
            | (w << 12)
            | (8 << 7)
            | (0x27 if self.store else 0x07)
        )


@dataclass
class Expected:
    """The accesses in order, and how the instruction ends."""

    accesses: list[tuple[int, int, int]] = field(default_factory=list)
    fault: tuple[int, int] | None = None
    trim: int | None = None
    refused_field: int = 0
    unmapped: bool = False  # the fault is an access fault
    refused_page: bool = False  # the fault is a page fault
    pages: set[int] = field(default_factory=set)  # those that may be looked up
    spans: int = 0  # descriptors of retired spans that run() saw
    walks: list[int] = field(default_factory=list)  # the walks that run() saw


def tile_elements(c: Case, vlen: int) -> list[tuple[int, int]]:
    """List a tile's elements in order: place in the register group and address."""
    walk = TileWalk(
        vlen, 8 << c.eew, 1 << c.vlmul, not c.transpose, c.base, c.leading & MASK64
    )
    out = []
    for _ in range(c.vl):
        out.append((walk.reg_elem(), walk.addr))
        walk.advance()
    return out


def model(c: Case, vlen: int) -> Expected:
    """Perform the instruction element by element."""
    size = 1 << c.eew
    tile = tile_elements(c, vlen) if c.form == "tile" else []
    fields = 1 if c.form == "whole" else c.nf
    evl = {"whole": c.nf * vlen // 8 // size, "mask": (c.vl + 7) // 8}.get(c.form, c.vl)
    out = Expected()
    for i in range(c.vstart, evl):
        if c.mask is not None and not c.mask >> i & 1:
            continue
        if c.form == "indexed":
            va = c.base + c.indices[i]
        elif c.form == "strided":
            va = c.base + i * c.stride
        elif c.form == "tile":
            va = tile[i][1]
        else:
            va = c.base + i * size * fields
        va &= MASK64
        parts = [
            (c.masked(va + f * size), c.masked(va + f * size + size - 1))
            for f in range(fields)
        ]
        bad = [
            f
            for f, (first, last) in enumerate(parts)
            if not c.authority.allows(first, last, c.store, c.translate)
        ]
        # Every memory of the bench is below 2^40.
        out.unmapped = not bad and not c.translate and bool(parts[0][0] >> 40)
        if bad or out.unmapped:
            at = 0 if out.unmapped else bad[0]
            if c.form == "ff" and i > 0:
                out.trim = i
            else:
                out.fault = (i, parts[at][0] & MASK64)
                out.refused_field = at
            break
        ends = [va for part in parts for va in part]
        out.pages |= {va >> 12 & VPN_MASK for va in ends}
        beyond = next((va for va in ends if not c.mapped(va)), None)
        if beyond is not None:
            if c.form == "ff" and i > 0:
                out.trim = i
            else:
                # The first byte on the page that refuses.
                out.fault = (i, max(ends[0], beyond & ~0xFFF))
                out.refused_page = True
            break
        place = tile[i][0] if c.form == "tile" else i
        out.accesses += [(place, f, first) for f, (first, _) in enumerate(parts)]
    return out


def ddc_view(a: Authority) -> int:
    """Pack ddc's decode, riscv_pkg::yacc_t, with its bound candidates equal."""
    infinite = a.base == 0 and a.top >= 1 << 64
    value = a.top
    for part, width in (
        (a.base, 64),
        (a.top, 65),
        (a.top, 65),
        (a.base, 64),
        (a.base, 64),
        (0, 1),
        (int(a.tag and not a.sealed), 1),
        (int(a.read), 1),
        (int(a.write), 1),
        (int(infinite), 1),
    ):
        value = value << width | part
    return value


async def run(dut: Any, c: Case, reset: bool = True) -> Expected:
    """Run one case and check every output that can reach memory.

    Without a reset it follows the last case, whose translations the head may use.
    """
    vlen = len(dut.i_vrf_read_data)
    want = model(c, vlen)
    size = 1 << c.eew
    base_value = bounded(c.base, c.authority)
    if c.int_mode:
        # The base register is an address: its capability must not matter.
        base_value = pack(c.base, 0, False)
    assert base_value is not None, c
    step = c.leading if c.form == "tile" else c.stride
    regs = {PTR: base_value, 11: pack(step & MASK64, 0, False)}
    vregs = {0: (1 << vlen) - 1 if c.mask is None else c.mask}
    if c.form == "indexed":
        image = b"".join(v.to_bytes(1 << c.ieew, "little") for v in c.indices)
        for k in range(8):
            chunk = image[k * vlen // 8 : (k + 1) * vlen // 8]
            vregs[16 + k] = int.from_bytes(chunk, "little")
    put(
        dut,
        clk=0,
        rst=int(reset),
        head_tag=3,
        rob_empty=0,
        head_safe=1,
        head_is_vmem=1,
        head_insn=c.insn(),
        head_vmt_idx=2,
        flush_all=0,
        fatal_stop=0,
        commit_valid=0,
        commit_tag=3,
        commit_exception=0,
        vec_idle=int(not c.prepare),
        prepare_enable=int(bool(c.prepare)),
        span_admit=int(c.prepare == "admit"),
        csr_wb_pending=0,
        sq_committed_empty=1,
        int_take_armed=0,
        vl=c.vl,
        vtype=(c.eew << 3) | c.vlmul,
        vstart=c.vstart,
        rf_read_data=0,
        vrf_read_data=vregs[0],
        translate=int(c.translate),
        eff_priv_u=int(c.user),
        sum=int(c.sum),
        mxr=int(c.mxr),
        pm_mode=PM_MODES[c.pmlen],
        tlb_invalidate=0,
        walk_req_ready=1,
        walk_resp_valid=0,
        walk_resp=0,
        grant=1,
        vmu_done=0,
        vmu_fatal=0,
        unc_port_ready=1,
        unc_resp_valid=0,
        unc_resp_data=0,
        unc_resp_error=0,
    )
    if RVY_HYBRID:
        put(
            dut,
            rvy_int_mode=int(c.int_mode),
            rvy_ddc_acc=ddc_view(
                c.authority if c.int_mode else Authority(0, 0, tag=False)
            ),
            rvy_ddc_settling=0,
        )
    if reset:
        await edge(dut)
        await edge(dut)
        put(dut, rst=0)
    # Place, field and the physical addresses of the first and the last byte.
    seen: list[tuple[int, int, int, int]] = []
    order = [
        (place, f, c.physical(first), c.physical(first + size - 1))
        for place, f, first in want.accesses
    ]
    vrf_address = 0
    walk = None
    vmu_done_at = beat_at = commit_at = None
    completion = None
    refused_at: int | None = None
    for cycle in range(60 * vlen):
        put(
            dut,
            head_is_vmem=int(commit_at is None or cycle < commit_at),
            walk_resp_valid=0,
            vmu_done=0,
            unc_resp_valid=0,
            commit_valid=int(commit_at == cycle),
            vrf_read_data=vregs.get(vrf_address, 0),
            tlb_invalidate=int(c.invalidate and cycle % 11 == 7),
            vec_idle=int(
                not c.prepare or (cycle > 30 and c.prepare == "drain") or cycle > 90
            ),
        )
        if c.invalidate and cycle % 11 == 7:
            walk = None
        if walk is not None and walk[0] == cycle:
            leaf = Page(walk[1]) if c.pages is None else c.pages[walk[1]]
            put(
                dut,
                walk_resp_valid=1,
                walk_resp=pack_struct(
                    PTW_RESP_FIELDS,
                    {"vpn": walk[1], "ppn": leaf.frame}
                    | {f"perm_{right}": 1 for right in leaf.rights},
                ),
            )
            walk = None
        if vmu_done_at == cycle:
            put(dut, vmu_done=1)
        if beat_at == cycle:
            put(dut, unc_resp_valid=1)
        await Timer(1, unit="ns")
        put(dut, rf_read_data=regs.get(int(dut.o_rf_read_addr.value), 0))
        if int(dut.o_vrf_read_en.value):
            vrf_address = int(dut.o_vrf_read_addr.value)
        await Timer(1, unit="ns")
        if int(dut.o_walk_req_valid.value) and not int(dut.i_tlb_invalidate.value):
            vpn = int(dut.o_walk_vpn.value)
            assert vpn in want.pages, f"walk of page {vpn:#x} without a check: {c}"
            walk = (cycle + 2, vpn)
            want.walks.append(vpn)
        if int(dut.o_vmt_range_valid.value) and c.form in (
            "unit",
            "whole",
            "mask",
            "tile",
        ):
            # A span whose second page is refused performs what the first holds.
            assert want.fault is None or (want.refused_page and want.accesses), (
                f"a refused span published its range: {c}"
            )
        if int(dut.o_desc_valid.value):
            assert int(dut.o_desc_is_store.value) == c.store
            assert int(dut.o_desc_eew_log2.value) == c.eew
            first, last = (
                int(dut.o_desc_first_elem.value),
                int(dut.o_desc_last_elem.value),
            )
            offset = int(dut.o_desc_page_offset.value)
            step = 8 if int(dut.o_desc_stride2.value) else size
            active = int(dut.o_desc_active_mask.value)
            regs_per_field = 1 << max(0, c.vlmul if c.vlmul < 4 else 0)
            which = (int(dut.o_desc_vd_vs3.value) - 8) // regs_per_field
            if c.form == "whole":
                which = 0
            frames = [int(p.value) << 12 for p in (dut.o_desc_ppn0, dut.o_desc_ppn1)]
            for i in range(first, last + 1):
                if not active >> i & 1:
                    continue
                at = offset + (i - first) * step
                low, high = (frames[b >> 12] | b & 0xFFF for b in (at, at + size - 1))
                seen.append((i, which, low, high))
            if int(dut.o_desc_free_vmt_on_done.value):
                want.spans += 1
                # It lists a tile's elements by their register places.
                order.sort()
            else:
                vmu_done_at = cycle + 2
        if int(dut.o_unc_req_valid.value):
            assert int(dut.o_unc_req_write.value) == c.store
            assert int(dut.o_unc_req_size.value) == c.eew
            place, which = order[len(seen)][:2] if len(seen) < len(order) else (-1, -1)
            at = int(dut.o_unc_req_addr.value)
            seen.append((place, which, at, at + size - 1))
            beat_at = cycle + 2
        assert seen == order[: len(seen)], (c, seen, want)
        packet = unpack_struct(FU_COMPLETE_FIELDS, int(dut.o_vhead_complete.value))
        if packet["valid"] and completion is None:
            completion = cycle
            assert packet["exception"] == int(want.fault is not None), (c, want)
            if want.fault is not None:
                load, store = (
                    (ACCESS_LOAD, ACCESS_STORE)
                    if want.unmapped
                    else (PAGE_LOAD, PAGE_STORE)
                    if want.refused_page
                    else (CAUSE_LOAD, CAUSE_STORE)
                )
                assert packet["exc_cause"] == (store if c.store else load), (c, want)
                assert packet["value"] == want.fault[1], (c, hex(packet["value"]), want)
                assert int(dut.o_vmem_fault_vstart_valid.value)
                assert int(dut.o_vmem_fault_vstart.value) == want.fault[0], (c, want)
                assert seen == order, (c, seen, want)
                refused_at = cycle
            else:
                commit_at = cycle + 3
        if commit_at == cycle:
            assert int(dut.o_vl_trim_valid.value) == int(want.trim is not None), (
                c,
                want,
            )
            if want.trim is not None:
                assert int(dut.o_vl_trim.value) == want.trim, (c, want)
            assert seen == order, (c, seen, want)
        if commit_at is not None and cycle > commit_at + 1:
            break
        if refused_at is not None and cycle > refused_at + 6:
            break
        await edge(dut)
    else:
        raise AssertionError(f"no completion: {c}")
    if refused_at is not None:
        # The trap empties the head.
        put(dut, head_is_vmem=0, flush_all=1)
        await edge(dut)
        put(dut, flush_all=0)
        await edge(dut)
    return want


async def change_pages(dut: Any) -> None:
    """Discard the translations between two instructions, as SFENCE.VMA does."""
    put(dut, tlb_invalidate=1)
    await edge(dut)
    put(dut, tlb_invalidate=0)


FORMS = ("unit", "whole", "mask", "strided", "indexed", "ff")

# Tiles as SEW, LMUL, transposed, lines and leading dimension: SEW and LMUL as
# in vtype, no lines meaning every line, leading dimension 0 the natural one.
# The first four cover one gapless range, the others leave gaps, overlap or
# reach the last register of a group.
TILES = (
    (0, 0, False, 2, 0),
    (3, 0, False, 0, 0),
    (2, 0, True, 3, 5),
    (2, 1, True, 0, 0),
    (0, 1, False, 3, 11),
    (1, 0, False, 2, 5),
    (1, 2, True, 2, 0),
    (2, 3, False, 2, 9),
    (3, 1, True, 2, 7),
    (3, 2, False, 2, 1),
)


def tile_shape(vlen: int, sew: int, lmul: int) -> tuple[int, int]:
    """Return the elements of a line and the most lines of a tile."""
    lam = frost_lambda(8 << sew)
    return lam << lmul, (vlen >> 3 >> sew) // lam


def tile(vlen: int, shape: tuple[int, int, bool, int, int], base: int) -> Case:
    """Make a tile load of one shape with an authority over all of memory."""
    sew, lmul, transpose, lines, leading = shape
    line, most = tile_shape(vlen, sew, lmul)
    lines = min(lines or most, most)
    return Case(
        "tile",
        Authority(0, 1 << 64),
        base=base,
        eew=sew,
        vlmul=lmul,
        vl=lines * line,
        transpose=transpose,
        leading=leading,
    )


def tile_is_span(c: Case, vlen: int) -> bool:
    """Say whether a prepared, unmasked tile from element 0 is one byte range."""
    line, most = tile_shape(vlen, c.eew, c.vlmul)
    leading = c.leading or (most if c.transpose else line)
    lam = frost_lambda(8 << c.eew)
    return tile_linear_span_eligible(
        not c.transpose, lam, 1 << c.vlmul, leading, c.vl // line, most
    )


def extent(c: Case, vlen: int) -> tuple[int, int]:
    """Return the first byte of a tile and the byte after its last."""
    addresses = [a for _, a in tile_elements(c, vlen)]
    return min(addresses), max(addresses) + (1 << c.eew)


@cocotb.test(skip=not RVY)
async def test_fault_position(dut: Any) -> None:
    """Every form faults on its first, a middle and its last element, exactly."""
    vlen = len(dut.i_vrf_read_data)
    for int_mode in (False, True) if RVY_HYBRID else (False,):
        for form in FORMS:
            for store in (False, True) if form != "ff" else (False,):
                for region in (DDR + 0x40, DDR + 0xFF0, LOW_RAM):
                    c = Case(
                        form,
                        Authority(region, region),
                        base=region,
                        store=store,
                        eew=0 if form == "mask" else 2,
                        vl=64 if form == "mask" else 8,
                        vlmul=0 if form == "mask" else 2,
                        stride=8,
                        indices=(0, 4, 8, 12, 16, 20, 24, 28),
                        ieew=2,
                        int_mode=int_mode,
                    )
                    whole = model(replace(c, authority=Authority(0, 1 << 64)), vlen)
                    ends = [a + (1 << c.eew) for _, _, a in whole.accesses]
                    for k in (0, len(ends) // 2, len(ends) - 1):
                        # One byte short of element k, then exactly past it.
                        for top in (ends[k] - 1, ends[k]):
                            await run(dut, replace(c, authority=Authority(region, top)))
                    # The first byte below the base: every element is refused
                    # from the first, or, for a masked-off one, from the next.
                    below = Authority(region + 1, region + 0x200)
                    want = await run(dut, replace(c, authority=below))
                    assert want.fault is not None and want.fault[0] == 0


@cocotb.test(skip=not RVY)
async def test_static_refusal(dut: Any) -> None:
    """Refuse no tag, a seal, no R for a load and no W for a store."""
    ok = Authority(DDR, DDR + 0x200)
    for form in FORMS:
        for store in (False, True) if form != "ff" else (False,):
            c = Case(form, ok, store=store, stride=8, indices=(0, 8, 16, 24), ieew=0)
            c = replace(c, vl=32) if form == "mask" else c
            assert (await run(dut, c)).fault is None
            for bad in (
                replace(ok, tag=False),
                replace(ok, sealed=True),
                replace(ok, write=False) if store else replace(ok, read=False),
            ):
                assert (await run(dut, replace(c, authority=bad))).fault == (0, DDR)
            other = replace(ok, read=False) if store else replace(ok, write=False)
            assert (await run(dut, replace(c, authority=other))).fault is None


@cocotb.test(skip=not RVY)
async def test_inactive_elements(dut: Any) -> None:
    """Elements masked off, ahead of vstart or past vl are not checked."""
    middle = Authority(DDR + 8, DDR + 24)
    for form in ("unit", "strided", "indexed", "ff"):
        c = Case(
            form,
            middle,
            eew=2,
            vl=8,
            vlmul=2,
            stride=4,
            indices=tuple(range(0, 32, 4)),
            mask=0b00111100,
        )
        for store in (False, True) if form != "ff" else (False,):
            want = await run(dut, replace(c, store=store))
            assert want.fault is None and want.trim is None and len(want.accesses) == 4
            want = await run(dut, replace(c, store=store, mask=None, vstart=2, vl=6))
            assert want.fault is None and len(want.accesses) == 4
            # The mask's last element is refused, the ones before it done.
            want = await run(dut, replace(c, store=store, mask=0b01111100))
            assert (want.fault or (want.trim,))[0] == 6 and len(want.accesses) == 4
            # No active element: nothing is checked, whatever the authority.
            none = replace(middle, tag=False)
            idle = replace(c, store=store, authority=none)
            for empty in (
                replace(idle, vl=0),
                replace(idle, mask=0),
                replace(idle, mask=0b11, vstart=2),
            ):
                want = await run(dut, empty)
                assert want.fault is None and not want.accesses


@cocotb.test(skip=not RVY)
async def test_segments(dut: Any) -> None:
    """A segment is refused whole; its trap value is its first refused field."""
    for form in ("unit", "strided", "indexed", "ff"):
        for store in (False, True) if form != "ff" else (False,):
            for nf in (2, 3, 5, 8):
                for base in (DDR + 0x100, DDR + 0xFF8, LOW_RAM):
                    size = 4 * nf
                    c = Case(
                        form,
                        Authority(base, base),
                        base=base,
                        store=store,
                        eew=2,
                        nf=nf,
                        vl=3,
                        stride=size,
                        indices=(0, size, 2 * size),
                    )
                    for refused in range(nf):
                        for segment in (0, 1):
                            top = base + segment * size + 4 * refused + 3
                            want = await run(
                                dut, replace(c, authority=Authority(base, top))
                            )
                            assert len(want.accesses) == segment * nf
                            if want.fault is not None:
                                assert want.fault == (segment, top - 3)
                    want = await run(
                        dut, replace(c, authority=Authority(base + 1, base + 256))
                    )
                    assert want.fault == (0, base)


@cocotb.test(skip=not RVY)
async def test_sector_groups(dut: Any) -> None:
    """A group never carries an element past the bounds of its first."""
    vlen = len(dut.i_vrf_read_data)
    for form, stride, eew in (
        ("ff", 0, 0),
        ("ff", 0, 1),
        ("ff", 0, 2),
        ("strided", 8, 2),
    ):
        step = stride or 1 << eew
        for start in (0, 2 * step, 32 - step):
            base = DDR + 0x200 + start
            for count in range(1, 64 // step + 1):
                top = base + (count - 1) * step + (1 << eew)
                for slack in (0, -1):
                    c = Case(
                        form,
                        Authority(base, top + slack),
                        base=base,
                        eew=eew,
                        vl=min(64 // step + 2, vlen >> eew),
                        vlmul=3,
                        stride=stride,
                    )
                    await run(dut, c)


@cocotb.test(skip=not RVY)
async def test_stride_span(dut: Any) -> None:
    """With STRIDE_SPAN an allowed stride-8 word load is one span, a refused one a run."""
    if not vector_option(dut, "STRIDE_SPAN"):
        return
    vlen = len(dut.i_vrf_read_data)
    modes = (False, True) if RVY_HYBRID else (False,)
    for int_mode, translate, prepare in product(modes, (False, True), ("", "drain")):
        for vl in (2, 5, vlen // 32, vlen // 8):
            base = DDR + 0x204
            end = base + (vl - 1) * 8 + 4
            c = Case(
                "strided",
                Authority(base, end),
                base=base,
                eew=2,
                vl=vl,
                vlmul=2,
                stride=8,
                int_mode=int_mode,
                translate=translate,
                prepare=prepare,
            )
            want = await run(dut, c)
            assert want.fault is None and want.spans == 1, (c, want.spans)
            for first, top, element in (
                (base, end - 1, vl - 1),  # the last byte of the last word
                (base, end - 4, vl - 1),  # in the gap ahead of the last word
                (base + 1, end, 0),
            ):
                want = await run(dut, replace(c, authority=Authority(first, top)))
                assert want.fault is not None and want.fault[0] == element
                assert not want.spans, (c, want.spans)
            # Across a page the load is a run, checked element by element.
            paged = replace(c, base=DDR + 0xFFC, authority=Authority(0, 1 << 64))
            want = await run(dut, paged)
            assert want.fault is None and not want.spans


@cocotb.test(skip=not RVY)
async def test_translation(dut: Any) -> None:
    """The check precedes walks and reuse, and a non-canonical address fails it."""
    for form in ("unit", "strided", "indexed", "ff"):
        c = Case(
            form,
            Authority(DDR + 0xF00, DDR + 0x1100),
            base=DDR + 0xFF0,
            eew=3,
            vl=8,
            vlmul=3,
            stride=8,
            indices=tuple(range(0, 64, 8)),
            translate=True,
        )
        for store in (False, True) if form != "ff" else (False,):
            for invalidate in (False, True):
                c = replace(c, store=store, invalidate=invalidate)
                assert (await run(dut, c)).fault is None
                # Refused on the first page, at its end, and on the second.
                for limit in (0xFF8, 0x1000, 0x1008, 0x1011):
                    a = Authority(DDR + 0xF00, DDR + limit)
                    await run(dut, replace(c, authority=a))
                # Nothing is walked for an element that is refused at once.
                untagged = Authority(DDR + 0xF00, DDR + 0x1100, tag=False)
                assert not (await run(dut, replace(c, authority=untagged))).accesses
    # In bounds, but not a valid address: a capability fault, with no walk.
    hole = 1 << 38
    for form in ("unit", "strided", "indexed", "ff"):
        a = Authority(hole - 64, hole + 64)
        c = Case(form, a, base=hole, eew=3, vl=2, vlmul=1, stride=16, translate=True)
        want = await run(dut, replace(c, indices=(0, 16)))
        assert want.fault == (0, hole)


@cocotb.test(skip=not RVY)
async def test_kept_translations(dut: Any) -> None:
    """A translation kept for the next instruction keeps its frame and rights."""
    vlen = len(dut.i_vrf_read_data)
    low, high = DDR >> 12, (DDR >> 12) + 1
    page = high << 12
    span = Case(
        "unit",
        Authority(DDR + 0xF00, DDR + 0x1100),
        base=page - 16,
        eew=2,
        vl=8,
        vlmul=2,
        translate=True,
    )
    shapes = [
        span,
        replace(span, prepare="drain"),
        # An element on both pages, then some on the second alone.
        replace(span, form="strided", base=page - 2, stride=4),
        replace(span, form="indexed", base=page - 2, ieew=2, indices=(0, 4) * 4),
        # Segments with a field on each page.
        replace(span, form="strided", base=page - 4, nf=2, vl=3, vlmul=0),
    ]
    if matrix_profile(vlen).tile:
        # A tile that is one span. One that runs by element starts with no page.
        t = tile(vlen, TILES[1], page - 8)
        whole = Authority(*extent(t, vlen))
        shapes.append(replace(t, authority=whole, translate=True, prepare="drain"))
    for shape, int_mode in product(shapes, (False, True) if RVY_HYBRID else (False,)):
        shape = replace(shape, int_mode=int_mode)
        # The second page may only be read.
        load = replace(shape, pages={low: Page(0x83123), high: Page(0x84567, "r")})
        want = await run(dut, load)
        assert want.fault is None and want.walks == [low, high], (load, want)
        want = await run(dut, load, reset=False)
        assert want.fault is None and not want.walks, (load, want)
        # A store uses the first page's translation again. The second refuses it.
        want = await run(dut, replace(load, store=True), reset=False)
        assert want.fault is not None and want.fault[1] == page, (load, want)
        assert want.refused_page and want.walks[0] == high, (load, want)
        # The trap has discarded both. Then the pages move, and both may be written.
        want = await run(dut, load, reset=False)
        assert want.fault is None and want.walks == [low, high], (load, want)
        await change_pages(dut)
        moved = replace(shape, pages={low: Page(0x85002), high: Page(0x86001)})
        want = await run(dut, moved, reset=False)
        assert want.fault is None and want.walks == [low, high], (moved, want)
        want = await run(dut, replace(moved, store=True), reset=False)
        assert want.fault is None and not want.walks, (moved, want)
        # A change of the masking mode discards both. The ignored bits do not matter.
        for pmlen in (7, 16, 0) if int_mode else ():
            ignored = 0x55 << 57 if pmlen else 0
            tagged = replace(moved, pmlen=pmlen, base=moved.base | ignored)
            want = await run(dut, tagged, reset=False)
            assert want.fault is None and want.walks == [low, high], (tagged, want)
            want = await run(dut, replace(tagged, store=True), reset=False)
            assert want.fault is None and not want.walks, (tagged, want)
        # What only MXR, SUM or U-mode allows ends with it.
        for context, first, second, refused in (
            (replace(shape, mxr=True), "rwd", "x", page),
            (replace(shape, sum=True), "rwd", "rwdu", page),
            (replace(shape, user=True), "rwdu", "rwdu", shape.base),
        ):
            pages = {low: Page(0x83123, first), high: Page(0x84567, second)}
            allowed = replace(context, pages=pages)
            want = await run(dut, allowed)
            assert want.fault is None and want.walks == [low, high], (allowed, want)
            want = await run(dut, replace(shape, pages=pages), reset=False)
            assert want.refused_page and want.walks[0] == low, (allowed, want)
            assert want.fault is not None and want.fault[1] == refused, (allowed, want)


@cocotb.test(skip=not RVY)
async def test_preparation(dut: Any) -> None:
    """A span prepared beside older vector work is checked like any other."""
    for prepare in ("drain", "admit"):
        for translate in (False, True):
            for store in (False, True):
                for base in (DDR + 0x80, DDR + 0xFF8):
                    good = Authority(base, base + 32)
                    c = Case(
                        "unit",
                        good,
                        base=base,
                        eew=2,
                        vl=8,
                        vlmul=2,
                        store=store,
                        translate=translate,
                        prepare=prepare,
                    )
                    assert (await run(dut, c)).fault is None
                    for length in (0, 3, 4, 19, 31):
                        want = await run(
                            dut, replace(c, authority=Authority(base, base + length))
                        )
                        assert want.fault is not None and want.fault[0] == length // 4


@cocotb.test(skip=not RVY_HYBRID)
async def test_pointer_masking(dut: Any) -> None:
    """Each address is masked, then checked: bounds, fields and the space's end."""
    for pmlen in (7, 16):
        end = 1 << (64 - pmlen)
        tag = 0xA5C3 << 48 & ~(end - 1) & MASK64
        for form in FORMS:
            for store in (False, True) if form != "ff" else (False,):
                for region in (DDR + 0x40, DDR + 0xFF0, LOW_RAM):
                    for translate in (False, True) if region >= DDR else (False,):
                        c = Case(
                            form,
                            Authority(region, region + 0x200),
                            base=tag | region,
                            store=store,
                            eew=0 if form == "mask" else 2,
                            vl=64 if form == "mask" else 8,
                            vlmul=0 if form == "mask" else 2,
                            stride=end + 4,  # another tag for each element
                            indices=tuple(range(0, 32, 4)),
                            ieew=2,
                            int_mode=True,
                            translate=translate,
                            pmlen=pmlen,
                        )
                        assert (await run(dut, c)).fault is None
                        # The third element's last byte out of bounds.
                        size = 1 << c.eew
                        short = Authority(region, region + 3 * size - 1)
                        want = await run(dut, replace(c, authority=short))
                        if form == "ff":
                            assert want.trim == 2
                        else:
                            assert want.fault == (2, region + 2 * size)
                        # ddc around the pointer as it is.
                        around = Authority(tag | region, (tag | region) + 0x200)
                        want = await run(dut, replace(c, authority=around))
                        assert want.fault == (0, region)
        # The end of the masked space without translation: elements and fields
        # on both sides, and one across it.
        whole = Authority(0, end)
        first_page, last_page = Authority(0, 4096), Authority(end - 4096, end)
        past_end = Authority(end - 4096, end + 4096)
        infinite = Authority(0, 1 << 64)
        for form in ("unit", "strided", "indexed", "ff"):
            for store in (False, True) if form != "ff" else (False,):
                for nf in (1, 2, 3, 8):
                    for back in range(1, 4 * nf + 4, 3):
                        c = Case(
                            form,
                            whole,
                            base=tag | (end - back),
                            store=store,
                            eew=2,
                            nf=nf,
                            vl=2,
                            stride=4 * nf,
                            indices=(0, 4 * nf),
                            int_mode=True,
                            pmlen=pmlen,
                        )
                        for a in (whole, first_page, last_page, past_end, infinite):
                            want = await run(dut, replace(c, authority=a))
                            assert want.fault is not None and not want.accesses
                            assert want.unmapped or a != infinite


@cocotb.test(skip=not RVY)
async def test_tile_bounds(dut: Any) -> None:
    """A tile may end at the bound; one element beyond it is refused."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    for int_mode in (False, True) if RVY_HYBRID else (False,):
        for shape in TILES:
            for store in (False, True):
                for region in (DDR + 0x40, DDR + 0xFF0, LOW_RAM):
                    c = tile(vlen, shape, region)
                    c = replace(c, store=store, int_mode=int_mode)
                    size = 1 << c.eew
                    low, high = extent(c, vlen)
                    exact = Authority(low, high)
                    want = await run(dut, replace(c, authority=exact))
                    assert want.fault is None and len(want.accesses) == c.vl
                    # Without the last element's last byte, then without the element.
                    for top in (high - 1, high - size):
                        short = replace(c, authority=Authority(low, top))
                        want = await run(dut, short)
                        assert want.fault == (c.vl - 1, high - size), (short, want)
                    above = replace(c, authority=Authority(low + 1, high))
                    assert (await run(dut, above)).fault == (0, low)
                    # Refused whatever the address is.
                    for bad in (
                        replace(exact, tag=False),
                        replace(exact, sealed=True),
                        replace(exact, write=False)
                        if store
                        else replace(exact, read=False),
                    ):
                        want = await run(dut, replace(c, authority=bad))
                        assert want.fault == (0, region) and not want.accesses
                    other = (
                        replace(exact, read=False)
                        if store
                        else replace(exact, write=False)
                    )
                    assert (await run(dut, replace(c, authority=other))).fault is None


@cocotb.test(skip=not RVY)
async def test_tile_spans(dut: Any) -> None:
    """A gapless tile is one checked range; refused, it starts again by element."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    spans = 0
    modes = (False, True) if RVY_HYBRID else (False,)
    for int_mode, translate, prepare in product(
        modes, (False, True), ("drain", "admit")
    ):
        for shape in TILES:
            for base in (DDR + 0x80, DDR + 0xFF8):
                c = tile(vlen, shape, base)
                c = replace(
                    c,
                    store=prepare == "admit",
                    int_mode=int_mode,
                    translate=translate,
                    prepare=prepare,
                )
                size = 1 << c.eew
                low, high = extent(c, vlen)
                want = await run(dut, replace(c, authority=Authority(low, high)))
                assert want.fault is None, (c, want)
                assert want.spans == int(tile_is_span(c, vlen)), (c, want)
                spans += want.spans
                for top in (high - 1, low + size, low + size - 1):
                    short = replace(c, authority=Authority(low, top))
                    want = await run(dut, short)
                    assert want.fault is not None and not want.spans, (short, want)
    assert spans >= 4 * 2 * 4 * len(modes), spans


@cocotb.test(skip=not RVY)
async def test_tile_pages(dut: Any) -> None:
    """The check of a tile that crosses a page precedes each page's walk."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    page = DDR + 0x1000
    for shape in TILES:
        for store in (False, True):
            for prepare in ("", "drain"):
                # The page starts at the second element, or inside it.
                size = 1 << shape[0]
                for back in sorted({size, 2 * size - 1}):
                    c = tile(vlen, shape, page - back)
                    c = replace(c, store=store, translate=True, prepare=prepare)
                    low, high = extent(c, vlen)
                    assert low < page < high
                    for invalidate in (False, True):
                        c = replace(c, invalidate=invalidate and not prepare)
                        good = replace(c, authority=Authority(low, high))
                        assert (await run(dut, good)).fault is None
                        for top in (page - 1, page, page + 1, page + size, high - 1):
                            a = Authority(low, top)
                            want = await run(dut, replace(c, authority=a))
                            assert (want.fault is None) == (top >= high)
                    bad = Authority(low, high, tag=False)
                    want = await run(dut, replace(c, authority=bad))
                    assert want.fault == (0, low) and not want.accesses


@cocotb.test(skip=not RVY)
async def test_tile_restart(dut: Any) -> None:
    """A tile resumes at the refused element and checks none ahead of vstart."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    for int_mode in (False, True) if RVY_HYBRID else (False,):
        for shape in TILES:
            for store in (False, True):
                c = tile(vlen, shape, DDR + 0x7C0)
                c = replace(c, store=store, int_mode=int_mode)
                size = 1 << c.eew
                low, high = extent(c, vlen)
                line = tile_shape(vlen, c.eew, c.vlmul)[0]
                addresses = [a for _, a in tile_elements(c, vlen)]
                for stop in sorted({1, line - 1, line, line + 1, c.vl - 1} - {0}):
                    if stop >= c.vl:
                        continue
                    # Allow the elements ahead of `stop`, and mask off any of
                    # them that a gap or an overlap puts beyond it.
                    top = addresses[stop] + size - 1
                    narrow = Authority(low, top)
                    ahead = sum(
                        1 << i for i in range(stop) if addresses[i] + size <= top
                    )
                    mask = ahead | (1 << c.vl) - (1 << stop)
                    first = replace(c, authority=narrow, mask=mask)
                    want = await run(dut, first)
                    assert want.fault == (stop, addresses[stop]), (first, want)
                    assert len(want.accesses) == ahead.bit_count()
                    # The same bounds refuse it again, with no access.
                    want = await run(dut, replace(first, vstart=stop))
                    assert want.fault == (stop, addresses[stop])
                    assert not want.accesses
                    # Bounds of the remaining elements alone finish the tile.
                    rest = addresses[stop:]
                    wide = Authority(min(rest), max(rest) + size)
                    last = replace(c, authority=wide, vstart=stop)
                    if not int_mode and bounded(c.base, wide) is None:
                        last = replace(last, authority=Authority(low, high))
                    want = await run(dut, last)
                    assert want.fault is None and len(want.accesses) == len(rest)
                # Nothing is checked when no element is active.
                none = Authority(low, high, tag=False)
                for idle in (
                    replace(c, authority=none, mask=0),
                    replace(c, authority=none, mask=1, vstart=1),
                    replace(c, authority=none, vl=0),
                ):
                    want = await run(dut, idle)
                    assert want.fault is None and not want.accesses


@cocotb.test(skip=not RVY_HYBRID)
async def test_tile_integer_pointer(dut: Any) -> None:
    """In Integer Pointer Mode ddc's bounds hold for a tile at an integer address."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    for pmlen, prepare, translate in product(
        (0, 7, 16), ("", "drain", "admit"), (False, True)
    ):
        end = 1 << (64 - pmlen)
        ignored = 0xA5C3 << 48 & ~(end - 1) & MASK64
        for shape in TILES:
            store = shape[1] == 0 or prepare == "admit"
            region = DDR + 0x3F0
            c = tile(vlen, shape, region)
            size = 1 << c.eew
            low, high = extent(c, vlen)
            c = replace(
                c,
                base=ignored | region,
                # Another ignored part for each line.
                leading=c.leading + (end >> c.eew if pmlen and c.leading else 0),
                store=store,
                int_mode=True,
                prepare=prepare,
                translate=translate,
                pmlen=pmlen,
            )
            want = await run(dut, replace(c, authority=Authority(low, high)))
            assert want.fault is None and len(want.accesses) == c.vl
            want = await run(dut, replace(c, authority=Authority(low, high - 1)))
            assert want.fault == (c.vl - 1, high - size), (c, want)
            want = await run(dut, replace(c, authority=Authority(low + 1, high)))
            assert want.fault == (0, low), (c, want)
            if pmlen:
                # ddc around the pointer as it is, ignored bits and all.
                around = Authority(ignored | low, ignored | high)
                want = await run(dut, replace(c, authority=around))
                assert want.fault == (0, low), (c, want)
                # At the end of the masked space there is no memory.
                for a in (Authority(0, end), Authority(0, 1 << 64)):
                    last = replace(
                        c, base=ignored | end - 1, translate=False, authority=a
                    )
                    want = await run(dut, last)
                    assert want.fault is not None and not want.accesses


@cocotb.test(skip=not RVY)
async def test_tile_random(dut: Any) -> None:
    """Compare random tiles, masks, restarts and authorities with the model."""
    vlen = len(dut.i_vrf_read_data)
    if not matrix_profile(vlen).tile:
        return
    rng = random.Random(20261229)
    tally: Counter[str] = Counter()
    while tally["cases"] < 700:
        sew, lmul = rng.randrange(4), rng.randrange(4)
        transpose = rng.random() < 0.5
        line, most = tile_shape(vlen, sew, lmul)
        lines = rng.randint(1, max(1, min(most, 48 // line)))
        natural = most if transpose else line
        leading = rng.choice(
            (0, 0, natural, natural + rng.randrange(1, 12), rng.randrange(1, 9))
        )
        if rng.random() < 0.1:
            leading = MASK64 + 1 - natural  # each line below the one before it
        regions = [DDR + 0x4400, DDR + 0x5FC0, LOW_RAM + 0x2400, LOW_RAM + 0x1F80]
        prepare = ["", "drain", "admit"]
        if rng.random() < 0.4:
            # Without gaps, prepared and in cached memory: one span if allowed.
            sew, lmul, transpose, lines, leading = rng.choice(TILES[:4])
            regions, prepare = regions[:2], prepare[1:]
        region = rng.choice(regions)
        aligned = region < DDR
        base = region + (rng.randrange(8) * 8 if aligned else rng.randrange(64))
        c = tile(vlen, (sew, lmul, transpose, lines, leading), base)
        size = 1 << sew
        c = replace(
            c,
            store=rng.random() < 0.5,
            vstart=rng.choice((0, 0, 0, rng.randrange(c.vl))),
            mask=rng.getrandbits(vlen) if rng.random() < 0.3 else None,
            translate=rng.random() < 0.5 and not aligned,
            int_mode=RVY_HYBRID and rng.random() < 0.5,
            prepare=rng.choice(prepare),
        )
        free = model(c, vlen)
        a = c.authority
        if free.accesses and rng.random() < 0.95:
            low = min(v for _, _, v in free.accesses)
            high = max(v for _, _, v in free.accesses) + size
            pick = rng.choice(free.accesses)[2] + rng.choice((0, 1, size, size - 1))
            lo, hi = rng.choice(
                ((low, high), (low, high), (low, pick), (pick, high), (low + 1, high))
            )
            a = Authority(lo, max(lo, hi))
        if rng.random() < 0.05:
            a = replace(a, **{rng.choice(("tag", "read", "write")): False})
        if not c.int_mode and bounded(c.base, a) is None:
            continue
        c = replace(c, authority=a)
        if c.int_mode and rng.random() < 0.5:
            pmlen = rng.choice((7, 16))
            ignored = rng.getrandbits(pmlen) << (64 - pmlen)
            c = replace(c, pmlen=pmlen, base=c.base | ignored)
        want = await run(dut, c)
        tally["cases"] += 1
        tally["fault" if want.fault else "done"] += 1
        tally["late fault"] += bool(want.fault and want.accesses)
        tally["span"] += want.spans
        tally["masked"] += bool(c.pmlen)
        tally["integer"] += c.int_mode
        tally["restart"] += bool(c.vstart and want.accesses)
        tally["pages"] += len({v >> 12 for _, _, v in want.accesses}) > 1
    dut._log.info("random tiles: %s", dict(sorted(tally.items())))
    for kind in ("done", "fault"):
        assert tally[kind] >= 150, tally
    for kind in ("late fault", "span", "restart", "pages"):
        assert tally[kind] >= 25, tally
    assert not RVY_HYBRID or min(tally["masked"], tally["integer"]) >= 100, tally


@cocotb.test(skip=not RVY)
async def test_random_pages(dut: Any) -> None:
    """Compare random instructions that share a changing page table with the model."""
    seed = 20261230
    dut._log.info("random pages: seed %d", seed)
    rng = random.Random(seed)
    vlen = len(dut.i_vrf_read_data)
    region = DDR + 0x4000
    tally: Counter[str] = Counter()

    def table() -> dict[int, Page]:
        """Map every page that a case can reach to a frame of its own."""
        first = (region >> 12) - 8
        frames = rng.sample(range(0x90000, 0x90100), 24)
        rights = ("rwd", "rwd", "rwd", "r", "rw", "x", "rwdu", "rwdu")
        return {first + i: Page(f, rng.choice(rights)) for i, f in enumerate(frames)}

    pages, mxr, user_pages, pmlen = table(), False, False, 0
    kept: tuple[bool, bool, int] | None = None  # the settings of the last case
    for number in range(1000):
        if rng.random() < 0.1:
            pages = table()
            await change_pages(dut)
            kept = None
        if rng.random() < 0.1:
            if rng.choice(("mxr", "sum")) == "mxr":
                mxr = not mxr
            else:
                user_pages = not user_pages
        if RVY_HYBRID and rng.random() < 0.1:
            pmlen = rng.choice((0, 0, 7, 16))
        form = rng.choice(("unit", "strided", "indexed", "ff", "ff", "tile"))
        base = region + 0x1000 * rng.randrange(3) + rng.randrange(-40, 24)
        nf, eew, vlmul = rng.choice((1, 1, 1, 2, 3)), rng.randrange(4), 1
        if form == "tile" and matrix_profile(vlen).tile:
            c = replace(tile(vlen, rng.choice(TILES), base), pages=pages)
        else:
            form = "unit" if form == "tile" else form
            c = Case(
                form,
                Authority(0, 1 << 64),
                base=base,
                eew=eew,
                nf=nf,
                vl=rng.randint(1, min(12, (vlen >> 3 >> eew) << vlmul)),
                stride=rng.choice((0, 8, (nf << eew) + 1, 0x400, 0xFF8, -0x7FC)),
                indices=tuple(rng.choice((0, 9, 0xFF0, 0x1004)) for _ in range(12)),
                ieew=1,
                vlmul=vlmul,
                pages=pages,
            )
        c = replace(
            c,
            store=form != "ff" and rng.random() < 0.5,
            mask=rng.getrandbits(vlen) if rng.random() < 0.2 else None,
            translate=True,
            int_mode=RVY_HYBRID and rng.random() < 0.5,
            prepare=rng.choice(("", "", "drain", "admit")),
            mxr=mxr,
            sum=user_pages,
        )
        if rng.random() < 0.15:
            # Bounds that end near the base: some elements are refused.
            a = Authority(base - 0x40, base + rng.randrange(1, 64))
            if c.int_mode or bounded(c.base, a) is not None:
                c = replace(c, authority=a)
        if c.int_mode and pmlen:
            ignored = rng.getrandbits(pmlen) << (64 - pmlen)
            c = replace(c, pmlen=pmlen, base=c.base | ignored)
        want = await run(dut, c, reset=number == 0)
        done = want.fault is None and want.trim is None
        context = (c.mxr, c.sum, c.pmlen)
        if done and kept != context:
            # Nothing is kept after a fault, a trim, new pages or another setting.
            assert want.pages <= set(want.walks), (c, want)
            tally["discard"] += bool(want.pages)
        kept = context if done else None
        tally["masked"] += bool(c.pmlen)
        tally["page fault" if want.refused_page else "fault"] += want.fault is not None
        tally["trim"] += want.trim is not None
        tally["done"] += done
        tally["late page fault"] += want.refused_page and bool(want.accesses)
        tally["reuse"] += len(set(want.walks)) < len(want.pages)
        tally["span"] += want.spans
    dut._log.info("random pages: %s", dict(sorted(tally.items())))
    for kind in ("done", "page fault", "reuse"):
        assert tally[kind] >= 100, tally
    for kind in ("discard", "fault", "trim", "late page fault", "span"):
        assert tally[kind] >= 10, tally
    assert not RVY_HYBRID or tally["masked"] >= 100, tally


@cocotb.test(skip=not RVY)
async def test_random(dut: Any) -> None:
    """Compare random instructions and authorities with the model."""
    rng = random.Random(20261222)
    vlen = len(dut.i_vrf_read_data)
    tally: Counter[tuple[str, str]] = Counter()
    done = 0
    while done < 2500:
        form = rng.choice(FORMS)
        store = form != "ff" and rng.random() < 0.5
        eew = 0 if form == "mask" else rng.randrange(4)
        vlmul = rng.choice((0, 1, 2, 3))
        nf = 1
        if form == "whole":
            nf, vlmul = rng.choice((1, 2, 4, 8)), 0
        elif form not in ("mask",) and rng.random() < 0.4:
            nf = rng.randint(2, 8)
            vlmul = rng.choice([m for m in (0, 1, 2, 3) if nf << m <= 8])
        ieew = rng.randrange(4)
        if form == "indexed":
            # Index EMUL within a register group ahead of v24.
            if not -3 <= ieew - eew + vlmul <= 3:
                continue
        vlmax = (vlen >> 3 >> eew) << vlmul
        vl = rng.randint(1, min(vlmax, 24)) if form != "mask" else rng.randint(1, vlen)
        size = (1 << eew) * (1 if form == "whole" else nf)
        # Away from both ends of each memory: every address is accessible, so
        # only the authority refuses one.
        region = rng.choice(
            (DDR + 0x4400, DDR + 0x4FF0, LOW_RAM + 0x100, LOW_RAM + 0xFF8)
        )
        aligned = region >> 24 == 0
        base = region + (rng.randrange(4) * 8 if aligned else rng.randrange(32))
        stride = rng.choice((0, size, -size, 8, 16, 24, -40, rng.randrange(-64, 64)))
        stride = stride // 8 * 8 if aligned else stride
        reach = 1 << min(8, 8 << ieew)
        indices = tuple(
            rng.randrange(0, reach, 8 if aligned else 1) for _ in range(vlmax)
        )
        c = Case(
            form,
            Authority(0, 1 << 64),
            base=base,
            store=store,
            eew=eew,
            nf=nf,
            vl=vl,
            vstart=rng.choice((0, 0, 0, rng.randrange(vl)))
            if form not in ("whole", "mask")
            else 0,
            mask=rng.getrandbits(vlen)
            if form not in ("whole", "mask") and rng.random() < 0.4
            else None,
            stride=stride,
            indices=indices,
            ieew=ieew,
            vlmul=vlmul,
            translate=rng.random() < 0.5 and not aligned,
            int_mode=RVY_HYBRID and rng.random() < 0.5,
            prepare=rng.choice(("", "", "drain", "admit")),
        )
        free = model(c, vlen)
        if free.accesses and rng.random() < 0.9:
            low = min(a for _, _, a in free.accesses)
            high = max(a for _, _, a in free.accesses) + (1 << eew)
            pick = rng.choice(free.accesses)[2] + rng.choice(
                (0, 1, 1 << eew, (1 << eew) - 1)
            )
            lo, hi = rng.choice(
                ((low, high), (low, pick), (pick, high), (low + 1, high))
            )
            a = Authority(lo, max(lo, hi))
        else:
            a = c.authority
        if rng.random() < 0.05:
            a = replace(a, **{rng.choice(("tag", "read", "write")): False})
        if not c.int_mode and bounded(c.base, a) is None:
            continue
        c = replace(c, authority=a)
        if c.int_mode and rng.random() < 0.6:
            # The same addresses, reached through masked bits that change with
            # the element of a strided form.
            pmlen = rng.choice((7, 16))
            tags = [rng.getrandbits(pmlen) << (64 - pmlen) for _ in range(2)]
            c = replace(
                c, pmlen=pmlen, base=c.base | tags[0], stride=c.stride + tags[1]
            )
            assert model(c, vlen) == model(replace(c, base=base, stride=stride), vlen)
        want = await run(dut, c)
        done += 1
        tally["masked", str(bool(c.pmlen))] += 1
        kind = "fault" if want.fault else "trim" if want.trim is not None else "done"
        if want.fault and want.accesses:
            kind = "late fault"
        if want.fault and want.refused_field:
            kind = "field fault"
        tally[form, kind] += 1
        tally["int" if c.int_mode else "cap", kind] += 1
    dut._log.info("random cases: %s", dict(sorted(tally.items())))
    assert not RVY_HYBRID or tally["masked", "True"] >= 300
    for form in FORMS:
        assert tally[form, "done"] >= 20 and tally[form, "fault"] >= 10, (form, tally)
        if form != "ff":
            assert tally[form, "late fault"] >= 10, (form, tally)
    assert tally["ff", "trim"] >= 20
    assert (
        sum(tally[f, "field fault"] for f in ("unit", "strided", "indexed", "ff")) >= 20
    )


@cocotb.test(skip=RVY)
async def test_needs_rvy(dut: Any) -> None:
    """Without RVY the head checks no capability; say so and pass."""
    dut._log.info("built without FROST_RVY=1: no capability check to test")
