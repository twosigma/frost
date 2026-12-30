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

"""Misaligned-access engine unit tests.

A Python model plays the register file, the page-table walker and the line
client, each with random delays and response order. Every access is checked
against a reference: the exception and trap value, or the register written
and the memory bytes changed. Check each sector before replying. Translation
and region faults issue nothing. A failed store stops new requests but an
already accepted sibling may still complete.
"""

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge
from cocotb_tests.byte_coverage import Cases
from cocotb_tests.cpu_structs import PTW_RESP_FIELDS
from config import pma_cached_limit
from utils.packed_structs import assert_port_width, pack_struct

SECTOR = 32
MASK64 = (1 << 64) - 1
DDR_BASE = 0x8000_0000
# The end of cached memory: the top of the 1 GiB of DDR, or with RVY the base
# of the tag table in its top 1/128 (riscv_pkg::PmaCachedLimit).
DDR_LIMIT = pma_cached_limit(30)
BRAM_LIMIT = 0x4_0000

# Exception causes.
LOAD_MISALIGN, LOAD_ACCESS, STORE_MISALIGN, STORE_ACCESS = 4, 5, 6, 7
LOAD_PAGE, STORE_PAGE = 13, 15

# riscv_pkg::data_fault_kind_e
DFAULT_NONE, DFAULT_PAGE, DFAULT_ACCESS = 0, 2, 3

SIZE_CODE = {2: 1, 4: 2, 8: 3}  # bytes -> mem_size_e


def device_ok(pa: int) -> bool:
    """Return whether pa is in a device window (riscv_pkg::pma_device_ok)."""
    if pa >> 32:
        return False
    page = (pa >> 12) & 0xFFFFF
    return (
        0x40000 <= page <= 0x40030
        or (page >> 10) == (0x44000 >> 10)
        or (page >> 9) == 0x240
    )


def region(pa: int) -> str:
    """Return a part's region verdict: ok, misalign or access (ma_pkg::region)."""
    if DDR_BASE <= pa < DDR_LIMIT:
        return "ok"
    if pa < BRAM_LIMIT or device_ok(pa):
        return "misalign"
    return "access"


@dataclass
class Leaf:
    """A page-table leaf: walk fault kind or a mapping with permissions."""

    fault: int = DFAULT_NONE
    ppn: int = 0
    level: int = 0
    r: int = 1
    w: int = 1
    x: int = 0
    u: int = 0
    d: int = 1
    g: int = 0
    pbmt: int = 0


@dataclass
class Access:
    """One engine operation and the environment it runs in."""

    va: int
    nbytes: int
    store: bool
    unsigned: bool = False
    fp: bool = False
    rd: int = 5
    suppress_wb: bool = False  # Pin-level test override.
    rs2: int = 7
    translate: bool = False
    priv_u: bool = False
    sum_: bool = False
    mxr: bool = False
    leaves: dict[int, Leaf] = field(default_factory=dict)
    error_ids: tuple[int, ...] = ()

    @property
    def rd_valid(self) -> bool:
        """Integer x0 suppresses load writeback. FP f0 is a real destination."""
        return not self.store and (self.fp or self.rd != 0) and not self.suppress_wb


# (identity, write, sector address, beat, byte mask)
Request = tuple[int, int, int, int, int]


@dataclass
class Trace:
    """One operation's rising-edge events, including its drain interval."""

    issued: list[tuple[int, Request]] = field(default_factory=list)
    replies: list[tuple[int, int, bool]] = field(default_factory=list)
    writes: list[tuple[int, int, int, int]] = field(default_factory=list)
    faults: list[tuple[int, int, int]] = field(default_factory=list)
    done: list[int] = field(default_factory=list)
    fatal: list[tuple[int, int]] = field(default_factory=list)


