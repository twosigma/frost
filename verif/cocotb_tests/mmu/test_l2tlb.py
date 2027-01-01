# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The second-level TLB in front of the page-table walker.

A model walker answers the array's misses from a table of page mappings and
superpage mappings. The tests check that a repeat request hits without reaching
the walker, that entries separate by ASID and global bit, that faulting and
discarded walks are not stored, that a 2 MiB or 1 GiB leaf answers every page
of its region from the superpage side array, that every SFENCE.VMA form (page,
ASID, both, all) removes exactly what the privileged spec names in both arrays,
that a request waits out a flush, and that 2048 resident pages and 32 resident
superpages all hit. A random run compares every hit against the entries a
reference model says may still be present.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, Timer
from cocotb_tests.byte_coverage import Cases
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS, TLB_FLUSH_FIELDS
from config import RVY
from utils.packed_structs import assert_port_width, pack_struct, unpack_struct

SETS = 512
WAYS = 4
SP_ENTRIES = 32
NONE, PAGE = 0, 2
ASID_MASK = 0x1FF


@dataclass(frozen=True)
class Entry:
    """One mapping the walker can return."""

    ppn: int
    r: int = 1
    w: int = 1
    x: int = 0
    u: int = 0
    d: int = 1
    g: int = 0
    level: int = 0
    fault: int = NONE
    pbmt: int = 0  # Svpbmt field: 0 PMA, 1 NC, 2 IO
    # RVY, beside the response (riscv_pkg::ptw_rvy_t): the leaf's capability
    # field, PTE bits 58:55, and the mark of an A=0 refusal with a payload.
    rvy: int = 0
    a0: int = 0


def pack_resp(vpn: int, e: Entry) -> int:
    """Pack a riscv_pkg::ptw_resp_t."""
    return pack_struct(
        PTW_RESP_FIELDS,
        {
            "pbmt": e.pbmt,
            "fault_kind": e.fault,
            "vpn": vpn,
            "ppn": e.ppn,
            "level": e.level,
            "perm_r": e.r,
            "perm_w": e.w,
            "perm_x": e.x,
            "perm_u": e.u,
            "perm_d": e.d,
            "perm_g": e.g,
        },
    )


def unpack_resp(resp: int, resp_rvy: int = 0) -> tuple[int, Entry]:
    """Split a riscv_pkg::ptw_resp_t (and its ptw_rvy_t) into (vpn, Entry)."""
    u = unpack_struct(PTW_RESP_FIELDS, resp)
    return int(u["vpn"]), Entry(
        ppn=int(u["ppn"]),
        r=int(u["perm_r"]),
        w=int(u["perm_w"]),
        x=int(u["perm_x"]),
        u=int(u["perm_u"]),
        d=int(u["perm_d"]),
        g=int(u["perm_g"]),
        level=int(u["level"]),
        fault=int(u["fault_kind"]),
        pbmt=int(u["pbmt"]),
        rvy=resp_rvy & 0xF,
        a0=resp_rvy >> 4,
    )


def flush_cmd(vpn: int | None = None, asid: int | None = None) -> int:
    """Pack a riscv_pkg::tlb_flush_t: {en, use_va, vpn, use_asid, asid}."""
    return pack_struct(
        TLB_FLUSH_FIELDS,
        {
            "en": 1,
            "use_va": vpn is not None,
            "vpn": vpn or 0,
            "use_asid": asid is not None,
            "asid": asid or 0,
        },
    )


