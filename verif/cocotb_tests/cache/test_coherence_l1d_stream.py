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

"""Hold coherent channels independently while speculative reads share the cache."""

from collections import deque
from collections.abc import Callable
from typing import Any, NamedTuple

import cocotb
import pytest

from cocotb_tests.cache.l1d_grant_watch import GrantWatch
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.coherence_oracle import Demand, StoreQueue, unpack
from cocotb_tests.cache.test_coherence_l1d import (
    Private,
    collect_modified,
    drain_stores,
    load_granule,
    put_ack,
    store,
    store_capability,
)
from cocotb_tests.cache.test_coherence_l1d_store_stream import (
    Stream,
    acknowledge,
    fill_write_back_slots,
)

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


class StreamPrivate(Private):
    """Record accepted requests and responses without completing endpoints implicitly."""

    def __init__(self, dut: Any) -> None:
        """Initialize independent channel records."""
        super().__init__(dut)
        self.endpoints = len(dut.o_d_valid)
        self.requests: list[tuple[int, tuple[int, ...]]] = []
        self.responses: list[tuple[int, int, int]] = []
        self.completed: set[int] = set()
        self.completion_accepted: set[int] = set()
        self.resident_hints_while_held: list[int] = []
        self.install_touches: list[int] = []

        self.next_tid = 11
        self.clients: dict[int, tuple[int, int, int]] = {}
        self.reserved: dict[int, int] = {}
        self.owners: dict[int, Demand] = {}
        self.history: list[Demand] = []
        self.held_d: dict[int, int] = {}
        self.held_c: dict[int, int] = {}
        self.stores = StoreQueue(len(self.dut.store_valid))
        self.sc: tuple[int, int] | None = None
        self.training: set[int] = set()
        self.hints: set[int] = set()
        # RVY: the tags of the sector's two granules in each grant sent.
        self.grant_tags = 0

    def tid(self, ep: int) -> int:
        """Return the independently reserved home identity for this endpoint."""
        return self.reserved[ep]

    def accept_request(self, ep: int, bits: int) -> None:
        """Select a legal owner from local reads, store records or a trained stream."""
        op = Demand.decode(bits, self.p)
        assert op.q == ep << 1 and ep not in self.owners and op.address % 32 == 0, (
            ep,
            op,
        )
        if op.opcode in (1, 10):
            candidates = [r for r in self.stores.records if r.address == op.address]
            assert candidates, (op, self.stores.records)
            if op.opcode == 10:
                assert op.address % 64 == 0 and candidates[0].mask == 0xFFFFFFFF
                assert any(
                    r.address == op.address + 32 and r.mask == 0xFFFFFFFF
                    for r in self.stores.records
                )
        elif op.opcode == 4:
            assert ep == 0 and self.sc == (op.address + op.offset, op.size), (
                op,
                self.sc,
            )
            self.sc = None
        else:
            assert op.opcode in (0, 2, 3) and (op.opcode == 0 or ep == 0)
            eligible = (
                op.opcode,
                op.address + op.offset,
                op.size,
            ) in self.clients.values()
            hint = ep > 0 and op.opcode == op.offset == 0 and op.address in self.hints
            assert eligible or hint, (ep, op, self.clients, self.hints)
            if hint:
                self.hints.remove(op.address)
        for _ in range(20):
            tid = self.next_tid
            self.next_tid = (tid + 1) % 20
            if tid not in self.reserved.values() and tid not in (ep, 17):
                break
        else:
            raise AssertionError("no free home identity")
        self.reserved[ep] = tid
        self.owners[ep] = op
        self.history.append(op)
        self.requests.append(
            (ep, unpack(bits, (4, 9, self.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)))
        )

    def peer_edge(self) -> None:
        """Observe even manually interleaved G, C and U handshakes."""
        if self.get("i_u_valid") and self.get("o_u_ready"):
            u = unpack(self.get("i_u"), (9, 6, self.p))
            ep = u[0] >> 1
            self.owners.pop(ep).release(u)
            del self.reserved[ep]
        for ep in range(self.endpoints):
            valid = self.get("o_c_valid") >> ep & 1
            width = self.p + 18
            bits = self.get("o_c") >> (width * ep) & ((1 << width) - 1)
            if ep in self.held_c:
                assert valid and bits == self.held_c[ep]
            if valid:
                op = self.owners[ep]
                c = unpack(bits, (9, 6, self.p, 2, 1))
                written = not op.error and (
                    op.opcode in (1, 3, 10) or op.sc_success is True
                )
                assert op.tid is not None and not op.done
                assert c == (op.q, op.tid, op.address, 2 if op.error else 0, written), (
                    op,
                    c,
                )
                if self.get("i_c_ready") >> ep & 1:
                    op.complete(c, written)
                    self.held_c.pop(ep, None)
                else:
                    self.held_c[ep] = bits
        if self.get("i_g_valid") and self.get("o_g_ready"):
            g = unpack(self.get("i_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
            ep = g[1] >> 1
            op = self.owners[ep]
            assert g[2] == self.tid(ep)
            op.check_grant(g, 64)
            op.tid = self.tid(ep)
        for ep in range(self.endpoints):
            valid = self.get("o_d_valid") >> ep & 1
            width = self.p + 312 + CTAG_BITS
            bits = self.get("o_d") >> (width * ep) & ((1 << width) - 1)
            if ep in self.held_d:
                assert valid and bits == self.held_d[ep]
            if valid:
                if self.get("i_d_ready") >> ep & 1:
                    self.accept_request(ep, bits)
                    self.held_d.pop(ep, None)
                else:
                    self.held_d[ep] = bits

    def client_edge(self) -> None:
        """Track eligible CPU clients independently of the endpoint payload."""
        if self.get("o_read_valid") and self.get("i_read_ready"):
            del self.clients[self.get("o_read_id")]
        address = self.get("i_address")
        if self.get("i_read_valid"):
            slot = self.get("i_read_id")
            assert slot not in self.clients
            opcode = (0, 2, 3)[self.get("i_read_kind")]
            self.clients[slot] = (opcode, address, self.get("i_read_size"))
            if opcode == 0:
                # Lookup and hit reports may be reordered. Allow each page-local
                # look-ahead window justified by three adjacent CPU demands.
                line = address & -32
                self.training.add(line)
                for frontier in (line, line + 32, line + 64):
                    if {
                        frontier - 64,
                        frontier - 32,
                        frontier,
                    } <= self.training and frontier % 4096 >= 64:
                        self.hints.update(
                            x
                            for x in range(frontier + 32, frontier + 257, 32)
                            if x // 4096 == frontier // 4096
                        )
        if self.get("i_sc_valid") and self.get("o_sc_ready"):
            self.sc = (self.get("i_sc_address"), self.get("i_sc_size"))
        queue = self.stores
        if self.get("i_write_mask") and not self.get("i_write_atomic"):
            if self.get("i_write_zero"):
                for addr in (address & -64, (address & -64) + 32):
                    queue.push(addr, 0, 0xFFFFFFFF)
                    queue.records[-1].sealed = True
            else:
                queue.push(address, self.get("i_write_data"), self.get("i_write_mask"))
        if self.get("store_pop"):
            queue.pop()
        if self.get("store_seal"):
            queue.records[0].sealed = True
        if self.get("store_acquire") and self.get("pair_acquire_q"):
            index = (self.get("store_selected_q") - queue.head) % queue.capacity
            queue.records[index + 1].sealed = True

    async def tick(self, count: int = 1) -> None:
        """Record handshakes before each active edge."""
        for _ in range(count):
            if not self.get("i_rst"):
                # A grant's installation edge, with the array ready for it.
                if (
                    self.get("active")
                    and self.get("array_update_phase")
                    and self.get("operation_q") == 2
                    and self.get("update_ready")
                ):
                    self.install_touches.append(self.get("grant_touch_q"))
                # The hit port finds a hint resident (PREFETCH_PORT), so the
                # hint is dropped without a controller lookup.
                if (
                    self.get("hint_known_q")
                    and not self.get("hint_absent_q")
                    and self.get("o_read_valid")
                    and not self.get("i_read_ready")
                ):
                    self.resident_hints_while_held.append(self.get("hint_addr_q"))
                self.peer_edge()
                self.client_edge()
                if self.get("o_read_valid") and self.get("i_read_ready"):
                    self.responses.append(
                        (
                            self.get("o_read_id"),
                            self.get("o_read_data"),
                            self.get("o_read_error"),
                        )
                    )
            await super().tick()

    async def reset(self) -> None:
        """Reset all protocol peers and enable request acceptance."""
        self.owners.clear()
        self.held_d.clear()
        self.held_c.clear()
        self.clients.clear()
        self.reserved.clear()
        self.stores = StoreQueue(len(self.dut.store_valid))
        self.sc = None
        self.training.clear()
        self.hints.clear()
        await super().reset()
        self.requests.clear()
        self.responses.clear()
        self.completed.clear()
        self.completion_accepted.clear()
        self.resident_hints_while_held.clear()
        await self.set(i_d_ready=(1 << self.endpoints) - 1, i_atomic_protected=1)

    async def issue(
        self, slot: int, address: int, kind: int = 0, size: int = 3
    ) -> None:
        """Present one independent CPU read."""
        await self.set(
            i_read_valid=1,
            i_read_id=slot,
            i_address=address,
            i_read_kind=kind,
            i_read_size=size,
        )
        await self.tick()
        await self.set(i_read_valid=0)

    async def seed_before(self, address: int) -> None:
        """Complete the first training sector before occupying the demand slots."""
        await self.issue(7, address - 32)
        await self.drain(1)
        await self.set(i_read_ready=0)
        self.requests.clear()
        self.responses.clear()
        self.completed.clear()
        self.completion_accepted.clear()

    async def requests_at_least(self, count: int) -> None:
        """Wait for accepted D messages with a fixed cycle bound."""
        for _ in range(400):
            if len(self.requests) >= count:
                return
            await self.tick()
        raise AssertionError(f"Only {len(self.requests)} requests, expected {count}")

    async def request_for(self, address: int, *, start: int = 0) -> int:
        """Wait for an accepted D message matching a sector address."""
        for _ in range(400):
            for idx in range(start, len(self.requests)):
                if self.requests[idx][1][2] == address:
                    return idx
            await self.tick()
        raise AssertionError(f"No request for {address:#x} from index {start}")

    @staticmethod
    def word(address: int) -> int:
        """Give each dword a distinct deterministic value."""
        return address ^ 0x13579BDF01234567

    async def send_grant(self, index: int, error: bool = False) -> None:
        """Transfer G into an endpoint without waiting for local service."""
        ep, request = self.requests[index]
        self.owners[ep].error = error
        data = (
            0
            if error
            else sum(
                self.word(request[2] + 8 * word) << (64 * word) for word in range(4)
            )
        )
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, 2 if request[0] in (1, 3, 4) else 0),
                (9, request[1]),
                (6, self.tid(ep)),
                (self.p, request[2]),
                (256, data),
                (1, int(error)),
                (CTAG_BITS, self.grant_tags),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)

    async def grant(self, index: int, error: bool = False) -> None:
        """Grant one recorded request and wait for its C offer."""
        await self.send_grant(index, error)
        ep, _ = self.requests[index]
        for _ in range(250):
            if self.get("o_c_valid") >> ep & 1:
                return
            await self.tick()
        raise AssertionError(f"No completion for endpoint {ep}")

    def completion(self, index: int) -> tuple[int, ...]:
        """Decode one endpoint's completion identity, status and write acknowledgement."""
        ep, _ = self.requests[index]
        bits = (self.get("o_c") >> (ep * (self.p + 18))) & ((1 << (self.p + 18)) - 1)
        return unpack(bits, (9, 6, self.p, 2, 1))

    async def accept_completion(self, index: int) -> None:
        """Accept C while leaving its endpoint waiting for U."""
        ep, _ = self.requests[index]
        assert self.get("o_c_valid") >> ep & 1
        await self.set(i_c_ready=1 << ep)
        await self.tick()
        await self.set(i_c_ready=0)
        self.completion_accepted.add(index)

    async def release(self, index: int) -> None:
        """Accept any pending C and return U for the matching transaction."""
        ep, request = self.requests[index]
        if index not in self.completion_accepted:
            await self.accept_completion(index)
        await self.set(
            i_c_ready=0,
            i_u_valid=1,
            i_u=pack((9, request[1]), (6, self.tid(ep)), (self.p, request[2])),
        )
        await self.wait("o_u_ready")
        await self.tick()
        await self.set(i_u_valid=0)
        self.completed.add(index)

    async def probe(
        self,
        address: int,
        opcode: int = 0,
        check_q: int = 0,
        tid: int = 17,
        requester: int = 2,
    ) -> None:
        """Capture a probe and hold its reply for explicit acceptance."""
        await self.set(
            i_p_valid=1,
            i_p=pack(
                (2, opcode),
                (6, tid),
                (1, 0),
                (self.p, address),
                (2, requester),
                (2, 3 if opcode == 2 else 0),
                (9, check_q),
                (5, 0),
                (3, 3),
            ),
        )
        await self.wait("o_p_ready")
        await self.tick()
        await self.set(i_p_valid=0)
        await self.wait("o_r_valid")

    async def finish_atomic(self, index: int, sc: bool = False) -> None:
        """Complete endpoint-zero acquisition, CPU write, C and delayed U."""
        ep, request = self.requests[index]
        assert ep == 0 and not self.get("live") & ~1
        if sc:
            self.owners[ep].sc_success = True
            await self.set(
                i_reservation_valid=1,
                i_reservation_addr=request[2],
                i_reservation_size=3,
            )
            await self.probe(
                request[2],
                opcode=2,
                check_q=request[1],
                tid=self.tid(ep),
                requester=request[1] >> 7,
            )
            reply = unpack(
                self.get("o_r"),
                (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
            )
            assert reply[0] == 2 and reply[1] == self.tid(ep) and reply[4] == request[2]
            assert reply[12] and not reply[13]
            await self.set(i_r_ready=1)
            await self.tick()
            await self.set(i_r_ready=0)
            await self.probe(request[2], tid=self.tid(ep), requester=request[1] >> 7)
            reply = unpack(
                self.get("o_r"),
                (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
            )
            assert reply[1] == self.tid(ep) and reply[4] == request[2] and not reply[13]
            await self.set(i_r_ready=1)
            await self.tick()
            await self.set(i_r_ready=0)
        await self.send_grant(index)
        await self.wait("atomic_granted_q")
        await self.tick(12)
        assert not self.get("o_c_valid") and self.get("live") == 1
        if sc:
            assert self.get("o_sc_result_valid") and self.get("o_sc_success")
            assert not self.get("o_sc_error")
            await self.set(i_sc_commit=1, i_sc_result_ready=1)
            await self.tick()
            await self.set(i_sc_commit=0)
        else:
            await self.wait("o_read_valid")
            assert self.get("o_read_data") == self.word(request[2])
            assert not self.get("o_read_error")
        await self.set(
            i_address=request[2],
            i_write_mask=255,
            i_write_data=0xFEDCBA9876543210,
            i_write_atomic=1,
            i_write_sc=int(sc),
            i_write_tag=7 if sc else 0,
        )
        await self.tick()
        await self.set(i_write_mask=0)
        await self.wait("o_c_valid")
        expected = (request[1], self.tid(ep), request[2], 0, 1)
        for _ in range(12):
            assert self.completion(index) == expected and self.get("o_c_valid") == 1
            assert self.get("live") == 1 and self.get("atomic_q")
            await self.tick()
        await self.accept_completion(index)
        await self.tick(12)
        assert self.get("live") == 1 and self.get("atomic_q")
        await self.release(index)
        assert not self.get("atomic_q") and not self.get("live")

    async def drain(self, count: int) -> None:
        """Complete requests until all expected demand responses arrive."""
        await self.set(i_read_ready=1)
        index = 0
        for _ in range(300):
            if len(self.responses) == count:
                return
            if index < len(self.requests):
                if index not in self.completed:
                    await self.grant(index)
                    await self.release(index)
                index += 1
            else:
                await self.tick()
        raise AssertionError(
            f"Only {len(self.responses)} CPU responses, expected {count}"
        )


class MergeCount(StreamPrivate):
    """Count read lookups, hit-path answers and the L1D's access events."""

    # cache_instance_perf_events_t, least significant field first.
    PERF_PATH_HIT, PERF_ACCESS, PERF_HIT, PERF_MISS = 13, 11, 10, 9

    def __init__(self, dut: Any) -> None:
        """Start empty counts."""
        super().__init__(dut)
        self.lookups = 0
        self.shadows = 0
        self.path_hits = 0
        self.events = [0, 0, 0]

    async def tick(self, count: int = 1) -> None:
        """Count a read lookup at its response and each registered event.

        A shadow lookup, of a read the hit path holds, counts apart. A
        hit-path answer counts as an access and a hit.
        """
        for _ in range(count):
            if not self.get("i_rst"):
                if (
                    self.get("phase_q") == 2
                    and self.get("array_valid")
                    and self.get("operation_q") == 0
                ):
                    if self.get("shadow_q"):
                        self.shadows += 1
                    else:
                        self.lookups += 1
                perf = self.get("o_perf_events")
                path_hit = perf >> self.PERF_PATH_HIT & 1
                self.path_hits += path_hit
                self.events[0] += (perf >> self.PERF_ACCESS & 1) + path_hit
                self.events[1] += (perf >> self.PERF_HIT & 1) + path_hit
                self.events[2] += perf >> self.PERF_MISS & 1
            await super().tick()

    def clear_counts(self) -> None:
        """Restart the counts and the recorded traffic."""
        self.lookups = 0
        self.shadows = 0
        self.path_hits = 0
        self.events = [0, 0, 0]
        self.requests.clear()
        self.responses.clear()
        self.completed.clear()
        self.completion_accepted.clear()

    async def sample_hits(self, cycles: int) -> list[tuple[int, int]]:
        """Collect occupancy and hit-under-miss for each controller hit pulse."""
        hits = []
        for _ in range(cycles):
            await self.tick()
            events = self.get("o_perf_events")
            if events >> self.PERF_HIT & 1:
                hits.append(((events >> 3) & 31, (events >> 2) & 1))
        return hits


class AttachedMemory(StreamPrivate):
    """Check every response against byte memory sampled in program order."""

    def __init__(self, dut: Any) -> None:
        """Keep separate program bytes, home bytes and outstanding load values."""
        super().__init__(dut)
        self.memory: dict[int, int] = {}
        self.home: dict[int, int] = {}
        self.expected: dict[int, int | None] = {}  # None expects a load error.
        self.attachments: list[tuple[int, int, int]] = []
        self.grant_answers = 0
        self.replay_answers = 0
        self.sc_results: list[tuple[int, int]] = []

    def image(self, address: int, count: int, *, home: bool = False) -> int:
        """Read little-endian bytes, with a distinct initial value per dword."""
        memory = self.home if home else self.memory
        return sum(
            memory.get(byte, (self.word(byte & ~7) >> (8 * (byte & 7))) & 255)
            << (8 * offset)
            for offset, byte in enumerate(range(address, address + count))
        )

    def write(self, address: int, data: int, mask: int, *, home: bool = False) -> None:
        """Apply byte strobes to the reference or to the external home image."""
        memory = self.home if home else self.memory
        for offset in range(mask.bit_length()):
            if mask >> offset & 1:
                memory[address + offset] = (data >> (8 * offset)) & 255

    async def tick(self, count: int = 1) -> None:
        """Check uniqueness and data at each handshake, and record path witnesses."""
        for _ in range(count):
            if not self.get("i_rst"):
                if self.get("o_read_valid") and self.get("i_read_ready"):
                    slot = self.get("o_read_id")
                    assert slot in self.expected, f"Unexpected or duplicate load {slot}"
                    expected = self.expected.pop(slot)
                    assert self.get("o_read_error") == (expected is None), slot
                    assert self.get("o_read_data") == (
                        0 if expected is None else expected
                    ), (
                        f"Load {slot}: got {self.get('o_read_data'):#x}, expected {expected}"
                    )
                if self.get("wait_attach") and self.get("wait_attach_live"):
                    self.attachments.append(
                        (
                            self.get("same_line_ep"),
                            1 << self.get("selected_read_q"),
                            self.get("merge_attach_slots"),
                        )
                    )
                if self.get("acquire_merge_attach") and self.get("merge_attach_slots"):
                    self.attachments.append(
                        (
                            self.get("acq_ep_q"),
                            0,
                            self.get("merge_attach_slots"),
                        )
                    )
                if self.get("path_attach"):
                    self.attachments.append(
                        (
                            self.get("path_attach_ep"),
                            0,
                            self.get("path_attach_slots"),
                        )
                    )
                self.grant_answers |= self.get("grant_answer_slots")
                if self.get("read_hit"):
                    self.replay_answers |= 1 << self.get("selected_read_q")
                self.replay_answers |= self.get("merge_hit_slots")
                if self.get("o_sc_result_valid") and self.get("i_sc_result_ready"):
                    self.sc_results.append(
                        (self.get("o_sc_success"), self.get("o_sc_error"))
                    )
            await super().tick()

    async def reset(self) -> None:
        """Discard the reset generation's loads and clear observations."""
        self.expected.clear()
        self.attachments.clear()
        self.grant_answers = self.replay_answers = 0
        self.sc_results.clear()
        await super().reset()

    async def issue(
        self, slot: int, address: int, kind: int = 0, size: int = 3
    ) -> None:
        """Snapshot a load's value before presenting it to the cache."""
        assert slot not in self.expected
        self.expected[slot] = self.image(address & ~7, 8)
        await super().issue(slot, address, kind, size)

    async def send_grant(
        self, index: int, error: bool = False, *, opcode: int | None = None
    ) -> None:
        """Return home bytes without pre-applying a pending cache store."""
        ep, request = self.requests[index]
        self.owners[ep].error = error
        if self.owners[ep].opcode == 4:
            self.owners[ep].sc_success = opcode != 5
        if opcode is None:
            opcode = 2 if request[0] in (1, 3, 4) else 0
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, opcode),
                (9, request[1]),
                (6, self.tid(ep)),
                (self.p, request[2]),
                (256, 0 if error else self.image(request[2], 32, home=True)),
                (1, int(error)),
                (CTAG_BITS, 0),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)

    async def store(self, address: int, data: int, mask: int = 255) -> None:
        """Order a store after all previously issued reference loads."""
        await self.wait("o_store_ready")
        await self.tick()
        self.write(address, data, mask)
        await self.set(i_address=address, i_write_mask=mask, i_write_data=data)
        await self.tick()
        await self.set(i_write_mask=0)

    async def attached(self, mask: int, ep: int, *, merged: bool = True) -> None:
        """Require an actual attachment to the specified live endpoint."""
        for _ in range(100):
            if self.get("rd_wait_q") & mask == mask:
                break
            await self.tick()
        else:
            raise AssertionError(f"Loads {mask:#x} did not attach to endpoint {ep}")
        selected = combined = 0
        for target, one, others in self.attachments:
            if target == ep:
                selected |= one | others
                combined |= others
        assert selected & mask == mask, self.attachments
        if merged:
            assert combined & mask, "No same-sector load used merge attachment"

    async def complete(self, index: int) -> None:
        """Finish an already supplied grant, preserving independent C and U."""
        ep, _ = self.requests[index]
        for _ in range(250):
            if self.get("o_c_valid") >> ep & 1:
                await self.release(index)
                return
            await self.tick()
        raise AssertionError(f"No completion for request {index}")

    async def checked(self) -> None:
        """Consume every expected load and leave a window that detects duplicates."""
        await self.set(i_read_ready=1)
        for _ in range(250):
            if not self.expected:
                break
            await self.tick()
        assert not self.expected, f"Missing load responses: {self.expected}"
        await self.tick(24)
        assert not self.get("rd_valid_q") and not self.get("rd_wait_q")
        assert not self.get("o_read_valid") and not self.get("o_fatal")

    async def invalidate(self, address: int) -> tuple[int, ...]:
        """Complete an invalidation and return its independently held reply."""
        await self.set(i_cut_admit_ready=1, i_cut_admit_clean=1, i_cut_inval_done=1)
        await self.probe(address, opcode=1)
        reply = unpack(
            self.get("o_r"),
            (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
        )
        assert reply[4] == address and reply[5] == 0 and not reply[13]
        await self.set(i_r_ready=1)
        await self.tick()
        await self.set(i_r_ready=0)
        return reply


@cocotb.test()
async def failed_sc_miss_cycles(dut: Any) -> None:
    """Stop counting a home SC at its failed result even when U is delayed."""
    b = AttachedMemory(dut)
    await b.reset()
    address = 0x80000000
    await b.set(
        i_sc_valid=1,
        i_sc_address=address,
        i_sc_size=3,
        i_reservation_valid=1,
        i_reservation_addr=address,
        i_reservation_size=3,
    )
    await b.wait("o_sc_ready")
    await b.tick()
    await b.set(i_sc_valid=0, i_sc_result_ready=1)
    await b.requests_at_least(1)
    ep, request = b.requests[0]
    assert ep == 0 and request[0] == 4 and request[2] == address
    await b.set(i_reservation_valid=0)
    await b.probe(address, opcode=2, check_q=request[1], tid=b.tid(ep), requester=0)
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[0] == 2 and reply[12:14] == (0, 0)  # CheckAck, no reservation or error
    await b.set(i_r_ready=1)
    await b.tick()
    await b.send_grant(0, opcode=5)  # GrantFail
    await b.wait("o_sc_result_valid")
    await b.tick()
    assert b.sc_results == [(0, 0)] and not b.get("o_sc_result_valid")
    assert b.completion(0) == (request[1], b.tid(ep), address, 0, 0)

    def outstanding() -> int:
        """Read the registered miss count that feeds event 119."""
        return (b.get("o_perf_events") >> 3) & 31

    # Two registers separate the sampled cycle from o_perf_events. At C the
    # count still describes the cycle immediately before the result.
    before = outstanding()
    await b.accept_completion(0)
    result = outstanding()
    held = []
    for _ in range(4):
        assert b.get("live") == 1 and not b.get("o_sc_result_valid")
        await b.tick()
        held.append(outstanding())
    await b.release(0)
    # Drain the samples through the U handshake, then check the first idle cycle.
    for _ in range(2):
        held.append(outstanding())
        await b.tick()
    dut._log.info(
        "Failed SC outstanding before=%d result=%d through U=%s after=%d",
        before,
        result,
        held,
        outstanding(),
    )
    assert (before, result, outstanding()) == (1, 0, 0)
    assert not b.get("live") and not b.get("o_fatal") and len(b.requests) == 1
    assert held == [0] * 6


@cocotb.test()
async def merged_hits_under_miss(dut: Any) -> None:
    """Attribute all six hits to the unresolved miss at their shared lookup."""
    b = MergeCount(dut)
    if b.endpoints < 2:
        pytest.skip("The outstanding load needs a nonzero endpoint")
    await b.reset()
    miss, resident = 0x80000000, 0x80000040
    await b.issue(0, resident)
    await b.drain(1)
    b.clear_counts()
    await b.issue(0, miss)
    await b.requests_at_least(1)
    ep, request = b.requests[0]
    assert ep != 0 and request[0] == 0 and request[2] == miss
    await b.probe(0x80000080)
    before = b.lookups
    for slot in range(1, 7):
        await b.issue(slot, resident)
    assert b.get("o_r_valid") and not b.responses
    await b.set(i_r_ready=1)
    await b.tick()
    await b.wait("read_hit")
    assert (1 << b.get("selected_read_q")) | b.get("merge_hit_slots") == 0x7E
    assert b.get("rd_owned_q") == 1 and b.get("perf_outstanding") == 1
    # Transfer G on the row's answer edge for service as the next operation.
    await b.send_grant(0)
    assert b.get("ep_grant_valid") & b.get("ep_grant_ready") == 1 << ep
    hits = await b.sample_hits(12)
    await b.release(0)
    assert sorted(b.responses) == [(0, b.word(miss), 0)] + [
        (slot, b.word(resident), 0) for slot in range(1, 7)
    ]
    assert b.lookups == before + 1 and not b.path_hits and len(b.requests) == 1
    assert b.events == [7, 6, 1] and len(hits) == 6 and not b.get("o_fatal")
    dut._log.info("Six hits (outstanding, hit_under_miss) = %s", hits)
    assert sum(under for _, under in hits) == 6
    assert (0, 1) in hits  # The miss has drained before the final hit pulse.


@cocotb.test()
async def merged_hits_before_miss(dut: Any) -> None:
    """Keep a later miss from reclassifying deferred hits."""
    b = MergeCount(dut)
    await b.reset()
    resident, miss = 0x80000040, 0x80000000
    await b.issue(0, resident)
    await b.drain(1)
    b.clear_counts()
    await b.probe(0x80000080)
    for slot in range(1, 7):
        await b.issue(slot, resident)
    await b.issue(7, miss)
    await b.set(i_r_ready=1)
    await b.tick()
    await b.wait("read_hit")
    assert (1 << b.get("selected_read_q")) | b.get("merge_hit_slots") == 0x7E
    assert not b.get("perf_outstanding")
    hits = await b.sample_hits(12)
    dut._log.info("Hits preceding miss (outstanding, hit_under_miss) = %s", hits)
    assert len(hits) == 6 and (1, 0) in hits and not any(under for _, under in hits)
    await b.drain(7)
    assert sorted(b.responses) == [
        (slot, b.word(resident), 0) for slot in range(1, 7)
    ] + [(7, b.word(miss), 0)]
    assert b.events == [7, 6, 1] and not b.path_hits and len(b.requests) == 1
    assert not b.get("o_fatal")


@cocotb.test()
async def head_borrow_slot_full_stall(dut: Any) -> None:
    """Count a busy endpoint zero at the tag miss even on an immediate borrow."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        pytest.skip("Head-store borrowing requires at least four endpoints")
    await b.reset()
    first, second = 0x80000000, 0x80000040
    await b.store(first, 1)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0
    await b.grant(0)
    await b.accept_completion(0)
    assert not b.get("o_pending_store") and b.installed == 1
    await b.store(second, 2)
    await b.wait("perf_lookup")
    assert not b.get("array_hit") and b.get("live") == 1
    assert b.get("ep0_wb_ok") and b.get("head_store_borrow")
    await b.tick()
    ep = b.get("acq_ep_q")
    assert ep != 0 and b.get("store_acquire") and not b.get("o_perf_events") & 2
    await b.tick()
    assert b.get("o_d_valid") & b.get("i_d_ready") == 1 << ep
    events = b.get("o_perf_events")
    assert (events >> 9) & 1  # The second store's tag miss
    await b.tick()
    assert not b.get("o_perf_events") & 2
    assert b.requests[1][0] == ep and b.requests[1][1][2] == second
    await b.grant(1)
    await b.release(1)
    await b.release(0)
    assert b.installed == 2 and not b.get("o_fatal")
    dut._log.info(
        "Head borrowed endpoint %d immediately, slot_full=%d", ep, events >> 1 & 1
    )
    assert (events >> 1) & 1


@cocotb.test()
async def same_sector_loads_share_a_lookup(dut: Any) -> None:
    """Answer a sector's waiting loads from one lookup's row or one attachment.

    The hit path answers loads of a resident sector itself; a merge takes only
    the loads it does not hold. Loads of a missing sector miss the hit path,
    and the grant answers every load attached to the endpoint.
    """
    b = MergeCount(dut)
    base = 0x80006000
    # A resident sector: the hit path and at most one lookup's row answer the
    # loads, each once, as hits.
    await b.reset()
    await b.issue(0, base + 24)
    await b.drain(1)
    await b.set(i_read_ready=0)
    await b.tick(10)
    b.clear_counts()
    for slot in range(1, 4):
        await b.issue(slot, base + 8 * (slot - 1))
    await b.tick(20)
    await b.set(i_read_ready=1)
    await b.tick(20)
    assert sorted(b.responses) == [
        (slot, b.word(base + 8 * (slot - 1)), 0) for slot in range(1, 4)
    ]
    dut._log.info(
        "resident: lookups %d shadows %d path hits %d events %s",
        b.lookups,
        b.shadows,
        b.path_hits,
        b.events,
    )
    assert b.lookups <= 1, b.lookups
    assert b.events == [3, 3, 0], b.events
    assert not b.requests
    if b.endpoints < 2:
        return
    # A missing sector: the first attachment attaches the loads behind it,
    # and the grant answers every one.
    await b.reset()
    b.clear_counts()
    await b.set(i_read_ready=0)
    await b.issue(0, base + 0x100)
    await b.requests_at_least(1)
    for slot in range(1, 4):
        await b.issue(slot, base + 0x100 + 8 * slot)
    await b.tick(20)
    assert b.get("rd_wait_q") & 0b1110 == 0b1110
    dut._log.info(
        "missing: lookups %d shadows %d before the grant", b.lookups, b.shadows
    )
    assert b.lookups <= 4, b.lookups
    lookups = b.lookups
    await b.drain(4)
    assert sorted(b.responses) == [
        (slot, b.word(base + 0x100 + 8 * slot), 0) for slot in range(4)
    ]
    assert len(b.requests) == 1
    assert b.lookups == lookups
    await b.tick(10)
    assert b.events == [4, 0, 4], b.events


@cocotb.test()
async def l1d_merge_credit_drain_misses(dut: Any) -> None:
    """Recycle one fill's responses into fresh lookups and a second live fill."""
    if len(dut.o_d_valid) < 3:
        return  # Two nonzero load endpoints are needed.
    for gap in (True, False):
        b = AttachedMemory(dut)
        await b.reset()
        await b.set(i_read_ready=1)
        base = 0x80004000
        # Hold off the hit port and the controller until all seven peers
        # are available to merge on the owner's Acquire edge.
        await b.probe(base - 128)
        for slot in range(8):
            await b.issue(slot, base + 8 * (slot % 4))
        await b.set(i_r_ready=1)
        await b.requests_at_least(1)
        assert b.get("rd_wait_q").bit_count() == 7
        assert b.perf_peak[1] == 7
        hits, misses = 0, 8
        paths = reused = 0
        mixed = False

        async def reuse(start: int, following: list[int]) -> None:
            """Send a new load for each response on the next edge or after a gap."""
            nonlocal misses, paths, reused, mixed
            if gap and following:
                await b.tick(24)
                b.check_merge_drain(hits, misses)
            for position, address in enumerate(following, start):
                if len(b.responses) == position:
                    await b.wait("o_read_valid")
                    await b.tick()
                slot = b.responses[position][0]
                if not gap:
                    assert len(b.responses) == position + 1
                    reused += int(bool(b.perf_owed[1]))
                await b.issue(slot, address + 8 * (slot % 4))
                if b.get("path_attach"):
                    paths += 1
                    if b.get("perf_access") and all(b.perf_owed):
                        mixed = True
                misses += 1

        async def refill(line: int, following: list[int]) -> None:
            """Only grant once every peer has attached, so all reads are misses."""
            index = next(i for i, (_, req) in enumerate(b.requests) if req[2] == line)
            start = len(b.responses)
            await b.send_grant(index)
            await reuse(start, following)
            await b.complete(index)

        # Split each full wave across two cold sectors. Grant the seven
        # loads first, so their IDs can attach to the eighth load's fill.
        # The stride avoids training the stream prefetcher.
        pairs = 12
        for pair in range(pairs):
            first, second = base + 128, base + 256
            await refill(base, [first] * 7 + [second])
            await b.requests_at_least(3 + 2 * pair)
            assert b.get("rd_wait_q").bit_count() == 6
            owner = b.responses[-1][0]
            await refill(first, [second] * 7)
            await b.wait("rd_wait_q", 0xFF ^ (1 << owner))
            base = second
        await refill(base, [])
        await b.checked()
        b.check_merge_drain(hits, misses)

        # Recycle a resident row's seven answers into a pending miss.
        # Stage 1 can now capture misses while hits still await emission.
        cold = base + 128
        await b.issue(7, cold)
        misses += 1
        await b.requests_at_least(2 * pairs + 2)
        await b.set(i_r_ready=0)
        await b.probe(base - 128)
        for slot in range(7):
            await b.issue(slot, base + 8 * (slot % 4))
        hits += 7
        await b.set(i_r_ready=1)
        await b.wait("merge_hit")
        assert b.get("merge_hit_slots").bit_count() == 6
        await reuse(len(b.responses), [cold] * 7)
        await b.wait("rd_wait_q", 0x7F)
        await refill(cold, [])
        await b.checked()
        assert len(b.responses) == hits + misses and len(b.requests) == 2 * pairs + 2
        b.check_merge_drain(hits, misses)
        dut._log.info(
            f"fill bursts gap={gap} hits={b.perf_hits} misses={b.perf_misses} "
            f"pre-debit peak={b.perf_peak} stage1={paths} reuse while owed={reused} "
            f"direct preemptions={b.perf_preemptions} mixed={mixed}"
        )
        assert paths and b.perf_preemptions
        if not gap:
            assert reused and mixed


@cocotb.test()
async def reset_discards_captured_merge_credits(dut: Any) -> None:
    """Reset between event capture and accumulation, then reuse the read IDs."""
    b = MergeCount(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x80006000
    await b.issue(0, base)
    await b.requests_at_least(1)
    for slot in range(1, 8):
        await b.issue(slot, base + 8 * (slot % 4))
        if b.get("perf_merge_miss_q"):
            break
    for _ in range(40):
        if b.get("perf_merge_miss_q"):
            break
        await b.tick()
    else:
        raise AssertionError("No merged event reached the capture stage")
    assert b.get("perf_merge_miss_q") & b.get("perf_read_seen_q")
    await b.reset()
    assert not b.get("perf_merge_hit_q") and not b.get("perf_merge_miss_q")
    assert not b.get("perf_owed_hit_q") and not b.get("perf_owed_miss_q")
    assert not b.get("perf_owed_under_q")
    b.clear_counts()
    for slot in range(3):
        await b.issue(slot, base + 8 * slot)
    await b.drain(3)
    await b.tick(20)
    assert sorted(b.responses) == [
        (slot, b.word(base + 8 * slot), 0) for slot in range(3)
    ]
    assert b.events == [3, 0, 3], b.events


@cocotb.test()
async def demand_payloads_in_every_load_endpoint(dut: Any) -> None:
    """Preserve size and offset while ordinary reads occupy every load endpoint."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    for turn in range(4):
        await b.reset()
        await b.set(i_d_ready=0)
        expected = {}
        for slot in range(b.endpoints - 1):
            size = (turn + slot) % 4
            offset = 8 * (slot % 4) + (1 << size if size < 3 else 0)
            address = 0x80000000 + turn * 0x10000 + slot * 0x1000 + offset
            if b.p > 32:
                address |= 1 << (b.p - 1)
            expected[address & ~31] = (slot, address, size)
            await b.issue(slot, address, size=size)
        for _ in range(300):
            if b.get("o_d_valid").bit_count() == b.endpoints - 1:
                break
            await b.tick()
        else:
            raise AssertionError("Demand did not occupy every nonzero endpoint")
        assert b.get("o_d_valid") == (1 << b.endpoints) - 2
        assert not b.get("ld_prefetch_q")
        held = b.get("o_d")
        for _ in range(8):
            await b.tick()
            assert b.get("o_d") == held
        await b.set(i_d_ready=(1 << b.endpoints) - 1)
        await b.requests_at_least(b.endpoints - 1)
        assert {ep for ep, _ in b.requests} == set(range(1, b.endpoints))
        for ep, request in b.requests:
            _, address, size = expected[request[2]]
            assert request == (
                0,
                ep << 1,
                address & ~31,
                address & 31,
                size,
                0,
                0,
                0,
                0,
                0,
                0,
            )
        await b.drain(b.endpoints - 1)
        assert sorted(b.responses) == [
            (slot, b.word(address & ~7), 0)
            for slot, address, _ in sorted(expected.values())
        ]
        assert len(b.requests) == b.endpoints - 1
        assert not b.get("live") and not b.get("o_fatal")


@cocotb.test()
async def read_id_reuse_before_endpoint_release(dut: Any) -> None:
    """Reuse a consumed CPU read ID while its first endpoint waits for U."""
    b = StreamPrivate(dut)
    for kind in (0, 1):
        await b.reset()
        base = 0x80004000
        await b.issue(0, base)
        await b.requests_at_least(1)
        await b.grant(0)
        await b.set(i_read_ready=1)
        for _ in range(80):
            if len(b.responses) == 1:
                break
            await b.tick()
        else:
            raise AssertionError("First CPU read response did not drain")
        await b.accept_completion(0)
        await b.tick(12)
        old_ep = b.requests[0][0]
        assert b.get("live") == 1 << old_ep
        assert not b.get("rd_valid_q") & 1
        await b.issue(0, base + 512, kind=kind)
        parallel = b.endpoints >= (2 if kind else 3)
        if parallel:
            await b.requests_at_least(2)
            assert b.get("live") >> old_ep & 1
            assert b.requests[1][0] != old_ep
        else:
            await b.tick(20)
            assert len(b.requests) == 1 and b.get("rd_valid_q") & 1
            await b.release(0)
            await b.requests_at_least(2)
        assert b.requests[1][1][0] == (2 if kind else 0)
        if kind:
            assert b.requests[1][0] == 0
        await b.grant(1)
        await b.release(1)
        if parallel:
            await b.release(0)
        await b.drain(2)
        assert b.responses == [
            (0, b.word(base), 0),
            (0, b.word(base + 512), 0),
        ]
        assert not b.get("live") and not b.get("o_fatal")


@cocotb.test()
async def lookahead_and_occupied_read_ids(dut: Any) -> None:
    """Fill all demand IDs, hold their responses, and install speculative data."""
    b = StreamPrivate(dut)
    await b.reset()
    base = 0x80000020
    await b.seed_before(base)
    for slot in range(8):
        await b.issue(slot, base + slot * 8)
    speculative = (
        4 if b.endpoints >= 6 else (2 if b.endpoints >= 4 else int(b.endpoints == 3))
    )
    await b.requests_at_least(2 if b.endpoints > 2 else 1)
    if b.endpoints in (3, 4):
        await b.grant(1)
        await b.release(1)
    await b.requests_at_least(2 + speculative if b.endpoints > 2 else 1)
    await b.tick(90)
    assert b.get("ld_prefetch_q").bit_count() == speculative
    assert (b.get("live") & b.get("ld_prefetch_q")).bit_count() == speculative
    if b.endpoints >= 4:
        assert {r[2] for _, r in b.requests} == {
            base + 32 * k for k in range(2 + speculative)
        }
        assert all(r[0] == 0 and r[4] == 3 and r[5] == 0 for _, r in b.requests)
        demand = [i for i, (_, r) in enumerate(b.requests) if r[2] < base + 64]
        hints = [i for i, (_, r) in enumerate(b.requests) if r[2] >= base + 64]
        for index in demand:
            if index not in b.completed:
                await b.grant(index)
        await b.tick(100)
        held = (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error"))
        for index in hints:
            await b.grant(index, error=index == hints[-1])
        await b.tick(50)
        assert held == (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error"))
        assert (b.get("live") & b.get("ld_prefetch_q")).bit_count() == speculative
        for index in range(len(b.requests)):
            if index not in b.completed:
                await b.release(index)
    await b.drain(8)
    assert sorted(b.responses) == [
        (slot, b.word(base + slot * 8), 0) for slot in range(8)
    ]
    for slot, address in ((0, base + 64), (7, base + 96)):
        await b.issue(slot, address)
    await b.drain(10)
    assert sorted(b.responses[8:]) == [
        (0, b.word(base + 64), 0),
        (7, b.word(base + 96), 0),
    ]
    assert not b.get("o_fatal")


@cocotb.test()
async def speculative_attachment_and_retry(dut: Any) -> None:
    """Release a failed hint through U before its attached demand reacquires."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x80001020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    target = next(i for i, (_, r) in enumerate(b.requests) if r[2] == base + 64)
    ep = b.requests[target][0]
    await b.issue(2, base + 64)
    await b.tick(40)
    assert b.get("rd_wait_q") & 4
    assert b.get("ld_prefetch_q") >> ep & 1
    await b.grant(target, error=True)
    await b.tick(40)
    assert not b.get("o_read_valid")
    assert len([r for _, r in b.requests if r[2] == base + 64]) == 1
    assert b.get("rd_wait_release_q") & 4
    await b.release(target)
    for _ in range(100):
        if len([r for _, r in b.requests if r[2] == base + 64]) == 2:
            break
        await b.tick()
    else:
        raise AssertionError("Demand did not retry after speculative error")
    await b.drain(3)
    assert sorted(b.responses) == [
        (slot, b.word(base + 32 * slot), 0) for slot in range(3)
    ]


@cocotb.test()
async def stream_page_end_and_atomic_cancellation(dut: Any) -> None:
    """Check page-end saturation and queued-hint cancellation by pending LR."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    for cancellation in (False, True):
        await b.reset()
        base = 0x80000FA0
        await b.seed_before(base)
        await b.issue(0, base)
        await b.issue(1, base + 32)
        await b.requests_at_least(3)
        assert b.requests[-1][1][2] == base + 64
        if cancellation:
            await b.issue(2, base + 64, kind=1)
        await b.tick(90)
        assert all((r[2] & -4096) == (base & -4096) for _, r in b.requests)
        assert len(b.requests) == 3
        if cancellation:
            assert not b.get("hint_valid_q") and not b.get("stream_confirmed")
        await b.drain(3 if cancellation else 2)
        assert not b.get("o_fatal")


@cocotb.test()
async def resident_hint_keeps_next_absent_hint(dut: Any) -> None:
    """Check and acquire the hint immediately after a resident hint is dropped."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x80000020
    resident, absent = base + 64, base + 96
    await b.issue(7, resident)
    await b.drain(1)
    await b.seed_before(base)
    await b.issue(0, base)
    await b.requests_at_least(1)
    await b.grant(0)
    await b.release(0)
    await b.issue(1, base + 32)
    dropped = consumed = checked = False
    for _ in range(250):
        if (
            b.get("hint_valid_q")
            and b.get("hint_addr_q") == resident
            and b.get("hint_known_q")
            and not b.get("hint_absent_q")
        ):
            assert not dropped
            dropped = True
        if dropped and b.get("stream_consume") and not consumed:
            assert b.get("stream_addr") == absent
            consumed = True
            await b.tick()
            assert b.get("hint_valid_q"), "resident result discarded the next hint"
            assert b.get("hint_addr_q") == absent and not b.get("hint_known_q")
            continue
        if consumed and b.get("hint_port_take") and b.get("hint_addr_q") == absent:
            checked = True
        if any(request[2] == absent for _, request in b.requests):
            break
        await b.tick()
    assert dropped and consumed and checked
    matches = [(ep, r) for ep, r in b.requests if r[2] == absent]
    assert len(matches) == 1, "the next absent hint was not acquired exactly once"
    ep, request = matches[0]
    assert request[0] == 0 and b.get("ld_prefetch_q") >> ep & 1
    assert not any(r[2] == resident for _, r in b.requests)
    assert not b.get("o_fatal")


@cocotb.test()
async def resident_hint_preserves_waiting_data(dut: Any) -> None:
    """Discard a resident hint without overwriting a held demand word."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x80000020
    await b.issue(7, base + 64)
    await b.drain(1)
    b.requests.clear()
    b.responses.clear()
    b.completed.clear()
    b.completion_accepted.clear()
    await b.seed_before(base)
    await b.issue(7, base + 64)
    await b.wait("o_read_valid")
    held = (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error"))
    for slot in range(7):
        await b.issue(slot, base + 8 * slot)
    for address in (base, base + 32):
        for _ in range(150):
            matching = [
                i for i, (_, request) in enumerate(b.requests) if request[2] == address
            ]
            if matching:
                break
            await b.tick()
        else:
            raise AssertionError("Demand acquisition did not arrive")
        await b.grant(matching[0])
        await b.release(matching[0])
    await b.tick(100)
    assert base + 64 in b.resident_hints_while_held
    assert held == (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error"))
    assert not any(request[2] == base + 64 for _, request in b.requests)
    await b.drain(8)
    assert sorted(b.responses) == [
        *((slot, b.word(base + 8 * slot), 0) for slot in range(7)),
        (7, b.word(base + 64), 0),
    ]


@cocotb.test()
async def cancellation_at_each_unaccepted_stage(dut: Any) -> None:
    """Cancel unaccepted hints after LR/AMO admission and on direct cancellation."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    for stage in range(5):
        for cancel in ("lr", "amo", "sc", "maintenance", "fatal", "reset"):
            if stage == 4 and cancel in ("lr", "amo"):
                continue
            await b.reset()
            await b.seed_before(0x80001020)
            await b.issue(0, 0x80001020)
            await b.issue(1, 0x80001040)
            for _ in range(150):
                phase = b.get("phase_q")
                hint = b.get("hint_valid_q") and not b.get("hint_checked_q")
                checked = b.get("hint_valid_q") and b.get("hint_checked_q")
                selected = b.get("operation_q") == 7
                # The hit port's absent verdict waits in Idle; the selected
                # hint then decides its acquisition in one cycle, without a
                # lookup.
                absent = b.get("hint_known_q") and b.get("hint_absent_q")
                reached = (
                    hint,
                    checked and phase == 0,
                    checked and absent and phase == 0,
                    selected and phase == 2,
                    selected and phase == 3,
                )[stage]
                if reached:
                    break
                await b.tick()
            else:
                raise AssertionError(f"Hint stage {stage} was not reached")
            assert not b.get("live") & b.get("ld_prefetch_q")
            if cancel in ("lr", "amo"):
                await b.set(
                    i_read_valid=1,
                    i_read_id=2,
                    i_read_kind=1 if cancel == "lr" else 2,
                    i_address=0x80001080,
                    i_read_size=3,
                )
            elif cancel == "sc":
                await b.set(i_sc_valid=1, i_sc_address=0x80001080, i_sc_size=3)
            elif cancel == "maintenance":
                await b.set(i_maint_valid=1, i_maint_line=1, i_maint_address=0x80001000)
            elif cancel == "fatal":
                await b.set(i_fatal_stop=1)
            else:
                await b.set(i_rst=1)
            # Reset acts at the flops and a fatal stop takes effect a cycle
            # after it rises, so a selected hint stays offered on this edge.
            if stage == 4:
                assert bool(b.get("ep_request_valid")) == (cancel in ("fatal", "reset"))
            await b.tick()
            await b.set(i_read_valid=0)
            if cancel in ("lr", "amo"):
                assert b.get("rd_valid_q") & 4 and b.get("atomic_read_waiting")
                assert b.get("prefetch_cancel")
            await b.tick()
            assert not b.get("hint_valid_q") and not b.get("hint_checked_q")
            assert not b.get("stream_confirmed")
            await b.tick(11)
            accepted = stage == 4 and cancel == "fatal"
            assert bool(b.get("live") & b.get("ld_prefetch_q")) == accepted


@cocotb.test()
async def live_conflicts_on_hint_acceptance(dut: Any) -> None:
    """Block a selected hint on a probe; a store on that edge waits for the hint."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    base = 0x80001020
    for conflict in ("store", "probe"):
        await b.reset()
        await b.seed_before(base)
        await b.issue(0, base)
        await b.issue(1, base + 32)
        if b.endpoints == 3:
            await b.requests_at_least(2)
            await b.grant(1)
            await b.release(1)
        for _ in range(150):
            if b.get("operation_q") == 7 and b.get("phase_q") == 3:
                break
            await b.tick()
        else:
            raise AssertionError("Hint did not reach internal acceptance")
        selected = b.get("ep_request_valid") & b.get("ep_request_ready")
        assert selected.bit_count() == 1 and len(b.requests) == 2
        address = b.get("lookup_addr_q")
        if conflict == "store":
            assert b.get("o_store_ready")
            await b.set(
                i_address=address, i_write_mask=255, i_write_data=b.word(address)
            )
            assert b.get("store_push")
            assert not b.get("lookup_conflict")
            assert b.get("ep_request_valid") == selected
            await b.tick()
            await b.set(i_write_mask=0)
            assert b.get("live") & selected and b.get("ld_prefetch_q") == selected
            assert b.get("pending_q")
            await b.requests_at_least(3)
            index = next(
                i for i, entry in enumerate(b.requests) if entry[1][2] == address
            )
            await b.tick(20)
            assert not any(entry[1][0] == 1 for entry in b.requests)
            await b.grant(index)
            await b.release(index)
            for _ in range(100):
                if any(entry[1][0] == 1 for entry in b.requests):
                    break
                await b.tick()
            ep, request = next(entry for entry in b.requests if entry[1][0] == 1)
            assert ep == 0 and request[2] == address
            assert not b.get("o_fatal")
            continue
        await b.set(
            i_p_valid=1,
            i_p=pack(
                (2, 0),
                (6, 17),
                (1, 0),
                (b.p, address),
                (2, 2),
                (2, 0),
                (9, 0),
                (5, 0),
                (3, 3),
            ),
        )
        assert b.get("lookup_conflict") and not b.get("ep_request_valid")
        await b.tick()
        assert not b.get("live") & selected
        assert not b.get("ld_prefetch_q") and len(b.requests) == 2
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        assert b.get("probe_valid_q")
        assert not b.get("o_fatal")


@cocotb.test()
async def accepted_hints_drain_for_exclusive_work(dut: Any) -> None:
    """Hold speculative ownership through U while home atomics and maintenance wait."""
    b = StreamPrivate(dut)
    if b.endpoints < 8:
        return
    speculative = 4 if b.endpoints >= 6 else 2
    for waiting in ("amo", "sc", "maintenance", "lr"):
        await b.reset()
        await b.seed_before(0x80001020)
        await b.issue(0, 0x80001020)
        await b.issue(1, 0x80001040)
        await b.requests_at_least(2 + speculative)
        assert (b.get("live") & b.get("ld_prefetch_q")).bit_count() == speculative
        assert b.get("stream_confirmed")
        if waiting == "amo":
            await b.issue(2, 0x80001080, kind=2)
        elif waiting == "lr":
            await b.issue(2, 0x80001060, kind=1)
        elif waiting == "sc":
            # SC acceptance needs only endpoint 0 idle; its home acquisition
            # waits for every endpoint.
            await b.set(i_sc_valid=1, i_sc_address=0x80001080, i_sc_size=3, i_sc_tag=7)
            await b.wait("o_sc_ready")
            await b.tick()
            await b.set(i_sc_valid=0)
            assert b.get("atomic_q")
        else:
            await b.set(i_maint_valid=1, i_maint_line=1, i_maint_address=0x80001000)
        await b.tick(10)
        assert not b.get("hint_valid_q") and not b.get("stream_confirmed")
        for index in range(2 + speculative):
            await b.grant(index)
        for index in range(2, 2 + speculative):
            await b.accept_completion(index)
        for index in range(2):
            await b.release(index)
        await b.set(i_read_ready=1)
        await b.tick(50)
        assert (b.get("live") & b.get("ld_prefetch_q")).bit_count() == speculative
        assert not b.get("o_c_valid") & b.get("ld_prefetch_q")
        assert len(b.requests) == 2 + speculative and not b.get("o_maint_done")
        if waiting == "lr":
            assert (2, b.word(0x80001060), 0) in b.responses
        for index in range(2, 2 + speculative - 1):
            await b.release(index)
            await b.tick(20)
            assert len(b.requests) == 2 + speculative and not b.get("o_maint_done")
        await b.release(2 + speculative - 1)
        if waiting == "amo":
            await b.requests_at_least(3 + speculative)
            assert (
                b.requests[2 + speculative][0] == 0
                and b.requests[2 + speculative][1][0] == 3
            )
            await b.set(i_read_ready=0)
            await b.finish_atomic(2 + speculative)
        elif waiting == "sc":
            await b.requests_at_least(3 + speculative)
            assert (
                b.requests[2 + speculative][0] == 0
                and b.requests[2 + speculative][1][0] == 4
            )
            await b.finish_atomic(2 + speculative, sc=True)
        elif waiting == "maintenance":
            await b.wait("o_maint_done")
        else:
            await b.tick(20)
            assert not b.get("live") and len(b.requests) == 2 + speculative


@cocotb.test()
async def demand_turn_between_buffered_grants(dut: Any) -> None:
    """Answer a fill waiter with its grant and serve a read before the next grant."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    base = 0x80003000
    for error in (False, True):
        await b.reset()
        await b.set(i_read_ready=0)
        await b.issue(0, base)
        await b.issue(1, base + 512)
        await b.issue(2, base + 8)
        await b.requests_at_least(2)
        await b.tick(40)
        assert b.get("rd_wait_q") & 4
        await b.send_grant(0)
        await b.send_grant(1, error=error)
        # The first grant answers its own read and the waiter in read 2. The
        # installation's turn serves the read that arrives during it.
        await b.issue(3, base + 16)
        for _ in range(100):
            if b.get("phase_q") == 0 and b.get("grant_read_yield"):
                assert b.get("grant_pick") == b.requests[1][0]
                assert not b.get("grant_ready") and not b.get("read_failure")
                assert not b.get("rd_ready_q") & 2
                # Read 0's answer occupies the held response register.
                assert b.get("rd_ready_q") & 4
                await b.tick()
                assert b.get("operation_q") == 0 and b.get("selected_read_q") == 3
                break
            await b.tick()
        else:
            raise AssertionError("No demand turn between the buffered grants")
        for _ in range(100):
            if b.get("phase_q") == 0 and b.get("grant_valid") and b.get("grant_ready"):
                assert not b.get("grant_read_turn_q")
                assert b.get("rd_ready_q") & 8
                await b.tick()
                break
            await b.tick()
        else:
            raise AssertionError("The next grant did not follow the demand turn")
        mask = sum(1 << ep for ep, _ in b.requests)
        for _ in range(100):
            if b.get("o_c_valid") & mask == mask:
                break
            await b.tick()
        else:
            raise AssertionError("A buffered grant failed to complete")
        await b.release(0)
        await b.release(1)
        await b.drain(4)
        assert sorted(b.responses) == [
            (0, b.word(base), 0),
            (1, 0 if error else b.word(base + 512), int(error)),
            (2, b.word(base + 8), 0),
            (3, b.word(base + 16), 0),
        ]
        assert not b.get("o_fatal")


@cocotb.test()
async def credited_miss_waits_for_buffered_grant(dut: Any) -> None:
    """Prevent a credited miss from acquiring ahead of a buffered grant."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    for kind, arrival in (
        (0, "none"),
        (1, "lookup"),
        (1, "selection"),
        (2, "selection"),
    ):
        incoming_atomic = arrival != "none"
        await b.reset()
        await b.set(i_read_ready=0)
        base = 0x80004000
        await b.issue(0, base)
        await b.issue(1, base + 512)
        await b.issue(2, base + 8)
        await b.requests_at_least(2)
        await b.tick(20)
        await b.send_grant(0)
        await b.send_grant(1)
        await b.issue(3, base + 1024)
        for _ in range(100):
            if b.get("phase_q") == 0 and b.get("grant_read_yield"):
                assert b.get("rd_pick") == 3
                if arrival == "selection":
                    await b.issue(4, base + 1536, kind=kind)
                    assert b.get("phase_q") == 1 and b.get("grant_retry_q")
                else:
                    await b.tick()
                if arrival == "lookup":
                    await b.issue(4, base + 1536, kind=kind)
                if incoming_atomic:
                    assert b.get("prefetch_cancel") and b.get("grant_retry_q")
                break
            await b.tick()
        else:
            raise AssertionError("The fresh demand did not receive the credited turn")
        for _ in range(100):
            if b.get("phase_q") == 2 and b.get("array_valid"):
                assert b.get("operation_q") == 0 and b.get("selected_read_q") == 3
                assert not b.get("array_hit") and b.get("load_acquire_block")
                await b.tick()
                assert b.get("phase_q") == 0 and len(b.requests) == 2
                assert b.get("grant_valid") and b.get("grant_ready")
                await b.tick()
                break
            await b.tick()
        else:
            raise AssertionError(
                "The credited miss did not yield to its buffered grant"
            )
        mask = sum(1 << ep for ep, _ in b.requests)
        for _ in range(100):
            if b.get("o_c_valid") & mask == mask:
                break
            await b.tick()
        else:
            raise AssertionError("The buffered grant did not complete")
        await b.release(0)
        await b.release(1)
        await b.requests_at_least(3)
        if kind == 2:
            assert b.requests[2][0] == 0 and b.requests[2][1][0] == 3
            await b.set(i_read_ready=1)
            await b.tick(10)
            await b.set(i_read_ready=0)
            await b.finish_atomic(2)
        await b.drain(5 if incoming_atomic else 4)
        expected = [
            (0, b.word(base), 0),
            (1, b.word(base + 512), 0),
            (2, b.word(base + 8), 0),
            (3, b.word(base + 1024), 0),
        ]
        if incoming_atomic:
            expected.append((4, b.word(base + 1536), 0))
        assert sorted(b.responses) == expected
        assert not b.get("o_fatal")


@cocotb.test()
async def credited_miss_keeps_its_turn(dut: Any) -> None:
    """Keep the circular read pointer at a credited miss for the next selection."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    await b.set(i_read_ready=0)
    base = 0x80005000
    await b.issue(0, base)
    await b.issue(1, base + 512)
    await b.issue(2, base + 8)
    await b.requests_at_least(2)
    await b.tick(20)
    await b.send_grant(0)
    await b.send_grant(1)
    await b.issue(3, base + 1024)
    for _ in range(100):
        if b.get("phase_q") == 0 and b.get("grant_read_yield"):
            assert b.get("rd_pick") == 3
            pointer = b.get("rd_rr_q")
            await b.tick()
            assert b.get("selected_read_q") == 3 and b.get("rd_rr_q") == pointer
            break
        await b.tick()
    else:
        raise AssertionError("The fresh demand did not receive the credited turn")
    # The credited lookup misses beside the buffered grant. The next ordinary
    # selection returns to read 3 before the waiter in read 2.
    for _ in range(100):
        await b.tick()
        if b.get("phase_q") == 0:
            break
    for _ in range(200):
        if b.get("phase_q") == 1 and b.get("operation_q") == 0:
            assert b.get("selected_read_q") == 3
            break
        await b.tick()
    else:
        raise AssertionError("No ordinary read selection followed the credited miss")
    await b.requests_at_least(3)
    assert b.requests[2][1][2] == base + 1024
    mask = (1 << b.requests[0][0]) | (1 << b.requests[1][0])
    for _ in range(100):
        if b.get("o_c_valid") & mask == mask:
            break
        await b.tick()
    else:
        raise AssertionError("The buffered grants did not complete")
    await b.release(0)
    await b.release(1)
    await b.drain(4)
    assert sorted(b.responses) == [
        (0, b.word(base), 0),
        (1, b.word(base + 512), 0),
        (2, b.word(base + 8), 0),
        (3, b.word(base + 1024), 0),
    ]
    assert not b.get("o_fatal")


@cocotb.test()
async def empty_turn_and_probe_local_turn(dut: Any) -> None:
    """Consume one empty opportunity and preserve unused credit across held R."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    for mode in ("store", "probe", "cancel"):
        for error in (False, True):
            await b.reset()
            base = 0x80003000
            await b.issue(0, base)
            await b.issue(1, base + 512)
            await b.issue(2, base + 8)
            await b.requests_at_least(2)
            await b.tick(40)
            await b.send_grant(0)
            await b.send_grant(1, error=error)
            # The first grant answers read 2, its waiter; read 3 arrives
            # during the installation and stays unanswered through the turn.
            await b.issue(3, base + 16)
            if mode == "store":
                await b.set(i_address=base, i_write_mask=255, i_write_data=123)
                await b.tick()
                await b.set(i_write_mask=0)
            for _ in range(100):
                if b.get("phase_q") == 0 and b.get("grant_read_hold"):
                    break
                await b.tick()
            else:
                raise AssertionError("No unused grant-deferral opportunity")
            assert not b.get("prefetch_cancel")
            assert not b.get("grant_ready") and not b.get("read_failure")
            if mode == "probe":
                await b.probe(base + 2048)
                for _ in range(12):
                    assert b.get("grant_read_turn_q") and not b.get("grant_ready")
                    assert not b.get("rd_ready_q") & 2 and not b.get("read_failure")
                    await b.tick()
                await b.set(i_r_ready=1)
                await b.tick()
                await b.set(i_r_ready=0)
                assert b.get("local_turn_q") and b.get("grant_ready")
            else:
                if mode == "cancel":
                    assert b.get("rd_candidate")
                    await b.set(
                        i_maint_valid=1, i_maint_line=1, i_maint_address=base + 2048
                    )
                    assert b.get("prefetch_cancel") and b.get("grant_read_hold")
                    assert b.get("rd_candidate") and not b.get("grant_read_yield")
                    assert not b.get("grant_ready") and not b.get("read_failure")
                else:
                    assert not b.get("rd_candidate") and not b.get("grant_read_yield")
                await b.tick()
                assert b.get("rd_ready_q") & 12 == 4
                assert b.get("phase_q") == 0 and not b.get("grant_read_turn_q")
                assert b.get("grant_ready")
            assert b.get("read_failure") == int(error)
            await b.tick()
            assert not b.get("grant_read_turn_q")
            await b.tick(30)
            assert b.get("o_c_valid") >> b.requests[1][0] & 1
            assert not b.get("o_fatal")


# SC.D targets X, in set 2. The load reads a word of Y, in set 1. Y's blocking
# sector index (address bits 22:5) differs from X's and the set-0 victims'.
SC_X, LOAD_Y = 0x80000040, 0x80000128
# The home's copy of each sector, which its grants carry.
HOME_DATA = {SC_X: 42, LOAD_Y & ~31: 0x1234 << 64}


async def _home_sc_waits_for_a_write_back_slot(b: Stream, lr_miss: bool) -> list[tuple]:
    """Leave SC.D to a Shared X waiting for the home behind two live PutM slots.

    X becomes Shared through an LR.D miss, which the home grants Shared, or
    through the downgrade of a Modified X before an LR.D hit.
    """
    if lr_miss:
        await b.set(
            i_read_valid=1, i_read_id=0, i_read_kind=1, i_read_size=3, i_address=SC_X
        )
        await b.tick()
        await b.set(i_read_valid=0)
        _, lr = await b.issued(SC_X)
        assert lr[0] == 2, lr  # LoadReserved
        await b.grant(SC_X, HOME_DATA[SC_X], opcode=2, shared=True)
        await b.release(SC_X)
        puts = await fill_write_back_slots(b)
    else:
        await store(b, SC_X, 42)
        await b.grant(SC_X)
        await b.release(SC_X)
        puts = await fill_write_back_slots(b)
        assert await collect_modified(b, SC_X) == 42
        await b.set(
            i_read_valid=1, i_read_id=0, i_read_kind=1, i_read_size=3, i_address=SC_X
        )
        await b.tick()
        await b.set(i_read_valid=0)
        await b.wait("o_read_valid")
        await b.tick()
    assert b.read_results == [(0, 42, 0)], b.read_results
    assert not b.get("live") and not b.get("o_pending_store")
    b.demands.clear()
    b.completions.clear()
    await b.set(
        i_atomic_protected=1,
        i_reservation_valid=1,
        i_reservation_addr=SC_X,
        i_reservation_size=3,
        i_sc_valid=1,
        i_sc_address=SC_X,
        i_sc_size=3,
        i_sc_tag=3,
    )
    await b.wait("o_sc_ready")
    await b.tick()
    await b.set(i_sc_valid=0)
    # The lookup finds X Shared: the SC goes to the home, which needs a free
    # write-back slot, so Idle does not select it.
    await b.wait("sc_home_q")
    assert b.get("phase_q") == 0 and b.get("wb_live") == 3
    assert not b.get("atomic_sc_selected") and not b.demands
    return puts


async def _offer_load_beside_ack(b: Stream, put: tuple, delay: int, kind: int) -> bool:
    """Offer LW or LR.W at edge 0 and acknowledge one PutM on the given edge.

    Report whether the slot became free during the read lookup, before the
    miss decision and while the SC still waited to acquire endpoint 0.
    """
    raced = False
    await b.set(
        i_read_valid=1, i_read_id=1, i_read_kind=kind, i_read_size=2, i_address=LOAD_Y
    )
    for edge in range(40):
        if edge == delay:
            await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
            assert b.get("o_wa_ready")
        miss = b.get("read_miss") and b.get("lookup_addr_q") == LOAD_Y
        if miss:
            assert b.get("atomic_q") and b.get("atomic_sc_q") and b.get("sc_home_q")
            assert b.get("perf_raw") & 2, "missing slot_full_stall for the read"
            if b.get("wb_free") and not b.get("request_live"):
                raced = True
        await b.tick()
        await b.set(i_read_valid=0, i_wa_valid=0)
        if miss:
            assert b.get("rd_miss_q") & 2, "read slot 1 must wait for a retry"
        if b.demands:
            assert edge >= delay
            return raced
    raise AssertionError(f"no request after the acknowledgement on edge {delay}")


async def _serve_sc_request(b: Stream, demand: tuple[int, ...]) -> None:
    """Check the reservation, self-probe X and grant Modified to the SC."""
    op, q, addr, offset, size, *_ = demand
    assert (op, addr + offset, size) == (4, SC_X, 3), demand
    tid = b.active[q >> 1].tid
    for opcode, reason in ((2, 3), (0, 0)):  # CheckSC, ProbeRead
        await b.set(
            i_p_valid=1,
            i_p=pack(
                (2, opcode),
                (6, tid),
                (1, 0),
                (b.p, addr),
                (2, q >> 7),
                (2, reason),
                (9, q),
                (5, offset),
                (3, size),
            ),
        )
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        await b.wait("o_r_valid")
        reply = unpack(
            b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
        )
        assert reply[:2] == (opcode, tid) and reply[4] == addr and not reply[13], reply
        if opcode == 2:
            assert reply[12], "CheckSC rejected the reservation"
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0)
    await b.grant(addr, HOME_DATA[addr], opcode=4)
    await b.wait("o_sc_result_valid")
    assert b.get("o_sc_success") and not b.get("o_sc_error")
    await b.set(i_sc_result_ready=1)
    await b.tick()
    await b.set(i_sc_result_ready=0)


async def _write_sc(b: Stream) -> None:
    """Commit the SC and check that its tagged SQ write finds X Modified."""
    assert b.get("o_sc_write_pending") and b.get("o_sc_write_tag") == 3
    await b.set(i_sc_commit=1)
    await b.tick()
    await b.set(
        i_sc_commit=0,
        i_address=SC_X,
        i_write_atomic=1,
        i_write_sc=1,
        i_write_tag=3,
        i_write_mask=255,
        i_write_data=43,
    )
    await b.tick()
    await b.set(i_write_mask=0, i_write_atomic=0, i_write_sc=0)
    await b.wait("operation_q", 5)  # AtomicWriteOp
    await b.wait("array_valid")
    assert b.get("lookup_addr_q") == SC_X and b.get("array_hit")
    assert b.get("array_state") == 3
    await b.tick()
    assert not b.get("o_fatal")
    await b.wait("o_sc_write_done")
    await b.release(SC_X)


@cocotb.test()
async def load_miss_waits_for_home_sc(dut: Any) -> None:
    """Hold a load or LR miss behind SC.D while a PutM frees a slot.

    The SC must acquire X first. Only after its release may the read acquire
    Y with GetS or LoadReserved. Sweep both routes to a Shared X and require
    a write-back slot to free during the read lookup for each route and kind.
    """
    b = Stream(dut)
    for lr_miss in (False, True):
        for kind, opcode in ((0, 0), (1, 2)):  # LW, LR.W
            covered = []
            for delay in range(7):
                await b.reset()
                puts = await _home_sc_waits_for_a_write_back_slot(b, lr_miss)
                raced = await _offer_load_beside_ack(b, puts[0], delay, kind)
                if raced:
                    covered.append(delay)
                await acknowledge(b, puts[1])
                [(ep, demand)] = b.demands
                assert ep == 0
                await _serve_sc_request(b, demand)
                await _write_sc(b)
                assert not b.get("o_atomic_live") and len(b.demands) == 1
                if raced and len(dut.o_d_valid) == 1:
                    assert b.get("rd_miss_retry") & 2, (
                        "no retry credit after SC release"
                    )
                b.completions.clear()
                _, load = await b.issued(LOAD_Y & ~31)
                assert (load[0], load[2] + load[3], load[4]) == (opcode, LOAD_Y, 2), (
                    load
                )
                await b.grant(load[2], HOME_DATA[load[2]], opcode=opcode, shared=True)
                await b.release(LOAD_Y & ~31)
                assert b.read_results == [(0, 42, 0), (1, 0x1234, 0)], b.read_results
                assert not b.get("live") and not b.get("o_fatal")
            dut._log.info(
                "Slot freed during lookup (LR miss=%s, kind=%d) on edges %s",
                lr_miss,
                kind,
                covered,
            )
            assert covered, "no delay freed a slot during the read lookup"


@cocotb.test()
async def atomic_admission_on_hint_acceptance(dut: Any) -> None:
    """Overlap LR/AMO admission with one hint and drain held D, C and U."""
    b = StreamPrivate(dut)
    if b.endpoints < 4:
        return
    base = 0x80001020
    for kind in (1, 2):
        for error in (False, True):
            await b.reset()
            await b.seed_before(base)
            await b.issue(0, base)
            await b.issue(1, base + 32)
            for _ in range(150):
                if b.get("operation_q") == 7 and b.get("phase_q") == 3:
                    break
                await b.tick()
            else:
                raise AssertionError("Hint did not reach internal acceptance")
            assert len(b.requests) == 2
            await b.set(
                i_d_ready=0,
                i_read_valid=1,
                i_read_id=2,
                i_read_kind=kind,
                i_read_size=3,
                i_address=base + 64,
            )
            accepted = b.get("ep_request_valid") & b.get("ep_request_ready")
            assert accepted.bit_count() == 1 and not b.get("prefetch_cancel")
            await b.tick()
            await b.set(i_read_valid=0)
            assert b.get("atomic_read_waiting") and b.get("prefetch_cancel")
            assert b.get("rd_valid_q") & 4
            payload = b.get("rd_payload_flat") >> (
                2 * (b.p + 2 + 3 + len(dut.i_read_tag))
            )
            assert (payload >> (3 + len(dut.i_read_tag))) & 3 == kind
            assert b.get("live") & b.get("ld_prefetch_q") == accepted
            held_d = b.get("o_d")
            await b.tick()
            assert not b.get("hint_valid_q") and not b.get("hint_checked_q")
            assert not b.get("stream_confirmed")
            for _ in range(11):
                assert b.get("o_d_valid") == accepted and b.get("o_d") == held_d
                assert not b.get("ep_request_valid")
                assert not b.get("o_read_valid")
                await b.tick()
            assert not b.get("hint_valid_q") and not b.get("stream_confirmed")
            await b.set(i_d_ready=(1 << b.endpoints) - 1)
            await b.requests_at_least(3)
            assert b.requests[2][1][2] == base + 64
            await b.grant(2, error=error)
            ep, request = b.requests[2]
            expected = (request[1], b.tid(ep), request[2], 2 if error else 0, 0)
            for _ in range(20):
                assert b.completion(2) == expected and b.get("o_c_valid") & accepted
                assert b.get("live") & b.get("ld_prefetch_q") == accepted
                assert len(b.requests) == 3
                if kind == 2 or error:
                    assert not b.get("rd_ready_q") & 4
                await b.tick()
            await b.accept_completion(2)
            await b.tick(12)
            assert b.get("live") & b.get("ld_prefetch_q") == accepted
            assert not b.get("o_c_valid") & accepted
            if kind == 1 and not error:
                assert b.get("o_read_valid") and b.get("o_read_id") == 2
                assert b.get("o_read_data") == b.word(base + 64)
                assert not b.get("o_read_error")
            else:
                assert not b.get("o_read_valid")
            for index in range(2):
                await b.grant(index)
                await b.release(index)
            await b.tick(12)
            assert len(b.requests) == 3
            await b.release(2)
            if kind == 2:
                await b.requests_at_least(4)
                assert b.requests[3][0] == 0 and b.requests[3][1][0] == 3
                await b.set(i_read_ready=1)
                await b.tick(10)
                await b.set(i_read_ready=0)
                await b.finish_atomic(3)
            await b.drain(3)
            assert sorted(b.responses) == [
                (slot, b.word(base + 32 * slot), 0) for slot in range(3)
            ]
            if kind == 1 and error:
                assert b.requests[3][0] == 0 and b.requests[3][1][0] == 2
            assert not b.get("o_fatal")


@cocotb.test()
async def endpoint_zero_bypasses_unused_credit(dut: Any) -> None:
    """Accept a buffered store grant ahead of an unused ordinary-read opportunity."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    await b.reset()
    base = 0x80003000
    await b.issue(0, base)
    await b.issue(1, base + 512)
    await b.issue(2, base + 8)
    await b.requests_at_least(2)
    await b.tick(40)
    await b.set(i_address=base + 1024, i_write_mask=255, i_write_data=123)
    await b.tick()
    await b.set(i_write_mask=0)
    await b.requests_at_least(3)
    assert b.requests[2][0] == 0 and b.requests[2][1][0] == 1
    for index in range(3):
        await b.send_grant(index)
    for _ in range(100):
        if b.get("phase_q") == 0 and b.get("grant_read_turn_q"):
            break
        await b.tick()
    else:
        raise AssertionError("No credit beside the buffered endpoint-zero grant")
    assert b.get("ep_grant_valid") & 1 and b.get("grant_pick") == 0
    assert b.get("grant_ready") and not b.get("grant_read_hold")
    await b.tick()
    assert b.get("operation_q") == 2 and b.get("grant_ep_q") == 0
    assert not b.get("grant_read_turn_q")
    await b.tick(40)
    for index in range(3):
        await b.release(index)
    await b.drain(3)
    assert sorted(b.responses) == [
        (0, b.word(base), 0),
        (1, b.word(base + 512), 0),
        (2, b.word(base + 8), 0),
    ]
    assert not b.get("o_pending_store") and not b.get("o_fatal")


@cocotb.test()
async def miss_of_a_set_keeps_a_fill_from_the_next_fill(dut: Any) -> None:
    """Update replacement state for a fill with a waiting read or a same-set miss."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    await b.reset()
    # The bench's 512-byte cache has 128-byte ways. The set's four ways hold
    # valid sectors, so replacement state picks each victim from here on.
    way_bytes = 128
    base = 0x80005000
    for way in range(4):
        await b.issue(0, base + way * way_bytes)
        await b.drain(way + 1)
    await b.set(i_read_ready=0)
    b.install_touches.clear()

    async def fill(index: int) -> None:
        await b.grant(index)
        await b.release(index)

    async def responded(count: int) -> None:
        for _ in range(60):
            if len(b.responses) == count:
                return
            await b.tick()
        raise AssertionError(f"Only {len(b.responses)} CPU responses, expected {count}")

    async def resident(slot: int, address: int) -> bool:
        """Read an address, finish any miss, and report whether it hit."""
        before = len(b.requests)
        count = len(b.responses) + 1
        await b.issue(slot, address)
        await b.set(i_read_ready=1)
        for _ in range(60):
            if len(b.responses) == count or len(b.requests) > before:
                break
            await b.tick()
        hit = len(b.requests) == before
        if not hit:
            await fill(before)
        await responded(count)
        await b.set(i_read_ready=0)
        return hit

    # Two misses of one set are in flight together: the first fill updates
    # replacement state and keeps its sector from the second fill. Nothing
    # is left in flight behind the second fill.
    first = base + 4 * way_bytes
    second = base + 5 * way_bytes
    await b.issue(1, first)
    await b.issue(2, second)
    await b.requests_at_least(6)
    await fill(4)
    await fill(5)
    await b.set(i_read_ready=1)
    await responded(6)
    await b.set(i_read_ready=0)
    assert b.install_touches == [1, 0]
    assert await resident(3, first + 8)
    assert await resident(3, second + 8)

    # One read at a time, no fill has a waiting read or a miss beside it.
    b.install_touches.clear()
    assert not await resident(4, base + 6 * way_bytes)
    assert not await resident(5, base + 7 * way_bytes)
    assert b.install_touches == [0, 0]

    # A read attached to the fill's endpoint updates replacement state too.
    b.install_touches.clear()
    third = base + 8 * way_bytes
    count = len(b.responses) + 2
    await b.issue(6, third)
    await b.issue(7, third + 8)
    await b.requests_at_least(len(b.requests) + 1)
    for _ in range(40):
        if b.get("rd_wait_q") >> 7 & 1:
            break
        await b.tick()
    else:
        raise AssertionError("The second read did not attach to the endpoint")
    await fill(len(b.requests) - 1)
    await b.set(i_read_ready=1)
    await responded(count)
    await b.set(i_read_ready=0)
    assert sorted(b.responses[-2:]) == [
        (6, b.word(third), 0),
        (7, b.word(third + 8), 0),
    ]
    assert b.install_touches == [1]
    assert not b.get("o_fatal")


@cocotb.test()
async def answered_read_id_reuse_during_installation(dut: Any) -> None:
    """Reuse an answered read ID while its grant installs over a clean or dirty victim."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    ways = len(dut.exclude)
    for dirty, same_line in (
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    ):
        await b.reset()
        base = 0x80006000
        # Modified lines fill the set, so the load's installation freezes one.
        for way in range(ways if dirty else 0):
            await b.wait("o_store_ready")
            await b.set(
                i_address=base + 0x200 * (way + 1),
                i_write_mask=255,
                i_write_data=0x1111 * (way + 1),
            )
            await b.tick()
            await b.set(i_write_mask=0)
            await b.requests_at_least(way + 1)
            await b.grant(way)
            await b.release(way)
        first = len(b.requests)
        await b.issue(0, base)
        await b.requests_at_least(first + 1)
        ep = b.requests[first][0]
        assert ep != 0
        await b.set(i_read_ready=1)
        await b.send_grant(first)
        for _ in range(40):
            if b.responses:
                break
            await b.tick()
        else:
            raise AssertionError("The grant did not answer its read")
        # The grant owns the array service when its read is answered.
        assert b.get("operation_q") == 2 and b.get("phase_q") != 0
        assert not b.get("installed_q") >> ep & 1
        second = base + 8 if same_line else base + 0x1000
        await b.issue(0, second)
        for _ in range(60):
            if b.get("installed_q") >> ep & 1:
                break
            assert b.get("rd_valid_q") & 1 and not b.get("rd_ready_q") & 1
            await b.tick()
        else:
            raise AssertionError("The answered grant did not install")
        # The installation completes no read: slot 0 holds the second read.
        assert b.get("rd_valid_q") & 1 and not b.get("rd_ready_q") & 1
        if dirty:
            await b.wait("o_w_valid")
            put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
            way = (put[3] - base) // 0x200 - 1
            assert put[3] == base + 0x200 * (way + 1) and way in range(ways)
            # The frozen victim holds its store over the grant that filled it.
            assert put[4] == (0x1111 * (way + 1)) | sum(
                b.word(put[3] + 8 * word) << (64 * word) for word in range(1, 4)
            )
        for _ in range(100):
            if b.get("o_c_valid") >> ep & 1:
                break
            await b.tick()
        else:
            raise AssertionError("The answered endpoint offered no completion")
        await b.release(first)
        await b.drain(2)
        assert b.responses == [(0, b.word(base), 0), (0, b.word(second), 0)]
        assert len(b.requests) == first + (1 if same_line else 2)
        assert not b.get("o_fatal")


@cocotb.test()
async def attached_sizes_and_offsets(dut: Any) -> None:
    """Select each attached load's dword for every aligned size and sector offset."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    cases = [(size, offset) for size in range(4) for offset in range(0, 32, 1 << size)]
    for first in range(0, len(cases), 7):
        await b.reset()
        base = 0x80006000 + first * 256
        await b.issue(0, base)
        await b.requests_at_least(1)
        batch = cases[first : first + 7]
        for slot, (size, offset) in enumerate(batch, 1):
            await b.issue(slot, base + offset, size=size)
        await b.tick(25)
        mask = ((1 << (len(batch) + 1)) - 1) & ~1
        assert b.get("rd_wait_q") & mask == mask
        await b.drain(len(batch) + 1)
        assert sorted(b.responses) == [(0, b.word(base), 0)] + [
            (slot, b.word((base + offset) & ~7), 0)
            for slot, (_, offset) in enumerate(batch, 1)
        ]
        assert len(b.requests) == 1


@cocotb.test()
async def attached_answers_bound_a_ready_hit(dut: Any) -> None:
    """Serve a ready hit within seven competing transfers, including reused IDs."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    for stalled in (False, True):
        await b.reset()
        resident, missing = 0x80004000, 0x80004080
        await b.issue(7, resident)
        await b.drain(1)
        await b.tick(10)
        b.requests.clear()
        b.responses.clear()
        b.completed.clear()
        b.completion_accepted.clear()
        await b.set(i_read_ready=0)
        await b.issue(0, missing)
        await b.requests_at_least(1)
        for slot in range(1, 7):
            await b.issue(slot, missing + 8 * (slot % 4))
        await b.tick(25)
        assert b.get("rd_wait_q") & 0x7E == 0x7E
        # Finish installation before offering the hit, so its port read cannot
        # collide with the grant's same-set write. All seven answers remain held.
        await b.grant(0)
        await b.issue(7, resident + 8)
        take = hit = refused = None
        for _ in range(80):
            if b.get("path_take") and b.get("path_id_q") == 7:
                take = b.cycles
            # The launched grant lookup (GRANT_LAUNCH) can hold the hit port
            # in the hit's stage-1 cycle; read selection then serves it.
            if (
                b.get("path_offer")
                and b.get("path_id_q") == 7
                and not b.get("path_ready")
            ):
                refused = b.cycles
            if b.get("s4_valid_q") and b.get("s4_slot_q") == 7:
                hit = b.cycles
            if b.get("rd_ready_q") & 128:
                break
            await b.tick()
        else:
            raise AssertionError("Unrelated hit did not become ready")
        if take is None:
            assert refused is not None and hit is None, (refused, hit)
        else:
            assert hit == take + 3
        await b.tick(17 if stalled else 0)
        ahead = []
        reuse = None
        for cycle in range(160):
            await b.set(
                i_read_ready=int(not stalled or cycle % 3 == 0),
                i_read_valid=int(reuse is not None),
                i_read_id=reuse if reuse is not None else 0,
                i_address=resident + 16,
                i_read_kind=0,
                i_read_size=3,
            )
            accepted = b.get("o_read_valid") and b.get("i_read_ready")
            slot = b.get("o_read_id") if accepted else -1
            if accepted and slot == 7:
                assert b.get("o_read_data") == b.word(resident + 8)
                assert not b.get("o_read_error")
                break
            if accepted:
                ahead.append(slot)
                assert len(ahead) <= 7
                assert b.get("o_read_data") == b.word(missing + 8 * (slot % 4))
                assert not b.get("o_read_error")
            await b.tick()
            # Reuse on the next edge, while observing every response transfer.
            reuse = slot if accepted else None
        else:
            raise AssertionError("Competing responses starved a ready hit")
        assert ahead == list(range(7)), ahead
        dut._log.info(
            "ready hit: %d competing transfers, stalled=%s", len(ahead), stalled
        )


@cocotb.test()
async def stores_between_request_and_attached_load(dut: Any) -> None:
    """Order byte stores on either side of a load beside an outstanding sector request."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    base = 0x80006000
    stored = 0xFEDCBA9876543210
    for store_first in (False, True):
        for size in range(4):
            for offset in range(0, 8, 1 << size):
                await b.reset()
                await b.set(i_read_ready=1)
                await b.issue(0, base)
                await b.requests_at_least(1)
                if not store_first:
                    await b.issue(1, base + 8 + offset, size=size)
                    await b.tick(25)
                    assert b.get("rd_wait_q") & 2
                mask = ((1 << (1 << size)) - 1) << offset
                await b.wait("o_store_ready")
                await b.set(i_address=base + 8, i_write_mask=mask, i_write_data=stored)
                await b.tick()
                await b.set(i_write_mask=0)
                if store_first:
                    await b.issue(1, base + 8 + offset, size=size)
                    await b.tick(25)
                    assert not b.get("rd_wait_q") & 2
                    assert not any(slot == 1 for slot, _, _ in b.responses)
                await b.grant(0)
                await b.release(0)
                await b.requests_at_least(2)
                assert b.requests[1][1][0] == 1
                await b.grant(1)
                await b.release(1)
                await b.tick(60)
                byte_mask = sum(
                    255 << (8 * lane) for lane in range(8) if mask >> lane & 1
                )
                merged = (b.word(base + 8) & ~byte_mask) | (stored & byte_mask)
                expected = merged if store_first else b.word(base + 8)
                assert sorted(b.responses) == [(0, b.word(base), 0), (1, expected, 0)]
                await b.issue(2, base + 8 + offset, size=size)
                await b.tick(40)
                assert b.responses[-1] == (2, merged, 0)


@cocotb.test()
async def attached_grant_beside_probe(dut: Any) -> None:
    """Serialize probe service and attached grant answers at each arrival skew."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    base = 0x80007000
    for opcode in (0, 1):
        for skew in range(-3, 4):
            await b.reset()
            await b.set(i_cut_admit_ready=1, i_cut_admit_clean=1, i_cut_inval_done=1)
            await b.issue(0, base)
            await b.requests_at_least(1)
            await b.issue(1, base + 8)
            await b.issue(2, base + 24, size=0)
            await b.tick(25)
            assert b.get("rd_wait_q") & 6 == 6
            probe = pack(
                (2, opcode),
                (6, 17),
                (1, 0),
                (b.p, base),
                (2, 2),
                (2, 0),
                (9, 0),
                (5, 0),
                (3, 3),
            )
            if skew < 0:
                await b.set(i_p_valid=1, i_p=probe)
                await b.wait("o_p_ready")
                await b.tick()
                await b.set(i_p_valid=0)
                await b.tick(-skew)
                await b.send_grant(0)
            else:
                await b.send_grant(0)
                await b.tick(skew)
                await b.set(i_p_valid=1, i_p=probe)
                await b.wait("o_p_ready")
                await b.tick()
                await b.set(i_p_valid=0)
            await b.wait("o_r_valid")
            await b.tick(5)
            await b.set(i_r_ready=1)
            await b.tick()
            await b.set(i_r_ready=0)
            ep = b.requests[0][0]
            for _ in range(100):
                if b.get("o_c_valid") >> ep & 1:
                    break
                await b.tick()
            else:
                raise AssertionError("Grant did not finish beside the probe")
            await b.release(0)
            await b.set(i_read_ready=1)
            await b.tick(40)
            assert sorted(b.responses) == [
                (0, b.word(base), 0),
                (1, b.word(base + 8), 0),
                (2, b.word(base + 24), 0),
            ]
            assert not b.get("o_fatal")


@cocotb.test()
async def attached_loads_retry_after_demand_error(dut: Any) -> None:
    """Return an owner's error once and let attached loads acquire their own result."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x80007800
    await b.set(i_read_ready=1)
    await b.issue(0, base)
    await b.requests_at_least(1)
    await b.issue(1, base + 8, size=1)
    await b.issue(2, base + 16, size=2)
    await b.tick(25)
    assert b.get("rd_wait_q") & 6 == 6
    await b.grant(0, error=True)
    await b.tick(30)
    assert b.responses == [(0, 0, 1)]
    assert len(b.requests) == 1
    await b.release(0)
    await b.drain(3)
    assert sorted(b.responses) == [
        (0, 0, 1),
        (1, b.word(base + 8), 0),
        (2, b.word(base + 16), 0),
    ]
    assert len(b.requests) == 2
    assert not b.get("o_fatal")


@cocotb.test()
async def attached_answers_from_consecutive_grants(dut: Any) -> None:
    """Keep two sectors' attached answers distinct while their grants overlap."""
    if len(dut.o_d_valid) < 3:
        return
    for wait_for_answers in (False, True):
        b = AttachedMemory(dut)
        await b.reset()
        first, second = 0x80008000, 0x80008100
        await b.issue(0, first)
        await b.issue(1, second)
        await b.requests_at_least(2)
        assert b.requests[0][0] != b.requests[1][0]
        for slot, address in (
            (2, first + 8),
            (3, first + 24),
            (4, second),
            (5, second + 16),
        ):
            await b.issue(slot, address)
        await b.attached(0x0C, b.requests[0][0], merged=False)
        await b.attached(0x30, b.requests[1][0], merged=False)
        await b.send_grant(0)
        first_cycle = b.cycles
        if wait_for_answers:
            await b.wait("o_read_valid")
            ready = b.get("rd_ready_q") | (1 << b.get("o_read_id"))
            assert ready & 0x0D == 0x0D and not b.responses
        await b.send_grant(1)
        if not wait_for_answers:
            assert b.cycles == first_cycle + 1
        await b.complete(0)
        await b.complete(1)
        await b.tick(17)
        assert not b.responses and b.grant_answers & 0x3F == 0x3F
        await b.checked()
        assert len(b.responses) == 6 and len(b.requests) == 2


@cocotb.test()
async def attached_loads_replay_after_endpoint_zero_lr(dut: Any) -> None:
    """Merge loads onto an LR acquisition and answer them by lookup after installation."""
    b = AttachedMemory(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x80009000
    await b.issue(0, base, kind=1)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0 and b.requests[0][1][0] == 2
    for slot in range(1, 4):
        await b.issue(slot, base + 8 * slot)
    await b.attached(0x0E, 0)
    await b.send_grant(0)
    await b.complete(0)
    await b.checked()
    assert len(b.responses) == 4 and len(b.requests) == 1
    assert not b.grant_answers and b.replay_answers & 0x0E == 0x0E


@cocotb.test()
async def attached_loads_replay_after_store_release(dut: Any) -> None:
    """Replay loads behind endpoint-zero and borrowed store acquisitions after a cut."""
    if len(dut.o_d_valid) < 2:
        return
    for borrowed in (False, True):
        b = AttachedMemory(dut)
        if borrowed and b.endpoints < 3:
            continue
        await b.reset()
        base, head = 0x8000A000, 0x8000A040
        # These older reads snapshot the original bytes before the store exists.
        await b.issue(6, base + 8)
        await b.requests_at_least(1)
        await b.issue(7, base + 24)
        await b.attached(0x80, b.requests[0][0], merged=False)
        await b.send_grant(0)
        await b.complete(0)
        await b.checked()
        await b.set(i_read_ready=0)
        first_store = len(b.requests)
        if borrowed:
            await b.store(head, 0x1020304050607080)
            await b.requests_at_least(first_store + 1)
        await b.store(base + 8, 0xFEDCBA9876543210, mask=0x3C)
        target = first_store + int(borrowed)
        await b.requests_at_least(target + 1)
        ep, request = b.requests[target]
        assert request[0] == 1 and request[2] == base
        assert (ep != 0) == borrowed
        if borrowed:
            assert b.get("ld_store_q") >> ep & 1
        # Only slot 0 overlaps the stored words. Slot 1 hits the untouched
        # dword in the resident sector and waits at the stalled output.
        await b.issue(0, base + 8)
        await b.issue(1, base + 24)
        await b.tick(24)
        assert b.get("rd_valid_q") & 3 == 1 and not b.get("rd_wait_q") & 3
        assert not b.get("rd_ready_q") & 3 and not b.grant_answers & 3
        assert b.get("o_read_valid") and b.get("o_read_id") == 1
        assert b.get("o_read_data") == b.expected[1] and not b.get("o_read_error")
        await b.send_grant(target)
        if borrowed:
            await b.tick(12)
            assert not b.get("o_c_valid") >> ep & 1
            await b.send_grant(first_store)
            await b.complete(first_store)
        for _ in range(200):
            if b.get("o_c_valid") >> ep & 1:
                break
            await b.tick()
        assert b.get("o_c_valid") >> ep & 1
        await b.checked()
        assert not b.grant_answers & 3
        # C may reach the home before U returns. A cut in that interval removes
        # the installed line, leaving later misses attached until release.
        await b.accept_completion(target)
        await b.set(i_read_ready=0)
        reply = await b.invalidate(base)
        assert reply[7] and reply[8] == b.image(base, 32)
        b.write(base, reply[8], 0xFFFFFFFF, home=True)
        for slot in range(2, 5):
            await b.issue(slot, base + 8 * (slot - 1))
        await b.attached(0x1C, ep)
        assert b.get("rd_wait_release_q") & 0x1C == 0x1C
        assert not b.get("rd_ready_q") & 0x1C and not b.grant_answers & 0x1C
        before = len(b.requests)
        await b.tick(17)
        assert len(b.requests) == before and not b.get("o_read_valid")
        await b.release(target)
        await b.requests_at_least(before + 1)
        assert b.requests[before][1][0] == 0 and b.requests[before][1][2] == base
        await b.send_grant(before)
        await b.complete(before)
        await b.checked()
        assert len(b.responses) == 7 and len(b.requests) == before + 1


@cocotb.test()
async def speculative_grant_answers_attached_loads(dut: Any) -> None:
    """Answer several merged loads directly from a successful speculative grant."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x8000B020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    target = next(
        i for i, (_, request) in enumerate(b.requests) if request[2] == base + 64
    )
    ep = b.requests[target][0]
    assert b.get("ld_prefetch_q") >> ep & 1
    for slot in range(2, 6):
        await b.issue(slot, base + 64 + 8 * (slot - 2))
    await b.attached(0x3C, ep)
    await b.send_grant(target)
    await b.complete(target)
    assert b.grant_answers & 0x3C == 0x3C and not b.responses
    for index in range(2):
        await b.send_grant(index)
        await b.complete(index)
    await b.checked()
    assert len(b.responses) == 6
    assert sum(request[2] == base + 64 for _, request in b.requests) == 1


@cocotb.test()
async def atomic_admission_with_attached_loads(dut: Any) -> None:
    """Keep older attached values before an admitted AMO or successful or failed SC."""
    if len(dut.o_d_valid) < 2:
        return
    for operation in ("amo", "sc", "failed_sc"):
        b = AttachedMemory(dut)
        await b.reset()
        base, address = 0x8000C000, 0x8000C008
        await b.issue(0, base)
        await b.requests_at_least(1)
        for slot in range(1, 4):
            await b.issue(slot, base + 8 * slot)
        await b.attached(0x0E, b.requests[0][0])
        sc = operation != "amo"
        success = operation != "failed_sc"
        if sc:
            await b.set(
                i_sc_valid=1,
                i_sc_address=address,
                i_sc_size=3,
                i_sc_tag=0,
                i_reservation_valid=int(success),
                i_reservation_addr=address,
                i_reservation_size=3,
            )
            await b.wait("o_sc_ready")
            assert b.get("rd_wait_q") & 0x0E == 0x0E
            await b.tick()
            await b.set(i_sc_valid=0)
        else:
            await b.issue(4, address, kind=2)
            assert b.get("rd_wait_q") & 0x0E == 0x0E
        await b.send_grant(0)
        await b.complete(0)
        await b.set(i_read_ready=1)
        await b.requests_at_least(2)
        ep, request = b.requests[1]
        assert ep == 0 and request[0] == (4 if sc else 3)
        for _ in range(80):
            if len(b.responses) == 4:
                break
            await b.tick()
        assert [slot for slot, _, _ in b.responses] == [0, 1, 2, 3]
        if sc:
            await b.probe(
                base,
                opcode=2,
                check_q=request[1],
                tid=b.tid(ep),
                requester=request[1] >> 7,
            )
            reply = unpack(
                b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
            )
            assert reply[0] == 2 and reply[12] == success and not reply[13]
            await b.set(i_r_ready=1)
            await b.tick()
            await b.set(i_r_ready=0)
            if success:
                await b.probe(base, tid=b.tid(ep), requester=request[1] >> 7)
                await b.set(i_r_ready=1)
                await b.tick()
                await b.set(i_r_ready=0)
        await b.send_grant(1, opcode=2 if success else 5)
        if sc:
            await b.wait("o_sc_result_valid")
            assert b.get("o_sc_success") == success and not b.get("o_sc_error")
            await b.set(i_sc_result_ready=1)
            await b.tick()
            await b.set(i_sc_result_ready=0)
            if success:
                await b.set(i_sc_commit=1)
                await b.tick()
                await b.set(i_sc_commit=0)
        else:
            for _ in range(80):
                if 4 not in b.expected:
                    break
                await b.tick()
            assert 4 not in b.expected and b.responses[-1][0] == 4
        if success:
            updated = (b.image(address, 8) + 0x12345) & ((1 << 64) - 1)
            b.write(address, updated, 255)
            await b.set(
                i_address=address,
                i_write_mask=255,
                i_write_data=updated,
                i_write_atomic=1,
                i_write_sc=int(sc),
                i_write_tag=0,
            )
            await b.tick()
            await b.set(i_write_mask=0)
        await b.complete(1)
        await b.set(i_write_atomic=0, i_write_sc=0)
        await b.issue(5, address)
        await b.issue(6, base + 24)
        await b.checked()
        assert len(b.responses) == (6 if sc else 7)
        assert b.sc_results == ([(int(success), 0)] if sc else [])
        assert not b.get("o_atomic_live") and not b.get("o_sc_write_pending")


async def discard_attached_on_reset(dut: Any, *, fatal: bool) -> None:
    """Discard an attached generation and reuse its IDs with distinct home data."""
    b = AttachedMemory(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x8000D000
    await b.issue(0, base)
    await b.requests_at_least(1)
    for slot in range(1, 4):
        await b.issue(slot, base + 8 * slot)
    await b.attached(0x0E, b.requests[0][0])
    if fatal:
        await b.set(i_fatal_stop=1)
        await b.tick()
        assert not b.get("active")
        await b.send_grant(0)
        await b.tick(24)
        assert not b.get("o_read_valid") and not b.responses
        assert not b.get("o_c_valid") and b.get("rd_wait_q") & 0x0E == 0x0E
    # Fatal stop is held until reset; lowering it alone is not a recovery protocol.
    await b.reset()
    await b.set(i_read_ready=1)
    await b.tick(24)
    assert not b.responses and not b.get("o_read_valid")
    assert not b.get("rd_wait_q") and not b.get("rd_valid_q") and not b.get("live")
    replacement = int.from_bytes(bytes(range(32, 64)), "little")
    b.write(base, replacement, 0xFFFFFFFF)
    b.write(base, replacement, 0xFFFFFFFF, home=True)
    await b.set(i_read_ready=0)
    await b.issue(0, base)
    await b.requests_at_least(1)
    for slot in range(1, 4):
        await b.issue(slot, base + 8 * slot)
    await b.attached(0x0E, b.requests[0][0])
    await b.send_grant(0)
    await b.complete(0)
    await b.checked()
    assert len(b.responses) == 4 and len(b.requests) == 1


@cocotb.test()
async def reset_discards_attached_loads(dut: Any) -> None:
    """Reset before a grant kills attached slots and permits fresh same-sector reads."""
    await discard_attached_on_reset(dut, fatal=False)


@cocotb.test()
async def fatal_stop_holds_attached_loads_until_reset(dut: Any) -> None:
    """Hold an arriving grant during fatal stop and discard it on reset."""
    await discard_attached_on_reset(dut, fatal=True)


@cocotb.test()
async def invalidation_preserves_held_attached_answers(dut: Any) -> None:
    """Keep grant values through a later cut while a fresh load reacquires new bytes."""
    b = AttachedMemory(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x8000E000
    await b.issue(0, base)
    await b.requests_at_least(1)
    for slot in range(1, 4):
        await b.issue(slot, base + 8 * slot)
    await b.attached(0x0E, b.requests[0][0])
    await b.send_grant(0)
    await b.complete(0)
    assert b.grant_answers & 15 == 15 and not b.responses
    held = (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error"))
    await b.invalidate(base)
    assert b.get("o_read_valid") and held == (
        b.get("o_read_id"),
        b.get("o_read_data"),
        b.get("o_read_error"),
    )
    replacement = int.from_bytes(bytes(range(64, 96)), "little")
    b.write(base, replacement, 0xFFFFFFFF)
    b.write(base, replacement, 0xFFFFFFFF, home=True)
    await b.issue(4, base + 8)
    await b.requests_at_least(2)
    assert b.requests[1][1][2] == base and not b.responses
    await b.send_grant(1)
    await b.complete(1)
    await b.checked()
    assert len(b.responses) == 5 and len(b.requests) == 2


@cocotb.test()
async def eight_records_and_three_borrowed_store_endpoints(dut: Any) -> None:
    """Keep four store acquisitions and independent reads live at full depth."""
    b = AttachedMemory(dut)
    if b.endpoints < 6:
        return
    await b.reset()
    await b.set(i_read_ready=1)
    base = 0x80010000
    # Continue a run across all eight lines while the head misses. Spread
    # the sectors over every set of the smallest cache.
    stores = [base + 32 * sector for sector in (0, 3, 4, 7, 9, 10, 13, 14)]
    for idx, address in enumerate(stores):
        await b.store(address, 0xCAFE000000000000 | (idx + 1))
    assert b.get("store_count") == 8
    assert b.get("pending_miss_q")
    assert b.get("o_block_valid") == 0xFF
    assert not b.get("o_store_ready")
    await b.requests_at_least(4)
    await b.tick(24)
    assert len(b.requests) == 4, (
        f"Expected 1 head + 3 borrowed store requests, got {b.requests}"
    )
    assert bin(b.get("live") & b.get("ep_store") & ~1).count("1") == 3
    assert b.requests[0][0] == 0
    assert all(ep != 0 for ep, _ in b.requests[1:4])
    assert len({ep for ep, _ in b.requests[:4]}) == 4
    assert [req[2] for _, req in b.requests[:4]] == stores[:4]
    assert all(req[0] == 1 for _, req in b.requests[:4])

    # Start independent reads like streams_read on all remaining endpoints.
    # Stagger the offsets to leave room for the stores in each set.
    loads = [base + 0x8000 * (i + 1) + 32 * i for i in range(b.endpoints - 4)]
    for slot, address in enumerate(loads):
        await b.issue(slot, address)
    await b.requests_at_least(b.endpoints)
    load_reqs = b.requests[4:]
    assert len({ep for ep, _ in b.requests}) == b.endpoints
    assert all(ep != 0 and req[0] == 0 for ep, req in load_reqs)
    assert {req[2] for _, req in load_reqs} == set(loads)

    # Return the three borrowed store grants out of order before the head grant.
    for idx in (3, 2, 1):
        await b.send_grant(idx)
    for idx in range(4, b.endpoints):
        await b.send_grant(idx)
        await b.complete(idx)
    await b.checked()
    assert len(b.responses) == len(loads)
    assert not (b.get("o_c_valid") & sum(1 << ep for ep, _ in b.requests[:4]))
    assert b.get("store_count") == 8

    # Granting the head drains records 0..3 in order and launches 4..7 together.
    await b.send_grant(0)
    for idx in range(4):
        ep = b.requests[idx][0]
        for _ in range(200):
            if b.get("o_c_valid") >> ep & 1:
                break
            await b.tick()
        else:
            raise AssertionError(f"Store request {idx} on ep {ep} did not complete")
        await b.release(idx)
    remaining = range(b.endpoints, b.endpoints + 4)
    await b.requests_at_least(remaining.stop)
    tail = b.requests[remaining.start :]
    assert [req[2] for _, req in tail] == stores[4:]
    assert tail[0][0] == 0
    assert all(ep != 0 and req[0] == 1 for ep, req in tail[1:])
    assert len({ep for ep, _ in tail}) == 4
    for idx in reversed(remaining):
        await b.send_grant(idx)
    for idx in remaining:
        ep = b.requests[idx][0]
        for _ in range(200):
            if b.get("o_c_valid") >> ep & 1:
                break
            await b.tick()
        else:
            raise AssertionError(f"Store request {idx} on ep {ep} did not complete")
        await b.release(idx)
    await b.wait("o_pending_store", 0)
    await b.wait("live", 0)
    assert not b.get("o_block_valid")
    for idx, address in enumerate(stores):
        await b.issue(idx, address)
    await b.checked()
    assert len(b.responses) == len(stores) + len(loads)
    assert len(b.requests) == len(stores) + len(loads)
    assert not b.get("o_fatal")


@cocotb.test()
async def acquire_and_stage1_attach_avoid_second_lookup(dut: Any) -> None:
    """Attach same-sector loads on Acquire and stage 1 without extra lookups."""
    b = AttachedMemory(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    base = 0x80010000
    b.write(base, int.from_bytes(bytes(range(1, 33)), "little"), 0xFFFFFFFF, home=True)
    b.write(base, int.from_bytes(bytes(range(1, 33)), "little"), 0xFFFFFFFF)
    read_lookups = 0
    saw_acquire_merge = False
    saw_path_attach = False
    await b.issue(0, base)
    # Issue slot 1 immediately so it is in rd_valid_q before slot 0 reaches
    # LookupWait and therefore merges on slot 0's Acquire edge.
    await b.issue(1, base + 8)
    for _ in range(40):
        if b.get("phase_q") == 1 and b.get("operation_q") == 0 and b.get("array_ready"):
            read_lookups += 1
        if b.get("acquire_merge_attach") and (b.get("merge_attach_slots") & (1 << 1)):
            saw_acquire_merge = True
        if b.requests:
            break
        await b.tick()
    assert b.requests and saw_acquire_merge
    assert b.get("rd_wait_q") & (1 << 1)
    # Issue slot 2 while the demand endpoint is live and the controller is busy
    # with an unrelated store lookup (phase_q != Idle): hit-path stage 1 must
    # attach it directly without running a second ReadOp controller lookup.
    other = base + 128
    await b.store(other, 0x1122334455667788)
    await b.issue(2, base + 16)
    for _ in range(10):
        if b.get("phase_q") == 1 and b.get("operation_q") == 0 and b.get("array_ready"):
            read_lookups += 1
        if b.get("path_attach") and (b.get("path_attach_slots") & (1 << 2)):
            assert not b.get("path_offer")
            saw_path_attach = True
        if b.get("rd_wait_q") & (1 << 2):
            break
        await b.tick()
    assert saw_path_attach and (b.get("rd_wait_q") & (1 << 2))
    assert read_lookups == 1, f"Expected 1 ReadOp lookup, saw {read_lookups}"
    await b.requests_at_least(2)
    req_by_addr = {req[2]: idx for idx, (_, req) in enumerate(b.requests)}
    await b.send_grant(req_by_addr[base])
    await b.complete(req_by_addr[base])
    await b.send_grant(req_by_addr[other])
    await b.complete(req_by_addr[other])
    await b.checked()
    assert b.grant_answers & 0x7 == 0x7 and len(b.requests) == 2


_GRANT_ENDPOINTS = len(getattr(getattr(cocotb, "top", None), "o_d_valid", ()))


@cocotb.test(skip=_GRANT_ENDPOINTS < 3)
@cocotb.parametrize(first_fails=[False, True])
async def demand_load_grant_precedes_store_grant_without_starvation(
    dut: Any, first_fails: bool
) -> None:
    """One demand grant, successful or failed, gives the next turn to the store."""
    b = AttachedMemory(dut)
    await b.reset()
    store_addr = 0x80012000
    load_a = 0x80012040
    load_b = 0x80012080
    probe_addr = 0x800120C0
    await b.store(store_addr, 0xCAFEBABE11223344)
    await b.issue(0, load_a)
    await b.issue(1, load_b)
    await b.requests_at_least(3)
    req_by_addr = {req[2]: (idx, ep) for idx, (ep, req) in enumerate(b.requests)}
    store_idx, store_ep = req_by_addr[store_addr]
    load_a_idx, load_a_ep = req_by_addr[load_a]
    load_b_idx, load_b_ep = req_by_addr[load_b]
    assert store_ep == 0 and load_a_ep != 0 and load_b_ep != 0
    # Hold the controller on an unrelated probe reply while all three grants arrive.
    await _hold_on_probe(b, probe_addr)
    # The lower numbered load endpoint wins when both are ready. Fail only
    # that request, leaving a successful load in contention with the store.
    failed = min(load_a_ep, load_b_ep) if first_fails else None
    if first_fails:
        b.expected[0 if load_a_ep == failed else 1] = None
    await b.send_grant(store_idx)
    await b.send_grant(load_a_idx, error=load_a_ep == failed)
    await b.send_grant(load_b_idx, error=load_b_ep == failed)
    assert b.get("ep_grant_valid") & (
        (1 << store_ep) | (1 << load_a_ep) | (1 << load_b_ep)
    ) == ((1 << store_ep) | (1 << load_a_ep) | (1 << load_b_ep))
    # Release the probe reply and observe the order of accepted GrantOp lookups.
    await b.set(i_r_ready=1)
    grant_order: list[int] = []
    for _ in range(120):
        if b.get("grant_valid") and b.get("grant_accept"):
            grant_order.append(b.get("grant_pick"))
            if len(grant_order) == 3:
                break
        await b.tick()
    assert len(grant_order) == 3, f"Only saw grants {grant_order}"
    assert grant_order[0] in (load_a_ep, load_b_ep), (
        f"Expected demand load first: {grant_order}"
    )
    if first_fails:
        assert grant_order[0] == failed, grant_order
    assert grant_order[1] == store_ep, f"Expected store grant second: {grant_order}"
    assert grant_order[2] in (load_a_ep, load_b_ep) and grant_order[2] != grant_order[0]
    for idx in (store_idx, load_a_idx, load_b_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


async def _hold_on_probe(b: AttachedMemory, probe_addr: int) -> None:
    """Capture an unrelated probe and hold its reply so grants queue together."""
    await b.set(
        i_r_ready=0,
        i_p_valid=1,
        i_p=pack((2, 0), (6, 7), (1, 0), (b.p, probe_addr), (2, 0), (9, 0)),
    )
    await b.wait("o_p_ready")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")


async def _drive_sustained_grant_contention(
    b: AttachedMemory,
    *,
    next_grant_idx: int,
    unreleased: list[int],
    store_addrs: list[int],
    load_addrs: list[int],
    probe_addr: int,
    min_wave_loads: int = 2,
    max_inflight_stores: int | None = None,
    max_cycles: int = 3600,
) -> dict[str, Any]:
    """Drive sustained multi-wave simultaneous store/load grant contention.

    While both stores and loads remain, hold home grants briefly until at least
    one store request and ``min_wave_loads`` load requests are in flight (or
    until one load is in flight alongside a borrowed store when MISSES == 3),
    briefly gate Idle with an unrelated probe while clocking the wave's grants
    into their endpoints, then release the probe so store and load grants
    compete simultaneously on every wave.
    """
    pending_stores = list(store_addrs)
    pending_loads = list(load_addrs)
    pending_u: list[int] = []
    pending_wa: list[tuple[int, ...]] = []
    ready_grants: list[int] = []
    grant_log: list[tuple[int, bool, bool, bool]] = []
    borrowed_store_grants = 0
    store_grants_under_load = 0
    load_grants_under_store = 0
    consec_loads_while_store = 0
    consec_stores_while_load = 0
    max_consec_loads_while_store = 0
    max_consec_stores_while_load = 0
    consec_loads_while_ep01_store = 0
    max_consec_loads_while_ep01_store = 0
    prefer_store = True
    wave_wait = 0
    wave_probe_state = 0  # 0=idle, 1=sending probe, 2=holding probe reply for wave

    await b.set(i_read_ready=1, i_w_ready=1)
    for _ in range(max_cycles):
        # 1. Sample a valid grant handshake and waiting contenders before the edge.
        ep_grant_valid = b.get("ep_grant_valid")
        ep_store = b.get("ep_store")
        store_head = b.get("store_grant_head_q")
        ld_pf = b.get("ld_prefetch_q")
        ld_pf_att = b.get("ld_pf_attached_q")
        store_head_waiting = ep_grant_valid & ep_store & store_head
        store_waiting = bool(store_head_waiting)
        ep01_store_waiting = bool(store_head_waiting & 0x3)
        load_waiting = bool(ep_grant_valid & ~ep_store & (~ld_pf | ld_pf_att))
        if b.get("grant_valid") and b.get("grant_accept"):
            ep = b.get("grant_pick")
            is_store = bool((ep_store >> ep) & 1)
            grant_log.append((ep, is_store, store_waiting, load_waiting))
            if is_store:
                if ep != 0:
                    borrowed_store_grants += 1
                consec_loads_while_store = 0
                consec_loads_while_ep01_store = 0
                if load_waiting:
                    store_grants_under_load += 1
                    consec_stores_while_load += 1
                    max_consec_stores_while_load = max(
                        max_consec_stores_while_load, consec_stores_while_load
                    )
            else:
                consec_stores_while_load = 0
                if store_waiting:
                    load_grants_under_store += 1
                    consec_loads_while_store += 1
                    max_consec_loads_while_store = max(
                        max_consec_loads_while_store, consec_loads_while_store
                    )
                if ep01_store_waiting:
                    consec_loads_while_ep01_store += 1
                    max_consec_loads_while_ep01_store = max(
                        max_consec_loads_while_ep01_store,
                        consec_loads_while_ep01_store,
                    )

        # 2. Capture any dirty writeback PutM and queue its WA.
        if b.get("o_w_valid"):
            put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
            b.write(put[3], put[4], 0xFFFFFFFF, home=True)
            pending_wa.append(put)

        # 3. Release a batch of grants together behind a brief probe hold so store
        #    and load endpoints become valid simultaneously on every contention wave.
        if (
            not ready_grants
            and wave_probe_state == 0
            and next_grant_idx < len(b.requests)
        ):
            ungranted = list(range(next_grant_idx, len(b.requests)))
            n_store = sum(1 for i in ungranted if b.requests[i][1][0] in (1, 3, 4))
            n_load = len(ungranted) - n_store
            both_have_more = bool(pending_stores or n_store) and bool(
                pending_loads or n_load
            )
            need_loads = (
                1
                if (b.endpoints == 3 and n_store >= 2)
                else min(min_wave_loads, b.endpoints - 1)
            )
            wave_ready = (
                not both_have_more
                or (n_store >= 1 and n_load >= need_loads)
                or wave_wait >= 30
            )
            if wave_ready:
                ready_grants.extend(ungranted)
                next_grant_idx = len(b.requests)
                wave_wait = 0
                if n_store >= 1 and n_load >= 1 and not b.get("o_r_valid"):
                    wave_probe_state = 1
            else:
                wave_wait += 1
        elif ready_grants:
            wave_wait = 0

        # Drive brief probe hold for multi-contender waves.
        p_accepted = False
        if wave_probe_state == 1:
            await b.set(
                i_r_ready=0,
                i_p_valid=1,
                i_p=pack((2, 0), (6, 7), (1, 0), (b.p, probe_addr), (2, 0), (9, 0)),
            )
            p_accepted = bool(b.get("o_p_ready"))
        elif wave_probe_state == 2:
            await b.set(i_p_valid=0)
            if not ready_grants and b.get("o_r_valid"):
                await b.set(i_r_ready=1)
                wave_probe_state = 0
            else:
                await b.set(i_r_ready=0)
        else:
            await b.set(i_p_valid=0, i_r_ready=1)

        # 4. Drive WA, G, C, and U concurrently with exact ready handshakes.
        wa_sent = False
        if pending_wa:
            await b.set(i_wa_valid=1, i_wa=put_ack(b, pending_wa[0], False))
            wa_sent = bool(b.get("o_wa_ready"))
        else:
            await b.set(i_wa_valid=0)

        g_sent = False
        if ready_grants and wave_probe_state != 1:
            ep, req = b.requests[ready_grants[0]]
            opcode = 2 if req[0] in (1, 3, 4) else 0
            await b.set(
                i_g_valid=1,
                i_g=pack(
                    (3, opcode),
                    (9, req[1]),
                    (6, b.tid(ep)),
                    (b.p, req[2]),
                    (256, b.image(req[2], 32, home=True)),
                    (1, 0),
                    (CTAG_BITS, 0),
                ),
            )
            g_sent = bool(b.get("o_g_ready"))
        else:
            await b.set(i_g_valid=0)

        c_ready_mask = 0
        c_valid = b.get("o_c_valid")
        c_accepted: list[int] = []
        for idx in unreleased:
            ep, _ = b.requests[idx]
            if (c_valid >> ep) & 1:
                c_ready_mask |= 1 << ep
                c_accepted.append(idx)
        await b.set(i_c_ready=c_ready_mask)

        u_sent = False
        if pending_u:
            ep, req = b.requests[pending_u[0]]
            await b.set(
                i_u_valid=1,
                i_u=pack((9, req[1]), (6, b.tid(ep)), (b.p, req[2])),
            )
            u_sent = bool(b.get("o_u_ready"))
        else:
            await b.set(i_u_valid=0)

        # 5. Feed at most one new CPU store or load (shared i_address bus).
        store_cap_ok = (
            max_inflight_stores is None or b.get("store_count") < max_inflight_stores
        )
        store_can = (
            bool(pending_stores)
            and bool(b.get("store_launch_ready_q"))
            and store_cap_ok
        )
        rd_busy = b.get("rd_valid_q")
        free_slot = next(
            (
                slot
                for slot in range(8)
                if slot not in b.expected and not ((rd_busy >> slot) & 1)
            ),
            None,
        )
        load_can = bool(pending_loads) and free_slot is not None
        if store_can and (prefer_store or not load_can):
            addr = pending_stores.pop(0)
            data = 0xA5A5000000000000 | (addr & 0xFFFFFFFF)
            b.write(addr, data, 255)
            await b.set(
                i_address=addr, i_write_mask=255, i_write_data=data, i_read_valid=0
            )
            prefer_store = False
        elif load_can:
            assert free_slot is not None
            addr = pending_loads.pop(0)
            b.expected[free_slot] = b.image(addr & ~7, 8)
            await b.set(
                i_read_valid=1,
                i_read_id=free_slot,
                i_address=addr,
                i_read_kind=0,
                i_read_size=3,
                i_write_mask=0,
            )
            prefer_store = True
        else:
            await b.set(i_write_mask=0, i_read_valid=0)

        await b.tick()
        await b.set(
            i_write_mask=0,
            i_read_valid=0,
            i_g_valid=0,
            i_c_ready=0,
            i_u_valid=0,
            i_wa_valid=0,
            i_p_valid=0,
        )
        if p_accepted:
            wave_probe_state = 2
        if wa_sent:
            pending_wa.pop(0)
        if g_sent:
            unreleased.append(ready_grants.pop(0))
        if c_accepted:
            for idx in c_accepted:
                unreleased.remove(idx)
                b.completion_accepted.add(idx)
                pending_u.append(idx)
        if u_sent:
            done_idx = pending_u.pop(0)
            b.completed.add(done_idx)

        if (
            not pending_stores
            and not pending_loads
            and not ready_grants
            and wave_probe_state == 0
            and not b.get("o_r_valid")
            and next_grant_idx == len(b.requests)
            and not unreleased
            and not pending_u
            and not pending_wa
            and not b.expected
            and not b.get("pending_q")
            and not b.get("live")
            and not b.get("wb_live")
        ):
            return {
                "grant_log": grant_log,
                "borrowed_store_grants": borrowed_store_grants,
                "store_grants_under_load": store_grants_under_load,
                "load_grants_under_store": load_grants_under_store,
                "max_consec_loads_while_store": max_consec_loads_while_store,
                "max_consec_stores_while_load": max_consec_stores_while_load,
                "max_consec_loads_while_ep01_store": max_consec_loads_while_ep01_store,
            }

    raise AssertionError(
        "Sustained grant contention did not drain (possible starvation): "
        f"pending_stores={len(pending_stores)} pending_loads={len(pending_loads)} "
        f"ungranted={len(b.requests) - next_grant_idx} ready_grants={len(ready_grants)} "
        f"unreleased={len(unreleased)} pending_u={len(pending_u)} "
        f"expected={len(b.expected)} live={b.get('live'):#x} "
        f"ep_grant_valid={b.get('ep_grant_valid'):#x} grant_log={grant_log[-12:]}"
    )


@cocotb.test()
async def sustained_contention_load_and_store_grants_never_starve(dut: Any) -> None:
    """Keep store and load grants continuously competing without starving either side."""
    b = AttachedMemory(dut)
    if b.endpoints < 3:
        return
    await b.reset()
    # Stride +0xA0 (5 sectors) spreads across all sets without triggering +32B prefetch.
    store_addrs = [0x80020000 + 0xA0 * i for i in range(10)]
    # Keep demand traffic pending across at least four store-grant turns even
    # when grants launch directly from Idle and eight endpoints drain loads.
    load_addrs = [0x80040000 + 0xA0 * i for i in range(36)]
    probe_addr = 0x80060000

    # Seed simultaneous contention with store_read_turn_q == 0.
    await b.store(store_addrs[0], 0xCAFE000000000001)
    await b.issue(0, load_addrs[0])
    await b.issue(1, load_addrs[1])
    await b.requests_at_least(3)
    assert not b.get("store_read_turn_q")

    await _hold_on_probe(b, probe_addr)
    for idx in range(3):
        await b.send_grant(idx)
    assert b.get("ep_grant_valid") & 0x7 == 0x7
    await b.set(i_r_ready=1)

    stats = await _drive_sustained_grant_contention(
        b,
        next_grant_idx=3,
        unreleased=[0, 1, 2],
        store_addrs=store_addrs[1:],
        load_addrs=load_addrs[2:],
        probe_addr=probe_addr,
        max_inflight_stores=1 if b.endpoints == 3 else None,
    )
    cocotb.log.info("Sustained grant contention: %s", stats)
    grant_log = stats["grant_log"]
    # Initial turn gives demand load priority ahead of the waiting endpoint-0 store,
    # then immediately yields to the store on the next grant turn.
    assert not grant_log[0][1], f"Expected demand load grant first: {grant_log[:4]}"
    assert grant_log[1][1] and grant_log[1][0] == 0, (
        f"Expected endpoint-0 store grant second: {grant_log[:4]}"
    )
    assert stats["store_grants_under_load"] >= 4, stats
    assert stats["load_grants_under_store"] >= 4, stats
    assert stats["max_consec_loads_while_ep01_store"] <= 1, stats
    assert stats["max_consec_stores_while_load"] <= 1, stats
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def borrowed_store_grant_priority_and_no_starvation(dut: Any) -> None:
    """Verify demand priority and starvation freedom for borrowed-store endpoints."""
    b = AttachedMemory(dut)
    if b.endpoints < 3:
        return

    # Part A: borrowed store on endpoint 1 competing with higher-index demand loads
    # under sustained multi-round traffic.
    await b.reset()
    head_store = 0x80028000
    borrowed_store = 0x800280A0
    extra_stores = [0x80028140 + 0xA0 * i for i in range(10)]
    load_addrs = [0x80048000 + 0xA0 * i for i in range(18)]
    probe_addr = 0x80068000

    await b.store(head_store, 0x1111222233334444)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0
    await b.store(borrowed_store, 0x5555666677778888)
    await b.requests_at_least(2)
    borrowed_ep = b.requests[1][0]
    assert borrowed_ep == 1 and ((b.get("ld_store_q") >> borrowed_ep) & 1)

    # Complete endpoint-0 head so the borrowed store on endpoint 1 becomes store head.
    await b.send_grant(0)
    await b.complete(0)
    assert b.get("store_grant_head_q") == (1 << borrowed_ep)

    # Issue demand loads on endpoints >= 2; ReadOp clears store_read_turn_q to 0.
    init_loads = 2 if b.endpoints >= 4 else 1
    for slot in range(init_loads):
        await b.issue(slot, load_addrs[slot])
    await b.requests_at_least(2 + init_loads)
    assert not b.get("store_read_turn_q")

    await _hold_on_probe(b, probe_addr)
    for idx in range(1, 2 + init_loads):
        await b.send_grant(idx)
    await b.set(i_r_ready=1)

    stats_a = await _drive_sustained_grant_contention(
        b,
        next_grant_idx=2 + init_loads,
        unreleased=list(range(1, 2 + init_loads)),
        store_addrs=extra_stores,
        load_addrs=load_addrs[init_loads:],
        probe_addr=probe_addr,
    )
    log_a = stats_a["grant_log"]
    assert not log_a[0][1] and log_a[0][0] >= 2, (
        f"Expected higher-index demand load ahead of borrowed ep 1 store: {log_a[:4]}"
    )
    assert log_a[1][1] and log_a[1][0] == borrowed_ep, (
        f"Expected borrowed ep 1 store grant second: {log_a[:4]}"
    )
    assert stats_a["borrowed_store_grants"] >= 3, stats_a
    assert stats_a["load_grants_under_store"] >= 3, stats_a
    if b.endpoints >= 4:
        assert stats_a["store_grants_under_load"] >= 3, stats_a
    assert stats_a["max_consec_loads_while_ep01_store"] <= 1, stats_a
    assert stats_a["max_consec_stores_while_load"] <= 1, stats_a
    await b.checked()
    assert not b.get("o_fatal")

    if b.endpoints < 4:
        return

    # Part B (MISSES >= 4): borrowed store on endpoint 2 competing with sustained
    # demand loads on both a lower-index endpoint (1) and higher-index endpoint (3).
    await b.reset()
    load_low = 0x8004C000
    load_high = 0x8004C0A0
    extra_loads_b = [0x8004C140 + 0xA0 * i for i in range(16)]
    store_head_b = 0x8002C000
    store_borrowed_b = 0x8002C0A0
    extra_stores_b = [0x8002C140 + 0xA0 * i for i in range(8)]

    await b.issue(0, load_low)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 1
    await b.store(store_head_b, 0x9999AAAABBBBCCCC)
    await b.requests_at_least(2)
    assert b.requests[1][0] == 0
    await b.store(store_borrowed_b, 0xDDDDEEEEFFFF0000)
    await b.requests_at_least(3)
    borrowed_ep_b = b.requests[2][0]
    assert borrowed_ep_b == 2 and ((b.get("ld_store_q") >> borrowed_ep_b) & 1)

    await b.send_grant(1)
    await b.complete(1)
    assert b.get("store_grant_head_q") == (1 << borrowed_ep_b)

    await b.issue(1, load_high)
    await b.requests_at_least(4)
    assert b.requests[3][0] == 3
    assert not b.get("store_read_turn_q")

    await _hold_on_probe(b, probe_addr)
    for idx in (0, 2, 3):
        await b.send_grant(idx)
    await b.set(i_r_ready=1)

    stats_b = await _drive_sustained_grant_contention(
        b,
        next_grant_idx=4,
        unreleased=[0, 2, 3],
        store_addrs=extra_stores_b,
        load_addrs=extra_loads_b,
        probe_addr=probe_addr,
    )
    log_b = stats_b["grant_log"]
    assert not log_b[0][1] and log_b[0][0] == 1, (
        f"Expected ep 1 demand load first: {log_b[:4]}"
    )
    assert log_b[1][1] and log_b[1][0] == borrowed_ep_b, (
        f"Expected borrowed ep 2 store second ahead of ep 3 load: {log_b[:4]}"
    )
    assert stats_b["borrowed_store_grants"] >= 1, stats_b
    assert stats_b["store_grants_under_load"] >= 3, stats_b
    assert stats_b["load_grants_under_store"] >= 3, stats_b
    assert stats_b["max_consec_loads_while_store"] <= 2, stats_b
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def stage1_attach_and_speculative_grant_priority_without_starvation(
    dut: Any,
) -> None:
    """Attach stage-1 loads to a promoted prefetch endpoint and arbitrate fairly with stores."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x80030020
    store_addr = 0x80050000
    other_load = 0x80054000
    probe_addr = 0x80058000

    # Train stream prefetcher to launch a speculative endpoint for base + 64.
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1

    # Complete the two seed demand loads so pf_ep remains live and ungranted.
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()

    # First demand load attaches via lookup, setting ld_pf_attached_q[pf_ep].
    await b.issue(2, base + 64)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert (b.get("ld_pf_attached_q") >> pf_ep) & 1

    # Issue a store and, while the controller is busy with StoreOp, issue a second
    # demand load to the same sector so hit-path stage 1 attaches directly to pf_ep.
    await b.store(store_addr, 0x135724689ABCDEF0)
    for _ in range(20):
        if b.get("phase_q") != 0 and b.get("operation_q") == 1:
            break
        await b.tick()
    assert b.get("phase_q") != 0 and b.get("operation_q") == 1
    await b.issue(3, base + 64 + 8)
    saw_path_attach = False
    for _ in range(15):
        if (
            b.get("path_attach")
            and b.get("path_attach_ep") == pf_ep
            and (b.get("path_attach_slots") & (1 << 3))
        ):
            assert not b.get("path_offer")
            saw_path_attach = True
        if b.get("rd_wait_q") & (1 << 3):
            break
        await b.tick()
    assert saw_path_attach and (b.get("rd_wait_q") & (1 << 3))
    store_req_idx = None
    for _ in range(40):
        store_req_idx = next(
            (i for i, (_, req) in enumerate(b.requests) if req[2] == store_addr),
            None,
        )
        if store_req_idx is not None:
            break
        await b.tick()
    assert store_req_idx is not None
    store_ep = b.requests[store_req_idx][0]
    assert store_ep == 0

    # Issue one more unrelated demand load (also clears store_read_turn_q to 0).
    await b.issue(4, other_load)
    other_req_idx = None
    for _ in range(40):
        other_req_idx = next(
            (i for i, (_, req) in enumerate(b.requests) if req[2] == other_load),
            None,
        )
        if other_req_idx is not None:
            break
        await b.tick()
    assert other_req_idx is not None
    other_ep = b.requests[other_req_idx][0]
    assert other_ep not in (0, pf_ep)
    assert not b.get("store_read_turn_q")

    # Hold controller on probe and deliver only store_0 + promoted pf_ep first.
    await _hold_on_probe(b, probe_addr)
    await b.send_grant(store_req_idx)
    await b.send_grant(pf_idx)
    await b.set(i_r_ready=1)

    grant_order: list[int] = []
    other_granted = False
    for _ in range(160):
        if b.get("grant_valid") and b.get("grant_accept"):
            picked = b.get("grant_pick")
            grant_order.append(picked)
            if len(grant_order) == 3:
                break
        # As soon as pf_ep is accepted into GrantOp, deliver other_ep's grant so it
        # competes directly with store_0 on the next grant turn.
        if grant_order and not other_granted and b.get("phase_q") != 0:
            await b.send_grant(other_req_idx)
            other_granted = True
            continue
        await b.tick()
    assert len(grant_order) == 3, f"Expected 3 grants, saw {grant_order}"
    assert grant_order[0] == pf_ep, (
        f"Expected promoted speculative ep {pf_ep} ahead of store ep 0: {grant_order}"
    )
    assert grant_order[1] == store_ep, (
        f"Expected store ep 0 second after promoted speculative grant: {grant_order}"
    )
    assert grant_order[2] == other_ep, f"Expected other load third: {grant_order}"
    assert b.grant_answers & (1 << 3), "Stage-1 attached load was not answered by grant"
    for idx in (pf_idx, store_req_idx, other_req_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def single_load_grant_answers_on_acceptance(dut: Any) -> None:
    """Deliver one ordinary load once, before its cache installation finishes."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    address = 0x80006008
    await b.set(i_read_ready=1)
    await b.issue(3, address)
    await b.requests_at_least(1)
    await b.send_grant(0)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Grant did not enter local service")
    assert not b.responses
    await b.tick()
    assert b.get("o_read_valid")
    assert (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error")) == (
        3,
        b.word(address),
        0,
    )
    assert not b.get("installed_q") >> b.requests[0][0] & 1
    await b.tick(40)
    assert b.responses == [(3, b.word(address), 0)]
    await b.release(0)
    assert not b.get("o_fatal")


@cocotb.test(skip=not RVY)
@cocotb.parametrize(beside_miss=[False, True])
async def acceptance_answer_takes_the_granule_from_its_grant(
    dut: Any, beside_miss: bool
) -> None:
    """Return the other dword and the tag of the grant that answers on acceptance.

    Every dword of the sector is read under every pair of tags, each from a
    sector of its own, so the array and the last captured grant hold other
    bytes. With beside_miss an older load stays outstanding.
    """
    b = StreamPrivate(dut)
    if b.endpoints < (3 if beside_miss else 2):
        return
    await b.reset()
    await b.set(i_read_ready=1)
    if beside_miss:
        await b.issue(7, 0x80010018)
        await b.requests_at_least(1)
    for case in range(16):
        tags, dword = divmod(case, 4)
        # 96 bytes apart: no three adjacent sectors train the prefetcher.
        address = 0x80006000 + 96 * case + 8 * dword
        index = len(b.requests)
        await b.issue(case % 7, address)
        await b.requests_at_least(index + 1)
        b.grant_tags = tags
        await b.send_grant(index)
        for _ in range(50):
            if b.get("grant_bypass"):
                break
            await b.tick()
        else:
            raise AssertionError("The grant did not answer on acceptance")
        await b.tick()
        assert b.get("o_read_valid") and not b.get("o_read_error")
        assert b.get("o_read_id") == case % 7
        answer = (b.get("o_read_data"), b.get("o_read_hi"), b.get("o_read_ctag"))
        expected = (b.word(address), b.word(address ^ 8), tags >> (dword >> 1) & 1)
        assert answer == expected, (hex(address), tags, answer, expected)
        await b.tick(40)
        await b.release(index)
    if beside_miss:
        await b.send_grant(0)
        await b.tick(40)
        await b.release(0)
    assert len(b.responses) == 16 + beside_miss
    assert not b.get("o_fatal")


class AtomicWindow(StreamPrivate):
    """Record the lookups that end between a granted atomic's grant and its write."""

    # operation_t of coherence_l1d, and the phase in which a lookup ends.
    READ, PROBE, ATOMIC_WRITE = 0, 3, 5
    LOOKUP_WAIT = 2

    def __init__(self, dut: Any) -> None:
        """Start with no lookup recorded."""
        super().__init__(dut)
        self.window: list[int] = []

    async def tick(self, count: int = 1) -> None:
        """Record the operation of each lookup response inside the window."""
        for _ in range(count):
            if (
                self.get("atomic_granted_q")
                and not self.get("atomic_written_q")
                and not self.get("atomic_local_q")
                and self.get("active")
                and self.get("phase_q") == self.LOOKUP_WAIT
                and self.get("array_valid")
            ):
                self.window.append(self.get("operation_q"))
            await super().tick()

    async def snoop(self, address: int, opcode: int) -> tuple[int, ...]:
        """Probe a sector and return the accepted reply."""
        await self.probe(address, opcode=opcode)
        reply = unpack(
            self.get("o_r"),
            (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
        )
        await self.set(i_r_ready=1)
        await self.tick()
        await self.set(i_r_ready=0)
        return reply

    async def prepare(self, other: int, tags: int) -> None:
        """Make one sector Modified, with the same tag on both granules."""
        await self.reset()
        for name in ("i_write_cap", "i_write_hi", "i_write_ctag"):
            getattr(self.dut, name).value = 0
        await self.set(
            i_read_ready=1,
            i_cut_admit_ready=1,
            i_cut_admit_clean=1,
            i_cut_inval_done=1,
        )
        for address in (other, other + 16):
            await store_capability(
                self, address, self.word(address), self.word(address + 8), tags & 1
            )
        await self.requests_at_least(1)
        await self.grant(0)
        await self.release(0)
        await drain_stores(self)
        await self.tick(20)

    async def grant_atomic(self, address: int, tags: int) -> None:
        """Miss with an atomic, grant its line with these tags and take its result."""
        index = len(self.requests)
        await self.issue(2, address, kind=2)
        await self.requests_at_least(index + 1)
        self.grant_tags = tags
        await self.send_grant(index)
        await self.wait("atomic_granted_q")
        await self.tick(20)
        assert self.responses == [(2, self.word(address), 0)]
        assert not self.window

    async def write_atomic(self, address: int, low: int, high: int, cap: int) -> None:
        """Present the atomic's write."""
        await self.set(
            i_address=address,
            i_write_mask=255,
            i_write_data=low,
            i_write_atomic=1,
            i_write_cap=cap,
            i_write_hi=high,
            i_write_ctag=cap,
        )
        await self.tick()
        await self.set(
            i_write_mask=0,
            i_write_atomic=0,
            i_write_cap=0,
            i_write_hi=0,
            i_write_ctag=0,
        )
        await self.wait("o_c_valid")


# What may look up the array between a granted atomic's grant and its write.
# Probes: downgrade, invalidate, snapshot. Reads: a load and an LR that hit,
# a load that misses.
WINDOW_PROBES = {"probe_read": 0, "probe_invalidate": 1, "probe_snapshot": 3}
WINDOW_READS = {"load_hit": 0, "lr_hit": 1, "load_miss": 0}


@cocotb.test(skip=not RVY)
@cocotb.parametrize(
    between=["nothing", *WINDOW_PROBES, *WINDOW_READS],
    granule=[0, 1],
    row_tag=[0, 1],
    capability=[False, True],
)
async def granted_atomic_keeps_the_other_granules_tag(
    dut: Any, between: str, granule: int, row_tag: int, capability: bool
) -> None:
    """Write a granted atomic after a lookup of a sector with opposite tags.

    The atomic misses, so the home grants its line, and its write is merged
    into the row by a lookup of its own. A lookup between the grant and the
    write leaves other tags in the controller. The granule the atomic does
    not write must keep its own tag: with the other tags it would lose it
    (row_tag 1) or gain one (row_tag 0).
    """
    b = AtomicWindow(dut)
    other, absent, target = 0x80006000, 0x80005040, 0x80007020
    stale = 0 if row_tag else 3
    await b.prepare(other, stale)
    # A read's lookup reads tags only and leaves the last row read in the
    # array's response, so read the other sector's row first.
    if between in WINDOW_READS:
        await b.snoop(other, 3)

    written = target + 16 * granule
    kept = target + 16 * (1 - granule)
    await b.grant_atomic(written, row_tag << (1 - granule) | (1 - row_tag) << granule)
    if between in WINDOW_PROBES:
        await b.snoop(other, WINDOW_PROBES[between])
        assert set(b.window) == {b.PROBE}
    elif between in WINDOW_READS:
        await b.issue(
            3, absent if between == "load_miss" else other, WINDOW_READS[between]
        )
        await b.tick(20)
        assert set(b.window) == {b.READ}
        assert len(b.responses) == (1 if between == "load_miss" else 2)
    if between != "nothing":
        assert b.get("image_ctag_q") == stale, "the lookup left no other tags"

    low, high = 0xFEDCBA9876543210, 0x0123456789ABCDEF
    await b.write_atomic(written, low, high, int(capability))
    assert b.window[-1] == b.ATOMIC_WRITE
    await b.release(1)
    if between == "load_miss":
        index = await b.request_for(absent)
        await b.grant(index)
        await b.release(index)
    await b.tick(4)

    row = {
        written: (low, high if capability else b.word(written + 8), int(capability)),
        kept: (b.word(kept), b.word(kept + 8), row_tag),
    }
    for address, expected in row.items():
        answer = await load_granule(b, address)
        assert answer == expected, (hex(address), answer, expected)
    # The home sees the same tags when it takes the line.
    reply = await b.snoop(target, 0)
    assert reply[14] == row_tag << (1 - granule) | int(capability) << granule
    assert not b.get("o_fatal")


@cocotb.test(skip=not RVY)
async def other_requests_wait_for_a_granted_atomic(dut: Any) -> None:
    """Hold maintenance, stores and SCs until a granted atomic has finished.

    With the reads and probes above, and no other endpoint live, these are
    all the requests there are: none of these looks up the array between the
    atomic's grant and its write.
    """
    b = AtomicWindow(dut)
    target = 0x80007020
    await b.prepare(0x80006000, 3)
    await b.grant_atomic(target, 2)
    await b.set(i_maint_valid=1, i_sc_valid=1, i_sc_address=target, i_sc_size=3)
    for _ in range(60):
        assert not b.get("o_store_ready") and not b.get("o_sc_ready")
        assert not b.get("o_maint_done") and b.get("prefetch_cancel")
        assert b.get("live") == 1 and not b.get("pending_q")
        await b.tick()
    assert not b.window
    await b.set(i_sc_valid=0)
    await b.write_atomic(target, 1, 0, 0)
    assert b.window == [b.ATOMIC_WRITE]
    await b.release(1)
    # The maintenance request was live all along: it writes back both sectors.
    await b.wait("o_w_valid")
    assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(blocked=[False, True])
async def owned_load_grant_answers_beside_another_miss(dut: Any, blocked: bool) -> None:
    """Answer an out-of-order grant early and retain both independent payloads."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    await b.reset()
    addresses = (0x80006008, 0x80006258)
    await b.set(i_read_ready=int(not blocked))
    await b.issue(2, addresses[0])
    await b.requests_at_least(1)
    await b.issue(3, addresses[1])
    await b.requests_at_least(2)
    assert not b.responses
    await b.send_grant(1)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Second grant did not enter local service")
    assert b.get("rd_valid_q") == (1 << 2) | (1 << 3)
    await b.tick()
    assert b.get("o_read_valid")
    assert (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error")) == (
        3,
        b.word(addresses[1]),
        0,
    )
    assert not b.get("installed_q") >> b.requests[1][0] & 1
    await b.tick(40)
    await b.send_grant(0)
    await b.tick(40)
    if blocked:
        assert not b.responses
        assert b.get("o_read_valid")
        assert (b.get("o_read_id"), b.get("o_read_data")) == (3, b.word(addresses[1]))
        await b.set(i_read_ready=1)
        await b.tick(40)
    assert b.responses == [(3, b.word(addresses[1]), 0), (2, b.word(addresses[0]), 0)]
    await b.release(1)
    await b.release(0)
    assert not b.get("o_fatal")


@cocotb.test()
async def queued_load_grants_preserve_responses_after_probe(dut: Any) -> None:
    """Drain two grants queued behind a probe without duplicating either load."""
    b = StreamPrivate(dut)
    if b.endpoints < 3:
        return
    await b.reset()
    addresses = (0x80006008, 0x80006258)
    await b.set(i_read_ready=1)
    for slot, address in enumerate(addresses):
        await b.issue(slot, address)
        await b.requests_at_least(slot + 1)
    await b.probe(0x80008000)
    await b.send_grant(0)
    await b.send_grant(1)
    assert not b.responses
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Queued grants did not enter local service")
    assert b.get("ep_grant_valid").bit_count() == 2
    first_ep = b.get("grant_pick")
    first = next(i for i, (ep, _) in enumerate(b.requests) if ep == first_ep)
    await b.tick()
    assert not b.get("o_read_valid")
    await b.tick()
    assert b.get("o_read_valid")
    assert (b.get("o_read_id"), b.get("o_read_data"), b.get("o_read_error")) == (
        first,
        b.word(addresses[first]),
        0,
    )
    await b.tick(80)
    assert sorted(b.responses) == [
        (slot, b.word(address), 0) for slot, address in enumerate(addresses)
    ]
    await b.release(0)
    await b.release(1)
    assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(replace=[False, True])
async def hit_port_retries_a_load_refused_by_a_grant(dut: Any, replace: bool) -> None:
    """Retry a bank collision, give new reads priority, and answer every load once."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    resident = 0x80006000
    missed = resident + 96
    await b.issue(0, resident)
    await b.drain(1)
    b.responses.clear()
    await b.issue(1, missed)
    await b.requests_at_least(2)
    await b.send_grant(1)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Grant did not enter local service")
    await b.issue(2, resident)
    assert b.get("phase_q") == 2 and b.get("operation_q") == 2
    assert b.get("path_offer") and not b.get("path_ready")
    if replace:
        await b.set(i_read_valid=1, i_read_id=3, i_address=resident + 8)
    await b.tick()
    await b.set(i_read_valid=0)
    assert b.get("path_req_q") and b.get("path_take")
    assert b.get("path_id_q") == (3 if replace else 2)
    assert b.get("path_addr_q") == resident + (8 if replace else 0)
    await b.tick(60)
    expected = [(1, b.word(missed), 0), (2, b.word(resident), 0)]
    if replace:
        expected.append((3, b.word(resident + 8), 0))
    assert sorted(b.responses) == expected
    await b.release(1)
    assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(same_sector=[False, True])
async def hit_port_retry_respects_a_read_lookup(dut: Any, same_sector: bool) -> None:
    """Drop a refused hit-port offer during a read lookup and answer via the controller."""
    b = StreamPrivate(dut)
    await b.reset()
    base = 0x80006000
    other = base + 96
    for address in (base, other):
        await b.issue(0, address)
        await b.drain(1)
        b.responses.clear()
    await b.issue(1, base, kind=1)
    for _ in range(40):
        if b.get("phase_q") == 1 and b.get("operation_q") == 0:
            break
        await b.tick()
    else:
        raise AssertionError("The read did not enter its lookup")
    address = base + 8 if same_sector else other
    await b.issue(2, address)
    assert b.get("phase_q") == 2 and b.get("operation_q") == 0
    assert b.get("path_offer") and not b.get("path_ready")
    await b.tick()
    assert not b.get("path_req_q")
    await b.drain(2)
    await b.tick(40)
    assert sorted(b.responses) == [(1, b.word(base), 0), (2, b.word(address), 0)]
    assert not b.get("o_fatal")


@cocotb.test()
async def retained_hit_offer_waits_for_unallocated_zero_twin(dut: Any) -> None:
    """Exclude a refused upper-sector load when the next write creates its twin."""
    b = StreamPrivate(dut)
    if b.endpoints < 2:
        return
    await b.reset()
    block = 0x80006000
    upper, missed = block + 32, block + 128
    await b.issue(0, upper)
    await b.drain(1)
    b.responses.clear()
    await b.issue(1, missed)
    await b.requests_at_least(2)
    await b.send_grant(1)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Grant did not enter local service")
    await b.issue(2, upper)
    assert b.get("phase_q") == 2 and b.get("operation_q") == 2
    assert b.get("path_offer") and not b.get("path_ready")
    assert b.get("o_store_ready") and not b.get("store_count")
    await b.set(i_address=block, i_write_mask=255, i_write_zero=1, i_write_data=0)
    assert b.get("store_push")
    await b.tick()
    await b.set(i_write_mask=0, i_write_zero=0)
    assert b.get("path_req_q") and b.get("path_addr_q") == upper
    assert b.get("store_twin_pending") and b.get("store_twin_addr") == upper
    # Only the lower record exists: the allocated-record checks cannot block
    # this retry. The ready bank would otherwise accept it on this edge.
    assert b.get("store_count") == 1
    assert b.get("path_ready") and b.get("path_blocked")
    assert not b.get("path_take")
    await b.tick()
    assert not b.get("path_req_q")
    assert b.get("store_count") == 2 and not b.get("store_twin_pending")
    assert not any(slot == 2 for slot, _, _ in b.responses)
    assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(other_kind=["store", "prefetch"])
async def demand_grant_bypasses_beside_non_demand_grant(
    dut: Any, other_kind: str
) -> None:
    """Keep demand bypass eligible beside a queued store or unattached prefetch."""
    b = StreamPrivate(dut)
    if b.endpoints < 8:
        return
    await b.reset()
    await b.set(i_read_ready=1)
    base, demand = 0x80006000, 0x80008008
    if other_kind == "store":
        await b.set(i_address=base, i_write_mask=255, i_write_data=123)
        await b.tick()
        await b.set(i_write_mask=0)
        await b.requests_at_least(1)
        other = 0
        assert b.get("ep_store") & (1 << b.requests[other][0])
    else:
        for slot in range(3):
            await b.issue(slot, base + 32 * slot)
        await b.requests_at_least(5)
        for index in range(3):
            await b.grant(index)
            await b.release(index)
        await b.tick(20)
        other = next(
            i
            for i, (ep, _) in enumerate(b.requests)
            if b.get("ld_prefetch_q") & (1 << ep)
        )
        assert not b.get("rd_valid_q")
    b.responses.clear()
    load = len(b.requests)
    await b.issue(3, demand)
    await b.requests_at_least(load + 1)
    load_ep, other_ep = b.requests[load][0], b.requests[other][0]
    await b.probe(0x8000A000)
    await b.send_grant(other)
    await b.send_grant(load)
    assert b.get("ep_grant_valid") & ((1 << load_ep) | (1 << other_ep)) == (
        (1 << load_ep) | (1 << other_ep)
    )
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    for _ in range(50):
        if b.get("grant_valid") and b.get("grant_accept"):
            break
        await b.tick()
    else:
        raise AssertionError("Queued demand did not enter service")
    assert b.get("grant_pick") == load_ep and b.get("grant_bypass")
    assert b.get("ep_grant_valid") & (1 << other_ep)
    await b.tick()
    assert b.get("o_read_valid") and b.get("o_read_id") == 3
    assert b.get("o_read_data") == b.word(demand)
    assert not b.get("installed_q") & (1 << load_ep)
    await b.tick(80)
    assert b.responses == [(3, b.word(demand), 0)]
    await b.release(load)
    await b.release(other)
    assert not b.get("o_fatal")


@cocotb.test()
async def multiple_borrowed_stores_and_head_borrow(dut: Any) -> None:
    """Overlap up to three borrowed stores and borrow a head store while ep 0 awaits U."""
    b = AttachedMemory(dut)
    if b.endpoints < 5:
        return
    await b.reset()

    a0 = 0x80034000
    a1 = 0x800340A0
    a2 = 0x80034140
    a3 = 0x800341E0
    load_addr = 0x8005C000

    # Acquire head store on endpoint 0 and lookahead store on endpoint 1.
    await b.store(a0, 0x0102030405060708)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0
    await b.store(a1, 0x1112131415161718)
    await b.requests_at_least(2)
    ep1 = b.requests[1][0]
    assert ep1 > 0 and ((b.get("ld_store_q") >> ep1) & 1)

    # Install endpoint 0 and hold it awaiting U while endpoint 1 promotes to head.
    await b.send_grant(0)
    for _ in range(200):
        if b.get("o_c_valid") & 1:
            break
        await b.tick()
    assert b.get("o_c_valid") & 1
    await b.accept_completion(0)
    assert b.get("live") & 1

    # Lookahead acquires a second borrowed store while ep 0 awaits U and ep 1 is head.
    await b.store(a2, 0x2122232425262728)
    await b.requests_at_least(3)
    ep2 = b.requests[2][0]
    assert ep2 > 0 and ep2 != ep1 and ((b.get("ld_store_q") >> ep2) & 1)

    # Install both borrowed stores and hold them awaiting U alongside endpoint 0.
    for idx, ep in ((1, ep1), (2, ep2)):
        await b.send_grant(idx)
        for _ in range(200):
            if (b.get("o_c_valid") >> ep) & 1:
                break
            await b.tick()
        assert (b.get("o_c_valid") >> ep) & 1
        await b.accept_completion(idx)
    assert (
        (b.get("live") & 1)
        and ((b.get("live") >> ep1) & 1)
        and ((b.get("live") >> ep2) & 1)
    )

    # With endpoint 0 still awaiting U, the next head store borrows a third nonzero endpoint.
    await b.store(a3, 0x3132333435363738)
    await b.requests_at_least(4)
    ep3 = b.requests[3][0]
    assert ep3 > 0 and ep3 not in (ep1, ep2) and ((b.get("ld_store_q") >> ep3) & 1)

    # A demand load can still acquire a free nonzero endpoint alongside three borrowed stores.
    await b.issue(0, load_addr)
    await b.requests_at_least(5)
    load_ep = b.requests[4][0]
    assert load_ep > 0 and load_ep not in (ep1, ep2, ep3)

    await b.send_grant(3)
    await b.send_grant(4)
    for idx in (0, 1, 2):
        await b.release(idx)
    for idx in (3, 4):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def waiting_load_miss_precedes_lookahead_beside_borrowed_store(dut: Any) -> None:
    """Give a freed endpoint to a waiting load miss, not look-ahead, while a borrowed store is live."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    first = 0x80038000
    borrowed = 0x800380A0
    head = 0x80038140
    younger = 0x800381E0
    loads = [0x80039020, 0x8003A0C0, 0x8003B160, 0x8003C000, 0x8003D0A0, 0x8003E140]
    loads = loads[: b.endpoints - 2]
    waiting = 0x8003F0E0

    # A head store on endpoint 0, then a look-ahead store on a borrowed endpoint.
    await b.store(first, 0x0102030405060708)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0
    await b.store(borrowed, 0x1112131415161718)
    await b.requests_at_least(2)
    borrowed_ep = b.requests[1][0]
    assert borrowed_ep > 0 and (b.get("ld_store_q") >> borrowed_ep) & 1

    # Complete the first store. The borrowed store becomes the head, installs
    # and holds its endpoint awaiting U: it stays live, but it no longer counts
    # as an uninstalled borrowed store.
    await b.send_grant(0)
    await b.complete(0)
    await b.send_grant(1)
    for _ in range(200):
        if (b.get("o_c_valid") >> borrowed_ep) & 1:
            break
        await b.tick()
    await b.accept_completion(1)

    # Load misses take every other nonzero endpoint and a new head store takes
    # endpoint 0, so the next load miss waits for an endpoint.
    for slot, address in enumerate(loads):
        await b.issue(slot, address)
        await b.requests_at_least(3 + slot)
    await b.store(head, 0x2122232425262728)
    await b.requests_at_least(len(loads) + 3)
    assert b.requests[len(loads) + 2][0] == 0
    assert b.get("live") == (1 << b.endpoints) - 1
    await b.issue(len(loads), waiting)
    await b.tick(20)
    assert b.get("rd_miss_waiting_q")
    await b.store(younger, 0x3132333435363738)
    await b.tick(20)
    assert len(b.requests) == len(loads) + 3

    # Free one load endpoint. The waiting miss takes it ahead of the younger
    # store's look-ahead acquisition.
    await b.send_grant(2)
    await b.complete(2)
    await b.requests_at_least(len(loads) + 4)
    ep, request = b.requests[len(loads) + 3]
    assert request[2] == waiting & ~31, b.requests[len(loads) + 3 :]
    assert not (b.get("ld_store_q") >> ep) & 1

    # With no load miss waiting, look-ahead takes the next free endpoint.
    await b.send_grant(3)
    await b.complete(3)
    await b.requests_at_least(len(loads) + 5)
    ep, request = b.requests[len(loads) + 4]
    assert request[2] == younger & ~31 and ep > 0
    assert (b.get("ld_store_q") >> ep) & 1

    # The released loads and the waiting load return their memory values.
    await b.send_grant(len(loads) + 3)
    await b.complete(len(loads) + 3)
    await b.set(i_read_ready=1)
    for _ in range(100):
        if not {0, 1, len(loads)} & set(b.expected):
            break
        await b.tick()
    assert not {0, 1, len(loads)} & set(b.expected), b.expected
    assert not b.get("o_fatal")


@cocotb.test()
async def fresh_load_miss_keeps_allocation_beside_borrowed_store(dut: Any) -> None:
    """Let a fresh load miss allocate, not yield to look-ahead, while a borrowed store is live."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    first = 0x80040000
    borrowed = 0x800400A0
    head = 0x80040140
    younger = 0x800401E0
    loads = [0x80041020, 0x800420C0, 0x80043160, 0x80044000, 0x800450A0, 0x80046140]
    loads = loads[: b.endpoints - 2]
    fresh = 0x800470E0

    # As in the waiting-miss case, the borrowed store installs and holds its
    # endpoint awaiting U, load misses take every other nonzero endpoint and a
    # new head store takes endpoint 0.
    await b.store(first, 0x0102030405060708)
    await b.requests_at_least(1)
    assert b.requests[0][0] == 0
    await b.store(borrowed, 0x1112131415161718)
    await b.requests_at_least(2)
    borrowed_ep = b.requests[1][0]
    assert borrowed_ep > 0 and (b.get("ld_store_q") >> borrowed_ep) & 1
    await b.send_grant(0)
    await b.complete(0)
    await b.send_grant(1)
    for _ in range(200):
        if (b.get("o_c_valid") >> borrowed_ep) & 1:
            break
        await b.tick()
    await b.accept_completion(1)
    for slot, address in enumerate(loads):
        await b.issue(slot, address)
        await b.requests_at_least(3 + slot)
    await b.store(head, 0x2122232425262728)
    await b.requests_at_least(len(loads) + 3)
    assert b.requests[len(loads) + 2][0] == 0
    assert b.get("live") == (1 << b.endpoints) - 1

    # The first load installs and waits for U. The younger store waits for an
    # endpoint to look ahead, no load miss waits, and the last allocation, a
    # load's, left the allocation turn with look-ahead.
    load_ep = b.requests[2][0]
    await b.send_grant(2)
    for _ in range(200):
        if (b.get("o_c_valid") >> load_ep) & 1:
            break
        await b.tick()
    await b.accept_completion(2)
    await b.store(younger, 0x3132333435363738)
    await b.tick(20)
    assert len(b.requests) == len(loads) + 3
    assert not b.get("rd_miss_waiting_q") and not b.get("look_read_turn_q")

    # A fresh load starts its lookup, and U frees the first load's endpoint
    # during it. At the miss the endpoint is free and look-ahead could take
    # it: only the live borrowed store keeps the load from yielding.
    await b.issue(len(loads), fresh)
    for _ in range(50):
        if b.get("phase_q") == 1 and b.get("operation_q") == 0:  # Lookup, ReadOp
            break
        await b.tick()
    else:
        raise AssertionError("The fresh load did not look up")
    await b.release(2)
    for _ in range(50):
        if (
            b.get("phase_q") == 2  # LookupWait
            and b.get("array_valid")
            and b.get("operation_q") == 0
        ):
            break
        await b.tick()
    else:
        raise AssertionError("No lookup response for the fresh load")
    assert b.get("look_available") and b.get("borrowed_any_q")
    assert not b.get("borrowed_load_wait_q") and not b.get("rd_miss_waiting_q")
    assert not b.get("look_read_turn_q")
    await b.requests_at_least(len(loads) + 4)
    ep, request = b.requests[len(loads) + 3]
    assert request[2] == fresh & ~31, b.requests[len(loads) + 3 :]
    assert not (b.get("ld_store_q") >> ep) & 1

    # Once the fresh load's endpoint frees, look-ahead takes it.
    await b.send_grant(len(loads) + 3)
    await b.complete(len(loads) + 3)
    await b.requests_at_least(len(loads) + 5)
    ep, request = b.requests[len(loads) + 4]
    assert request[2] == younger & ~31 and ep > 0
    assert (b.get("ld_store_q") >> ep) & 1

    # The released load and the fresh load return their memory values.
    await b.set(i_read_ready=1)
    for _ in range(100):
        if not {0, len(loads)} & set(b.expected):
            break
        await b.tick()
    assert not {0, len(loads)} & set(b.expected), b.expected
    assert not b.get("o_fatal")


@cocotb.test()
async def promoted_grant_consumes_waiting_read_turn(dut: Any) -> None:
    """Verify a promoted speculative grant consumes a pending read turn ahead of a store grant."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    base = 0x80030020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()
    await b.issue(2, base + 64)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert (b.get("ld_pf_attached_q") >> pf_ep) & 1

    # Allocate the other load before the store so the store lookup leaves
    # store_read_turn_q set without forcing internal state.
    other_start = len(b.requests)
    await b.issue(4, 0x80054000)
    other_idx = await b.request_for(0x80054000, start=other_start)
    other_ep = b.requests[other_idx][0]
    store_start = len(b.requests)
    await b.store(0x80050000, 0x135724689ABCDEF0)
    store_idx = await b.request_for(0x80050000, start=store_start)
    store_ep = b.requests[store_idx][0]
    assert len({pf_ep, other_ep, store_ep}) == 3
    if b.endpoints == 4:
        assert (pf_ep, store_ep, other_ep) == (3, 0, 1)
    assert b.get("store_read_turn_q")

    await _hold_on_probe(b, 0x80058000)
    await b.send_grant(store_idx)
    await b.send_grant(pf_idx)
    await b.tick(2)
    assert b.get("store_read_turn_q") and b.get("read_waiting_q")
    await b.set(i_r_ready=1)
    order: list[int] = []
    other_granted = False
    saw_attached_service = False
    cleared_turn_on_attached = False
    for _ in range(160):
        if b.get("grant_attached_service"):
            assert b.get("grant_ep_q") == pf_ep
            assert not b.get("read_fill")
            saw_attached_service = True
        if b.get("grant_valid") and b.get("grant_accept"):
            order.append(b.get("grant_pick"))
            if len(order) == 3:
                break
        if order and not other_granted and b.get("phase_q") != 0:
            await b.send_grant(other_idx)
            other_granted = True
            continue
        await b.tick()
        if saw_attached_service and not cleared_turn_on_attached:
            assert not b.get("store_read_turn_q")
            cleared_turn_on_attached = True
    assert saw_attached_service and cleared_turn_on_attached
    assert order == [pf_ep, store_ep, other_ep], (
        f"Promoted demand must consume the pending read turn: {order}; "
        f"expected {[pf_ep, store_ep, other_ep]}"
    )
    if b.endpoints == 4:
        assert order == [3, 0, 1]
    assert b.grant_answers & (1 << 2)
    for idx in (pf_idx, store_idx, other_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def promoted_grant_keeps_read_debt_without_waiting_store_grant(dut: Any) -> None:
    """Keep read debt and store turn intact when no head store grant is waiting."""
    for attached in (True, False):
        b = AttachedMemory(dut)
        if b.endpoints < 4:
            return
        await b.reset()
        store_a, store_b, hot = 0x80050000, 0x80050020, 0x80050040
        probe_addr = 0x80058000
        # Warm store_a, store_b and hot as Modified sectors in separate sets.
        for addr, val in (
            (store_a, 0xA0A0A0A0A0A0A0A0),
            (store_b, 0xB0B0B0B0B0B0B0B0),
            (hot, 0xC0C0C0C0C0C0C0C0),
        ):
            req_idx = len(b.requests)
            await b.store(addr, val)
            await b.requests_at_least(req_idx + 1)
            await b.send_grant(req_idx)
            await b.complete(req_idx)

        # Train the stream prefetcher to launch a speculative endpoint for base + 64.
        base = 0x80030020
        await b.seed_before(base)
        await b.issue(0, base)
        await b.issue(1, base + 32)
        await b.requests_at_least(3)
        pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
        pf_ep = b.requests[pf_idx][0]
        assert (b.get("ld_prefetch_q") >> pf_ep) & 1
        for idx in range(len(b.requests)):
            if idx != pf_idx:
                await b.send_grant(idx)
                await b.complete(idx)
        await b.set(i_read_ready=1)
        for _ in range(40):
            if 0 not in b.expected and 1 not in b.expected:
                break
            await b.tick()
        if attached:
            await b.issue(2, base + 64)
            await b.attached(1 << 2, pf_ep, merged=False)
            assert (b.get("ld_pf_attached_q") >> pf_ep) & 1
        else:
            assert not ((b.get("ld_pf_attached_q") >> pf_ep) & 1)

        # Hold on a probe while queueing two resident stores and a queued read.
        await _hold_on_probe(b, probe_addr)
        await b.store(store_a, 0x1111222233334444)
        await b.store(store_b, 0x5555666677778888)
        await b.issue(3, hot)
        await b.tick(4)
        assert b.get("rd_candidate") and not b.get("store_read_turn_q")

        # Release the probe so store_a enters StoreOp first.
        await b.set(i_r_ready=1)
        for _ in range(60):
            if b.get("phase_q") == 1 and b.get("operation_q") == 1:
                break
            await b.tick()
        else:
            raise AssertionError("store_a did not enter StoreOp")
        assert b.get("lookup_addr_q") == store_a
        await b.set(i_r_ready=0)

        # Deliver the speculative grant while store_a installs so pf_ep runs
        # next while read_owed_q and rd_candidate are high and no head store
        # grant is waiting. Neither attached nor unattached prefetch clears
        # store_read_turn_q or read_owed_q, so hot beats store_b in both cases.
        await b.send_grant(pf_idx)
        saw_grant = False
        saw_attached_service = False
        hot_before_second_store = None
        hot_done = False
        second_store_done = False
        for _ in range(200):
            op = b.get("operation_q")
            phase = b.get("phase_q")
            if op == 2 and phase in (1, 2) and not saw_grant:
                assert b.get("grant_ep_q") == pf_ep
                assert b.get("read_owed_q") and b.get("rd_candidate")
                assert not b.get("store_grant_head_waiting")
                saw_grant = True
            if b.get("grant_attached_service"):
                assert attached
                assert not b.get("read_fill")
                saw_attached_service = True
            if phase == 1 and op == 1 and b.get("lookup_addr_q") == store_b:
                if hot_before_second_store is None:
                    hot_before_second_store = hot_done
                second_store_done = True
            if b.get("completed_read_selection") and op == 0:
                hot_done = True
            attached_edge = bool(b.get("grant_attached_service"))
            await b.tick()
            if attached_edge:
                assert b.get("read_owed_q") and b.get("store_read_turn_q")
            if saw_grant and op == 2 and phase == 6 and b.get("rd_candidate"):
                assert b.get("read_owed_q") and b.get("store_read_turn_q")
            if hot_done and second_store_done and not b.get("o_pending_store"):
                break
        else:
            raise AssertionError(
                f"Did not complete for attached={attached}: "
                f"saw_grant={saw_grant} hot_done={hot_done} "
                f"second_store_done={second_store_done}"
            )
        assert saw_grant and hot_done and second_store_done
        assert saw_attached_service == attached
        assert hot_before_second_store is True, (
            f"attached={attached}: queued read must beat store_b without a waiting store grant"
        )
        await b.complete(pf_idx)
        await b.checked()
        assert not b.get("o_fatal")


@cocotb.test()
async def promoted_grant_beside_unpromoted_grant_keeps_read_debt(dut: Any) -> None:
    """Keep the read turn when a promoted grant runs beside an unpromoted speculative grant."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    store_a, store_b, hot = 0x80050000, 0x80050020, 0x80050040
    probe_addr = 0x80058000
    for addr, val in (
        (store_a, 0xA0A0A0A0A0A0A0A0),
        (store_b, 0xB0B0B0B0B0B0B0B0),
        (hot, 0xC0C0C0C0C0C0C0C0),
    ):
        req_idx = len(b.requests)
        await b.store(addr, val)
        await b.requests_at_least(req_idx + 1)
        await b.send_grant(req_idx)
        await b.complete(req_idx)

    base = 0x80030020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()
    await b.issue(2, base + 64)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert (b.get("ld_pf_attached_q") >> pf_ep) & 1

    # Keep the stream's next speculative acquisition unattached.
    lp_idx = None
    for _ in range(300):
        found = [i for i, (_, req) in enumerate(b.requests) if req[2] == base + 96]
        if found:
            lp_idx = found[0]
            break
        await b.tick()
    assert lp_idx is not None, [hex(req[2]) for _, req in b.requests]
    lp_ep = b.requests[lp_idx][0]
    assert (b.get("ld_prefetch_q") >> lp_ep) & 1
    assert not ((b.get("ld_pf_attached_q") >> lp_ep) & 1)

    # Hold on a probe while queueing two resident stores and a queued read.
    await _hold_on_probe(b, probe_addr)
    await b.store(store_a, 0x1111222233334444)
    await b.store(store_b, 0x5555666677778888)
    await b.issue(3, hot)
    await b.tick(4)
    assert b.get("rd_candidate") and not b.get("store_read_turn_q")

    # Release the probe so store_a enters StoreOp first and leaves read debt.
    await b.set(i_r_ready=1)
    for _ in range(60):
        if b.get("phase_q") == 1 and b.get("operation_q") == 1:
            break
        await b.tick()
    else:
        raise AssertionError("store_a did not enter StoreOp")
    assert b.get("lookup_addr_q") == store_a
    await b.set(i_r_ready=0)

    # Deliver the promoted grant, then the unpromoted grant on the edge that
    # accepts the promoted one, so load_grant_eligible is high during its service.
    await b.send_grant(pf_idx)
    lp_sent = False
    saw_service = False
    hot_done = False
    second_store_done = False
    hot_before_second_store = None
    for _ in range(300):
        op = b.get("operation_q")
        phase = b.get("phase_q")
        if b.get("grant_valid") and b.get("grant_accept"):
            if b.get("grant_pick") == pf_ep and not lp_sent:
                await b.send_grant(lp_idx)
                lp_sent = True
                continue
        if b.get("grant_attached_service"):
            assert b.get("grant_ep_q") == pf_ep
            assert b.get("load_grant_eligible") and b.get("rd_candidate")
            assert not b.get("store_grant_head_waiting")
            assert b.get("read_owed_q") and b.get("store_read_turn_q")
            saw_service = True
        if phase == 1 and op == 1 and b.get("lookup_addr_q") == store_b:
            if hot_before_second_store is None:
                hot_before_second_store = hot_done
            second_store_done = True
        if b.get("completed_read_selection") and op == 0:
            hot_done = True
        attached_edge = bool(b.get("grant_attached_service"))
        await b.tick()
        if attached_edge:
            assert b.get("read_owed_q") and b.get("store_read_turn_q")
        if hot_done and second_store_done and not b.get("o_pending_store"):
            break
    else:
        raise AssertionError(
            f"Did not complete: saw_service={saw_service} lp_sent={lp_sent} "
            f"hot_done={hot_done} second_store_done={second_store_done}"
        )
    assert saw_service and lp_sent and hot_done and second_store_done
    assert hot_before_second_store is True, "queued read must beat store_b"
    for idx in (pf_idx, lp_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def promoted_grant_preserves_queued_read_without_competing_load_grant(
    dut: Any,
) -> None:
    """Preserve a queued read lookup ahead of a waiting store grant when no other load grant waits."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    hot = 0x80050040
    # Warm hot so its queued read completes on its lookup without acquiring.
    hot_req = len(b.requests)
    await b.store(hot, 0xD0D0D0D0D0D0D0D0)
    await b.requests_at_least(hot_req + 1)
    await b.send_grant(hot_req)
    await b.complete(hot_req)

    base = 0x80030020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()
    await b.issue(2, base + 64)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert (b.get("ld_pf_attached_q") >> pf_ep) & 1

    store_start = len(b.requests)
    await b.store(0x80050000, 0x135724689ABCDEF0)
    store_idx = await b.request_for(0x80050000, start=store_start)
    store_ep = b.requests[store_idx][0]
    assert b.get("store_read_turn_q")

    # Hold on a probe while delivering both the waiting head store grant and
    # the promoted speculative grant alongside a queued read candidate (and no
    # other load grant). The promoted grant leaves store_read_turn_q set so hot
    # runs before the store grant.
    await _hold_on_probe(b, 0x80058000)
    await b.send_grant(store_idx)
    await b.send_grant(pf_idx)
    await b.issue(3, hot)
    await b.tick(2)
    assert b.get("store_read_turn_q") and b.get("rd_candidate")
    await b.set(i_r_ready=1)
    saw_attached_service = False
    hot_before_store_grant = None
    hot_done = False
    store_grant_seen = False
    for _ in range(160):
        op = b.get("operation_q")
        if b.get("grant_attached_service"):
            assert b.get("grant_ep_q") == pf_ep
            assert b.get("store_grant_head_waiting")
            assert b.get("rd_candidate") and not b.get("load_grant_eligible")
            saw_attached_service = True
        if (
            b.get("grant_valid")
            and b.get("grant_accept")
            and b.get("grant_pick") == store_ep
        ):
            if hot_before_store_grant is None:
                hot_before_store_grant = hot_done
            store_grant_seen = True
        if b.get("completed_read_selection") and op == 0:
            hot_done = True
        attached_edge = bool(b.get("grant_attached_service"))
        await b.tick()
        if attached_edge:
            assert b.get("store_read_turn_q")
        if hot_done and store_grant_seen and not b.get("o_pending_store"):
            break
    else:
        raise AssertionError(
            f"Did not complete: saw_attached={saw_attached_service} "
            f"hot_done={hot_done} store_grant_seen={store_grant_seen}"
        )
    assert saw_attached_service and hot_done and store_grant_seen
    assert hot_before_store_grant is True, (
        "Queued read candidate must keep its turn ahead of the waiting store grant "
        "when no other load grant competes"
    )
    for idx in (pf_idx, store_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def promoted_grant_releases_store_grant_ahead_of_competing_load_with_queued_read(
    dut: Any,
) -> None:
    """Release a waiting store grant ahead of a competing load grant even when a read candidate waits."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    hot = 0x80050040
    hot_req = len(b.requests)
    await b.store(hot, 0xE0E0E0E0E0E0E0E0)
    await b.requests_at_least(hot_req + 1)
    await b.send_grant(hot_req)
    await b.complete(hot_req)

    # Train the stream prefetcher so pf_ep holds base+64 with an attached load,
    # while other_ep and store_ep wait for their grants.
    base = 0x80030020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()
    await b.issue(2, base + 64)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert (b.get("ld_pf_attached_q") >> pf_ep) & 1

    other_start = len(b.requests)
    await b.issue(4, 0x80054000)
    other_idx = await b.request_for(0x80054000, start=other_start)
    other_ep = b.requests[other_idx][0]
    store_start = len(b.requests)
    await b.store(0x80050000, 0x135724689ABCDEF0)
    store_idx = await b.request_for(0x80050000, start=store_start)
    store_ep = b.requests[store_idx][0]
    assert b.get("store_read_turn_q")

    # Hold on a probe while delivering store_ep and pf_ep grants alongside a
    # queued read candidate (hot). Deliver other_ep's grant on the exact Idle
    # edge that launches pf_ep into LookupWait, so load_grant_eligible is high
    # on pf_ep's grant_attached_service cycle even while rd_candidate is high.
    await _hold_on_probe(b, 0x80058000)
    await b.send_grant(store_idx)
    await b.send_grant(pf_idx)
    await b.issue(5, hot)
    await b.tick(2)
    assert b.get("store_read_turn_q") and b.get("rd_candidate")
    await b.set(i_r_ready=1)
    order: list[int] = []
    other_granted = False
    saw_attached_service = False
    cleared_turn = False
    for _ in range(160):
        if b.get("grant_attached_service"):
            assert b.get("grant_ep_q") == pf_ep
            assert b.get("store_grant_head_waiting")
            assert b.get("load_grant_eligible") and b.get("rd_candidate")
            saw_attached_service = True
        if b.get("grant_valid") and b.get("grant_accept"):
            pick = b.get("grant_pick")
            order.append(pick)
            if len(order) == 3:
                break
            if pick == pf_ep and not other_granted:
                await b.send_grant(other_idx)
                other_granted = True
                continue
        attached_edge = bool(b.get("grant_attached_service"))
        await b.tick()
        if attached_edge:
            assert not b.get("store_read_turn_q")
            cleared_turn = True
    assert saw_attached_service and cleared_turn
    assert order == [pf_ep, store_ep, other_ep], (
        f"Expected {[pf_ep, store_ep, other_ep]} with competing load grant and "
        f"queued read, got {order}"
    )
    if b.endpoints == 4:
        assert order == [3, 0, 1]
    for idx in (pf_idx, store_idx, other_idx):
        await b.complete(idx)
    await b.checked()
    assert not b.get("o_fatal")


@cocotb.test()
async def lr_attached_prefetch_keeps_read_debt_and_store_turn(dut: Any) -> None:
    """Verify an LR attached to a speculative endpoint does not promote it or clear read debt."""
    b = AttachedMemory(dut)
    if b.endpoints < 4:
        return
    await b.reset()
    store_a, store_b, hot = 0x80050000, 0x80050020, 0x80050040
    probe_addr = 0x80058000
    for addr, val in (
        (store_a, 0xA1A1A1A1A1A1A1A1),
        (store_b, 0xB1B1B1B1B1B1B1B1),
        (hot, 0xC1C1C1C1C1C1C1C1),
    ):
        req_idx = len(b.requests)
        await b.store(addr, val)
        await b.requests_at_least(req_idx + 1)
        await b.send_grant(req_idx)
        await b.complete(req_idx)

    base = 0x80030020
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf_idx = next(i for i, (_, req) in enumerate(b.requests) if req[2] == base + 64)
    pf_ep = b.requests[pf_idx][0]
    assert (b.get("ld_prefetch_q") >> pf_ep) & 1
    for idx in range(len(b.requests)):
        if idx != pf_idx:
            await b.send_grant(idx)
            await b.complete(idx)
    await b.set(i_read_ready=1)
    for _ in range(40):
        if 0 not in b.expected and 1 not in b.expected:
            break
        await b.tick()

    # Attach a ReadLR (kind=1) to the speculative endpoint. It waits for
    # installation without receiving grant_attached service or setting
    # ld_pf_attached_q.
    await b.issue(2, base + 64, kind=1)
    await b.attached(1 << 2, pf_ep, merged=False)
    assert not ((b.get("ld_pf_attached_q") >> pf_ep) & 1)

    await _hold_on_probe(b, probe_addr)
    await b.store(store_a, 0x123456789ABCDEF0)
    await b.store(store_b, 0xFEDCBA9876543210)
    await b.issue(3, hot)
    await b.tick(4)
    assert b.get("rd_candidate") and not b.get("store_read_turn_q")

    await b.set(i_r_ready=1)
    for _ in range(60):
        if b.get("phase_q") == 1 and b.get("operation_q") == 1:
            break
        await b.tick()
    else:
        raise AssertionError("store_a did not enter StoreOp")
    assert b.get("lookup_addr_q") == store_a
    await b.set(i_r_ready=0)

    await b.send_grant(pf_idx)
    saw_grant = False
    read_before_second_store = None
    read_done = False
    second_store_done = False
    for _ in range(200):
        op = b.get("operation_q")
        phase = b.get("phase_q")
        if op == 2 and phase in (1, 2) and not saw_grant:
            assert b.get("grant_ep_q") == pf_ep
            assert b.get("read_owed_q") and b.get("rd_candidate")
            saw_grant = True
        assert not b.get("grant_attached_service")
        if phase == 1 and op == 1 and b.get("lookup_addr_q") == store_b:
            if read_before_second_store is None:
                read_before_second_store = read_done
            second_store_done = True
        if b.get("completed_read_selection") and op == 0:
            read_done = True
        await b.tick()
        if saw_grant and op == 2 and phase == 6 and b.get("rd_candidate"):
            assert b.get("read_owed_q") and b.get("store_read_turn_q")
        if read_done and second_store_done and not b.get("o_pending_store"):
            break
    else:
        raise AssertionError("LR-attached prefetch read-debt test did not complete")
    assert saw_grant and read_done and second_store_done
    assert read_before_second_store is True
    await b.complete(pf_idx)
    await b.checked()
    assert not b.get("o_fatal")


class Insertion(NamedTuple):
    """Replacement inputs at the accepted GrantOp or TwinOp array update."""

    cycle: int
    way: int
    victim: int | None
    nru: int
    clear: int
    touch: int
    promote: int


class GrantBench(AttachedMemory):
    """Let the test schedule G, R, W and WA while C and U keep moving."""

    def __init__(self, dut: Any) -> None:
        """Start a fresh home, CPU scoreboard and replacement history."""
        super().__init__(dut)
        self.watch = GrantWatch(dut, self.tick)
        self.stride = 32 << len(dut.array.set_q)
        self.hold_wa = False
        self.insertions: dict[int, Insertion] = {}
        self.rows: dict[tuple[int, int], int] = {}
        self.pops: list[tuple[int, int]] = []
        self.combines = 0

    async def reset(self) -> None:
        """Wait for tag initialization, then accept all independent channels."""
        await super().reset()
        await self.watch.until(lambda: bool(self.get("array_ready")), 8192)
        await self.set(i_c_ready=(1 << self.endpoints) - 1, i_read_ready=1, i_w_ready=1)

    async def wait(self, name: str, value: int = 1) -> None:
        """Include pre-edge history for single-signal setup timeouts too."""
        await self.watch.until(lambda: self.get(name) == value)

    async def tick(self, count: int = 1) -> None:
        """Release each completed request and acknowledge only transferred puts."""
        w = self.watch
        for _ in range(count):
            if not self.get("i_rst"):
                ack = not self.hold_wa and len(w.acks) < len(w.puts)
                await self.set(
                    i_wa_valid=int(ack),
                    i_wa=put_ack(self, w.puts[len(w.acks)], False) if ack else 0,
                    i_u_valid=int(bool(w.to_release)),
                    i_u=w.to_release[0] if w.to_release else 0,
                )
                w.sample()
                assert not self.get("prefetch_accept")
                if self.get("o_w_valid") and self.get("i_w_ready"):
                    _, _, _, address, data, _, _ = w.puts[-1]
                    assert data == self.image(address, 32), (
                        f"Wrong PutM at {address:#x}"
                    )
                    self.write(address, data, 0xFFFFFFFF, home=True)
                if self.get("array_update_phase") and self.get("update_ready"):
                    self._insert()
                if self.get("store_pop"):
                    self.pops.append((w.cycle, self.get("pending_addr_q")))
                self.combines += self.get("store_combined")
            await super().tick()

    def _insert(self) -> None:
        """Check the selected victim and image before a checking read can refill."""
        g = self.get
        array = self.dut.array
        assert g("operation_q") in (2, 9) and not g("array_hit")
        address, way = g("update_addr_q"), g("way_q")
        assert g("array_way") == way and g("image_q") == self.image(address, 32)
        key = address % self.stride, way
        victim = self.rows.get(key)
        assert bool(g("array_state")) == (victim is not None)
        if victim is not None:
            assert g("array_addr") == victim
        self.rows[key] = address
        assert not int(array.exclude_q.value)
        assert int(array.insert_lfsr_q.value) & 127
        self.insertions[address] = Insertion(
            self.watch.cycle,
            way,
            victim,
            int(array.select_nru.value),
            int(array.nru_clear.value),
            g("grant_touch_q"),
            int(array.insert_promote.value),
        )

    async def miss(
        self, address: int, *, slot: int = 0, byte: int | None = None
    ) -> int:
        """Start an ordinary miss or a partial store and return its D index."""
        index = len(self.requests)
        if byte is None:
            await self.issue(slot, address)
        else:
            await self.store(address, byte, 1)
        await self.watch.until(lambda: len(self.requests) > index)
        _, request = self.requests[index]
        assert request[0] == int(byte is not None) and request[2] == address
        return index

    async def fill(self, address: int, byte: int | None = None) -> None:
        """Install one independent cold sector and wait for its release."""
        index = await self.miss(address, byte=byte)
        await self.send_grant(index)
        await self.watch.until(lambda: address in self.watch.releases)
        assert not self.insertions[address].promote

    async def hit(self, address: int) -> None:
        """Check a resident word without supplying a refill."""
        count = len(self.requests)
        await self.issue(7, address)
        await self.watch.until(lambda: 7 not in self.expected)
        assert len(self.requests) == count

    async def readback(self, *addresses: int) -> None:
        """Check every word of each installed sector, then watch for duplicates."""
        for address in addresses:
            for offset in range(0, 32, 8):
                await self.hit(address + offset)
        await self.tick(32)
        self.watch.drained()

    async def prime(self, base: int, *, dirty: bool = False, recent: int = 0) -> None:
        """Fill ways in order, then hit just the requested ways."""
        for way in range(4):
            address = base + way * 4096
            await self.fill(address, 0x39 if dirty and way == 0 else None)
            assert self.insertions[address].way == way
        for way in range(4):
            if recent >> way & 1:
                await self.hit(base + way * 4096)
        await self.tick(4)

    async def finish(self) -> None:
        """Drain every channel and catch late or duplicate responses."""
        await self.set(i_w_ready=1, i_r_ready=1)
        self.hold_wa = False
        await self.watch.until(
            lambda: (
                not (
                    self.expected
                    or self.get("live")
                    or self.get("wb_live")
                    or self.get("o_pending_store")
                    or self.get("phase_q")
                )
            ),
            512,
        )
        await self.tick(32)
        self.watch.drained()
        assert len(self.requests) == len(self.watch.grants)
        assert not self.get("rd_valid_q") and not self.get("rd_wait_q")


@cocotb.test(skip=_GRANT_ENDPOINTS != 2)
async def lr_last_put_slot_g_on_lookup(dut: Any) -> None:
    """Hold LR's G and the earlier WA while the ordinary grant seeks service."""
    base = 0x80000000
    for early in (True, False):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        await b.prime(base, dirty=True)
        b.hold_wa = True
        await b.fill(base + 128, 0x5A)
        assert len(w.puts) == 1 and w.puts[0][3] == base and not w.acks
        assert not b.get("live") and not b.get("o_pending_store")
        load = await b.miss(base + 288)
        assert b.requests[load][0] == 1
        await b.issue(1, base + 448, kind=1)
        await w.lr_window(early, lambda: b.send_grant(load))
        await b.tick(12)
        assert base + 288 in b.insertions
        b.hold_wa = False
        await w.until(lambda: len(b.requests) == load + 2)
        ep, req = b.requests[-1]
        assert (ep, req[0], req[2]) == (0, 2, base + 448)
        await b.send_grant(load + 1)
        await b.finish()
        assert w.acks == [base]


@cocotb.test(skip=_GRANT_ENDPOINTS != 2)
async def load_g_on_probe_reply_store_waiting(dut: Any) -> None:
    """Compare the first eligible Idle turn for two consecutive arrival times."""
    store, load = 0x80000000, 0x80000040
    for early in (True, False):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        head = await b.miss(store, byte=0x3C)
        demand = await b.miss(load)
        assert [ep for ep, _ in b.requests] == [0, 1]
        await b.probe(0x80000300)
        await b.send_grant(head)
        if early:
            await b.send_grant(demand)
        assert b.get("o_r_valid")
        await b.set(i_r_ready=1)
        reply = w.cycle + 1
        if early:
            await b.tick()
        else:
            await b.send_grant(demand)
        assert w.replies == [reply] and w.grants[-1] == (reply - int(early), load)
        assert not w.turns and not b.get("wb_live")
        await w.until(lambda: len(w.turns) == 2)
        first = w.turns[0]
        assert first.cycle == reply + 1 and first.pending == 3 and first.head == 1
        assert first.reserved and first.free and not first.store_turn
        order = [t.ep for t in w.turns]
        dut._log.info("G1 at %d, R at %d, order %s", w.grants[-1][0], reply, order)
        await b.finish()
        assert b.installed == 1
        await b.readback(store)
        assert order == [1, 0]


@cocotb.test(skip=_GRANT_ENDPOINTS != 2)
async def credit_return_on_probe_reply(dut: Any) -> None:
    """Return the missing credit on R with the demand grant queued or arriving."""
    base = 0x80000000
    for queued in (True, False):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        await b.prime(base, dirty=True)
        b.hold_wa = True
        await b.fill(base + 128, 0x5A)
        assert len(w.puts) == 1 and not w.acks
        head = await b.miss(base + 32, byte=0x3C)
        demand = await b.miss(base + 64)
        await b.probe(base + 768)
        await b.send_grant(head)
        if queued:
            await b.send_grant(demand)
        assert b.get("wb_reserved_q") and not b.get("wb_free")
        before = len(w.turns)
        b.hold_wa = False
        await b.set(i_r_ready=1)
        if queued:
            await b.tick()
        else:
            await b.send_grant(demand)
        assert w.acks == [base] and w.replies == [w.cycle]
        assert w.grants[-1] == (w.cycle - int(queued), base + 64)
        await b.finish()
        first, second = w.turns[before:]
        assert first.pending == 3 and first.free and first.cycle == w.replies[0] + 1
        assert (first.ep, second.ep) == (1, 0)
        await b.readback(base + 32)


@cocotb.test(skip=_GRANT_ENDPOINTS != 4)
async def prefetch_grant_on_demand_attachment(dut: Any) -> None:
    """Give a prefetch the demand turn when a load attaches on the grant edge."""
    b = AttachedMemory(dut)
    await b.reset()
    base = 0x80000FA0  # Only one speculative sector fits before the page end.
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    pf = next(i for i, (_, r) in enumerate(b.requests) if r[2] == base + 64)
    ep = b.requests[pf][0]
    assert b.get("ld_prefetch_q") & (1 << ep)
    await b.store(0x800020A0, 0x5A, 1)
    await b.requests_at_least(4)
    assert b.requests[3][0] == 0
    await b.issue(2, base + 64)
    await b.wait("phase_q", 1)
    assert b.get("operation_q") == 0
    await b.send_grant(3)
    await b.wait("wait_attach")
    assert b.get("wait_attach_live") and not b.get("ld_pf_attached_q")
    await b.send_grant(pf)
    assert b.get("ld_pf_attached_q") & (1 << ep)
    assert b.get("ep_grant_valid") == (1 | (1 << ep))
    assert b.get("grant_accept") and b.get("grant_pick") == ep
    await b.complete(pf)
    await b.complete(3)
    await b.drain(3)
    await b.checked()
    assert not b.get("live") and not b.get("o_pending_store")


@cocotb.test(skip=_GRANT_ENDPOINTS != 4)
async def borrowed_head_before_unattached_prefetch(dut: Any) -> None:
    """Keep a speculative endpoint below the head out of its open turn."""
    b = AttachedMemory(dut)
    await b.reset()
    base = 0x80000F80  # End the stream after the two speculative sectors.
    await b.seed_before(base)
    await b.issue(0, base)
    await b.issue(1, base + 32)
    await b.requests_at_least(3)
    # Free endpoint 2 for the second prefetch, then 3 for the borrower.
    await b.grant(1)
    await b.release(1)
    await b.requests_at_least(4)
    assert [ep for ep, _ in b.requests] == [1, 2, 3, 2]
    assert b.get("ld_prefetch_q") == 12
    await b.grant(2)
    await b.release(2)
    await b.set(i_read_ready=1)
    await b.store(0x80002000, 0x3C, 1)
    await b.store(0x800020A0, 0x5A, 1)
    await b.requests_at_least(6)
    assert [ep for ep, _ in b.requests[4:]] == [0, 3]
    for index in (4, 0):
        await b.grant(index)
        await b.release(index)
    await _hold_on_probe(b, 0x80006000)
    await b.send_grant(3)
    await b.send_grant(5)
    await b.tick()
    assert b.get("ep_grant_valid") == 12 and b.get("store_grant_head_q") == 8
    assert not b.get("ld_pf_attached_q") and not b.get("grant_store_turn_q")
    await b.set(i_r_ready=1)
    await b.tick()
    assert b.get("grant_accept") and b.get("grant_pick") == 3
    await b.complete(5)
    await b.complete(3)
    await b.issue(0, 0x800020A0)
    await b.checked()
    assert not b.get("live") and not b.get("o_pending_store")


async def _borrow_third(
    b: GrantBench, loads: list[int], head: int, borrowed: int
) -> int:
    """Leave two demand endpoints below a younger store, with every G withheld."""
    initial = int.from_bytes(bytes(range(32)), "little")
    b.write(borrowed, initial, 0xFFFFFFFF, home=True)
    b.write(borrowed, initial, 0xFFFFFFFF)
    start = await b.miss(loads[0])
    await b.miss(loads[1], slot=1)
    await b.miss(head, byte=0x3C)
    await b.miss(borrowed, byte=0xA5)
    assert [ep for ep, _ in b.requests[start:]] == [1, 2, 0, 3]
    assert b.get("ld_store_q") & 8
    return start


async def _queue_behind_reply(b: GrantBench, start: int) -> int:
    """Release the head, queue all three grants and give the hold a full clock."""
    await b.send_grant(start + 2)
    await b.watch.until(lambda: not (b.get("live") & 1))
    assert b.get("store_grant_head_q") == 8
    await b.probe(0x80100000)
    for index in (start + 3, start, start + 1):
        await b.send_grant(index)
    await b.tick()
    assert b.get("demand_load_grant_hold_q") and b.get("o_r_valid")
    assert b.get("ep_grant_valid") == 14 and b.get("wb_free")
    await b.set(i_r_ready=1)
    await b.tick()
    assert b.watch.replies == [b.watch.cycle]
    return b.watch.cycle


@cocotb.test(skip=_GRANT_ENDPOINTS not in (4, 8))
async def borrowed_ep3_two_lower_load_grants(dut: Any) -> None:
    """Check the second grant turn with a held probe or an overlapping store."""
    b = GrantBench(dut)
    w = b.watch
    await b.reset()
    head, borrowed = 0x80000000, 0x800000A0
    loads = [0x80000140, 0x800001E0]
    start = await _borrow_third(b, loads, head, borrowed)
    late_store = b.endpoints == 8
    if late_store:
        await b.send_grant(start + 3)
        await b.send_grant(start + 2)
        await w.until(lambda: len(w.turns) == 1)
        assert w.turns[0].ep == 0
        await b.send_grant(start)
        await b.send_grant(start + 1)
        assert b.get("operation_q") == 2 and b.get("grant_ep_q") == 0
        await w.until(lambda: b.get("store_grant_head_q") == 8)
        reopened = w.cycle
        await w.until(lambda: len(w.turns) == 2)
        assert b.get("o_store_ready")
        await b.tick()
        assert b.get("grant_ep_q") == 1 and b.get("operation_q") == 2
        await b.set(i_address=borrowed + 31, i_write_data=0x5A << 56, i_write_mask=0x80)
        b.write(borrowed + 31, 0x5A, 1)
        await b.tick()
        await b.set(i_write_mask=0)
        assert b.combines == 1
    else:
        reopened = await _queue_behind_reply(b, start)
    await w.until(lambda: len(w.turns) == 4)
    first, second, last = w.turns[1:]
    assert first.head == 8 and first.pending == 14 and first.free
    assert second.head == 8 and second.free and second.pending == 12
    assert second.store_turn and second.offered & 8 and last.cycle - reopened <= 256
    await b.finish()
    assert [addr for _, addr in b.pops] == [head, borrowed]
    await b.readback(head, borrowed)
    data = b.image(borrowed, 32).to_bytes(32, "little")
    assert data == bytes([0xA5, *range(1, 31), 0x5A if late_store else 31])
    order = [first.ep, second.ep, last.ep]
    dut._log.info("Reopened at %d, order %s, B = %s", reopened, order, data.hex())
    assert order == [1, 3, 2]


@cocotb.test(skip=_GRANT_ENDPOINTS != 8)
async def same_way_two_puts_before_wa(dut: Any) -> None:
    """Freeze two successive Modified occupants of way zero before either WA."""
    a, second, third = 0x80000000, 0x80004000, 0x80005000
    for stall_w in (False, True):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        await b.prime(a, dirty=True)
        assert b.image(a, 32) != b.image(a, 32, home=True)
        b.hold_wa = True
        await b.set(i_w_ready=int(not stall_w))
        await b.fill(second, 0xA5)
        assert b.get("wb_live").bit_count() == 1 and b.get("wb_free")
        assert len(w.puts) == int(not stall_w)
        if stall_w:
            assert w.held is not None
        await b.fill(third, 0x5A)
        assert b.get("wb_live") == 3 and not b.get("wb_free") and not w.acks
        assert b.insertions[second].victim == a and b.insertions[third].victim == second
        assert b.insertions[second].way == b.insertions[third].way == 0
        assert b.rows[0, 0] == third
        await b.set(i_w_ready=1)
        await w.until(lambda: len(w.puts) == 2)
        assert [p[3] for p in w.puts] == [a, second] and w.puts[0][1] != w.puts[1][1]
        dut._log.info(
            "W held %s, both slots live, PutM (slot, address, data) %s",
            stall_w,
            [(p[1], hex(p[3]), p[4].to_bytes(32, "little").hex()) for p in w.puts],
        )
        await b.finish()
        assert w.acks == [a, second]
        for address in (a, second):
            assert b.image(address, 32, home=True) == b.image(address, 32)
        await b.readback(third)


@cocotb.test(skip=_GRANT_ENDPOINTS != 8)
async def same_set_promotion_last_zero_way0(dut: Any) -> None:
    """Distinguish a promotion write from actual next-victim protection."""
    base, first, second = 0x80000000, 0x80004000, 0x80005000
    for recent, late_hit in ((0b1100, False), (0b1110, False), (0b1100, True)):
        b = GrantBench(dut)
        await b.reset()
        await b.prime(base, dirty=late_hit, recent=recent)
        one = await b.miss(first)
        two = await b.miss(second, slot=1)
        # The dirty seed leaves endpoint 0 installed until its next acquisition.
        assert b.get("live") == 6 and b.get("installed_q") == int(late_hit)
        await b.send_grant(one)
        if late_hit:
            # Touch way 1 after victim selection while the dirty fill is in flight.
            assert b.get("grant_launch")
            await b.tick()
            await b.hit(base + 4096)
        await b.watch.until(lambda: bool(b.get("installed_q") & 2))
        assert b.get("live") & 4 and not b.get("installed_q") & 4
        await b.send_grant(two)
        await b.finish()
        x, y = b.insertions[first], b.insertions[second]
        dut._log.info("Starting NRU %s, B %s, C %s", f"{recent:04b}", x, y)
        assert x.nru == (0b1110 if late_hit else recent)
        assert x.way == 0 and x.touch and x.promote
        assert x.clear == (x.nru == 0b1110)
        assert y.nru == (0b0001 if x.clear else 0b1101)
        assert y.way == 1 and y.victim == base + 4096
        assert b.rows[0, 0] == first and b.rows[0, 1] == second
        assert b.watch.acks == ([base] if late_hit else [])


@cocotb.test(skip=_GRANT_ENDPOINTS != 8)
async def attached_id_reuse_dirty_install_nru(dut: Any) -> None:
    """Replay one dirty install with ID reuse at the reply or after Update."""
    base, first, second, other = 0x80000000, 0x80004000, 0x80005000, 0x800060A0
    for early in (False, True):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        await b.prime(base, dirty=True, recent=0b1100)
        start = len(b.responses)
        owner = await b.miss(first)
        await b.issue(1, first + 8)
        await b.attached(2, 1, merged=False)
        assert b.get("rd_wait_q") == 2 and b.get("live") == 2
        await b.send_grant(owner)
        await w.until(lambda: bool(b.get("grant_launch")))
        launch = w.cycle + 1
        await b.tick()
        assert b.get("bypass_fill") and b.get("grant_answer_slots") == 3
        await b.tick()
        assert b.get("o_read_valid") and b.get("o_read_id") == 0
        assert b.get("rd_response") and b.get("rd_result") == 1
        await b.tick()
        assert b.get("o_read_valid") and b.get("o_read_id") == 1
        await b.tick()
        assert not b.get("rd_valid_q") and not b.get("o_read_valid")
        assert b.get("array_valid") and b.get("victim_dirty") and b.get("phase_q") == 2
        assert w.cycle == launch + 3 and b.get("grant_demand_waiter")
        for edge in (4, 5, 6):
            dut._log.info(
                "Reuse early %s, +%d phase %d wait %x waiter %d touch %d",
                early,
                edge,
                b.get("phase_q"),
                b.get("rd_wait_q"),
                b.get("grant_demand_waiter"),
                b.get("grant_touch_q"),
            )
            if edge == 5:
                assert b.get("phase_q") == 4
            if edge == 6:
                assert b.get("phase_q") == 5 and b.get("update_ready")
            if early and edge == 4:
                await b.issue(1, other)
            else:
                await b.tick()
        if not early:
            await b.issue(1, other)
        await w.until(lambda: len(b.requests) == owner + 2)
        assert b.requests[-1][1][2] == other
        await b.send_grant(owner + 1)
        await w.until(lambda: other in w.releases)
        await b.fill(second)
        await b.finish()
        assert [slot for slot, _, _ in b.responses[start:]] == [0, 1, 1, 0]
        assert w.acks == [base]
        x, y = b.insertions[first], b.insertions[second]
        dut._log.info("Reuse early %s, B %s, next %s", early, x, y)
        assert x.nru == 12 and x.way == 0 and x.cycle == launch + 6
        assert x.touch and x.promote and y.way == 1
        assert b.rows[0, 0] == first and b.rows[0, 1] == second


@cocotb.test(skip=_GRANT_ENDPOINTS != 8)
async def twin_promotion_with_pending_set_miss(dut: Any) -> None:
    """Move GrantS across a zero twin while the same-set miss stays outstanding."""
    block = 0x80004000
    twin, load = block + 32, block + 4096 + 32
    for queued in (False, True):
        b = GrantBench(dut)
        w = b.watch
        await b.reset()
        await b.prime(0x80000020)
        demand = await b.miss(load)
        assert b.requests[demand][0] == 1
        await b.wait("o_store_ready")
        await b.tick()
        b.write(block, 0, (1 << 64) - 1)
        await b.set(i_address=block, i_write_zero=1, i_write_mask=255, i_write_data=0)
        await b.tick()
        await b.set(i_write_zero=0, i_write_mask=0)
        await w.until(lambda: len(b.requests) == demand + 2)
        ep, req = b.requests[-1]
        assert (ep, req[0], req[2]) == (0, 10, block)
        await b.send_grant(demand + 1, opcode=6)
        await w.until(lambda: b.get("phase_q") == 2 and b.get("operation_q") == 2)
        if queued:
            await b.send_grant(demand)
        await w.until(lambda: bool(b.get("twin_fill_q")))
        assert b.get("live") == 3 and b.get("twin_ep_q") == 0 and b.get("wb_free")
        assert not b.get("grant_accept") and not b.get("installed_q") & 2
        assert b.get("grant_valid") == queued and b.get("grant_pick") == int(queued)
        await b.tick()
        assert b.get("operation_q") == 9 and b.get("lookup_addr_q") == twin
        picked = b.get("grant_ep_q")
        await w.until(lambda: not b.get("twin_fill_q"))
        if not queued:
            await b.send_grant(demand)
        await b.finish()
        t, x = b.insertions[twin], b.insertions[load]
        dut._log.info(
            "X queued %s, captured ep %d, twin %s, X %s, WA %s",
            queued,
            picked,
            t,
            x,
            w.acks,
        )
        assert (
            t.nru == 0 and t.way == 0 and [addr for _, addr in b.pops] == [block, twin]
        )
        assert b.rows[0, 0] == block and load in b.rows.values()
        assert picked == 0 and t.touch and t.promote
        assert b.rows[32, 0] == twin and x.way == 1 and not w.puts


@cocotb.test(skip=_GRANT_ENDPOINTS != 4 or len(getattr(cocotb.top, "array").set_q) != 5)
async def borrowed_head_recurrent_wb_gaps(dut: Any) -> None:
    """Replenish lower load endpoints through eight periodic WA opportunities."""
    b = GrantBench(dut)
    w = b.watch
    await b.reset()
    victims = [0x80000000 + 64 * i for i in range(16)]
    loads = [address + 0x4000 for address in victims]
    for address in victims:
        await b.prime(address, dirty=True)
    prior, head, borrowed = 0x80000020, 0x80010060, 0x800100A0
    await b.prime(prior, dirty=True)
    b.hold_wa = True
    await b.fill(prior + 0x4000, 0x5A)
    assert [p[3] for p in w.puts] == [prior]
    start = await _borrow_third(b, loads, head, borrowed)
    reply = await _queue_behind_reply(b, start)
    assert b.get("wb_live").bit_count() == 1 and not b.get("wb_reserved_q")
    assert b.get("wb_free") and b.get("store_grant_head_q") == 8
    first_turn = len(w.turns)
    pos = len(b.requests)
    slots = {loads[0]: 0, loads[1]: 1}
    released = len(w.releases)
    reentered: list[int] = []
    outstanding_probe = False
    probe = pack(
        (2, 0),
        (6, 19),
        (1, 0),
        (b.p, 0x80200000),
        (2, 2),
        (2, 0),
        (9, 0),
        (5, 0),
        (3, 3),
    )
    for elapsed in range(1, 1025):
        # Recycle a CPU ID only once its endpoint has released. D can share
        # the edge with an incoming G or a probe, even with no victim credit.
        if elapsed <= 512 and released < len(w.releases):
            previous = w.releases[released]
            released += 1
            if previous in slots and len(slots) < len(loads):
                slot = slots[previous]
                assert slot not in b.expected
                address = loads[len(slots)]
                slots[address] = slot
                b.expected[slot] = b.image(address, 8)
                await b.set(
                    i_read_valid=1,
                    i_address=address,
                    i_read_id=slot,
                    i_read_kind=0,
                    i_read_size=3,
                )
        if elapsed <= 512 and elapsed % 16 == 0 and not outstanding_probe:
            await b.set(i_p_valid=1, i_p=probe)
            outstanding_probe = True
        take = b.get("i_p_valid") and b.get("o_p_ready")
        if b.get("o_r_valid") and b.get("i_r_ready"):
            assert outstanding_probe
            outstanding_probe = False
        if b.get("wb_live") == 3 and b.get("ep_accept") & 6:
            reentered.append(elapsed)
        b.hold_wa = elapsed <= 512 and elapsed % 64 != 0
        if pos < len(b.requests):
            await b.send_grant(pos)
            pos += 1
        else:
            await b.tick()
        assert w.cycle == reply + elapsed
        if take:
            await b.set(i_p_valid=0)
        await b.set(i_read_valid=0)
        if elapsed <= 512 and elapsed % 64 == 0:
            assert len(w.acks) == elapsed // 64 and b.get("wb_free")
            dut._log.info(
                "R+%d WA %#x, head %x, grants %x, dirty sets left %d",
                elapsed,
                w.acks[-1],
                b.get("store_grant_head_q"),
                b.get("ep_grant_valid"),
                len(victims) + 1 - len(w.puts),
            )
        if (
            elapsed > 512
            and not outstanding_probe
            and not b.expected
            and not b.get("live")
            and not b.get("wb_live")
        ):
            break
    else:
        raise AssertionError(f"Did not drain after releasing WA: {list(w.history)}")
    await b.finish()
    assert len(w.replies) == 33
    assert b.pops[-1][1] == borrowed and b.pops[-2][1] == head
    assert (
        set(w.acks) == {prior, *victims[: len(slots)]} and len(w.acks) == len(slots) + 1
    )
    assert all(b.insertions[loads[i]].victim == victims[i] for i in range(len(slots)))
    assert reentered
    delay = b.insertions[borrowed].cycle - reply
    dut._log.info(
        "R %d, turns %s, re-entry with both slots busy %s, %d probes, B update +%d pop +%d C +%d",
        reply,
        [(t.cycle - reply, t.ep) for t in w.turns[first_turn:]],
        reentered,
        len(w.replies) - 1,
        delay,
        b.pops[-1][0] - reply,
        w.completions[borrowed] - reply,
    )
    await b.readback(head, borrowed)
    load_turn, store_turn = w.turns[first_turn : first_turn + 2]
    assert load_turn.ep == 1 and store_turn.ep == 3
    assert store_turn.store_turn and store_turn.head == 8 and store_turn.free
    assert 64 < store_turn.cycle - reply < 128
    assert delay <= 512


class ReadOrderError(Exception):
    """A specific read ordering check failed."""


# This module also supplies StreamPrivate to a different top level.
_STREAM_ENDPOINTS = (
    len(getattr(cocotb.top, "o_d_valid", ())) if cocotb.is_simulation else 0
)


class ReadOrder(AttachedMemory):
    """Trace private transfers separately from allocation and local service."""

    def __init__(self, dut: Any) -> None:
        """Keep the last 64 edges for bounded waits."""
        super().__init__(dut)
        self.edge_log: deque[str] = deque(maxlen=64)
        self.held_request: tuple[int, int] | None = None

    async def tick(self, count: int = 1) -> None:
        """Sample the decisions and channel handshakes at the upcoming edge."""
        for _ in range(count):
            assert self.cycles < 32768, list(self.edge_log)
            if not self.get("i_rst"):
                assert not self.get("o_fatal")
                if self.held_request is not None:
                    assert (self.get("o_d_valid"), self.get("o_d")) == self.held_request
                    assert not self.get("o_read_valid")
                events = []
                for ch in ("d", "c", "r", "w", "read", "g", "u", "p", "wa"):
                    v, r = ("i", "o") if ch in ("g", "u", "p", "wa") else ("o", "i")
                    fire = self.get(f"{v}_{ch}_valid") & self.get(f"{r}_{ch}_ready")
                    if fire:
                        events.append(f"{ch}={fire:x}")
                if self.get("ep_accept"):
                    events.append(f"capture={self.get('ep_accept'):x}")
                if self.get("grant_valid") and self.get("grant_accept"):
                    events.append(f"select={self.get('pick_onehot'):x}")
                if self.get("ep_install"):
                    events.append(f"install={self.get('ep_install'):x}")
                self.edge_log.append(
                    f"{self.cycles} phase={self.get('phase_q')} live={self.get('live'):x} "
                    f"wait={self.get('rd_wait_q'):x} ready={self.get('rd_ready_q'):x} "
                    + " ".join(events)
                )
            await super().tick()

    async def until(
        self, condition: Callable[[], int | bool], limit: int = 256
    ) -> None:
        """Stop before the edge satisfying the condition."""
        for _ in range(limit):
            if condition():
                return
            await self.tick()
        assert condition(), list(self.edge_log)

    async def wait(self, name: str, value: int = 1) -> None:
        """Include the recent channel activity on a timeout."""
        await self.until(lambda: self.get(name) == value)

    async def quiet(self) -> None:
        """Check drain and catch late requests or duplicate results."""
        assert not self.expected and not self.get("live"), list(self.edge_log)
        assert not self.get("o_pending_store") and not self.get("wb_live")
        count = len(self.requests)
        await self.tick(32)
        assert not self.get("rd_valid_q") and not self.get("o_read_valid")
        assert not self.get("live") and len(self.requests) == count


@cocotb.test(skip=_STREAM_ENDPOINTS != 3)
async def held_d_same_sector_across_invalidate(dut: Any) -> None:
    """Check that both loads use the modeled grant after a DMA invalidation."""
    x = 0x80000000
    for invalidate in (False, True):
        b = ReadOrder(dut)
        await b.reset()
        await b.set(i_d_ready=0, i_read_ready=1, i_w_ready=1)
        original = int.from_bytes(bytes(range(32)), "little")
        b.write(x, original, 0xFFFFFFFF)
        b.write(x, original, 0xFFFFFFFF, home=True)
        await b.issue(0, x)
        await b.until(lambda: b.get("ep_accept"))
        owner = b.get("ep_accept")
        assert owner.bit_count() == 1 and owner != 1
        ep = owner.bit_length() - 1
        capture = b.cycles
        await b.wait("o_d_valid", owner)
        b.held_request = owner, b.get("o_d")
        release = None
        if invalidate:
            probe = pack(
                (2, 1),
                (6, 17),
                (1, 0),
                (b.p, x),
                (2, 2),
                (2, 0),
                (9, 0),
                (5, 0),
                (3, 3),
            )
            await b.set(i_p_valid=1, i_p=probe)
            await b.wait("o_p_ready")
            start = b.cycles
            assert b.get("o_cut_hold")
            await b.tick()
            await b.set(i_p_valid=0, i_cut_admit_ready=1, i_cut_admit_clean=0)
            assert b.get("o_cut_admit_valid") and b.get("o_cut_address") == x
            await b.tick()
            await b.set(i_cut_admit_ready=0, i_cut_inval_done=1)
            assert b.get("o_cut_inval_valid")
            await b.tick()
            await b.set(i_cut_inval_done=0, i_r_ready=1)
            await b.wait("o_r_valid")
            reply = unpack(
                b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
            )
            assert reply[1] == 17 and reply[4] == x and not reply[13]
            await b.tick()
            assert b.get("o_cut_release") and not b.get("o_cut_hold")
            release = b.cycles
            assert release - start <= 256
            # Model a DMA write ordered before the still unaccepted GetS.
            # The private bench supplies these grant bytes directly.
            updated = int.from_bytes(bytes(range(128, 160)), "little")
            b.write(x, updated, 0xFFFFFFFF)
            b.write(x, updated, 0xFFFFFFFF, home=True)
            b.expected[0] = b.image(x, 8)

        await b.issue(1, x + 8)
        joined = lookup = None
        for _ in range(64):
            assert b.get("live") & owner
            if b.get("read_miss") and b.get("selected_read_q") == 1:
                lookup = b.cycles
            if b.get("rd_wait_q") & 2 and int(dut.rd_wait_ep_q[1].value) == ep:
                if joined is None:
                    joined = b.cycles
            await b.tick()
        assert not b.responses and not b.requests
        opened = b.cycles
        await b.set(i_d_ready=7)
        await b.tick()
        b.held_request = None
        assert len(b.requests) == 1
        while b.expected or b.get("live") or b.get("rd_valid_q"):
            assert b.cycles - opened < 512, list(b.edge_log)
            index = len(b.completed)
            if index < len(b.requests):
                target, request = b.requests[index]
                assert request[0] == 0 and request[2] == x
                if index == 0:
                    assert target == ep
                await b.send_grant(index)
                await b.complete(index)
            else:
                await b.tick()
        assert b.cycles - opened <= 512 and lookup is not None
        await b.quiet()
        dut._log.info(
            "invalidate=%d capture=%d ep=%d release=%s lookup=%d joined=%s D=%d "
            "requests=%d results=%s",
            invalidate,
            capture,
            ep,
            release,
            lookup,
            joined,
            opened,
            len(b.requests),
            [(i, hex(data)) for i, data, _ in b.responses],
        )
        assert joined is not None and len(b.requests) == 1
        if release is not None:
            assert capture < release <= lookup <= joined < opened
        assert sorted(b.responses) == [(0, b.image(x, 8), 0), (1, b.image(x + 8, 8), 0)]


# Reusing a bypassed owner's ID can let it pass an attached waiter twice.
@cocotb.test(skip=_STREAM_ENDPOINTS != 2)
async def fill_bypass_reused_id_passes_waiter(dut: Any) -> None:
    """Count transfers ahead of waiter 7 after owner 6 bypasses on grant lookup."""
    if _STREAM_ENDPOINTS != 2:
        pytest.skip("requires MISSES=2")
    x = 0x80000000
    x_image = int.from_bytes(
        b"".join(
            AttachedMemory.word(x + 8 * w).to_bytes(8, "little") for w in range(4)
        ),
        "little",
    )
    # None reuses the owner only after all waiters have drained. Otherwise
    # hold the response register for this many edges starting at reuse.
    for stall in (None, 0, 1, 2, 3, 4, 6, 12):
        early_reuse = stall is not None
        b = ReadOrder(dut)
        await b.reset()
        b.write(x, x_image, 0xFFFFFFFF)
        b.write(x, x_image, 0xFFFFFFFF, home=True)
        assert b.get("rd_response_rr_q") == 0
        assert not b.get("o_read_valid") and not b.get("rd_ready_q")
        await b.set(i_read_ready=1, i_d_ready=3, i_w_ready=1)

        await b.issue(6, x + 16)
        await b.until(lambda: len(b.requests) == 1)
        ep, req = b.requests[0]
        assert ep == 1 and req[0] == 0 and req[2] == x
        for slot in (0, 1, 2, 3, 4, 5, 7):
            await b.issue(slot, x + 8 * (slot % 4))
        await b.attached(0xBF, ep, merged=False)
        assert b.get("rd_valid_q") == 0xFF and b.get("rd_wait_q") == 0xBF

        await b.send_grant(0)
        grant_accept_cycle = bypass_cycle = None
        for _ in range(32):
            if b.get("grant_valid") and b.get("grant_accept"):
                grant_accept_cycle = b.cycles
                assert not b.get("grant_bypass"), "unexpected acceptance-edge bypass"
                assert not b.get("o_read_valid")
            if (
                b.get("o_read_valid")
                and b.get("o_read_id") == 6
                and b.get("rd_ready_q") == 0xBF
            ):
                bypass_cycle = b.cycles
                break
            await b.tick()
        else:
            raise AssertionError(
                f"early_reuse={early_reuse}: owner 6 bypass did not stage waiters: "
                f"o_read_valid={b.get('o_read_valid')} o_read_id={b.get('o_read_id')} "
                f"rd_ready_q={b.get('rd_ready_q'):#x}"
            )
        assert grant_accept_cycle is not None
        assert b.get("rd_valid_q") == 0xBF
        rr_after_bypass = b.get("rd_response_rr_q")

        # Consume the bypassed owner immediately. Stall only after this
        # transfer, so the zero-stall run is ready throughout.
        await b.tick()
        assert b.responses == [(6, b.word(x + 16), 0)]
        assert not b.get("rd_valid_q") & (1 << 6)
        if stall is not None:
            await b.set(i_read_ready=int(stall == 0))
            await b.issue(6, x + 8)
            if stall > 1:
                await b.tick(stall - 1)
            assert len(b.requests) == 1

        # In the longest run, reuse a buffered winner too. Make it ready
        # again before the waiter drains, giving it a chance to pass twice.
        reused = []
        if stall == 12 and b.get("o_read_id") != 7:
            winner = b.get("o_read_id")
            await b.set(i_read_ready=1)
            await b.tick()
            assert b.responses[-1][0] == winner
            await b.set(i_read_ready=0)
            await b.issue(winner, x + 24)
            await b.until(lambda: b.get("rd_ready_q") & (1 << winner), limit=64)
            reused.append(winner)

        resume_cycle = b.cycles
        await b.set(i_read_ready=1)
        await b.complete(0)
        target_count = (9 if early_reuse else 8) + len(reused)
        await b.until(lambda: len(b.responses) >= target_count, limit=64)
        drain_cycles = b.cycles - resume_cycle
        if early_reuse:
            assert drain_cycles <= 32, f"drain took {drain_cycles} cycles (> 32)"

        if not early_reuse:
            await b.issue(6, x + 8)
            await b.until(lambda: len(b.responses) == 9, limit=64)

        await b.quiet()
        assert len(b.requests) == 1
        assert [slot for slot, _, _ in b.responses[:1]] == [6]
        ids = [slot for slot, _, _ in b.responses]
        second_6 = ids.index(6, 1)
        assert b.responses[second_6] == (6, b.word(x + 8), 0)
        assert len(b.responses) == 9 + len(reused)

        pos7 = ids.index(7)
        ahead = ids[:pos7]
        dut._log.info(
            "FILL_BYPASS stall=%s rr_after_bypass=%d grant_accept=%d bypass=%d "
            "drain=%d order=%s ahead_of_7=%s",
            stall,
            rr_after_bypass,
            grant_accept_cycle,
            bypass_cycle,
            drain_cycles,
            ids,
            ahead,
        )
        assert sorted(ids) == sorted([0, 1, 2, 3, 4, 5, 6, 6, 7, *reused])
        assert len(ahead) <= 8
        # The register can already hold 6. Only the subsequent *buffered*
        # selections consume the circular turn and must be distinct.
        buffered = ahead[1:]
        assert len(set(buffered)) == len(buffered) <= 7
        distances = [(slot - rr_after_bypass) % 8 for slot in [*buffered, 7]]
        assert distances == sorted(distances)
        if stall is None:
            assert second_6 > pos7


@cocotb.test(skip=_STREAM_ENDPOINTS != 2)
async def waiting_miss_continuous_alias_holds(dut: Any) -> None:
    """Check progress once a finite stream of aliasing stores stops."""
    if _STREAM_ENDPOINTS != 2:
        pytest.skip("requires MISSES=2")
    x = 0x80000000
    w = 0x80000020

    for alias in (False, True):
        y = 0x80800000 if alias else 0x80800040
        z = 0x81000000 if alias else 0x81000040
        assert ((x ^ y) >> 5 & 0x3FFFF) == 0 if alias else ((x ^ y) >> 5 & 0x3FFFF) != 0
        assert ((x ^ z) >> 5 & 0x3FFFF) == 0 if alias else ((x ^ z) >> 5 & 0x3FFFF) != 0

        b = ReadOrder(dut)
        await b.reset()
        await b.set(i_read_ready=1, i_d_ready=3, i_w_ready=1)
        for addr in (x, w, y, z):
            pattern = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, pattern, 0xFFFFFFFF)
            b.write(addr, pattern, 0xFFFFFFFF, home=True)

        # Warm Y and Z to Modified so later stores hit locally.
        for seq, addr in enumerate((y, z)):
            await b.store(addr, 0xCAFE0000 + seq)
            target_reqs = seq + 1
            await b.until(lambda: len(b.requests) == target_reqs)
            await b.send_grant(seq)
            await b.complete(seq)
            await b.until(lambda: not b.get("o_pending_store") and not b.get("live"))
        base_reqs = len(b.requests)
        assert base_reqs == 2

        # Hold G for unrelated miss W on endpoint 1, then miss X on ID 1 without credit.
        await b.issue(0, w)
        await b.until(lambda: len(b.requests) == 3)
        w_ep, w_req = b.requests[2]
        assert w_ep == 1 and w_req[0] == 0 and w_req[2] == w
        await b.issue(1, x)
        await b.until(
            lambda: (
                (b.get("rd_valid_q") & 2)
                and (b.get("rd_miss_q") & 2)
                and not (b.get("rd_ready_q") & 2)
                and not (b.get("rd_miss_retry") & 2)
            )
        )

        # Inline store + channel driver keeps Y and Z records overlapping across W's U.
        ready_prev = 0
        store_step = 0
        w_g_sent = w_c_sent = w_u_sent = False
        w_u_cycle: int | None = None

        async def step_traffic(keep_storing: bool) -> None:
            nonlocal ready_prev, store_step, w_g_sent, w_c_sent, w_u_sent, w_u_cycle
            write_now = keep_storing and bool(ready_prev)
            if write_now:
                target = y if store_step % 2 == 0 else z
                val = ((0xA11A if alias else 0xC017) << 48) | store_step
                b.write(target, val, 0xFF)
                await b.set(i_address=target, i_write_mask=0xFF, i_write_data=val)
                store_step += 1
            else:
                await b.set(i_write_mask=0)
            ready_now = b.get("o_store_ready")

            if not w_g_sent:
                if not b.get("i_g_valid"):
                    g_pkt = pack(
                        (3, 0),
                        (9, w_req[1]),
                        (6, b.tid(w_ep)),
                        (b.p, w_req[2]),
                        (256, b.image(w_req[2], 32, home=True)),
                        (1, 0),
                        (CTAG_BITS, 0),
                    )
                    await b.set(i_g_valid=1, i_g=g_pkt)
                if b.get("o_g_ready"):
                    w_g_sent = True
            else:
                await b.set(i_g_valid=0)

            if w_g_sent and not w_c_sent and (b.get("o_c_valid") >> w_ep & 1):
                await b.set(i_c_ready=1 << w_ep)
                w_c_sent = True
            else:
                await b.set(i_c_ready=0)

            if w_c_sent and not w_u_sent:
                if not b.get("i_u_valid"):
                    u_pkt = pack((9, w_req[1]), (6, b.tid(w_ep)), (b.p, w_req[2]))
                    await b.set(i_u_valid=1, i_u=u_pkt)
                if b.get("o_u_ready"):
                    w_u_sent = True
                    w_u_cycle = b.cycles
            else:
                await b.set(i_u_valid=0)

            await b.tick()
            if w_g_sent:
                await b.set(i_g_valid=0)
            if w_c_sent:
                await b.set(i_c_ready=0)
            if w_u_sent:
                await b.set(i_u_valid=0)
            ready_prev = ready_now

        # Overlap Y and Z records before sending W's G through U.
        overlap_ok = False
        for _ in range(32):
            write_now = bool(ready_prev)
            if write_now:
                target = y if store_step % 2 == 0 else z
                val = ((0xA11A if alias else 0xC017) << 48) | store_step
                b.write(target, val, 0xFF)
                await b.set(i_address=target, i_write_mask=0xFF, i_write_data=val)
                store_step += 1
            else:
                await b.set(i_write_mask=0)
            ready_now = b.get("o_store_ready")
            await b.tick()
            ready_prev = ready_now
            bv = b.get("o_block_valid")
            baddrs = {
                (int(dut.o_block_addr.value) >> (b.p * idx)) & ((1 << b.p) - 1)
                for idx in range(4)
                if bv >> idx & 1
            }
            if bv.bit_count() >= 2 and {y, z} <= baddrs:
                overlap_ok = True
                break
        assert overlap_ok, "Y and Z store records did not overlap"

        for _ in range(256):
            if w_u_sent and not (b.get("live") >> w_ep & 1):
                break
            await step_traffic(True)
        else:
            raise AssertionError("unrelated miss W did not release")
        assert w_u_cycle is not None

        # 512-cycle service window from W's U release.
        window_start = b.cycles
        x_acq_offset: int | None = None
        x_resp_offset: int | None = None
        alias_gap = False
        pops_in_window = 0
        state_counts: dict[tuple[int, int, int, int, int, int], int] = {}

        for offset in range(512):
            if len(b.requests) == 3 and not b.get("ep_accept"):
                free_ep = b.get("load_ep_free")
                retry_x = b.get("rd_miss_retry") >> 1 & 1
                valid_x = b.get("rd_valid_q") >> 1 & 1
                miss_x = b.get("rd_miss_q") >> 1 & 1
                ready_x = b.get("rd_ready_q") >> 1 & 1
                owned_x = b.get("rd_owned") >> 1 & 1
                wait_x = b.get("rd_wait_q") >> 1 & 1
                bv = b.get("o_block_valid")
                blocked_x = (b.get("rd_store_blocked") >> 1 & 1) | int(
                    dut.read_select.blocked_parts[1].value
                )
                pick_found = int(dut.read_select.o_found.value)
                if free_ep and retry_x:
                    if blocked_x == 0:
                        alias_gap = True
                    state = (
                        free_ep,
                        retry_x,
                        bv,
                        int(dut.store_head_index.value),
                        blocked_x,
                        pick_found,
                    )
                    state_counts[state] = state_counts.get(state, 0) + 1
                assert valid_x and miss_x and not ready_x and not owned_x and not wait_x
            if b.get("store_pop"):
                pops_in_window += 1
            if b.get("ep_accept") and x_acq_offset is None:
                x_acq_offset = offset
            if any(slot == 1 for slot, _, _ in b.responses) and x_resp_offset is None:
                x_resp_offset = offset

            write_now = bool(ready_prev)
            if write_now:
                target = y if store_step % 2 == 0 else z
                val = ((0xA11A if alias else 0xC017) << 48) | store_step
                b.write(target, val, 0xFF)
                await b.set(i_address=target, i_write_mask=0xFF, i_write_data=val)
                store_step += 1
            else:
                await b.set(i_write_mask=0)
            ready_now = b.get("o_store_ready")
            await b.tick()
            ready_prev = ready_now
            if len(b.requests) > 3 and x_acq_offset is None:
                x_acq_offset = offset
            if x_acq_offset is not None and not alias:
                break

        # Stop new stores at the limit; finish X, read back Y and Z, and drain within 512 cycles.
        await b.set(i_write_mask=0)
        drain_start = b.cycles
        x_req_done = False
        while b.expected or b.get("live") or b.get("o_pending_store"):
            assert b.cycles - drain_start < 512, list(b.edge_log)
            if len(b.requests) > 3 and not x_req_done:
                assert len(b.requests) == 4
                assert b.requests[3][1][0] == 0 and b.requests[3][1][2] == x
                if x_acq_offset is None:
                    x_acq_offset = b.cycles - window_start
                await b.send_grant(3)
                await b.complete(3)
                x_req_done = True
            else:
                await b.tick()
        if x_resp_offset is None and any(slot == 1 for slot, _, _ in b.responses):
            x_resp_offset = b.cycles - window_start
        await b.issue(2, y)
        await b.issue(3, z)
        await b.checked()
        await b.quiet()
        assert len(b.requests) == 4, "stores missed Modified cache hits"
        assert sorted(b.responses) == sorted(
            [
                (0, b.word(w), 0),
                (1, b.word(x), 0),
                (2, b.image(y, 8), 0),
                (3, b.image(z, 8), 0),
            ]
        )

        max_repeat = max(state_counts.values(), default=0)
        summary = (
            f"alias={int(alias)} x_acq={x_acq_offset} x_resp={x_resp_offset} "
            f"pops={pops_in_window} alias_gap={int(alias_gap)} max_repeat={max_repeat}"
        )
        dut._log.info("ALIAS_HOLD %s", summary)

        if not alias:
            assert x_acq_offset is not None and x_acq_offset < 512
        else:
            assert not alias_gap, "alias coverage had a gap during the 512-cycle hold"
            assert pops_in_window > 50 and max_repeat >= 4
            assert x_acq_offset is not None
            assert x_resp_offset is not None and x_resp_offset < 512 + 512


class AtomicDrain(ReadOrder):
    """Sample the first miss decision and endpoint capture of load slot 0."""

    def __init__(self, dut: Any, waiting: str) -> None:
        """Track the waiting AMO or SC alongside the registered drain."""
        super().__init__(dut)
        self.waiting = waiting
        self.decision: tuple[int, tuple[int, int, int]] | None = None
        self.acquire: tuple[int, int, int, int, int] | None = None

    def drain_state(self) -> tuple[int, int, int]:
        """Return the waiting request, registered drain and effective load block."""
        return self.get(self.waiting), self.get("drain_q"), self.get("load_block")

    async def tick(self, count: int = 1) -> None:
        """Include edges inside the grant and release helpers."""
        for _ in range(count):
            if not self.get("i_rst") and self.get("selected_read_q") == 0:
                if self.decision is None and self.get("read_miss"):
                    self.decision = self.cycles, self.drain_state()
                if (
                    self.acquire is None
                    and (self.get("direct_get") or self.get("phase_q") == 3)
                    and self.get("operation_q") == 0  # ReadOp
                    and self.get("ep_accept")
                ):
                    self.acquire = (
                        self.cycles,
                        self.get("ep_accept"),
                        *self.drain_state(),
                    )
            await super().tick()


@cocotb.test(skip=_STREAM_ENDPOINTS < 2)
async def amo_waiting_before_load_acquire(dut: Any) -> None:
    """Sweep ReadAMO allocation across an ordinary load's LookupWait miss decision."""
    if _STREAM_ENDPOINTS < 2:
        pytest.skip("requires multiple endpoints")
    a_addr = 0x80000000
    b_addr = 0x80000100
    new_b_val = 0xFEDCBA9876543210

    for amo_delay in (2, 3, 4):
        b = AtomicDrain(dut, "amo_waiting")
        await b.reset()
        await b.set(
            i_read_ready=1,
            i_d_ready=(1 << b.endpoints) - 1,
            i_w_ready=1,
            i_atomic_protected=1,
        )
        for addr in (a_addr, b_addr):
            pattern = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, pattern, 0xFFFFFFFF)
            b.write(addr, pattern, 0xFFFFFFFF, home=True)

        # Issue ordinary cold load A on ID 0, then ReadAMO B on ID 1 at issue + amo_delay.
        issue_cycle = b.cycles
        await b.issue(0, a_addr)
        u_done_cycle: dict[int, int] = {}
        handled: set[int] = set()
        amo_write_sent = False
        amo_driven = False

        for _ in range(512):
            if b.cycles == issue_cycle + amo_delay and not amo_driven:
                b.expected[1] = b.image(b_addr, 8)
                await b.set(
                    i_read_valid=1,
                    i_read_id=1,
                    i_read_kind=2,
                    i_read_size=3,
                    i_address=b_addr,
                )
                amo_driven = True

            if amo_driven and b.get("i_read_valid"):
                await b.tick()
                await b.set(i_read_valid=0)
                continue

            # Service whichever request appears first without stalling external channels.
            idx = next(
                (i for i in range(len(b.requests)) if i not in handled),
                None,
            )
            if idx is not None:
                ep, req = b.requests[idx]
                if req[0] == 0:
                    await b.send_grant(idx)
                    assert len(b.requests) == idx + 1
                    await b.complete(idx)
                    u_done_cycle[req[2]] = b.cycles
                    handled.add(idx)
                    continue
                if req[0] == 3:
                    assert ep == 0
                    await b.send_grant(idx)
                    await b.until(
                        lambda: (
                            b.get("atomic_granted_q")
                            and any(slot == 1 for slot, _, _ in b.responses)
                        )
                    )
                    assert not amo_write_sent
                    b.write(b_addr, new_b_val, 0xFF)
                    await b.set(
                        i_address=b_addr,
                        i_write_mask=0xFF,
                        i_write_data=new_b_val,
                        i_write_atomic=1,
                        i_write_sc=0,
                        i_write_tag=0,
                    )
                    await b.tick()
                    await b.set(i_write_mask=0, i_write_atomic=0)
                    amo_write_sent = True
                    assert len(b.requests) == idx + 1
                    await b.complete(idx)
                    u_done_cycle[req[2]] = b.cycles
                    handled.add(idx)
                    continue

            if (
                len(handled) == 2
                and len(b.responses) == 2
                and not b.get("live")
                and not b.get("atomic_q")
            ):
                break
            await b.tick()
        else:
            raise AssertionError(
                f"amo_delay={amo_delay}: pair did not complete in 512 cycles: "
                f"reqs={b.requests} resps={b.responses}"
            )

        assert b.decision is not None
        t_decision, decision_state = b.decision
        acquire_state = b.acquire
        assert b.cycles - t_decision <= 512
        assert len(b.requests) == 2
        assert sorted(b.responses) == sorted(
            [(0, b.word(a_addr), 0), (1, b.word(b_addr), 0)]
        )

        # Read back B on ID 2 and verify the new value and clean drain.
        await b.issue(2, b_addr)
        await b.checked()
        await b.quiet()
        assert b.responses[-1] == (2, new_b_val, 0)

        first_ep, first_req = b.requests[0]
        second_ep, second_req = b.requests[1]
        dut._log.info(
            "AMO_DRAIN delay=%d t=%d dec(amo,drain,blk)=%s acq=%s "
            "order=[(ep%d,op%d,%#x),(ep%d,op%d,%#x)] u=%s",
            amo_delay,
            t_decision,
            decision_state,
            acquire_state,
            first_ep,
            first_req[0],
            first_req[2],
            second_ep,
            second_req[0],
            second_req[2],
            {hex(k): v for k, v in u_done_cycle.items()},
        )

        assert acquire_state is not None
        assert sorted((first_req[0], second_req[0])) == [0, 3]
        assert (first_ep == 0) == (first_req[0] == 3)
        assert (second_ep == 0) == (second_req[0] == 3)
        if first_req[0] == 0:
            # A miss committed before the registered block takes effect
            # may finish. No further demand may enter behind it.
            assert not decision_state[2]
            # The free endpoint accepts on the hit-port miss before
            # the controller's reply, with neither drain nor block set.
            assert acquire_state[0] == t_decision - 1
            assert acquire_state[3:] == (0, 0)
            assert u_done_cycle[a_addr] < u_done_cycle[b_addr]
        else:
            assert acquire_state[0] > u_done_cycle[b_addr] and not acquire_state[3]
        if amo_delay == 2:
            assert decision_state == (1, 1, 1) and first_req[0] == 3
        elif amo_delay == 3:
            assert decision_state[0] == 1
        else:
            assert decision_state == (0, 0, 0) and first_req[0] == 0


@cocotb.test(skip=_STREAM_ENDPOINTS < 2)
async def sc_waiting_before_load_acquire(dut: Any) -> None:
    """Present SC one cycle before, on and one cycle after a cold load's miss decision."""
    a_addr = 0x80000000
    b_addr = 0x80000100
    new_b_val = 0xFEDCBA9876543210

    for sc_delay in (3, 4, 5):
        b = AtomicDrain(dut, "i_sc_valid")
        await b.reset()
        await b.set(
            i_read_ready=1,
            i_w_ready=1,
            i_reservation_valid=1,
            i_reservation_addr=b_addr,
            i_reservation_size=3,
        )
        for addr in (a_addr, b_addr):
            pattern = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, pattern, 0xFFFFFFFF)
            b.write(addr, pattern, 0xFFFFFFFF, home=True)

        issue_cycle = b.cycles
        await b.issue(0, a_addr)
        await b.tick(sc_delay - 1)
        await b.set(i_sc_valid=1, i_sc_address=b_addr, i_sc_size=3, i_sc_tag=7)
        await b.wait("o_sc_ready")
        await b.tick()
        await b.set(i_sc_valid=0)

        # Only an SC already visible in drain_q at LookupWait goes first.
        sc_index = 0 if sc_delay == 3 else 1
        for index in (0, 1):
            await b.requests_at_least(index + 1)
            ep, req = b.requests[index]
            if index == sc_index:
                assert ep == 0 and req[0] == 4 and req[2] == b_addr
                await b.finish_atomic(index, sc=True)
                b.write(b_addr, new_b_val, 0xFF)
            else:
                assert ep != 0 and req[0] == 0 and req[2] == a_addr
                await b.send_grant(index)
                await b.complete(index)
            assert len(b.requests) == index + 1
            if index == 0:
                first_release = b.cycles

        assert b.decision is not None and b.acquire is not None
        decision, state = b.decision
        capture, mask, sc, drain, blocked = b.acquire
        assert decision == issue_cycle + 4
        assert mask == 1 << b.requests[1 - sc_index][0]
        if sc_delay == 3:
            assert state == (1, 1, 1)
            assert capture > first_release and (sc, drain, blocked) == (0, 0, 0)
        else:
            # The load acquired before SC arrived and must drain first.
            assert capture == decision - 1 and (sc, drain, blocked) == (0, 0, 0)
            assert state == (int(sc_delay == 4), 0, 0)
        assert b.cycles - decision <= 512
        assert b.responses == [(0, b.word(a_addr), 0)]
        assert b.sc_results == [(1, 0)]
        await b.issue(2, b_addr)
        await b.checked()
        await b.quiet()
        assert b.responses[-1] == (2, new_b_val, 0)
        dut._log.info(
            "SC_DRAIN delay=%d t=%d dec(sc,drain,blk)=%s acq=%s order=%s first_u=%d",
            sc_delay,
            decision,
            state,
            b.acquire,
            [req[0] for _, req in b.requests],
            first_release,
        )


@cocotb.test(skip=_STREAM_ENDPOINTS < 2)
async def sc_at_load_miss_decision(dut: Any) -> None:
    """Present SC at an ordinary miss decision and check ordering and both values."""
    if _STREAM_ENDPOINTS < 2:
        pytest.skip("requires multiple endpoints")
    base = 0x80000000
    new = 0xFEDCBA9876543210
    # The raw port also admits an overlapping read. In the hart the older
    # SC's SQ entry holds that load until the SC resolves.
    for offset in (0, 8, 32, 256):
        b = ReadOrder(dut)
        await b.reset()
        await b.set(
            i_read_ready=1,
            i_w_ready=1,
            i_reservation_valid=1,
            i_reservation_addr=base,
            i_reservation_size=3,
        )
        address = base + offset
        for addr in {base, address & ~31}:
            row = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, row, 0xFFFFFFFF)
            b.write(addr, row, 0xFFFFFFFF, home=True)
        old = b.image(address, 8)
        await b.issue(0, address)
        await b.until(lambda: b.get("read_miss"), limit=32)
        assert b.get("selected_read_q") == 0
        await b.set(i_sc_valid=1, i_sc_address=base, i_sc_size=3, i_sc_tag=7)
        decision = b.cycles
        assert not b.get("load_block") and not b.get("o_sc_ready")
        # The endpoint can already own the read when the tag reply arrives.
        early = b.get("o_d_valid") if b.get("direct_sent_q") else 0
        await b.tick()
        assert b.get("drain_q") and b.get("load_block")
        assert not (early and b.get("ep_accept"))
        capture = early or b.get("ep_accept")
        await b.wait("o_sc_ready")
        await b.tick()
        await b.set(i_sc_valid=0)

        await b.requests_at_least(1)
        if capture:
            assert capture.bit_count() == 1 and not capture & 1
            ep, req = b.requests[0]
            assert capture == 1 << ep and req[0] == 0 and req[2] == address & ~31
            await b.send_grant(0)
            await b.wait("o_c_valid", capture)
            await b.tick(8)
            assert len(b.requests) == 1 and b.responses == [(0, old, 0)]
            await b.complete(0)
            await b.requests_at_least(2)
        index = int(bool(capture))
        ep, req = b.requests[index]
        assert ep == 0 and req[0] == 4 and req[2] == base
        assert b.get("live") == 1
        # A deferred lookup may hit the new Modified row after SC.
        # Only the overlapping dword changes.
        if not capture and not offset:
            b.expected[0] = new
        await b.finish_atomic(index, sc=True)
        assert b.sc_results == [(1, 0)]
        b.write(base, new, 0xFF)
        if not capture and offset >= 32:
            await b.requests_at_least(2)
            assert b.requests[1][1][0] == 0 and b.requests[1][1][2] == address & ~31
            await b.send_grant(1)
            await b.complete(1)
        await b.until(lambda: len(b.responses) == 1, limit=128)
        await b.issue(1, base)
        await b.until(lambda: len(b.responses) == 2, limit=128)
        assert b.responses[-1] == (1, new, 0)
        if offset:
            await b.issue(2, address)
            await b.until(lambda: len(b.responses) == 3, limit=128)
            assert b.responses[-1] == (2, old, 0)
        await b.quiet()
        dut._log.info(
            "SC_DRAIN offset=%d decision=%d capture=%#x order=%s results=%s",
            offset,
            decision,
            capture,
            [req[0] for _, req in b.requests],
            [(slot, hex(value)) for slot, value, _ in b.responses],
        )


async def _hold_zero_completion(b: ReadOrder, upper_addr: int, op_name: str) -> int:
    """Check upper-sector admission before each stalled C0 edge, then release C0 and U0."""
    assert b.requests[0][0] == 0 and b.requests[0][1][0] == 10
    done = b.completion(0)
    for _ in range(64):
        zero_open = b.get("f_zero_open_q")
        assert zero_open & 1 and b.get("o_c_valid") & 1
        assert not b.get("i_c_ready") & 1 and b.completion(0) == done
        # Sample before the RTL assertion on the accepting edge. The request
        # uses the whole sector even when the lookup has a byte offset.
        req_accept = b.get("ep_request_valid") & b.get("ep_request_ready")
        lookup_addr = b.get("lookup_addr_q")
        if req_accept and lookup_addr >> 5 == upper_addr >> 5:
            assert req_accept.bit_count() == 1 and not req_accept & 1, (
                f"Unexpected endpoint mask {req_accept:#x} while C0 is held"
            )
            raise ReadOrderError(
                f"{op_name}(X+32) accepted on ep {req_accept.bit_length() - 1} "
                f"at cycle {b.cycles} while GetMZero(X) C0 waited: "
                f"lookup_addr={lookup_addr:#x} f_zero_open={zero_open:#x}"
            )
        await b.tick()
    cycle = b.cycles
    await b.release(0)
    return cycle


def _is_two_set_zero_geom(dut: Any) -> bool:
    """Return True only when built as the 64B 1-way 8-endpoint 64B-home bench."""
    try:
        return (
            len(dut.o_d_valid) == 8
            and int(dut.CACHE_BYTES.value) == 64
            and int(dut.WAYS.value) == 1
            and int(dut.HOME_LINE_BYTES.value) == 64
        )
    except AttributeError:
        return False


@cocotb.test()
async def upper_sector_load_before_zero_done(dut: Any) -> None:
    """Check that a load miss after twin eviction waits for Done."""
    if not _is_two_set_zero_geom(dut):
        pytest.skip("requires CACHE_BYTES=64 WAYS=1 MISSES=8 HOME_LINE_BYTES=64")

    x_addr = 0x80000000
    upper_addr = x_addr + 32
    evictor_addr = x_addr + 96

    for hold_c0 in (False, True):
        b = ReadOrder(dut)
        await b.reset()
        c_ready_mask = ((1 << b.endpoints) - 1) & (~1 if hold_c0 else ~0)
        await b.set(
            i_read_ready=1,
            i_d_ready=(1 << b.endpoints) - 1,
            i_w_ready=0,
            i_c_ready=c_ready_mask,
            i_atomic_protected=1,
        )
        for addr in (x_addr, upper_addr, evictor_addr):
            pattern = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, pattern, 0xFFFFFFFF)
            b.write(addr, pattern, 0xFFFFFFFF, home=True)

        # Issue cbo.zero(X) after o_store_ready is asserted for one cycle.
        await b.wait("o_store_ready")
        await b.tick()
        b.write(x_addr, 0, 0xFFFFFFFF)
        b.write(upper_addr, 0, 0xFFFFFFFF)
        await b.set(
            i_address=x_addr,
            i_write_mask=255,
            i_write_zero=1,
            i_write_data=0,
        )
        await b.tick()
        await b.set(i_write_mask=0, i_write_zero=0)

        await b.requests_at_least(1)
        ep0, req0 = b.requests[0]
        assert ep0 == 0 and req0[0] == 10 and req0[2] == x_addr, b.requests
        getmzero_d_cycle = b.cycles
        b.write(x_addr, 0, 0xFFFFFFFF, home=True)
        b.write(upper_addr, 0, 0xFFFFFFFF, home=True)
        await b.send_grant(0, opcode=6)  # GrantMZero

        c0_transfer_cycle: int | None = None
        for _ in range(256):
            c0_fire = bool(b.get("o_c_valid") & c_ready_mask & 1)
            if c0_fire and c0_transfer_cycle is None:
                c0_transfer_cycle = b.cycles
            ready_now = (
                b.get("done_q")
                and not b.get("twin_fill_q")
                and not b.get("store_twin_pending")
                and not b.get("store_count")
            )
            if hold_c0 and ready_now and (b.get("o_c_valid") & 1):
                break
            await b.tick()
            if not hold_c0 and c0_transfer_cycle is not None:
                break
        else:
            raise AssertionError("GetMZero did not install twin and reach Done")

        if not hold_c0:
            # Release ep0 via U in the control run before evicting the twin.
            await b.set(
                i_u_valid=1,
                i_u=pack((9, req0[1]), (6, b.tid(ep0)), (b.p, req0[2])),
            )
            await b.wait("o_u_ready")
            await b.tick()
            await b.set(i_u_valid=0)

        # Fill set 1 with evictor_addr (X+96) to evict the Modified zero twin X+32.
        await b.issue(0, evictor_addr)
        putms: list[tuple[int, int]] = []
        handled: set[int] = {0}
        evictor_granted = False
        upper_issued = False
        upper_req_idx: int | None = None
        upper_d_cycle: int | None = None

        for _ in range(512):
            cur_mask = ((1 << b.endpoints) - 1) & (
                ~1 if (hold_c0 and c0_transfer_cycle is None) else ~0
            )
            await b.set(i_c_ready=cur_mask)
            if (b.get("o_c_valid") & cur_mask & 1) and c0_transfer_cycle is None:
                c0_transfer_cycle = b.cycles

            if b.get("o_w_valid"):
                put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                b.write(put[3], put[4], 0xFFFFFFFF, home=True)
                putms.append((put[3], put[4]))
                await b.set(i_w_ready=1)
                await b.tick()
                await b.set(i_w_ready=0)
                await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
                await b.wait("o_wa_ready")
                await b.tick()
                await b.set(i_wa_valid=0)
                continue

            # Check for newly accepted requests on endpoints > 0.
            for idx in range(len(b.requests)):
                if idx in handled:
                    continue
                ep, req = b.requests[idx]
                if not evictor_granted and req[2] == evictor_addr:
                    assert ep > 0 and req[0] == 0
                    await b.send_grant(idx)
                    await b.complete(idx)
                    await b.set(i_c_ready=cur_mask)
                    handled.add(idx)
                    evictor_granted = True
                elif upper_issued and req[2] == upper_addr and upper_req_idx is None:
                    assert req[0] == 0 and ep != 0  # GetS
                    upper_req_idx = idx
                    upper_d_cycle = b.cycles

            if (
                evictor_granted
                and not upper_issued
                and not b.get("o_w_valid")
                and not b.get("wb_valid")
                and any(addr == upper_addr for addr, _ in putms)
                and any(slot == 0 for slot, _, _ in b.responses)
            ):
                assert len(putms) == 1 and putms[0] == (upper_addr, 0)
                if hold_c0:
                    assert c0_transfer_cycle is None and (b.get("o_c_valid") & 1)
                await b.issue(1, upper_addr)
                upper_issued = True
                if hold_c0:
                    c0_transfer_cycle = await _hold_zero_completion(
                        b, upper_addr, "GetS"
                    )
                continue

            if upper_issued and upper_req_idx is not None:
                await b.send_grant(upper_req_idx)
                await b.complete(upper_req_idx)
                handled.add(upper_req_idx)
                break

            await b.tick()
        else:
            raise AssertionError(
                f"hold_c0={hold_c0}: did not observe evict/upper sequence: "
                f"reqs={b.requests} putms={putms} wb={b.get('wb_valid')}"
            )

        await b.set(i_wa_valid=0, i_c_ready=(1 << b.endpoints) - 1)
        await b.checked()
        await b.quiet()
        assert b.responses[-1] == (1, 0, 0)
        assert c0_transfer_cycle is not None and upper_d_cycle is not None
        dut._log.info(
            "ZERO_UPPER_LOAD hold_c0=%d getmzero_d=%d c0=%d putm=%s upper_d=%d upper_ep=%d",
            int(hold_c0),
            getmzero_d_cycle,
            c0_transfer_cycle,
            [(hex(a), d) for a, d in putms],
            upper_d_cycle,
            b.requests[upper_req_idx][0] if upper_req_idx is not None else -1,
        )
        assert c0_transfer_cycle < upper_d_cycle


@cocotb.test()
async def upper_sector_store_before_zero_done(dut: Any) -> None:
    """Check that a store miss after twin eviction waits for Done."""
    if not _is_two_set_zero_geom(dut):
        pytest.skip("requires CACHE_BYTES=64 WAYS=1 MISSES=8 HOME_LINE_BYTES=64")

    x_addr = 0x80000000
    upper_addr = x_addr + 32
    evictor_addr = x_addr + 96
    evictor_byte = 0x5A
    upper_byte = 0xA5

    for hold_c0 in (False, True):
        b = ReadOrder(dut)
        await b.reset()
        c_ready_mask = ((1 << b.endpoints) - 1) & (~1 if hold_c0 else ~0)
        await b.set(
            i_read_ready=1,
            i_d_ready=(1 << b.endpoints) - 1,
            i_w_ready=0,
            i_c_ready=c_ready_mask,
            i_atomic_protected=1,
        )
        for addr in (x_addr, upper_addr, evictor_addr):
            pattern = sum(b.word(addr + 8 * d) << (64 * d) for d in range(4))
            b.write(addr, pattern, 0xFFFFFFFF)
            b.write(addr, pattern, 0xFFFFFFFF, home=True)

        # 1. cbo.zero(X) emits GetMZero(X) on ep0; GrantMZero installs lower X and twin X+32.
        await b.wait("o_store_ready")
        await b.tick()
        b.write(x_addr, 0, 0xFFFFFFFF)
        b.write(upper_addr, 0, 0xFFFFFFFF)
        await b.set(
            i_address=x_addr,
            i_write_mask=255,
            i_write_zero=1,
            i_write_data=0,
        )
        await b.tick()
        await b.set(i_write_mask=0, i_write_zero=0)

        await b.requests_at_least(1)
        ep0, req0 = b.requests[0]
        assert ep0 == 0 and req0[0] == 10 and req0[2] == x_addr, b.requests
        getmzero_d_cycle = b.cycles
        b.write(x_addr, 0, 0xFFFFFFFF, home=True)
        b.write(upper_addr, 0, 0xFFFFFFFF, home=True)
        await b.send_grant(0, opcode=6)  # GrantMZero

        c0_transfer_cycle: int | None = None
        for _ in range(256):
            if (b.get("o_c_valid") & c_ready_mask & 1) and c0_transfer_cycle is None:
                c0_transfer_cycle = b.cycles
            ready_now = (
                b.get("done_q")
                and not b.get("twin_fill_q")
                and not b.get("store_twin_pending")
                and not b.get("store_count")
            )
            if hold_c0 and ready_now and (b.get("o_c_valid") & 1):
                break
            await b.tick()
            if not hold_c0 and c0_transfer_cycle is not None:
                break
        else:
            raise AssertionError("GetMZero did not install twin and reach Done")

        if not hold_c0:
            await b.set(
                i_u_valid=1,
                i_u=pack((9, req0[1]), (6, b.tid(ep0)), (b.p, req0[2])),
            )
            await b.wait("o_u_ready")
            await b.tick()
            await b.set(i_u_valid=0)

        # 2. Issue store to X+96 (borrows nonzero endpoint when C0 is held) to evict X+32.
        await b.wait("o_store_ready")
        await b.tick()
        b.write(evictor_addr, evictor_byte, 0x01)
        await b.set(
            i_address=evictor_addr,
            i_write_mask=0x01,
            i_write_zero=0,
            i_write_data=evictor_byte,
        )
        await b.tick()
        await b.set(i_write_mask=0)

        putms: list[tuple[int, int]] = []
        handled: set[int] = {0}
        evictor_granted = False
        upper_issued = False
        upper_req_idx: int | None = None
        upper_d_cycle: int | None = None
        evictor_ep = -1

        for _ in range(512):
            cur_mask = ((1 << b.endpoints) - 1) & (
                ~1 if (hold_c0 and c0_transfer_cycle is None) else ~0
            )
            await b.set(i_c_ready=cur_mask)
            if (b.get("o_c_valid") & cur_mask & 1) and c0_transfer_cycle is None:
                c0_transfer_cycle = b.cycles

            if b.get("o_w_valid"):
                put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                b.write(put[3], put[4], 0xFFFFFFFF, home=True)
                putms.append((put[3], put[4]))
                await b.set(i_w_ready=1)
                await b.tick()
                await b.set(i_w_ready=0)
                await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
                await b.wait("o_wa_ready")
                await b.tick()
                await b.set(i_wa_valid=0)
                continue

            for idx in range(len(b.requests)):
                if idx in handled:
                    continue
                ep, req = b.requests[idx]
                if not evictor_granted and req[2] == evictor_addr:
                    assert req[0] == 1 and (ep > 0 if hold_c0 else ep == 0)
                    evictor_ep = ep
                    await b.send_grant(idx, opcode=2)  # GrantM
                    b.write(evictor_addr, evictor_byte, 0x01, home=True)
                    await b.complete(idx)
                    await b.set(i_c_ready=cur_mask)
                    handled.add(idx)
                    evictor_granted = True
                elif upper_issued and req[2] == upper_addr and upper_req_idx is None:
                    assert req[0] == 1  # GetM
                    upper_req_idx = idx
                    upper_d_cycle = b.cycles

            if (
                evictor_granted
                and not upper_issued
                and not b.get("o_w_valid")
                and not b.get("wb_valid")
                and not b.get("store_count")
                and any(addr == upper_addr for addr, _ in putms)
                and b.get("o_store_ready")
            ):
                assert len(putms) == 1 and putms[0] == (upper_addr, 0)
                if hold_c0:
                    assert c0_transfer_cycle is None and (b.get("o_c_valid") & 1)
                await b.tick()
                b.write(upper_addr, upper_byte, 0x01)
                await b.set(
                    i_address=upper_addr,
                    i_write_mask=0x01,
                    i_write_zero=0,
                    i_write_data=upper_byte,
                )
                await b.tick()
                await b.set(i_write_mask=0)
                upper_issued = True
                if hold_c0:
                    c0_transfer_cycle = await _hold_zero_completion(
                        b, upper_addr, "GetM"
                    )
                continue

            if upper_issued and upper_req_idx is not None:
                await b.send_grant(upper_req_idx, opcode=2)  # GrantM
                b.write(upper_addr, upper_byte, 0x01, home=True)
                await b.complete(upper_req_idx)
                handled.add(upper_req_idx)
                break

            await b.tick()
        else:
            raise AssertionError(
                f"hold_c0={hold_c0}: did not observe evict/upper store sequence: "
                f"reqs={b.requests} putms={putms} wb={b.get('wb_valid')}"
            )

        await b.set(i_wa_valid=0, i_c_ready=(1 << b.endpoints) - 1)
        # Drain pending store installation and read back X, X+32 (all 4 dwords) and X+96.
        for _ in range(256):
            if b.get("o_w_valid"):
                put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                b.write(put[3], put[4], 0xFFFFFFFF, home=True)
                await b.set(i_w_ready=1)
                await b.tick()
                await b.set(i_w_ready=0)
                await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
                await b.wait("o_wa_ready")
                await b.tick()
                await b.set(i_wa_valid=0)
            if not b.get("store_count") and not b.get("live") and not b.get("wb_valid"):
                break
            await b.tick()
        else:
            raise AssertionError("store buffers did not drain before readback")

        expected_x_dwords: list[int] = [0, upper_byte, 0, 0, 0]
        await b.issue(0, x_addr)
        for dword_idx in range(4):
            await b.issue(1 + dword_idx, upper_addr + 8 * dword_idx)
        await b.issue(5, evictor_addr)

        # Service misses on readback while keeping WB drained.
        readback_handled = set(handled)
        for _ in range(512):
            if b.get("o_w_valid"):
                put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                b.write(put[3], put[4], 0xFFFFFFFF, home=True)
                await b.set(i_w_ready=1)
                await b.tick()
                await b.set(i_w_ready=0)
                await b.set(i_wa_valid=1, i_wa=put_ack(b, put, False))
                await b.wait("o_wa_ready")
                await b.tick()
                await b.set(i_wa_valid=0)
                continue
            for idx in range(len(b.requests)):
                if idx not in readback_handled:
                    await b.send_grant(idx)
                    await b.complete(idx)
                    readback_handled.add(idx)
            if (
                not b.expected
                and not b.get("o_w_valid")
                and not b.get("wb_live")
                and not b.get("live")
            ):
                break
            await b.tick()

        await b.checked()
        await b.quiet()
        got_by_id = {slot: data for slot, data, err in b.responses[-6:] if err == 0}
        assert [got_by_id[s] for s in range(5)] == expected_x_dwords, got_by_id
        assert c0_transfer_cycle is not None and upper_d_cycle is not None
        dut._log.info(
            "ZERO_UPPER_STORE hold_c0=%d getmzero_d=%d c0=%d evictor_ep=%d putm=%s "
            "upper_d=%d upper_ep=%d x32_dw0=%#x",
            int(hold_c0),
            getmzero_d_cycle,
            c0_transfer_cycle,
            evictor_ep,
            [(hex(a), d) for a, d in putms],
            upper_d_cycle,
            b.requests[upper_req_idx][0] if upper_req_idx is not None else -1,
            got_by_id[1],
        )
        assert c0_transfer_cycle < upper_d_cycle


@cocotb.test(skip=_GRANT_ENDPOINTS < 3)
async def fill_lookup_during_write(dut: Any) -> None:
    """Distinguish a real second tag read from a queued or serialized grant."""
    b = AttachedMemory(dut)
    a = 0x80000000
    for different, reset in ((True, False), (False, False), (True, True)):
        await b.reset()
        await b.issue(0, a)
        await b.issue(1, a + 0x1000 + 32 * different)
        await b.requests_at_least(2)
        first, second = (ep for ep, _ in b.requests)
        assert first != second and first and second
        await b.send_grant(0)
        await b.send_grant(1)
        await b.wait("array_update_phase")
        assert b.get("update_ready") and not b.get("array_ready")
        await b.tick()
        assert b.get("grant_valid") and b.get("grant_pick") == second
        assert not b.get("update_ready") and not b.get("grant_install")
        assert b.get("array_ready") == b.get("overlap_grant") == different
        assert b.get("grant_accept") == different
        await b.tick()
        assert b.get("write_commit") and b.get("grant_install")
        assert b.get("ep_install") == 1 << first
        assert b.get("next_grant_q") == different
        assert not b.get("o_c_valid")
        if reset:
            # Drop the first commit and the second lookup together. Reuse
            # the original slot and require a fresh D for the written set.
            await b.reset()
            assert not b.get("write_commit") and not b.get("o_c_valid")
            await b.issue(0, a)
            await b.requests_at_least(1)
            await b.send_grant(0)
            await b.complete(0)
        else:
            await b.tick()
            assert b.get("phase_q") == (2 if different else 0)
            if different:
                assert b.get("grant_ep_q") == second
                assert b.get("array_valid")
            # Neither C nor the CPU response channel supplies write credit.
            await b.wait("o_c_valid", (1 << first) | (1 << second))
            await b.complete(1)
            await b.complete(0)
        await b.checked()


@cocotb.test(skip=_GRANT_ENDPOINTS < 3)
async def read_and_store_write_handoffs(dut: Any) -> None:
    """Start an independent read behind a masked hit and a store behind its fill."""
    a = 0x80000000
    for different in (True, False):
        b = AttachedMemory(dut)
        await b.reset()
        await b.store(a, 0x1122334455667788)
        await b.requests_at_least(1)
        await b.send_grant(0)
        await b.complete(0)
        await b.store(a, 0xAA00BB00CC00DD00, 0xAA)
        await b.wait("phase_q", 1)
        assert b.get("operation_q") == 1
        await b.issue(0, a + 0x1000 + 32 * different)
        await b.wait("array_update_phase")
        await b.wait("update_ready")
        await b.tick()
        assert b.get("overlap_read") == different
        await b.tick()
        assert b.get("store_pop") and b.get("next_read_q") == different
        await b.requests_at_least(2)
        await b.send_grant(1)
        await b.store(a + 8, 0xBADC0FFEE, 0x1F)
        await b.wait("array_update_phase")
        await b.wait("update_ready")
        await b.tick()
        assert b.get("overlap_store") == different
        await b.tick()
        assert b.get("grant_install") and b.get("next_store_q") == different
        await b.wait("o_pending_store", 0)
        assert b.installed == 3
        await b.complete(1)
        await b.issue(1, a)
        await b.issue(2, a + 8)
        await b.checked()
        assert len(b.requests) == 2


@cocotb.test(skip=_GRANT_ENDPOINTS < 3)
async def local_sc_retries_until_borrowed_store_release(dut: Any) -> None:
    """Recheck the reservation after a same-line store relinquishes its endpoint."""
    b = AttachedMemory(dut)
    await b.reset()
    address = 0x800340A0
    await b.store(0x80034000, 0x0102030405060708)
    await b.requests_at_least(1)
    await b.store(address, 0x1112131415161718)
    await b.requests_at_least(2)
    assert b.requests[0][0] == 0 and b.requests[1][0] != 0
    await b.grant(0)
    await b.release(0)
    await b.grant(1)
    await b.accept_completion(1)

    # The array has M, but the older owner still holds the sector until U.
    await b.set(
        i_sc_valid=1,
        i_sc_address=address,
        i_sc_size=3,
        i_reservation_valid=1,
        i_reservation_addr=address,
        i_reservation_size=3,
    )
    await b.wait("o_sc_ready")
    await b.tick()
    await b.set(i_sc_valid=0)
    for _ in range(16):
        assert b.get("o_atomic_live") and not b.get("o_sc_result_valid")
        assert len(b.requests) == 2
        await b.tick()
    await b.set(i_reservation_valid=0)
    await b.release(1)
    await b.wait("o_sc_result_valid")
    await b.set(i_sc_result_ready=1)
    await b.tick()
    await b.wait("o_atomic_live", 0)
    assert not b.get("o_sc_write_pending")
    await b.issue(0, address)
    await b.checked()
    assert b.sc_results == [(0, 0)] and len(b.requests) == 2
