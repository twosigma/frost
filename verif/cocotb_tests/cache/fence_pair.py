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

"""Score the same two-sector store on the cluster and on a retiring hart."""

from collections import deque
from typing import Any

from cocotb_tests.cache.test_coherence_endpoints import CTAG_BITS, pack
from cocotb_tests.cache.test_coherence_home import unpack

# UPPER and Z select private set 1. Bit 6 XOR bit 9 puts X and Z
# in different home sets, so Z can replace UPPER while X holds its grant.
X = 0x80000000
UPPER = X + 32
Z = X + 0x220
OLD = 0x1122334455667788
NEW = 0xA500000000000000
WORDS = [NEW + j for j in range(8)]
STORES = [(UPPER, OLD), (Z, 0x77)] + [(X + 8 * j, word) for j, word in enumerate(WORDS)]
MASK64 = (1 << 64) - 1
GET_M, DMA_READ, GET_M_ZERO = 1, 7, 10
GRANT_M, GRANT_DATA, GRANT_M_ZERO = 2, 3, 6
FREEZE = 4


def backing(block: int) -> int:
    """Give each sector and each dword a distinct initial value."""
    seed = 0x11 if block == X else 0x21
    return sum(((seed + j) * 0x0101010101010101) << (64 * j) for j in range(8))


