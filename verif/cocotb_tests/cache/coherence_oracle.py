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

"""External transaction records shared by the home and cluster peers."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


def unpack(value: int, widths: tuple[int, ...]) -> tuple[int, ...]:
    """Decode fields in their declared order."""
    fields = []
    for width in reversed(widths):
        fields.append(value & ((1 << width) - 1))
        value >>= width
    assert value == 0
    return tuple(reversed(fields))


def reply_keys(packet: int, address_bits: int, bus_bits: int) -> int:
    """Repeat the R transaction ID and sector number once per engine."""
    width = address_bits + 1
    count, leftover = divmod(bus_bits, width)
    assert count and not leftover
    _, tid, _, address, _ = unpack(packet, (2, 6, 2, address_bits, 265 + CTAG_BITS))
    key = (tid << (address_bits - 5)) | (address >> 5)
    return sum(key << (engine * width) for engine in range(count))


def merge(old: int, data: int, mask: int) -> int:
    """Merge enabled little-endian bytes."""
    bits = sum(255 << (8 * i) for i in range(mask.bit_length()) if mask >> i & 1)
    return (old & ~bits) | (data & bits)


@dataclass(frozen=True)
class MemoryRequest:
    """Memory transfer frozen at acceptance."""

    ident: int
    address: int
    write: bool
    data: int
    mask: int
    cycle: int


class MemoryPort:
    """Check line ownership before scheduling or completing a memory response."""

    def __init__(self, home: Any, line: int) -> None:
        """Size the valid ID ranges for this fixture."""
        self.line = line
        self.fills = len(home.fill_live_q)
        self.writebacks = len(home.wb_valid_q)
        self.live: dict[int, MemoryRequest] = {}
        self.latencies: set[int] = set()
        self.writes: list[MemoryRequest] = []

    def accept(
        self, get: Callable[[str], int], cycle: int, initial: int
    ) -> MemoryRequest:
        """Validate shape, direction and locked writeback lines at fire."""
        ident = get("o_mem_req_id")
        address = get("o_mem_req_addr")
        write = bool(get("o_mem_req_write"))
        mask = get("o_mem_req_mask")
        assert address % self.line == 0, (cycle, address)
        assert ident in (
            range(16, 16 + self.writebacks) if write else range(self.fills)
        ), (cycle, ident, write)
        assert ident not in self.live, (cycle, ident, self.live)
        assert mask == ((1 << self.line) - 1 if write else 0), (cycle, ident, mask)
        assert all(not r.write or r.address != address for r in self.live.values()), (
            cycle,
            address,
            self.live,
        )
        data = get("o_mem_req_data") if write else initial
        op = MemoryRequest(ident, address, write, data, mask, cycle)
        self.live[ident] = op
        if write:
            self.writes.append(op)
        return op

    def complete(
        self,
        get: Callable[[str], int],
        cycle: int,
        lines: dict[int, int],
        error: bool = False,
    ) -> None:
        """Only a successful write response makes the saved bytes visible."""
        ident = get("i_mem_resp_id")
        assert ident in self.live, (cycle, ident, self.live)
        op = self.live.pop(ident)
        assert cycle > op.cycle and get("i_mem_resp_data") == op.data
        if op.write:
            if not error:
                lines[op.address] = merge(lines.get(op.address, 0), op.data, op.mask)
        else:
            self.latencies.add(cycle - op.cycle)


@dataclass
class Demand:
    """One q generation from D through Release. The home allocates tid at G."""

    opcode: int
    q: int
    address: int
    offset: int
    size: int
    mask: int
    data: int
    image: int | None = None
    error: bool = False
    sc_success: bool | None = None
    tid: int | None = None
    done: bool = False
    released: bool = False
    error_payload: int = 0  # A directed error can carry poison data.

    @classmethod
    def decode(cls, packet: int, p: int) -> "Demand":
        """Save the operation at D acceptance."""
        op, q, addr, off, size, mask, _, _, _, data, _ = unpack(
            packet, (4, 9, p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS)
        )
        return cls(op, q, addr, off, size, mask, data)

    def check_grant(self, grant: tuple[int, ...], line: int) -> None:
        """Validate all specified fields before learning a tid."""
        code, q, tid, address, payload, error, _ = grant
        expected = (
            0,
            2,
            0,
            2,
            2 if self.sc_success else 5,
            3,
            3,
            3,
            4,
            4,
            6 if line == 64 else 2,
            4,
            4,
            4,
        )
        assert self.tid is None and (q, address, error) == (
            self.q,
            self.address,
            self.error,
        ), (self, grant)
        assert code == expected[self.opcode], (self, grant)
        assert tid in (range(20, 24) if self.opcode == 9 else range(20)), (self, grant)
        if self.opcode == 4:
            assert self.sc_success is not None
        if error:
            assert payload == self.error_payload, (self, grant)
        elif code == 4:
            assert payload == 0, (self, grant)
        elif self.image is not None and code != 5 and self.opcode != 10:
            assert payload == self.image, (self, grant)

    def complete(self, packet: tuple[int, ...], written: bool) -> None:
        """Check C once, with the same grant identity and disposal status."""
        assert self.tid is not None and not self.done
        assert packet == (
            self.q,
            self.tid,
            self.address,
            2 if self.error else 0,
            written,
        ), (self, packet)
        self.done = True

    def release(self, packet: tuple[int, ...]) -> None:
        """Consume exactly the U owed to this completed request."""
        assert self.done and not self.released
        assert packet == (self.q, self.tid, self.address), (self, packet)
        self.released = True


class AgentPort:
    """Observe every D, G, C and U edge of the cluster's external agent port."""

    def __init__(self, p: int) -> None:
        """Start with every q free."""
        self.p = p
        self.live: dict[int, Demand] = {}
        self.history: list[Demand] = []
        self.held: dict[str, int] = {}

    def edge(self, get: Callable[[str], int]) -> None:
        """Keep old identities live until U, including through stalls."""
        if get("i_rst"):
            self.live.clear()
            self.held.clear()
            return
        for channel in ("u", "c", "g", "d"):
            incoming = channel in ("c", "d")
            suffix = "" if channel == "d" else "_" + channel
            prefix = ("i" if incoming else "o") + "_agent"
            valid = get(prefix + suffix + "_valid")
            bits = get(prefix + "_" + channel)
            if channel in self.held:
                assert valid and self.held[channel] == bits, (channel, bits)
            if not valid:
                continue
            ready = get(("o" if incoming else "i") + "_agent" + suffix + "_ready")
            if channel == "g":
                grant = unpack(bits, (3, 9, 6, self.p, 256, 1, CTAG_BITS))
                op = self.live[grant[1]]
                op.check_grant(grant, 64)
                ready |= op.opcode == 9
            if not ready:
                self.held[channel] = bits
                continue
            self.held.pop(channel, None)
            if channel == "u":
                u = unpack(bits, (9, 6, self.p))
                self.live.pop(u[0]).release(u)
            elif channel == "c":
                c = unpack(bits, (9, 6, self.p, 2, 1))
                self.live[c[0]].complete(c, False)
            elif channel == "g":
                assert all(r.tid != grant[2] for r in self.live.values())
                op.tid = grant[2]
            else:
                op = Demand.decode(bits, self.p)
                assert op.q not in self.live and op.opcode in (7, 8, 9)
                self.live[op.q] = op
                self.history.append(op)


