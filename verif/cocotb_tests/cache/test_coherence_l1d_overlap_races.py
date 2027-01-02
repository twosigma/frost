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

"""Exercise overlapping L1D writes, reads and hit-port miss admission."""

from itertools import product
from typing import Any

import cocotb

from cocotb_tests.cache.coherence_oracle import Demand, unpack
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_l1d import collect_modified, put_ack, store
from cocotb_tests.cache.test_coherence_l1d_stream import AttachedMemory, StreamPrivate

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

# Four different sets, on separate home lines.
A, B, C, D = 0x80000000, 0x80001020, 0x80002040, 0x80003060
MASKED = 0xAA00BB00CC00DD00
YOUNGER = 0xDEADBEEFCAFEBABE
READ, STORE, GRANT = 0, 1, 2
LOOKUP, LOOKUP_WAIT, ACQUIRE, UPDATE, UPDATE_WAIT = 1, 2, 3, 5, 6


async def _reset(b: StreamPrivate) -> None:
    # Keep same-sector claims off. A later write may still merge on arrival.
    await b.set(i_clk=0, i_rst=1, i_next_same=0, i_write_more=0)
    await b.reset()


class Races(AttachedMemory):
    """Check internal completions as well as CPU transfers under backpressure."""

    def __init__(self, dut: Any) -> None:
        """Track each read ID from allocation to its single answer."""
        super().__init__(dut)
        self.unanswered = 0
        self.held_read: tuple[int, ...] | None = None

    async def tick(self, count: int = 1) -> None:
        """Include direct bypasses that never set a read slot's ready bit."""
        g = self.get
        for _ in range(count):
            if g("i_rst"):
                self.unanswered = 0
                self.held_read = None
            else:
                assert not g("o_fatal")
                read = (g("o_read_id"), g("o_read_data"), g("o_read_error"))
                if self.held_read is not None:
                    assert g("o_read_valid") and read == self.held_read
                self.held_read = (
                    read if g("o_read_valid") and not g("i_read_ready") else None
                )
                done = g("rd_complete")
                if g("bypass_valid"):
                    bypass = 1 << g("bypass_id")
                    assert not done & bypass
                    done |= bypass
                assert not done & ~self.unanswered, (done, self.unanswered)
                self.unanswered &= ~done
                if g("i_read_valid"):
                    self.unanswered |= 1 << g("i_read_id")
            await super().tick()

    async def service(self, index: int, address: int, opcode: int) -> None:
        """Check the next D and finish only that transaction."""
        await self.requests_at_least(index + 1)
        _, req = self.requests[index]
        assert (req[0], req[2]) == (opcode, address)
        await self.send_grant(index, opcode={0: 0, 1: 2, 10: 6}[opcode])
        await self.complete(index)

    async def warm(self, address: int, *, dirty: bool = False) -> None:
        """Install a cold sector in Shared or Modified state."""
        index = len(self.requests)
        if dirty:
            await self.store(address, 0x1122334455667788 ^ address)
        else:
            await self.set(i_read_ready=1)
            await self.issue(7, address)
        await self.service(index, address, int(dirty))
        assert not self.expected

    async def finish(self, requests: int) -> None:
        """Drain the expected reads and exclude late stores and extra requests."""
        await self.wait("o_pending_store", 0)
        await self.checked()
        assert not self.unanswered and not self.owners and not self.stores.records
        assert len(self.requests) == requests
        assert not self.get("live") and not self.get("wb_live")
        assert not self.get("o_pending_store")
        assert not self.get("o_c_valid") and not self.get("o_r_valid")

    async def queued_read(self, *, grant: bool = False, hit: bool = True) -> None:
        """Reach the last lookup cycle for A with slot 0 waiting for B."""
        if not grant:
            await self.warm(A, dirty=True)
        # Give the store the next turn, including on a miss at B.
        await self.warm(B if hit else C)
        self.responses.clear()
        index = len(self.requests)
        if grant:
            await self.store(A, MASKED, 0xAA)
            await self.requests_at_least(index + 1)
        # A held R excludes the initial hit-port offer. Even a resident B
        # must then use the controller and can be sampled during Update.
        await self.probe(A + 0x4000)
        if grant:
            await self.send_grant(index)
        else:
            await self.store(A, MASKED, 0xAA)
        await self.issue(0, B)
        assert self.get("path_req_q") and not self.get("path_take")
        await self.set(i_r_ready=1)
        await self.tick()
        await self.set(i_r_ready=0)
        await self.wait("array_valid")
        assert self.get("phase_q") == LOOKUP_WAIT
        assert self.get("operation_q") == (GRANT if grant else STORE)
        assert self.get("lookup_addr_q") == A and self.get("rd_candidate")

    def check_update(self, op: int) -> None:
        """Identify the exact write handshake, excluding a stalled offer."""
        assert self.get("operation_q") == op and self.get("phase_q") == UPDATE
        assert self.get("array_update_phase") and self.get("update_ready")
        assert not self.get("write_commit")

    def check_read_window(self) -> None:
        """Require an eligible different-set read before adding a blocker."""
        assert self.get("phase_q") == UPDATE_WAIT and self.get("overlap_window")
        assert self.get("prepared_read_q") and self.get("prepared_slot_q") == 0
        assert self.get("prepared_read_addr_q") == B and self.get("overlap_read")


