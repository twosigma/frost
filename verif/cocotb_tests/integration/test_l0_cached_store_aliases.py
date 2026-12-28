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

"""Race L0-updating cached stores against misaligned, aliased and speculative accesses.

A committed plain store to cached DDR passes its byte strobes to the load
queue's L0 when it reaches the router port (tomasulo_wrapper
ENABLE_L0_CACHED_STORE_UPDATE). The L0 must stay exact next to every other
way the same sector can change:

* l0_store_vs_ma_engine_same_sector: the misaligned engine reads and writes
  the sector through the coherent home, and its write cuts the hart's own
  line (a cut hold that clears the L0 dword); a vector store holds the same
  cut. Plain stores to the same dwords come before, between and after them,
  and every cycle checks that no write on the router port gets the L0 store
  permission under a cut hold.
* l0_store_vs_svpbmt_nc_io_pa_alias: a page mapped cached, NC and IO over one
  physical sector. NC and IO accesses go to the DDR alias and must never pass
  L0 strobes, and the newest bytes must be visible through every mapping once
  ordered by a fence or a cache block operation.
* speculative_l0_hit_probe_inval_branch_flush: a wrong-path store and loads
  behind a mispredicted branch, with a DMA line invalidate and the flush
  landing together. The wrong path never retires and the correct path reads
  the DMA data.
* l0_store_drain_during_cut_hold: a DMA write cuts the sector as a plain
  cached store drains. The drain must clear its warm L0 dword and leave
  both writers' bytes visible to the hart and to coherent DMA.

All four build on the Machine and Race benches of the other L0 cached-store
tests (VLEN 256, so the vector store case uses the same configuration as
l0_cached_store_vector).
"""

import itertools
from collections import Counter
from typing import Any

import cocotb

from testrig import atomics, cmo

from cocotb_tests.integration.pbmt import put64
from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, csr, load, store
from cocotb_tests.integration.test_l0_cached_store_race import (
    DMA,
    FENCE_IORW,
    FENCE_RW,
    FLAG,
    OLD,
    SECTOR,
    VALUE,
    Race,
    dword,
    schedule,
    trial,
)
from cocotb_tests.integration.test_l0_cached_store_vector import (
    CSRS_MSTATUS,
    VID,
    VID_V8,
    VSE8_SECTOR,
    VSETVLI,
)
from cocotb_tests.integration.test_rva23_memory import BOOT, DONE, SPIN
from cocotb_tests.mmu.test_ptw_walk_cache import A, D, PBMT_IO, PBMT_NC, R, V, W, pte

VALUE2 = 0xF1E2D3C4B5A69788
GAPS = (0, 1, 2, 4)
# Svpbmt: an NC or IO leaf over DDR reaches the alias of its address, the same
# byte with bit 30 set, which the SoC turns into a coherent transfer of the
# real address. The tables map one 4 KiB page of SECTOR three ways.
ALIAS_BIT = 1 << 30
ALIAS_LO, ALIAS_HI = 0xC000_0000, 0x1_0000_0000
ROOT, MID, LAST = 0x8300_0000, 0x8300_1000, 0x8300_2000
VA_CACHED, VA_NC, VA_IO = 0x10000, 0x11000, 0x12000
SECTOR_OFF = SECTOR & 0xFFF


def sv39_on() -> list[int]:
    """M mode with MPRV and MPP=S: data accesses use Sv39 and menvcfg.PBMTE."""
    code = literal(2, 1 << 62) + [csr(0, 2, 0x30A)]
    code += literal(2, (8 << 60) | (ROOT >> 12)) + [csr(0, 2, 0x180), 0x12000073]
    return code + literal(2, 0x20800) + [csr(0, 2, 0x300)]


def page_tables(memory: dict[int, int]) -> None:
    """Three leaves, cached, NC and IO, for the page that holds SECTOR."""
    put64(memory, ROOT, pte(MID >> 12, V))
    put64(memory, MID, pte(LAST >> 12, V))
    for va, pbmt in ((VA_CACHED, 0), (VA_NC, PBMT_NC), (VA_IO, PBMT_IO)):
        leaf = pte(SECTOR >> 12, V | R | W | A | D, pbmt)
        put64(memory, LAST + 8 * ((va >> 12) & 0x1FF), leaf)


