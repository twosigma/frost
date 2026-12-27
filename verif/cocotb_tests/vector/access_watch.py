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

"""Per-boot checks for the vector page, MTIME and uncached grant programs.

Run their existing vec_{page_reuse,mem_source_eew,uncached_grant}_test_v{128,256,512}
keys with test_run_cocotb.py. Each key selects the configured VLEN; the required
read-only visibility rules live in hw/sim/frost_cocotb_visibility.vlt.
"""

import logging
from collections.abc import Callable
from typing import Any

from cocotb.triggers import FallingEdge

LOGGER = logging.getLogger(__name__)

# The expected pages below are virtual page numbers, in walker acceptance order.
BASE = 0x400
ONE = (BASE,)
TWO = (BASE, BASE + 1)
FOUR = (*TWO, BASE + 2, BASE + 3)
# (instruction[31:25], width, opcode, accepted VPNs). Ignore scalar register allocation.
Access = tuple[int, int, int, tuple[int, ...]]
LOAD, STORE = 7, 39
TIMINGS = (
    ("vlse32 stride 8 one page", 5, LOAD, ONE),
    ("vsse32 stride 8 one page", 5, STORE, ONE),
    ("vluxei32 offsets 8i one page", 3, LOAD, ONE),
    ("vsuxei32 offsets 8i one page", 3, STORE, ONE),
    ("vlseg2e32 one page", 17, LOAD, ONE),
    ("vsseg2e32 one page", 17, STORE, ONE),
    ("vlse32 stride 8 two pages", 5, LOAD, TWO),
    ("vlse32 vl 4 page per element", 5, LOAD, FOUR),
)