def check_word(addr: int, got: int) -> None:
    """Locate the first wrong byte of a stored doubleword."""
    want = WORDS[(addr - X) // 8]
    if got != want:
        byte = next(i for i in range(8) if (got ^ want) >> (8 * i) & 255)
        raise AssertionError(
            f"byte {addr + byte:#x} in {got:#018x}, expected {want:#018x}"
        )


def check_words(addr: int, data: int) -> None:
    """Compare a sector, locating the first incorrect byte."""
    for j in range(4):
        check_word(addr + 8 * j, (data >> (64 * j)) & MASK64)


def val(signal: Any) -> int:
    """Read a packed signal before the rising edge."""
    return int(signal.value)


class PairTrace:
    """Follow each request from its endpoint through home admission to release."""

    def __init__(
        self, dut: Any, cache: Any, home: Any, reader: bool, ident: int
    ) -> None:
        """Start one cold schedule. The CPU and cluster use different DMA IDs."""
        self.log = dut._log
        self.cache = cache
        self.home = home
        self.p = len(home.i_d) - 312 - CTAG_BITS
        self.reader = reader
        self.dma_q = pack((2, 2), (2, 3), (4, ident), (1, 0))
        self.cycle = 0
        self.history: deque[str] = deque(maxlen=64)
        self.events: dict[str, int] = {}
        self.requests: dict[str, tuple[int, int, int]] = {}
        self.local: dict[int, tuple[int, int, int]] = {}
        self.puts: dict[int, tuple[int, ...]] = {}
        self.stores = 0
        self.acks = 0
        self.held_w: int | None = None
        self.previous = ""
        self.missing = ""
        self.setup = deque(
            ["old SD", "old U", "Z SD", "Z read", "last SD", "X D", "X G"]
        )
        if reader:
            self.setup.extend(["agent", "reader D"])
        self.deadline = 8192
        self.log.info("Starting two-sector store reader=%s", reader)

    def event(self, name: str, detail: str = "") -> None:
        """Require a single edge for this event in this request generation."""
        assert name not in self.events, f"duplicate {name} at {self.cycle}"
        self.events[name] = self.cycle
        self.log.info("cycle %d %s %s", self.cycle, name, detail)
        if self.setup and name == self.setup[0]:
            self.setup.popleft()
            self.deadline = self.cycle + 256

    def timeout(self, reason: str) -> None:
        """Include the most recent 64 rising edges in the failure log."""
        self.log.error("Last edges\n%s", "\n".join(self.history))
        raise AssertionError(f"cycle {self.cycle} {reason}, events={self.events}")

    def release_due(self) -> bool:
        """Allow the next edge to return Z, even on a setup timeout."""
        if self.setup and (
            self.cycle >= self.deadline
            or self.cycle - self.events.get("Z read", self.cycle) >= 511
        ):
            self.missing = f"missing overlap waiting for {self.setup[0]}"
            if "Z read" not in self.events:
                self.timeout(self.missing)
        return not self.setup or bool(self.missing)

    def check_drain(self, agent_done: bool) -> bool:
        """Bound the entire drain from the cycle Z is returned."""
        if "Z return" not in self.events:
            if self.cycle - self.events.get("Z read", self.cycle) >= 512:
                self.timeout("Z reply did not transfer")
            return False
        if self.missing:
            self.timeout(self.missing)
        if "drained" in self.events:
            assert self.acks == self.stores and not self.local and not self.puts
            assert not val(self.cache.o_pending_store)
            return True
        if (
            "X U" in self.events
            and (not self.reader or "reader U" in self.events)
            and agent_done
            and not self.puts
            and not val(self.cache.wb_live)
            and not val(self.cache.o_pending_store)
            and not val(self.cache.live)
        ):
            assert self.acks == self.stores == len(STORES)
            assert {"old installed", "Z U", "Z froze Ux", "Z WA"} <= self.events.keys()
            assert {"X waiting", "Ux WA"} <= self.events.keys()
            assert not self.reader or "predecessor" in self.events
            self.event("drained")
        elif self.cycle - self.events["Z return"] >= 2048:
            self.timeout("cache/agent drain stalled")
        return "drained" in self.events

    def _admit(self, bits: int, port: str) -> None:
        """Use the accepted header on either home D port, before late write data."""
        op, q, addr, _ = unpack(bits, (4, 9, self.p, 299 + CTAG_BITS))
        tid = val(self.home.completions.main_free_index)
        if op == DMA_READ:
            assert self.reader and "agent" in self.events and "X G" in self.events
            assert (q, addr) == (self.dma_q, UPPER)
            name = "reader"
        else:
            local = self.local.pop(q)
            assert local == (op, q, addr)
            name = {UPPER: "old", Z: "Z", X: "X"}[addr]
            if addr == X:
                assert op == GET_M_ZERO and q in (2, 4), "expected borrowed GetMZero"
                assert "Z read" in self.events and "Z return" not in self.events
            else:
                assert op == GET_M and q == 0
        self.requests[name] = (q, tid, addr)
        self.event(name + " D", f"{port} op={op} q={q:#x} tid={tid} addr={addr:#x}")

    def _transfer(self, channel: str, key: tuple[int, ...]) -> str:
        """Match grant, completion and release by q, home slot and sector."""
        name = next((n for n, req in self.requests.items() if req == key), "")
        assert name, (channel, key, self.requests)
        prior = {"G": "D", "C": "G", "U": "C"}[channel]
        assert f"{name} {prior}" in self.events
        self.event(f"{name} {channel}", f"q={key[0]:#x} tid={key[1]} addr={key[2]:#x}")
        return name

    def _home_edges(self) -> None:
        h, p = self.home, self.p
        if val(h.i_d_valid) and val(h.o_d_ready):
            self._admit(val(h.i_d), "regular")
        if val(h.i_fast_valid) and val(h.o_fast_ready):
            self._admit(val(h.i_fast_d), "fast")
        if val(h.o_g_valid) and val(h.i_g_ready):
            op, q, tid, addr, data, error, _ = unpack(
                val(h.o_g), (3, 9, 6, p, 256, 1, CTAG_BITS)
            )
            name = self._transfer("G", (q, tid, addr))
            assert not error
            if name == "reader":
                assert op == GRANT_DATA and "X U" in self.events
                check_words(UPPER, data)
            elif name == "X":
                assert op == GRANT_M_ZERO and "Z return" not in self.events
            else:
                assert op == GRANT_M
        if val(h.i_c_valid) and val(h.o_c_ready):
            q, tid, addr, status, written = unpack(val(h.i_c), (9, 6, p, 2, 1))
            name = self._transfer("C", (q, tid, addr))
            assert status == 0 and (name == "reader" or written)
            if name == "X":
                assert self.events["lower"] < self.events["upper"] < self.cycle
        if val(h.o_u_valid) and val(h.i_u_ready):
            self._transfer("U", unpack(val(h.o_u), (9, 6, p)))
        if val(h.o_p_valid) and val(h.i_p_ready):
            op, tid, _, addr, _ = unpack(val(h.o_p), (2, 6, 1, p, 21))
            assert tid == self.requests["reader"][1]
            self.event("P", f"op={op} tid={tid} addr={addr:#x}")
            assert self.reader and "X U" in self.events and addr == UPPER
        if val(h.i_r_valid) and val(h.o_r_ready):
            op, tid, _, _, addr, _, valid, data, flags, _ = unpack(
                val(h.i_r), (2, 6, 1, 1, p, 3, 1, 256, 5, CTAG_BITS)
            )
            assert tid == self.requests["reader"][1]
            self.event("R", f"op={op} tid={tid} addr={addr:#x}")
            assert "P" in self.events and addr == UPPER and valid and not flags & 1
            check_words(addr, data)

    def _writeback(self) -> None:
        h, c = self.home, self.cache
        if (
            val(c.active)
            and val(c.phase_q) == FREEZE
            and val(c.wb_freeze_ready) >> val(c.freeze_slot_q) & 1
        ):
            if val(c.update_addr_q) == Z:
                assert val(c.freeze_addr_q) == UPPER
                self.event("Z froze Ux")
        if self.held_w is not None:
            assert val(h.i_w_valid) and val(h.i_w) == self.held_w, "held W changed"
        self.held_w = val(h.i_w) if val(h.i_w_valid) and not val(h.o_w_ready) else None
        if val(h.i_w_valid) and val(h.o_w_ready):
            put = unpack(val(h.i_w), (1, 1, 1, self.p, 256, 1, CTAG_BITS))
            addr, data = put[3:5]
            assert addr in (UPPER, Z) and addr not in self.puts
            want = ((backing(addr & -64) >> 256) & ~MASK64) | (
                OLD if addr == UPPER else 0x77
            )
            assert data == want, (
                f"replaced line {addr:#x} has {data:#x}, expected {want:#x}"
            )
            self.puts[addr] = put[:4]
            self.event("Ux W" if addr == UPPER else "Z W", f"slot={put[1]}")
        if val(h.o_wa_valid) and val(h.i_wa_ready):
            ack = unpack(val(h.o_wa), (1, 1, 1, self.p, 1, 6, 1))
            put_key = self.puts.pop(ack[3])
            assert not ack[-1] and put_key == ack[:4]
            self.event("Ux WA" if ack[3] == UPPER else "Z WA", f"slot={ack[1]}")

    def _private_edges(self) -> None:
        c = self.cache
        # cpu_top chooses stream eligibility from its memory map. Check
        # directly that no speculative endpoint participates in this trace.
        assert not val(c.ld_prefetch_q)
        self.acks += val(c.o_write_done)
        if val(c.i_write_mask):
            addr, data = STORES[self.stores]
            assert (val(c.i_address), val(c.i_write_data), val(c.i_write_mask)) == (
                addr,
                data,
                255,
            )
            if self.stores == 0:
                self.event("old SD")
            elif self.stores == 1:
                assert "old U" in self.events
                self.event("Z SD")
            else:
                assert "Z read" in self.events and "Z return" not in self.events
                if self.stores == len(STORES) - 1:
                    self.event("last SD")
            self.stores += 1
        accepted = val(c.ep_request_valid) & val(c.ep_request_ready)
        if accepted:
            op, q, addr, _ = unpack(val(c.acquisition), (4, 9, self.p, 299 + CTAG_BITS))
            assert accepted == 1 << (q >> 1) and q not in self.local
            self.local[q] = (op, q, addr)
            self.log.info(
                "cycle %d endpoint %d accepted op=%d addr=%#x",
                self.cycle,
                q >> 1,
                op,
                addr,
            )
        if val(c.grant_accept) and val(c.grant_valid):
            ep = val(c.grant_pick)
            self.log.info("cycle %d selected grant ep=%d", self.cycle, ep)
            if ep:
                assert ep * 2 == self.requests["X"][0] and "Z installed" in self.events
                self.event("X selected")
        if "X G" in self.events and "X waiting" not in self.events:
            mask = 1 << (self.requests["X"][0] >> 1)
            if (
                val(c.ep_grant_valid)
                & val(c.ep_store)
                & ~val(c.store_grant_head_q)
                & mask
                and val(c.pending_addr_q) == Z
            ):
                self.event("X waiting")
        if val(c.store_pop):
            addr = val(c.pending_addr_q)
            assert val(c.update_addr_q) == addr
            if val(c.twin_install):
                assert addr == UPPER and val(c.twin_ep_q) * 2 == self.requests["X"][0]
                assert "lower" in self.events
                check_words(addr, val(c.pending_data_q))
                self.event("upper")
            elif addr == X:
                assert (
                    val(c.grant_install)
                    and val(c.grant_twin)
                    and "X selected" in self.events
                )
                assert val(c.grant_ep_q) * 2 == self.requests["X"][0]
                check_words(addr, val(c.pending_data_q))
                self.event("lower")
            else:
                assert val(c.grant_install) and addr in (UPPER, Z)
                self.event("Z installed" if addr == Z else "old installed")

    def observe(self, cycle: int, hart: str = "") -> None:
        """Sample both ends on the same edge and keep a rolling timeout trace."""
        self.cycle = cycle
        h, c = self.home, self.cache
        pred = 0
        if "reader D" in self.events and "reader U" not in self.events:
            slot = self.requests["reader"][1]
            pred = val(h.completions.predecessors_q[slot]) >> self.requests["X"][1] & 1
            if pred and "predecessor" not in self.events:
                self.event("predecessor", f"reader slot {slot} waits for X")
        state = (
            f"pred={pred} held_put_next={val(h.held_put_next):#x} put_busy={val(h.put_busy)} "
            f"W={val(h.i_w_valid)}/{val(h.o_w_ready)} WA={val(h.o_wa_valid)}/{val(h.i_wa_ready)} "
            f"pending_blocked={val(c.pending_blocked)} twin_owed={val(c.twin_owed)} "
            f"twin_ready={val(c.twin_ready)} store_count={val(c.store_count)} "
            f"o_pending_store={val(c.o_pending_store)} {hart}"
        )
        self.history.append(f"{cycle} {state}")
        if "Z read" in self.events and state != self.previous:
            self.log.info("cycle %d %s", cycle, state)
        self.previous = state
        self._private_edges()
        self._home_edges()
        self._writeback()