class Gate(Race):
    """Race plus the cut-hold gate and the misaligned engine's overlap counts."""

    def __init__(self, dut: Any, sector: int = SECTOR) -> None:
        """Check the L0 store permission every cycle."""
        super().__init__(dut, sector)
        self.extra = self.gate
        self.cut_cycles: list[int] = []
        self.ma_cycles: list[int] = []
        self.take_cycles: list[int] = []

    def observe(self) -> None:
        """Machine.observe, also accepting the no-CSR take that starts an assist."""
        cpu = self.cpu
        if int(cpu.dbg_trap_taken_raw.value):
            # An assisted misaligned access takes like a replay, with its own
            # cause; nothing else may become an exception.
            cause = int(cpu.dbg_trap_cause_internal.value)
            assert int(cpu.trap_no_csr.value) and cause in (24, 4, 6), (
                hex(int(cpu.dbg_trap_pc_internal.value)),
                cause,
            )
            self.events["assist_take" if cause != 24 else "replay_take"] += 1
            self.take_cycles.append(self.cycle)
        for name in ("dbg_commit", "dbg_commit_2"):
            if int(getattr(cpu, name + "_valid").value):
                pc = int(getattr(cpu, name + "_pc").value)
                rd = (
                    int(getattr(cpu, name + "_dest_reg").value)
                    if int(getattr(cpu, name + "_dest_valid").value)
                    else 0
                )
                value = int(getattr(cpu, name + "_value").value)
                self.retired[pc].append((self.cycle, rd, value))
        if self.watch:
            self.watch()

    def gate(self) -> None:
        """Check that no write on the router port under a cut hold gets L0 permission.

        l0_store_update also follows l0_store_writethrough on idle cycles, and
        the idle port's address (0) is in the write-through PMA, so the check
        needs a beat on the port outside that PMA.
        """
        w = self.wrapper
        if int(w.l0_inv_valid.value) and not int(w.l0_inv_block.value):
            # NC and IO stores name the alias, never a line the L0 can hold.
            if ALIAS_LO <= int(w.l0_inv_addr.value) < ALIAS_HI:
                assert not int(w.l0_store_update.value), "alias store updates L0"
                assert not int(self.l0.i_store_strb.value), "alias store strobes"
                self.events["alias_port_beats"] += 1
        busy = int(self.cpu.ma_busy.value)
        if busy:
            self.events["ma_busy_cycles"] += 1
            self.ma_cycles.append(self.cycle)
        if int(w.i_coherent_cut_hold.value):
            self.events["cut_hold_cycles"] += 1
            self.events["cut_hold_during_ma"] += busy
            self.cut_cycles.append(self.cycle)
            if int(w.l0_inv_valid.value) and not int(w.l0_store_writethrough.value):
                assert not int(w.l0_store_update.value), (
                    "L0 store update under a cut hold",
                    self.cycle,
                    hex(int(w.l0_inv_addr.value)),
                )
                self.events["cut_hold_port_beats"] += 1


def put(image: bytearray, offset: int, size: int, value: int) -> None:
    """Sequential model: write the low size bytes of value at the sector offset."""
    mask = (1 << (8 * size)) - 1
    image[offset : offset + size] = (value & mask).to_bytes(size, "little")


class Bridge(Gate):
    """Stand in for the SoC's DDR alias on the AXI port.

    cpu_top sends an NC or IO access to the alias of its address as one AXI
    transfer. soc_top turns that into a single coherent transfer of the real
    address, which probes the hart's caches. The bench withholds each alias
    response, makes the same transfer through the coherent request port and
    returns the result as the alias response.
    """

    def __init__(self, dut: Any, sector: int = SECTOR) -> None:
        """No alias transfer yet."""
        super().__init__(dut, sector)
        self.alias_ops: list[tuple[str, int, int, int, int]] = []
        self.serving = False

    async def step(self, reset: bool = False) -> None:
        """Advance a cycle; keep alias responses back until the home answers."""
        reads, effects = len(self.transactions), len(self.effects)
        await super().step(reset)
        for _, kind, addr, _, _, _ in self.transactions[reads:]:
            if kind == "read" and ALIAS_LO <= addr < ALIAS_HI:
                _, ident, _, _ = self.reads.pop()
                self.alias_ops.append(("read", addr, ident, 0, 0))
                self.events["alias_read"] += 1
        for _, addr, scalar in self.effects[effects:]:
            if ALIAS_LO <= addr < ALIAS_HI:
                _, ident, _, _ = self.replies.pop()
                self.alias_ops.append(
                    ("write", addr, ident, scalar, self.write_masks[-1])
                )
                self.events["alias_write"] += 1
        if self.alias_ops and not self.serving:
            self.serving = True
            try:
                while self.alias_ops:
                    await self.serve(*self.alias_ops.pop(0))
            finally:
                self.serving = False

    async def serve(
        self, kind: str, addr: int, ident: int, scalar: int, strb: int
    ) -> None:
        """One alias transfer as a coherent request for the real address."""
        real = addr & ~ALIAS_BIT
        sector, lane = real & ~31, real & 31
        if kind == "read":
            data = await self.dma(sector)
            self.reads.append((self.cycle + 1, ident, data << (8 * (sector & 63)), 0))
        else:
            count = bin(strb).count("1")
            assert strb == ((1 << count) - 1) << (addr & 63), (hex(addr), hex(strb))
            await self.dma(
                sector, scalar << (8 * lane), strobe=((1 << count) - 1) << lane
            )
            self.replies.insert(0, (self.cycle + 1, ident, 0, addr))