class Bench:
    """Clocked driver with a model walker behind the array."""

    def __init__(self, dut: Any, latency: int = 6) -> None:
        """Start the clock and the model walker."""
        assert_port_width(dut.i_ptw_resp, PTW_RESP_FIELDS)
        assert_port_width(dut.o_resp, PTW_RESP_FIELDS)
        assert_port_width(dut.i_flush, TLB_FLUSH_FIELDS)
        self.dut = dut
        self.latency = latency
        self.table: dict[tuple[int | None, int], Entry] = {}
        # Superpages: (asid or None for global, level, vpn >> (9 * level)) -> Entry
        self.supers: dict[tuple[int | None, int, int], Entry] = {}
        self.walks: list[tuple[int, int]] = []  # (asid, vpn) of each accepted walk
        self.asid = 0
        self._pending: tuple[int, int, int] | None = None  # (vpn, asid, countdown)
        # Raise the discard in the very cycle the walker answers.
        self.discard_on_resp = False
        self._discarding = False
        self.dut.i_clk.value = 0
        Clock(dut.i_clk, 10, unit="ns").start()

    async def reset(self) -> None:
        """Reset and drive every input idle."""
        d = self.dut
        d.i_rst.value = 1
        d.i_asid.value = 0
        d.i_flush.value = 0
        d.i_discard.value = 0
        d.i_req_valid.value = 0
        d.i_req_vpn.value = 0
        d.i_spec_valid.value = 0
        d.i_spec_vpn.value = 0
        d.i_ptw_req_ready.value = 1
        d.i_ptw_resp_valid.value = 0
        d.i_ptw_resp.value = 0
        d.i_ptw_resp_rvy.value = 0
        for _ in range(3):
            await self.tick()
        d.i_rst.value = 0
        await self.tick()

    def set_asid(self, asid: int) -> None:
        """Change the ASID that lookups and fills use."""
        self.asid = asid & ASID_MASK
        self.dut.i_asid.value = self.asid

    def lookup_table(self, asid: int, vpn: int) -> Entry:
        """Return what the walker finds for vpn under asid."""
        for key in ((asid, vpn), (None, vpn)):
            if key in self.table:
                return self.table[key]
        for level in (1, 2):
            region = vpn >> (9 * level)
            for skey in ((asid, level, region), (None, level, region)):
                if skey in self.supers:
                    return self.supers[skey]
        return Entry(0, fault=PAGE)

    async def tick(self) -> None:
        """Advance one clock; run the model walker."""
        d = self.dut
        # Let combinational outputs settle from any inputs driven before tick(),
        # then sample the walker handshake just before the rising edge.
        await Timer(1, unit="ns")
        fires = int(d.o_ptw_req_valid.value) and int(d.i_ptw_req_ready.value)
        ptw_vpn = int(d.o_ptw_req_vpn.value)
        await RisingEdge(d.i_clk)
        await Timer(1, unit="ns")
        d.i_ptw_resp_valid.value = 0
        if self._discarding:
            d.i_discard.value = 0
            self._discarding = False
        if fires and self._pending is None:
            self._pending = (ptw_vpn, self.asid, self.latency)
            self.walks.append((self.asid, ptw_vpn))
        if self._pending is not None:
            vpn, asid, count = self._pending
            if count <= 1:
                e = self.lookup_table(asid, vpn)
                d.i_ptw_resp_valid.value = 1
                d.i_ptw_resp.value = pack_resp(vpn, e)
                d.i_ptw_resp_rvy.value = (e.a0 << 4) | e.rvy
                self._pending = None
                if self.discard_on_resp:
                    d.i_discard.value = 1
                    self._discarding = True
            else:
                self._pending = (vpn, asid, count - 1)
        # Not ready while the model walker is busy.
        d.i_ptw_req_ready.value = int(self._pending is None)
        # Let the combinational outputs follow the new inputs before sampling.
        await Timer(1, unit="ns")

    async def request(self, vpn: int, timeout: int = 400) -> tuple[Entry, int, bool]:
        """Request vpn; return (response entry, cycles from fire to response, walked)."""
        d = self.dut
        d.i_req_valid.value = 1
        d.i_req_vpn.value = vpn
        walks_before = len(self.walks)
        for _ in range(timeout):
            fire = int(d.o_req_ready.value)
            await self.tick()
            if fire:
                break
        else:
            raise AssertionError(f"request for 0x{vpn:x} never fired")
        d.i_req_valid.value = 0
        d.i_req_vpn.value = 0
        for cycles in range(1, timeout):
            if int(d.o_resp_valid.value):
                got_vpn, entry = unpack_resp(
                    int(d.o_resp.value), int(d.o_resp_rvy.value)
                )
                assert got_vpn == vpn, f"response vpn 0x{got_vpn:x} != 0x{vpn:x}"
                await self.tick()
                return entry, cycles, len(self.walks) > walks_before
            await self.tick()
        raise AssertionError(
            f"no response for 0x{vpn:x}: state={int(d.state_q.value)} "
            f"ptw_valid={int(d.o_ptw_req_valid.value)} ready={int(d.i_ptw_req_ready.value)} "
            f"pending={self._pending}"
        )

    async def flush(self, cmd: int, cycles: int = 1) -> None:
        """Hold a flush command (and the translation-changed discard) for cycles."""
        self.dut.i_flush.value = cmd
        self.dut.i_discard.value = 1
        for _ in range(cycles):
            await self.tick()
        self.dut.i_flush.value = 0
        self.dut.i_discard.value = 0
        # Let a scanning flush finish before the next request is offered.
        for _ in range(SETS * 2 + 8):
            await self.tick()
            if int(self.dut.o_req_ready.value):
                return
        raise AssertionError("flush never returned to ready")

    async def hits(self, vpn: int) -> bool:
        """Return whether vpn answers without a walk."""
        entry, _, walked = await self.request(vpn)
        assert entry.fault == NONE
        return not walked


def clean(ppn: int, **kw: int) -> Entry:
    """Return a clean 4 KiB mapping."""
    return Entry(ppn, **kw)


@cocotb.test()
async def repeat_request_hits_after_two_cycles(dut: Any) -> None:
    """Check that a fill answers the repeat request without the walker, in two cycles."""
    b = Bench(dut)
    await b.reset()
    b.set_asid(1)
    b.table[(1, 0x1234)] = clean(0x80123, r=1, w=1, x=0, u=1, d=0)
    entry, miss_cycles, walked = await b.request(0x1234)
    assert walked and entry == b.table[(1, 0x1234)]
    entry, hit_cycles, walked = await b.request(0x1234)
    assert not walked and entry == b.table[(1, 0x1234)], entry
    assert hit_cycles <= 3, hit_cycles
    assert hit_cycles < miss_cycles
    dut._log.info(
        "L2 hit latency %d cycles, miss through model walker %d",
        hit_cycles,
        miss_cycles,
    )