def _successor(b: StreamPrivate) -> tuple[int, int, int]:
    return b.get("next_grant_q"), b.get("next_store_q"), b.get("next_read_q")


async def _push(b: Races, address: int) -> None:
    b.write(address, YOUNGER, 0xFF)
    await b.set(i_address=address, i_write_mask=0xFF, i_write_data=YOUNGER)
    assert b.get("store_push")


@cocotb.test()
async def hit_port_miss_and_resident_hit(dut: Any) -> None:
    """Present GetS at +4, hold it through a stall and reuse the slot on a hit."""
    for slot in range(8):
        addr = B if slot & 1 else A
        b = Races(dut)
        await _reset(b)
        await b.set(i_read_ready=1, i_d_ready=0)
        await b.issue(slot, addr)
        g = b.get
        assert g("path_take") and g("idle_read_found")
        await b.tick()
        assert g("phase_q") == LOOKUP and g("direct_shadow")
        assert g("array_req_valid") and not g("o_d_valid")
        await b.tick()
        assert g("phase_q") == LOOKUP_WAIT and g("direct_shadow_q")
        assert not g("path_hit") and not g("o_d_valid")
        assert not g("path_owned")
        assert g("direct_get") and g("ep_accept") == 2
        await b.tick()
        for _ in range(3):
            assert g("o_d_valid") == 2
            await b.tick()
        await b.set(i_d_ready=(1 << b.endpoints) - 1)
        await b.service(0, addr, 0)
        await b.finish(1)
        await b.issue(slot, addr)
        await b.tick(2)
        assert g("path_hit") and g("direct_shadow_q") and not g("direct_get")
        assert g("path_owned") == 1 << slot
        assert not g("rd_candidate")
        await b.finish(1)


@cocotb.test()
async def hit_port_miss_live_and_duplicate(dut: Any) -> None:
    """Outstanding A may take another reader, while B requires another D."""
    for same in (False, True):
        b = Races(dut)
        await _reset(b)
        await b.set(i_read_ready=1)
        await b.issue(1, A)
        await b.requests_at_least(1)
        await b.issue(4, A + 8 if same else B)
        await b.tick(2)
        assert b.get("s3_valid_q") and not b.get("path_hit")
        if not same:
            assert b.get("direct_get") and b.get("ep_accept") == 4
            await b.requests_at_least(2)
            await b.service(1, B, 0)
        else:
            assert not b.get("direct_get") and not b.get("ep_accept")
            await b.tick(16)
            assert len(b.requests) == 1
        await b.service(0, A, 0)
        await b.finish(1 if same else 2)


@cocotb.test()
async def hit_port_miss_late_store(dut: Any) -> None:
    """Half-masked store races each tag stage. An older read sees the old image."""
    for delay, line in product((1, 2), (A, B)):
        b = Races(dut)
        await _reset(b)
        await b.set(i_read_ready=1)
        await b.issue(3, A)
        await b.tick(delay)
        assert b.get("o_store_ready")
        b.write(line, YOUNGER, 0x55)
        await b.set(i_address=line, i_write_mask=0x55, i_write_data=YOUNGER)
        assert not b.get("ep_accept")
        await b.tick()
        await b.set(i_write_mask=0)
        assert not b.get("ep_accept")
        await b.service(0, A, 0)
        await b.service(1, line, 1)
        await b.finish(2)
        await b.issue(3, line)
        await b.finish(2)