class Prog:
    """A straight-line program over SECTOR with its sequential byte model."""

    def __init__(self, vector: bool = False, translated: bool = False) -> None:
        """Warm the four L0 dwords; x5 and x7 hold the store data.

        Translated programs reach SECTOR through Sv39: x10 is the cached
        page, x11 the NC page and x12 the IO page, and x14 addresses the block
        for the cbo instructions. Each one leaves translation on until end().
        """
        head = literal(5, VALUE) + literal(7, VALUE2)
        self.translated = translated
        self.disp = SECTOR_OFF if translated else 0
        if translated:
            head += literal(10, VA_CACHED) + literal(11, VA_NC) + literal(12, VA_IO)
            head += literal(14, VA_CACHED + SECTOR_OFF) + sv39_on()
        else:
            head += literal(10, SECTOR)
        if vector:
            head += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
        self.warm = BOOT + 4 * len(head)
        self.body = head + [load(20 + d, 10, self.disp + 8 * d, 3) for d in range(4)]
        self.body.append(FENCE_RW)
        self.model = bytearray(OLD)
        self.expect: list[tuple[int, int, int | tuple[int, ...]]] = []
        self.marks: dict[str, int] = {}

    def pc(self) -> int:
        """Address of the next instruction."""
        return BOOT + 4 * len(self.body)

    def store(self, offset: int, size: int, reg: int = 5, via: int = 10) -> None:
        """Emit a plain store of x5 (VALUE) or x7 (VALUE2) through base register via."""
        self.body.append(store(reg, via, self.disp + offset, size))
        put(self.model, offset, 1 << size, VALUE if reg == 5 else VALUE2)

    def vse(self, mark: str = "vse") -> None:
        """Emit a vector store of 0, 1, ... 31 over the whole sector."""
        self.marks[mark] = self.pc()
        self.body.append(VSE8_SECTOR)
        self.model[:] = VID

    def nops(self, count: int) -> None:
        """Instructions between two accesses."""
        self.body += [addi(0, 0, 0)] * count

    def fence(self) -> None:
        """Order memory and I/O, as an NC or IO alias needs."""
        self.body.append(FENCE_IORW)

    def cbo(self, name: str) -> None:
        """Emit a cache block operation on the cached mapping of SECTOR."""
        assert self.translated
        self.body.append(cmo.cbo(name, 14).word)

    def load(
        self,
        offset: int,
        mark: str,
        via: int = 10,
        allowed: tuple[int, ...] | None = None,
    ) -> None:
        """Emit a dword load, aligned or not; a copy reports the value.

        allowed lists the values an unordered access may return in place of
        the model's, which a load behind a different mapping may.
        """
        self.marks[mark] = self.pc()
        self.body.append(load(6, via, self.disp + offset, 3))
        self.body.append(addi(9, 6, 0))
        want = int.from_bytes(self.model[offset : offset + 8], "little")
        self.expect.append((self.marks[mark] + 4, 9, allowed or want))

    def reads(self, via: int = 10) -> None:
        """Every dword unfenced (near), then after a fence (far)."""
        for key in ("near", "far"):
            self.marks[key] = self.pc()
            self.body += [load(24 + d, via, self.disp + 8 * d, 3) for d in range(4)]
            self.expect += [
                (self.marks[key] + 4 * d, 24 + d, dword(self.model, d))
                for d in range(4)
            ]
            if key == "near":
                self.body.append(FENCE_IORW if self.translated else FENCE_RW)

    def end(self) -> None:
        """Back to physical addressing, so the completion store reaches its device."""
        if self.translated:
            self.body.append(csr(0, 0, 0x300))


async def run(dut: Any, prog: Prog, assists: int = 1) -> Gate:
    """Run the program; check every recorded load, the warm loads and the sector."""
    prog.end()
    s = Bridge(dut) if prog.translated else Gate(dut)
    s.seed(SECTOR - 32, OLD + OLD + OLD)
    if prog.translated:
        page_tables(s.memory)
    await s.start(prog.body)
    await check_results(s, prog, assists)
    return s


async def check_results(s: Gate, prog: Prog, assists: int) -> None:
    """Check the retired loads and the complete sector through coherent DMA."""
    await s.finish(20000)
    s.watch = None
    for pc, rd, want in prog.expect:
        got = s.result(pc, rd)
        if isinstance(want, tuple):
            assert got in want, (hex(pc), rd, hex(got), [hex(w) for w in want])
        else:
            assert got == want, (hex(pc), rd, hex(got), hex(want))
    for d in range(4):
        assert s.result(prog.warm + 4 * d, 20 + d) == dword(OLD, d)
    assert await s.readback(SECTOR, 32) == bytes(prog.model)
    assert s.events["assist_take"] == assists, dict(s.events)


# The plain cached store that updates warm L0 dword 0: (name, offset, size log2).
PLAIN = (("sd", 0, 3), ("sb", 2, 0))
# The misaligned access that crosses dword 0 -> 1: (name, offset).
MISALIGNED = (("ld", 3), ("sd", 6))