@cocotb.test()
async def hits_keep_the_pbmt_field(dut: Any) -> None:
    """Svpbmt: a hit in either array returns the stored PBMT field and PPN.

    The walker hands NC and IO leaves over DDR the alias PPN (bit 30 for the
    default DDR, PPN bit 18); the arrays store both, so a hit answers the walk
    it stored bit for bit, for 4 KiB pages, 2 MiB and 1 GiB superpages, global
    or not, and a page next to an NC page keeps its own PMA field.
    """
    b = Bench(dut)
    await b.reset()
    b.set_asid(3)
    alias = 1 << 18
    mappings = {
        0x1100: clean(0x80110 | alias, pbmt=1),
        0x1101: clean(0x80111 | alias, pbmt=2, x=1),
        0x1102: clean(0x80112),
        0x1103: clean(0x00010, pbmt=1),  # low BRAM keeps its PPN
        0x1104: clean(0x80114 | alias, pbmt=2, g=1),
    }
    for vpn, e in mappings.items():
        b.table[(None if e.g else 3, vpn)] = e
    b.supers[(3, 1, 0x21)] = Entry(0x80400 | alias, level=1, pbmt=2)
    b.supers[(None, 2, 0x5)] = Entry(0x80000 | alias, level=2, pbmt=1, g=1)
    probes = list(mappings) + [(0x21 << 9) | 0x044, (0x5 << 18) | 0x2A5A5]
    for vpn in probes:
        entry, _, walked = await b.request(vpn)
        assert walked and entry == b.lookup_table(3, vpn), (hex(vpn), entry)
    for _ in range(2):
        for vpn in probes:
            entry, _, walked = await b.request(vpn)
            assert not walked and entry == b.lookup_table(3, vpn), (hex(vpn), entry)
    # Other pages of the superpages hit with the same field.
    entry, _, walked = await b.request((0x21 << 9) | 0x1FF)
    assert not walked and entry.pbmt == 2 and entry.level == 1
    entry, _, walked = await b.request((0x5 << 18) | 0x3FFFF)
    assert not walked and entry.pbmt == 1 and entry.level == 2
    # A global NC superpage answers another ASID with its field.
    b.set_asid(9)
    entry, _, walked = await b.request((0x5 << 18) | 0x1)
    assert not walked and entry.pbmt == 1 and entry.g == 1


@cocotb.test()
async def asid_isolation_and_global_entries(dut: Any) -> None:
    """One VPN under two ASIDs keeps two entries; a global entry serves every ASID."""
    b = Bench(dut)
    await b.reset()
    b.table[(1, 0x400)] = clean(0x80001)
    b.table[(2, 0x400)] = clean(0x80002)
    b.table[(None, 0x500)] = clean(0x80005, g=1)
    for asid in (1, 2):
        b.set_asid(asid)
        entry, _, walked = await b.request(0x400)
        assert walked and entry.ppn == 0x80000 + asid
    for asid in (1, 2):
        b.set_asid(asid)
        entry, _, walked = await b.request(0x400)
        assert not walked and entry.ppn == 0x80000 + asid
    b.set_asid(1)
    entry, _, walked = await b.request(0x500)
    assert walked and entry.g == 1
    for asid in (2, 3, ASID_MASK, 0):
        b.set_asid(asid)
        entry, _, walked = await b.request(0x500)
        assert not walked and entry.g == 1, asid
    # A fresh ASID misses on the non-global page.
    b.set_asid(7)
    b.table[(7, 0x400)] = clean(0x80007)
    entry, _, walked = await b.request(0x400)
    assert walked and entry.ppn == 0x80007


@cocotb.test()
async def fault_and_discarded_walks_are_not_stored(dut: Any) -> None:
    """Only clean translations fill the arrays."""
    b = Bench(dut)
    await b.reset()
    b.set_asid(1)
    b.table[(1, 0x601)] = Entry(0, fault=PAGE)
    b.supers[(1, 1, 0x3)] = Entry(0, level=1, fault=PAGE)
    b.table[(1, 0x602)] = clean(0x80602)
    for vpn in (0x601, 0x605, 0x7FF):
        for _ in range(2):
            _, _, walked = await b.request(vpn)
            assert walked, hex(vpn)
    # A discard in the very cycle the walker answers drops the fill.
    b.discard_on_resp = True
    dut.i_req_valid.value = 1
    dut.i_req_vpn.value = 0x602
    await b.tick()
    dut.i_req_valid.value = 0
    for _ in range(b.latency + 8):
        await b.tick()
        assert not int(dut.o_resp_valid.value), "a discarded response passed through"
    b.discard_on_resp = False
    _, _, walked = await b.request(0x602)
    assert walked, "a response met by a discard filled the array"
    await b.flush(flush_cmd())
    # A walk discarded while the walker works is dropped and does not fill.
    dut.i_req_valid.value = 1
    dut.i_req_vpn.value = 0x602
    await b.tick()
    dut.i_req_valid.value = 0
    for _ in range(3):
        await b.tick()
    dut.i_discard.value = 1
    await b.tick()
    dut.i_discard.value = 0
    for _ in range(b.latency + 8):
        await b.tick()
        assert not int(dut.o_resp_valid.value), "a discarded walk answered"
    _, _, walked = await b.request(0x602)
    assert walked, "a discarded walk filled the array"


