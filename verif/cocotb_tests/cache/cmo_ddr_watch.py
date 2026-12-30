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

"""Check the marked operations in svpbmt_cmo_test and cbo_zero_pages.

sscratch carries 0xCB0C in bits 63:48, sequence in 47:40, expectation in
39:38 (0 invalidate, 1 write, 3 eviction) and the block PA in 35:0. Check
these against the program fixture. Observe the operation on the CPU clock
and each independent AW, W and B transfer on the DDR clock. Require the
last successful B before CMO done and before the fenced window closes.
With CBO_PAGES_CHECK_DDR the separate 0xCB0D marker follows the round's
extra eviction reads. Check every final write in that round's physical pages.
The last of those markers stays in sscratch, so after clear() read no marker
until reset has reached the hart.
"""

from collections import deque
from dataclasses import dataclass
import os
import shlex
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge
from cocotb.utils import get_sim_time

from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack

from cocotb_tests.cache.l2_index import l2_alias

MARKER = 0xCB0C
IMAGE_MARKER = 0xCB0D
DDR_BASE = 0x80000000
MASK64 = (1 << 64) - 1


@dataclass(frozen=True)
class Window:
    """One program operation and the 64 bytes it should leave in DDR."""

    line: int
    kind: int | None  # 0 invalidate, 1 clean, 2 flush, None eviction
    image: bytes
    dirty: int  # bit per 32-byte sector

    @property
    def expectation(self) -> int:
        """Return the program's marker encoding."""
        return 3 if self.kind is None else int(self.kind != 0)

    def required(self, width: int) -> set[int]:
        """Return the home addresses that must reach DDR."""
        return {
            self.line + (offset // width) * width
            for offset in (0, 32)
            if self.dirty & (1 << (offset // 32))
        }


def _image(words: list[int]) -> bytes:
    return b"".join(word.to_bytes(8, "little") for word in words)


def svpbmt_windows() -> list[Window]:
    """Predict both stores per mapping/opcode, the NC/IO/DMA inval cases, and the nine victims."""
    operations = []
    victims = []
    for index in range(9):
        line = 0x81100000 + index * 64
        kind = 2 if index % 3 == 0 else index % 3
        words = [0xBA5E000000000000 + (index << 8) + i for i in range(8)]
        dirty = 0xD1D7000000000011 | (index << 8)
        words[0], words[7] = dirty, MASK64 ^ dirty
        operations.append(Window(line, kind, _image(words), 3))
        words[1] = MASK64 ^ dirty ^ 0x5A5A
        operations.append(Window(line, kind, _image(words), 1))
        words[2] = 0xE71C000000000000 | index
        victims.append(Window(line, None, _image(words), 1))
    nc_words = [0xBA5E000000000900 + i for i in range(8)]
    nc_words[0] = 0x99AABBCCDDEEFF09
    operations.append(Window(0x81100000 + 9 * 64, 2, _image(nc_words), 1))
    io_words = [0xBA5E000000000A00 + i for i in range(8)]
    io_words[0] = 0xCAFEBABEDEADBEEF
    operations.append(Window(0x81100000 + 10 * 64, 2, _image(io_words), 1))
    dma_pat = 0x6B000B00
    dma_words = [((dma_pat + 2 * i + 1) << 32) | (dma_pat + 2 * i) for i in range(8)]
    operations.append(Window(0x81100000 + 11 * 64, 2, _image(dma_words), 3))
    return operations + victims


def page_rounds() -> list[dict[int, bytes]]:
    """Predict every page's PA and post-clear image independently of the hart."""
    flags = {}
    for arg in shlex.split(os.environ.get("EXTRA_CFLAGS", "")):
        if arg.startswith("-DCBO_PAGES_"):
            name, _, value = arg[2:].partition("=")
            flags[name] = value or "1"
    physical = int(flags.get("CBO_PAGES_MMODE", "0"))
    rounds = int(flags.get("CBO_PAGES_ROUNDS", "16"))
    aliases = int(flags.get("CBO_PAGES_ALIAS", "8"))
    size = int(flags.get("CBO_PAGES_OBJ", "256").rstrip("ulUL"), 0)
    capacity = int(os.environ.get("FROST_L2_CACHE_BYTES", 2 << 20))
    views = (0xFFFFFFD800000000, 0xFFFFFFC000000000, 0xFFFFFFE000000000)
    images = []
    for sweep in range(int(flags.get("CBO_PAGES_PASSES", "2"))):
        for n in range(rounds):
            page = (n + 5 * (sweep % 2)) % rounds
            base = 0x82000000 + page * 4096
            image = {}
            for i in range(aliases):
                group = aliases - 1 - i if sweep % 2 else i
                pa = l2_alias(base, base + (group << 20), capacity)
                va = pa if physical else views[(n + i + sweep) % 3] + pa - DDR_BASE
                data = bytearray(4096)
                for offset in range(0, 4096, size):
                    data[offset : offset + 8] = (va + offset + size).to_bytes(
                        8, "little"
                    )
                assert pa not in image
                image[pa] = bytes(data)
            images.append(image)
    return images


def page_windows(images: list[dict[int, bytes]] | None = None) -> list[Window]:
    """Require the first group to evict before the extra reads or flushes."""
    windows = []
    for image in images if images is not None else page_rounds():
        pa = next(iter(image))
        windows.append(Window(pa, None, image[pa][:64], 3))
    return windows


class WritePairs:
    """Join single-beat DDR writes in FIFO order, including W before AW."""

    def __init__(self) -> None:
        """Start with neither channel ahead."""
        self.aw: deque[tuple[int, int, int]] = deque()
        self.w: deque[tuple[int, int, int]] = deque()

    def sample(self, ddr: Any) -> tuple[int, int, int, int, int] | None:
        """Return ID, relative address, data, strobes and first transfer time."""
        if int(ddr.i_rst.value):
            self.aw.clear()
            self.w.clear()
            return None
        if int(ddr.i_axi_awvalid.value) and int(ddr.o_axi_awready.value):
            self.aw.append(
                (int(ddr.i_axi_awid.value), int(ddr.i_axi_awaddr.value), get_sim_time())
            )
        if int(ddr.i_axi_wvalid.value) and int(ddr.o_axi_wready.value):
            self.w.append(
                (int(ddr.i_axi_wdata.value), int(ddr.i_axi_wstrb.value), get_sim_time())
            )
        if not self.aw or not self.w:
            return None
        wid, addr, aw_time = self.aw.popleft()
        data, strobes, w_time = self.w.popleft()
        return wid, addr, data, strobes, min(aw_time, w_time)


class CmoDdrWatch:
    """Match each required line to its operation, full image and successful B."""

    def __init__(self, dut: Any, app_name: str) -> None:
        """Resolve the fixture from the build configuration before observing traffic."""
        self.dut = dut
        args = shlex.split(os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        self.width = 32 if "-GL2_LINE_BYTES=32" in args else 64
        self.images: list[dict[int, bytes]] = []
        if app_name == "svpbmt_cmo_test":
            self.plan = svpbmt_windows()
        else:
            assert app_name == "cbo_zero_pages", f"No CMO fixture for {app_name}"
            images = page_rounds()
            self.plan = page_windows(images)
            if "-DCBO_PAGES_CHECK_DDR" in shlex.split(
                os.environ.get("EXTRA_CFLAGS", "")
            ):
                self.images = images
        self.min_windows = int(os.environ.get("FROST_CMO_DDR_MIN_WINDOWS", "1"))
        self.min_evictions = int(os.environ.get("FROST_CMO_DDR_MIN_EVICTIONS", "0"))
        self.clear()

    def clear(self) -> None:
        """Start a fresh run without any bus or marker history."""
        self.pairs = WritePairs()
        self.pending: dict[int, tuple[int, int | None]] = {}  # ID -> (PA, window)
        self.current: Window | None = None
        self.pages: dict[int, bytes] = {}
        self.final_writes: dict[int, tuple[int, int]] = {}
        self.checked_images = 0
        self.marker = self.count = self.evictions = self.writes = 0
        self.started: dict[int, int] = {}
        self.issued: set[int] = set()
        self.completed: dict[int, int] = {}
        self.home_lines: set[int] = set()
        self.home_request: tuple[int, int] | None = None
        self.home_grant = False
        self.done = False
        # sscratch keeps the last run's marker until reset reaches the hart.
        self.reset_seen = False

    def _check_complete(self, now: int) -> None:
        assert self.current is not None
        required = self.current.required(self.width)
        assert self.started, f"window {self.count}: missing CMO or eviction"
        assert self.completed.keys() == required, (
            f"window {self.count}: required {required}, successful B {self.completed}"
        )
        assert all(t < now for t in self.completed.values()), "late B"
        assert not any(
            ((DDR_BASE + offset) & ~63) == self.current.line
            for _, offset, _ in self.pairs.aw
        ), "unpaired AW for the marked block"

    def mark(self, value: int, now: int) -> None:
        """Close on the program fence and validate the next marker against the plan."""
        if value >> 48 == IMAGE_MARKER:
            self.check_image(value)
            self.marker = value
            return
        if self.current is not None:
            self._check_complete(now)
            assert self.current.kind is None or self.done, "missing CMO done"
            self.evictions += int(self.current.kind is None)
            self.count += 1
            self.current = None
        self.marker = value
        if value >> 48 == MARKER:
            assert self.count < len(self.plan), "unexpected marker"
            op = self.plan[self.count]
            expected = (
                (MARKER << 48)
                | ((self.count & 255) << 40)
                | (op.expectation << 38)
                | op.line
            )
            assert value == expected, f"marker {value:#x}, expected {expected:#x}"
            if self.images:
                assert self.count == self.checked_images, "missing fenced page image"
                self.pages = self.images[self.count]
                self.final_writes.clear()
            self.current = op
            self.started.clear()
            self.issued.clear()
            self.completed.clear()
            self.home_lines.clear()
            self.home_request = None
            self.home_grant = False
            self.done = False

    def check_image(self, value: int) -> None:
        """Require the last full write of each block and a successful B for each."""
        assert self.pages and self.current is None, "unexpected page image"
        assert value == (IMAGE_MARKER << 48) | self.checked_images
        assert self.count == self.checked_images + 1, "missing eviction window"
        for addr, _ in self.pending.values():
            assert (addr & ~4095) not in self.pages, f"missing B at {addr:#x}"
        for _, offset, _ in self.pairs.aw:
            assert ((DDR_BASE + offset) & ~4095) not in self.pages, "unpaired page AW"
        for pa, image in self.pages.items():
            for offset in range(0, 4096, self.width):
                addr = pa + offset
                assert addr in self.final_writes, f"missing page write at {addr:#x}"
                data, strobes = self.final_writes[addr]
                assert strobes == (1 << self.width) - 1, (
                    f"partial page write at {addr:#x}"
                )
                want = int.from_bytes(image[offset : offset + self.width], "little")
                assert data == want, (
                    f"page write {addr:#x}: got {data:#x}, expected {want:#x}"
                )
        self.pages = {}
        self.checked_images += 1

    def request(self, addr: int, kind: int, now: int) -> None:
        """Check a marked hart request, including true invalidate versus flush."""
        op = self.current
        assert op is not None and not self.started
        assert (addr & ~63, kind) == (op.line, op.kind), (
            f"CMO {kind} at {addr:#x}, expected {op.kind} at {op.line:#x}"
        )
        self.started = dict.fromkeys(range(op.line, op.line + 64, self.width), now)

    def evict(self, addr: int, now: int) -> None:
        """Observe a valid L2 victim selected by a non-maintenance fill."""
        op = self.current
        if op is not None and (addr & ~63) == op.line:
            assert op.kind is None, f"eviction during CMO of {addr:#x}"
            self.started[addr] = now

    def complete(self, now: int) -> None:
        """CMO done requires every dirty home line to have received B already."""
        assert self.current is not None and self.current.kind is not None
        assert not self.done, "duplicate CMO done"
        if self.dut is not None:
            assert self.home_grant, "CMO completed without its home grant"
        self._check_complete(now)
        self.done = True

    def pair(self, wid: int, offset: int, data: int, strobes: int, first: int) -> None:
        """Book every write by ID, checking the bytes of the marked block."""
        addr = DDR_BASE + offset
        assert wid not in self.pending, f"live DDR write ID {wid} reused"
        if self.pages and (addr & ~4095) in self.pages:
            # A poisoned block may be evicted before it is cleared. Keep
            # only the last pair. response() checks every B, including these.
            self.final_writes[addr] = data, strobes
        op = self.current
        if op is None or (addr & ~63) != op.line:
            self.pending[wid] = (addr, None)
            return
        self.pending[wid] = (addr, self.count)
        assert addr in op.required(self.width), f"unexpected write to {addr:#x}"
        assert addr in self.started and first > self.started[addr], (
            f"write to {addr:#x} before its CMO or eviction"
        )
        assert addr not in self.issued and not self.done, f"extra write to {addr:#x}"
        if self.dut is not None:
            assert addr in self.home_lines, (
                f"DDR write {addr:#x} without a matching home request"
            )
        assert strobes == (1 << self.width) - 1, (
            f"bad strobes {strobes:#x} at {addr:#x}"
        )
        pos = addr - op.line
        want = int.from_bytes(op.image[pos : pos + self.width], "little")
        assert data == want, f"DDR write {addr:#x}: got {data:#x}, expected {want:#x}"
        self.issued.add(addr)

    def response(self, bid: int, resp: int, ready: bool, now: int) -> None:
        """Check every B offer against a prior pair and credit only the handshake."""
        assert bid in self.pending, f"B without a DDR pair for ID {bid}"
        addr, window = self.pending[bid]
        assert resp == 0, f"failed B for {addr:#x}: {resp}"
        if ready:
            del self.pending[bid]
            if window is not None:
                assert self.current is not None and window == self.count
                assert addr in self.issued, f"unrelated B for {addr:#x}"
                self.completed[addr] = now
                self.writes += 1

    async def run(self) -> None:
        """Sample the DDR channels on the transport clock."""
        ddr = self.dut.cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model
        assert len(ddr.i_axi_wstrb) == self.width
        while True:
            await RisingEdge(self.dut.i_clk)
            if int(ddr.i_rst.value):
                self.pending.clear()
            elif int(ddr.o_axi_bvalid.value):
                self.response(
                    int(ddr.o_axi_bid.value),
                    int(ddr.o_axi_bresp.value),
                    bool(ddr.i_axi_bready.value),
                    get_sim_time(),
                )
            pair = self.pairs.sample(ddr)
            if pair is not None:
                self.pair(*pair)

    def home_write(self, addr: int, mask: int, data: int) -> None:
        """Check the marked writeback as it leaves the coherence home."""
        op = self.current
        if op is None or (addr & ~63) != op.line:
            return
        assert addr in op.required(self.width) and addr not in self.home_lines
        assert not self.home_grant and (self.home_request is None) == (op.kind is None)
        assert addr in self.started, f"home write to {addr:#x} before its operation"
        start = addr - op.line
        want = int.from_bytes(op.image[start : start + self.width], "little")
        assert mask == (1 << self.width) - 1 and data == want, (addr, mask, data, want)
        self.home_lines.add(addr)

    def grant(self, packet: tuple[int, ...], now: int) -> None:
        """Check the home grant and require completed DDR writes by its offer."""
        code, q, tid, address, payload, error, _ = packet
        assert self.current is not None and self.home_request == (q, address)
        assert code == 4 and 0 <= tid < 20 and payload == error == 0, packet
        assert self.home_lines == self.current.required(self.width)
        self._check_complete(now)
        self.home_request = None
        self.home_grant = True

    def sample_home(self, cluster: Any, home: Any, pa_bits: int, now: int) -> None:
        """Bind the marked operation to its accepted home request and grant."""
        op = self.current
        assert op is not None
        if cluster.i_coherent_d_valid.value and cluster.o_coherent_d_ready.value:
            code, q, addr, *_ = unpack(
                int(cluster.i_coherent_d.value),
                (4, 9, pa_bits, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS),
            )
            if code in (11, 12, 13):
                assert op.kind is not None and (addr & ~63) == op.line
                assert self.home_request is None and not self.home_grant
                self.home_request = q, addr
        if (
            home.o_mem_req_valid.value
            and home.i_mem_req_ready.value
            and home.o_mem_req_write.value
        ):
            self.home_write(
                int(home.o_mem_req_addr.value),
                int(home.o_mem_req_mask.value),
                int(home.o_mem_req_data.value),
            )
        if (
            self.home_request
            and cluster.o_coherent_g_valid.value
            and cluster.i_coherent_g_ready.value
        ):
            packet = unpack(
                int(cluster.o_coherent_g.value), (3, 9, 6, pa_bits, 256, 1, CTAG_BITS)
            )
            if packet[1] == self.home_request[0]:
                self.grant(packet, now)

    async def run_cpu(self, clock: Any) -> None:
        """Observe markers, CMO acceptance, completion and replacement on CPU edges."""
        cpu = self.dut.cpu_and_memory_subsystem.cpu
        ss = cpu.hart.cpu_inst.csr_file_inst.sscratch
        cache = cpu.hart.gen_coherent_tier.hart_cache
        cluster = cpu.cluster_memory
        home = cluster.gen_coherent_tier.home
        pa_bits = len(cluster.i_coherent_d) - 312 - CTAG_BITS
        while True:
            await RisingEdge(clock)
            if int(cache.i_rst.value):
                self.reset_seen = True
                continue
            if not self.reset_seen:
                continue
            mark = int(ss.value)
            if mark != self.marker:
                self.mark(mark, get_sim_time())
            if self.current is None:
                continue
            if int(cache.i_cmo_valid.value) and int(cache.o_cmo_ready.value):
                self.request(
                    int(cache.i_cmo_addr.value),
                    int(cache.i_cmo_kind.value),
                    get_sim_time(),
                )
            if (
                int(home.array_response.value)
                and int(home.decision_fill.value)
                and int(home.run.value)
                and not int(home.lookup_cmo_q.value)
                and int(home.array_state.value)
            ):
                self.evict(int(home.array_addr.value), get_sim_time())
            self.sample_home(cluster, home, pa_bits, get_sim_time())
            if int(cache.o_cmo_done.value):
                self.complete(get_sim_time())

    def verify(self) -> None:
        """Require every programmed window and empty AW, W and B queues."""
        assert self.checked_images == len(self.images), "missing fenced page image"
        assert self.current is None, "unclosed CMO window"
        assert not (self.pairs.aw or self.pairs.w or self.pending), (
            f"undrained DDR writes: {self.pairs.aw}, {self.pairs.w}, {self.pending}"
        )
        assert self.count >= self.min_windows, (
            f"{self.count} window(s) < {self.min_windows}"
        )
        assert self.evictions >= self.min_evictions, (
            f"{self.evictions} eviction window(s) < {self.min_evictions}"
        )
        assert self.count == len(self.plan), (
            f"only {self.count}/{len(self.plan)} windows"
        )
        cocotb.log.info(
            f"cmo_ddr_watch: {self.count} windows, {self.evictions} evictions, "
            f"{self.writes} checked write-backs through B, "
            f"{self.checked_images} complete DDR page images"
        )