@cocotb.test()
async def l0_store_vs_ma_engine_same_sector(dut: Any) -> None:
    """Order L0-updating stores, the misaligned engine and vector stores in a sector.

    Each trial warms the four L0 dwords of SECTOR and runs a short sequence of
    accesses, then reads every dword before and after a fence and the sector
    through coherent DMA. All must equal the sequential byte model. The
    misaligned accesses cross dword 0 -> 1 and run on the misaligned engine,
    which reads and writes the sector through the coherent home after the
    older stores have installed. Every cycle of every trial also checks that
    no write on the router port gets the L0 store permission under a cut hold.
    """
    total: Counter[str] = Counter()

    def tally(name: str, s: Gate) -> None:
        total.update(s.events)
        dut._log.info("%s: %s", name, dict(s.events))

    # A plain store updates L0 dword 0, then a misaligned load or store of the
    # same dwords follows it at gaps of 0, 1, 2 and 4 instructions.
    for first, offset, size in PLAIN:
        for ma, ma_offset in MISALIGNED:
            for gap in GAPS:
                prog = Prog()
                prog.store(offset, size)
                prog.nops(gap)
                if ma == "ld":
                    prog.load(ma_offset, "ma")
                else:
                    prog.store(ma_offset, 3, 7)
                prog.reads()
                s = await run(dut, prog)
                assert s.events["store_update_launch"], (first, ma, gap, s.events)
                if ma == "sd":
                    assert (
                        s.events["line_invalidate"] and s.events["cut_hold_during_ma"]
                    )
                tally(f"{first} then misaligned {ma} gap {gap}", s)

    # The misaligned store first, then aligned loads of dwords 0 and 1 that
    # hit stale L0 data if the engine's coherent cut missed the L0.
    for gap in GAPS:
        prog = Prog()
        prog.store(5, 3, 7)
        prog.nops(gap)
        prog.load(0, "dword0")
        prog.load(8, "dword1")
        prog.reads()
        s = await run(dut, prog)
        assert s.events["line_invalidate"] and s.events["cut_hold_during_ma"], s.events
        tally(f"misaligned sd then aligned loads gap {gap}", s)

    # A vector store takes the cut hold while a misaligned load or store sits
    # behind it. The engine starts only after the older vector store is done.
    for order in ("sd_vse_ld", "sd_ld_vse", "vse_sd"):
        for gap in GAPS:
            prog = Prog(vector=True)
            if order == "sd_vse_ld":
                prog.store(0, 3)
                prog.vse()
                prog.nops(gap)
                prog.load(3, "ma")
            elif order == "sd_ld_vse":
                prog.store(0, 3)
                prog.load(3, "ma")
                prog.nops(gap)
                prog.vse()
            else:
                prog.vse()
                prog.nops(gap)
                prog.store(6, 3, 7)
            prog.reads()
            s = await run(dut, prog)
            assert s.events["cut_hold_cycles"] and s.events["line_invalidate"], s.events
            first_cut, take = s.cut_cycles[0], s.take_cycles[0]
            if order == "sd_ld_vse":
                # The misaligned load comes first, then the vector store cuts.
                assert take < first_cut < s.ma_cycles[0] or s.ma_cycles[-1] < first_cut
            else:
                # The vector store's cut starts before the misaligned access
                # takes its assist, and the engine runs after the cut ends.
                assert first_cut < take < s.ma_cycles[0], (first_cut, take)
            if order == "vse_sd":
                assert s.events["cut_hold_during_ma"], s.events
            tally(f"vector {order} gap {gap}", s)

    dut._log.info("all: %s", dict(total))
    assert total["cut_hold_during_ma"] and total["ma_busy_cycles"]
    assert total["store_update_launch"] and total["store_served_l0_hit"]