class Env:
    """Register file, walker and line-client models around the DUT."""

    def __init__(self, dut: Any, rng: random.Random) -> None:
        """Hold the DUT, the random source and the memory, register and request state."""
        self.dut = dut
        self.rng = rng
        self.mem: dict[int, int] = {}  # byte address -> value
        # x0 has no backing storage.
        self.regs = {
            (fp, i): rng.getrandbits(64) for fp in (0, 1) for i in range(32) if fp or i
        }
        self.access: Access | None = None
        self.walks: list[int] = []
        self.plan: list[Request] = []
        self.trace = Trace()
        self.stall_after_first = False
        self.delays: tuple[int, int] | None = None

    def begin(self, a: Access) -> None:
        """Freeze the instruction's transfers before any request is visible."""
        self.access = a
        self.walks.clear()
        self.trace = Trace()
        self.plan = []
        parts = reference(a)[3]
        value = self.source(a) if a.store else 0
        remaining = a.nbytes
        for rid, (_, pa) in enumerate(parts):
            lane = pa % SECTOR
            width = min(remaining, SECTOR - lane)
            mask = ((1 << width) - 1) << lane if a.store else 0
            self.plan.append((rid, int(a.store), pa - lane, value << (8 * lane), mask))
            value >>= 8 * width
            remaining -= width

    def source(self, a: Access) -> int:
        """Architectural store source selected by the instruction."""
        if not a.fp and a.rs2 == 0:
            return 0
        return self.regs[int(a.fp), a.rs2]

    def byte(self, addr: int) -> int:
        """Return memory byte at addr (deterministic default pattern)."""
        return self.mem.get(addr, (addr * 37 + (addr >> 8) * 11) & 0xFF)

    def sector(self, base: int) -> int:
        """Return a 32-byte sector as an integer, byte 0 least significant."""
        return sum(self.byte(base + i) << (8 * i) for i in range(SECTOR))

    async def regfile(self) -> None:
        """Drive the register read data for the presented address every cycle."""
        while True:
            await RisingEdge(self.dut.i_clk)
            await ReadOnly()
            fp = int(self.dut.o_rf_read_fp.value)
            addr = int(self.dut.o_rf_read_addr.value)
            await FallingEdge(self.dut.i_clk)
            self.dut.i_rf_read_data.value = self.regs[fp, addr] if fp or addr else 0

    async def walker(self) -> None:
        """Accept walks with random readiness and answer after random delays."""
        dut = self.dut
        pending: list[tuple[int, int]] = []  # (cycles left, vpn)
        while True:
            await FallingEdge(dut.i_clk)
            dut.i_walk_resp_valid.value = 0
            for i, (left, vpn) in enumerate(pending):
                pending[i] = (left - 1, vpn)
            if pending and pending[0][0] <= 0:
                _, vpn = pending.pop(0)
                assert self.access is not None
                leaf = self.access.leaves.get(vpn, Leaf(fault=DFAULT_PAGE))
                dut.i_walk_resp.value = pack_walk_resp(vpn, leaf)
                dut.i_walk_resp_valid.value = 1
            ready = self.rng.random() < 0.6
            dut.i_walk_req_ready.value = int(ready)
            await RisingEdge(dut.i_clk)
            if ready and int(dut.o_walk_req_valid.value):
                vpn = int(dut.o_walk_vpn.value)
                self.walks.append(vpn)
                pending.append((self.rng.randint(1, 6), vpn))

    async def line_client(self) -> None:
        """Accept sector requests and answer them in random order."""
        dut = self.dut
        pending: list[list[int]] = []  # [cycles left, id, write, addr, data, mask]
        edge = 0
        held = None
        while True:
            await FallingEdge(dut.i_clk)
            dut.i_lc_resp_valid.value = 0
            dut.i_lc_resp_error.value = 0
            for p in pending:
                p[0] -= 1
            due = [p for p in pending if p[0] <= 0]
            if due:
                p = self.rng.choice(due)
                pending.remove(p)
                _, rid, write, addr, data, mask = p
                assert self.access is not None
                error = rid in self.access.error_ids
                if write and not error:
                    for i in range(SECTOR):
                        if (mask >> i) & 1:
                            self.mem[addr + i] = (data >> (8 * i)) & 0xFF
                dut.i_lc_resp_valid.value = 1
                dut.i_lc_resp_id.value = rid
                dut.i_lc_resp_error.value = int(error)
                dut.i_lc_resp_data.value = 0 if write else self.sector(addr)
            ready = self.delays is not None or self.rng.random() < 0.7
            if self.stall_after_first and self.trace.issued:
                ready = False
            dut.i_lc_req_ready.value = int(ready)
            # Sample together before the active edge changes the state.
            await RisingEdge(dut.i_clk)
            edge += 1
            if int(dut.i_rst.value):
                self.access = None
            if self.access is None:
                held = None
                continue
            a, trace = self.access, self.trace
            if int(dut.o_rf_read_en.value):
                assert a.store and (
                    int(dut.o_rf_read_fp.value),
                    int(dut.o_rf_read_addr.value),
                ) == (int(a.fp), a.rs2), (a, trace)
            if int(dut.o_wb_valid.value):
                trace.writes.append(
                    (
                        edge,
                        int(dut.o_wb_fp.value),
                        int(dut.o_wb_rd.value),
                        int(dut.o_wb_data.value),
                    )
                )
            if int(dut.o_fault.value):
                trace.faults.append(
                    (edge, int(dut.o_fault_cause.value), int(dut.o_fault_tval.value))
                )
            if int(dut.o_done.value):
                trace.done.append(edge)
            if int(dut.o_fatal_error.value):
                trace.fatal.append((edge, int(dut.o_fatal_addr.value)))
                assert int(dut.o_busy.value)
            failed = a.store and any(error for _, _, error in trace.replies)
            assert bool(int(dut.o_fatal_error.value)) == failed, (a, trace)
            if int(dut.i_lc_resp_valid.value):
                rid = int(dut.i_lc_resp_id.value)
                error = bool(int(dut.i_lc_resp_error.value))
                assert rid < len(trace.issued) and error == (rid in a.error_ids)
                trace.replies.append((edge, rid, error))
                failed |= a.store and error
            valid = bool(int(dut.o_lc_req_valid.value))
            if failed or int(dut.i_fatal_stop.value):
                assert not valid and not int(dut.o_walk_req_valid.value), (a, trace)
                assert not (trace.writes or trace.faults or trace.done), (a, trace)
                held = None
                continue
            if not valid:
                assert held is None, ("withdrew request", held)
                continue
            req = (
                int(dut.o_lc_req_id.value),
                int(dut.o_lc_req_write.value),
                int(dut.o_lc_req_addr.value),
                int(dut.o_lc_req_data.value),
                int(dut.o_lc_req_mask.value),
            )
            assert held is None or held == req, (held, req)
            index = len(trace.issued)
            assert index < len(self.plan), ("extra request", a, req, trace)
            expected = self.plan[index]
            assert req[:3] == expected[:3] and req[4] == expected[4], (a, req, expected)
            for lane in range(SECTOR):
                if expected[4] & (1 << lane):
                    assert ((req[3] ^ expected[3]) >> (8 * lane)) & 255 == 0, (
                        a,
                        req,
                        expected,
                        lane,
                    )
            held = None if ready else req
            if ready:
                trace.issued.append((edge, req))
                delay = self.delays[index] if self.delays else self.rng.randint(1, 8)
                pending.append([delay, *req])


def walk_fault(leaf: Leaf) -> int:
    """Reject reserved PTEs and misaligned superpages at the walker."""
    if leaf.fault != DFAULT_NONE:
        return leaf.fault
    if not (leaf.r or leaf.x) or (leaf.w and not leaf.r):
        return DFAULT_PAGE
    if leaf.ppn & ((1 << (9 * leaf.level)) - 1):
        return DFAULT_PAGE
    return DFAULT_NONE


def pack_walk_resp(vpn: int, leaf: Leaf) -> int:
    """Pack riscv_pkg::ptw_resp_t from PTW_RESP_FIELDS."""
    return pack_struct(
        PTW_RESP_FIELDS,
        {
            "pbmt": leaf.pbmt,
            "fault_kind": walk_fault(leaf),
            "vpn": vpn,
            "ppn": leaf.ppn,
            "level": leaf.level,
            "perm_r": leaf.r,
            "perm_w": leaf.w,
            "perm_x": leaf.x,
            "perm_u": leaf.u,
            "perm_d": leaf.d,
            "perm_g": leaf.g,
        },
    )