@cocotb.test()
async def superpages_answer_every_page_of_their_region(dut: Any) -> None:
    """Check that a 2 MiB or 1 GiB leaf fills the side array and answers its region."""
    b = Bench(dut)
    await b.reset()
    b.set_asid(1)
    two_m = Entry(0x80400, r=1, w=0, x=1, u=1, d=0, level=1)
    b.supers[(1, 1, 0x43)] = two_m
    entry, miss_cycles, walked = await b.request((0x43 << 9) | 0x005)
    assert walked and entry == two_m
    hit_cycles = 0
    for offset in (0x005, 0x000, 0x1F0, 0x1FF):
        entry, hit_cycles, walked = await b.request((0x43 << 9) | offset)
        assert not walked and entry == two_m, (hex(offset), entry)
        assert hit_cycles == 2, hit_cycles
    dut._log.info("superpage hit latency %d cycles, miss %d", hit_cycles, miss_cycles)
    # The neighbouring 2 MiB regions are not covered.
    for vpn in ((0x42 << 9) | 0x1FF, 0x44 << 9):
        b.table[(1, vpn)] = clean(0x90000 + vpn)
        entry, _, walked = await b.request(vpn)
        assert walked and entry.level == 0, hex(vpn)
    # Another ASID misses on the non-global superpage.
    b.set_asid(2)
    b.supers[(2, 1, 0x43)] = Entry(0x80600, level=1)
    entry, _, walked = await b.request((0x43 << 9) | 0x100)
    assert walked and entry.ppn == 0x80600
    for asid, ppn in ((1, 0x80400), (2, 0x80600)):
        b.set_asid(asid)
        entry, _, walked = await b.request((0x43 << 9) | 0x077)
        assert not walked and entry.ppn == ppn, asid
    # A global 1 GiB leaf answers its region under every ASID.
    giga = Entry(0xC0000, x=1, g=1, level=2)
    b.supers[(None, 2, 0x5)] = giga
    b.set_asid(3)
    entry, _, walked = await b.request((0x5 << 18) | 0x12345)
    assert walked and entry == giga
    for asid in (0, 1, 3, ASID_MASK):
        b.set_asid(asid)
        for low in (0, 0x3FFFF, 0x2A000):
            entry, _, walked = await b.request((0x5 << 18) | low)
            assert not walked and entry == giga, (asid, hex(low))
    b.supers[(None, 2, 0x6)] = giga
    entry, _, walked = await b.request(0x6 << 18)
    assert walked


@cocotb.test()
async def every_sfence_form_removes_superpages_by_region(dut: Any) -> None:
    """Check that a page flush names any page of a region; ASID filters spare globals."""
    b = Bench(dut)
    await b.reset()
    pages = {
        # label: (asid, level, region, entry, probe vpn inside the region)
        "A": (1, 1, 0x40, Entry(0x80A00, level=1), (0x40 << 9) | 0x011),
        "B": (2, 1, 0x40, Entry(0x80B00, level=1), (0x40 << 9) | 0x022),
        "C": (1, 2, 0x1, Entry(0xC0000, level=2), (0x1 << 18) | 0x333),
        "G": (1, 2, 0x3, Entry(0x40000, level=2, g=1), (0x3 << 18) | 0x444),
    }
    cases = {
        "none": (None, "ABCG"),
        "asid1": (flush_cmd(asid=1), "BG"),
        "pageA": (flush_cmd(vpn=(0x40 << 9) | 0x1FE), "CG"),
        "pageG": (flush_cmd(vpn=(0x3 << 18) | 0x3FFFF), "ABC"),
        "pageC_asid1": (flush_cmd(vpn=(0x1 << 18) | 0x777, asid=1), "ABG"),
        "pageG_asid1": (flush_cmd(vpn=(0x3 << 18) | 0x10, asid=1), "ABCG"),
        "pageA_asid2": (flush_cmd(vpn=(0x40 << 9) | 0x100, asid=2), "ACG"),
        "outside": (flush_cmd(vpn=(0x41 << 9) | 0x011), "ABCG"),
        "all": (flush_cmd(), ""),
    }
    for name, (cmd, survivors) in cases.items():
        await b.flush(flush_cmd())
        b.supers.clear()
        for asid, level, region, e, _ in pages.values():
            b.supers[(None if e.g else asid, level, region)] = e
        for asid, _, _, _, probe in pages.values():
            b.set_asid(asid)
            await b.request(probe)
        if cmd is not None:
            await b.flush(cmd, cycles=3)
        for label, (asid, _, _, _, probe) in pages.items():
            b.set_asid(asid)
            hit = await b.hits(probe ^ 0x7)
            assert hit == (label in survivors), f"{name}: {label} hit={hit}"


@cocotb.test()
async def thirty_two_superpages_stay_resident(dut: Any) -> None:
    """Discard the 33rd fill, check all 32 residents, then retry and evict one."""
    b = Bench(dut, latency=2)
    await b.reset()
    b.set_asid(3)
    for i in range(SP_ENTRIES):
        level = 1 + (i % 2)
        region = (0x100 + i) if level == 1 else (0x40 + i)
        b.supers[(3, level, region)] = Entry(0x100000 + i, level=level)
    probes = [(region << (9 * level)) | 0x9 for (_, level, region) in b.supers]
    for vpn in probes:
        _, _, walked = await b.request(vpn)
        assert walked

    # A walk returns on the first edge of an unrelated page flush. With
    # no free slot, even a stray tag write would corrupt a resident.
    b.supers[(3, 1, 0x1FF)] = Entry(0x200000, level=1)
    b.discard_on_resp = True
    assert dut.o_req_ready.value
    dut.i_req_valid.value = 1
    dut.i_req_vpn.value = 0x1FF << 9
    await b.tick()
    dut.i_req_valid.value = 0
    for _ in range(b.latency + 8):
        await b.tick()
        if dut.i_ptw_resp_valid.value:
            break
    assert dut.i_ptw_resp_valid.value and dut.i_discard.value
    assert not dut.o_resp_valid.value
    await b.flush(flush_cmd(vpn=0x40 << 9))
    b.discard_on_resp = False

    for i, vpn in enumerate(probes):
        entry, _, walked = await b.request(vpn + 1)
        assert not walked and entry.ppn == 0x100000 + i, hex(vpn)
    _, _, walked = await b.request(0x1FF << 9)
    assert walked
    assert await b.hits((0x1FF << 9) | 0x1)
    assert not all([await b.hits(vpn) for vpn in probes])


