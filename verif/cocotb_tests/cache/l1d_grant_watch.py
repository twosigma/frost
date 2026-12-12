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

"""Sample private L1D transactions at the same edges with either home responder."""

from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from cocotb_tests.cache.test_coherence_home import unpack


class GrantPolicyError(Exception):
    """A witnessed priority or insertion discrepancy after a successful drain."""


class Turn(NamedTuple):
    """Grant selection and competition immediately before acceptance."""

    cycle: int
    ep: int
    pending: int
    head: int
    offered: int
    store_turn: int
    hold: int
    read_wait: int
    reserved: int
    free: int


class GrantWatch:
    """Track transfers and put lifetimes independently of the responder."""

    def __init__(self, hart: Any, tick: Callable[[], Awaitable[None]]) -> None:
        """Attach to a private cache, standalone or inside the cluster."""
        self.hart = hart
        self.tick = tick
        self.p = len(hart.i_address)
        self.cycle = 0
        self.history: deque[tuple[int, ...]] = deque(maxlen=64)
        self.turns: list[Turn] = []
        self.grants: list[tuple[int, int]] = []
        self.puts: list[tuple[int, ...]] = []
        self.acks: list[int] = []
        self.frozen: dict[int, int] = {}
        self.held: int | None = None
        self.allocated = 0
        self.demands: dict[int, tuple[int, int]] = {}
        self.to_complete: dict[int, tuple[int, int, int]] = {}
        self.to_release: list[int] = []
        self.generations = [0] * 8
        self.completions: dict[int, int] = {}
        self.releases: list[int] = []
        self.probe: tuple[int, ...] | None = None
        self.replies: list[int] = []

    def get(self, name: str) -> int:
        """Read a signal of the L1D."""
        return int(getattr(self.hart, name).value)

    async def until(self, ready: Callable[[], bool], limit: int = 256) -> None:
        """Bound a wait and retain the last 64 pre-edge samples on timeout."""
        for _ in range(limit):
            if ready():
                return
            await self.tick()
        assert ready(), f"Timeout at {self.cycle}, last cycles {list(self.history)}"

    def sample(self) -> None:
        """Distinguish incoming G, accepted turn, C, U, W and matching WA."""
        g = self.get
        self.cycle += 1
        assert self.cycle <= 32768 and not g("o_fatal")
        self.history.append(
            (
                self.cycle,
                g("phase_q"),
                g("operation_q"),
                g("live"),
                g("ep_accept"),
                g("o_d_valid"),
                g("i_g_valid"),
                g("ep_grant_valid"),
                g("grant_offer"),
                g("wb_live"),
                g("wb_reserved_q"),
                g("wb_free"),
                g("o_c_valid"),
                g("i_u_valid"),
                g("i_p_valid"),
                g("o_r_valid"),
            )
        )
        if g("i_read_valid"):
            slot = g("i_read_id")
            assert not (g("rd_valid_q") >> slot & 1)
            assert not (g("o_read_valid") and g("o_read_id") == slot)
            self.generations[slot] += 1
            self.hart._log.debug(
                "Edge %d read %d generation %d at %#x",
                self.cycle,
                slot,
                self.generations[slot],
                g("i_address"),
            )
        self.allocated |= g("ep_accept")
        sent = g("o_d_valid") & g("i_d_ready")
        while sent:
            ep = sent.bit_length() - 1
            sent ^= 1 << ep
            assert self.allocated & (1 << ep)
            self.allocated ^= 1 << ep
            width = self.p + 312
            bits = (g("o_d") >> (ep * width)) & ((1 << width) - 1)
            d = unpack(bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256))
            assert d[1] == ep << 1 and ep not in self.demands
            self.demands[ep] = d[0], d[2]
        if g("i_g_valid") and g("o_g_ready"):
            grant = unpack(g("i_g"), (3, 9, 6, self.p, 256, 1))
            ep = grant[1] >> 1
            opcode, address = self.demands.pop(ep)
            assert not grant[-1] and grant[3] == address
            assert grant[0] == {0: 0, 1: 2, 2: 0, 10: 6}[opcode]
            self.grants.append((self.cycle, address))
            self.to_complete[ep] = (grant[1], grant[2], address)
        if g("grant_valid") and g("grant_accept"):
            ep = g("grant_pick")
            assert g("pick_onehot") == 1 << ep
            turn = Turn(
                self.cycle,
                ep,
                g("ep_grant_valid"),
                g("store_grant_head_q"),
                g("grant_offer"),
                g("grant_store_turn_q"),
                g("demand_load_grant_hold_q"),
                g("read_waiting_q"),
                g("wb_reserved_q"),
                g("wb_free"),
            )
            self.turns.append(turn)
            if turn.pending.bit_count() > 1:
                self.hart._log.info("%s", turn)
        accepted = g("o_c_valid") & g("i_c_ready")
        while accepted:
            ep = accepted.bit_length() - 1
            accepted ^= 1 << ep
            width = self.p + 18
            bits = (g("o_c") >> (ep * width)) & ((1 << width) - 1)
            c = unpack(bits, (9, 6, self.p, 2, 1))
            assert not c[3] and c[:3] == self.to_complete.pop(ep)
            assert c[2] not in self.completions
            self.completions[c[2]] = self.cycle
            self.to_release.append(bits >> 3)
        if g("i_u_valid") and g("o_u_ready"):
            self.to_release.remove(g("i_u"))
            self.releases.append(g("i_u") & ((1 << self.p) - 1))
        if g("i_p_valid") and g("o_p_ready"):
            assert self.probe is None
            self.probe = unpack(g("i_p"), (2, 6, 1, self.p, 2, 2, 9, 5, 3))
        if g("o_r_valid") and g("i_r_ready"):
            r = unpack(g("o_r"), (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1))
            assert self.probe is not None and not r[-1]
            assert (r[1], r[2], r[4]) == self.probe[1:4]
            self.probe = None
            self.replies.append(self.cycle)
        self._puts()

    def _puts(self) -> None:
        """Check every frozen payload through its matching acknowledgement."""
        g = self.get
        assert g("wb_live") == sum(1 << slot for slot in self.frozen)
        width = self.p + 260
        for slot, bits in self.frozen.items():
            assert (g("wb") >> (width * slot)) & ((1 << width) - 1) == bits
        if self.held is not None:
            assert g("o_w_valid") and g("o_w") == self.held
        if g("o_w_valid"):
            self.held = g("o_w")
            if g("i_w_ready"):
                put = unpack(self.held, (1, 1, 1, self.p, 256, 1))
                assert self.held == self.frozen[put[1]] and not put[-1]
                self.puts.append(put)
                self.held = None
        if g("i_wa_valid") and g("o_wa_ready"):
            ack = unpack(g("i_wa"), (1, 1, 1, self.p, 1, 6, 1))
            assert not ack[4] and not ack[-1]
            assert ack[:4] == self.puts[len(self.acks)][:4]
            self.acks.append(ack[3])
            del self.frozen[ack[1]]
        if g("phase_q") == 4 and g("wb_freeze_ready") >> g("freeze_slot_q") & 1:
            slot = g("freeze_slot_q")
            assert slot not in self.frozen
            self.frozen[slot] = g("freeze")

    async def lr_window(
        self, early: bool, transfer: Callable[[], Awaitable[None]]
    ) -> bool:
        """Compare credit at the LR lookup and at endpoint 0's reservation edge."""
        g = self.get

        def credit() -> tuple[int, ...]:
            return (
                g("load_grant_waiting"),
                g("wb_live"),
                g("wb_free"),
                g("ep0_wb_ok"),
                g("ep_accept") & 1,
            )

        await self.until(
            lambda: (
                g("phase_q") == 2
                and g("operation_q") == 0
                and g("selected_kind_q") == 1
                and bool(self.hart.array.select_valid.value)
            )
        )
        assert not g("array_valid") and g("live") == 2
        assert self.demands == {1: (0, 0x80000120)}
        if early:
            await transfer()
        else:
            await self.tick()
        assert g("phase_q") == 2 and g("array_valid") and not g("array_hit")
        assert g("lookup_addr_q") == 0x800001C0 and g("selected_kind_q") == 1
        lookup = credit()
        live = g("wb_live")
        assert live.bit_count() == 1 and not g("wb_reserved_q")
        assert lookup == (int(early), live, 1, int(not early), 0)
        decision = self.cycle + 1
        if early:
            await self.tick()
        else:
            await transfer()
        assert self.grants[-1] == (decision - int(early), 0x80000120)
        before = credit()
        assert before[:4] == (1, live, 1, 0)
        assert not g("wb_reserved_q")
        await self.tick()
        assert g("wb_live") == live and not self.acks
        after = (g("wb_reserved_q"), g("wb_free"), g("load_grant_waiting"))
        self.hart._log.info(
            "G at %d, LR decision %d, (waiting, live, free, ok, accept0) "
            "at lookup %s, next edge %s -> (reserved, free, waiting) %s",
            self.grants[-1][0],
            decision,
            lookup,
            before,
            after,
        )
        if early:
            assert self.turns[-1].cycle == decision + 1 and self.turns[-1].ep == 1
        if after[0]:
            assert before[4] and after == (1, 0, 1)
            assert g("phase_q") == 0 and not g("grant_valid")
            assert not (live & (1 << g("reserved_wb_q")))
            assert not early
            return True
        assert not before[4] and after[1]
        return False

    def drained(self) -> None:
        """Require a completion and release for each grant and both slots free."""
        g = self.get
        assert not (
            g("wb_live") or g("wb_reserved_q") or g("live") or g("o_pending_store")
        )
        assert g("wb_free") and not self.frozen and self.held is None
        assert self.probe is None
        assert not (
            self.allocated or self.demands or self.to_complete or self.to_release
        )
        assert len(self.turns) == len(self.grants)
        assert self.acks == [p[3] for p in self.puts]
        assert (
            sorted(self.completions)
            == sorted(self.releases)
            == sorted(addr for _, addr in self.grants)
        )