def canonical(va: int) -> bool:
    """Return whether va is a canonical Sv39 address."""
    top = va >> 38
    return top in (0, (1 << 26) - 1)


def translate_part(a: Access, va: int) -> tuple[str, int]:
    """Return (verdict, pa) for one part under the access's translation."""
    if not a.translate:
        return region(va), va
    if not canonical(va):
        return "page", 0
    vpn = (va >> 12) & ((1 << 27) - 1)
    leaf = a.leaves.get(vpn, Leaf(fault=DFAULT_PAGE))
    if walk_fault(leaf) == DFAULT_PAGE:
        return "page", 0
    if leaf.fault == DFAULT_ACCESS and not leaf.pbmt:
        return "access", 0
    priv_ok = (a.priv_u or a.sum_) if leaf.u else not a.priv_u
    perm = (
        priv_ok and leaf.w and leaf.d
        if a.store
        else priv_ok and (leaf.r or (a.mxr and leaf.x))
    )
    if not perm:
        return "page", 0
    if leaf.fault == DFAULT_ACCESS:
        return "access", 0
    if leaf.ppn >> 20:
        return "access", 0
    if leaf.level == 2:
        ppn = (leaf.ppn & ~((1 << 18) - 1)) | ((va >> 12) & ((1 << 18) - 1))
    elif leaf.level == 1:
        ppn = (leaf.ppn & ~((1 << 9) - 1)) | ((va >> 12) & ((1 << 9) - 1))
    else:
        ppn = leaf.ppn
    pa = (ppn << 12) | (va & 0xFFF)
    return region(pa), pa


def cause_of(verdict: str, store: bool) -> int:
    """Return the exception cause for a part verdict."""
    return {
        "misalign": STORE_MISALIGN if store else LOAD_MISALIGN,
        "page": STORE_PAGE if store else LOAD_PAGE,
        "access": STORE_ACCESS if store else LOAD_ACCESS,
    }[verdict]


def reference(a: Access) -> tuple[str, int, int, list[tuple[int, int]]]:
    """Return (kind, cause, tval, parts) where parts are (va, pa) pairs."""
    va = a.va
    split = (va % SECTOR) + a.nbytes > SECTOR
    upper = ((va >> 5) + 1) << 5 & MASK64
    lower_v, lower_pa = translate_part(a, va)
    if lower_v != "ok":
        return "fault", cause_of(lower_v, a.store), va, []
    parts = [(va, lower_pa)]
    if split:
        if a.translate and (upper >> 12) == (va >> 12):
            upper_pa = (lower_pa & ~0xFFF) | (upper & 0xFFF)
            upper_v = region(upper_pa)
        else:
            upper_v, upper_pa = translate_part(a, upper)
        if upper_v != "ok":
            tval = va if upper_v == "misalign" else upper
            return "fault", cause_of(upper_v, a.store), tval, []
        parts.append((upper, upper_pa))
    return "ok", 0, 0, parts


def expected_load(env: Env, a: Access, parts: list[tuple[int, int]]) -> int:
    """Return the register value a load writes."""
    raw = 0
    for k in range(a.nbytes):
        byte_va = (a.va + k) & MASK64
        if len(parts) == 2 and (byte_va - parts[1][0]) & MASK64 < SECTOR:
            pa = parts[1][1] + ((byte_va - parts[1][0]) & MASK64)
        else:
            pa = parts[0][1] + ((byte_va - parts[0][0]) & MASK64)
        raw |= env.byte(pa) << (8 * k)
    bits = 8 * a.nbytes
    if a.fp and a.nbytes < 8:
        return (MASK64 ^ ((1 << bits) - 1)) | raw
    if a.nbytes == 8 or a.unsigned:
        return raw
    if raw >> (bits - 1):
        raw |= MASK64 & ~((1 << bits) - 1)
    return raw


async def _reset(dut: Any) -> None:
    for name in (
        "i_start",
        "i_va",
        "i_size",
        "i_unsigned",
        "i_store",
        "i_fp",
        "i_rd",
        "i_rd_valid",
        "i_rs2",
        "i_translate",
        "i_eff_priv_u",
        "i_sum",
        "i_mxr",
        "i_fatal_stop",
        "i_walk_req_ready",
        "i_walk_resp_valid",
        "i_walk_resp",
        "i_lc_req_ready",
        "i_lc_resp_valid",
        "i_lc_resp_id",
        "i_lc_resp_error",
        "i_lc_resp_data",
        "i_rf_read_data",
    ):
        getattr(dut, name).value = 0
    dut.i_older_vector_mem_done.value = 1
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


async def setup(dut: Any, seed: int, *, model_line_client: bool = True) -> Env:
    """Reset the engine and start the models, with optional manual line responses."""
    assert_port_width(dut.i_walk_resp, PTW_RESP_FIELDS)
    Clock(dut.i_clk, 10, unit="ns").start()
    env = Env(dut, random.Random(seed))
    await _reset(dut)
    cocotb.start_soon(env.regfile())
    cocotb.start_soon(env.walker())
    if model_line_client:
        cocotb.start_soon(env.line_client())
    return env


async def start_access(env: Env, a: Access) -> None:
    """Reset the per-access trace and pulse the engine start input."""
    dut = env.dut
    await FallingEdge(dut.i_clk)
    env.begin(a)
    dut.i_start.value = 1
    dut.i_va.value = a.va
    dut.i_size.value = SIZE_CODE[a.nbytes]
    dut.i_unsigned.value = int(a.unsigned)
    dut.i_store.value = int(a.store)
    dut.i_fp.value = int(a.fp)
    dut.i_rd.value = a.rd
    dut.i_rd_valid.value = int(a.rd_valid)
    dut.i_rs2.value = a.rs2
    dut.i_translate.value = int(a.translate)
    dut.i_eff_priv_u.value = int(a.priv_u)
    dut.i_sum.value = int(a.sum_)
    dut.i_mxr.value = int(a.mxr)
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 0