@cocotb.test()
async def every_sfence_form_removes_what_the_spec_names(dut: Any) -> None:
    """Flush by page, ASID, both, and everything."""
    b = Bench(dut)
    await b.reset()
    pages = {
        "A": (1, 0x400, clean(0x80001)),
        "B": (2, 0x400, clean(0x80002)),
        "C": (1, 0x500, clean(0x80005)),
        "G": (1, 0x600, clean(0x80006, g=1)),
    }
    cases = {
        "none": (None, "ABCG"),
        "asid1": (flush_cmd(asid=1), "BG"),
        "page400": (flush_cmd(vpn=0x400), "CG"),
        "page600": (flush_cmd(vpn=0x600), "ABC"),
        "page400_asid1": (flush_cmd(vpn=0x400, asid=1), "BCG"),
        "page600_asid1": (flush_cmd(vpn=0x600, asid=1), "ABCG"),
        "all": (flush_cmd(), ""),
    }
    for name, (cmd, survivors) in cases.items():
        await b.flush(flush_cmd())
        b.table.clear()
        for asid, vpn, e in pages.values():
            b.table[(asid, vpn) if not e.g else (None, vpn)] = e
        for asid, vpn, _ in pages.values():
            b.set_asid(asid)
            await b.request(vpn)
        if cmd is not None:
            await b.flush(cmd, cycles=3)
        for label, (asid, vpn, e) in pages.items():
            b.set_asid(asid)
            hit = await b.hits(vpn)
            assert hit == (label in survivors), f"{name}: {label} hit={hit}"


@cocotb.test()
async def request_waits_for_a_scanning_flush(dut: Any) -> None:
    """During an ASID scan no request fires, so no stale entry can answer."""
    b = Bench(dut)
    await b.reset()
    b.set_asid(1)
    for vpn in range(SETS):
        b.table[(1, vpn)] = clean(0x80000 + vpn)
        await b.request(vpn)
    dut.i_flush.value = flush_cmd(asid=1)
    dut.i_discard.value = 1
    await b.tick()
    dut.i_flush.value = 0
    dut.i_discard.value = 0
    dut.i_req_valid.value = 1
    dut.i_req_vpn.value = 0x7F
    waited = 0
    while not int(dut.o_req_ready.value):
        await b.tick()
        waited += 1
        assert waited < 4 * SETS, "scan never finished"
    assert waited >= SETS - 2, f"request fired after {waited} cycles, mid-scan"
    dut.i_req_valid.value = 0
    await b.tick()
    # Every entry of the flushed ASID is gone.
    for vpn in (0, 1, 0x40, 0x20):
        assert not await b.hits(vpn), hex(vpn)


@cocotb.test()
async def full_capacity_pages_stay_resident(dut: Any) -> None:
    """All SETS*WAYS sequential pages fill every way of every set and hit; one more evicts."""
    b = Bench(dut, latency=2)
    await b.reset()
    b.set_asid(3)
    for vpn in range(SETS * WAYS):
        b.table[(3, 0x10000 + vpn)] = clean(0x80000 + vpn)
        _, _, walked = await b.request(0x10000 + vpn)
        assert walked
    resident = 0
    for vpn in range(SETS * WAYS):
        entry, _, walked = await b.request(0x10000 + vpn)
        assert entry.ppn == 0x80000 + vpn
        resident += int(not walked)
    assert resident == SETS * WAYS, resident
    b.table[(3, 0x10000 + SETS * WAYS)] = clean(0x90000)
    await b.request(0x10000 + SETS * WAYS)
    # Pages outside set 0 are untouched; set 0 holds the new page and only
    # three of its four old pages, so at least one old page now misses.
    for vpn in range(SETS * WAYS):
        if vpn % SETS:
            assert await b.hits(0x10000 + vpn), hex(vpn)
    assert await b.hits(0x10000 + SETS * WAYS)
    old_hits = [await b.hits(0x10000 + k * SETS) for k in range(WAYS)]
    assert not all(old_hits), old_hits


@cocotb.test()
async def back_to_back_hits_have_no_bubble(dut: Any) -> None:
    """Verify that a new request fires on the same cycle a previous hit responds."""
    b = Bench(dut, latency=2)
    await b.reset()
    b.set_asid(2)
    b.table[(2, 0x101)] = clean(0x80101)
    b.supers[(2, 1, 0x20)] = Entry(0x84000, level=1)
    b.table[(2, 0x102)] = clean(0x80102)
    for vpn in (0x101, (0x20 << 9) | 0x3, 0x102):
        _, _, walked = await b.request(vpn)
        assert walked
    walks_before = len(b.walks)
    d = dut
    seq = [
        (0x101, 0x80101, 0),
        ((0x20 << 9) | 0x7, 0x84000, 1),
        (0x102, 0x80102, 0),
    ]
    # Fire request 0 at cycle 0, request 1 at cycle 2 (when response 0 arrives),
    # and request 2 at cycle 4 (when response 1 arrives).
    d.i_req_valid.value = 1
    d.i_req_vpn.value = seq[0][0]
    assert int(d.o_req_ready.value) == 1
    await b.tick()
    d.i_req_valid.value = 0
    await b.tick()
    # Cycle 2: response 0 is valid AND o_req_ready is already high for request 1.
    assert int(d.o_resp_valid.value) == 1
    got_vpn, entry = unpack_resp(int(d.o_resp.value))
    assert got_vpn == seq[0][0] and entry.ppn == seq[0][1] and entry.level == seq[0][2]
    assert int(d.o_req_ready.value) == 1
    d.i_req_valid.value = 1
    d.i_req_vpn.value = seq[1][0]
    await b.tick()
    d.i_req_valid.value = 0
    await b.tick()
    # Cycle 4: superpage response 1 is valid AND o_req_ready is high for request 2.
    assert int(d.o_resp_valid.value) == 1
    got_vpn, entry = unpack_resp(int(d.o_resp.value))
    assert got_vpn == seq[1][0] and entry.ppn == seq[1][1] and entry.level == seq[1][2]
    assert int(d.o_req_ready.value) == 1
    d.i_req_valid.value = 1
    d.i_req_vpn.value = seq[2][0]
    await b.tick()
    d.i_req_valid.value = 0
    await b.tick()
    assert int(d.o_resp_valid.value) == 1
    got_vpn, entry = unpack_resp(int(d.o_resp.value))
    assert got_vpn == seq[2][0] and entry.ppn == seq[2][1] and entry.level == seq[2][2]
    assert len(b.walks) == walks_before