def pattern_walks(vlen: int) -> list[Access]:
    """Four translations fit. Each individual pattern toggles MPRV."""
    n = vlen // 32
    expected: list[Access] = []

    def pair(form: int, width: int, pages: tuple[int, ...]) -> None:
        expected.extend((form, width, op, pages) for op in (LOAD, STORE))

    pair(5, 6, ONE)
    pair(5, 6, TWO)
    pair(5, 6, tuple(range(BASE, BASE + min(n, 5))))
    pair(5, 6, (BASE + 3, BASE + 2, BASE + 1))
    for width in (0, 5, 6, 7):
        pair(3, width, ONE)
        if width:
            pair(3, width, TWO)
            pair(3, width, (BASE, BASE + 1, BASE + 2))
    # The split at 0xffe retains the old second-page translation for that
    # element. Its first-page fill evicts VPN 0x401 before the last index.
    pair(3, 6, (BASE + 1, BASE + 2, BASE + 3, BASE + 4, BASE, BASE + 1))
    pair(17, 6, (BASE + 1, BASE + 2))
    pair(5, 6, tuple(range(0x800, 0x804)))
    expected.extend(
        (
            (3, 7, LOAD, (BASE + 4, BASE + 5, BASE + 6)),
            (3, 7, LOAD, (BASE + 6,)),
            (5, 6, STORE, (BASE + 3,)),
            (5, 6, STORE, (BASE + 3,)),
        )
    )
    # NC leaves cannot enter the table. The other page remains reusable.
    pair(3, 6, ONE + (BASE + 7,) * (min(n, 8) // 2))
    expected.extend(((3, 7, LOAD, (0x4000000, 0x3FFFFFF)), (3, 7, LOAD, (0x4000000,))))
    return expected


class PageWatch:
    """Group accepted walks by completed instruction and by cycle CSR pairs."""

    def __init__(self, vlen: int) -> None:
        """Build the expected walk order for the configured width."""
        self.expected = pattern_walks(vlen)
        self.patterns: list[Access] = []
        self.pages: list[int] = []
        self.start: int | None = None
        self.ops: list[Access] = []
        self.rows: list[str] = []
        self.windows = 0

    def counter(self, cycle: int) -> None:
        """Check the warm-up and every measured five-operation sequence."""
        if self.start is None:
            self.start = cycle
            return
        elapsed = cycle - self.start
        self.start = None
        mode, row = divmod(self.windows, 1 + len(TIMINGS))
        assert mode < 2 and elapsed >= 5, (self.windows, elapsed)
        name, form, op, pages = TIMINGS[max(row - 1, 0)]
        # TIME5 enables translation once around all five instructions.
        # The first brings in every page and the other four reuse them.
        expected: list[Access] = [(form, 6, op, pages if mode else ())]
        expected.extend((form, 6, op, ()) for _ in range(4))
        assert self.ops == expected, (self.windows, expected, self.ops)
        self.ops.clear()
        self.windows += 1
        if row:
            prefix = "sv39" if mode else "bare"
            self.rows.append(
                f"BENCH {prefix} {name}: {elapsed} cyc/5 ops "
                f"({elapsed // 5}.{2 * (elapsed % 5)} cyc/op)"
            )

    def sample(self, cpu: Any, head: Any, adapter: Any) -> None:
        """Observe the counter itself independently of the printed subtraction."""
        if self.windows == 18:
            return
        csr = cpu.csr_file_inst
        if csr.i_csr_read_enable.value and int(csr.i_csr_address.value) == 0xC00:
            self.counter(int(csr.cycle_counter.value))
        if head.walk_accept.value:
            self.pages.append(int(head.o_walk_vpn.value))
        if head.o_cdb_done.value:
            word = int(head.insn_q.value)
            access = (word >> 25, (word >> 12) & 7, word & 127, tuple(self.pages))
            self.pages.clear()
            if self.start is not None:
                assert bool(head.translate_q.value) == (self.windows >= 9)
                self.ops.append(access)
            elif head.translate_q.value:
                self.patterns.append(access)

    def verify(self, uart: str) -> None:
        """Require all patterns, both warm-ups, and exactly the 16 measured lines."""
        assert self.windows == 18 and len(self.rows) == 16, self.windows
        assert self.patterns == self.expected, (self.patterns, self.expected)
        actual = [line for line in uart.splitlines() if line.startswith("BENCH")]
        assert actual == self.rows, (actual, self.rows)
        LOGGER.info(
            "Checked %d page patterns and 16 cycle intervals", len(self.patterns)
        )


# Accepted uncached transfers use log2(bytes) at both the CPU and fabric ports.
Beat = tuple[bool, int, int]


def adapter_accept(adapter: Any, write: bool) -> Beat:
    """Check the actual read or write queue admission behind a vector pulse."""
    if write:
        assert adapter.i_write_enable.value and adapter.o_write_ready.value
        assert not adapter.i_write_buffered.value
        return True, int(adapter.i_write_addr.value), int(adapter.i_write_size.value)
    assert adapter.i_read_enable.value and adapter.o_read_ready.value
    return False, int(adapter.i_read_addr.value), int(adapter.i_read_size.value)


def fabric_accept(adapter: Any) -> Beat | None:
    """Sample an accepted transfer, excluding cycles of held valid."""
    if adapter.o_req_valid.value and adapter.i_req_ready.value:
        return (
            bool(adapter.o_req_write.value),
            int(adapter.o_req_addr.value),
            int(adapter.o_req_size.value),
        )
    return None


class TimerWatch:
    """Require one vector device read for each MTIME lane, including the fault prefix."""

    MTIME = 0x40000010
    PROBES = ((0x0A550807, 0), (0x06856807, 2))

    def __init__(self) -> None:
        """Start without any completed device reads."""
        self.lanes: list[int] = []
        self.request: Beat | None = None
        self.accepted = False

    def sample(self, cpu: Any, head: Any, adapter: Any) -> None:
        """Match the instruction, CPU handoff, device request and returned bytes."""
        if head.o_unc_req_valid.value:
            assert self.request is None and len(self.lanes) < len(self.PROBES)
            word, size = self.PROBES[len(self.lanes)]
            assert int(head.insn_q.value) == word
            assert not head.o_unc_req_write.value and adapter.i_read_device.value
            self.request = (False, self.MTIME, size)
            assert adapter_accept(adapter, False) == self.request
        if self.request is None:
            return
        transfer = fabric_accept(adapter)
        if transfer:
            assert not self.accepted and transfer == self.request, transfer
            assert int(adapter.o_req_cache.value) == 0, "MTIME requires a device read"
            self.accepted = True
        if head.i_unc_resp_valid.value:
            assert (
                self.accepted
                and adapter.o_read_valid.value
                and adapter.i_read_resp_ready.value
            )
            mask = (1 << (8 << self.request[2])) - 1
            self.lanes.append(int(adapter.o_read_data.value) & mask)
            self.accepted = False
            self.request = None

    def verify(self, uart: str) -> None:
        """Compare both software lanes with the bus responses."""
        assert len(self.lanes) == 2 and self.request is None, self.lanes
        lines = [line for line in uart.splitlines() if line.startswith("MTIME lanes")]
        assert lines == [f"MTIME lanes {self.lanes[0]} {self.lanes[1]}"], (
            lines,
            self.lanes,
        )
        LOGGER.info("Matched MTIME byte and word to device reads")


A, B, FIFO = 0x29000, 0x29200, 0x40000008


def grant_cases(vlen: int) -> dict[str, list[Beat]]:
    """One adapter request per active element and field, in program order."""

    def linear(write: bool, addr: int, n: int = 4, size: int = 2) -> list[Beat]:
        return [(write, addr + (i << size), size) for i in range(n)]

    indices = (12, 4, 8, 0)
    return {
        "load_same": linear(False, A),
        "load_other": linear(False, B),
        "load_fifo": [(False, FIFO, 2)] * 4,
        "store_same": linear(True, A),
        "store_other": linear(True, B),
        "store_fifo": [(True, FIFO, 2)] * 4,
        "indexed_load": [(False, A + i, 2) for i in indices],
        "indexed_store": [(True, B + i, 2) for i in indices],
        "segment_store": linear(True, FIFO, 2) * 4,
        "segment_load": linear(False, FIFO, 2) * 4,
        "ff_load": linear(False, A),
        "whole_load": linear(False, A, vlen // 32),
        "whole_store": linear(True, B, vlen // 8, 0),
        "byte_load": linear(False, A, 8, 0),
        "byte_store": linear(True, B, 8, 0),
        "double_load": linear(False, A, 2, 3),
        "double_store": linear(True, B, 2, 3),
    }


class GrantWatch:
    """Follow the labelled ROB head through drain, grant, transfer and reply."""

    def __init__(self, vlen: int, lookup: Callable[[str], int | None]) -> None:
        """Resolve each overlap against the linked program for this boot."""
        self.cases = grant_cases(vlen)
        names = list(self.cases)
        self.order = names[:3] * 8 + names[3:6] * 8 + names[6:]
        self.labels: dict[int, str] = {}
        for name in names:
            pc = lookup("grant_" + name)
            assert pc is not None and pc not in self.labels, name
            self.labels[pc] = name
        self.writes: list[Beat] = []  # buffered, address, log2(bytes)
        self.completed = 0
        self.transfers = 0
        self.active = ""
        self.last = ""
        self.granted = False
        self.waited = False
        self.started = False
        self.replies = 0
        self.request: Beat | None = None
        self.accepted = False

    def observe(self, name: str, head: Any, adapter: Any) -> None:
        """Check that the head waits for the store queue before taking the port."""
        if not self.active:
            assert (
                self.completed < len(self.order) and self.order[self.completed] == name
            ), (self.completed, name)
            self.active = name
        expected = self.cases[name]
        pending = (True, A + 8, 3)
        if name == "load_other":
            pending = (True, A, 2)
        elif name.startswith("byte_"):
            pending = (True, A, 3)
        # HM_RUN_ARM cannot assert bus hold while a committed store is
        # draining. Identify the waiting request at the safe vector head.
        if (
            not self.started
            and pending in self.writes
            and head.i_head_safe.value
            and not head.i_sq_committed_empty.value
        ):
            self.waited = True
        grant = bool(head.i_unc_port_ready.value)
        if grant:
            assert self.waited and not self.writes, (
                name,
                self.completed,
                self.waited,
                self.writes,
            )
            self.started = True
        if head.o_unc_req_valid.value:
            assert self.granted and head.o_unc_bus_hold.value and not self.writes, name
            assert self.request is None and self.replies < len(expected), name
            beat = (
                bool(head.o_unc_req_write.value),
                int(head.o_unc_req_addr.value),
                int(head.o_unc_req_size.value),
            )
            assert beat == expected[self.replies], (name, self.replies, beat)
            assert adapter_accept(adapter, beat[0]) == beat, (name, beat)
            self.request = beat
        self.granted = grant and bool(head.o_unc_bus_hold.value)
        if self.started:
            transfer = fabric_accept(adapter)
            if transfer:
                assert self.request is not None and not self.accepted, (name, transfer)
                write, addr, size = self.request
                # The adapter widens normal BRAM reads to an aligned doubleword.
                if not write and addr < FIFO:
                    addr, size = addr & ~7, 3
                assert transfer == (write, addr, size), (name, self.request, transfer)
                self.accepted = True
                self.transfers += 1
            if head.i_unc_resp_valid.value:
                assert self.accepted and self.request is not None, name
                self.replies += 1
                self.accepted = False
                self.request = None
        if head.o_cdb_done.value:
            assert self.replies == len(expected) and self.request is None, (
                name,
                self.replies,
            )
            self.completed += 1
            self.replies = 0
            self.active = ""
            self.waited = self.started = self.granted = False

    def sample(self, cpu: Any, head: Any, adapter: Any) -> None:
        """Track the two write slots independently, including same-edge turnover."""
        assert int(adapter.write_count_q.value) == len(self.writes), self.writes
        name = ""
        if cpu.head_valid.value and head.i_head_is_vmem.value:
            name = self.labels.get(int(cpu.rob_trap_pc.value), "")
        if self.active:
            assert self.active == name, (self.active, name)
        if name and (self.active or name != self.last):
            self.observe(name, head, adapter)
        self.last = name
        if adapter.write_pop.value:
            assert self.writes
            self.writes.pop(0)
        if adapter.i_write_enable.value and adapter.o_write_ready.value:
            self.writes.append(
                (
                    bool(adapter.i_write_buffered.value),
                    int(adapter.i_write_addr.value),
                    int(adapter.i_write_size.value),
                )
            )

    def verify(self, uart: str) -> None:
        """Require a fresh overlap and all accepted beats at every dynamic PC."""
        assert not self.active and self.completed == len(self.order), (
            self.active,
            self.completed,
        )
        assert self.transfers == sum(len(self.cases[name]) for name in self.order)
        LOGGER.info(
            "Checked %d buffered overlaps and %d accepted vector transfers",
            self.completed,
            self.transfers,
        )


class AccessWatch:
    """Start after reset with a new record for each boot."""

    def __init__(
        self, dut: Any, app: str, vlen: int, lookup: Callable[[str], int | None]
    ) -> None:
        """Select the observer for this registered program."""
        self.hart = dut.cpu_and_memory_subsystem.cpu.hart
        self.probe: PageWatch | TimerWatch | GrantWatch
        if app == "vec_page_reuse_test":
            self.probe = PageWatch(vlen)
        elif app == "vec_mem_source_eew_test":
            self.probe = TimerWatch()
        else:
            self.probe = GrantWatch(vlen, lookup)

    async def run(self) -> None:
        """Collect the stable values that will handshake at the next rising edge."""
        cpu = self.hart.cpu_inst
        head = cpu.gen_vector_unit.u_vec_unit.u_head_mmu
        adapter = self.hart.uncached_adapter
        while True:
            await FallingEdge(self.hart.i_clk)
            if not self.hart.rst_self.value:
                self.probe.sample(cpu, head, adapter)