async def run_access(env: Env, a: Access, max_cycles: int = 400) -> Trace:
    """Start one instruction, record the terminal edge and check the drain."""
    dut = env.dut
    before = dict(env.mem)
    await start_access(env, a)
    trace = env.trace
    for _ in range(max_cycles):
        await FallingEdge(dut.i_clk)
        if trace.fatal or ((trace.faults or trace.done) and not int(dut.o_busy.value)):
            break
    else:
        raise AssertionError(f"engine did not finish: {a}, {trace}")
    # The line client continues recording every edge, including late replies.
    for _ in range(12):
        await FallingEdge(dut.i_clk)
    check(env, a, before, trace)
    return trace


def expected_walks(a: Access) -> list[int]:
    """Return the pages the engine must walk, in order."""
    if not a.translate:
        return []
    walks = []
    va = a.va
    if not canonical(va):
        return []
    walks.append((va >> 12) & ((1 << 27) - 1))
    if translate_part(a, va)[0] != "ok":
        return walks
    upper = ((va >> 5) + 1) << 5 & MASK64
    split = (va % SECTOR) + a.nbytes > SECTOR
    if split and (upper >> 12) != (va >> 12) and canonical(upper):
        walks.append((upper >> 12) & ((1 << 27) - 1))
    return walks


def check(env: Env, a: Access, before: dict[int, int], trace: Trace) -> None:
    """Match responses to the predicted sequence, including a fatal prefix."""
    kind, cause, tval, parts = reference(a)
    assert env.walks == expected_walks(a), ("walks", a, env.walks, expected_walks(a))
    issued = len(trace.issued)
    assert sorted(rid for _, rid, _ in trace.replies) == list(range(issued)), (a, trace)
    errors = [(edge, rid) for edge, rid, error in trace.replies if error]
    fatal = a.store and bool(a.error_ids)
    if fatal:
        assert errors and trace.fatal and not (trace.done or trace.faults), (a, trace)
        first_edge, first_id = errors[0]
        expected_addr = parts[first_id][1] & ~(SECTOR - 1)
        assert all(edge < first_edge for edge, _ in trace.issued), (a, trace)
        assert trace.fatal[0] == (first_edge + 1, expected_addr), (a, trace)
        assert all(addr == expected_addr for _, addr in trace.fatal), (a, trace)
    else:
        assert issued == len(parts) and not trace.fatal, (a, trace)
        assert len(trace.done) + len(trace.faults) == 1, (a, trace)
        if kind == "fault" or a.error_ids:
            if a.error_ids:
                cause, tval = LOAD_ACCESS, parts[min(a.error_ids)][0]
            assert trace.faults and trace.faults[0][1:] == (cause, tval), (a, trace)
            terminal = trace.faults[0][0]
        else:
            assert trace.done, (a, trace)
            terminal = trace.done[0]
        assert all(edge < terminal for edge, _, _ in trace.replies), (
            "early finish",
            a,
            trace,
        )
    if trace.done and a.rd_valid:
        assert trace.writes == [
            (trace.done[0], int(a.fp), a.rd, expected_load(env, a, parts))
        ], (a, trace)
    else:
        assert not trace.writes, (a, trace)

    # Reconstruct the installed bytes by virtual byte offset independently of
    # the bus masks. A sibling accepted before a failed write can still land.
    exp = dict(before)
    if a.store and parts:
        value = env.source(a)
        for k in range(a.nbytes):
            byte_va = (a.va + k) & MASK64
            rid = int(len(parts) == 2 and (byte_va - parts[1][0]) & MASK64 < SECTOR)
            if rid < issued and rid not in a.error_ids:
                pa = parts[rid][1] + ((byte_va - parts[rid][0]) & MASK64)
                exp[pa] = (value >> (8 * k)) & 0xFF
    assert env.mem == exp, ("memory after drain", a, trace)


def misaligned_va(rng: random.Random, base: int, nbytes: int) -> int:
    """Return a misaligned address near a sector, line or page end in base's page."""
    boundary = rng.choice([SECTOR, 64, 4096])
    page_off = rng.randrange(0, 4096, boundary) + boundary
    va = base + page_off - rng.randint(1, nbytes)
    if va % nbytes == 0:
        va += 1
    if rng.random() < 0.3:
        va = base + rng.randrange(0, 4096 - nbytes)
        if va % nbytes == 0:
            va += 1
    return va


def random_leaf(rng: random.Random, store: bool) -> Leaf:
    """Return a mostly valid leaf mapping into DDR, sometimes a faulting one."""
    choice = rng.random()
    ppn = (DDR_BASE >> 12) + rng.randrange(0, 4096)
    if choice < 0.64:
        return Leaf(ppn=ppn, g=ppn & 1)
    if choice < 0.68:
        return Leaf(ppn=ppn, d=0)
    if choice < 0.70:
        return Leaf(ppn=ppn, r=0, w=1, x=1)
    if choice < 0.76:
        return Leaf(fault=DFAULT_PAGE)
    if choice < 0.80:
        return Leaf(fault=DFAULT_ACCESS)
    if choice < 0.86:
        return Leaf(ppn=ppn, w=0) if store else Leaf(ppn=ppn, r=0, w=0, x=1)
    if choice < 0.90:
        return Leaf(ppn=rng.choice([0x10, 0x40000, 0x50000]))  # BRAM, device, hole
    if choice < 0.94:
        return Leaf(ppn=ppn, u=1)
    if choice < 0.96:
        return Leaf(ppn=1 << 30)  # beyond the physical address width
    if choice < 0.98:
        return Leaf(ppn=(DDR_BASE >> 12) | (rng.randrange(4) << 9), level=1)
    return Leaf(ppn=DDR_BASE >> 12, level=2)