@cocotb.test()
@cocotb.parametrize(stall_walk=[False, True])
async def speculative_preread_hits_in_one_cycle_and_handles_mismatch(
    dut: Any, stall_walk: bool
) -> None:
    """Check pre-read hits, miss launch, walker backpressure and fallbacks."""
    b = Bench(dut, latency=2)
    await b.reset()
    b.set_asid(5)
    b.table[(5, 0x201)] = clean(0x80201)
    b.table[(5, 0x202)] = clean(0x80202)
    b.table[(5, 0x203)] = clean(0x80203)
    b.supers[(5, 1, 0x31)] = Entry(0x86000, level=1)
    for vpn in (0x201, 0x202, (0x31 << 9) | 0x4):
        _, _, walked = await b.request(vpn)
        assert walked
    walks_before = len(b.walks)
    d = dut

    # 1) Speculative pre-read of 4 KiB page 0x201 followed by matching request:
    # response arrives in 1 cycle, and we overlap spec pre-read of superpage 0x31
    # on the response cycle.
    d.i_spec_valid.value = 1
    d.i_spec_vpn.value = 0x201
    await b.tick()
    d.i_spec_valid.value = 0
    d.i_req_valid.value = 1
    d.i_req_vpn.value = 0x201
    assert int(d.o_req_ready.value) == 1
    assert int(d.o_ptw_req_valid.value) == 0
    await b.tick()
    # Cycle after fire: hit response is valid! Start spec pre-read of superpage now.
    assert int(d.o_resp_valid.value) == 1
    got_vpn, entry = unpack_resp(int(d.o_resp.value))
    assert got_vpn == 0x201 and entry.ppn == 0x80201 and entry.level == 0
    d.i_req_valid.value = 0
    d.i_spec_valid.value = 1
    d.i_spec_vpn.value = (0x31 << 9) | 0x99
    await b.tick()
    # Matching superpage request resolves in 1 cycle too.
    d.i_spec_valid.value = 0
    d.i_req_valid.value = 1
    d.i_req_vpn.value = (0x31 << 9) | 0x99
    await b.tick()
    assert int(d.o_resp_valid.value) == 1
    got_vpn, entry = unpack_resp(int(d.o_resp.value))
    assert got_vpn == ((0x31 << 9) | 0x99) and entry.ppn == 0x86000 and entry.level == 1
    d.i_req_valid.value = 0
    assert len(b.walks) == walks_before
    await b.tick()

    # 2) Speculative pre-read of a missing page launches the walker on the request cycle.
    d.i_spec_valid.value = 1
    d.i_spec_vpn.value = 0x203
    await b.tick()
    d.i_spec_valid.value = 0
    d.i_req_valid.value = 1
    d.i_req_vpn.value = 0x203
    if stall_walk:
        d.i_ptw_req_ready.value = 0
    await Timer(1, unit="ns")
    assert int(d.o_req_ready.value) == 1
    assert int(d.o_ptw_req_valid.value) == 1
    assert int(d.o_ptw_req_vpn.value) == 0x203
    await b.tick()
    d.i_req_valid.value = 0
    if stall_walk:
        # Change the live input after acceptance. The forwarded miss must
        # keep its original VPN through another stall and the handshake.
        d.i_req_vpn.value = 0x201
        for ready in (0, 1):
            d.i_ptw_req_ready.value = ready
            await Timer(1, unit="ns")
            assert int(d.o_req_ready.value) == 0
            assert int(d.o_resp_valid.value) == 0
            assert int(d.o_ptw_req_valid.value) == 1
            assert int(d.o_ptw_req_vpn.value) == 0x203
            await b.tick()
    assert int(d.o_ptw_req_valid.value) == 0
    assert b.walks[walks_before:] == [(5, 0x203)]
    for _ in range(10):
        if int(d.o_resp_valid.value):
            got_vpn, entry = unpack_resp(int(d.o_resp.value))
            assert got_vpn == 0x203 and entry.ppn == 0x80203
            break
        await b.tick()
    else:
        raise AssertionError("spec-miss walk did not answer")
    await b.tick()

    # 3) Mismatched VPN falls back cleanly to a 2-cycle lookup.
    d.i_spec_valid.value = 1
    d.i_spec_vpn.value = 0x201
    await b.tick()
    d.i_spec_valid.value = 0
    entry, hit_cycles, walked = await b.request(0x202)
    assert not walked and hit_cycles == 2 and entry.ppn == 0x80202

    # 4) An intervening idle cycle invalidates the speculative pre-read.
    d.i_spec_valid.value = 1
    d.i_spec_vpn.value = 0x201
    await b.tick()
    d.i_spec_valid.value = 0
    await b.tick()
    entry, hit_cycles, walked = await b.request(0x201)
    assert not walked and hit_cycles == 2 and entry.ppn == 0x80201


