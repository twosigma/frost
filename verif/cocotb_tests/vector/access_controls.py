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


"""Exercise the page-walk, MTIME and grant observers with corrupted events.

The command below runs from the root of the checkout in the frost image.

    cd verif && python3 -m unittest cocotb_tests.vector.access_controls

Each control replays a small trace with one change. The registered program
tests exercise the same observers on actual handshakes and UART output.
"""

from types import SimpleNamespace
from unittest import TestCase

from .access_watch import GrantWatch, PageWatch, TimerWatch


def pins(**values: int) -> SimpleNamespace:
    """Model only the signals read during this cycle."""
    return SimpleNamespace(
        **{key: SimpleNamespace(value=value) for key, value in values.items()}
    )


class AccessControls(TestCase):
    """Exercise the observer's failure paths independently of data-plane checks."""

    def timer(self, change: str = "") -> None:
        """Replay the two MTIME device reads and their program transcript."""
        probe = TimerWatch()
        for insn, size, value in ((0x0A550807, 0, 0x1234), (0x06856807, 2, 901)):
            addr = 0x40000010
            head = pins(
                insn_q=insn, o_unc_req_valid=1, o_unc_req_write=0, i_unc_resp_valid=0
            )
            adapter = pins(
                i_read_enable=1,
                o_read_ready=1,
                i_read_device=1,
                i_read_addr=addr,
                i_read_size=size,
                o_req_valid=0,
                i_req_ready=1,
                o_req_write=0,
                o_req_size=size,
                o_req_addr=addr,
                o_req_cache=0,
                o_read_valid=1,
                i_read_resp_ready=1,
                o_read_data=value,
            )
            probe.sample(None, head, adapter)
            head.o_unc_req_valid.value = 0
            if size == 2:
                if change == "address":
                    adapter.o_req_addr.value += 4
                if change == "size":
                    adapter.o_req_size.value = 3
                if change == "cache":
                    adapter.o_req_cache.value = 14
                if change == "response":
                    adapter.o_read_data.value ^= 1
            adapter.o_req_valid.value = int(change != "missing" or not size)
            probe.sample(None, head, adapter)
            if change == "duplicate" and size:
                probe.sample(None, head, adapter)
            head.i_unc_resp_valid.value = 1
            adapter.o_req_valid.value = 0
            probe.sample(None, head, adapter)
        probe.verify("MTIME lanes 52 901")

    def test_mtime(self) -> None:
        """The second lane needs its own device event and matching returned data."""
        self.timer()
        for change in ("address", "size", "cache", "missing", "duplicate", "response"):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.timer(change)

    def first_overlap(self, change: str = "") -> GrantWatch:
        """Replay the first buffered store followed by a four-word vector load."""
        addresses = iter(range(100, 200))
        probe = GrantWatch(256, lambda _: next(addresses))
        cpu = pins(head_valid=1, rob_trap_pc=100)
        head = pins(
            i_head_is_vmem=1,
            i_head_safe=int(change != "unsafe"),
            i_sq_committed_empty=0,
            i_unc_port_ready=0,
            o_unc_bus_hold=0,
            o_unc_req_valid=0,
            o_unc_req_write=0,
            o_unc_req_addr=0x29000,
            o_unc_req_size=2,
            i_unc_resp_valid=0,
            o_cdb_done=0,
        )
        adapter = pins(
            write_count_q=0,
            write_pop=0,
            i_write_enable=1,
            o_write_ready=1,
            i_write_addr=0x29008,
            i_write_size=3,
            i_write_buffered=int(change != "unbuffered"),
            i_read_enable=1,
            o_read_ready=1,
            i_read_addr=0x29000,
            i_read_size=2,
            o_req_valid=0,
            i_req_ready=1,
            o_req_write=0,
            o_req_addr=0x29000,
            o_req_size=3,
        )
        probe.sample(cpu, head, adapter)
        adapter.i_write_enable.value = 0
        adapter.write_count_q.value = adapter.write_pop.value = 1
        head.i_unc_port_ready.value = int(change == "early")
        head.i_sq_committed_empty.value = int(change == "no wait")
        probe.sample(cpu, head, adapter)
        head.i_sq_committed_empty.value = 1
        adapter.write_count_q.value = adapter.write_pop.value = 0
        head.o_unc_bus_hold.value = 1
        for lane in range(4):
            head.i_unc_port_ready.value = int(change != "no grant")
            probe.sample(cpu, head, adapter)
            head.i_unc_port_ready.value = 0
            head.o_unc_req_valid.value = 1
            head.o_unc_req_addr.value = adapter.i_read_addr.value = 0x29000 + 4 * lane
            probe.sample(cpu, head, adapter)
            head.o_unc_req_valid.value = 0
            adapter.o_req_addr.value = 0x29000 + 8 * (lane // 2)
            adapter.o_req_valid.value = int(change != "missing" or lane != 3)
            probe.sample(cpu, head, adapter)
            if change == "duplicate" and lane == 1:
                probe.sample(cpu, head, adapter)
            adapter.o_req_valid.value = 0
            head.i_unc_resp_valid.value = 1
            probe.sample(cpu, head, adapter)
            head.i_unc_resp_valid.value = 0
        head.o_cdb_done.value = 1
        probe.sample(cpu, head, adapter)
        return probe

    def test_grant(self) -> None:
        """A preceding store or a grant alone cannot provide overlap coverage."""
        probe = self.first_overlap()
        self.assertEqual((probe.completed, probe.transfers), (1, 4))
        with self.assertRaises(AssertionError):
            probe.verify("")  # No evidence for the remaining dynamic instructions.
        for change in (
            "no wait",
            "unsafe",
            "unbuffered",
            "early",
            "no grant",
            "missing",
            "duplicate",
        ):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.first_overlap(change)

    def test_pages(self) -> None:
        """A repeated translation on a reused page must fail the five-op check."""
        for pages in ((0x400,), (0x400, 0x400), (), (0x401,)):
            probe = PageWatch(256)
            probe.windows = 10  # first measured translated strided load
            probe.counter(200)
            probe.ops = [(5, 6, 7, (0x400,))] * 4 + [(5, 6, 7, pages)]
            if pages == (0x400,):
                probe.counter(413)
                self.assertEqual(
                    probe.rows,
                    [
                        "BENCH sv39 vlse32 stride 8 one page: 213 cyc/5 ops (42.6 cyc/op)"
                    ],
                )
            else:
                with self.subTest(pages=pages), self.assertRaises(AssertionError):
                    probe.counter(413)

    def test_benchmark_transcript(self) -> None:
        """Corrupt one row or one pattern while holding the other evidence fixed."""
        probe = PageWatch(256)
        probe.windows = 18
        probe.patterns = list(probe.expected)
        probe.rows = [f"BENCH row {i}" for i in range(16)]
        uart = "\n".join(probe.rows)
        probe.verify(uart)
        for bad in (
            uart.replace("row 15", "row 16"),
            uart.split("\n", 1)[1],
            uart + "\nBENCH",
        ):
            with self.assertRaises(AssertionError):
                probe.verify(bad)
        probe.patterns[0] = (5, 6, 7, (0x400, 0x400))
        with self.assertRaises(AssertionError):
            probe.verify(uart)