@cocotb.test()
async def hit_port_miss_late_probe(dut: Any) -> None:
    """Check that a probe after endpoint selection defers the direct GetS."""
    b = Races(dut)
    await _reset(b)
    await b.warm(B, dirty=True)
    await b.set(
        i_read_ready=1, i_cut_admit_ready=1, i_cut_admit_clean=1, i_cut_inval_done=1
    )
    await b.issue(3, A)
    await b.tick(2)
    assert b.get("phase_q") == LOOKUP_WAIT and b.get("direct_shadow_q")
    assert b.get("direct_get") and b.get("ep_accept")

    await b.set(
        i_p_valid=1,
        i_p=pack(
            (2, 1),
            (6, 17),
            (1, 0),
            (b.p, B),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 3),
        ),
    )
    assert not b.get("direct_get") and not b.get("ep_accept"), (
        "Direct GetS beside a late probe"
    )
    await b.wait("o_p_ready")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[4] == B and reply[7] and not reply[13]
    assert reply[8] == b.image(B, 32)
    b.write(B, reply[8], 0xFFFFFFFF, home=True)
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)

    await b.service(1, A, READ)
    await b.issue(6, B)
    await b.service(2, B, READ)
    await b.finish(3)


@cocotb.test()
async def hit_port_miss_reset(dut: Any) -> None:
    """Check that reset discards every hit-port and acquisition stage."""
    for delay in range(4):
        b = Races(dut)
        await _reset(b)
        await b.issue(6, A)
        await b.tick(delay)
        await _reset(b)
        await b.set(i_read_ready=1)
        await b.issue(6, B)
        await b.service(0, B, 0)
        await b.finish(1)


@cocotb.test()
async def overlap_read_meets_store_push_and_younger_read(dut: Any) -> None:
    """Check read cancellation and prevent a younger read from merging or attaching."""
    for hit, edge in product((True, False), ("update", "window", "commit")):
        b = Races(dut)
        g = b.get
        await _reset(b)
        await b.queued_read(hit=hit)
        assert g("o_store_ready")
        await b.tick()
        b.check_update(STORE)
        # At commit R1 already owns the lookup, so overwrite its exact word.
        # A push at Update or UpdateWait must defer R1 behind the store.
        # Write the adjacent word then so only R2 should see the new bytes.
        address = B if edge == "commit" else B + 8
        before = b.image(B, 8)
        if edge == "update":
            await _push(b, address)
        await b.tick()
        await b.set(i_write_mask=0)
        if edge == "update":
            assert g("overlap_window") and not g("prepared_read_q")
            assert not g("overlap_read")
        else:
            b.check_read_window()
        if edge == "window":
            # Check every byte enable independently before the write edge.
            # Even a disjoint incoming store must cancel the sampled read.
            for lane in range(8):
                await b.set(i_address=A, i_write_mask=1 << lane)
                assert not g("overlap_read"), f"write lane {lane} did not cancel R1"
            await b.set(i_write_mask=0)
            b.check_read_window()
            await _push(b, address)
            assert not g("overlap_read"), "UpdateWait store push failed to cancel R1"
        launched = g("overlap_read")
        assert g("o_store_ready")
        await b.tick()
        await b.set(i_write_mask=0)
        assert g("write_commit") and g("store_pop")
        assert _successor(b) == (0, 0, launched)
        if launched:
            assert g("selected_read_q") == 0 and g("lookup_addr_q") == B
        if edge == "commit":
            assert launched
            await _push(b, address)
            await b.tick()
            await b.set(i_write_mask=0)
        assert g("rd_store_blocked") & 1
        await b.issue(1, address)
        assert g("rd_store_blocked") & 2
        index = 2
        if launched:
            await b.wait("array_valid")
            assert g("operation_q") == READ and g("array_hit") == hit
            assert g("merge_blocked_q") and not g("merge_hit_slots")
            if hit:
                assert g("read_hit") and g("merge_slot") & 2
            else:
                await b.tick()
                assert g("phase_q") == ACQUIRE and g("merge_blocked_q")
                assert g("merge_slot") & 2 and not g("merge_attach_slots")
                await b.requests_at_least(index + 1)
                await b.wait("store_same_line_q")
                assert not g("rd_wait_q") & 2
                await b.service(index, B, 0)
                index += 1
            await b.requests_at_least(index + 1)
            assert b.responses == [(0, before, 0)]
        else:
            assert g("rd_store_blocked") & 3 == 3 and b.unanswered == 3
        await b.service(index, B, 1)
        await b.finish(index + 1)
        assert sorted(b.responses) == [(0, before, 0), (1, YOUNGER, 0)]
        assert b.installed == 3
        dut._log.info("B hit=%d push=%s next_read=%d", hit, edge, launched)


