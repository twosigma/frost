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
"""

from collections import Counter
from dataclasses import dataclass, field, replace
from itertools import product
import random
from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from cocotb_tests.vector.test_vec_head_mmu import FU_COMPLETE_FIELDS
from cocotb_tests.vector.test_vec_vmu import edge, put
from cocotb_tests.vector.vector_options import vector_option
from config import RVY, RVY_HYBRID
from models.rvy_cap_model import AP_LO, AP_R, AP_W, CT_BIT, ROOT_META, decode, pack
from utils.packed_structs import pack_struct, unpack_struct

MASK64 = (1 << 64) - 1
CAUSE_LOAD, CAUSE_STORE = 17, 18  # ExcCodeCheriLoadFault, ExcCodeCheriStoreFault
ACCESS_LOAD, ACCESS_STORE = 5, 7  # load and store access faults
PM_MODES = {0: 0, 7: 2, 16: 3}  # PMLEN: senvcfg.PMM
DDR = 0x8000_0000
LOW_RAM = 0x2_0000
PTR = 10  # the base register of every case; x11 holds the stride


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
class Case:
    """One instruction, its operands, its authority and its environment."""

    form: str  # unit, whole, mask, strided, indexed, ff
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
    spans: int = 0  # descriptors of retired spans that run() saw


def model(c: Case, vlen: int) -> Expected:
    """Perform the instruction element by element."""
    size = 1 << c.eew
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
        out.accesses += [(i, f, first) for f, (first, _) in enumerate(parts)]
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


async def run(dut: Any, c: Case) -> Expected:
    """Run one case and check every output that can reach memory."""
    vlen = len(dut.i_vrf_read_data)
    want = model(c, vlen)
    size = 1 << c.eew
    base_value = bounded(c.base, c.authority)
    if c.int_mode:
        # The base register is an address: its capability must not matter.
        base_value = pack(c.base, 0, False)
    assert base_value is not None, c
    regs = {PTR: base_value, 11: pack(c.stride & MASK64, 0, False)}
    vregs = {0: (1 << vlen) - 1 if c.mask is None else c.mask}
    if c.form == "indexed":
        image = b"".join(v.to_bytes(1 << c.ieew, "little") for v in c.indices)
        for k in range(8):
            chunk = image[k * vlen // 8 : (k + 1) * vlen // 8]
            vregs[16 + k] = int.from_bytes(chunk, "little")
    put(
        dut,
        clk=0,
        rst=1,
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
        eff_priv_u=0,
        sum=0,
        mxr=0,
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
    await edge(dut)
    await edge(dut)
    put(dut, rst=0)
    seen: list[tuple[int, int, int]] = []
    allowed_pages = {first >> 12 & (1 << 27) - 1 for _, _, first in want.accesses} | {
        first + size - 1 >> 12 & (1 << 27) - 1 for _, _, first in want.accesses
    }
    vrf_address = 0
    walk = None
    vmu_done_at = beat_at = commit_at = None
    completion = None
    refused_at: int | None = None
    for cycle in range(60 * vlen):
        put(
            dut,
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
            put(
                dut,
                walk_resp_valid=1,
                walk_resp=pack_struct(
                    PTW_RESP_FIELDS,
                    {
                        "vpn": walk[1],
                        "ppn": walk[1],
                        "perm_r": 1,
                        "perm_w": 1,
                        "perm_d": 1,
                    },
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
            assert vpn in allowed_pages, f"walk of page {vpn:#x} without a check: {c}"
            walk = (cycle + 2, vpn)
        if int(dut.o_vmt_range_valid.value) and c.form in ("unit", "whole", "mask"):
            assert want.fault is None, f"a refused span published its range: {c}"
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
            for i in range(first, last + 1):
                if not active >> i & 1:
                    continue
                at = offset + (i - first) * step
                ppn = int((dut.o_desc_ppn1 if at >> 12 else dut.o_desc_ppn0).value)
                seen.append((i, which, ppn << 12 | at & 0xFFF))
            if int(dut.o_desc_free_vmt_on_done.value):
                want.spans += 1
            else:
                vmu_done_at = cycle + 2
        if int(dut.o_unc_req_valid.value):
            assert int(dut.o_unc_req_write.value) == c.store
            assert int(dut.o_unc_req_size.value) == c.eew
            seen.append(
                (
                    want.accesses[len(seen)][0]
                    if len(seen) < len(want.accesses)
                    else -1,
                    want.accesses[len(seen)][1]
                    if len(seen) < len(want.accesses)
                    else -1,
                    int(dut.o_unc_req_addr.value),
                )
            )
            beat_at = cycle + 2
        assert seen == [(i, f, a) for i, f, a in want.accesses][: len(seen)], (
            c,
            seen,
            want,
        )
        packet = unpack_struct(FU_COMPLETE_FIELDS, int(dut.o_vhead_complete.value))
        if packet["valid"] and completion is None:
            completion = cycle
            assert packet["exception"] == int(want.fault is not None), (c, want)
            if want.fault is not None:
                load, store = (
                    (ACCESS_LOAD, ACCESS_STORE)
                    if want.unmapped
                    else (CAUSE_LOAD, CAUSE_STORE)
                )
                assert packet["exc_cause"] == (store if c.store else load), (c, want)
                assert packet["value"] == want.fault[1], (c, hex(packet["value"]), want)
                assert int(dut.o_vmem_fault_vstart_valid.value)
                assert int(dut.o_vmem_fault_vstart.value) == want.fault[0], (c, want)
                assert seen == want.accesses, (c, seen, want)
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
            assert seen == want.accesses, (c, seen, want)
        if commit_at is not None and cycle > commit_at + 1:
            break
        if refused_at is not None and cycle > refused_at + 6:
            break
        await edge(dut)
    else:
        raise AssertionError(f"no completion: {c}")
    return want


FORMS = ("unit", "whole", "mask", "strided", "indexed", "ff")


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