@cocotb.test()
async def l0_store_vs_svpbmt_nc_io_pa_alias(dut: Any) -> None:
    """Order L0-updating cached stores against NC and IO stores to the same PA.

    One page of SECTOR is mapped through Sv39 as cached (PBMT 0), NC (PBMT 1)
    and IO (PBMT 2), with menvcfg.PBMTE set. The NC and IO accesses reach the
    DDR alias, which the bench carries to the coherent home as soc_top does.
    Every cycle checks that no NC or IO store passes L0 strobes. Reads behind
    the same mapping as the store, and reads after a fence, return the newest
    bytes exactly. An unfenced read behind a different mapping may return
    either the old or the new dword, as the ISA does not order them. cbo.inval
    only follows cbo.clean, which writes the home's dirty data back: inval may
    discard whatever is still dirty.
    """
    total: Counter[str] = Counter()

    def tally(name: str, s: Gate) -> None:
        total.update(s.events)
        dut._log.info("%s: %s", name, dict(s.events))

    for attr, via in (("NC", 11), ("IO", 12)):
        # A cached store updates L0 dword 0 and part of dword 1. After cbo.clean
        # the alias reads them; an alias store is read back through the alias,
        # then the cached mapping after clean and inval.
        prog = Prog(translated=True)
        prog.store(0, 3)
        prog.store(10, 0)
        prog.fence()
        prog.cbo("cbo.clean")
        prog.fence()
        prog.load(0, "alias0", via=via)
        prog.load(8, "alias1", via=via)
        prog.store(16, 3, 7, via=via)
        prog.load(16, "same_alias", via=via)
        prog.fence()
        prog.cbo("cbo.clean")
        prog.fence()
        prog.cbo("cbo.inval")
        prog.fence()
        prog.reads()
        s = await run(dut, prog, assists=0)
        assert s.events["alias_write"] == 1 and s.events["alias_read"] == 3, s.events
        tally(f"{attr} clean, alias reads, alias store, clean and inval", s)

        # An alias store over warm L0 dwords: shapes that cover a dword, a
        # byte of one and a word of another. Same-mapping reads are unfenced.
        for offset, size in ((0, 3), (11, 0), (20, 2)):
            prog = Prog(translated=True)
            prog.store(offset, size, 7, via=via)
            prog.load(offset & ~7, "same_alias", via=via)
            prog.fence()
            prog.reads()
            s = await run(dut, prog, assists=0)
            assert s.events["alias_write"] == 1 and s.events["alias_port_beats"], (
                s.events
            )
            tally(f"{attr} store +{offset} size {size} over warm L0", s)

        # A cached store updates L0 dword 1, then an alias store of it follows
        # at gaps of 0, 1, 2 and 4 instructions, and the reverse order.
        for gap in GAPS:
            prog = Prog(translated=True)
            prog.store(8, 3)
            prog.nops(gap)
            prog.store(8, 3, 7, via=via)
            prog.fence()
            prog.reads()
            s = await run(dut, prog, assists=0)
            assert s.events["store_update_launch"], s.events
            tally(f"{attr} cached then alias store gap {gap}", s)

            prog = Prog(translated=True)
            prog.store(8, 3, 7, via=via)
            prog.nops(gap)
            prog.store(8, 3)
            prog.fence()
            prog.cbo("cbo.clean")
            prog.fence()
            prog.load(8, "alias", via=via)
            prog.reads()
            s = await run(dut, prog, assists=0)
            tally(f"{attr} alias then cached store gap {gap}", s)

        # Unfenced reads behind a different mapping see the old or new dword.
        prog = Prog(translated=True)
        old0, old1 = dword(prog.model, 0), dword(prog.model, 1)
        prog.store(0, 3)
        prog.load(
            0, "alias_after_cached", via=via, allowed=(old0, dword(prog.model, 0))
        )
        prog.store(8, 3, 7, via=via)
        prog.load(8, "cached_after_alias", allowed=(old1, dword(prog.model, 1)))
        prog.fence()
        prog.reads()
        s = await run(dut, prog, assists=0)
        tally(f"{attr} unfenced cross-mapping reads", s)

    dut._log.info("all: %s", dict(total))
    assert total["alias_write"] and total["alias_read"] and total["alias_port_beats"]


FENCE_WW = 0x0110000F
# A dividend with many significant bits keeps the divider busy for a while.
BIG = 0x7FFF_FFFF_FFFF_FFF1
# A device word nothing writes: it reads 0, and a device load runs only at the
# head of the reorder buffer, after every older instruction has retired.
QUIET = FLAG + 16


def rtype(funct7: int, rs2: int, rs1: int, funct3: int, rd: int) -> int:
    """Encode an OP-class register-register instruction."""
    return funct7 << 25 | rs2 << 20 | rs1 << 15 | funct3 << 12 | rd << 7 | 0x33


class Spec(Race):
    """Race plus the overlap of an L0 lookup hit, a line invalidate and a flush."""

    def __init__(self, dut: Any) -> None:
        """Count same-cycle combinations of the three events."""
        super().__init__(dut)
        self.extra = self.overlap
        self.seen: dict[str, list[int]] = {"flush": [], "inval": [], "look": []}
        self.last = (False, False)
        self.branch_redirect = False
        # The cycle that answers the held device read: the origin of the
        # trial's delay and of the times that measure() returns.
        self.origin = 0
        self.branch = 0

    async def finish(self, limit: int = 4000) -> None:
        """Machine.finish for a program that boots at its own address."""
        assert await self.until_write(DONE, limit) == 0
        assert any(
            kind == "read" and pa == self.boot and size == 6 and cache == 15
            for _, kind, pa, size, cache, _ in self.transactions
        )

    def measure(self) -> tuple[int | None, list[int], int | None]:
        """Return the branch flush, the L0 hits up to it and the line invalidate.

        The observer records only the partial flush for the aimed branch. If
        the predictor guessed it right, the trial has no qualifying flush.
        """
        flush = first_after(self.seen["flush"], self.origin)
        if flush is None:
            return None, [], None
        hits = [c - self.origin for c in self.seen["look"] if c <= flush]
        inval = first_after(self.seen["inval"], self.origin)
        return (
            flush - self.origin,
            [c for c in hits if c >= 0],
            None if inval is None else inval - self.origin,
        )

    def overlap(self) -> None:
        """One cycle: flush, SECTOR line invalidate, and a staged load's L0 hit."""
        lq, l0, ev = self.lq, self.l0, self.events
        # The back-end partial flush follows its redirect by one cycle.
        flush = bool(int(lq.i_flush_en.value)) and self.branch_redirect
        self.branch_redirect = (
            bool(int(self.cpu.early_mispredict_active.value))
            and int(self.cpu.early_mispredict_pc.value) == self.branch
        )
        inval = bool(int(l0.i_invalidate_line_valid.value)) and self.in_sector(
            int(l0.i_invalidate_line_addr.value)
        )
        look = bool(int(lq.sq_check_pending.value) and int(lq.cache_lookup_hit.value))
        look = look and self.in_sector(int(lq.sq_check_addr_q.value))
        for name, on in (("flush", flush), ("inval", inval), ("look", look)):
            if on:
                ev[name] += 1
                self.seen[name].append(self.cycle)
        was_look, was_flush = self.last
        # The L0 suppresses a lookup hit in the cycle a line invalidate names
        # its line (lq_l0_cache lookup_line_invalidated), so a hit and an
        # invalidate never share a cycle: the closest triples are a hit one
        # cycle before the flush and invalidate, and a hit and flush one
        # cycle before the invalidate.
        ev["look_flush"] += look and flush
        ev["flush_inval"] += flush and inval
        assert not (look and inval), ("L0 hit during line invalidate", self.cycle)
        ev["triple_race"] += was_look and flush and inval
        ev["look_flush_then_inval"] += was_look and was_flush and inval
        self.last = (look, flush)