@cocotb.test()
async def overlap_probe_preemption_exact_edges(dut: Any) -> None:
    """Hold ProbeRead (downgrade) or ProbeInvalidate from each write edge to P acceptance."""
    for grant, target, opcode, edge in product((False, True), (A, D), (0, 1), range(3)):
        b = Races(dut)
        g = b.get
        await _reset(b)
        await b.warm(D, dirty=True)
        await b.queued_read(grant=grant)
        await b.tick()
        b.check_update(GRANT if grant else STORE)
        assert g("rd_pick") == 0 and g("rd_candidate")
        pops = b.installed
        probe = pack(
            (2, opcode),
            (6, 17),
            (1, 0),
            (b.p, target),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 3),
        )
        await b.set(i_cut_admit_ready=1, i_cut_admit_clean=1, i_cut_inval_done=1)
        for stage in range(3):
            if stage == 1:
                assert g("phase_q") == UPDATE_WAIT and not g("write_commit")
                assert g("prepared_read_q") and g("prepared_read_addr_q") == B
                if edge != 0:
                    b.check_read_window()
            if stage == edge:
                await b.set(i_p_valid=1, i_p=probe)
            assert not g("o_p_ready")
            if stage == 1:
                assert g("overlap_window") == g("overlap_read") == (edge == 2)
            if stage == 2:
                # A probe first presented at commit cannot retract a lookup.
                assert _successor(b) == (0, 0, int(edge == 2))
                assert g("write_commit") and g("store_pop")
                assert g("grant_install") == grant and not g("o_c_valid")
            await b.tick()
        assert b.installed == pops + 1
        await b.wait("o_p_ready")
        assert g("probe_capture")
        await b.tick()
        await b.set(i_p_valid=0)
        await b.wait("o_r_valid")
        reply = unpack(
            g("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
        )
        assert reply[:6] == (1, 17, 0, 0, target, 0 if opcode else 2)
        assert reply[7:10] == (1, b.image(target, 32), 0) and not reply[13]
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0)
        if grant:
            await b.complete(2)
        if target != A:
            assert await collect_modified(b, A) == b.image(A, 32)
        await b.finish(3)
        assert b.installed == pops + 1 and b.responses == [(0, b.word(B), 0)]


class FailedLoad(Demand):
    """Expect an explicit GrantFail on a GetS instead of the usual errored GrantS."""

    def check_grant(self, grant: tuple[int, ...], line: int) -> None:
        """Check the injected error and retain the endpoint's normal identity checks."""
        # StreamPrivate checks the reserved transaction ID on this edge.
        assert self.opcode == 0 and self.tid is None and self.error
        assert grant[2] in range(20)
        assert grant[:6] == (5, self.q, grant[2], self.address, self.error_payload, 1)


async def _failed_grant(b: StreamPrivate, index: int) -> None:
    ep, req = b.requests[index]
    owner = FailedLoad(**vars(b.owners[ep]))
    owner.error = True
    owner.error_payload = YOUNGER
    b.owners[ep] = b.history[index] = owner
    await b.set(
        i_g_valid=1,
        i_g=pack(
            (3, 5),
            (9, req[1]),
            (6, b.tid(ep)),
            (b.p, req[2]),
            (256, owner.error_payload),
            (1, 1),
            (CTAG_BITS, 0),
        ),
    )
    assert b.get("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)


async def _last_credit(b: Races, *, second: bool) -> int:
    """Fill a set with dirty data and consume the last credit on a load victim."""
    for way in range(5):
        await b.warm(A + way * 4096, dirty=True)
    assert b.get("wb_live").bit_count() == 1 and b.get("wb_free")
    index = len(b.requests)
    await b.set(i_read_ready=0)
    await b.issue(0, A + 5 * 4096)
    if second:
        await b.issue(1, B)
    await b.requests_at_least(index + 1 + second)
    await b.send_grant(index)
    if second:
        await b.send_grant(index + 1)
    await b.wait("phase_q", UPDATE)
    b.check_update(GRANT)
    assert b.get("grant_ep_q") == 1
    await b.tick()
    assert b.get("overlap_window") and b.get("wb_live") == 3 and not b.get("wb_free")
    assert b.get("o_read_valid") and not b.get("i_read_ready")
    return index


async def _return_credit(b: Races) -> None:
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    assert put[4] == b.image(put[3], 32)
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(i_w_ready=0, i_wa_valid=1, i_wa=put_ack(b, put, False))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)