@dataclass
class StoreRecord:
    """One independently assembled sector in the ordered store buffer."""

    slot: int
    address: int
    data: int = 0
    mask: int = 0
    count: int = 0
    sealed: bool = False

    def add(self, data: int, mask: int) -> None:
        """Include simultaneous arrivals before the sealing edge."""
        assert not self.sealed and self.count < 32
        self.count += 1
        self.data = merge(self.data, data, mask)
        self.mask |= mask
        self.sealed = self.count == 32


class StoreQueue:
    """Track scalar stores, seal decisions and attainable installation prefixes."""

    def __init__(self, capacity: int = 8) -> None:
        """Start with no records and just the initial image."""
        self.capacity = capacity
        self.records: list[StoreRecord] = []
        self.head = 0
        self.boundaries = [0]

    def push(self, address: int, data: int, mask: int) -> bool:
        """Combine only at the youngest unsealed same-sector record."""
        sector = address & ~31
        tail = self.records[-1] if self.records else None
        combine = tail is not None and not tail.sealed and tail.address == sector
        if not combine:
            assert len(self.records) < self.capacity
            self.records.append(
                StoreRecord((self.head + len(self.records)) % self.capacity, sector)
            )
        self.records[-1].add(data << (8 * (address & 31)), mask << (address & 31))
        return combine

    def observe(self, get: Callable[[str], int], p: int, buffer: Any) -> None:
        """Check every surviving record, including the head before any pop."""
        assert get("store_head_index") == self.head
        assert get("store_count") == len(self.records)
        assert get("store_valid") == sum(1 << r.slot for r in self.records)
        if self.records:
            addresses, counts, seals = (
                get("store_" + name) for name in ("addr", "contributors", "sealed")
            )
            enables = int(buffer.data_we_q.value)
            slot = int(buffer.data_write_idx_q.value) if enables else None
            word = int(buffer.data_write_q.value) if enables else 0
            word_bytes = 16 if RVY else 8
            for r in self.records:
                assert addresses >> (p * r.slot) & ((1 << p) - 1) == r.address, r
                assert int(buffer.mask_ram[r.slot].value) == r.mask, r
                assert counts >> (6 * r.slot) & 63 == r.count, r
                assert seals >> r.slot & 1 == r.sealed, r
                # The pending word precedes its RAM write by one edge.
                # Check its enabled bytes and all other bytes in RAM, even
                # on younger records without a hardware read port.
                mask = r.mask
                while mask:
                    lane = (mask & -mask).bit_length() - 1
                    if r.slot == slot and (enables >> lane) & 1:
                        byte = (word >> (8 * (lane % word_bytes))) & 255
                    else:
                        byte = int(buffer.gen_data_byte[lane].data_ram[r.slot].value)
                    assert byte == (r.data >> (8 * lane)) & 255, (r, lane, byte)
                    mask &= mask - 1
            head = self.records[0]
            assert get("store_head_mask") == head.mask
            assert merge(0, get("store_head_data"), head.mask) == head.data

    def pop(self) -> StoreRecord:
        """Only a whole record, never an intermediate scalar, is installed."""
        r = self.records.pop(0)
        assert r.slot == self.head and r.sealed, r
        self.head = (self.head + 1) % self.capacity
        self.boundaries.append(self.boundaries[-1] + r.count)
        return r