# The branch predictor keeps what it learns across the reset between trials,
# so every run gets its own branch address: a run executes the branch for the
# first time. The predictor may still guess it right, as it starts with random
# state under a random start; the test then runs it again. The program boots
# whole 64-byte lines further on each time, which keeps its alignment to the
# instruction cache.
FRESH = itertools.count()


def spec_program(j: int, k: int, m: int) -> tuple[list[int], dict[str, int]]:
    """Commit a store to L0 dword 0, then a mispredicted branch with a late load.

    The divide depends on a device load that runs after the fence retires, so
    it starts a fixed time later. The branch tests the divide result after j
    multiplies and k adds; the load behind the branch tests it after m adds.
    The wrong path ends in a jump to itself, so that the front end fetches
    nothing past it: the correct path's loads cannot stage ahead of the
    wrong-path loads, and no instruction fetch competes with the DMA write when
    the branch flushes. The correct path spins on the device flag, then reads
    the sector without any read fence (which would clear the whole L0) through
    an address that depends on the flag.
    """
    base = BOOT + 64 * next(FRESH)
    body = literal(10, SECTOR) + literal(11, FLAG) + literal(5, VALUE)
    body += literal(7, VALUE2) + literal(16, BIG) + literal(17, QUIET)
    body += [addi(9, 0, 3), addi(18, 0, 1)]
    pcs = {"boot": base, "warm": base + 4 * len(body)}
    body += [load(21 + d, 10, 8 * (d + 1), 3) for d in range(3)]
    body.append(store(5, 10, 0, 3))
    body.append(FENCE_WW)
    body += [load(8, 17, 0, 3), rtype(0, 16, 8, 0, 8), rtype(1, 9, 8, 4, 6)]
    body.append(addi(19, 6, 0))
    body += [rtype(1, 18, 19, 0, 19)] * j
    body += [addi(19, 19, 0)] * k
    pcs["branch"] = base + 4 * len(body)
    wrong = [store(7, 10, 8, 3), rtype(0, 0, 6, 7, 13)] + [addi(13, 13, 0)] * m
    wrong += [rtype(0, 10, 13, 0, 13), load(30, 13, 0, 3), load(31, 13, 0, 3)]
    wrong.append(SPIN)
    body.append(atomics.branch("bne", 19, 0, 4 + 4 * len(wrong)).word)
    pcs["wrong"] = base + 4 * len(body)
    body += wrong
    body += [load(14, 11, 0, 2), atomics.branch("beq", 14, 0, -4).word]
    body += [rtype(0, 0, 14, 7, 15), rtype(0, 15, 10, 0, 13)]
    for key in ("near", "far"):
        pcs[key] = base + 4 * len(body)
        body += [load(24 + d, 13, 8 * d, 3) for d in range(4)]
        if key == "near":
            body.append(FENCE_RW)
    pcs["wrong_end"] = pcs["wrong"] + 4 * len(wrong)
    return body, pcs


async def settle(s: Spec) -> None:
    """Step until the memory port has been idle for SETTLE cycles."""
    idle = 0
    for _ in range(4000):
        seen = len(s.transactions)
        await s.step()
        busy = s.reads or s.r or s.aw or s.w or s.replies or s.b
        idle = 0 if busy or len(s.transactions) != seen else idle + 1
        if idle == SETTLE:
            return
    raise AssertionError(f"memory never idle, last AXI {s.transactions[-4:]}")


