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

"""Track the single-hart home's main transactions from admission through Release."""

from dataclasses import dataclass
from typing import Any

from cocotb_tests.cache.test_coherence_home import CTAG_BITS, unpack


@dataclass
class Transaction:
    """Keep a new record for each D, including retries and reused identities."""

    opcode: int
    q: int
    address: int
    tid: int
    d: int
    decision: int | None = None
    g: int | None = None
    c: int | None = None
    u: int | None = None
    data: int | None = None
    error: int | None = None

    def covers(self, sector: int, line_bytes: int) -> bool:
        """Include the sibling only for line-wide requests to a 64-byte home."""
        size = line_bytes if self.opcode in (10, 11, 12, 13) else 32
        return self.address & -size == sector & -size


class HomeOrder:
    """Predict the lowest free main tid from handshakes on both D ports."""

    def __init__(self, home: Any, width: int) -> None:
        """Keep the prefetch partition separate from the twenty main slots."""
        self.home = home
        self.width = width
        self.live: dict[int, Transaction] = {}

    def sample(self, edge: int) -> Transaction | None:
        """Record one edge. A slot retiring now is available only next cycle."""
        h = self.home
        w = self.width
        admitted = None
        normal = int(h.i_d_valid.value) and int(h.o_d_ready.value)
        fast = int(h.i_fast_valid.value) and int(h.o_fast_ready.value)
        if normal or fast:
            assert not (normal and fast)
            bits = int(h.i_fast_d.value) if fast else int(h.i_d.value)
            op, q, addr, *_ = unpack(bits, (4, 9, w, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
            if q >> 7 != 3:
                assert not any(t.q == q for t in self.live.values()), (edge, q)
                tid = next(i for i in range(20) if i not in self.live)
                admitted = Transaction(op, q, addr, tid, edge)
                self.live[tid] = admitted
        if int(h.array_response.value) and int(h.decision_engine.value):
            tid = int(h.decision_tid.value)
            if tid < 20:
                t = self.live[tid]
                assert int(h.decision_opcode.value) == t.opcode
                assert int(h.decision_addr.value) & -32 == t.address, (edge, t)
                if t.decision is None:
                    t.decision = edge
        if int(h.o_g_valid.value) and int(h.i_g_ready.value):
            kind, q, tid, addr, data, error, _ = unpack(
                int(h.o_g.value), (3, 9, 6, w, 256, 1, CTAG_BITS)
            )
            if q >> 7 != 3:
                t = self.live[tid]
                assert (q, addr) == (t.q, t.address) and t.g is None, (edge, t)
                if t.opcode in (7, 8):
                    assert kind == (4 if t.opcode == 8 else 3) and not error, t
                t.g, t.data, t.error = edge, data, error
        if int(h.i_c_valid.value) and int(h.o_c_ready.value):
            q, tid, addr, status, written = unpack(int(h.i_c.value), (9, 6, w, 2, 1))
            if q >> 7 != 3:
                t = self.live[tid]
                assert (q, addr) == (t.q, t.address) and t.c is None, (edge, t)
                assert t.g is not None and edge > t.g
                if t.opcode in (1, 10):
                    assert not status and written and not t.error, t
                t.c = edge
        if int(h.o_u_valid.value) and int(h.i_u_ready.value):
            q, tid, addr = unpack(int(h.o_u.value), (9, 6, w))
            if q >> 7 != 3:
                t = self.live.pop(tid)
                assert (q, addr) == (t.q, t.address) and t.c is not None, (edge, t)
                assert edge > t.c
                t.u = edge
        return admitted