@cocotb.test()
async def random_requests_and_flushes_match_a_reference(dut: Any) -> None:
    """Every hit returns an entry the model says may still be present."""
    b = Bench(dut, latency=3)
    await b.reset()
    rng = random.Random(7)
    asids = [0, 1, 2, 3, ASID_MASK]
    pool = [(s << 7) | rng.randrange(SETS) for s in range(6)] + [5, 6, 7, 133]
    # Superpage regions: two 2 MiB regions and one 1 GiB region.
    sp_regions = [(1, 0x100), (1, 0x101), (2, 0x5)]
    sp_pool = [
        (r << (9 * lv)) | rng.randrange(1 << (9 * lv))
        for lv, r in sp_regions
        for _ in range(3)
    ]
    # (asid filled under, level, vpn >> (9 * level)) -> entry
    present: dict[tuple[int, int, int], Entry] = {}
    serial = 0x80000
    hits = walks = sp_hits = 0

    def candidates(asid: int, vpn: int) -> list[Entry]:
        return [
            e
            for (a, lv, r), e in present.items()
            if r == vpn >> (9 * lv) and (a == asid or e.g)
        ]

    for _ in range(1500):
        action = rng.random()
        if action < 0.72:
            asid = rng.choice(asids)
            vpn = rng.choice(pool + sp_pool)
            b.set_asid(asid)
            if vpn in pool:
                if (asid, vpn) not in b.table and (None, vpn) not in b.table:
                    serial += 1
                    b.table[(asid, vpn)] = clean(serial, g=0)
            elif b.lookup_table(asid, vpn).fault != NONE:
                lv, r = next((lv, r) for lv, r in sp_regions if vpn >> (9 * lv) == r)
                serial += 1
                b.supers[(asid, lv, r)] = Entry(serial, level=lv)
            cand = candidates(asid, vpn)
            entry, _, walked = await b.request(vpn)
            if walked:
                walks += 1
                if entry.fault == NONE:
                    present[(asid, entry.level, vpn >> (9 * entry.level))] = entry
            else:
                hits += 1
                sp_hits += int(entry.level != 0)
                assert entry in cand, (asid, vpn, entry, cand)
        elif action < 0.80:
            asid = rng.choice(asids)
            serial += 1
            g = int(rng.random() < 0.3)
            if rng.random() < 0.7:
                vpn = rng.choice(pool)
                b.table[(None if g else asid, vpn)] = clean(serial, g=g)
            else:
                lv, r = rng.choice(sp_regions)
                b.supers[(None if g else asid, lv, r)] = Entry(serial, level=lv, g=g)
        else:
            kind = rng.choice(("page", "asid", "both", "all"))
            vpn = rng.choice(pool + sp_pool)
            asid = rng.choice(asids)
            cmd = {
                "page": flush_cmd(vpn=vpn),
                "asid": flush_cmd(asid=asid),
                "both": flush_cmd(vpn=vpn, asid=asid),
                "all": flush_cmd(),
            }[kind]
            await b.flush(cmd, cycles=rng.choice((1, 3)))
            for key in list(present):
                a, lv, r = key
                e = present[key]
                covers = r == vpn >> (9 * lv)
                kill = (
                    kind == "all"
                    or (kind == "page" and covers)
                    or (kind == "asid" and a == asid and not e.g)
                    or (kind == "both" and covers and a == asid and not e.g)
                )
                if kill:
                    del present[key]
    dut._log.info("random run: %d hits (%d superpage), %d walks", hits, sp_hits, walks)
    assert hits > 100
    assert sp_hits > 20


@cocotb.test()
async def materialized_range_selective_fences(dut: Any) -> None:
    """Page fences preserve neighboring pages and filter the superpage side array."""
    b = Bench(dut)
    await b.reset()
    entries = [(1, 0x400 + i, clean(0x80000 + i)) for i in range(8)]
    entries += [(2, 0x400 + i, clean(0x81000 + i)) for i in range(4)]
    entries += [(1, 0x408, clean(0x82008, g=1))]
    entries += [(1, 0x500 + i, clean(0x83000 + i)) for i in range(3)]
    supers = [(3, 0x400, Entry(0x90000, level=1)), (1, 0x800, Entry(0x90400, level=1))]
    for owner, vpn, entry in entries:
        b.table[(None if entry.g else owner, vpn)] = entry
    for owner, vpn, entry in supers:
        b.supers[(owner, entry.level, vpn >> (9 * entry.level))] = entry
    for vpn, asid in ((0x402, None), (0x402, 1), (0x408, 1), (0x500, None)):
        await b.flush(flush_cmd())
        for owner, page, _ in entries + supers:
            b.set_asid(owner)
            assert not await b.hits(page)
        await b.flush(flush_cmd(vpn=vpn, asid=asid))
        counts = []
        for group in (entries, supers):
            hits = 0
            for owner, page, entry in group:
                b.set_asid(owner)
                hit = await b.hits(page)
                covers = page >> (9 * entry.level) == vpn >> (9 * entry.level)
                killed = covers and (asid is None or (asid == owner and not entry.g))
                assert hit == (not killed), (vpn, asid, owner, page, entry, hit)
                hits += hit
            counts.append(hits)
        dut._log.info(
            "L2TLB survivors vpn=%#x asid=%s: base=%d/16 super=%d/2", vpn, asid, *counts
        )