async def random_accesses(dut: Any, seed: int, count: int, translate: bool) -> None:
    """Run random accesses through the engine and check each."""
    env = await setup(dut, seed)
    rng = env.rng
    seen: dict[str, int] = {}
    for n in range(count):
        nbytes = rng.choice([2, 4, 8])
        store = rng.random() < 0.5
        if translate:
            base = rng.choice(
                [0x10_0000, 0x3F_FFFF_F000, 0x7_0000_0000, 0xFFFF_FFFF_FFFF_F000]
            )
            va = misaligned_va(rng, base, nbytes)
            a = Access(va=va, nbytes=nbytes, store=store, translate=True)
            a.priv_u = rng.random() < 0.3
            a.sum_ = rng.random() < 0.5
            a.mxr = rng.random() < 0.3
            lo = (va >> 12) & ((1 << 27) - 1)
            hi = (lo + 1) & ((1 << 27) - 1)
            lower = a.leaves[lo] = random_leaf(rng, store)
            upper = random_leaf(rng, store)
            if lo >> (9 * lower.level) == hi >> (9 * lower.level):
                upper = lower
            elif lo >> (9 * upper.level) == hi >> (9 * upper.level):
                # The second leaf cannot cover an already mapped first page.
                upper = Leaf(ppn=DDR_BASE >> 12)
            a.leaves[hi] = upper
        else:
            base = rng.choice(
                [DDR_BASE + rng.randrange(0, 1 << 20, 4096)] * 6
                + [0x3_F000, 0x4003_0000, 0x5000_0000, DDR_LIMIT - 4096, 0x1_0000_0000]
                + [0xFFFF_FFFF_FFFF_F000]
            )
            va = misaligned_va(rng, base, nbytes)
            a = Access(va=va, nbytes=nbytes, store=store)
        a.unsigned = rng.random() < 0.5 and nbytes != 8
        a.fp = rng.random() < 0.3
        a.unsigned = a.unsigned and not a.fp
        a.rd = rng.randrange(32)
        a.rs2 = rng.randrange(32)
        kind, cause, tval, parts = reference(a)
        if parts and rng.random() < 0.05:
            a.error_ids = (rng.randrange(len(parts)),)
        await run_access(env, a)
        if a.error_ids and a.store:
            seen["store error"] = seen.get("store error", 0) + 1
            # A failed write is terminal until reset.
            dut.i_rst.value = 1
            await FallingEdge(dut.i_clk)
            await FallingEdge(dut.i_clk)
            dut.i_rst.value = 0
            continue
        if a.error_ids:
            key = "error"
        elif kind == "fault":
            key = "upper fault" if tval != a.va else "lower fault"
        else:
            key = ("split " if len(parts) == 2 else "single ") + (
                "store" if a.store else "load"
            )
        seen[key] = seen.get(key, 0) + 1
        dut._log.debug("access %d ok: %s", n, a)
    dut._log.info("outcomes: %s", seen)
    for key in (
        "split store",
        "split load",
        "single store",
        "single load",
        "lower fault",
    ):
        assert seen.get(key, 0) >= 10, (key, seen)
    assert seen.get("store error", 0) > 0, seen
    if translate:
        assert seen.get("upper fault", 0) >= 5, seen


@cocotb.test()
async def test_half_fp_transfers(dut: Any) -> None:
    """FLH boxes every payload and FSH preserves bytes across sector and page splits."""
    env = await setup(dut, seed=272)
    for offset in (1, 7, 31, 63, 4095):
        for payload in (0x0000, 0x3C00, 0x7C01, 0x8000, 0xFE55):
            va = DDR_BASE + offset
            env.regs[(1, 7)] = 0x1234_5678_9ABC_0000 | payload
            for store in (True, False):
                a = Access(va=va, nbytes=2, store=store, fp=True)
                await run_access(env, a)


@cocotb.test()
async def test_zero_register_splits(dut: Any) -> None:
    """x0 stores zeros, f0 stores data, and only f0 can take a load."""
    env = await setup(dut, seed=21)
    env.regs[1, 0] = 0x89AB_CDEF_0123_4567
    for offset in (29, 4093):
        va = DDR_BASE + offset
        for fp in (False, True):
            for k in range(-1, 9):
                env.mem[va + k] = 0xA5
            await run_access(env, Access(va, 8, True, fp=fp, rs2=0))
            expected = 0x89AB_CDEF_0123_4567 if fp else 0
            assert bytes(env.mem[va + k] for k in range(8)) == expected.to_bytes(
                8, "little"
            )
            await run_access(env, Access(va, 8, False, fp=fp, rd=0))
            # Pin-level suppression with an otherwise writable destination.
            await run_access(env, Access(va, 4, False, fp=fp, rd=6, suppress_wb=True))


@cocotb.test()
async def test_split_leaf_permissions(dut: Any) -> None:
    """Check execute-only, reserved and clean writable PTEs on either page."""
    env = await setup(dut, seed=22)
    va = 0x100FFD
    vpn = va >> 12
    for part in (0, 1):
        ppn = (DDR_BASE >> 12) + part
        for store, mxr, leaf, ok in (
            (False, False, Leaf(ppn=ppn, r=0, w=0, x=1), False),
            (False, True, Leaf(ppn=ppn, r=0, w=0, x=1), True),
            (False, True, Leaf(ppn=ppn, r=0, w=1, x=1), False),
            (True, False, Leaf(ppn=ppn, d=0), False),
        ):
            a = Access(va, 8, store, translate=True, mxr=mxr)
            a.leaves = {vpn + i: Leaf(ppn=(DDR_BASE >> 12) + i) for i in (0, 1)}
            a.leaves[vpn + part] = leaf
            trace = await run_access(env, a)
            if ok:
                assert trace.done
            else:
                assert trace.faults[0][1:] == (
                    STORE_PAGE if store else LOAD_PAGE,
                    va if part == 0 else 0x101000,
                )
    for level in (1, 2):
        mapping = Leaf(ppn=DDR_BASE >> 12, level=level)
        a = Access(
            va, 8, False, translate=True, leaves={vpn: mapping, vpn + 1: mapping}
        )
        await run_access(env, a)
        assert env.walks == [vpn, vpn + 1]


@cocotb.test()
async def test_store_error_with_sibling_in_flight(dut: Any) -> None:
    """Both writes launch before an error, with the upper reply first or last."""
    env = await setup(dut, seed=23)
    for failing in (0, 1):
        env.delays = (4, 8) if failing == 0 else (8, 2)
        a = Access(DDR_BASE + 0x1D, 8, True, error_ids=(failing,))
        trace = await run_access(env, a)
        assert [rid for _, rid, _ in trace.replies] == [failing, 1 - failing], trace
        dut.i_rst.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = 0


@cocotb.test()
async def test_bare_random(dut: Any) -> None:
    """Untranslated accesses across sectors, lines and pages, in every region."""
    await random_accesses(dut, seed=1, count=300, translate=False)


