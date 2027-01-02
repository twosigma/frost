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

"""Exercise the home with independent hart and memory responders."""

import os
from hashlib import blake2s
from collections.abc import Callable
from typing import Any

import cocotb
import pytest
from cocotb.triggers import Timer

from cocotb_tests.byte_coverage import Cases
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.coherence_oracle import (
    Demand,
    MemoryPort,
    merge,
    reply_keys,
    unpack as unpack,
)

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0

# The first fill TID, coherence_pkg::fill_base(1): one per completion slot
# (12 per hart, 8 DMA credits and 4 prefetch identities) comes first.
FILL_TID_BASE = 24
PREFETCH = 9
GRANT_ACK = 4
CMO_OPCODES = (11, 12, 13)


def parallel_reads(dut: Any) -> bool:
    """Report whether the home reads a demand lookup's ways beside its tags."""
    try:
        dut.array.gen_banked
    except AttributeError:
        return False
    return os.environ.get("FROST_TEST_HOME_PARALLEL", "1") != "0"


class Home:
    """Drive a private cache and memory with independently delayed replies."""

    def __init__(self, dut: Any) -> None:
        """Track data ownership and every external handshake."""
        self.dut = dut
        self.p = len(dut.i_d) - 312 - CTAG_BITS
        self.line = len(dut.i_mem_resp_data) // 8
        self.set_bits = len(dut.array.set_q)
        self.way_bits = (len(dut.array_exclude)).bit_length() - 1
        # Skip both index bits and the tag bits folded into them. Every
        # multiple has the same hashed set, preserving deliberate eviction.
        self.conflict_stride = self.line << (2 * self.set_bits + self.way_bits)
        self.cycle = 0
        self.memory: dict[int, int] = {}
        self.memory_tags: dict[int, int] = {}
        self.pending_tags: dict[int, int] = {}
        self.generation = 0
        self.mem = MemoryPort(dut, self.line)
        self.requests: dict[int, Demand] = {}
        self.history: list[Demand] = []
        self.dma_done: dict[int, bool] = {}
        self.coherent: dict[int, int] = {}
        self.put_keys: dict[int, tuple[int, ...]] = {}
        self.put_images: dict[int, tuple[int, int]] = {}
        self.failed_puts: set[int] = set()
        self.private: dict[int, tuple[int, int]] = {}
        self.private_tags: dict[int, int] = {}
        self.home_current: set[int] = set()
        self.frozen: dict[int, tuple[int, int]] = {}
        self.accepted_puts: set[int] = set()
        self.probes: list[tuple[int, int, int, int]] = []
        self.probe_cycles: list[int] = []
        self.persisted: list[tuple[int, int]] = []
        self.transactions: list[tuple[int, int, int]] = []
        self.acks: list[tuple[int, ...]] = []
        self.read_delay = 3
        self.write_delay = 40
        self.probe_delay = 1  # extra stalled edges after the mandatory one
        self.reservation: tuple[int, int] | None = None
        self.errors: set[int] = set()
        self.probe_errors: set[int] = set()
        self.responses: list[tuple[int, int, int, int, int, bool]] = []
        self.replies: list[tuple[int, int]] = []
        self.arrivals: list[tuple[int, str, int]] = []
        self.write_fills = 0
        self.allocations: list[tuple[int, int]] = []
        # Grants for source 3, which the bench takes when they are presented,
        # as the prefetcher does.
        self.prefetch_grants: list[tuple[int, ...]] = []
        # Called after each clock edge with the registered state updated.
        self.observers: list[Callable[[], None]] = []
        self.before_edge: list[Callable[[], None]] = []

    def set_index(self, address: int) -> int:
        """Compute the home row from a physical byte address."""
        line = address // self.line
        mask = (1 << self.set_bits) - 1
        tag_low = (line >> (self.set_bits + self.way_bits)) & mask
        return (line & mask) ^ int(f"{tag_low:0{self.set_bits}b}"[::-1], 2)

    def set_modified(self, address: int, data: int) -> None:
        """Install private bytes and mark them owed to the home."""
        self.cut(address)
        self.coherent[address] = data
        self.private[address] = (3, data)
        self.home_current.discard(address)

    def reserve(self, address: int, size: int) -> None:
        """Seed a specific LR.W or LR.D at a physical byte address."""
        assert size in (2, 3) and address % (1 << size) == 0
        self.reservation = (address, size)

    def cut(self, sector: int) -> None:
        """Cut the whole reservation set on a conflict or invalidation."""
        if self.reservation and self.reservation[0] & -32 == sector:
            self.reservation = None

    def check_sc(
        self, requester: int, q: int, address: int, offset: int, size: int
    ) -> bool:
        """Check the acquisition identity before consulting the LR reservation."""
        assert q in self.requests
        op = self.requests[q]
        assert op.opcode == 4 and op.sc_success is None and op.tid is None
        assert (requester, address, offset, size) == (
            op.q >> 7,
            op.address,
            op.offset,
            op.size,
        )
        op.sc_success = self.reservation == (address + offset, size)
        self.reservation = None
        return op.sc_success

    def value(self, address: int) -> int:
        """Compute bytes from initial contents, local stores and ordered writes."""
        return self.coherent.get(address, self.expected(address))

    def check_channels(self, grant: tuple[int, ...]) -> None:
        """Track external D generations independently of home scheduling."""
        if self.get("o_u_valid"):
            u = unpack(self.get("o_u"), (9, 6, self.p))
            op = self.requests[u[0]]
            assert op.done and (op.q, op.tid, op.address) == u, (op, u)
            if self.get("i_u_ready"):
                op.release(u)
                del self.requests[op.q]
        if self.get("i_c_valid") and self.get("o_c_ready"):
            c = unpack(self.get("i_c"), (9, 6, self.p, 2, 1))
            op = self.requests[c[0]]
            written = op.opcode in (1, 3, 10) or op.sc_success is True
            # The DMA port permits either write_done value on a write ack.
            if op.opcode == 8:
                written = self.dma_done.pop(op.q, True)
            op.complete(c, written and not op.error)
        if self.get("o_g_valid"):
            op = self.requests[grant[1]]
            op.check_grant(grant, self.line)
            assert all(other.tid != grant[2] for other in self.requests.values())
            if self.get("i_g_ready"):
                op.tid = grant[2]
                if op.opcode == 8 and not op.error:
                    self.cut(op.address)
                    self.coherent[op.address] = merge(
                        self.value(op.address), op.data, op.mask
                    )
                if op.opcode == 10 and not op.error:
                    for addr in range(op.address, op.address + self.line, 32):
                        self.cut(addr)
                        self.coherent[addr] = 0
        if self.get("i_d_valid") and self.get("o_d_ready"):
            op = Demand.decode(self.get("i_d"), self.p)
            assert op.q not in self.requests and op.address % 32 == 0
            op.image = self.value(op.address)
            op.error = op.opcode not in (8, 9) and (
                op.address & -self.line in self.errors
                or op.address in self.probe_errors
            )
            self.requests[op.q] = op
            self.history.append(op)

    def check_put_ack(self, ack: tuple[int, ...]) -> None:
        """Freeze both the dirty image and its cancellation debt on error."""
        slot = ack[1]
        assert (
            slot in self.put_keys
            and slot in self.frozen
            and slot not in self.failed_puts
        )
        assert ack[:-1] == self.put_keys[slot], (ack, self.put_keys[slot])
        assert self.frozen[slot] == self.put_images[slot]
        if ack[-1]:
            self.failed_puts.add(slot)
            return
        self.accepted_puts.discard(slot)
        del self.put_keys[slot], self.frozen[slot], self.put_images[slot]

    def get(self, name: str) -> int:
        """Read a signal."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Set inputs before sampling handshakes."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    def initial(self, address: int) -> int:
        """Use the complete physical sector and reset generation for each lane."""
        return int.from_bytes(
            b"".join(
                blake2s(
                    (address + i).to_bytes(8, "little")
                    + self.generation.to_bytes(4, "little")
                ).digest()
                for i in range(0, self.line, 32)
            ),
            "little",
        )

    def expected(self, address: int) -> int:
        """Read the memory model's addressed sector."""
        base = address & -self.line
        data = self.memory.get(base, self.initial(base))
        return (data >> (8 * (address - base))) & ((1 << 256) - 1)

    async def reset(self, cycles: int = 2) -> None:
        """Reset all ownership and wait for tag initialization."""
        self.generation += 1
        self.requests.clear()
        self.dma_done.clear()
        self.coherent.clear()
        self.memory.clear()
        self.memory_tags.clear()
        self.pending_tags.clear()
        self.responses.clear()
        self.mem.live.clear()
        self.private.clear()
        self.private_tags.clear()
        self.frozen.clear()
        self.put_keys.clear()
        self.put_images.clear()
        self.failed_puts.clear()
        self.reservation = None
        self.accepted_puts.clear()
        self.home_current.clear()
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.set(i_rst=1)
        await self.tick(cycles)
        await self.set(i_rst=0, i_p_ready=1, i_wa_ready=1, i_mem_req_ready=1)
        await self.tick(20)

    async def tick(self, count: int = 1) -> None:
        """Advance clocks while independently servicing probes and memory."""
        for _ in range(count):
            next_put = None
            drop_put = False
            memory = next((r for r in self.responses if r[0] <= self.cycle), None)
            reply = (
                self.replies[0]
                if self.replies and self.replies[0][0] <= self.cycle
                else None
            )
            await self.set(
                i_clk=0,
                i_mem_resp_valid=int(memory is not None),
                i_mem_resp_id=memory[1] if memory else 0,
                i_mem_resp_data=memory[2] if memory else 0,
                i_mem_resp_ctag=self.memory_tags.get(memory[4], 0)
                if memory and not memory[5]
                else 0,
                i_mem_resp_error=memory[3] if memory else 0,
                i_r_valid=int(reply is not None),
                i_r=reply[1] if reply else 0,
                i_r_key=reply_keys(
                    reply[1] if reply else 0, self.p, len(self.dut.i_r_key)
                ),
            )
            if self.failed_puts:
                assert self.get("o_fatal")
                for failed in self.failed_puts:
                    assert self.frozen[failed] == self.put_images[failed]
            # W wins a simultaneous claim. A later P cannot absorb that slot.
            accepted = self.get("i_w_valid") and self.get("o_w_ready")
            if accepted:
                hart, put_slot, epoch, address, data, _, _ = unpack(
                    self.get("i_w"), (1, 1, 1, self.p, 256, 1, CTAG_BITS)
                )
                assert (hart, epoch) == (0, 0) and put_slot not in self.put_keys
                assert self.frozen[put_slot] == (address, data)
                self.accepted_puts.add(put_slot)
                self.put_keys[put_slot] = (
                    hart,
                    put_slot,
                    epoch,
                    address,
                    0,
                    FILL_TID_BASE + self.mem.fills + put_slot,
                )
                self.put_images[put_slot] = (address, data)
                self.coherent[address] = data
                drop_put = True
            if self.get("array_updated"):
                token = self.get("array_updated_token")
                if token < len(self.dut.engine_idle):
                    self.persisted.append(
                        (self.cycle, self.get("engine_tid") >> (6 * token) & 63)
                    )
            if self.get("array_data_valid"):
                token = self.get("array_data_token")
                engines = len(self.dut.engine_idle)
                # Fill tokens follow the engines; fill TIDs follow the
                # completion slots.
                tid = (
                    (self.get("engine_tid") >> (6 * token)) & 63
                    if token < engines
                    else FILL_TID_BASE + token - engines
                )
                self.arrivals.append((self.cycle, "data", tid))
            if self.get("array_response") and self.get("decision_fill"):
                self.allocations.append(
                    (self.get("array_query"), self.get("array_way"))
                )
            if reply and self.get("o_r_ready"):
                tid = unpack(
                    reply[1],
                    (2, 6, 1, 1, self.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
                )[1]
                self.arrivals.append((self.cycle, "reply", tid))
                self.replies.pop(0)
            if self.get("o_p_valid") and self.get("i_p_ready"):
                op, tid, epoch, address, requester, reason, q, offset, size = unpack(
                    self.get("o_p"), (2, 6, 1, self.p, 2, 2, 9, 5, 3)
                )
                self.probes.append((op, address, reason, tid))
                self.probe_cycles.append(self.cycle)
                state, data = self.private.get(address, (0, 0))
                slot = next(
                    (s for s, item in self.frozen.items() if item[0] == address), None
                )
                sc_valid = False
                if op == 2:
                    assert reason == 3 and epoch == 0
                    sc_valid = self.check_sc(requester, q, address, offset, size)
                elif op == 1:
                    self.cut(address)
                absorbed = (
                    slot is not None
                    and op != 2
                    and not (accepted and slot in self.accepted_puts)
                )
                if absorbed:
                    assert slot not in self.accepted_puts, (
                        "probe crossed an accepted Put"
                    )
                dirty = (
                    state == 3
                    and (op != 3 or address not in self.home_current)
                    or absorbed
                ) and op != 2
                if absorbed:
                    assert slot is not None
                    data = self.frozen[slot][1]
                    assert slot not in self.put_keys and epoch == 0
                    self.put_keys[slot] = (0, slot, 0, address, 1, tid)
                    self.put_images[slot] = (address, data)
                    self.coherent[address] = data
                if reason != 2 and q in self.requests:
                    owner = self.requests[q]
                    assert owner.address == address
                    owner.image = self.value(address)
                if op == 3 and state == 3 and not absorbed:
                    self.home_current.add(address)
                elif op in (0, 1):
                    self.home_current.discard(address)
                    self.private[address] = (
                        0 if op == 1 else (2 if state else 0),
                        data,
                    )
                resulting_state = self.private.get(address, (0, 0))[0]
                response = pack(
                    (2, 2 if op == 2 else int(dirty)),
                    (6, tid),
                    (1, epoch),
                    (1, 0),
                    (self.p, address),
                    (2, resulting_state),
                    (1, 0),
                    (1, int(dirty)),
                    (256, data if dirty else 0),
                    (1, int(absorbed)),
                    (1, slot or 0),
                    (1, epoch),
                    (1, int(sc_valid)),
                    (1, int(address in self.probe_errors)),
                    (CTAG_BITS, self.private_tags.get(address, 0) if dirty else 0),
                )
                self.replies.append((self.cycle + 1 + self.probe_delay, response))
            if self.get("o_wa_valid") and self.get("i_wa_ready"):
                ack = unpack(self.get("o_wa"), (1, 1, 1, self.p, 1, 6, 1))
                self.acks.append(ack)
                self.check_put_ack(ack)
                if ack[4] and not ack[6]:
                    if self.frozen:
                        slot, (address, data) = next(iter(self.frozen.items()))
                        next_put = pack(
                            (1, 0),
                            (1, slot),
                            (1, 0),
                            (self.p, address),
                            (256, data),
                            (1, 0),
                            (CTAG_BITS, 0),
                        )
                    else:
                        drop_put = True
            if self.get("o_mem_req_valid") and self.get("i_mem_req_ready"):
                address = self.get("o_mem_req_addr")
                request = self.mem.accept(
                    self.get,
                    self.cycle,
                    self.memory.get(address, self.initial(address)),
                )
                if request.write:
                    self.pending_tags[request.ident] = self.get("o_mem_req_ctag")
                    expected_line = sum(
                        self.value(address + i) << (8 * i)
                        for i in range(0, self.line, 32)
                    )
                    assert request.data == expected_line, (request, expected_line)
                delay = self.write_delay if request.write else self.read_delay
                self.transactions.append((self.cycle, int(request.write), address))
                self.responses.append(
                    (
                        self.cycle + max(1, delay),
                        request.ident,
                        request.data,
                        int(address in self.errors),
                        address,
                        request.write,
                    )
                )
            if memory:
                self.responses.remove(memory)
                self.mem.complete(self.get, self.cycle, self.memory, bool(memory[3]))
                if memory[5]:
                    tags = self.pending_tags.pop(memory[1])
                    if not memory[3]:
                        self.memory_tags[memory[4]] = tags
            accepted_read = (
                self.get("o_mem_req_valid")
                and self.get("i_mem_req_ready")
                and not self.get("o_mem_req_write")
            )
            grant = unpack(self.get("o_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
            prefetch_grant = bool(self.get("o_g_valid")) and grant[1] >> 7 == 3
            held_ready = self.get("i_g_ready")
            if prefetch_grant:
                self.prefetch_grants.append(grant)
                await self.set(i_g_ready=1)
            if not self.get("i_rst"):
                self.check_channels(grant)
            for observer in self.before_edge:
                observer()
            await self.set(i_clk=1)
            await self.set(i_clk=0)
            if prefetch_grant:
                await self.set(i_g_ready=held_ready)
            if not self.get("i_rst"):
                self.write_fills += (self.get("o_write_perf_events") >> 7) & 1
                refill = self.get("o_perf_events") >> (len(self.dut.o_perf_events) - 2)
                assert refill.bit_count() == int(accepted_read)
            for observer in self.observers:
                observer()
            if next_put is not None:
                await self.set(i_w_valid=1, i_w=next_put)
            elif drop_put:
                await self.set(i_w_valid=0)
            self.cycle += 1

    def demand(
        self,
        op: int,
        address: int,
        data: int = 0,
        mask: int = 0,
        slot: int = 0,
        non_alloc: int = 0,
        source: int | None = None,
        offset: int = 0,
        sc_size: int = 3,
    ) -> tuple[int, int]:
        """Encode hart or agent requests with disjoint source identities."""
        cmo = op in CMO_OPCODES
        size = 5 if op in (7, 8, PREFETCH) else sc_size
        if cmo:
            size = 0
            q = pack((2, 0), (2, 3), (4, 8), (1, 0))
        elif op in (7, 8):
            src = 2 if source is None else source
            identity = slot if src == 0 else (9 + slot) % 16
            q = pack((2, src), (2, 3), (4, identity), (1, 0))
        elif op == PREFETCH:
            q = pack((2, 3), (2, 3), (4, slot), (1, 0))
        elif op in (5, 6):
            q = pack((2, 0), (2, op - 4), (4, slot), (1, 0))
        else:
            q = slot << 1
        return q, pack(
            (4, op),
            (9, q),
            (self.p, address),
            (5, offset),
            (3, size),
            (32, mask),
            (1, 0),
            (1, non_alloc),
            (1, int(cmo)),
            (256, data),
            (CTAG_BITS, 0),
        )

    async def wait(self, signal: str, limit: int = 2000) -> None:
        """Fail a stalled protocol with its visible state."""
        for _ in range(limit):
            if self.get(signal):
                return
            await self.tick()
        raise AssertionError(
            f"{signal} timed out at {self.cycle}; fatal={self.get('o_fatal')}"
        )

    async def submit(
        self,
        op: int,
        address: int,
        data: int = 0,
        mask: int = 0,
        slot: int = 0,
        non_alloc: int = 0,
        source: int | None = None,
    ) -> None:
        """Admit a request without waiting for grant service."""
        _, request = self.demand(op, address, data, mask, slot, non_alloc, source)
        await self.set(i_d_valid=1, i_d=request)
        await self.wait("o_d_ready")
        await self.tick()
        await self.set(i_d_valid=0)

    async def start(
        self,
        op: int,
        address: int,
        data: int = 0,
        mask: int = 0,
        slot: int = 0,
        non_alloc: int = 0,
        source: int | None = None,
    ) -> tuple[int, ...]:
        """Accept one request and leave its grant held at the home."""
        await self.submit(op, address, data, mask, slot, non_alloc, source)
        await self.wait("o_g_valid")
        return unpack(self.get("o_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))

    async def take_grant(self) -> tuple[int, ...]:
        """Consume one grant while keeping its completion outstanding.

        Grants for source 3 are taken by tick() and never returned here.
        """
        for _ in range(2000):
            grant = unpack(self.get("o_g"), (3, 9, 6, self.p, 256, 1, CTAG_BITS))
            if self.get("o_g_valid") and grant[1] >> 7 != 3:
                break
            await self.tick()
        else:
            raise AssertionError(f"o_g_valid timed out at {self.cycle}")
        await self.set(i_g_ready=1)
        await self.tick()
        await self.set(i_g_ready=0)
        return grant

    async def finish(
        self,
        grant: tuple[int, ...],
        written: bool = False,
        delay: int = 0,
        completion_delay: int = 0,
        release_delay: int = 0,
    ) -> None:
        """Grant, completion and release each permit independent backpressure."""
        payload = self.get("o_g")
        for _ in range(delay):
            await self.tick()
            assert self.get("o_g_valid") and self.get("o_g") == payload
        await self.set(i_g_ready=1)
        await self.tick()
        await self.set(i_g_ready=0)
        await self.complete(grant, written, completion_delay, release_delay)

    async def complete(
        self,
        grant: tuple[int, ...],
        written: bool = False,
        completion_delay: int = 0,
        release_delay: int = 0,
    ) -> None:
        """Complete an accepted grant and return its exact identity."""
        for _ in range(completion_delay):
            await self.tick()
            assert not self.get("o_d_ready")
        op = self.requests[grant[1]]
        assert op.tid is not None and grant[1:4] == (op.q, op.tid, op.address)
        if op.opcode == 8:
            self.dma_done[op.q] = written
        await self.set(
            i_c_valid=1,
            i_c=pack(
                (9, op.q),
                (6, op.tid),
                (self.p, op.address),
                (2, 2 if op.error else 0),
                (1, int(written)),
            ),
        )
        await self.wait("o_c_ready")
        await self.tick()
        await self.set(i_c_valid=0)
        await self.wait("o_u_valid")
        release = self.get("o_u")
        for _ in range(release_delay):
            await self.tick()
            assert self.get("o_u_valid") and self.get("o_u") == release
            assert not self.get("o_d_ready")
        await self.set(i_u_ready=1)
        await self.tick()
        await self.set(i_u_ready=0)

    async def prefetch_grant(self, address: int, slot: int = 0) -> tuple[int, ...]:
        """Wait for the grant of an admitted Prefetch, taken when presented."""
        q = self.demand(PREFETCH, address, slot=slot)[0]
        for _ in range(2000):
            grant = next(
                (g for g in self.prefetch_grants if g[1] == q and g[3] == address), None
            )
            if grant is not None:
                self.prefetch_grants.remove(grant)
                assert grant[0] == GRANT_ACK and grant[4] == 0 and grant[5] == 0
                return grant
            await self.tick()
        raise AssertionError(f"prefetch grant for {address:#x} timed out")

    async def prefetch(
        self, address: int, slot: int = 0, finish: bool = True
    ) -> tuple[int, ...]:
        """Admit a Prefetch and, unless asked not to, complete and release it."""
        await self.submit(PREFETCH, address, slot=slot)
        grant = await self.prefetch_grant(address, slot)
        if finish:
            await self.complete(grant)
        return grant

    async def fills_live(self, count: int) -> None:
        """Wait until a number of fills are live."""
        for _ in range(500):
            if int(self.dut.fill_live_q.value).bit_count() == count:
                return
            await self.tick()
        raise AssertionError(f"{count} fills did not become live")

    def reads_of(self, address: int) -> int:
        """Count the memory reads of the line holding an address."""
        line = address & -self.line
        return len([t for t in self.transactions if not t[1] and t[2] == line])

    async def read(self, address: int, op: int = 0, non_alloc: int = 0) -> int:
        """Complete a read request."""
        grant = await self.start(op, address, non_alloc=non_alloc)
        assert grant[5] == 0
        await self.finish(grant)
        return grant[4]


# Fill phases, in the order of coherence_home's fill_phase_t.
FILL_PHASES = (
    "free",
    "recall",
    "detach",
    "invalidate",
    "invalidate_wait",
    "memory",
    "install",
    "install_wait",
    "ready",
    "fatal",
)


class FillMonitor:
    """Record every fill's phase, response and error flags after each edge."""

    def __init__(self, b: Home) -> None:
        """Sample the fills at construction and after every later clock edge."""
        self.dut = b.dut
        self.fills = len(b.dut.fill_phase_q)
        self.history = [self.sample()]
        b.observers.append(self.observe)

    def sample(self) -> list[tuple[str, int, int]]:
        """Return each fill's phase name, fill_done_q and fill_error_q."""
        done = int(self.dut.fill_done_q.value)
        error = int(self.dut.fill_error_q.value)
        return [
            (
                FILL_PHASES[int(self.dut.fill_phase_q[fill].value)],
                (done >> fill) & 1,
                (error >> fill) & 1,
            )
            for fill in range(self.fills)
        ]

    def observe(self) -> None:
        """Append the state after one edge."""
        self.history.append(self.sample())

    def edges(self, fill: int) -> list[tuple[tuple[str, int, int], ...]]:
        """Return the fill's (before, after) states for every recorded edge."""
        return [
            (self.history[edge - 1][fill], self.history[edge][fill])
            for edge in range(1, len(self.history))
        ]


@cocotb.test()
async def streaming_residency_and_dirty_hits(dut: Any) -> None:
    """Streaming misses preserve three ways and hits merge dirty private bytes."""
    for non_alloc in (0, 1):
        b = Home(dut)
        await b.reset()
        base = 0x80000000
        stride = b.conflict_stride
        for index in range(4):
            address = base + index * stride
            assert await b.read(address) == b.expected(address)
        protected = [address for address, way in b.allocations if way != 0]
        assert len(protected) == 3
        initial_fills = len(b.allocations)
        start = b.cycle
        for index in range(8, 16):
            address = base + index * stride
            assert await b.read(address, 7, non_alloc) == b.expected(address)
        stream_cycles = b.cycle - start
        stream_fills = b.allocations[initial_fills:]
        assert len(stream_fills) == 8
        if non_alloc:
            assert all(way == 0 for _, way in stream_fills)
        before = len(b.allocations)
        start = b.cycle
        for address in protected:
            assert await b.read(address) == b.expected(address)
        misses = len(b.allocations) - before
        dut._log.info(
            "streaming policy=%d dma_cycles=%d hot_read_cycles=%d hot_refills=%d",
            non_alloc,
            stream_cycles,
            b.cycle - start,
            misses,
        )
        assert misses == (0 if non_alloc else 3)
        if not non_alloc:
            continue
        address = protected[0]
        dirty = int.from_bytes(bytes(range(32)), "little")
        b.set_modified(address, dirty)
        assert await b.read(address, 7, 1) == dirty
        assert b.private[address][0] == 3
        dirty = int.from_bytes(bytes(range(32, 64)), "little")
        b.set_modified(address, dirty)
        mask = 0x80000181
        grant = await b.start(8, address, (1 << 256) - 1, mask, non_alloc=1)
        assert not grant[5]
        await b.finish(grant)
        expected = bytearray(dirty.to_bytes(32, "little"))
        for index in range(32):
            if mask & (1 << index):
                expected[index] = 255
        assert await b.read(address) == int.from_bytes(expected, "little")
        assert b.private[address][0] == 0
        assert len(b.allocations) == before
        address = base + 32 * stride
        expected = bytearray(b.expected(address).to_bytes(32, "little"))
        for index in range(32):
            if mask & (1 << index):
                expected[index] = 255
        grant = await b.start(8, address, (1 << 256) - 1, mask, non_alloc=1)
        assert not grant[5]
        await b.finish(grant)
        assert b.allocations[before:] == [(address & -b.line, 0)]
        assert await b.read(address) == int.from_bytes(expected, "little")
        for hot in protected[1:]:
            assert await b.read(hot) == b.expected(hot)
        assert len(b.allocations) == before + 1


@cocotb.test()
async def home_overwrite_while_victim_write_unaccepted(dut: Any) -> None:
    """Reuse streaming way zero with a frozen write stalled through install and U."""
    b = Home(dut)
    if b.line != 64:
        return
    await b.reset()
    assert b.get("array_init_done")
    x = 0x80000080
    if RVY:
        # The DMA write clears the low sector's tags. The high sector
        # retains its fill tags even when a new line replaces this way.
        b.memory_tags[x] = 0b1011
    y = x + b.conflict_stride
    assert b.set_index(x) == b.set_index(y)
    original = b.memory[x] = int.from_bytes(bytes(range(64)), "little")
    b.memory[y] = int.from_bytes(bytes(range(64, 128)), "little")
    low = int.from_bytes(bytes(range(128, 160)), "little")
    high = b.expected(x + 32)
    image = low | (high << 256)
    # The bank appends one byte per granule. Only granule three stays tagged.
    stored = image | (1 << (8 * (b.line + 3)) if RVY else 0)
    full = (1 << 64) - 1
    edges: dict[str, int] = {}
    row = dut.array.gen_banked.gen_bank[0].data_bank.gen_ultra_storage.memory[
        b.set_index(x)
    ]
    deadline = b.cycle + 2048
    transfers: list[tuple[int, str, tuple[int, ...]]] = []
    fill = -1
    wb = -1

    def record(event: str) -> None:
        assert event not in edges, (event, edges)
        edges[event] = b.cycle
        dut._log.info("home edge %d %s", b.cycle, event)

    def before_edge() -> None:
        nonlocal fill, wb
        assert b.cycle < deadline, (edges, transfers)
        assert not b.get("o_fatal") and not b.get("o_wa_valid")
        if b.get("i_d_valid") and b.get("o_d_ready"):
            d = unpack(b.get("i_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
            transfers.append((b.cycle, "D", d[1:3]))
        if b.get("o_g_valid") and b.get("i_g_ready"):
            transfers.append(
                (
                    b.cycle,
                    "G",
                    unpack(b.get("o_g"), (3, 9, 6, b.p, 256, 1, CTAG_BITS))[1:4],
                )
            )
        if b.get("i_c_valid") and b.get("o_c_ready"):
            transfers.append(
                (b.cycle, "C", unpack(b.get("i_c"), (9, 6, b.p, 2, 1))[:3])
            )
        if b.get("o_u_valid") and b.get("i_u_ready"):
            transfers.append((b.cycle, "U", unpack(b.get("o_u"), (9, 6, b.p))))
        if (
            b.get("array_response")
            and b.get("decision_fill")
            and b.get("array_query") == y
        ):
            assert b.get("array_way") == 0 and not (b.get("array_exclude") & 1)
            assert b.get("array_state") == 3 and b.get("array_addr") == x
            assert not b.get("wb_valid_q") and not b.get("fill_live_q")
            fill, wb = b.get("fill_free_index"), b.get("wb_free_index")
            record("displace X")

        a = dut.array
        if int(a.update_fire.value) and int(a.i_update_addr.value) == y:
            assert int(a.i_update_token.value) == len(dut.engine_idle) + fill
            assert int(a.i_update_way.value) == 0 and int(
                a.write_set.value
            ) == b.set_index(x)
            assert (
                int(a.i_update_mask.value) == full
                and int(a.i_update_data.value) == b.memory[y]
            )
            assert edges["freeze"] < b.cycle
            record("update")
        if (
            fill >= 0
            and b.get("array_updated")
            and b.get("array_updated_token") == len(dut.engine_idle) + fill
        ):
            phase = FILL_PHASES[int(dut.fill_phase_q[fill].value)]
            if phase == "install_wait" and "update" in edges and "install" not in edges:
                record("install")

        valid = b.get("o_mem_req_valid")
        write = valid and b.get("o_mem_req_write")
        ready = b.get("i_mem_req_ready")
        if "held" in edges and "write" not in edges:
            assert write, "victim offer withdrawn"
        if write:
            assert b.get("o_mem_req_id") == 16 + wb and b.get("o_mem_req_addr") == x
            assert b.get("o_mem_req_data") == image and b.get("o_mem_req_mask") == full
            if RVY:
                assert b.get("o_mem_req_ctag") == 0b1000
            if ready:
                record("write")
            elif "held" not in edges:
                record("held")
        elif valid and ready:
            addr = b.get("o_mem_req_addr")
            if addr == y:
                assert b.get("o_mem_req_id") == fill
                record("read Y")
            elif "displace X" in edges:
                assert addr == x and edges["B"] < b.cycle
                record("refetch")
        if b.get("i_mem_resp_valid"):
            assert not b.get("i_mem_resp_error")
            if b.get("i_mem_resp_id") >= 16:
                assert b.get("i_mem_resp_id") == 16 + wb and "write" in edges
                record("B")
        if (
            b.get("retry_valid")
            and not b.get("retry_park")
            and b.get("decision_addr") == x + 32
        ):
            if "retry" not in edges:
                assert b.get("wb_blocks") == 1 << wb
                record("retry")

    def after_edge() -> None:
        if (
            "read Y" in edges
            and b.cycle == edges["read Y"] + 1024
            and not b.get("i_mem_req_ready")
        ):
            dut.i_mem_req_ready.value = 1
            record("hold expired")
        if "displace X" in edges and "overwrite" not in edges:
            if int(row.value) == b.memory[y]:
                assert (
                    b.cycle
                    == edges["update"] + int(dut.array.DATA_WRITE_LATENCY.value) - 1
                )
                record("overwrite")
            else:
                assert int(row.value) == stored
        if b.get("wb_frozen_q"):
            assert b.get("wb_frozen_q") == b.get("wb_valid_q") == 1 << wb
            assert int(dut.wb_addr_q[wb].value) == x
            assert int(dut.wb_data_q[wb].value) == image
            if RVY:
                assert (b.get("wb_ctag_q") >> (4 * wb)) & 0xF == 0b1000
            if "freeze" not in edges:
                record("freeze")
        if "freeze" in edges and "B" not in edges:
            assert b.get("wb_frozen_q") == 1 << wb and b.memory[x] == original

    async def finish(slot: int, addr: int, expected: int | None) -> int:
        nonlocal deadline
        grant = await b.take_grant()
        op = 8 if expected is None else 7
        q = b.demand(op, addr, slot=slot)[0]
        assert grant[1] == q and grant[3] == addr and not grant[5]
        assert grant[0] == (GRANT_ACK if expected is None else 3)
        if expected is not None:
            assert grant[4] == expected
        await b.complete(grant, written=expected is None)
        assert [(name, key) for _, name, key in transfers] == [
            ("D", (q, addr)),
            ("G", grant[1:4]),
            ("C", grant[1:4]),
            ("U", grant[1:4]),
        ]
        dut._log.info("home %s", transfers)
        transfers.clear()
        deadline = b.cycle + 2048
        return grant[2]

    b.before_edge.append(before_edge)
    b.observers.append(after_edge)
    await b.submit(8, x, low, (1 << 32) - 1, non_alloc=1)
    await finish(0, x, None)
    assert b.allocations == [(x, 0)]
    start = len(b.probes)
    await b.submit(7, y, slot=1, non_alloc=1)
    for _ in range(2048):
        await b.tick()
        if "read Y" in edges:
            break
    assert "read Y" in edges, edges
    await b.set(i_mem_req_ready=0)
    try:
        await finish(1, y, b.expected(y))
        assert (
            edges["held"]
            <= edges["update"]
            <= edges["overwrite"]
            < edges["install"]
            < b.cycle
        )
        assert "write" not in edges and b.allocations == [(x, 0), (y, 0)]
        assert b.probes[start : start + 2] == [
            (0, addr, 2, FILL_TID_BASE + fill) for addr in (x, x + 32)
        ]
        await b.submit(7, x + 32, slot=2)
    finally:
        await b.set(i_mem_req_ready=1)

    # Keep the memory image unchanged until B. Advance the scheduled response
    # as soon as a real, non-parking retry witnesses the address lock.
    b.write_delay = 256
    await b.tick()
    assert "write" in edges
    for _ in range(255):
        if "retry" in edges:
            break
        await b.tick()
    (response,) = b.responses
    assert response[5] and response[1] == 16 + wb
    b.responses[0] = (b.cycle, *response[1:])
    upper_tid = await finish(2, x + 32, high)
    assert edges["write"] < edges["retry"] < edges["B"] < edges["refetch"]
    await b.submit(7, x, slot=3)
    lower_tid = await finish(3, x, low)
    await b.submit(7, y + 32, slot=4)
    await finish(4, y + 32, b.expected(y + 32))
    await b.tick(64)
    assert [(wr, addr) for _, wr, addr in b.transactions] == [
        (0, x),
        (0, y),
        (1, x),
        (0, x),
    ]
    assert b.memory[x] == image
    service = [
        (cycle, op, addr, tid)
        for cycle, (op, addr, reason, tid) in zip(
            b.probe_cycles[start:], b.probes[start:], strict=True
        )
        if addr & -b.line == x and reason != 2
    ]
    assert [(op, addr, tid) for _, op, addr, tid in service] == [
        (3, x + 32, upper_tid),
        (3, x, lower_tid),
    ]
    assert service[0][0] > edges["refetch"]
    assert not b.responses and not b.replies and not transfers and not b.acks
    assert not (
        b.get("wb_valid_q") or b.get("fill_live_q") or int(dut.completions.live.value)
    )
    dut._log.info(
        "home edges %s memory %s P %s R %s",
        edges,
        b.transactions,
        list(zip(b.probe_cycles, b.probes, strict=True)),
        [r for r in b.arrivals if r[1] == "reply"],
    )


@cocotb.test()
async def streaming_waits_for_its_pinned_way(dut: Any) -> None:
    """Keep one set waiting for its streaming way while another completes."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    await b.submit(7, base, non_alloc=1)
    held = await b.take_grant()
    assert b.allocations == [(base, 0)]
    await b.submit(7, base + b.conflict_stride, slot=1, non_alloc=1)
    await b.tick(100)
    assert not b.get("o_g_valid") and b.allocations == [(base, 0)]
    await b.submit(7, base + b.line, slot=2, non_alloc=1)
    unrelated = await b.take_grant()
    assert unrelated[3] == base + b.line and not unrelated[5]
    await b.complete(unrelated)
    await b.complete(held)
    waiting = await b.take_grant()
    assert waiting[3] == base + b.conflict_stride and not waiting[5]
    await b.complete(waiting)
    assert all(way == 0 for _, way in b.allocations)


@cocotb.test()
async def streaming_write_retries_after_a_new_pin(dut: Any) -> None:
    """Check that a new pin lets just this masked write use a spare way."""
    b = Home(dut)
    if b.line != 64:
        return
    await b.reset()
    base = 0x80000000
    target = base + b.conflict_stride
    await b.submit(7, base, non_alloc=1)
    held = await b.take_grant()
    await b.submit(8, target, 0xAB, 1, slot=1, non_alloc=1)
    await b.tick(50)
    assert b.allocations == [(base, 0)]
    await b.submit(7, base + 32, slot=2)
    for _ in range(2):
        grant = await b.take_grant()
        assert grant[3] in (base + 32, target) and not grant[5]
        if grant[3] == base + 32:
            assert grant[4] == b.expected(base + 32)
        await b.complete(grant)
    assert len(b.allocations) == 2
    assert b.allocations[1][0] == target and b.allocations[1][1] != 0

    # Reuse the released write's slot with just the original pin left.
    await b.submit(7, target + b.conflict_stride, slot=1, non_alloc=1)
    await b.tick(50)
    assert len(b.allocations) == 2 and not b.get("o_g_valid")
    await b.complete(held)
    waiting = await b.take_grant()
    assert b.allocations[2:] == [(target + b.conflict_stride, 0)]
    await b.complete(waiting)
    assert await b.read(target) == (b.expected(target) & ~0xFF) | 0xAB


@cocotb.test()
async def streaming_waits_for_way_zero_beside_a_prefetch_fill(dut: Any) -> None:
    """Check streaming stalls beside a prefetch while way zero is pinned."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    stride = b.conflict_stride
    await b.submit(7, base, non_alloc=1)
    held = await b.take_grant()
    assert held[4] == b.expected(base) and not held[5]
    assert b.allocations == [(base, 0)]

    b.read_delay = 800
    prefetched = base + stride
    await b.prefetch(prefetched)
    await b.fills_live(1)
    assert b.reads_of(prefetched) == 1
    assert b.allocations[-1][0] == prefetched and b.allocations[-1][1] != 0

    waiting_address = base + 2 * stride
    await b.submit(7, waiting_address, slot=1, non_alloc=1)
    await b.tick(40)
    assert not b.get("o_g_valid") and b.reads_of(waiting_address) == 0
    assert int(dut.fill_live_q.value).bit_count() == 1

    b.read_delay = 3
    unrelated_address = base + b.line
    await b.submit(7, unrelated_address, slot=2, non_alloc=1)
    unrelated = await b.take_grant()
    assert unrelated[3] == unrelated_address and not unrelated[5]
    assert unrelated[4] == b.expected(unrelated_address)
    await b.complete(unrelated)
    assert b.reads_of(waiting_address) == 0

    await b.complete(held)
    waiting = await b.take_grant()
    assert waiting[3] == waiting_address and not waiting[5]
    assert waiting[4] == b.expected(waiting_address)
    await b.complete(waiting)
    assert int(dut.fill_live_q.value).bit_count() == 1
    assert all(way == 0 for address, way in b.allocations if address != prefetched)

    await b.tick(820)
    assert not int(dut.fill_live_q.value)
    before = len(b.allocations)
    assert await b.read(prefetched, 7, non_alloc=1) == b.expected(prefetched)
    assert b.reads_of(prefetched) == 1 and len(b.allocations) == before
    assert not b.get("o_fatal")


@cocotb.test()
async def dirty_data_and_dma_masks(dut: Any) -> None:
    """Dirty private bytes reach the L2 before DMA reads or masked writes."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    grant = await b.start(1, address)
    assert grant[0] == 2 and grant[4] == b.expected(address)
    dirty = int.from_bytes(bytes(range(32)), "little")
    b.set_modified(address, dirty)
    await b.finish(grant, written=True, delay=9, completion_delay=11, release_delay=13)
    assert await b.read(address, 7) == dirty
    assert b.private[address][0] == 3
    for opcode in (5, 6, 7):
        grant = await b.start(opcode, address)
        assert grant[0] == 3 and grant[4] == dirty and not grant[5]
        assert b.probes[-1][:3] == (3, address, 0)
        await b.finish(grant)
    payload = (1 << 256) - 1
    mask = 0x80000181
    grant = await b.start(8, address, payload, mask)
    assert grant[0] == 4
    await b.finish(grant)
    expected = bytearray(dirty.to_bytes(32, "little"))
    for index in range(32):
        if mask & (1 << index):
            expected[index] = 255
    assert await b.read(address) == int.from_bytes(expected, "little")
    assert b.private[address][0] == 0
    assert await b.read(address, 7) == int.from_bytes(expected, "little")


@cocotb.test()
async def queued_reader_waits_for_the_snapshot_update(dut: Any) -> None:
    """Discard or rewrite a private sector just after handing its image to the home."""
    for discard in (True, False):
        b = Home(dut)
        await b.reset()
        address = 0x80000100
        first = int.from_bytes(bytes(range(32)), "little")
        following = first ^ (0xFF << 104)
        grant = await b.start(1, address)
        b.set_modified(address, first)
        await b.finish(grant, written=True)
        b.probe_delay = 12
        await b.submit(7, address, slot=0)
        await b.submit(7, address, slot=1)
        # Both demands own a home identity. Change the model only after the
        # first R actually transfers and before its masked write completes.
        for _ in range(200):
            if b.arrivals and b.arrivals[-1][1] == "reply":
                break
            await b.tick()
        else:
            raise AssertionError("first snapshot R did not transfer")
        first_cycle, _, first_tid = b.arrivals[-1]
        assert len(b.probes) == 1 and address in b.home_current
        assert all(tid != first_tid for _, tid in b.persisted)
        if discard:
            b.home_current.remove(address)
            del b.private[address]
        else:
            b.set_modified(address, following)
        await b.wait("o_g_valid")
        held = b.get("o_g")
        for _ in range(14):
            await b.tick()
            assert b.get("o_g_valid") and b.get("o_g") == held
        first_grant = await b.take_grant()
        assert first_grant[2] == first_tid and first_grant[4] == first
        await b.complete(first_grant)
        next_grant = await b.take_grant()
        assert next_grant[2] != first_tid and next_grant[4] == (
            first if discard else following
        )
        await b.complete(next_grant)
        persist_cycle = next(cycle for cycle, tid in b.persisted if tid == first_tid)
        assert first_cycle < persist_cycle < b.probe_cycles[1]
        assert len(b.probes) == 2 and all(
            op == 3 and addr == address for op, addr, _, _ in b.probes
        )


@cocotb.test()
async def dma_read_fill_and_dirty_residency(dut: Any) -> None:
    """Read fills and dirty recalls survive clean reads and later eviction."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    initial = b.expected(address)
    assert await b.read(address, 7) == initial
    assert await b.read(address, 7) == initial
    dirty = int.from_bytes(
        bytes((index * 29 + 3) & 255 for index in range(32)), "little"
    )
    b.set_modified(address, dirty)
    assert await b.read(address, 7) == dirty
    assert b.private[address][0] == 3
    assert await b.read(address, 7) == dirty
    for index in range(1, 9):
        await b.read(address + index * 4096, 7)
    await b.tick(b.write_delay + 2)
    assert b.expected(address) == dirty
    assert await b.read(address, 7) == dirty


@cocotb.test()
async def masked_dma_writes_preserve_dirty_and_sibling_bytes(dut: Any) -> None:
    """Masked writes preserve private dirty bytes and the other shared sector."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    expected = {}
    for sector in range(2):
        address = base + 32 * sector
        expected[address] = b.expected(address)
        assert await b.read(address, 7) == expected[address]
    for dirty in (False, True):
        for sector in range(2):
            address = base + 32 * sector
            if dirty:
                grant = await b.start(1, address)
                expected[address] = int.from_bytes(
                    bytes((17 * index + sector + 41) & 255 for index in range(32)),
                    "little",
                )
                b.set_modified(address, expected[address])
                await b.finish(grant, written=True)
            for mask in (1, 0x80000000, 0xA5A55A5A, 0xFFFFFFFF):
                payload = int.from_bytes(
                    bytes((index * 13 + mask) & 255 for index in range(32)), "little"
                )
                grant = await b.start(8, address, payload, mask)
                assert grant[0] == 4 and grant[4] == 0
                await b.finish(grant, delay=3, completion_delay=2, release_delay=3)
                merged = bytearray(expected[address].to_bytes(32, "little"))
                for index in range(32):
                    if mask & (1 << index):
                        merged[index] = (payload >> (8 * index)) & 255
                expected[address] = int.from_bytes(merged, "little")
                for target, value in expected.items():
                    assert await b.read(target, 7) == value
    for row in sorted({address & -b.line for address in expected}):
        for index in range(1, 9):
            await b.read(row + index * 4096, 7)
    await b.tick(b.write_delay + 2)
    for target, value in expected.items():
        assert b.expected(target) == value
        assert await b.read(target, 7) == value


@cocotb.test()
async def recall_all_sectors_and_keep_victim_lock(dut: Any) -> None:
    """Check dirty reply tags beside clean array tags and refetch ordering through B."""
    b = Home(dut)
    await b.reset()
    addresses = [0x80000000 + n * b.conflict_stride for n in range(9)]
    sibling_tags = 0b1000 if b.line == 64 else 0
    for index, address in enumerate(addresses[:4]):
        if RVY:
            b.memory_tags[address] = sibling_tags | 1
        grant = await b.start(1, address)
        b.set_modified(address, 0xBEEF0000 + index)
        if RVY:
            b.private_tags[address] = index
        if b.line == 64:
            b.private[address + 32] = (2, b.expected(address + 32))
        await b.finish(grant, written=True)
    b.write_delay = 150
    for address in addresses[4:]:
        await b.read(address)
    recalled = {a for _, a, reason, _ in b.probes if reason == 2}
    for address in addresses[:4]:
        assert address in recalled
        if b.line == 64:
            assert address + 32 in recalled
    for index, address in enumerate(addresses[:4]):
        assert await b.read(address, 7) == 0xBEEF0000 + index
        if RVY:
            assert b.memory_tags[address] == sibling_tags | index
    for index, (_, write, address) in enumerate(b.transactions):
        if write:
            start = b.transactions[index][0]
            later_reads = [
                cycle
                for cycle, w, a in b.transactions[index + 1 :]
                if not w and a == address
            ]
            assert not later_reads or later_reads[0] >= start + b.write_delay


@cocotb.test()
async def put_before_dma_service(dut: Any) -> None:
    """W beside a new DMA read owns the sector through ordinary WA."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    dirty = int.from_bytes(bytes(range(32)), "little")
    await b.read(address)
    b.frozen[0] = (address, dirty)
    await b.set(
        i_w_valid=1,
        i_w=pack(
            (1, 0), (1, 0), (1, 0), (b.p, address), (256, dirty), (1, 0), (CTAG_BITS, 0)
        ),
        i_wa_ready=0,
    )
    await b.submit(7, address)
    assert b.get("o_w_ready") and b.get("put_busy") and not b.get("put_issued")
    await b.tick()
    assert b.accepted_puts == {0}
    await b.wait("o_wa_valid")
    await b.tick(10)
    assert not b.probes and not b.get("o_g_valid")
    await b.set(i_wa_ready=1)
    await b.tick()
    assert len(b.acks) == 1 and b.acks[0][3:5] == (address, 0)
    grant = await b.take_grant()
    assert grant[3:6] == (address, dirty, 0)
    await b.complete(grant)


@cocotb.test()
async def absorbed_put_cancellation_and_sc_entitlement(dut: Any) -> None:
    """Absorbed data stays owned through cancellation and SC checks precede self reads."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    await b.read(address)
    await b.read(address + 32)
    b.frozen[0] = (address + 32, 0xFEED0001)
    b.frozen[1] = (address, 0x9876543210)
    # Give the DMA read its engine before presenting W so the probe
    # absorbs this slot even with direct tag launch disabled.
    await b.submit(7, address)
    await b.tick(2)
    assert int(dut.completions.issued_q.value)
    await b.set(
        i_w_valid=1,
        i_w=pack(
            (1, 0),
            (1, 1),
            (1, 0),
            (b.p, address),
            (256, 0x9876543210),
            (1, 0),
            (CTAG_BITS, 0),
        ),
        i_wa_ready=0,
    )
    await b.wait("o_wa_valid")
    ack = b.get("o_wa")
    for _ in range(10):
        await b.tick()
        assert b.get("o_wa_valid") and b.get("o_wa") == ack
        assert not b.get("o_w_ready") and not b.get("o_g_valid")
    await b.set(i_wa_ready=1)
    await b.tick()
    assert b.acks[0][3:5] == (address, 1)
    await b.wait("o_g_valid")
    grant = unpack(b.get("o_g"), (3, 9, 6, b.p, 256, 1, CTAG_BITS))
    assert grant[4] == 0x9876543210
    # The other PutM drains while this grant waits for its requester.
    for _ in range(100):
        if any(ack[1] == 0 and not ack[4] for ack in b.acks):
            break
        await b.tick()
    assert any(ack[1] == 0 and ack[3] == address + 32 and not ack[4] for ack in b.acks)
    assert b.get("o_g_valid")
    await b.finish(grant)
    assert await b.read(address + 32, 7) == 0xFEED0001
    count = len(b.probes)
    grant = await b.start(4, address)
    assert grant[0] == 5
    assert [p[0] for p in b.probes[count:]] == [2]
    await b.finish(grant)
    b.set_modified(address, 0x11223344)
    b.reserve(address, 3)
    count = len(b.probes)
    grant = await b.start(4, address)
    assert grant[0] == 2 and grant[4] == 0x11223344
    assert [p[0] for p in b.probes[count:]] == [2, 0]
    await b.finish(grant, written=True)


@cocotb.test()
async def failed_fill_does_not_reveal_detached_victim(dut: Any) -> None:
    """Check victim invalidation after a failed read fill."""
    b = Home(dut)
    await b.reset()
    for index in range(4):
        address = 0x80000000 + index * b.conflict_stride
        grant = await b.start(1, address)
        b.set_modified(address, 0xCAFE0000 + index)
        await b.finish(grant, written=True)
    failed = 0x80000000 + 4 * b.conflict_stride
    b.errors.add(failed)
    grant = await b.start(0, failed)
    assert grant[5] == 1
    await b.finish(grant)
    for index in range(4):
        address = 0x80000000 + index * b.conflict_stride
        assert await b.read(address, 7) == 0xCAFE0000 + index


@cocotb.test()
async def hashed_collision_recalls_and_writes_physical_victims(dut: Any) -> None:
    """Recall both dirty sectors and write their original physical line addresses."""
    b = Home(dut)
    await b.reset()
    b.probe_delay = 7
    sets = 1 << b.set_bits
    addresses = []
    for tag in range(1, 9):
        reverse = int(f"{tag & (sets - 1):0{b.set_bits}b}"[::-1], 2)
        physical_tag = (tag << b.way_bits) + 1
        addresses.append(0x80000000 + (physical_tag * sets + (1 ^ reverse)) * b.line)
    assert {b.set_index(address) for address in addresses} == {1}
    assert len({address // b.line % sets for address in addresses}) > 1
    expected = {}
    for index, address in enumerate(addresses[:4]):
        line_data = 0
        for offset in range(0, b.line, 32):
            sector = address + offset
            data = (1 << 255) | (index << 16) | sector
            grant = await b.start(1, sector)
            assert not grant[5]
            b.set_modified(sector, data)
            await b.finish(grant, written=True)
            line_data |= data << (8 * offset)
        expected[address] = line_data
    for address in addresses[4:]:
        assert await b.read(address, 7) == b.expected(address)
    await b.tick(200)
    writes = [address for _, write, address in b.transactions if write]
    assert len(writes) == 4 and set(writes) == set(expected), writes
    for address, data in expected.items():
        assert b.memory[address] == data
        for offset in range(0, b.line, 32):
            assert any(probe[1] == address + offset for probe in b.probes)
            assert await b.read(address + offset, 7) == (data >> (8 * offset)) & (
                (1 << 256) - 1
            )


@cocotb.test()
async def clean_probe_error_disposes_identity(dut: Any) -> None:
    """Check clean-error disposal without permission installation."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    await b.read(address)
    b.probe_errors.add(address)
    grant = await b.start(7, address)
    assert grant[5] and not b.get("o_fatal")
    await b.finish(grant)
    b.probe_errors.clear()
    assert await b.read(address, 7) == b.expected(address)


@cocotb.test()
async def completion_pins_retry_without_blocking_unrelated_work(dut: Any) -> None:
    """All pinned ways prevent replacement while another set makes progress."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    stride = b.conflict_stride
    grants = []

    async def admit(slot: int, address: int) -> None:
        _, request = b.demand(0, address, slot=slot)
        await b.set(i_d_valid=1, i_d=request)
        await b.wait("o_d_ready")
        await b.tick()
        await b.set(i_d_valid=0)

    async def take_grant(slot: int) -> tuple[int, ...]:
        await b.wait("o_g_valid")
        grant = unpack(b.get("o_g"), (3, 9, 6, b.p, 256, 1, CTAG_BITS))
        assert grant[1] == slot << 1 and not grant[5]
        await b.set(i_g_ready=1)
        await b.tick()
        await b.set(i_g_ready=0)
        return grant

    async def done(grant: tuple[int, ...], release_delay: int = 0) -> None:
        await b.set(
            i_c_valid=1,
            i_c=pack((9, grant[1]), (6, grant[2]), (b.p, grant[3]), (2, 0), (1, 0)),
        )
        await b.wait("o_c_ready")
        await b.tick()
        await b.set(i_c_valid=0)
        await b.wait("o_u_valid")
        assert unpack(b.get("o_u"), (9, 6, b.p)) == grant[1:4]
        for _ in range(release_delay):
            await b.tick()
            assert not b.get("o_g_valid")
        await b.set(i_u_ready=1)
        await b.tick()
        await b.set(i_u_ready=0)

    for slot in range(4):
        await admit(slot, base + slot * stride)
        grants.append(await take_grant(slot))
    transaction_count = len(b.transactions)
    await admit(4, base + 4 * stride)
    await b.tick(100)
    assert len(b.transactions) == transaction_count and not b.get("o_g_valid")
    await admit(5, base + b.line)
    unrelated = await take_grant(5)
    await done(unrelated)
    await done(grants[0], release_delay=20)
    fifth = await take_grant(4)
    assert fifth[4] == b.expected(base + 4 * stride)
    await done(fifth)
    for grant in grants[1:]:
        await done(grant)


@cocotb.test()
async def missing_put_destination_preserves_dirty_ownership(dut: Any) -> None:
    """Check fatal handling and dirty retention for a nonresident PutM."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    b.frozen[0] = (address, 0xDEADBEEF)
    payload = pack(
        (1, 0),
        (1, 0),
        (1, 0),
        (b.p, address),
        (256, 0xDEADBEEF),
        (1, 0),
        (CTAG_BITS, 0),
    )
    await b.set(i_w_valid=1, i_w=payload)
    await b.wait("o_w_ready")
    await b.tick()
    await b.wait("o_fatal")
    assert b.get("o_fatal_addr") == address
    for _ in range(10):
        await b.tick()
        assert not b.get("o_wa_valid") and not b.get("o_w_ready")
        assert int(dut.put_q[0].value) == payload


@cocotb.test()
async def same_sector_put_waits_for_held_ack(dut: Any) -> None:
    """Require the second lookup to retry while the first slot owns the sector."""
    b = Home(dut)
    await b.reset()
    address = 0x80001000
    images = (
        int.from_bytes(b"\x3c" * 32, "little"),
        int.from_bytes(b"\xa5" * 32, "little"),
    )
    await b.read(address)
    await b.set(i_wa_ready=0)
    # Stress the home interface in isolation. A private cache normally
    # freezes a given dirty sector only once. Offer different bytes in
    # the second slot while the first waits for WA.
    for slot, data in enumerate(images):
        b.frozen[slot] = (address, data)
        await b.set(
            i_w_valid=1,
            i_w=pack(
                (1, 0),
                (1, slot),
                (1, 0),
                (b.p, address),
                (256, data),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await b.wait("o_w_ready")
        await b.tick()
        await b.wait("o_wa_valid")
    assert b.accepted_puts == {0, 1}
    held = b.get("o_wa")
    lookups = 0
    for _ in range(40):
        assert b.get("o_wa_valid") and b.get("o_wa") == held
        assert not b.get("array_updated"), "second slot updated before WA"
        lookups += b.get("array_response")
        await b.tick()
    assert lookups >= 2, "second slot did not retry"
    await b.set(i_wa_ready=1)
    await b.tick()
    assert [ack[1] for ack in b.acks] == [0]
    await b.wait("array_updated")
    await b.wait("o_wa_valid")
    await b.tick()
    assert [ack[1] for ack in b.acks] == [0, 1]
    assert not b.frozen and not b.failed_puts
    assert await b.read(address) == images[1]


@cocotb.test()
async def full_result_pool_keeps_both_put_slots_moving(dut: Any) -> None:
    """Drain two dirty PutM identities while all eight result images wait for G."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    puts = [(base + 0x1000, 0x123456), (base + 0x2000, 0x987654)]
    for address, data in puts:
        grant = await b.start(1, address)
        b.set_modified(address, data)
        await b.finish(grant, written=True)
    for slot, (address, data) in enumerate(puts):
        b.frozen[slot] = (address, data)
        del b.private[address]
    # The held reads hit, so each takes an engine's result image; the primary
    # of a fill would take the forward buffer instead.
    for slot in range(0, 8, b.line // 32):
        assert await b.read(base + 32 * slot) == b.expected(base + 32 * slot)
    for slot in range(8):
        await b.submit(0, base + 32 * slot, slot=slot)
    for _ in range(2000):
        if int(dut.completions.result_valid_q.value).bit_count() == 8:
            break
        await b.tick()
    else:
        raise AssertionError("eight result images did not fill")
    assert b.get("o_g_valid")
    held = b.get("o_g")
    await b.set(i_wa_ready=0)
    for slot, (address, data) in enumerate(puts):
        await b.set(
            i_w_valid=1,
            i_w=pack(
                (1, 0),
                (1, slot),
                (1, 0),
                (b.p, address),
                (256, data),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await b.wait("o_w_ready")
        await b.tick()
    assert b.accepted_puts == {0, 1}
    await b.wait("o_wa_valid")
    held_ack = b.get("o_wa")
    for _ in range(20):
        await b.tick()
        assert b.get("o_wa_valid") and b.get("o_wa") == held_ack
        assert b.get("o_g_valid") and b.get("o_g") == held
    await b.set(i_wa_ready=1)
    for slot, (address, data) in enumerate(puts):
        for _ in range(100):
            if any(
                ack[1] == slot and ack[3] == address and not ack[4] for ack in b.acks
            ):
                break
            await b.tick()
        else:
            raise AssertionError("PutM did not drain behind full G storage")
        assert b.get("o_g_valid") and b.get("o_g") == held
        assert int(dut.completions.result_valid_q.value).bit_count() == 8
    returned = set()
    for _ in range(8):
        grant = await b.take_grant()
        returned.add(grant[3])
        assert grant[4] == b.expected(b.requests[grant[1]].address)
        await b.complete(grant)
    assert returned == {base + 32 * slot for slot in range(8)}
    for address, data in puts:
        assert await b.read(address, 7) == data


@cocotb.test()
async def sibling_completion_pins_share_a_way_until_both_releases(dut: Any) -> None:
    """Keep a shared physical way excluded after only one sector releases it."""
    b = Home(dut)
    if b.line != 64:
        return
    await b.reset()
    base = 0x80000000
    await b.submit(0, base, slot=0)
    lower = await b.take_grant()
    await b.submit(0, base + 32, slot=1)
    upper = await b.take_grant()
    await b.complete(lower)
    for index in range(1, 9):
        grant = await b.start(0, base + index * b.conflict_stride, slot=2)
        await b.finish(grant)
    assert not any(
        addr in (base, base + 32) and reason == 2 for _, addr, reason, _ in b.probes
    )
    await b.complete(upper)
    for index in range(9, 17):
        grant = await b.start(0, base + index * b.conflict_stride, slot=2)
        await b.finish(grant)
    assert any(addr == base and reason == 2 for _, addr, reason, _ in b.probes)


async def fatal_then_reset(dut: Any, reset_cycles: int) -> None:
    """Preserve held ownership at fatal stop and reset the home ownership records."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    for index in range(4):
        address = base + index * b.conflict_stride
        grant = await b.start(1, address)
        b.set_modified(address, 0xDEAD0000 + index)
        await b.finish(grant, written=True)
    b.write_delay = 50000
    await b.submit(0, base + 4 * b.conflict_stride, slot=0)
    first = await b.take_grant()
    await b.set(
        i_c_valid=1,
        i_c=pack((9, first[1]), (6, first[2]), (b.p, first[3]), (2, 0), (1, 0)),
    )
    await b.wait("o_c_ready")
    await b.tick()
    await b.set(i_c_valid=0)
    await b.wait("o_u_valid")
    await b.submit(0, base + b.line, slot=1)
    await b.wait("o_g_valid")
    assert any(response[5] for response in b.responses)
    held_grant, release = b.get("o_g"), b.get("o_u")
    victims = int(dut.wb_valid_q.value)
    assert victims
    await b.set(i_fatal_stop=1)
    for _ in range(12):
        await b.tick()
        assert b.get("o_g_valid") and b.get("o_g") == held_grant
        assert b.get("o_u_valid") and b.get("o_u") == release
        assert int(dut.wb_valid_q.value) == victims
        assert not b.get("o_d_ready") and not b.get("o_w_ready")
    b.responses.clear()
    b.replies.clear()
    b.private.clear()
    b.frozen.clear()
    await b.reset(reset_cycles)
    assert not b.get("o_g_valid") and not b.get("o_u_valid")
    assert not int(dut.wb_valid_q.value)
    assert await b.read(base + b.line) == b.expected(base + b.line)


@cocotb.test()
async def fatal_and_reset_with_held_results_and_dirty_victim(dut: Any) -> None:
    """Preserve held ownership at fatal stop and reset the home ownership records."""
    await fatal_then_reset(dut, 2)


@cocotb.test()
async def fatal_and_single_cycle_reset(dut: Any) -> None:
    """One reset cycle does the same."""
    await fatal_then_reset(dut, 1)


@cocotb.test()
async def fatal_stop_in_engine_done_cycle_allows_idle_slot_drain(dut: Any) -> None:
    """Verify fatal stop in an engine's done cycle does not fire the opcode check after U."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    assert await b.read(base) == b.expected(base)
    while int(dut.fill_live_q.value):
        await b.tick()
    # Hit in L2 so an engine serves the demand and offers its result. Assert
    # i_fatal_stop on the offer cycle so run drops on the same edge that accepts
    # the result into grant_q: that freezes the engine in Result (its done cycle,
    # result_taken_q=1) while G, C and U return the completion slot to Idle,
    # where it loads the idle i_d bus into demand_q.
    await b.submit(0, base)
    await b.wait("engine_result")
    await b.set(i_fatal_stop=1)
    await b.tick()
    assert not b.get("run") and b.get("o_g_valid")
    assert int(dut.engine_idle.value) != (1 << len(dut.engine_idle)) - 1
    grant = unpack(b.get("o_g"), (3, 9, 6, b.p, 256, 1, CTAG_BITS))
    await b.finish(grant)
    _, other = b.demand(7, base + b.line)
    await b.set(i_d_valid=0, i_d=other)
    await b.tick(4)
    assert not b.get("o_fatal")
    assert int(dut.engine_idle.value) != (1 << len(dut.engine_idle)) - 1


@cocotb.test()
async def refill_events_count_held_reads_after_fatal_stop(dut: Any) -> None:
    """Count a buffered read once when accepted after service stops."""
    for opcode in (0, PREFETCH):
        b = Home(dut)
        await b.reset()
        counts = [0, 0]
        width = len(dut.o_perf_events)

        def sample() -> None:
            events = b.get("o_perf_events")
            counts[0] += (events >> (width - 1)) & 1
            counts[1] += (events >> (width - 2)) & 1

        b.observers.append(sample)
        await b.set(i_mem_req_ready=0)
        await b.submit(opcode, 0x80018000)
        await b.wait("o_mem_req_valid")
        await b.tick(5)
        assert counts == [0, 0] and not b.transactions
        await b.set(i_fatal_stop=1)
        await b.tick(3)
        assert not b.get("run") and b.get("o_mem_req_valid")
        await b.set(i_mem_req_ready=1)
        await b.tick(8)
        assert b.reads_of(0x80018000) == 1
        assert counts == ([0, 1] if opcode == PREFETCH else [1, 0])


@cocotb.test()
async def parked_fills_release_engines_and_reenter_under_miss_pressure(
    dut: Any,
) -> None:
    """Parked fills on every fill and retries on every engine keep hits served."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    first = await b.start(0, base)
    await b.finish(first)
    b.read_delay = 1200
    fills, engines = len(dut.fill_live_q), len(dut.engine_idle)
    addresses = [base + (index + 1) * b.line for index in range(fills + engines)]
    for index, address in enumerate(addresses):
        await b.submit(0 if index < 8 else 7, address, slot=index % 8)
    retried = set()
    for _ in range(500):
        if b.get("retry_valid") and not b.get("retry_park"):
            retried.add(b.get("decision_tid"))
        await b.tick()
        if len(retried) == engines:
            break
    assert len(retried) == engines
    assert int(dut.completions.parked_q.value).bit_count() == fills
    assert len([t for t in b.transactions if not t[1]]) == fills + 1
    assert not b.get("o_g_valid")
    await b.submit(5, base)
    resident = await b.take_grant()
    assert resident[3] == base and resident[4] == b.expected(base)
    await b.complete(resident)
    received = set()
    for _ in addresses:
        grant = await b.take_grant()
        assert grant[3] in addresses and grant[3] not in received
        assert grant[4] == b.expected(b.requests[grant[1]].address) and not grant[5]
        received.add(grant[3])
        await b.complete(grant)
    assert received == set(addresses)


@cocotb.test()
async def single_cycle_reset_on_a_fill_decision(dut: Any) -> None:
    """Leave no allocation flag behind a reset edge on a fill decision."""
    b = Home(dut)
    await b.reset()
    await b.submit(0, 0x80000000)
    for _ in range(200):
        if b.get("array_response") and b.get("decision_fill"):
            break
        await b.tick()
    else:
        raise AssertionError("no fill decision")
    await b.set(i_rst=1)
    await b.tick()
    await b.set(i_rst=0)
    assert not b.get("fill_allocated_q") and not b.get("victim_allocated_q")


@cocotb.test()
async def ready_reader_samples_after_older_unseated_writer(dut: Any) -> None:
    """Reenter a seated reader after the earlier writer releases its sector."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    b.read_delay = 150
    await b.submit(0, base, slot=0)
    await b.tick(25)
    await b.submit(1, base, slot=1)
    await b.submit(5, base)
    await b.tick(15)
    assert any(int(seats.value).bit_count() == 2 for seats in dut.fill_seats_q)
    reader = await b.take_grant()
    assert reader[0] == 0 and reader[4] == b.expected(base)
    await b.complete(reader)
    writer = await b.take_grant()
    assert writer[0] == 2
    changed = int.from_bytes(
        bytes((index * 29 + 7) & 255 for index in range(32)), "little"
    )
    b.set_modified(base, changed)
    await b.tick(20)
    assert not b.get("o_g_valid")
    await b.complete(writer, written=True)
    successor = await b.take_grant()
    assert successor[0] == 3 and successor[4] == changed
    await b.complete(successor)


@cocotb.test()
async def dirty_reply_overrides_each_baseline_arrival_order(dut: Any) -> None:
    """Dirty bytes win before, after and on the resident data-response edge."""
    observed = set()
    for delay in range(12):
        b = Home(dut)
        await b.reset()
        address = 0x80000000 + (32 if b.line == 64 else 0)
        warm = await b.start(0, address)
        await b.finish(warm)
        changed = int.from_bytes(
            bytes((index * 31 + delay) & 255 for index in range(32)), "little"
        )
        b.set_modified(address, changed)
        b.probe_delay = delay
        b.arrivals.clear()
        grant = await b.start(7, address)
        assert grant[4] == changed and not grant[5]
        events = {kind: cycle for cycle, kind, tid in b.arrivals if tid == grant[2]}
        assert "data" in events and "reply" in events
        assert events["reply"] - b.probe_cycles[-1] == delay + 1
        dut._log.info(
            "P to R %d edges, R minus array arrival %+d",
            delay + 1,
            events["reply"] - events["data"],
        )
        observed.add(
            (events["reply"] > events["data"]) - (events["reply"] < events["data"])
        )
        await b.finish(grant)
    # A parallel read delivers the row within a few cycles of the decision, so
    # a reply may be unable to precede it; with the row read after the
    # decision every order occurs.
    if parallel_reads(dut):
        assert {0, 1} <= observed
    else:
        assert observed == {-1, 0, 1}


@cocotb.test()
async def dirty_probe_error_preserves_accepted_image(dut: Any) -> None:
    """Fatal handling owns returned dirty bytes while the baseline read drains."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    warm = await b.start(0, address)
    await b.finish(warm)
    changed = int.from_bytes(
        bytes((index * 13 + 9) & 255 for index in range(32)), "little"
    )
    b.set_modified(address, changed)
    b.probe_errors.add(address)
    b.probe_delay = 0
    await b.submit(7, address)
    await b.wait("o_fatal")
    assert b.get("o_fatal_addr") == address
    owners = b.get("engine_fatal")
    assert owners.bit_count() == 1
    engine = owners.bit_length() - 1
    for _ in range(20):
        assert (b.get("engine_image") >> (256 * engine)) & ((1 << 256) - 1) == changed
        assert not b.get("o_g_valid")
        await b.tick()


@cocotb.test()
async def held_probe_survives_another_engine_fatal(dut: Any) -> None:
    """Hold a captured probe through another engine's local fatal transition."""
    for accept in (False, True):
        b = Home(dut)
        await b.reset()
        failed = 0x80000000
        held = failed + b.line
        for address in (failed, held):
            grant = await b.start(0, address)
            await b.finish(grant)
        b.set_modified(failed, b.expected(failed) ^ 0x1234)
        b.probe_errors.add(failed)
        b.probe_delay = 1000
        before = len(b.probes)
        await b.submit(7, failed, slot=0)
        for _ in range(200):
            if len(b.probes) > before:
                break
            await b.tick()
        else:
            raise AssertionError("the failing probe was not accepted")
        assert b.probes[-1][1] == failed
        await b.set(i_p_ready=0)
        await b.submit(7, held, slot=1)
        await b.wait("o_p_valid")
        payload = b.get("o_p")
        assert unpack(payload, (2, 6, 1, b.p, 2, 2, 9, 5, 3))[3] == held
        assert len(b.replies) == 1
        b.replies[0] = (b.cycle, b.replies[0][1])
        await b.tick()
        assert b.get("engine_fatal") and not b.get("o_fatal")
        assert b.get("o_p_valid") and b.get("o_p") == payload
        assert not b.replies
        await b.set(i_p_ready=int(accept))
        before = len(b.probes)
        await b.tick()
        assert len(b.probes) == before + int(accept)
        assert b.get("o_fatal") and not b.get("o_p_valid")
        await b.tick(3)
        assert not b.get("o_p_valid")


@cocotb.test()
async def returned_fills_install_during_same_set_retries(dut: Any) -> None:
    """Install returned fills while misses repeatedly contest the same set."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    stride = b.conflict_stride
    b.read_delay = 500
    addresses = [base + i * stride for i in range(4)]
    assert len(
        {b.value(a + offset) for a in addresses for offset in range(0, b.line, 32)}
    ) == len(addresses) * (b.line // 32)
    for i, address in enumerate(addresses):
        await b.submit(7, address, slot=i)
    await b.tick(150)
    assert len(b.transactions) == 4
    extras = [base + i * stride for i in range(4, 7)]
    for op, address in zip((0, 5, 6), extras, strict=True):
        await b.submit(op, address)
    grants = set()
    for _ in addresses + extras:
        grant = await b.take_grant()
        assert grant[3] not in grants and grant[4] == b.expected(
            b.requests[grant[1]].address
        )
        grants.add(grant[3])
        await b.complete(grant)
    assert grants == set(addresses + extras)


async def put_at_selection(b: Home, target: int, victim: int, data: int) -> None:
    """Accept a PutM on the edge selecting the demand's way."""
    dut = b.dut
    await b.submit(0, target)
    await b.wait("array_req_valid")
    assert int(dut.array.request_fire.value) and b.get("array_req_addr") == target
    # Offer W one edge before selection so the home accepts it on selection.
    # UltraRAM selects in the third tag cycle. BRAM selects after one.
    await b.tick(2 if hasattr(dut.array, "gen_tag_ultra") else 1)
    b.frozen[0] = (victim, data)
    del b.private[victim]
    await b.set(
        i_w_valid=1,
        i_w=pack(
            (1, 0), (1, 0), (1, 0), (b.p, victim), (256, data), (1, 0), (CTAG_BITS, 0)
        ),
    )
    await b.tick()
    assert int(dut.array.selecting.value) and b.get("o_w_ready")
    await b.tick()
    assert b.accepted_puts == {0} and b.get("array_response")


@cocotb.test()
async def victim_put_conflict_stall(dut: Any) -> None:
    """Count the demand retry when a PutM takes the selected victim."""
    b = Home(dut)
    await b.reset()
    victim, data = 0x80000000, 0xBEEF
    grant = await b.start(1, victim)
    assert grant[0] == 2 and not grant[5]
    b.set_modified(victim, data)
    await b.finish(grant, written=True)
    # Filling ways 0 through 3 leaves way 0 next in the PLRU tree.
    for i in range(1, 4):
        await b.read(victim + i * b.conflict_stride)
    target = victim + 4 * b.conflict_stride
    await put_at_selection(b, target, victim, data)
    assert b.get("array_query") == target and b.get("array_addr") == victim
    assert b.get("array_state") and b.get("fill_pre") and not b.get("decision_blocked")
    assert b.get("put_victims") == 1 and b.get("victim_blocked")
    assert b.get("retry_valid") and not b.get("retry_park")
    await b.tick()
    events = b.get("o_perf_events")
    slot_full, conflict = (events >> 1) & 1, events & 1
    dut._log.info(
        "Victim PutM retry with slot_full=%d conflict=%d", slot_full, conflict
    )
    assert slot_full
    grant = await b.take_grant()
    assert grant[3] == target and not grant[5]
    await b.complete(grant)
    assert not b.frozen and not b.get("o_fatal")
    assert conflict


@cocotb.test()
async def sibling_put_does_not_stall_hit(dut: Any) -> None:
    """Keep a PutM on the other sector of a hit out of both stall counts."""
    b = Home(dut)
    if b.line != 64:
        pytest.skip("A sibling sector requires a 64-byte home line")
    await b.reset()
    target, sibling, data = 0x80000000, 0x80000020, 0xBEEF
    grant = await b.start(1, sibling)
    assert grant[0] == 2 and not grant[5]
    b.set_modified(sibling, data)
    await b.finish(grant, written=True)
    await put_at_selection(b, target, sibling, data)
    assert b.get("put_victims") == 1 and b.get("victim_blocked")
    assert b.get("decision_hit") and not b.get("fill_pre")
    await b.tick()
    assert b.get("o_perf_events") & 3 == 0
    grant = await b.take_grant()
    assert grant[3] == target and grant[4] == b.expected(target) and not grant[5]
    await b.complete(grant)
    assert await b.read(sibling) == data and not b.frozen and not b.get("o_fatal")


@cocotb.test()
async def victim_claim_and_ordinary_put_are_exclusive(dut: Any) -> None:
    """Resolve a victim claim against a Put on either sector of that block."""
    for sector in range(len(dut.i_mem_resp_data) // 256):
        b = Home(dut)
        await b.reset()
        base = 0x80000000
        for i in range(4):
            await b.read(base + i * b.conflict_stride)
        target = base + 4 * b.conflict_stride
        await b.submit(0, target)
        for _ in range(100):
            if int(dut.array.selecting.value):
                break
            await b.tick()
        else:
            raise AssertionError("no pre-claim victim decision")
        way = int(dut.array.selected.value)
        entry = int(dut.array.select_tags[way].value)
        low_bits = (b.line.bit_length() - 1) + len(dut.array.set_q)
        address = ((entry & ((1 << (b.p - low_bits)) - 1)) << low_bits) + 32 * sector
        changed = (1 << 255) | 0x13579
        b.frozen[0] = (address, changed)
        await b.set(
            i_w_valid=1,
            i_w=pack(
                (1, 0),
                (1, 0),
                (1, 0),
                (b.p, address),
                (256, changed),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        # Capture the W key before the array's claim edge.
        await b.tick()
        assert b.get("array_response") and b.get("put_selected_q")
        assert not (b.get("decision_fill") and b.get("o_w_ready"))
        grant = await b.take_grant()
        assert grant[3] == target and not grant[5]
        await b.complete(grant)
        for _ in range(200):
            if not b.frozen:
                break
            await b.tick()
        assert not b.frozen
        assert await b.read(address) == changed


@cocotb.test()
async def failed_fills_release_resources_before_ordered_error_waiters(dut: Any) -> None:
    """Release failed fills while younger error completions await older writers."""
    b = Home(dut)
    await b.reset()
    addresses = [0x80000000 + i * b.line for i in range(4)]
    b.read_delay = 300
    b.errors.update(addresses)
    for i, address in enumerate(addresses):
        await b.submit(0, address, slot=2 * i)
        await b.tick(25)
        await b.submit(8, address, data=0x7654321 + i, mask=0xF, slot=i)
        await b.submit(0, address, slot=2 * i + 1)
    await b.tick(100)
    assert sum(int(seats.value).bit_count() for seats in dut.fill_seats_q) == 8
    b.errors.clear()
    received: set[int] = set()
    for _ in range(12):
        grant = await b.take_grant()
        assert grant[1] not in received
        received.add(grant[1])
        if grant[0] == 4:
            assert not grant[5]
        else:
            assert grant[5]
        await b.complete(grant)
    for i, address in enumerate(addresses):
        assert await b.read(address) & 0xFFFFFFFF == 0x7654321 + i


@cocotb.test()
async def dirty_victim_error_preserves_accepted_image(dut: Any) -> None:
    """Keep a failed dirty recall's bytes while the victim baseline drains."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    changed = (1 << 255) | 0x2468ABCD
    for i in range(4):
        address = base + i * b.conflict_stride
        await b.read(address)
        b.set_modified(address, changed)
        b.probe_errors.add(address)
    b.probe_delay = 0
    await b.submit(0, base + 4 * b.conflict_stride)
    await b.wait("o_fatal")
    victim = b.get("o_fatal_addr")
    slot = next(
        i
        for i, addr in enumerate(dut.wb_addr_q)
        if b.get("wb_valid_q") & (1 << i) and int(addr.value) == victim
    )
    for _ in range(24):
        assert int(dut.wb_data_q[slot].value) & ((1 << 256) - 1) == changed
        assert not b.get("o_g_valid")
        await b.tick()


@cocotb.test()
async def retried_dma_write_counts_its_fill_allocation(dut: Any) -> None:
    """Count a write fill after read misses occupy every fill control."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    b.read_delay = 500
    fills = len(dut.fill_live_q)
    for slot in range(fills - 1):
        await b.submit(7, base + slot * b.line, slot=slot)
    await b.submit(0, base + (fills - 1) * b.line)
    for _ in range(150):
        if len(b.transactions) == fills:
            break
        await b.tick()
    assert len(b.transactions) == fills
    address = base + fills * b.line
    await b.submit(8, address, 0xAABBCCDD, 15, slot=fills - 1)
    await b.tick(100)
    assert len(b.transactions) == fills and b.write_fills == 0
    seen = set()
    for _ in range(fills + 1):
        grant = await b.take_grant()
        assert not grant[5] and grant[3] not in seen
        seen.add(grant[3])
        await b.complete(grant)
    assert b.write_fills == 1
    expected = (b.expected(address) & ~0xFFFFFFFF) | 0xAABBCCDD
    assert await b.read(address, 7) == expected


@cocotb.test()
async def fill_response_crosses_captured_victim_invalidation(dut: Any) -> None:
    """Hold a tag-only invalidation payload across the memory response."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    stride = b.conflict_stride
    for index in range(4):
        grant = await b.start(0, base + index * stride)
        await b.finish(grant)
    b.read_delay = 10000
    address = base + 4 * stride
    await b.submit(0, address)
    for _ in range(200):
        if (
            any(int(phase.value) == 3 for phase in dut.fill_phase_q)
            and not int(dut.update_arbiter.selected_q.value)
            and b.responses
        ):
            break
        await b.tick()
    else:
        raise AssertionError("victim invalidation capture was not reached")
    response = next(r for r in b.responses if not r[5] and r[4] == address)
    b.responses.remove(response)
    b.responses.append((b.cycle, *response[1:]))
    await b.tick()
    assert int(dut.update_arbiter.selected_q.value)
    grant = await b.take_grant()
    assert not grant[5] and grant[4] == b.expected(address)
    await b.complete(grant)


@cocotb.test()
async def concurrent_sibling_updates_survive_replacement(dut: Any) -> None:
    """Merge both dirty sectors while their independent completion pins overlap."""
    b = Home(dut)
    if b.line != 64:
        return
    await b.reset()
    base = 0x80000000
    changed = [
        int.from_bytes(bytes((i * 19 + sector * 61) & 255 for i in range(32)), "little")
        for sector in range(2)
    ]
    for sector in range(2):
        grant = await b.start(1, base + sector * 32)
        b.set_modified(base + sector * 32, changed[sector])
        await b.finish(grant, written=True)
    b.probe_delay = 9
    masks = (0x0000FFFF, 0xFF0000FF)
    values = (int.from_bytes(bytes(range(32)), "little"), (1 << 256) - 1)
    for sector in range(2):
        await b.submit(
            8, base + sector * 32, values[sector], masks[sector], slot=sector
        )
        for byte in range(32):
            if masks[sector] & (1 << byte):
                changed[sector] &= ~(255 << (byte * 8))
                changed[sector] |= ((values[sector] >> (byte * 8)) & 255) << (byte * 8)
    grants = [await b.take_grant(), await b.take_grant()]
    assert {g[3] for g in grants} == {base, base + 32}
    assert not any(g[5] for g in grants)
    assert int(dut.completions.pin_valid_q.value).bit_count() == 2
    await b.complete(grants[1])
    await b.tick(20)
    await b.complete(grants[0])
    for index in range(1, 13):
        grant = await b.start(0, base + index * b.conflict_stride)
        await b.finish(grant)
    await b.tick(b.write_delay + 10)
    assert b.memory[base] == changed[0] | (changed[1] << 256)


@cocotb.test()
async def sibling_misses_reuse_invalidated_clean_victim(dut: Any) -> None:
    """Drain concurrent siblings after a failed clean replacement leaves an invalid tag."""
    b = Home(dut)
    if b.line != 64:
        return
    await b.reset()
    base = 0x80000000
    for index in range(4):
        address = base + index * b.conflict_stride
        assert await b.read(address, 7) == b.expected(address)
    failed = base + 4 * b.conflict_stride
    b.errors.add(failed)
    before = len(b.probes)
    grant = await b.start(7, failed)
    assert grant[5]
    await b.finish(grant)
    recalled = [p[1] for p in b.probes[before:] if p[2] == 2]
    assert len(recalled) == 2
    victim = recalled[0] & -b.line
    assert set(recalled) == {victim, victim + 32}
    b.errors.clear()
    transactions = len(b.transactions)
    await b.submit(7, victim, slot=0)
    await b.submit(7, victim + 32, slot=1)
    grants = [await b.take_grant(), await b.take_grant()]
    assert {g[3] for g in grants} == {victim, victim + 32}
    assert not any(g[5] for g in grants)
    for response in grants:
        assert response[4] == b.expected(b.requests[response[1]].address)
        await b.complete(response)
    assert any(t[1] == 0 and t[2] == victim for t in b.transactions[transactions:])
    assert not b.get("o_fatal")


@cocotb.test()
async def prefetch_fills_absent_lines_and_leaves_resident_ones(dut: Any) -> None:
    """Fill an absent line for a Prefetch with no seat and leave a resident one."""
    b = Home(dut)
    await b.reset()
    address = 0x80000040
    await b.prefetch(address)
    assert b.reads_of(address) == 1
    await b.tick(b.read_delay + 20)
    assert not int(dut.fill_live_q.value)
    # The installed line serves a demand read and a second Prefetch without
    # another memory read, probe or pin.
    assert await b.read(address) == b.expected(address)
    await b.prefetch(address)
    await b.prefetch(address + 32, slot=1)
    assert b.reads_of(address) == 1
    assert not b.probes
    assert not int(dut.completions.pin_valid_q.value)


@cocotb.test()
async def dma_reader_behind_cmo_leaves_fill_free(dut: Any) -> None:
    """Check that a DMA fill, a CMO and a younger DMA read complete in order."""
    b = Home(dut)
    await b.reset()
    b.read_delay = 120
    for n, op in enumerate(CMO_OPCODES):
        base = 0x80002000 + 64 * n
        second = base + (32 if b.line == 64 else 0)
        await b.submit(7, base, slot=0)
        await b.fills_live(1)
        await b.submit(op, base)
        await b.submit(7, second, slot=1)
        for kind, addr, slot in ((7, base, 0), (op, base, 0), (7, second, 1)):
            grant = await b.take_grant()
            q, _ = b.demand(kind, addr, slot=slot)
            assert (grant[1], grant[3], grant[5]) == (q, addr, 0)
            if kind == 7:
                assert grant[4] == b.expected(addr)
            else:
                assert grant[0] == GRANT_ACK
            await b.complete(grant)
        assert not b.get("o_fatal")


@cocotb.test()
async def demand_read_takes_a_seat_on_a_prefetch_fill(dut: Any) -> None:
    """Seat a read that meets a Prefetch's fill until its install."""
    b = Home(dut)
    await b.reset()
    b.read_delay = 200
    address = 0x80000000
    await b.prefetch(address)
    grant = await b.start(0, address, slot=1)
    assert grant[4] == b.expected(address) and grant[5] == 0
    await b.finish(grant)
    assert b.reads_of(address) == 1


@cocotb.test()
async def prefetch_leaves_reserved_fills_and_the_last_way(dut: Any) -> None:
    """Allocate Prefetch fills only above the fill reserve and with two ways."""
    b = Home(dut)
    await b.reset()
    b.read_delay = 400
    fills = len(dut.fill_live_q)
    reserve = fills // 4
    sets = 4
    stride = b.conflict_stride
    base = 0x80000000
    # Demand misses leave reserve + 1 fills free, spread over the sets.
    demands = [
        base + (index % sets) * b.line + (index // sets + 1) * 4096
        for index in range(fills - reserve - 1)
    ]
    for index, address in enumerate(demands):
        await b.submit(0, address, slot=index)
    await b.fills_live(len(demands))
    assert b.get("o_prefetch_room")
    # One more fill would leave reserve free: allowed.
    allowed = base + 3 * b.line + 64 * 4096
    await b.prefetch(allowed, slot=0)
    assert b.reads_of(allowed) == 1 and not b.get("o_prefetch_room")
    # Now only reserve fills are free: the next Prefetch does nothing.
    dropped = base + 2 * b.line + 65 * 4096
    await b.prefetch(dropped, slot=1)
    assert b.reads_of(dropped) == 0
    for _ in demands:
        grant = await b.take_grant()
        await b.complete(grant)
    await b.tick(b.read_delay + 20)
    # Three fills in flight in one set leave one way: a Prefetch of that set
    # does nothing, and a demand miss still takes the last way.
    same_set = [base + 128 * 4096 + index * stride * 16 for index in range(4)]
    for index, address in enumerate(same_set[:3]):
        await b.submit(0, address, slot=index)
    await b.fills_live(3)
    await b.prefetch(base + 200 * 4096, slot=2)
    assert b.reads_of(base + 200 * 4096) == 0
    await b.submit(0, same_set[3], slot=3)
    await b.fills_live(4)
    await b.tick(5)
    assert b.reads_of(same_set[3]) == 1
    for _ in same_set:
        grant = await b.take_grant()
        await b.complete(grant)


@cocotb.test()
async def prefetch_error_frees_its_fill_and_wakes_joined_readers(dut: Any) -> None:
    """Free a failed Prefetch fill and report the error to a joined read."""
    b = Home(dut)
    await b.reset()
    address = 0x80000000
    b.errors.add(address)
    await b.prefetch(address)
    await b.tick(b.read_delay + 20)
    assert not int(dut.fill_live_q.value)
    b.errors.clear()
    assert await b.read(address) == b.expected(address)
    assert b.reads_of(address) == 2
    other = 0x80001000
    b.errors.add(other)
    b.read_delay = 200
    await b.prefetch(other)
    grant = await b.start(0, other, slot=2)
    assert grant[5] == 1
    await b.finish(grant)
    b.errors.clear()
    b.read_delay = 3
    assert await b.read(other) == b.expected(other)


@cocotb.test()
async def prefetches_beside_dma_writes_and_reads_change_no_bytes(dut: Any) -> None:
    """Prefetches beside DMA writes and reads change no bytes."""
    b = Home(dut)
    await b.reset()
    address = 0x80002000
    low = (1 << 128) - 1
    data = int.from_bytes(bytes(range(100, 132)), "little")
    # A DMA write accepted after a Prefetch of its sector does not wait for
    # it, but waits for any fill the Prefetch started.
    await b.submit(PREFETCH, address, slot=0)
    await b.submit(8, address, data, 0xFFFF, slot=0)
    await b.complete(await b.prefetch_grant(address, 0))
    write = await b.take_grant()
    assert write[0] == GRANT_ACK
    await b.complete(write)
    expected = (b.expected(address) & ~low) | (data & low)
    # A Prefetch accepted after a DMA write of its sector, in the other
    # sector of the line, and beside a DMA read.
    second = address + 32
    await b.submit(8, second, data, 0xFFFF, slot=1)
    await b.submit(PREFETCH, second, slot=1)
    write = await b.take_grant()
    assert write[0] == GRANT_ACK
    await b.complete(write)
    await b.complete(await b.prefetch_grant(second, 1))
    expected_second = (b.expected(second) & ~low) | (data & low)
    await b.prefetch(address, slot=2)
    assert await b.read(address, 7) == expected
    await b.prefetch(address, slot=3)
    assert await b.read(address) == expected
    assert await b.read(second) == expected_second
    assert b.reads_of(address) == 1


@cocotb.test()
async def put_proceeds_beside_live_prefetches_of_its_sector(dut: Any) -> None:
    """Live Prefetch slots of a sector never make its PutM wait."""
    b = Home(dut)
    await b.reset()
    address = 0x80003000
    data = 0x5A5A_1234
    grant = await b.start(1, address)
    b.set_modified(address, data)
    await b.finish(grant, written=True)
    b.frozen[0] = (address, data)
    del b.private[address]
    held = []
    for slot in range(4):
        await b.submit(PREFETCH, address, slot=slot)
        held.append(await b.prefetch_grant(address, slot))
    await b.set(
        i_w_valid=1,
        i_w=pack(
            (1, 0), (1, 0), (1, 0), (b.p, address), (256, data), (1, 0), (CTAG_BITS, 0)
        ),
    )
    await b.wait("o_w_ready")
    await b.tick()
    assert 0 in b.accepted_puts
    for _ in range(100):
        if 0 not in b.frozen:
            break
        await b.tick()
    else:
        raise AssertionError("the PutM was not acknowledged")
    for grant in held:
        await b.complete(grant)
    assert await b.read(address) == data


@cocotb.test()
async def demand_replaces_a_line_held_by_resident_prefetches(dut: Any) -> None:
    """Prefetches of every resident way of a set pin none of them."""
    b = Home(dut)
    await b.reset()
    base = 0x80000000
    lines = [base + index * b.conflict_stride for index in range(5)]
    for address in lines[:4]:
        assert await b.read(address) == b.expected(address)
    held = []
    for slot, address in enumerate(lines[:4]):
        await b.submit(PREFETCH, address, slot=slot)
        held.append(await b.prefetch_grant(address, slot))
    assert b.reads_of(lines[4]) == 0
    assert await b.read(lines[4]) == b.expected(lines[4])
    for grant in held:
        await b.complete(grant)
    assert b.reads_of(lines[4]) == 1


@cocotb.test()
async def prefetch_leaves_the_last_write_back_slot(dut: Any) -> None:
    """Check the room hint and the independent lookup rules under WB pressure."""
    b = Home(dut)
    await b.reset()
    assert b.mem.writebacks == 4 and b.mem.fills == 8
    b.write_delay = 50000
    base = 0x80000000
    dirty = [base + i * b.conflict_stride for i in range(8)]
    clean = [addr + b.line for addr in dirty[:5]]
    cold = base + 2 * b.line
    decisions: list[tuple[int, int, int]] = []
    room = False
    saw_clean_recall = False
    blocked_by: list[int] = []

    def before() -> None:
        nonlocal room
        room = (
            b.get("fill_live_q").bit_count() < 6
            and b.get("wb_valid_q").bit_count() <= 2
        )
        if b.get("array_response") and b.get("lookup_prefetch_q"):
            blocked_by.append(b.get("wb_blocks"))
            decisions.append(
                (b.get("array_state"), b.get("decision_hit"), b.get("decision_fill"))
            )

    def after() -> None:
        nonlocal saw_clean_recall
        assert b.get("o_prefetch_room") == room
        if b.get("wb_valid_q") == 7 and b.get("wb_frozen_q") == 3:
            saw_clean_recall = True

    b.before_edge.append(before)
    b.observers.append(after)
    # Two fully resident sets. Hold B for every eviction of a dirty line.
    for address in clean[:4]:
        assert await b.read(address) == b.expected(address)
    for index, address in enumerate(dirty[:6]):
        await b.finish(await b.start(8, address, 0x1234 + index, 0xF))
    assert set(b.mem.live) == {16, 17} and b.get("o_prefetch_room")

    # A clean recall temporarily takes slot 2 without sending a write.
    await b.prefetch(clean[4])
    assert decisions[-1] == (2, 0, 1)
    await b.fills_live(0)
    assert saw_clean_recall and b.reads_of(clean[4]) == 1 and len(b.mem.writes) == 2
    assert any(addr in clean[:4] for _, addr, _, _ in b.probes)
    assert await b.read(clean[4]) == b.expected(clean[4])
    assert b.reads_of(clean[4]) == 1 and b.get("o_prefetch_room")

    # A dirty recall keeps the third slot until B. Model offers already
    # loaded when room fell. A hit succeeds, a warm miss must decline.
    await b.prefetch(dirty[6])
    assert decisions[-1] == (3, 0, 1)
    await b.fills_live(0)
    assert set(b.mem.live) == {16, 17, 18} and not b.get("o_prefetch_room")
    await b.prefetch(dirty[6])
    assert decisions[-1][1:] == (1, 0) and b.reads_of(dirty[6]) == 1
    await b.prefetch(dirty[7])
    assert decisions[-1] == (3, 0, 0) and b.reads_of(dirty[7]) == 0

    # Demand takes the last slot. An invalid way still admits a prefetch
    # with all four writes pending, and the demand for it needs no reread.
    assert await b.read(dirty[7]) == b.expected(dirty[7])
    assert set(b.mem.live) == {16, 17, 18, 19}
    assert b.get("wb_sent_q") == 0xF
    await b.prefetch(cold)
    assert decisions[-1] == (0, 0, 1)
    await b.fills_live(0)
    assert await b.read(cold) == b.expected(cold)
    assert b.reads_of(cold) == 1 and len(b.mem.writes) == 4

    # Revisit a slot in the third owner node before B. Return writes out
    # of issue order and check the lock and saved bytes for each ID.
    victim = b.mem.live[19].address
    await b.prefetch(victim)
    assert blocked_by[-1] == 1 << 3 and decisions[-1][1:] == (0, 0)
    assert b.reads_of(victim) == 1
    assert [r[1] for r in b.responses] == [16, 17, 18, 19]
    b.responses = [(b.cycle, *r[1:]) for r in reversed(b.responses)]
    for ident in (19, 18, 17, 16):
        op = b.mem.live[ident]
        await b.tick()
        assert b.get("wb_valid_q") == (1 << (ident - 16)) - 1
        assert b.memory[op.address] == op.data
    assert not b.mem.live and b.get("o_prefetch_room")
    b.write_delay = 3
    assert await b.read(victim) == b.expected(victim)
    await b.tick(10)
    assert not b.mem.live and not b.get("o_fatal")


@cocotb.test()
async def fill_responses_install_from_each_arrival_phase(dut: Any) -> None:
    """Install a successful FillMemory response on the next edge.

    Responses that arrive during victim recall, detach or invalidation wait
    in fill_done_q, and an error response in FillMemory frees the fill.
    """
    arrivals = set()
    for delay in range(30):
        b = Home(dut)
        await b.reset()
        monitor = FillMonitor(b)
        base = 0x80000000
        stride = b.conflict_stride
        for index in range(4):
            address = base + index * stride
            assert await b.read(address) == b.expected(address)
        b.read_delay = delay
        address = base + 4 * stride
        assert await b.read(address) == b.expected(address)
        failed = base + b.line
        b.errors.add(failed)
        grant = await b.start(0, failed)
        assert grant[5]
        await b.finish(grant)
        for fill in range(monitor.fills):
            for before, after in monitor.edges(fill):
                if before[0] == "memory" and before[1]:
                    assert after[0] == ("free" if before[2] else "install")
                if before[1] or not after[1]:
                    continue
                # A response arrived on this edge.
                if before[0] == "memory":
                    assert after[0] == ("memory" if after[2] else "install")
                    arrivals.add("memory_error" if after[2] else "memory")
                elif before[0] == "invalidate_wait" and after[0] == "memory":
                    arrivals.add("invalidate_done")
                else:
                    assert after[0] == before[0] or after[0] in FILL_PHASES[1:6]
                    arrivals.add(before[0])
    dut._log.info("response arrival phases: %s", sorted(arrivals))
    expected = {
        "memory",
        "memory_error",
        "recall",
        "invalidate_wait",
        "invalidate_done",
    }
    assert expected <= arrivals


@cocotb.test()
async def fill_waiters_wake_once_when_the_install_is_accepted(dut: Any) -> None:
    """Forward to the primary, then wake every seated reader once.

    The primary's grant comes from the fill image before the install
    completes; the other readers wake on the edge after install acceptance.
    """
    b = Home(dut)
    await b.reset()
    monitor = FillMonitor(b)
    seats: list[list[int]] = [[int(s.value) for s in dut.fill_seats_q]]
    parked = [int(dut.completions.parked_q.value)]
    cycles = [b.cycle]

    def observe() -> None:
        seats.append([int(s.value) for s in dut.fill_seats_q])
        parked.append(int(dut.completions.parked_q.value))
        cycles.append(b.cycle)

    b.observers.append(observe)
    base = 0x80000000
    b.read_delay = 60
    await b.submit(0, base, slot=0)
    await b.tick(10)
    # The same sector waits behind slot 0 and takes a seat; a DMA read of the
    # other sector joins the fill at its tag decision.
    await b.submit(0, base, slot=1)
    if b.line == 64:
        await b.submit(7, base + 32)
    readers = 3 if b.line == 64 else 2
    received = []
    taken = []
    for _ in range(readers):
        grant = await b.take_grant()
        taken.append(b.cycle - 1)
        assert grant[4] == b.expected(b.requests[grant[1]].address) and not grant[5]
        received.append((grant[1], grant[3]))
        await b.complete(grant)
    # Slot 0's grant is the forward and comes first.
    assert received[0] == (0, base)
    assert sorted(a for _, a in received) == sorted(
        [base, base] + ([base + 32] if b.line == 64 else [])
    )
    edges = [
        (i, before, after) for i, (before, after) in enumerate(monitor.edges(0), 1)
    ]
    accepted = [
        i
        for i, before, after in edges
        if (before[0], after[0]) == ("install", "install_wait")
    ]
    ready = [
        i
        for i, before, after in edges
        if (before[0], after[0]) == ("install_wait", "ready")
    ]
    assert len(accepted) == 1 and len(ready) == 1
    # The forward took the primary's seat before the install was accepted,
    # and its grant was taken before the install completed.
    seated = seats[accepted[0]][0]
    assert seated.bit_count() == readers - 1 and not seated & 1
    assert taken[0] < cycles[ready[0]]
    woken = [i for i in range(1, len(parked)) if parked[i - 1] & ~parked[i] & seated]
    # Every waiter wakes on the edge after acceptance, before the install
    # completes, and none is woken twice.
    assert woken == [accepted[0] + 1]
    assert parked[accepted[0]] & seated == seated
    assert parked[woken[0]] & seated == 0
    assert woken[0] < ready[0]
    for i in range(accepted[0] + 1, len(parked)):
        assert not ~parked[i - 1] & parked[i] & seated


@cocotb.test()
async def two_fills_install_in_one_set(dut: Any) -> None:
    """Install two returned fills in one set on consecutive cycles."""
    b = Home(dut)
    await b.reset()
    monitor = FillMonitor(b)
    base = 0x80000000
    stride = b.conflict_stride
    b.read_delay = 1000
    addresses = [base, base + stride]
    for slot, address in enumerate(addresses):
        await b.submit(0, address, slot=slot)
    for _ in range(100):
        if len([r for r in b.responses if not r[5]]) == 2:
            break
        await b.tick()
    else:
        raise AssertionError("both fills did not reach memory")
    b.responses = [(b.cycle, *r[1:]) for r in b.responses]
    received = set()
    for _ in addresses:
        grant = await b.take_grant()
        assert grant[4] == b.expected(b.requests[grant[1]].address) and not grant[5]
        received.add(grant[3])
        await b.complete(grant)
    assert received == set(addresses)
    installing = ("install", "install_wait")
    assert any(
        all(state[0] in installing for state in sample[:2])
        for sample in monitor.history
    )
    for address in addresses:
        assert await b.read(address, 7) == b.expected(address)


class SpecMonitor:
    """Record the array's parallel-read and data-update events each cycle."""

    def __init__(self, b: Home) -> None:
        """Sample after every edge."""
        self.b = b
        self.rows: list[dict[str, int]] = []
        b.observers.append(self.sample)

    def sample(self) -> None:
        """Keep the signals that relate an update to a parallel read."""
        a = self.b.dut.array
        line_bits = self.b.line.bit_length() - 1
        self.rows.append(
            {
                "cycle": self.b.cycle,
                "spec_cycle": int(a.spec_cycle.value),
                "spec_fire": int(a.spec_fire.value),
                "query": int(a.o_query_addr.value) >> line_bits,
                "set": int(a.set_q.value),
                "open": int(int(a.read_open_q.value) & int(a.read_valid_q.value) != 0),
                "update": int(a.i_update_valid.value) & int(a.i_update_has_data.value),
                "update_fire": int(a.i_update_valid.value)
                & int(a.o_update_ready.value)
                & int(a.i_update_has_data.value),
                "update_set": self.b.set_index(int(a.i_update_addr.value)),
                "request_fire": int(a.i_req_valid.value) & int(a.o_req_ready.value),
                "request_set": self.b.set_index(int(a.i_req_addr.value)),
                "req_spec": int(a.i_req_spec.value),
                "req_block": int(a.i_req_addr.value) >> line_bits,
                "direct_tag": int(self.b.dut.direct_tag_valid.value),
                "phase": int(a.phase_q.value),
                "tag_valid": int(a.i_req_valid.value),
            }
        )

    def relations(self, block: int, start: int) -> set[str]:
        """Classify same-set data updates against the block's first parallel-read cycle after start."""
        found = set()
        rows = self.rows[start:]
        for i, row in enumerate(rows):
            if not (row["spec_cycle"] and row["req_block"] == block):
                continue
            target = row["request_set"]
            if not row["spec_fire"]:
                found.add("read_yields_to_update")
            same = [r for r in rows if r["update"] and r["update_set"] == target]
            for r in same:
                delta = r["cycle"] - row["cycle"]
                # A write still in the array's write pipeline (fired one to
                # three cycles before) holds the parallel read back.
                if r["update_fire"] and -3 <= delta <= -1 and not row["spec_fire"]:
                    found.add("read_yields_to_write_pipeline")
                # These updates carry tag writes, which the array refuses from
                # the lookup's acceptance through its response.
                if r["update_fire"] and 0 <= delta:
                    assert not any(
                        x["cycle"] == r["cycle"]
                        and x["phase"] in (3, 4, 5)
                        and x["set"] == target
                        for x in rows
                    ), r
            # The open stage holds back same-set data updates.
            for r in rows[i + 1 :]:
                if not r["open"]:
                    break
                assert not (r["update_fire"] and r["update_set"] == target), r
                if r["update"] and r["update_set"] == target:
                    found.add("update_waits_for_open_stage")
            break
        return found


@cocotb.test()
async def data_updates_meet_parallel_reads_of_their_set(dut: Any) -> None:
    """Place fills, puts and dirty probe updates of a set beside its parallel reads.

    The update starts from one to sixteen cycles before to sixteen after the
    lookup's request. Each of these updates writes its tag, which the array
    refuses for a same-set lookup from its acceptance through its response, so
    the parallel read meets them as an update on offer in its cycle, a write
    still in the write pipeline, or an update held while its stage is open.
    The cbo.zero path (a GetMZero fill installing zeros) writes the array as a
    fill install does; the cluster cbo_zero benches cover it end to end.
    """
    base = 0x80000000
    stride = (len(dut.i_mem_resp_data) // 8) << (
        2 * len(dut.array.set_q) + len(dut.array_exclude).bit_length() - 1
    )
    observed: set[str] = set()
    for source in ("probe", "put", "fill"):
        for delay in range(-16, 17):
            b = Home(dut)
            await b.reset()
            monitor = SpecMonitor(b)
            target, other = base, base + stride
            for address in (target, other):
                await b.read(address)
            start = len(monitor.rows)
            changed = int.from_bytes(
                bytes((i * 7 + delay) & 255 for i in range(32)), "little"
            )
            b.read_delay = 6
            if source == "probe":
                b.set_modified(other, changed)
            fresh = base + (2 + (delay % 2)) * stride

            async def launch() -> None:
                if source == "probe":
                    await b.submit(7, other, slot=1)
                elif source == "fill":
                    await b.submit(0, fresh, slot=1)
                else:
                    put = pack(
                        (1, 0),
                        (1, 0),
                        (1, 0),
                        (b.p, other),
                        (256, changed),
                        (1, 0),
                        (CTAG_BITS, 0),
                    )
                    b.frozen[0] = (other, changed)
                    await b.set(i_w_valid=1, i_w=put)

            if delay < 0:
                await launch()
                await b.tick(-delay)
                await b.submit(0, target)
            else:
                await b.submit(0, target)
                await b.tick(delay)
                await launch()
            grants = []
            for _ in range(2 if source != "put" else 1):
                grant = await b.take_grant()
                grants.append(grant)
                await b.complete(grant)
            for _ in range(200):
                if not b.frozen:
                    break
                await b.tick()
            await b.set(i_w_valid=0)
            target_grant = next(g for g in grants if g[3] == target)
            assert target_grant[4] == b.expected(target)
            if source in ("probe", "put"):
                assert await b.read(other) == changed
            observed |= monitor.relations(target >> (b.line.bit_length() - 1), start)
    dut._log.info(f"parallel-read relations: {sorted(observed)}")
    if parallel_reads(dut):
        assert {
            "update_waits_for_open_stage",
            "read_yields_to_update",
            "read_yields_to_write_pipeline",
        } <= observed


@cocotb.test()
async def hits_follow_each_other_through_the_reply(dut: Any) -> None:
    """Run hit lookups back to back through the previous hit's response.

    A hit's response claims its set (the replacement write), so a lookup of the
    same set is refused in that cycle and accepted on the next; a lookup of
    another set is accepted in the response cycle.
    """
    base = 0x80000000
    line = len(dut.i_mem_resp_data) // 8
    reply = 5
    seen = set()
    for kind, stride in (
        (
            "same_set",
            line
            << (2 * len(dut.array.set_q) + len(dut.array_exclude).bit_length() - 1),
        ),
        ("other_set", line),
    ):
        b = Home(dut)
        await b.reset()
        monitor = SpecMonitor(b)
        first, second = base, base + stride
        for address in (first, second):
            await b.read(address)
        start = len(monitor.rows)
        await b.submit(0, first)
        await b.submit(0, second, slot=1)
        grants = {}
        for _ in range(2):
            grant = await b.take_grant()
            grants[grant[3]] = grant
            await b.complete(grant)
        assert grants[first][4] == b.expected(first)
        assert grants[second][4] == b.expected(second)
        rows = monitor.rows[start:]
        for row, after in zip(rows, rows[1:]):
            if row["phase"] != reply or not row["tag_valid"]:
                continue
            same = row["request_set"] == row["set"]
            if row["request_fire"]:
                assert not same
                seen.add("accepted_in_reply")
            elif same and after["request_fire"]:
                seen.add("same_set_waits_one_cycle")
    assert seen == {"accepted_in_reply", "same_set_waits_one_cycle"}


@cocotb.test()
async def fast_tag_launch_cuts_hit_round_trip_by_two_cycles(dut: Any) -> None:
    """Measure D-accept to tag-fire and grant latency on a resident L2 hit."""
    b = Home(dut)
    await b.reset()
    fast = bool(int(dut.FAST_TAG_LAUNCH.value))
    ultra = bool(int(dut.ULTRA.value))
    parallel = parallel_reads(dut)
    base = 0x80000000
    expected_data = await b.read(base)
    await b.tick(8)
    # coherence_home_array phase_t: Init=0, InitDrain=1, Idle=2.
    assert int(dut.array.phase_q.value) == 2
    assert int(dut.completions.work_selected_q.value) == 0

    events: dict[str, int] = {}

    def direct_d_select() -> int:
        if not fast:
            assert not hasattr(dut.completions, "gen_fast_state")
            return 0
        return int(dut.completions.gen_fast_state.direct_d_select.value)

    def sample() -> None:
        # Observers run right after rising edge b.cycle, viewing cycle b.cycle + 1.
        cycle = b.cycle + 1
        if "direct_d" not in events and direct_d_select():
            events["direct_d"] = cycle
        if "direct_tag" not in events and int(dut.direct_tag_valid.value):
            events["direct_tag"] = cycle
        if "request_fire" not in events and int(dut.array.request_fire.value):
            events["request_fire"] = cycle
        if "grant" not in events and b.get("o_g_valid"):
            events["grant"] = cycle

    b.observers.append(sample)
    q, pkt = b.demand(0, base, slot=0)
    await b.set(i_d_valid=1, i_d=pkt)
    assert b.get("o_d_ready")
    admit_cycle = b.cycle
    if direct_d_select():
        events["direct_d"] = admit_cycle
    await b.tick()
    await b.set(i_d_valid=0)
    grant = await b.take_grant()
    assert (
        grant[1] == q
        and grant[3] == base
        and grant[4] == expected_data
        and not grant[5]
    )
    await b.complete(grant)
    b.observers.remove(sample)

    d_to_tag = events["request_fire"] - admit_cycle
    d_to_grant = events["grant"] - admit_cycle
    dut._log.info(
        f"home L2-hit latency fast={int(fast)} ultra={int(ultra)} "
        f"parallel={int(parallel)} d_to_tag={d_to_tag} d_to_grant={d_to_grant}"
    )
    if fast:
        assert "direct_d" in events and "direct_tag" in events
        assert d_to_tag == 1
    else:
        assert "direct_d" not in events and "direct_tag" not in events
        assert d_to_tag == 3
    # Verify exact end-to-end home grant latency (2 cycles saved when fast=1;
    # same-cycle parallel read saves 1 further cycle on UltraRAM hits; the
    # result handed straight to the grant register saves 1 more in every case).
    if ultra and parallel:
        assert d_to_grant == (9 if fast else 11)
    elif ultra and not parallel:
        assert d_to_grant == (15 if fast else 17)
    else:
        assert d_to_grant == (10 if fast else 12)

    # Confirm a waiting PutM is not starved when continuous demands arrive.
    other = base + b.line
    await b.read(other)
    await b.tick(4)
    dirty_val = int.from_bytes(bytes((i * 13 + 5) & 255 for i in range(32)), "little")
    put = pack(
        (1, 0), (1, 0), (1, 0), (b.p, other), (256, dirty_val), (1, 0), (CTAG_BITS, 0)
    )
    b.frozen[0] = (other, dirty_val)
    await b.set(i_w_valid=1, i_w=put)
    await b.submit(0, base, slot=1)
    g2 = await b.take_grant()
    assert g2[3] == base and g2[4] == expected_data and not g2[5]
    await b.complete(g2)
    for _ in range(100):
        if not b.frozen:
            break
        await b.tick()
    assert not b.frozen
    await b.set(i_w_valid=0)
    assert await b.read(other) == dirty_val


@cocotb.test()
async def dma_write_and_cmo_skip_parallel_way_read(dut: Any) -> None:
    """Verify DMAWrite and Zicbom lookups read tags alone with FAST_TAG_LAUNCH off and on."""
    b = Home(dut)
    await b.reset()
    fast = bool(int(dut.FAST_TAG_LAUNCH.value))
    monitor = SpecMonitor(b)
    base = 0x80000000
    other = base + b.line
    cmo_addr = base + 2 * b.line
    absent_cmo = base + 3 * b.line
    await b.read(base)
    line_bits = b.line.bit_length() - 1

    # DMARead uses parallel way reads when enabled.
    read_start = len(monitor.rows)
    assert await b.read(base, 7) == b.expected(base)
    assert any(
        r["spec_fire"] and r["query"] == (base >> line_bits)
        for r in monitor.rows[read_start:]
    ) == parallel_reads(dut)

    # DMAWrite skips parallel way reads on both hit (base) and miss (other),
    # including direct tag launch when FAST_TAG_LAUNCH=1.
    await b.tick(8)
    write_start = len(monitor.rows)
    mask = 0x80000181
    for address in (base, other):
        grant = await b.start(8, address, (1 << 256) - 1, mask)
        assert not grant[5]
        await b.finish(grant)
    write_rows = monitor.rows[write_start:]
    assert not any(r["spec_cycle"] or r["spec_fire"] for r in write_rows)
    assert not any(r["request_fire"] and r["req_spec"] for r in write_rows)
    if fast:
        assert any(
            r["request_fire"] and r["direct_tag"] and not r["req_spec"]
            for r in write_rows
        )
    for address in (base, other):
        expected = bytearray(b.expected(address).to_bytes(32, "little"))
        for index in range(32):
            if mask & (1 << index):
                expected[index] = 255
        assert await b.read(address) == int.from_bytes(expected, "little")

    # Zicbom CMOs (CleanBlock, FlushBlock, InvalBlock) skip parallel way reads
    # on both resident hits and absent lines, with direct launch when FAST_TAG_LAUNCH=1.
    for op in CMO_OPCODES:
        await b.read(cmo_addr)
        await b.tick(8)
        start = len(monitor.rows)
        for address in (cmo_addr, absent_cmo):
            grant = await b.start(op, address)
            assert grant[0] == GRANT_ACK and not grant[5]
            await b.finish(grant)
        rows = monitor.rows[start:]
        assert not any(r["spec_cycle"] or r["spec_fire"] for r in rows)
        assert not any(r["request_fire"] and r["req_spec"] for r in rows)
        if fast:
            assert any(
                r["request_fire"] and r["direct_tag"] and not r["req_spec"]
                for r in rows
            )

    # GetMZero still uses parallel way reads on a resident hit when enabled.
    await b.read(cmo_addr)
    await b.tick(8)
    gmz_start = len(monitor.rows)
    grant = await b.start(10, cmo_addr)
    assert not grant[5]
    await b.finish(grant, written=True)
    assert any(
        r["spec_fire"] and r["query"] == (cmo_addr >> line_bits)
        for r in monitor.rows[gmz_start:]
    ) == parallel_reads(dut)

    # Contended DMAWrite and CMO behind an active lookup go through tag_arbiter
    # (lookup_spec) and still skip parallel way reads.
    contend_base = base + b.conflict_stride
    contend_dma = base + 5 * b.line
    contend_cmo = base + 6 * b.line
    await b.read(contend_base)
    await b.read(contend_dma)
    await b.read(contend_cmo)
    await b.tick(8)
    for op, addr in ((8, contend_dma), (11, contend_cmo)):
        start = len(monitor.rows)
        await b.submit(0, contend_base, slot=0)
        await b.submit(
            op, addr, (1 << 256) - 1 if op == 8 else 0, mask if op == 8 else 0, slot=1
        )
        for _ in range(2):
            grant = await b.take_grant()
            assert not grant[5]
            await b.complete(grant)
        rows = monitor.rows[start:]
        target_block = addr >> line_bits
        target_fires = [
            r for r in rows if r["request_fire"] and r["req_block"] == target_block
        ]
        assert target_fires
        assert not any(r["req_spec"] for r in target_fires)
        assert not any(
            (r["spec_cycle"] or r["spec_fire"]) and r["query"] == target_block
            for r in rows
        )


@cocotb.test(skip=os.environ.get("FROST_TEST_SERVICE_COUNTERS") != "1")
async def service_counter_windows(dut: Any) -> None:
    """Count delayed writes, recall ownership, admission and blocked prefetches."""
    b = Home(dut)
    await b.reset()
    sums = [0] * 7
    pending: set[int] = set()
    external_sent_cycles = 0
    expected = [0] * 7

    def before() -> None:
        nonlocal external_sent_cycles
        # The integral starts after acceptance and includes the response edge.
        external_sent_cycles += len(pending)
        expected[:3] = [
            b.get(n).bit_count() for n in ("wb_sent_q", "wb_valid_q", "wb_frozen_q")
        ]
        request = unpack(b.get("i_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
        expected[6] = int(
            b.get("i_d_valid")
            and b.get("o_d_ready")
            and request[0] in (7, 8)
            and request[1] >> 7 == 2
        )
        if b.get("i_mem_resp_valid"):
            pending.discard(b.get("i_mem_resp_id"))
        if (
            b.get("o_mem_req_valid")
            and b.get("i_mem_req_ready")
            and b.get("o_mem_req_write")
        ):
            pending.add(b.get("o_mem_req_id"))

    def after() -> None:
        observed = unpack(b.get("o_write_perf_events") >> 8, (5, 5, 5, 1, 1, 1, 1))
        assert observed[:3] == tuple(expected[:3])
        assert observed[6] == expected[6]
        for i, value in enumerate(observed):
            sums[i] += value

    b.before_edge.append(before)
    b.observers.append(after)
    b.write_delay = 400
    lines = [0x80000000 + i * b.conflict_stride for i in range(9)]
    # Six writes dirty all ways and leave two detached writes pending.
    for address in lines[:6]:
        await b.finish(await b.start(8, address, 0x1234, 0xF))
    await b.read(lines[6])
    await b.prefetch(lines[7])
    await b.tick(10)
    assert sums[4] == 1
    assert b.reads_of(lines[7]) == 0
    b.read_delay = 200
    await b.submit(0, lines[8])
    for _ in range(100):
        if len(pending) == 4 and b.reads_of(lines[8]):
            break
        await b.tick()
    assert pending == {16, 17, 18, 19} and b.reads_of(lines[8]) == 1
    blocked_misses = []

    def witness_blocked() -> None:
        if b.get("array_response") and b.get("lookup_prefetch_q"):
            blocked_misses.append((b.get("array_hit"), b.get("decision_blocked")))

    b.before_edge.append(witness_blocked)
    await b.prefetch(lines[8])
    assert (0, 1) in blocked_misses
    assert sums[4] == 1  # The conflict declines without another WB decline.
    await b.wait("o_g_valid")
    grant = unpack(b.get("o_g"), (3, 9, 6, b.p, 256, 1, CTAG_BITS))
    await b.finish(grant)
    await b.tick(500)
    assert not pending
    assert sums[0] == external_sent_cycles > 0
    assert sums[1] >= sums[2] >= sums[0]
    assert sums[3] == 4 and sums[6] == 6
    assert sums[5] == 0  # Pause is observed by the cluster, outside the home.


@cocotb.test(skip=os.environ.get("FROST_TEST_SERVICE_COUNTERS") != "1")
async def service_counter_dma_sources(dut: Any) -> None:
    """Count both SoC DMA opcodes but exclude both hart line-client opcodes."""
    b = Home(dut)
    await b.reset()
    accepted = []
    b.observers.append(lambda: accepted.append(b.get("o_write_perf_events") >> 8 & 1))
    total = 0
    for index, (source, opcode) in enumerate(((2, 7), (0, 7), (2, 8), (0, 8))):
        grant = await b.start(
            opcode, 0x80000000 + index * b.line, data=0x1234, mask=0xF, source=source
        )
        await b.finish(grant)
        await b.tick(2)
        total += source == 2
        assert sum(accepted) == total


@cocotb.test(skip=os.environ.get("FROST_TEST_SERVICE_COUNTERS") != "1")
async def service_counter_clean_recall(dut: Any) -> None:
    """Check that a delayed clean recall owns a WB slot without a frozen write."""
    b = Home(dut)
    await b.reset()
    lines = [0x80000000 + i * b.conflict_stride for i in range(5)]
    for address in lines[:4]:
        await b.read(address)
        b.private[address] = (2, b.expected(address))
    sums = [0] * 7
    recall_levels = []
    b.probe_delay = 100

    def observe() -> None:
        values = unpack(b.get("o_write_perf_events") >> 8, (5, 5, 5, 1, 1, 1, 1))
        for i, value in enumerate(values):
            sums[i] += value
        if b.replies:
            recall_levels.append(values[:3])

    b.observers.append(observe)
    await b.read(lines[4])
    await b.tick(120)
    assert b.probes and all(not write for _, write, _ in b.transactions)
    assert any(valid > frozen for sent, valid, frozen in recall_levels)
    assert sums[1] > sums[2] >= sums[0] == 0
    assert sums[3:] == [1, 0, 0, 0]


@cocotb.test()
async def test_streaming_miss_under_sibling_hits(dut: Any) -> None:
    """A new way-zero hit lets a waiting streaming read use a spare way."""
    b = Home(dut)
    await b.reset()
    assert b.line in (32, 64)
    base = 0x80000000
    target = base + b.conflict_stride
    assert b.set_index(base) == b.set_index(target)

    granted_at = [0, 0]
    delays: list[int] = []
    fills: list[int] = []
    retries: list[int] = []
    masks: list[int] = []

    def observe() -> None:
        if b.get("i_c_valid") and b.get("o_c_ready"):
            _, _, addr, _, _ = unpack(b.get("i_c"), (9, 6, b.p, 2, 1))
            if addr in (base, base + 32):
                delays.append(b.cycle + 1 - granted_at[(addr - base) // 32])
        if fills or b.get("array_query") != target:
            return
        if dut.array.selecting.value:
            # The array samples exclusions one cycle before its reply.
            masks.append(b.get("streaming_exclude"))
            assert b.get("array_exclude") & 1 == b.get("completion_exclude") & 1
        if b.get("array_response"):
            if b.get("decision_fill"):
                fills.append(b.cycle + 1)
            else:
                assert b.get("retry_valid") and not b.get("retry_park")
                assert b.get("fill_free") and not b.get("array_available")
                retries.append(b.get("decision_tid"))

    b.before_edge.append(observe)

    async def read(slot: int) -> tuple[int, ...]:
        addr = base + slot * 32
        await b.submit(7, addr, slot=slot)
        g = await b.take_grant()
        assert g[1] == b.demand(7, addr, slot=slot)[0]
        assert g[3:6] == (addr, b.expected(addr), 0)
        granted_at[slot] = b.cycle
        return g

    await b.complete(await read(0))
    pins = [await read(slot) for slot in range(b.line // 32)]
    assert b.allocations == [(base, 0)]
    # An ordinary DMA miss can still allocate another way in the same set.
    control = target + b.conflict_stride
    assert b.set_index(control) == b.set_index(base)
    await b.submit(7, control, slot=3)
    grant = await b.take_grant()
    assert grant[3:6] == (control, b.expected(control), 0)
    assert b.allocations[-1][0] == control and b.allocations[-1][1] != 0
    await b.complete(grant)

    await b.submit(7, target, slot=2, non_alloc=1)
    start = b.cycle
    # Existing pins alone must not relax the way-zero policy.
    await b.tick(32)
    assert retries and not fills
    turns = 0
    if len(pins) == 1:
        # No sibling sector can hold a second pin across this one's release.
        await b.complete(pins.pop())
    else:
        # Renew one hit at a time. Way zero stays pinned through allocation.
        while not fills and b.cycle - start < 128:
            slot = turns % 2
            await b.complete(pins[slot])
            pins[slot] = await read(slot)
            turns += 1
        assert fills and turns

    waiting = await b.take_grant()
    assert len(set(retries)) == 1 and not b.get("o_fatal")
    assert waiting[1] == b.demand(7, target, slot=2, non_alloc=1)[0]
    assert waiting[2] == retries[0] and waiting[3:6] == (target, b.expected(target), 0)
    restricted = (1 << len(dut.streaming_exclude)) - 2
    assert masks == [restricted] * len(retries) + [0 if turns else restricted]
    assert len(b.allocations) == 3 and len(fills) == 1
    assert b.allocations[2][0] == target
    assert (b.allocations[2][1] != 0) == bool(turns)
    assert fills[0] - start < (128 if turns else 64)
    assert b.cycle - start < 128
    await b.complete(waiting)
    for pin in pins:
        await b.complete(pin)
    assert len(delays) == turns + b.line // 32 + 1 and max(delays) < 128


@cocotb.test()
async def sc_checks_exact_reservation_and_consumes_it(dut: Any) -> None:
    """Check width, byte address, acquisition, second SC and an intervening cut."""
    b = Home(dut)
    await b.reset()
    address = 0x80000100
    await b.read(address)

    async def attempt(offset: int, size: int, success: bool) -> None:
        q, packet = b.demand(4, address, slot=2, offset=offset, sc_size=size)
        await b.set(i_d_valid=1, i_d=packet)
        await b.wait("o_d_ready")
        await b.tick()
        await b.set(i_d_valid=0)
        for wrong in (
            (0, q ^ 2, address, offset, size),
            (0, q, address, offset ^ 8, size),
            (0, q, address, offset, size ^ 1),
        ):
            try:
                b.check_sc(*wrong)
            except AssertionError:
                continue
            raise AssertionError(f"accepted malformed CheckSC {wrong}")
        grant = await b.take_grant()
        assert grant[0] == (2 if success else 5)
        assert b.reservation is None
        await b.complete(grant, written=success)
        if success:
            b.set_modified(address, b.value(address))

    b.reserve(address + 8, 2)
    await attempt(8, 3, False)
    b.reserve(address + 16, 3)
    await attempt(8, 3, False)
    b.reserve(address + 8, 2)
    await attempt(8, 2, True)
    await attempt(8, 2, False)
    b.reserve(address + 8, 3)
    grant = await b.start(8, address, 0x71, 1)
    await b.finish(grant, written=True)
    await attempt(8, 3, False)


@cocotb.test()
async def test_byte_shared_generations(dut: Any) -> None:
    """Queue hart line-client and DMA identities at one sector before taking G."""
    b = Home(dut)
    await b.reset()
    cases = Cases(
        dut,
        "visibility",
        (
            (ops, sources, lane, overlap)
            for ops in ("WRW", "RWR")
            for sources in ((0, 2, 0), (2, 0, 2), (0, 2, 2), (2, 0, 0))
            for lane in (0, 7, 16, 31)
            for overlap in (False, True)
        ),
    )
    for index, key in enumerate(cases.order):
        ops, sources, lane, overlap = key
        base = 0x80000000 + index * b.line
        offset = (index % (b.line // 32)) * 32
        address = base + offset
        image = bytearray(cases.rng.randbytes(b.line))
        b.memory[base] = int.from_bytes(image, "little")
        b.read_delay = cases.rng.randrange(16, 32)
        queue = []
        for slot, kind in enumerate(ops):
            source = sources[slot]
            opcode = 8 if kind == "W" else 7
            pos = lane if overlap or slot == 0 else lane ^ 1
            payload = bytearray(cases.rng.randbytes(32))
            payload[pos] = image[offset + pos] ^ (0x5A if slot == 0 else 0xA5)
            mask = (1 << pos) if kind == "W" else 0
            data = int.from_bytes(payload, "little") if mask else 0
            # Verify the accepted identity independently of the D encoder.
            identity = slot if source == 0 else 9 + slot
            q = (source << 7) | (3 << 5) | (identity << 1)
            before = len(b.history)
            await b.submit(opcode, address, data, mask, slot=slot, source=source)
            assert len(b.history) == before + 1
            op = b.history[-1]
            assert (op.q, op.address, op.opcode, op.mask, op.data) == (
                q,
                address,
                opcode,
                mask,
                data,
            ), key
            # The existing monitor snapshots committed bytes at D. A reader
            # queued behind a pending write must also see that older mask.
            snapshot = bytes(image[offset : offset + 32])
            if mask:
                image[offset + pos] = payload[pos]
            else:
                op.image = int.from_bytes(snapshot, "little")
            queue.append((b.cycle, op, snapshot))
        assert len(b.requests) == len({op.q for _, op, _ in queue}) == 3
        cases.accept(key)
        for accepted, op, snapshot in queue:
            grant = await b.take_grant()
            assert b.cycle > accepted and grant[1] == op.q, (key, queue, grant)
            if op.opcode == 7:
                assert grant[4].to_bytes(32, "little") == snapshot, (key, grant)
            await b.complete(grant, written=op.opcode == 8)
            assert op.released
        for sector in range(0, b.line, 32):
            for reader in (5, 7):
                got = await b.read(base + sector, reader)
                assert got.to_bytes(32, "little") == image[sector : sector + 32], key
        cases.check(key)
    cases.finish(64)