@cocotb.test()
async def test_byte_translation_edges(dut: Any) -> None:
    """Discard a walk at each Sv39 endpoint, retry, then change just PPN[43]."""
    b = Bench(dut)
    await b.reset()
    cases = Cases(
        dut,
        "translation",
        (
            (level, asid, end)
            for level in range(3)
            for asid in (0, ASID_MASK)
            for end in (False, True)
        ),
    )
    for key in cases.order:
        level, asid, end = key
        span = 1 << (9 * level)
        start = (1 << 27) - span if end else 0
        edge = start + span - 1 if end else start
        other = start if end else start + span - 1
        adjacent = start - 1 if end else start + span
        # A different level can cover the same VPN in the next trial.
        await b.flush(flush_cmd())
        b.table.clear()
        b.supers.clear()
        b.set_asid(asid)
        b.latency = cases.rng.randint(2, 7)
        low = cases.rng.getrandbits(43) & -span
        initial = Entry(low, level=level)
        changed = Entry(low | (1 << 43), level=level)
        neighbor = Entry(low ^ span, level=level)

        def install(vpn: int, entry: Entry) -> None:
            if level:
                b.supers[b.asid, level, vpn // span] = entry
            else:
                b.table[b.asid, vpn] = entry

        async def lookup(vpn: int, expected: Entry, walk: bool) -> None:
            before = len(b.walks)
            entry, _, walked = await b.request(vpn)
            assert (entry, walked) == (expected, walk), (key, vpn, entry, walked)
            assert b.walks[before:] == ([(b.asid, vpn)] if walk else []), key

        install(edge, changed)
        install(adjacent, neighbor)
        before = len(b.walks)
        b.discard_on_resp = True
        dut.i_req_valid.value = 1
        dut.i_req_vpn.value = edge
        assert dut.o_req_ready.value
        await b.tick()
        dut.i_req_valid.value = 0
        canceled = False
        for _ in range(b.latency + 8):
            await b.tick()
            canceled |= bool(dut.i_ptw_resp_valid.value and dut.i_discard.value)
            assert not dut.o_resp_valid.value, key
        assert canceled and b.walks[before:] == [(asid, edge)], key
        cases.accept(key)
        b.discard_on_resp = False
        install(edge, initial)
        await lookup(edge, initial, True)
        await lookup(other, initial, False)
        await lookup(adjacent, neighbor, True)
        # Retain the opposite ASID at the same endpoint through the fence.
        peer = asid ^ ASID_MASK
        peer_mapping = Entry(low ^ (1 << 42), level=level)
        b.set_asid(peer)
        install(edge, peer_mapping)
        await lookup(edge, peer_mapping, True)
        await b.flush(flush_cmd(vpn=other, asid=asid))
        await lookup(other, peer_mapping, False)
        b.set_asid(asid)
        install(edge, changed)
        await lookup(adjacent, neighbor, False)
        await lookup(edge, changed, True)
        await lookup(other, changed, False)
        cases.check(key)
    cases.finish(12)


if RVY:

    @cocotb.test()
    async def rvy_hits_keep_the_capability_field(dut: Any) -> None:
        """RVY: a hit in either array answers with the stored capability field.

        Every value of PTE bits 58:55 is stored with a 4 KiB page and with a
        superpage and read back by a hit; an A=0 refusal that carries a payload
        (leaf_a0) passes through and is not stored; a neighbouring page keeps
        its own field.
        """
        b = Bench(dut)
        await b.reset()
        b.set_asid(5)
        for field in range(16):
            b.table[(5, 0x2200 + field)] = clean(0x80200 + field, rvy=field)
            b.supers[(5, 1, 0x40 + field)] = Entry(
                0x80400 + (field << 9), level=1, rvy=field
            )
        b.supers[(None, 2, 0x7)] = Entry(0x80000, level=2, g=1, rvy=0b1011)
        b.table[(5, 0x2300)] = Entry(0x80300, fault=PAGE, rvy=0b1000, a0=1, d=0)
        probes = [0x2200 + f for f in range(16)]
        probes += [((0x40 + f) << 9) | 0x12 for f in range(16)] + [(0x7 << 18) | 0x155]
        for vpn in probes:
            entry, _, walked = await b.request(vpn)
            assert walked and entry == b.lookup_table(5, vpn), (hex(vpn), entry)
        for vpn in probes:
            entry, _, walked = await b.request(vpn)
            assert not walked and entry == b.lookup_table(5, vpn), (hex(vpn), entry)
            assert entry.a0 == 0
        # The A=0 refusal passes through whole and is walked again each time.
        for _ in range(2):
            entry, _, walked = await b.request(0x2300)
            assert walked and entry == b.table[(5, 0x2300)], entry
        # Another ASID sees the global superpage's field.
        b.set_asid(6)
        entry, _, walked = await b.request((0x7 << 18) | 0x3)
        assert not walked and entry.rvy == 0b1011 and entry.g == 1

else:

    @cocotb.test()
    async def no_rvy_capability_field_is_dropped(dut: Any) -> None:
        """Without RVY the side signal is zero whatever the walker side drives."""
        b = Bench(dut)
        await b.reset()
        b.table[(0, 0x2200)] = clean(0x80200, rvy=0xF, a0=1)
        for expect_walk in (True, False):
            entry, _, walked = await b.request(0x2200)
            assert walked == expect_walk
            assert entry == clean(0x80200), entry