@cocotb.test()
async def test_translated_random(dut: Any) -> None:
    """Sv39 accesses with faulting, read-only, user, superpage and unmapped leaves."""
    await random_accesses(dut, seed=2, count=300, translate=True)


@cocotb.test()
async def test_upper_page_fault_leaves_memory(dut: Any) -> None:
    """A store whose upper page faults reports the upper page base and writes nothing."""
    env = await setup(dut, seed=3)
    va = 0x10_0FFD
    a = Access(va=va, nbytes=8, store=True, translate=True)
    a.leaves[va >> 12] = Leaf(ppn=DDR_BASE >> 12)
    a.leaves[(va >> 12) + 1] = Leaf(fault=DFAULT_PAGE)
    before = dict(env.mem)
    result = await run_access(env, a)
    assert len(result.faults) == 1
    assert (result.faults[0][1], result.faults[0][2]) == (STORE_PAGE, 0x10_1000)
    assert not env.trace.issued and env.mem == before


@cocotb.test()
async def test_load_error_trap_value(dut: Any) -> None:
    """A split load's response error reports the first byte of the lowest failed part."""
    env = await setup(dut, seed=8)
    va = DDR_BASE + 0x1D
    for error_ids, want in (((0,), va), ((1,), DDR_BASE + 0x20), ((0, 1), va)):
        a = Access(va=va, nbytes=8, store=False, error_ids=error_ids)
        result = await run_access(env, a)
        assert len(result.faults) == 1 and not result.writes, (error_ids, result)
        assert (result.faults[0][1], result.faults[0][2]) == (LOAD_ACCESS, want), (
            error_ids,
            result,
        )


async def issue_split_store(dut: Any) -> tuple[int, int]:
    """Accept both sector writes before driving any responses."""
    env = await setup(dut, seed=4, model_line_client=False)
    sectors = (DDR_BASE + SECTOR, DDR_BASE + 2 * SECTOR)
    await start_access(env, Access(va=sectors[1] - 4, nbytes=8, store=True))
    dut.i_lc_req_ready.value = 1
    for rid, addr in enumerate(sectors):
        for _ in range(40):
            await ReadOnly()
            if int(dut.o_lc_req_valid.value):
                assert int(dut.o_lc_req_id.value) == rid
                assert int(dut.o_lc_req_addr.value) == addr
                assert int(dut.o_lc_req_write.value)
                await FallingEdge(dut.i_clk)
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(f"no sector write {rid} to {addr:#x}")
    return sectors


async def fail_sector(dut: Any, rid: int) -> None:
    """Drive one failed write response and wait for the engine to sample it."""
    dut.i_lc_resp_id.value = rid
    dut.i_lc_resp_valid.value = 1
    dut.i_lc_resp_error.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_lc_resp_valid.value = 0
    dut.i_lc_resp_error.value = 0
    await ReadOnly()


def check_stopped(dut: Any, fatal_addr: int | None) -> None:
    """Check the terminal state and the engine's local fatal record."""
    assert int(dut.o_busy.value)
    assert not int(dut.o_done.value) and not int(dut.o_fault.value)
    assert not int(dut.o_lc_req_valid.value) and not int(dut.o_wb_valid.value)
    assert int(dut.o_fatal_error.value) == int(fatal_addr is not None)
    assert int(dut.o_fatal_addr.value) == (0 if fatal_addr is None else fatal_addr)


@cocotb.test()
@cocotb.parametrize(first_id=[0, 1])
async def test_split_store_records_first_failed_sector(dut: Any, first_id: int) -> None:
    """Fail both writes and preserve the first sector recorded in either order."""
    sectors = await issue_split_store(dut)
    await fail_sector(dut, first_id)
    check_stopped(dut, sectors[first_id])
    await FallingEdge(dut.i_clk)
    await fail_sector(dut, 1 - first_id)
    check_stopped(dut, sectors[first_id])


@cocotb.test()
async def test_fatal_stop_is_terminal(dut: Any) -> None:
    """A hart stop precedes both failed writes and prevents a local fatal record."""
    await issue_split_store(dut)
    dut.i_fatal_stop.value = 1
    await FallingEdge(dut.i_clk)
    await ReadOnly()
    check_stopped(dut, None)
    await FallingEdge(dut.i_clk)
    await fail_sector(dut, 1)
    check_stopped(dut, None)
    await FallingEdge(dut.i_clk)
    dut.i_fatal_stop.value = 0
    await fail_sector(dut, 0)
    for _ in range(60):
        check_stopped(dut, None)
        await FallingEdge(dut.i_clk)
        await ReadOnly()


@cocotb.test()
async def test_waits_for_older_vector_memory(dut: Any) -> None:
    """The engine starts no work until older vector memory has completed."""
    env = await setup(dut, seed=5)
    a = Access(va=DDR_BASE + 0x3E, nbytes=4, store=False)
    env.begin(a)
    dut.i_older_vector_mem_done.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 1
    dut.i_va.value = a.va
    dut.i_size.value = SIZE_CODE[4]
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 0
    for _ in range(30):
        await ReadOnly()
        assert not int(dut.o_lc_req_valid.value) and not int(dut.o_walk_req_valid.value)
        await FallingEdge(dut.i_clk)
    dut.i_older_vector_mem_done.value = 1
    for _ in range(200):
        await ReadOnly()
        if int(dut.o_done.value):
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError("engine did not finish after the vector condition cleared")


@cocotb.test()
async def test_store_error_stops_upper_request(dut: Any) -> None:
    """A failed lower write records its sector and blocks the upper request."""
    env = await setup(dut, seed=6)
    a = Access(va=DDR_BASE + 0x1D, nbytes=8, store=True, error_ids=(0,))
    env.stall_after_first = True
    trace = await run_access(env, a, max_cycles=200)
    assert int(dut.o_fatal_addr.value) == DDR_BASE
    env.stall_after_first = False
    for _ in range(30):
        await FallingEdge(dut.i_clk)
        await ReadOnly()
        assert not int(dut.o_lc_req_valid.value), "request after a failed write"
        assert not int(dut.o_done.value) and not int(dut.o_fault.value)
    assert [req[0] for _, req in trace.issued] == [0], trace