@cocotb.test()
async def overlap_grant_ep0_fail_and_head_store_block(dut: Any) -> None:
    """Exclude buffered and arriving grants from the retiring load's lookup slot."""
    for kind, arrival in product(
        ("lr", "fail", "head"), ("buffered", "update", "window")
    ):
        b = StreamPrivate(dut)
        g = b.get
        await _reset(b)
        await b.issue(0, A)
        await b.requests_at_least(1)
        assert b.requests[0][0] == 1
        if kind == "head":
            # Borrow endpoint 2, then promote its store by retiring endpoint 0.
            await store(b, B, 0x1234)
            await b.requests_at_least(2)
            await store(b, C, YOUNGER)
            await b.requests_at_least(3)
            assert [ep for ep, _ in b.requests] == [1, 0, 2]
            await b.grant(1)
            await b.release(1)
            assert g("store_grant_head_q") == 4 and b.installed == 1
        else:
            await b.issue(1, B, kind=int(kind == "lr"))
            await b.requests_at_least(2)
        index = len(b.requests) - 1
        ep = b.requests[index][0]
        assert ep == (0 if kind == "lr" else 2)
        # Leave a selectable load at Update. An incoming G can change
        # that selection, as can the head's turn opening one cycle later.
        compete = arrival == "update" or (kind == "head" and arrival == "buffered")
        extra = 0
        if compete:
            await b.issue(2, D)
            await b.requests_at_least(index + 2)
            extra = b.requests[index + 1][0]
            assert extra and extra != ep
        await b.send_grant(0)
        if compete:
            await b.send_grant(index + 1)
            if arrival == "buffered":
                await b.wait("array_valid")
        for stage in ("buffered", "update", "window"):
            if stage == "update":
                await b.wait("phase_q", UPDATE)
                assert g("operation_q") == GRANT and g("grant_ep_q") == 1
                assert g("update_ready")
                if compete:
                    assert g("grant_valid") and g("grant_pick") == extra
                    assert not g("grant_failure") and not g("grant_is_store")
                    assert g("store_grant_head_waiting") == (arrival == "buffered")
                elif arrival == "buffered":
                    assert g("grant_valid") and g("grant_pick") == ep
                    assert g("grant_failure") == (kind == "fail")
            if stage == "window":
                assert g("overlap_window") and not g("prepared_grant_q")
                assert not g("overlap_grant")
            if stage == arrival:
                cycle = b.cycles
                if kind == "fail":
                    await _failed_grant(b, index)
                else:
                    await b.send_grant(index)
                assert b.cycles == cycle + 1
                assert g("ep_grant_valid") & (1 << ep)
                assert g("store_grant_head_waiting") == (kind == "head")
            elif stage != "buffered":
                await b.tick()
        assert g("grant_install") and g("ep_install") == 2
        assert _successor(b) == (0, 0, 0) and not g("o_c_valid")
        await b.tick()
        assert g("grant_accept") and g("grant_pick") == ep
        assert g("read_failure") == (kind == "fail")
        await b.wait("o_c_valid", sum(1 << slot for slot in b.owners))
        assert b.completion(index)[3:] == (2 if kind == "fail" else 0, kind == "head")
        await b.release(index)
        await b.release(0)
        if compete:
            await b.release(index + 1)
        await b.set(i_read_ready=1)
        await b.tick(24)
        expected = [(0, b.word(A), 0)]
        if kind == "head":
            assert b.installed == 2 and not g("o_pending_store")
            assert await collect_modified(b, C) & ((1 << 64) - 1) == YOUNGER
        else:
            expected.append((1, 0, 1) if kind == "fail" else (1, b.word(B), 0))
        if compete:
            expected.append((2, b.word(D), 0))
        assert sorted(b.responses) == expected
        assert len(b.requests) == index + 1 + compete and not b.owners
        assert not g("o_fatal") and not g("live") and not g("o_c_valid")

    cache = Races(dut)
    await _reset(cache)
    first = await _last_credit(cache, second=True)
    assert cache.get("ep_grant_valid") == 4 and not cache.get("overlap_grant")
    await cache.tick()
    assert cache.get("grant_install") and _successor(cache) == (0, 0, 0)
    await cache.wait("o_c_valid", 2)
    for _ in range(4):
        assert cache.get("ep_grant_valid") == 4 and not cache.get("grant_valid")
        assert not cache.get("wb_free") and cache.get("o_c_valid") == 2
        await cache.tick()
    await _return_credit(cache)
    assert cache.get("grant_accept") and cache.get("grant_pick") == 2
    await cache.complete(first + 1)
    await cache.complete(first)
    await _return_credit(cache)
    await cache.finish(first + 2)