async def spec_trial(dut: Any, j: int, k: int, m: int, delay: int | None) -> Spec:
    """One run; a DMA write to dword 0 starts delay cycles after the device read.

    The device read that starts the divide is held until the memory port is
    idle, so the instruction fetches of the wrong path are done and nothing
    else delays the DMA write's probe when the branch flushes. A delay of None
    leaves the DMA out, which measures when the branch flushes and the loads
    look up the L0 without anything else in the way.
    """
    body, pcs = spec_program(j, k, m)
    s = Spec(dut)
    s.boot = pcs["boot"]
    s.branch = pcs["branch"]
    s.seed(SECTOR - 32, OLD + OLD + OLD)
    s.memory.update({a + n: 0 for a in (FLAG, QUIET) for n in range(4)})
    if delay is None:
        s.memory[FLAG] = 1
    s.hold_read = QUIET
    await s.start(body)
    await s.wait_for(lambda: s.held_read is not None)
    await settle(s)
    s.release()
    s.origin = s.cycle
    final = bytearray(OLD)
    final[:8] = VALUE.to_bytes(8, "little")
    if delay is not None:
        for _ in range(delay):
            await s.step()
        s.seen["start"] = [s.cycle]
        await s.dma(SECTOR, int.from_bytes(DMA, "little"), strobe=0xFF)
        s.memory[FLAG] = 1
        final[:8] = DMA[:8]
    await s.finish(8000)
    s.watch = None
    for pc in range(pcs["wrong"], pcs["wrong_end"], 4):
        assert not s.retired[pc], ("wrong path retired", hex(pc))
    for key in ("near", "far"):
        for d in range(4):
            got = s.result(pcs[key] + 4 * d, 24 + d)
            assert got == dword(final, d), (j, k, m, delay, key, d, hex(got))
    for d in range(3):
        assert s.result(pcs["warm"] + 4 * d, 21 + d) == dword(OLD, d + 1)
    assert await s.readback(SECTOR, 32) == bytes(final)
    return s


def first_after(cycles: list[int], after: int) -> int | None:
    """Return the first recorded cycle at or after a given one."""
    return next((c for c in cycles if c >= after), None)


# Idle cycles of the memory port after which spec_trial answers the device read.
SETTLE = 32
# Cycles from the flush to the line invalidate that each variant aims at.
OFFSETS = (-3, -2, -1, 0, 1, 2, 3)
# The most trials run to find a branch that the predictor guesses wrong.
ATTEMPTS = 32


@cocotb.test()
async def speculative_l0_hit_probe_inval_branch_flush(dut: Any) -> None:
    """Land a speculative L0 hit, a DMA line invalidate and a branch flush together.

    L0 dword 0 holds the data of a committed store. A device load, which runs
    only once the fence behind that store has retired, feeds a slow divide and
    a mispredicted branch. Behind the branch, on the wrong path, are a cached
    store to the same sector and two loads of dword 0 whose address depends on
    the divide. The loads look up dword 0 in the L0 and hit before the flush
    kills them. A coherent DMA write to dword 0 is aimed so that its line
    invalidate lands at offsets around the flush.

    The aim holds no latency of the hardware: each trial measures its flush,
    L0 hits and line invalidate. The device read is answered only once the
    memory port is idle, so the home is free when the branch flushes. Runs
    without DMA line the loads up with the branch: more adds on the loads'
    address chain move their hits later, and more adds ahead of the branch move
    the flush later, until a hit comes in the flush cycle. One of the four
    variants then moves the flush on, past the hits. Each DMA start is
    corrected by the invalidate that the previous trial measured. A branch that
    the predictor guesses right is run again at a new address. The sweep
    reports the reached offsets and requires both adjacent-cycle races in
    aggregate across trials with DMA.

    The wrong-path store and loads must never retire, the store must not
    reach the sector, and every load on the correct path must return the DMA
    bytes, not the data L0 held, before and after a fence.

    A lookup hit and a line invalidate never share a cycle: the L0 suppresses
    the hit of a line whose invalidate arrives in the same cycle (the
    lookup_line_invalidated term of lq_l0_cache, which the module also
    asserts as p_dma_suppresses_same_cycle_lookup). So the literal triple of
    hit, invalidate and flush in one cycle cannot happen, and this test counts
    the closest ones instead: a hit one cycle before a flush that is also the
    invalidate cycle (triple_race), and a hit that shares its cycle with the
    flush, followed one cycle later by the invalidate. Every trial checks
    that the hit and invalidate never share a cycle.
    """
    total: Counter[str] = Counter()
    reached: set[int] = set()
    # Cycles from the start of a DMA write to its line invalidate at the L0,
    # measured by each aimed trial for the next.
    lag = 0

    async def mispredicted(
        k: int, m: int, delay: int | None
    ) -> tuple[int, list[int], int | None]:
        """Run trials at new branch addresses until one is predicted wrong."""
        for _ in range(ATTEMPTS):
            s = await spec_trial(dut, 0, k, m, delay)
            flush, hits, inval = s.measure()
            dut._log.info(
                "k=%d m=%d delay=%s flush=%s hits=%s inval=%s: %s",
                *(k, m, delay, flush, hits, inval, dict(s.events)),
            )
            if flush is not None:
                if delay is not None:
                    total.update(s.events)
                return flush, hits, inval
        raise AssertionError(f"the branch never mispredicted (k={k} m={m})")

    # Each variant aligns the loads with the branch, so that one of their L0
    # hits comes in the flush cycle. The last one then moves the flush `late`
    # cycles on, past their hits.
    for k, late in ((2, 0), (3, 0), (4, 0), (5, 2)):
        # More adds on the loads' address chain move their L0 hits later, and
        # more adds ahead of the branch move its flush later.
        m = 0
        for _ in range(6):
            flush, hits, _ = await mispredicted(k, m, None)
            if not hits:
                k += 2
            elif flush > hits[-1]:
                m += flush - hits[-1]
            else:
                break
        else:
            raise AssertionError(f"no L0 hit in the flush cycle (k={k} m={m})")
        if late:
            k += late
            flush, _, _ = await mispredicted(k, m, None)
        # Aim the invalidate at each offset from the flush, correcting the DMA
        # start by the time this program's previous trial measured.
        for offset in OFFSETS:
            for _ in range(3):
                delay = max(flush + offset - lag, 0)
                flush, _, inval = await mispredicted(k, m, delay)
                assert inval is not None, (k, m, delay)
                lag = inval - delay
                reached.add(inval - flush)
                if inval - flush == offset:
                    break
    dut._log.info("DMA trials: %s; reached offsets: %s", dict(total), sorted(reached))
    assert total["look_flush"] and total["flush_inval"], dict(total)
    assert total["triple_race"] >= 1, dict(total)
    assert total["look_flush_then_inval"] >= 1, dict(total)

    # Race DMA against a store queued behind two older cold-line stores.
    # The L1D store record can overlap a cut after the router beat has passed.
    queued: Counter[str] = Counter()
    for variant in ("partial_hit_queued", "full_alloc_queued"):
        for overlap, delay in schedule(variant):
            events, _ = await trial(dut, variant, overlap, delay)
            queued.update(events)
    dut._log.info("queued store against DMA: %s", dict(queued))
    assert queued["line_invalidate"] and queued["store_update_launch"], dict(queued)