@cocotb.test()
async def test_hart_stop_masks_upper_write_error(dut: Any) -> None:
    """Latch the first failed write through a hart stop or a second failure."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for lower_error, stop in ((0, "never"), (0, "late"), (0, "same"), (1, "never")):
        await _reset(dut)
        assert not int(dut.o_fatal_error.value) and not int(dut.o_busy.value)
        dut.i_va.value = DDR_BASE + SECTOR - 1
        dut.i_store.value = 1
        dut.i_size.value = SIZE_CODE[8]
        dut.i_lc_req_ready.value = 1
        dut.i_start.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_start.value = 0
        ids = []
        for _ in range(16):
            await RisingEdge(dut.i_clk)
            if int(dut.o_lc_req_valid.value):
                assert int(dut.o_lc_req_write.value)
                ids.append(int(dut.o_lc_req_id.value))
                if len(ids) == 2:
                    break
        assert ids == [0, 1]
        await FallingEdge(dut.i_clk)
        # Both writes have issued. A failed ID 0 must be fatal before ID 1 returns.
        assert not int(dut.o_fatal_error.value)
        dut.i_lc_resp_valid.value = 1
        dut.i_lc_resp_error.value = lower_error
        await FallingEdge(dut.i_clk)
        assert int(dut.o_fatal_error.value) == lower_error
        dut.i_lc_resp_id.value = 1
        dut.i_lc_resp_error.value = 1
        dut.i_fatal_stop.value = int(stop == "same")
        fatal = []
        for cycle in range(5):
            await ReadOnly()
            assert int(dut.o_busy.value) and not int(dut.o_lc_req_valid.value)
            assert not int(dut.o_done.value) and not int(dut.o_fault.value)
            assert not int(dut.o_wb_valid.value)
            if cycle:
                fatal.append(int(dut.o_fatal_error.value))
                expected_sector = DDR_BASE if lower_error else DDR_BASE + SECTOR
                assert int(dut.o_fatal_addr.value) == expected_sector
            await FallingEdge(dut.i_clk)
            dut.i_lc_resp_valid.value = 0
            dut.i_lc_resp_error.value = 0
            dut.i_fatal_stop.value = int(stop == "late" and cycle == 0)
        lower = "ERR" if lower_error else "OK"
        dut._log.info(
            "SD ids=%s responses=%s,ERR stop=%s fatal=%s", ids, lower, stop, fatal
        )
        assert fatal == [1, 1, 1, 1], (lower, stop, fatal)


@cocotb.test()
async def test_stop_while_request_offered(dut: Any) -> None:
    """A hart stop on the edge a request is offered and ready accepts nothing."""
    env = await setup(dut, seed=7)
    a = Access(va=DDR_BASE + 0x3C, nbytes=8, store=False)
    env.begin(a)
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 1
    dut.i_va.value = a.va
    dut.i_size.value = SIZE_CODE[8]
    await FallingEdge(dut.i_clk)
    dut.i_start.value = 0
    for _ in range(200):
        await ReadOnly()
        if int(dut.o_lc_req_valid.value):
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError("no request offered")
    await FallingEdge(dut.i_clk)
    dut.i_fatal_stop.value = 1
    await ReadOnly()
    assert not int(dut.o_lc_req_valid.value), "request offered while stopping"
    await FallingEdge(dut.i_clk)
    dut.i_fatal_stop.value = 0
    for _ in range(40):
        await ReadOnly()
        assert int(dut.o_busy.value) == 1
        assert not int(dut.o_lc_req_valid.value) and not int(dut.o_done.value)
        await FallingEdge(dut.i_clk)


@cocotb.test()
async def test_pbmt_page_boundaries(dut: Any) -> None:
    """Reject split NC/IO aliases before data issue and preserve faulting VAs."""
    env = await setup(dut, seed=17)
    for store in (False, True):
        for pbmt in (1, 2):
            for offset in (1, 29, 4093):
                va = 0x100000 + offset
                for lower_uncached, upper_uncached in (
                    (True, False),
                    (False, True),
                    (True, True),
                ):
                    if offset != 4093 and not lower_uncached:
                        continue
                    a = Access(va=va, nbytes=8, store=store, translate=True)
                    lower = DDR_BASE | (0x40000000 if lower_uncached else 0)
                    upper = DDR_BASE + 4096 | (0x40000000 if upper_uncached else 0)
                    a.leaves[va >> 12] = Leaf(
                        ppn=lower >> 12, pbmt=pbmt if lower_uncached else 0
                    )
                    a.leaves[(va >> 12) + 1] = Leaf(
                        ppn=upper >> 12, pbmt=pbmt if upper_uncached else 0
                    )
                    result = await run_access(env, a)
                    assert result.faults[0][1] == (
                        STORE_ACCESS if store else LOAD_ACCESS
                    )
                    assert result.faults[0][2] == (va if lower_uncached else 0x101000)
                    assert not env.trace.issued
            # BRAM has no encoded alias; it keeps the misaligned exception.
            a = Access(va=0x200001, nbytes=8, store=store, translate=True)
            a.leaves[a.va >> 12] = Leaf(ppn=0x10, pbmt=pbmt)
            result = await run_access(env, a)
            assert result.faults[0][1] == (STORE_MISALIGN if store else LOAD_MISALIGN)
            assert result.faults[0][2] == a.va
            assert not env.trace.issued


@cocotb.test()
async def test_no_alias_permission_precedence(dut: Any) -> None:
    """A refused NC/IO leaf checks permissions for either part before data issue."""
    env = await setup(dut, seed=19)
    for store in (False, True):
        for pbmt in (1, 2):
            for upper in (False, True):
                for denied in (False, True):
                    va = 0x100FFD
                    a = Access(va=va, nbytes=8, store=store, translate=True)
                    a.leaves[va >> 12] = Leaf(ppn=DDR_BASE >> 12)
                    refused_vpn = (va >> 12) + int(upper)
                    a.leaves[refused_vpn] = Leaf(
                        fault=DFAULT_ACCESS,
                        ppn=DDR_BASE >> 12,
                        pbmt=pbmt,
                        u=int(denied),
                    )
                    result = await run_access(env, a)
                    assert result.faults[0][1] == cause_of(
                        "page" if denied else "access", store
                    )
                    assert result.faults[0][2] == (0x101000 if upper else va)
                    assert not env.trace.issued


@cocotb.test()
async def test_request_control_cycles(dut: Any) -> None:
    """Issue controls arrive with the decision and hold across backpressure."""
    Clock(dut.i_clk, 10, unit="ns").start()

    async def tick(**values: int) -> None:
        await FallingEdge(dut.i_clk)
        for name, value in values.items():
            getattr(dut, name).value = value
        await RisingEdge(dut.i_clk)
        await ReadOnly()

    for store in (0, 1):
        for split in (0, 1):
            await tick(
                **{
                    name: 0
                    for name in (
                        "i_start",
                        "i_unsigned",
                        "i_fp",
                        "i_translate",
                        "i_eff_priv_u",
                        "i_sum",
                        "i_mxr",
                        "i_fatal_stop",
                        "i_walk_req_ready",
                        "i_walk_resp_valid",
                        "i_walk_resp",
                        "i_lc_req_ready",
                        "i_lc_resp_valid",
                        "i_lc_resp_id",
                        "i_lc_resp_error",
                        "i_lc_resp_data",
                    )
                },
                i_rst=1,
                i_older_vector_mem_done=1,
                i_store=store,
                i_va=DDR_BASE + (31 if split else 1),
                i_size=3,
                i_rd=5,
                i_rd_valid=1,
                i_rs2=7,
                i_rf_read_data=0x12345678,
            )
            await tick(i_rst=0, i_start=1)
            # ORDER, optional store-data read/capture, XLATE(s), DECIDE.
            first_request = 3 + split + 2 * store
            for cycle in range(1, first_request + 1):
                await tick(i_start=0)
                assert int(dut.o_lc_req_valid.value) == int(cycle == first_request), (
                    store,
                    split,
                    cycle,
                    first_request,
                )
            assert int(dut.o_lc_req_id.value) == 0
            lower = DDR_BASE
            assert int(dut.o_lc_req_addr.value) == lower
            for _ in range(3):
                await tick()
                assert int(dut.o_lc_req_valid.value) == 1
                assert int(dut.o_lc_req_id.value) == 0
                assert int(dut.o_lc_req_addr.value) == lower
            await tick(i_lc_req_ready=1)
            assert int(dut.o_lc_req_valid.value) == split
            if split:
                assert int(dut.o_lc_req_id.value) == 1
                assert int(dut.o_lc_req_addr.value) == lower + SECTOR
                await tick(i_lc_req_ready=0)
                assert int(dut.o_lc_req_valid.value) == 1
                assert int(dut.o_lc_req_id.value) == 1
                await tick(i_lc_req_ready=1)
            assert int(dut.o_lc_req_valid.value) == 0
            await tick(i_lc_resp_valid=1, i_lc_resp_id=0)
            if split:
                await tick(i_lc_resp_id=1)
            assert int(dut.o_done.value) == 1
            await tick(i_lc_resp_valid=0)
            assert int(dut.o_busy.value) == 0


@cocotb.test()
async def test_byte_split_edges(dut: Any) -> None:
    """Exercise every split distance with distinguishable sign and fault bytes."""
    cases = Cases(
        dut,
        "split",
        (
            (size, distance, boundary, store, fp, mode, value)
            for size in (2, 4, 8)
            for distance in range(1, size)
            for boundary in (32, 64, 4096)
            for store in (False, True)
            for fp in (False, True)
            for mode in ("clean", "sector", "page")
            if mode != "page" or boundary == 4096
            for value in ((0x7F, 0x80, 0xFF) if mode == "clean" else (1, 2, 3))
        ),
    )
    env = await setup(dut, seed=cases.seed)
    for key in cases.order:
        size, distance, boundary, store, fp, mode, value = key
        edge = 0x100000 + boundary
        a = Access(edge - distance, size, store, fp=fp, translate=True)
        frames = (DDR_BASE + 0x3000, DDR_BASE + 0x1000)
        a.leaves = {0x100 + i: Leaf(ppn=pa >> 12) for i, pa in enumerate(frames)}
        # A mask selects lower, upper or both. Page faults preclude any
        # issue. A failed line write is terminal and its sibling may land.
        failed = tuple(i for i in range(2) if value & (1 << i))
        if mode == "page":
            for part in failed:
                a.leaves[0x100 + part].fault = DFAULT_PAGE
        elif mode == "sector":
            a.error_ids = failed
        high = value if mode == "clean" else 0x80
        data = cases.rng.randbytes(size - 1) + bytes([high])
        env.regs[int(fp), a.rs2] = int.from_bytes(data.ljust(8, b"\xa5"), "little")
        for offset, byte in enumerate(data):
            page, lane = divmod(boundary - distance + offset, 4096)
            env.mem[frames[page] + lane] = byte ^ (255 if store else 0)
        # Force the upper error to arrive first even for two failing reads.
        env.delays = (8, 2) if value & 1 else (4, 8)
        trace = await run_access(env, a)
        assert env.walks and env.walks[0] == 0x100, key
        if mode != "page":
            assert len(trace.issued) == 2, (key, trace)
        cases.accept(key)
        if mode == "page":
            assert not trace.issued and not trace.writes, key
            assert trace.faults[0][1:] == (
                STORE_PAGE if store else LOAD_PAGE,
                a.va if value & 1 else edge,
            ), key
        elif mode == "sector":
            assert [rid for _, rid, _ in trace.replies] == (
                [1, 0] if value & 1 else [0, 1]
            ), key
            if store:
                # The fatal diagnostic identifies the first failed physical
                # sector in response order. There is no architectural tval.
                assert trace.fatal and not trace.writes, key
                dut.i_rst.value = 1
                await FallingEdge(dut.i_clk)
                await FallingEdge(dut.i_clk)
                dut.i_rst.value = 0
            else:
                assert trace.faults[0][1:] == (
                    LOAD_ACCESS,
                    a.va if value & 1 else edge,
                ), key
        elif not store:
            pad = b"\xff" if fp or high >= 128 else b"\0"
            assert trace.writes[0][-1] == int.from_bytes(
                data.ljust(8, pad), "little"
            ), key
        cases.check(key)
    cases.finish(924)