@cocotb.test()
async def overlap_read_hitpath_and_twin_collisions(dut: Any) -> None:
    """Exercise both hit-port stages and the deferred upper sector of cbo.zero."""
    for stage in ("s2", "request", "independent"):
        b = Races(dut)
        g = b.get
        await _reset(b)
        if stage == "independent":
            await b.queued_read()
            await b.tick()
        else:
            await b.warm(A, dirty=True)
            await b.warm(B)
            b.responses.clear()
            await b.store(A, MASKED, 0xAA)
            await b.wait("phase_q", LOOKUP)
            await b.wait("array_valid")
            if stage == "s2":
                await b.issue(0, B)
                assert g("path_req_q") and g("path_take")
                assert g("rd_candidate") and g("rd_pick") == g("path_id_q") == 0
            else:
                await b.tick()
                assert not g("rd_candidate")
        b.check_update(STORE)
        if stage == "s2":
            await b.tick()
            assert g("prepared_read_q") and g("s2_valid_q")
            assert g("s2_slot_q") == g("prepared_slot_q") == 0
        else:
            # A fresh stage-1 request uses a free ID. The Update sample
            # can only name an older live read, or be invalid.
            independent = stage == "independent"
            await b.issue(int(independent), B + 8)
            assert g("path_req_q") and g("path_take")
            assert g("path_id_q") == independent and g("prepared_slot_q") == 0
            assert g("prepared_read_q") == independent
        assert g("overlap_window") and g("overlap_read") == (stage == "independent")
        await b.tick()
        assert g("store_pop") and g("next_read_q") == (stage == "independent")
        await b.finish(2)
        assert len(b.responses) == 1 + (stage == "independent")

    # A grant claims the bank for one cycle, retaining the same stage-1
    # request across the selector sample. Follow that ID through the write.
    b = Races(dut)
    g = b.get
    await _reset(b)
    await b.warm(B)
    b.responses.clear()
    await b.issue(1, A)
    await b.requests_at_least(2)
    await b.send_grant(1)
    assert g("grant_accept")
    await b.issue(0, B)
    assert g("path_offer") and not g("path_ready")
    await b.tick()
    assert g("path_req_q") and g("prepared_read_q") and g("path_take")
    assert g("path_id_q") == g("prepared_slot_q") == 0 and not g("overlap_read")
    await b.tick()
    b.check_update(GRANT)
    assert g("s2_valid_q") and g("s2_slot_q") == 0
    await b.tick()
    assert g("overlap_window") and g("prepared_read_q") and g("prepared_slot_q") == 0
    assert g("path_owned") & 1 and not g("overlap_read")
    await b.tick()
    assert g("grant_install") and not g("next_read_q")
    await b.complete(1)
    await b.finish(2)
    assert sorted(b.responses) == [(0, b.word(B), 0), (1, b.word(A), 0)]

    b = Races(dut)
    g = b.get
    await _reset(b)
    await b.queued_read()
    assert g("o_store_ready")
    b.write(C, 0, (1 << 64) - 1)
    await b.set(i_address=C, i_write_mask=0xFF, i_write_zero=1, i_write_data=0)
    await b.tick()
    await b.set(i_write_mask=0, i_write_zero=0)
    b.check_update(STORE)
    assert g("store_twin_pending") and g("store_twin_alloc")
    assert g("store_twin_addr") == C + 32 and not g("store_push")
    assert g("rd_candidate") and g("rd_pick") == 0
    await b.tick()
    assert g("overlap_window") and not g("prepared_read_q") and not g("overlap_read")
    await b.tick()
    assert g("store_pop") and not g("next_read_q")
    await b.service(2, C, 10)
    assert b.installed == 4 and b.acknowledged == 3
    for sector in (C, C + 32):
        assert await collect_modified(b, sector) == 0
    await b.finish(3)
    assert b.responses == [(0, b.word(B), 0)]


async def _reset_successor(dut: Any, *, read: bool) -> None:
    b = Races(dut)
    g = b.get
    await _reset(b)
    if read:
        await b.queued_read()
        await b.tick()
        b.check_update(STORE)
    else:
        await b.issue(0, A)
        await b.requests_at_least(1)
        await b.send_grant(0)
        await b.store(B, YOUNGER)
        await b.wait("phase_q", UPDATE)
        b.check_update(GRANT)
    await b.tick()
    assert g("overlap_window") and (g("overlap_store"), g("overlap_read")) == (
        not read,
        read,
    )
    await b.tick()
    assert g("write_commit") and _successor(b) == (0, int(not read), int(read))
    assert g("o_pending_store") and g("update_addr_q") == A
    # Sample the very first reset edge before the harness initializes tags.
    await b.set(i_rst=1)
    assert _successor(b) == (0, int(not read), int(read))
    await b.tick()
    assert _successor(b) == (0, 0, 0) and not g("write_commit")
    assert not g("o_pending_store") and not g("o_c_valid") and not g("o_read_valid")
    await _reset(b)
    assert not g("live") and not g("o_pending_store") and not g("o_c_valid")
    seed = 0xF1E2D3C4B5A69788
    for home in (False, True):
        b.write(A, seed, 0xFF, home=home)
    # Start one generation with a cold GetS and the other with a cold GetM.
    if read:
        await b.warm(A)
        assert b.responses == [(7, seed, 0)]
    await b.store(A, MASKED, 0xAA)
    await b.service(int(read), A, 1)
    await b.issue(0, A)
    await b.finish(1 + read)
    assert b.installed == 1 and b.responses[-1] == (0, b.image(A, 8), 0)