@cocotb.test()
async def l0_store_drain_during_cut_hold(dut: Any) -> None:
    """Drain a plain cached store to a warm dword during a DMA cut of its sector.

    A device read holds up store retirement. Start DMA just after returning
    that read, while the store can enter the write buffer ahead of the probe.
    The second device read follows the store fence and feeds the reload
    address so the hart cannot read the sector early. DMA writes the byte
    just past the store, giving one exact result for both writers.
    """
    total: Counter[str] = Counter()
    for name, offset, size in PLAIN:
        prog = Prog()
        prog.body += literal(17, QUIET)
        prog.expect.append((prog.pc(), 8, 0))
        prog.body.append(load(8, 17, 0, 2))
        store_pc = prog.pc()
        prog.store(offset, size)
        prog.body.append(FENCE_WW)
        prog.expect.append((prog.pc(), 9, 0))
        prog.body += [load(9, 17, 0, 2), rtype(0, 10, 9, 0, 10)]
        width = 1 << size
        mask = ((1 << width) - 1) << offset
        lane = offset + width
        prog.model[lane] = DMA[lane]
        prog.reads()

        s = Gate(dut)
        s.seed(SECTOR - 32, OLD + OLD + OLD)
        s.seed(QUIET, bytes(4))
        w, l0 = s.wrapper, s.l0
        drains: list[int] = []

        def observe() -> None:
            if w.wbuf_drain_write.value:
                drains.append(s.cycle)
                assert (
                    w.i_coherent_cut_hold.value
                    and int(w.i_coh_admit_addr.value) == SECTOR
                )
                assert w.o_sq_mem_write_en.value and w.o_sq_mem_write_is_cached.value
                assert not (
                    w.o_sq_mem_write_is_mmio.value
                    or w.o_coherent_write_sc.value
                    or w.o_coherent_write_zero.value
                )
                assert int(w.o_sq_mem_write_byte_en.value) == mask
                assert l0.i_invalidate_valid.value and not l0.i_invalidate_block.value
                assert int(l0.i_invalidate_addr.value) == SECTOR
                assert not w.l0_store_update.value and not l0.i_store_strb.value, (
                    "cached drain updated L0 under cut hold",
                    name,
                    s.cycle,
                    int(w.l0_store_update.value),
                    hex(int(l0.i_store_strb.value)),
                )
            if drains and s.cycle == drains[0] + 1:
                assert l0.s_clear.value and not l0.s_update.value
                s.events["drain_clear"] += 1
            if drains and l0.i_fill_valid.value and int(l0.i_fill_addr.value) == SECTOR:
                assert int(l0.i_fill_data.value) == dword(prog.model, 0)
                s.events["drain_refill"] += 1
            s.sample()

        s.watch = observe
        s.hold_read = QUIET
        await s.start(prog.body)
        await s.wait_for(lambda: s.held_read is not None)
        # Let fetch settle with the store behind the device read. Its response
        # and the DMA request on the following cycle set the relative order.
        for _ in range(60):
            await s.step()
        s.release()
        await s.step()
        await s.dma(SECTOR, int.from_bytes(DMA, "little"), strobe=1 << lane)
        await check_results(s, prog, assists=0)
        dut._log.info(
            "%s retired=%s drain=%s cut=%s cycles=%d events=%s",
            name,
            s.retired[store_pc],
            drains,
            s.cut_cycles,
            s.cycle,
            dict(s.events),
        )
        assert len(s.retired[store_pc]) == len(drains) == 1
        assert s.events["cut_hold_port_beats"] == s.events["cut_hold_gated_launch"] == 1
        assert s.events["drain_clear"] == s.events["line_invalidate"] == 1
        assert s.events["drain_refill"] and not s.events["store_update_launch"]
        total.update(s.events)
    dut._log.info("drains under cut hold: %s", dict(total))