@cocotb.test()
async def overlap_backpressure_and_mid_overlap_reset(dut: Any) -> None:
    """Separate output stalls from SC and maintenance exclusion, then reset both handoffs."""
    for blocker in ("none", "sc", "maint"):
        b = Races(dut)
        g = b.get
        await _reset(b)
        await b.warm(C, dirty=True)
        first = await _last_credit(b, second=False)
        await b.wait("o_c_valid", 2)
        await b.store(C, MASKED, 0xAA)
        await b.wait("phase_q", LOOKUP)
        await b.issue(1, B)
        await b.wait("phase_q", UPDATE)
        b.check_update(STORE)
        await b.tick()
        assert g("wb_live") == 3 and not g("wb_free")
        assert g("o_c_valid") == 2 and not g("i_c_ready")
        assert g("o_read_valid") and not g("i_read_ready")
        assert g("overlap_window") and g("overlap_read") and g("prepared_slot_q") == 1
        await b.set(
            i_sc_valid=int(blocker == "sc"),
            i_sc_address=D,
            i_sc_size=3,
            i_maint_valid=int(blocker == "maint"),
            i_maint_line=1,
            i_maint_address=D,
        )
        assert not g("o_sc_ready")
        assert g("overlap_window") == g("overlap_read") == (blocker == "none")
        await b.tick()
        await b.set(i_sc_valid=0, i_maint_valid=0)
        assert g("write_commit") and g("store_pop")
        assert _successor(b) == (0, 0, int(blocker == "none"))
        assert g("maint_q") == (blocker == "maint") and not g("o_atomic_live")
        await b.tick(4)
        assert g("o_c_valid") == 2 and g("o_read_valid") and not b.responses
        await b.complete(first)
        await _return_credit(b)
        await _return_credit(b)
        await b.wait("maint_q", 0)
        await b.service(first + 1, B, 0)
        await b.finish(first + 2)
        assert b.responses == [(0, b.word(A + 5 * 4096), 0), (1, b.word(B), 0)]
        assert await collect_modified(b, C) == b.image(C, 32)

    for read in (False, True):
        await _reset_successor(dut, read=read)


@cocotb.test()
async def store_hit_continuations(dut: Any) -> None:
    """Alternate two Modified sectors across ring wrap and recall each result."""
    for other in (A + 32, A + 128):
        b = Races(dut)
        await _reset(b)
        await b.warm(A, dirty=True)
        await b.warm(other, dirty=True)
        await b.tick(4)
        baseline_hits = b.perf_hits
        sent = 0
        pops: list[int] = []
        credit = False
        for _ in range(240):
            if sent < 24 and credit:
                addr = (other if sent % 2 else A) + 8 * ((sent // 2) % 4)
                mask = (0xFF, 0x33, 0x5A)[sent % 3]
                data = 0x0101010101010101 * (sent + 1)
                b.write(addr, data, mask)
                await b.set(i_address=addr, i_write_mask=mask, i_write_data=data)
                sent += 1
            else:
                await b.set(i_write_mask=0)
            if b.get("store_pop"):
                assert b.get("pending_addr_q") == (other if len(pops) % 2 else A)
                pops.append(b.cycles)
            credit = bool(b.get("o_store_ready"))
            await b.tick()
            if len(pops) == 24:
                break
        await b.finish(2)
        assert sent == len(pops) == 24
        assert b.installed == b.acknowledged == 26
        assert b.perf_hits - baseline_hits == 24
        assert [y - x for x, y in zip(pops, pops[1:])] == [6] + [4] * 22
        for sector in (A, other):
            assert await collect_modified(b, sector) == b.image(sector, 32)


@cocotb.test()
async def recall_during_store_hit_continuation(dut: Any) -> None:
    """Check that a recall sees only the installed prefix."""
    for edge in (LOOKUP, UPDATE, UPDATE_WAIT):
        b = Races(dut)
        await _reset(b)
        await b.warm(A, dirty=True)
        await b.warm(B, dirty=True)
        # Four scattered records can exhaust credit after the warm-up
        # misses. Stop at five so the third head is yet to be selected.
        after_third = 0
        for index in range(5):
            await b.store(B if index % 2 else A, YOUNGER ^ index, 1 << index)
            if index == 2:
                after_third = b.image(A, 32)
        await b.wait("store_reuse_q")
        assert b.get("pending_addr_q") == A
        await b.wait("phase_q", edge)
        reply = await b.invalidate(A)
        assert reply[7] and reply[8] == after_third
        b.write(A, after_third, 0xFFFFFFFF, home=True)
        # The pending store to A must acquire again after the invalidation.
        await b.service(2, A, 1)
        await b.finish(3)
        assert b.installed == b.acknowledged == 7
        for sector in (A, B):
            assert await collect_modified(b, sector) == b.image(sector, 32)


@cocotb.test()
async def merge_on_store_hit_promotion(dut: Any) -> None:
    """Keep a byte merged on the very edge that seals a repeat hit."""
    b = Races(dut)
    await _reset(b)
    await b.warm(A, dirty=True)
    await b.store(A, 0x1234, 3)
    await b.wait("phase_q", LOOKUP)
    await b.store(A + 8, 0xAABB, 3)
    await b.wait("phase_q", UPDATE_WAIT)
    assert b.get("o_store_ready")
    await b.tick()
    assert b.get("store_pop")
    b.write(A + 8, 0xCC, 1)
    await b.set(i_address=A + 8, i_write_data=0xCC, i_write_mask=1)
    assert b.get("store_combined") and b.get("store_continue")
    await b.tick()
    await b.set(i_write_mask=0)
    assert b.get("store_reuse_q")
    await b.finish(1)
    assert b.acknowledged == 4 and b.installed == 3
    assert await collect_modified(b, A) == b.image(A, 32)


@cocotb.test()
async def recall_merged_return_hit(dut: Any) -> None:
    """Recall A after B promotes a merging store to A's last dword."""
    for other in (B, A + 128):
        b = Races(dut)
        await _reset(b)
        await b.warm(A, dirty=True)
        await b.warm(other, dirty=True)
        await b.store(A, YOUNGER, 0x33)
        await b.store(other, MASKED, 0xAA)
        await b.store(A + 24, YOUNGER, 0x5A)
        await b.wait("store_pop")
        assert b.get("pending_addr_q") == A and b.get("store_continue")
        await b.tick()
        await b.wait("phase_q", UPDATE_WAIT)
        assert b.get("o_store_ready")
        await b.tick()
        assert b.get("store_pop") and b.get("pending_addr_q") == other

        # Replace a byte of the queued store and add both end bytes as
        # the head changes. The new mask is visible before the data RAM.
        b.write(A + 24, MASKED, 0xC1)
        await b.set(i_address=A + 24, i_write_data=MASKED, i_write_mask=0xC1)
        assert b.get("store_combined") and b.get("store_continue")
        await b.tick()
        await b.set(i_write_mask=0)
        assert b.get("store_reuse_q") and b.get("pending_addr_q") == A
        reply = await b.invalidate(A)
        assert reply[7] and reply[8] == b.image(A, 32)
        await b.finish(2)
        assert b.acknowledged == 6 and b.installed == 5
        assert await collect_modified(b, other) == b.image(other, 32)


@cocotb.test()
async def stop_on_store_hit_promotion(dut: Any) -> None:
    """Stop service as a pop selects a repeat hit and resume only after reset."""
    b = Races(dut)
    await _reset(b)
    await b.warm(A, dirty=True)
    await b.store(A, MASKED)
    await b.wait("phase_q", LOOKUP)
    await b.store(A + 8, YOUNGER)
    await b.wait("store_pop")
    assert b.get("store_continue")
    await b.set(i_fatal_stop=1)
    await b.tick()
    assert b.get("store_reuse_q") and b.get("o_pending_store")
    for _ in range(6):
        assert not b.get("active") and not b.get("store_pop")
        assert not b.get("array_req_valid") and not b.get("array_update_phase")
        await b.tick()
    assert b.installed == 2
    await b.set(i_fatal_stop=0, i_rst=1)
    await b.tick()
    assert not b.get("store_reuse_q") and not b.get("store_prior_valid_q")
    b = Races(dut)
    await _reset(b)
    await b.warm(A, dirty=True)
    await b.finish(1)
