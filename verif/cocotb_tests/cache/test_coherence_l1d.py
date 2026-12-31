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

"""Exercise private service with independently held home channels."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.cache.coherence_oracle import reply_keys

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


class Private:
    """Step the private cache without coupling probe and grant receivers."""

    def __init__(self, dut: Any) -> None:
        """Record the cache interface."""
        self.dut = dut
        self.p = len(dut.i_address)
        self.acknowledged = 0
        self.installed = 0
        self.cycles = 0
        self._reset_perf()

    def _reset_perf(self) -> None:
        self.perf_owed = [0, 0]
        self.perf_peak = [0, 0]
        self.perf_hits = self.perf_misses = 0
        self.perf_preemptions = 0
        self.hit_context: list[bool] = []
        self.perf_previous = 0

    def get(self, name: str) -> int:
        """Read a packed signal."""
        return int(getattr(self.dut, name).value)

    async def set(self, **values: int) -> None:
        """Set inputs and settle combinational logic."""
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")

    def perf_reference(self) -> int:
        """Model the direct serializer, then delay its complete output.

        Keep one miss-context bit per deferred hit. Slot reuse preserves
        these bits. Reset discards them along with the delayed output.
        """
        if self.get("i_rst"):
            self._reset_perf()
            return 0
        raw = self.get("perf_raw")
        access, hit = (raw >> 11) & 1, (raw >> 10) & 1
        outstanding = (raw >> 3) & 31
        emit_miss = not access and self.perf_owed[1] != 0
        emit_hit = not access and not emit_miss and bool(self.hit_context)
        emit_under = emit_hit and any(self.hit_context)
        if access:
            self.perf_preemptions += int(any(self.perf_owed))
        unseen = ~self.get("perf_read_seen_q") & 255
        hits = self.get("merge_hit_slots") & unseen
        attached = self.get("merge_attach_slots") | self.get("path_attach_slots")
        self.hit_context.extend([bool(outstanding)] * hits.bit_count())
        self.perf_owed[0] = len(self.hit_context)
        self.perf_owed[1] += (attached & unseen).bit_count()
        for index, count in enumerate(self.perf_owed):
            self.perf_peak[index] = max(self.perf_peak[index], count)
            assert count <= 15, "Original pre-debit credit bound"
        if emit_hit:
            self.hit_context.remove(emit_under)
        self.perf_owed[0] = len(self.hit_context)
        self.perf_owed[1] -= emit_miss
        result = raw & ~((1 << 11) | (1 << 10) | (1 << 9) | (1 << 2))
        result |= (access | emit_hit | emit_miss) << 11
        result |= (hit | emit_hit) << 10
        result |= (((raw >> 9) & 1) | emit_miss) << 9
        result |= int((hit and outstanding != 0) or emit_under) << 2
        expected, self.perf_previous = self.perf_previous, result
        return expected

    async def tick(self, count: int = 1) -> None:
        """Advance the requested clock edges."""
        for _ in range(count):
            self.acknowledged += self.get("o_write_done")
            self.installed += self.get("store_pop")
            self.cycles += 1
            expected_perf = self.perf_reference()
            await self.set(i_clk=1)
            await self.set(i_clk=0)
            perf = self.get("o_perf_events")
            assert self.get("o_r_key") == reply_keys(
                self.get("o_r"), self.p, len(self.dut.o_r_key)
            )
            assert perf == expected_perf, (
                f"Performance stream at cycle {self.cycles}: "
                f"{perf:#06x} != {expected_perf:#06x}"
            )
            # Main hit, hit-port answer and store combination can coincide.
            self.perf_hits += (perf >> 10 & 1) + (perf >> 13 & 1) + (perf >> 15 & 1)
            self.perf_misses += perf >> 9 & 1

    def check_merge_drain(self, hits: int, misses: int) -> None:
        """Compare exported pulses with the workload and check both serializer stages."""
        assert (self.perf_hits, self.perf_misses) == (hits, misses)
        assert self.perf_owed == [0, 0]
        assert not self.get("perf_merge_hit_q") and not self.get("perf_merge_miss_q")
        assert not self.get("perf_owed_hit_q") and not self.get("perf_owed_miss_q")

    async def wait(self, name: str, value: int = 1) -> None:
        """Bound a protocol wait."""
        for _ in range(200):
            if self.get(name) == value:
                return
            await self.tick()
        raise AssertionError(f"{name} did not become {value}")

    async def reset(self) -> None:
        """Clear ownership and finish tag initialization."""
        if RVY:
            for pin in ("i_write_cap", "i_write_hi", "i_write_ctag"):
                getattr(self.dut, pin).value = 0
        for name in (
            "i_clk",
            "i_rst",
            "i_fatal_stop",
            "i_read_valid",
            "i_read_id",
            "i_read_kind",
            "i_read_size",
            "i_read_tag",
            "i_address",
            "i_read_ready",
            "i_write_mask",
            "i_write_data",
            "i_write_atomic",
            "i_write_sc",
            "i_write_zero",
            "i_write_tag",
            "i_atomic_protected",
            "i_sc_valid",
            "i_sc_address",
            "i_sc_size",
            "i_sc_tag",
            "i_sc_commit",
            "i_sc_result_ready",
            "i_reservation_valid",
            "i_reservation_addr",
            "i_reservation_size",
            "i_maint_valid",
            "i_maint_line",
            "i_maint_address",
            "i_cut_admit_ready",
            "i_cut_admit_clean",
            "i_cut_inval_done",
            "i_d_ready",
            "i_p_valid",
            "i_p",
            "i_r_ready",
            "i_w_ready",
            "i_wa_valid",
            "i_wa",
            "i_g_valid",
            "i_g",
            "i_c_ready",
            "i_u_valid",
            "i_u",
        ):
            getattr(self.dut, name).value = 0
        await self.set(i_rst=1)
        await self.tick(2)
        await self.set(i_rst=0)
        await self.tick(20)
        self.acknowledged = 0
        self.installed = 0


@cocotb.test()
async def held_probe_reply_defers_grant_application(dut: Any) -> None:
    """Apply a grant once after the preceding probe reply is accepted."""
    for store in (False, True):
        b = Private(dut)
        await b.reset()
        address = 0x80000000
        await b.set(
            i_address=address,
            i_write_mask=255 if store else 0,
            i_write_data=0xAABBCCDD,
            i_read_valid=int(not store),
        )
        await b.tick()
        await b.set(i_read_valid=0, i_write_mask=0)
        await b.wait("o_d_valid")
        demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
        await b.set(i_d_ready=1)
        await b.tick()
        await b.set(i_d_ready=0)
        probe = pack(
            (2, 0),
            (6, 8),
            (1, 0),
            (b.p, address + 128),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 0),
        )
        await b.set(i_p_valid=1, i_p=probe)
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        grant = pack(
            (3, 2 if store else 0),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, 0x12345678),
            (1, int(not store)),
            (CTAG_BITS, 0),
        )
        await b.set(i_g_valid=1, i_g=grant)
        await b.wait("o_g_ready")
        await b.tick()
        await b.set(i_g_valid=0)
        await b.wait("o_r_valid")
        for _ in range(24):
            assert not b.get("grant_ready")
            assert not b.get("done_q") and not b.get("o_read_valid")
            if store:
                assert b.get("o_pending_store")
            await b.tick()
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0)
        if store:
            await b.wait("o_store_ready")
            await b.set(
                i_address=address + 8, i_write_mask=255, i_write_data=0x99887766
            )
            await b.tick()
            await b.set(i_write_mask=0)
        else:
            await b.wait("o_read_valid")
            assert b.get("o_read_error")
        await b.wait("o_c_valid")
        completion = unpack(b.get("o_c"), (9, 6, b.p, 2, 1))
        assert completion[0:3] == (demand[1], 0, address)
        assert completion[3] == (0 if store else 2)
        await b.set(i_c_ready=1)
        await b.tick()
        await b.set(
            i_c_ready=0, i_u_valid=1, i_u=pack((9, demand[1]), (6, 0), (b.p, address))
        )
        await b.wait("o_u_ready")
        await b.tick()
        await b.set(i_u_valid=0)
        if store:
            await b.wait("o_pending_store", 0)
            await b.tick()
            assert b.acknowledged == 2 and b.installed == 2
            await b.set(i_read_valid=1, i_read_id=0, i_address=address + 8)
            await b.tick()
            await b.set(i_read_valid=0)
            await b.wait("o_read_valid")
            assert b.get("o_read_data") == 0x99887766
        assert not b.get("o_fatal")


@cocotb.test()
async def probe_reply_waits_for_cut_and_preserves_dirty_bytes(dut: Any) -> None:
    """Finish state updates and the observation cut before exposing a held reply."""
    b = Private(dut)
    await b.reset()
    address = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    stored = 0xFEDCBA9876543210
    await b.set(i_address=address, i_write_mask=255, i_write_data=stored)
    await b.tick()
    await b.set(i_write_mask=0)
    await b.wait("o_d_valid")
    demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    await b.set(i_d_ready=1)
    await b.tick()
    await b.set(
        i_d_ready=0,
        i_g_valid=1,
        i_g=pack(
            (3, 2),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, pattern),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_c_valid")
    await b.set(i_c_ready=1)
    await b.tick()
    await b.set(
        i_c_ready=0, i_u_valid=1, i_u=pack((9, demand[1]), (6, 0), (b.p, address))
    )
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)
    expected = (pattern & ~((1 << 64) - 1)) | stored
    # The first snapshot copies the dirty bytes. The repeat keeps M and
    # the ordinary downgrade supplies the bytes even after that repeat.
    probes = (
        (3, 3, 1),
        (3, 3, 0),
        (0, 2, 1),
        (3, 2, 0),
        (0, 2, 0),
        (1, 0, 0),
        (0, 0, 0),
        (3, 0, 0),
    )
    for tid, (opcode, state, data_valid) in enumerate(probes, start=1):
        probe = pack(
            (2, opcode),
            (6, tid),
            (1, 0),
            (b.p, address),
            (2, 2),
            (2, int(opcode == 1)),
            (9, 0),
            (5, 0),
            (3, 0),
        )
        await b.set(i_p_valid=1, i_p=probe)
        await b.wait("o_p_ready")
        if opcode == 1:
            assert b.get("o_cut_hold") and b.get("o_cut_address") == address
            assert b.get("o_cut_admit_valid")
        await b.tick()
        await b.set(i_p_valid=0)
        if opcode == 1:
            for _ in range(8):
                assert b.get("o_cut_hold") and not b.get("o_r_valid")
                await b.tick()
            await b.set(i_cut_admit_ready=1)
            await b.wait("o_cut_inval_valid")
            for _ in range(8):
                assert b.get("o_cut_hold") and not b.get("o_r_valid")
                await b.tick()
            await b.set(i_cut_inval_done=1)
        await b.wait("o_r_valid")
        held = b.get("o_r")
        reply = unpack(held, (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS))
        assert reply[1] == tid and reply[4] == address and not reply[13]
        assert (reply[0], reply[5], reply[7]) == (data_valid, state, data_valid)
        if data_valid:
            assert reply[8] == expected
        if opcode == 3:
            assert not b.get("o_cut_hold") and not b.get("o_cut_admit_valid")
        for _ in range(8):
            assert b.get("o_r_valid") and b.get("o_r") == held
            assert not b.get("o_p_ready")
            await b.tick()
        await b.set(i_r_ready=1)
        await b.tick()
        assert b.get("o_cut_release") == int(opcode == 1)
        await b.set(i_r_ready=0, i_cut_admit_ready=0, i_cut_inval_done=0)
    assert not b.get("o_fatal")


@cocotb.test()
async def continuous_probes_yield_to_ready_local_work(dut: Any) -> None:
    """Install grants and finish committed writes while unrelated probes stay offered."""
    for kind in ("store", "amo", "sc"):
        b = Private(dut)
        await b.reset()
        address = 0x80000000
        await b.set(i_atomic_protected=1, i_address=address)
        if kind == "sc":
            await b.set(
                i_sc_valid=1,
                i_sc_address=address,
                i_sc_size=3,
                i_sc_tag=3,
                i_reservation_valid=1,
                i_reservation_addr=address,
                i_reservation_size=3,
            )
            await b.wait("o_sc_ready")
            await b.tick()
            await b.set(i_sc_valid=0)
        else:
            await b.set(
                i_read_valid=int(kind == "amo"),
                i_read_kind=2,
                i_read_size=3,
                i_read_tag=3,
                i_write_mask=255 if kind == "store" else 0,
                i_write_data=0x12345678,
            )
            await b.tick()
            await b.set(i_read_valid=0, i_write_mask=0)
        await b.wait("o_d_valid")
        demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
        await b.set(i_d_ready=1)
        await b.tick()
        await b.set(i_d_ready=0, i_r_ready=1)
        if kind == "sc":
            for opcode in (2, 0):
                await b.set(
                    i_p_valid=1,
                    i_p=pack(
                        (2, opcode),
                        (6, 0),
                        (1, 0),
                        (b.p, address),
                        (2, 0),
                        (2, 3 if opcode == 2 else 0),
                        (9, demand[1]),
                        (5, 0),
                        (3, 3),
                    ),
                )
                await b.wait("o_p_ready")
                await b.tick()
                await b.set(i_p_valid=0)
                await b.wait("o_r_valid")
                fields = unpack(
                    b.get("o_r"),
                    (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS),
                )
                assert not fields[13]
                if opcode == 2:
                    assert fields[0] == 2 and fields[12]
                await b.tick()
        accepted = 0
        replied = 0

        async def offer() -> None:
            await b.set(
                i_p_valid=1,
                i_p=pack(
                    (2, 0),
                    (6, accepted % 64),
                    (1, 0),
                    (b.p, address + 128),
                    (2, 2),
                    (2, 0),
                    (9, 0),
                    (5, 0),
                    (3, 0),
                ),
            )

        async def step() -> None:
            nonlocal accepted, replied
            take = b.get("o_p_ready") and b.get("i_p_valid")
            replied += b.get("o_r_valid")
            await b.tick()
            if take:
                accepted += 1
                await offer()
            assert not b.get("o_fatal")

        await offer()
        for _ in range(20):
            if accepted:
                break
            await step()
        assert accepted
        await b.set(
            i_g_valid=1,
            i_g=pack(
                (3, 2),
                (9, demand[1]),
                (6, 0),
                (b.p, address),
                (256, 0xAABBCCDD),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await b.wait("o_g_ready")
        await step()
        await b.set(i_g_valid=0)
        for _ in range(100):
            installed = (
                not b.get("o_pending_store")
                if kind == "store"
                else (
                    b.get("o_sc_result_valid")
                    if kind == "sc"
                    else b.get("o_read_valid")
                )
            )
            if installed:
                break
            await step()
        else:
            raise AssertionError(f"{kind} grant starved behind probes")
        before = replied
        for _ in range(40):
            await step()
        assert replied >= before + 3
        if kind == "sc":
            assert b.get("o_sc_success") and not b.get("o_sc_error")
            await b.set(i_sc_commit=1)
            await step()
            await b.set(i_sc_commit=0)
        if kind == "store":
            await b.set(i_c_ready=1)
            for _ in range(20):
                if b.get("o_c_valid"):
                    await step()
                    break
                await step()
            else:
                raise AssertionError("store completion did not progress")
            await b.set(
                i_c_ready=0,
                i_u_valid=1,
                i_u=pack((9, demand[1]), (6, 0), (b.p, address)),
            )
            assert b.get("o_u_ready")
            await step()
            await b.set(i_u_valid=0)
            assert b.get("o_store_ready")
        await b.set(
            i_write_mask=255,
            i_write_data=0xFEDCBA9876543210,
            i_write_atomic=int(kind != "store"),
            i_write_sc=int(kind == "sc"),
            i_write_tag=3,
        )
        await step()
        await b.set(i_write_mask=0)
        for _ in range(100):
            if b.get("o_write_done"):
                break
            await step()
        else:
            raise AssertionError(f"{kind} write starved behind probes")
        assert b.get("o_sc_write_done") == int(kind == "sc")
        if kind == "store":
            for _ in range(100):
                if not b.get("o_pending_store"):
                    break
                await step()
            else:
                raise AssertionError(
                    "accepted store installation starved behind probes"
                )
            assert b.installed == 2
        before = replied
        for _ in range(40):
            await step()
        assert replied >= before + 3
        assert accepted - replied <= 1


@cocotb.test()
async def check_sc_samples_after_capture(dut: Any) -> None:
    """Sample the reservation on the edge after P and preserve the complete held R."""
    b = Private(dut)
    address = 0x80000000
    for before, sampled in ((0, 1), (1, 0)):
        await b.reset()
        await b.set(
            i_atomic_protected=1,
            i_sc_valid=1,
            i_sc_address=address,
            i_sc_size=3,
            i_sc_tag=3,
            i_reservation_valid=before,
            i_reservation_addr=address,
            i_reservation_size=3,
        )
        await b.wait("o_sc_ready")
        await b.tick()
        await b.set(i_sc_valid=0)
        await b.wait("o_d_valid")
        demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
        await b.set(i_d_ready=1)
        await b.tick()
        await b.set(
            i_d_ready=0,
            i_p_valid=1,
            i_p=pack(
                (2, 2),
                (6, 9),
                (1, 0),
                (b.p, address),
                (2, 0),
                (2, 3),
                (9, demand[1]),
                (5, 0),
                (3, 3),
            ),
        )
        await b.wait("o_p_ready")
        await b.tick()
        assert not b.get("o_r_valid")
        await b.set(i_p_valid=0, i_reservation_valid=sampled)
        await b.tick()
        await b.set(i_reservation_valid=before)
        await b.wait("o_r_valid")
        held = b.get("o_r")
        fields = unpack(held, (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS))
        assert fields[0] == 2 and fields[12] == sampled and not fields[13]
        for _ in range(12):
            assert b.get("o_r_valid") and b.get("o_r") == held
            await b.tick()


@cocotb.test()
async def continuous_probes_allow_read_acquisition(dut: Any) -> None:
    """Reserve a read turn within three completed probes and apply its grant."""
    b = Private(dut)
    await b.reset()
    address = 0x80000000
    await b.set(
        i_p_valid=1,
        i_r_ready=1,
        i_p=pack(
            (2, 0),
            (6, 8),
            (1, 0),
            (b.p, address + 128),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 0),
        ),
        i_read_valid=1,
        i_address=address,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    replies = 0
    for _ in range(100):
        if b.get("o_d_valid"):
            break
        replies += b.get("o_r_valid")
        await b.tick()
    else:
        raise AssertionError("read acquisition starved behind probes")
    assert 1 <= replies <= 3
    demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    await b.set(i_d_ready=1)
    await b.tick()
    await b.set(
        i_d_ready=0,
        i_g_valid=1,
        i_g=pack(
            (3, 1),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, 0x12345678),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_read_valid")
    assert b.get("o_read_data") == 0x12345678 and not b.get("o_read_error")
    for _ in range(12):
        assert b.get("o_read_valid") and b.get("o_read_data") == 0x12345678
        await b.tick()


async def store(b: Private, address: int, data: int, mask: int = 255) -> None:
    """Use a launch credit on the edge before presenting the write."""
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(i_address=address, i_write_mask=mask, i_write_data=data)
    await b.tick()
    await b.set(i_write_mask=0)
    assert b.get("o_write_done")


async def getm(b: Private, address: int, data: int, error: bool = False) -> None:
    """Supply the oldest store's grant and retain its identity through release."""
    await b.wait("o_d_valid")
    demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    assert demand[0] == 1 and demand[2] == address
    await b.set(i_d_ready=1)
    await b.tick()
    await b.set(
        i_d_ready=0,
        i_g_valid=1,
        i_g=pack(
            (3, 2),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, data),
            (1, error),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    if error:
        await b.wait("o_fatal")
        return
    await b.wait("o_c_valid")
    await b.set(i_c_ready=1)
    await b.tick()
    await b.set(
        i_c_ready=0, i_u_valid=1, i_u=pack((9, demand[1]), (6, 0), (b.p, address))
    )
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)


async def probe_reply(
    b: Private, address: int, opcode: int, *, latency: int | None = None
) -> tuple[int, ...]:
    """Return the held R packet after a recall, DMA write or DMA read."""
    external = opcode != 0
    await b.set(
        i_p_valid=1,
        i_p=pack(
            (2, opcode),
            (6, 1),
            (1, 0),
            (b.p, address),
            (2, 2 if external else 0),
            (2, int(opcode == 1) if external else 2),
            (9, 0x160 if external else 0),
            (5, 0),
            (3, 5 if external else 0),
        ),
        i_cut_admit_ready=1,
        i_cut_admit_clean=1,
    )
    await b.wait("o_p_ready")
    capture = b.cycles
    if opcode == 1:
        assert b.get("o_cut_hold") and b.get("o_cut_admit_valid")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")
    if latency is not None:
        assert b.cycles - capture == latency, (b.cycles - capture, latency)
    held = b.get("o_r")
    reply = unpack(held, (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS))
    assert reply[1:5] == (1, 0, 0, address) and not reply[13]
    for _ in range(8):
        assert not b.get("o_p_ready") and not b.get("store_pop")
        await b.tick()
        assert b.get("o_r_valid") and b.get("o_r") == held
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    return reply


async def collect_modified(
    b: Private, address: int, *, invalidate: bool = False
) -> int:
    """Collect dirty bytes through an ordinary downgrade or invalidation."""
    reply = await probe_reply(b, address, int(invalidate))
    assert reply[0] == 1 and reply[7] == 1
    return reply[8]


@cocotb.test()
async def snapshot_with_home_bytes_ready(dut: Any) -> None:
    """Check probe service after the home's baseline is already available."""
    b = Private(dut)
    await b.reset()
    address = 0x80000000
    home = int.from_bytes(bytes(range(32)), "little")
    for first_probe in (3, 0):
        # Exercise retained M and ordinary M-to-S from the same starting
        # permission. Each trial ends by invalidating the resident copy.
        byte = 0xA0 + first_probe
        await store(b, address, byte, mask=1)
        await getm(b, address, home)
        expected = (home & ~255) | byte
        retained = first_probe == 3
        state = 3 if retained else 2
        for opcode, after, data_valid, clocks in (
            # The previous trial ends with a clear snapshot. Defer the
            # next ProbeRead by one cycle before its resident lookup.
            (first_probe, state, 1, 6 if retained else 7),
            (3, state, 0, 3),
            (1, 0, int(retained), 6 if retained else 4),
            (3, 0, 0, 3),
        ):
            # Dispatch P after the resident home row and any preceding
            # dirty update are available. No CPU load needs cut replay.
            await b.tick(12)
            r = await probe_reply(b, address, opcode, latency=clocks)
            assert (r[0], r[5], r[7], r[9]) == (data_valid, after, data_valid, 0)
            if data_valid:
                assert r[8] == expected
                home = r[8]
            assert home == expected


@cocotb.test()
async def retained_snapshot_between_store_installations(dut: Any) -> None:
    """Read the installed bytes while GetM blocks two pending stores."""
    b = Private(dut)
    await b.reset()
    a = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    await store(b, a, pattern & ((1 << 64) - 1))
    await getm(b, a, pattern)
    await store(b, a + 32, 0x44)
    await b.wait("o_d_valid")
    await store(b, a + 8, 0x9988, mask=3)
    before = b.installed
    for has_data in (1, 0):
        reply = await probe_reply(b, a, 3)
        assert (reply[0], reply[5], reply[7], reply[9]) == (has_data, 3, has_data, 0)
        if has_data:
            assert reply[8] == pattern
        assert b.get("o_block_valid").bit_count() == 2 and b.installed == before
    await getm(b, a + 32, 0)
    # No other demand has a receiver. The younger store must hit M.
    await b.wait("o_pending_store", 0)
    reply = await probe_reply(b, a, 3)
    assert (reply[5], reply[7], reply[8]) == (
        3,
        1,
        (pattern & ~(0xFFFF << 64)) | (0x9988 << 64),
    )
    assert b.installed == 3 and b.acknowledged == 3


@cocotb.test()
async def snapshot_credit_follows_the_replaced_way(dut: Any) -> None:
    """Displace same-set sectors with opposite obligations to the home."""
    base = 0x80000000
    rows = [base + index * 128 for index in range(4)]
    seed = int.from_bytes(bytes(range(32)), "little")
    saw_discard = saw_put = False
    for stale in rows:
        b = Private(dut)
        await b.reset()
        images = {}
        for index, address in enumerate(rows):
            images[address] = (seed & ~255) | (31 + index)
            await store(b, address, 31 + index, mask=1)
            await getm(b, address, seed)
            reply = await probe_reply(b, address, 3)
            assert (reply[5], reply[7], reply[8]) == (3, 1, images[address])
        await store(b, stale, 0xE7, mask=1)
        await b.wait("o_pending_store", 0)
        images[stale] = (images[stale] & ~255) | 0xE7
        # Identical hit order in all four runs gives the same replacement.
        for address in rows:
            await b.set(i_address=address, i_read_valid=1, i_read_id=0)
            await b.tick()
            await b.set(i_read_valid=0)
            await b.wait("o_read_valid")
            assert b.get("o_read_data") == images[address] & ((1 << 64) - 1)
            await b.set(i_read_ready=1)
            await b.tick()
            await b.set(i_read_ready=0)
        new = base + 4 * 128
        missing = await probe_reply(b, new, 3)
        assert (missing[5], missing[7], missing[9]) == (0, 0, 0)
        await store(b, new, 11)
        await getm(b, new, 0)
        has_put = bool(b.get("o_w_valid"))
        frozen = b.get("o_w")
        victim = None
        for address in rows:
            reply = await probe_reply(b, address, 3)
            assert reply[7] == int(address == stale)
            if reply[7]:
                assert reply[8] == images[address]
            if reply[5] == 0:
                assert victim is None and bool(reply[9]) == has_put
                victim = address
                if has_put:
                    assert victim == stale
                    put = unpack(frozen, (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                    assert (put[3], put[4]) == (victim, images[victim])
                    await b.set(i_wa_valid=1, i_wa=put_ack(b, put, True))
                    await b.wait("o_wa_ready")
                    await b.tick()
                    await b.set(i_wa_valid=0)
                    saw_put = True
                else:
                    assert victim != stale
                    saw_discard = True
            else:
                assert reply[5] == 3 and not reply[9]
        assert victim is not None
        assert not b.get("wb_live") and not b.get("o_fatal")
    assert saw_put and saw_discard


@cocotb.test()
async def buffered_masked_hits_preserve_order_and_cadence(dut: Any) -> None:
    """Install overlapping and disjoint bytes with two accepted sectors held."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    expected = {base: pattern, base + 32: pattern}
    for address in expected:
        await store(b, address, pattern & ((1 << 64) - 1))
        await getm(b, address, pattern)
    # Both lines have Modified permission. Each write has a distinct payload.
    writes = [
        (
            base + (index % 2) * 32 + ((index // 2) % 4) * 8,
            0x1020304050607080 + index,
            (255, 1, 3, 15, 128)[index % 5],
        )
        for index in range(32)
    ]
    accepted = 0
    install_cycles = []
    two_sectors = False
    for _ in range(400):
        if b.get("store_pop"):
            install_cycles.append(b.cycles)
        if b.get("o_block_valid").bit_count() == 2:
            holds = b.get("o_block_addr")
            sectors = {
                ((holds >> (slot * b.p)) & ((1 << b.p) - 1)) >> 5
                for slot in range(len(b.dut.o_block_valid))
                if b.get("o_block_valid") & (1 << slot)
            }
            two_sectors |= len(sectors) == 2
        launch = accepted < len(writes) and b.get("o_store_ready")
        await b.tick()
        if launch:
            address, data, mask = writes[accepted]
            accepted += 1
            await b.set(i_address=address, i_write_data=data, i_write_mask=mask)
            sector = address & ~31
            for byte in range(8):
                if mask & (1 << byte):
                    shift = ((address & 24) + byte) * 8
                    expected[sector] = (expected[sector] & ~(255 << shift)) | (
                        ((data >> (byte * 8)) & 255) << shift
                    )
        else:
            await b.set(i_write_mask=0)
        if accepted == len(writes) and not b.get("o_pending_store"):
            break
    else:
        raise AssertionError("buffered hit burst did not drain")
    assert len(install_cycles) == len(writes)
    # Each sector needs one tag lookup. Every subsequent head reuses
    # the way of the store two positions earlier in program order.
    gaps = [b - a for a, b in zip(install_cycles, install_cycles[1:])]
    assert gaps == [6] + [4] * (len(writes) - 2)
    assert two_sectors and b.acknowledged == 34 and b.installed == 34
    # Probe launch directly follows StoreOp and must read the full dirty image.
    for address, data in expected.items():
        assert await collect_modified(b, address) == data
    assert not b.get("o_fatal")


@cocotb.test()
async def buffered_hit_burst_yields_to_waiting_reads(dut: Any) -> None:
    """Serve an unrelated read between buffered hits and preserve both writes."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    for address in (base, base + 32):
        await store(b, address, pattern & ((1 << 64) - 1))
        await getm(b, address, pattern)
    await store(b, base, 0x1122334455667788)
    await store(b, base + 8, 0x99AABBCCDDEEFF00)
    assert b.get("o_block_valid").bit_count() == 2
    await b.set(i_read_valid=1, i_read_id=0, i_address=base + 32)
    await b.tick()
    await b.set(i_read_valid=0)
    events = []
    for _ in range(80):
        if b.get("store_pop"):
            events.append("store")
        # Count every read answer across controller hits, fill answers and the
        # hit path (stage-3 bypass or stage-4 buffered): the hit path answers
        # beside the installations, and the controller only if refused.
        if (
            b.get("read_hit")
            or b.get("read_fill")
            or b.get("bypass_path_s3")
            or b.get("s4_valid_q")
        ):
            events.append("read")
            assert b.get("o_pending_store")
        assert not b.get("o_d_valid") and not b.get("o_fatal")
        await b.tick()
        if b.get("o_read_valid") and not b.get("o_pending_store"):
            break
    else:
        raise AssertionError("mixed read and buffered hits did not drain")
    assert sorted(events) == ["read", "store", "store"] and events[-1] == "store"
    assert b.get("o_read_data") == pattern & ((1 << 64) - 1)
    assert not b.get("o_read_error")
    assert b.acknowledged == 4 and b.installed == 4
    expected = (pattern & ~((1 << 128) - 1)) | (0x99AABBCCDDEEFF00 << 64)
    expected |= 0x1122334455667788
    assert await collect_modified(b, base) == expected


@cocotb.test()
async def buffered_tail_reacquires_after_probe_and_delayed_getm(dut: Any) -> None:
    """Require a queued hit to recheck permission after an intervening probe."""
    for invalidate in (False, True):
        b = Private(dut)
        await b.reset()
        base = 0x80000000
        pattern = int.from_bytes(bytes(range(32)), "little")
        await store(b, base, pattern & ((1 << 64) - 1))
        await getm(b, base, pattern)
        await store(b, base + 32, 0x1234)
        await b.wait("o_d_valid")
        await store(b, base + 8, 0xAABBCCDD, 15)
        assert b.get("o_block_valid").bit_count() == 2
        before = b.installed
        assert await collect_modified(b, base, invalidate=invalidate) == pattern
        assert b.installed == before and b.get("o_block_valid").bit_count() == 2
        await getm(b, base + 32, pattern)
        assert b.get("o_pending_store")
        await getm(b, base, pattern)
        await b.wait("o_pending_store", 0)
        expected = (pattern & ~(0xFFFFFFFF << 64)) | (0xAABBCCDD << 64)
        assert await collect_modified(b, base) == expected
        assert b.acknowledged == 3 and b.installed == 3
        assert not b.get("o_fatal")


@cocotb.test()
async def store_error_stops_younger_installation_and_reset_clears_credit(
    dut: Any,
) -> None:
    """Keep the younger hit uninstalled after the oldest acquisition fails."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    await store(b, base, 0x1122)
    await getm(b, base, 0)
    await store(b, base + 32, 0x3344)
    await b.wait("o_d_valid")
    await store(b, base, 0x5566)
    assert b.get("o_block_valid").bit_count() == 2
    before = b.installed
    await getm(b, base + 32, 0, error=True)
    assert b.get("o_fatal_addr") == base + 32
    await b.tick(30)
    assert b.installed == before and b.get("o_block_valid").bit_count() == 2
    assert not b.get("o_store_ready")
    await b.reset()
    assert not b.get("o_pending_store") and not b.get("o_write_done")
    assert not b.get("o_block_valid") and not b.get("o_fatal")
    await store(b, base, 0x7788)
    await getm(b, base, 0)
    assert await collect_modified(b, base) == 0x7788


@cocotb.test()
async def fatal_stop_holds_the_controller_from_the_next_cycle(dut: Any) -> None:
    """Service stops one cycle after a stop rises and returns after reset."""
    b = Private(dut)
    await b.reset()
    await b.set(i_fatal_stop=1)
    assert b.get("o_p_ready") and b.get("o_store_ready")
    await b.tick()
    assert not b.get("o_p_ready") and not b.get("o_store_ready")
    await b.tick(4)
    assert not b.get("o_p_ready") and not b.get("o_store_ready")
    await b.set(i_fatal_stop=0, i_rst=1)
    await b.tick()
    await b.set(i_rst=0)
    assert b.get("o_p_ready") and b.get("o_store_ready")


@cocotb.test()
async def frozen_writeback_blocks_buffered_tail_until_ack(dut: Any) -> None:
    """Preserve frozen bytes across tail promotion, accepted W and absorbed W."""
    for absorbed in (False, True):
        b = Private(dut)
        await b.reset()
        base = 0x80000000
        # Five sectors compete for the four ways of one set.
        images = {}
        for index in range(5):
            address = base + index * 128
            data = 0x1020304050607000 + index
            images[address] = data
            await store(b, address, data)
            await getm(b, address, 0)
        await b.wait("o_w_valid")
        frozen = b.get("o_w")
        put = unpack(frozen, (1, 1, 1, b.p, 256, 1, CTAG_BITS))
        victim = put[3]
        assert put[4] == images[victim]
        resident = base + 4 * 128
        assert victim != resident
        await store(b, resident + 8, 0x88776655, 15)
        await store(b, victim + 8, 0xAABBCCDD, 15)
        assert b.get("o_block_valid").bit_count() == 2
        before = b.installed
        if absorbed:
            assert await collect_modified(b, victim) == images[victim]
            reply = unpack(
                b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
            )
            assert reply[9] and reply[10] == put[1]
        else:
            await b.set(i_w_ready=1)
            await b.tick()
            await b.set(i_w_ready=0)
        await b.tick(30)
        assert b.installed == before + 1
        assert b.get("o_pending_store") and b.get("o_block_valid").bit_count() == 1
        assert not b.get("o_d_valid") and b.get("o_w") == frozen
        await b.set(
            i_wa_valid=1,
            i_wa=pack(
                (1, put[0]),
                (1, put[1]),
                (1, put[2]),
                (b.p, victim),
                (1, absorbed),
                (6, 1 if absorbed else 0),
                (1, 0),
            ),
        )
        await b.wait("o_wa_ready")
        await b.tick()
        await b.set(i_wa_valid=0)
        await getm(b, victim, images[victim])
        assert await collect_modified(b, victim) == images[victim] | (0xAABBCCDD << 64)
        assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(absorbed=[False, True])
async def reserved_store_credit_survives_maintenance_offer(
    dut: Any, absorbed: bool
) -> None:
    """Capture an already launched store when maintenance closes admission."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    await store(b, base, 0x1122)
    await getm(b, base, 0)
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(
        i_maint_valid=1,
        i_maint_line=1,
        i_maint_address=base,
        i_address=base + 8,
        i_write_mask=255,
        i_write_data=0x3344,
    )
    assert not b.get("o_store_ready")
    await b.tick()
    await b.set(i_write_mask=0)
    assert b.get("o_write_done") and b.get("o_pending_store")
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    assert put[3] == base and put[4] == 0x1122 | (0x3344 << 64)
    assert put[5] and not b.get("o_maint_done")
    if absorbed:
        # A clean leaves a Shared tag. Invalidate it while the unaccepted W
        # still owns the dirty image and require the probe to take that put.
        frozen = b.get("o_w")
        reply = await probe_reply(b, base, 1)
        assert (reply[0], reply[5], reply[7], reply[8]) == (1, 0, 1, put[4])
        assert (reply[9], reply[10]) == (1, put[1])
        assert b.get("o_w") == frozen
    else:
        await b.set(i_w_ready=1)
        await b.tick()
        await b.set(i_w_ready=0)
    await b.tick(12)
    assert not b.get("o_maint_done")
    await b.set(i_wa_valid=1, i_wa=put_ack(b, put, absorbed))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    await b.wait("o_maint_done")
    assert b.acknowledged == 2 and b.installed == 2
    assert not b.get("o_pending_store") and not b.get("o_fatal")
    await b.set(i_maint_valid=0)
    snapshot = await probe_reply(b, base, 3)
    assert (snapshot[5], snapshot[7], snapshot[9]) == (0 if absorbed else 2, 0, 0)


async def local_atomic(
    b: Private,
    address: int,
    old: int,
    data: int,
    *,
    sc: bool = False,
    size: int = 3,
    reservation: int = 1,
    probe_stage: int | None = 11,
    probe_opcode: int = 1,
    reservation_offset: int = 0,
    reservation_size: int | None = None,
    lose_reservation_stage: int | None = None,
    pending_grant: int | None = None,
    held_load_data: int | None = None,
) -> int:
    """Test a local update or failed SC with a probe or an older load reply."""
    success = bool(
        reservation
        and reservation_offset == 0
        and reservation_size in (None, size)
        and lose_reservation_stage is None
    )
    await b.set(
        i_atomic_protected=1,
        i_address=address,
        i_read_kind=2,
        i_read_size=size,
        i_read_tag=3,
        i_read_id=4,
        i_sc_address=address,
        i_sc_size=size,
        i_sc_tag=3,
        i_reservation_valid=reservation,
        i_reservation_addr=address + reservation_offset,
        i_reservation_size=size if reservation_size is None else reservation_size,
    )
    start = b.cycles
    if sc:
        await b.set(i_sc_valid=1)
        await b.wait("o_sc_ready")
        await b.tick()
        await b.set(i_sc_valid=0)
    else:
        await b.set(i_read_valid=1)
        await b.tick()
        await b.set(i_read_valid=0)
    if held_load_data is not None:
        # Hold the older reply through the AMO's local read. Its result has
        # to wait in the read slot until the shared output becomes free.
        for _ in range(60):
            assert b.get("o_read_valid") and not b.get("o_read_error")
            assert b.get("o_read_id") == 5
            assert b.get("o_read_data") == held_load_data
            if b.get("phase_q") == 11:  # LocalWaitWrite
                break
            await b.tick()
        else:
            raise AssertionError("local AMO stalled behind a held reply")
        await b.set(i_read_ready=1)
        await b.tick()
        await b.set(i_read_ready=0)
    offered = False
    for _ in range(60):
        assert not b.get("o_d_valid"), "resident M atomic allocated a home identity"
        if b.get("phase_q") == lose_reservation_stage:
            await b.set(i_reservation_valid=0)
        if b.get("phase_q") == probe_stage and not offered:
            await b.set(
                i_p_valid=1,
                i_p=pack(
                    (2, probe_opcode),
                    (6, 9),
                    (1, 0),
                    (b.p, address & ~31),
                    (2, 0),
                    (2, 1),
                    (9, 0),
                    (5, 0),
                    (3, size),
                ),
                i_cut_admit_ready=1,
                i_cut_admit_clean=1,
            )
            offered = True
        if b.get("o_sc_result_valid" if sc else "o_read_valid"):
            break
        await b.tick()
    else:
        raise AssertionError("local atomic did not produce a result")
    if sc:
        assert b.get("o_sc_success") == success and not b.get("o_sc_error")
    else:
        assert not b.get("o_read_error")
        assert b.get("o_read_data") == old and b.get("o_read_id") == 4
    if pending_grant is not None:
        await b.set(i_g_valid=1, i_g=pending_grant)
        await b.wait("o_g_ready")
        await b.tick()
        await b.set(i_g_valid=0)
        assert not b.get("grant_ready")
    for _ in range(7):
        assert b.get("o_atomic_live") and not b.get("o_p_ready")
        assert not b.get("o_cut_hold") and not b.get("o_d_valid")
        await b.tick()
    await b.set(i_sc_result_ready=int(sc), i_read_ready=int(not sc))
    await b.tick()
    await b.set(i_sc_result_ready=0, i_read_ready=0)
    if sc and not success:
        assert not b.get("o_sc_write_pending")
    else:
        if sc:
            await b.set(i_sc_commit=1)
            await b.tick()
            await b.set(i_sc_commit=0)
        mask = 255 if size == 3 else 15 << (address & 7)
        await b.set(
            i_write_atomic=1,
            i_write_sc=int(sc),
            i_write_tag=3,
            i_write_mask=mask,
            i_write_data=data,
        )
        await b.tick()
        await b.set(i_write_mask=0)
        for _ in range(30):
            if b.get("phase_q") == probe_stage and not offered:
                await b.set(
                    i_p_valid=1,
                    i_p=pack(
                        (2, probe_opcode),
                        (6, 9),
                        (1, 0),
                        (b.p, address & ~31),
                        (2, 0),
                        (2, 1),
                        (9, 0),
                        (5, 0),
                        (3, size),
                    ),
                    i_cut_admit_ready=1,
                    i_cut_admit_clean=1,
                )
                offered = True
            if b.get("o_write_done"):
                break
            assert b.get("o_atomic_live") and not b.get("o_p_ready")
            assert not b.get("o_cut_hold") and not b.get("o_d_valid")
            await b.tick()
        else:
            raise AssertionError("protected write stalled behind offered probe")
        assert b.get("o_sc_write_done") == int(sc)
        assert b.get("o_atomic_live")
    if probe_stage == 13 and not offered:
        await b.set(
            i_p_valid=1,
            i_p=pack(
                (2, probe_opcode),
                (6, 9),
                (1, 0),
                (b.p, address & ~31),
                (2, 0),
                (2, 1),
                (9, 0),
                (5, 0),
                (3, size),
            ),
            i_cut_admit_ready=1,
            i_cut_admit_clean=1,
        )
        offered = True
    await b.wait("o_atomic_live", 0)
    elapsed = b.cycles - start
    assert not b.get("o_c_valid") and not b.get("o_d_valid")
    assert not b.get("o_fatal")
    if offered:
        await b.wait("o_p_ready")
        await b.tick()
        await b.set(i_p_valid=0)
        await b.wait("o_r_valid")
        reply = unpack(
            b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
        )
        if probe_opcode == 2:
            assert reply[0] == 2 and not reply[7]
        else:
            assert reply[7] and reply[5] == (2 if probe_opcode == 0 else 0)
        await b.set(i_r_ready=1)
        await b.tick()
        await b.set(i_r_ready=0, i_write_atomic=0, i_write_sc=0)
        return reply[8]
    if probe_stage is None:
        await b.set(i_write_atomic=0, i_write_sc=0)
        return 0
    raise AssertionError(
        f"probe stage {probe_stage} was not reached in {elapsed} cycles"
    )


@cocotb.test()
async def local_modified_atomics_hold_service_through_installation(dut: Any) -> None:
    """Defer probes at lookup, result, merge, update and release boundaries."""
    pattern = int.from_bytes(bytes(range(32)), "little")
    for sc in (False, True):
        for stage in (
            (1, 2, 9, 11, 12, 5, 6, 13) if sc else (1, 2, 9, 10, 11, 12, 5, 6, 13)
        ):
            for size, offset in ((3, 16), (2, 4)):
                b = Private(dut)
                await b.reset()
                address = 0x80000000
                await store(b, address, pattern & ((1 << 64) - 1))
                await getm(b, address, pattern)
                old = (pattern >> (8 * (offset & ~7))) & ((1 << 64) - 1)
                data = 0xFEDCBA9876543210
                actual = await local_atomic(
                    b, address + offset, old, data, sc=sc, size=size, probe_stage=stage
                )
                mask = ((1 << (64 if size == 3 else 32)) - 1) << (8 * offset)
                shifted = data << (8 * (offset & ~7))
                assert actual == (pattern & ~mask) | (shifted & mask)


@cocotb.test()
async def local_atomic_queues_behind_held_load(dut: Any) -> None:
    """Keep both returns when an older load owns the AMO reply port."""
    b = Private(dut)
    await b.reset()
    address = 0x80000000
    old = 0x4321ABCD
    other = 0xCAFEBABE
    new = 0xBADDCAFE
    await store(b, address, old)
    await getm(b, address, old | (other << 64))
    await b.set(i_read_valid=1, i_read_id=5, i_address=address + 8)
    await b.tick()
    await b.set(i_read_valid=0)
    await b.wait("o_read_valid")
    await local_atomic(b, address, old, new, probe_stage=None, held_load_data=other)
    assert not b.get("o_read_valid")
    reply = await probe_reply(b, address, 3)
    assert (reply[7], reply[8]) == (1, new | (other << 64))
    assert not b.get("o_read_valid")


@cocotb.test()
async def local_atomic_clears_snapshot_credit(dut: Any) -> None:
    """Return the new AMO or SC bytes once from an already credited line."""
    address = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    low = (1 << 64) - 1
    for sc in (False, True):
        b = Private(dut)
        await b.reset()
        await store(b, address, pattern & low)
        await getm(b, address, pattern)
        first = await probe_reply(b, address, 3)
        assert (first[5], first[7], first[8]) == (3, 1, pattern)
        before = await probe_reply(b, address, 3)
        assert (before[5], before[7]) == (3, 0)
        data = 0xA3456789ABCDEF12
        await local_atomic(b, address, pattern & low, data, sc=sc, probe_stage=None)
        dirty = await probe_reply(b, address, 3)
        assert (dirty[5], dirty[7], dirty[8]) == (3, 1, (pattern & ~low) | data)
        after = await probe_reply(b, address, 3)
        assert (after[5], after[7]) == (3, 0)


@cocotb.test()
async def local_sc_reservation_failure_has_no_write(dut: Any) -> None:
    """Check failed selected SC returns once without modifying bytes."""
    b = Private(dut)
    await b.reset()
    address = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    await store(b, address, pattern & ((1 << 64) - 1))
    await getm(b, address, pattern)
    actual = await local_atomic(b, address, 0, 0, sc=True, reservation=0, probe_stage=9)
    assert actual == pattern


@cocotb.test()
async def local_sc_rechecks_exact_reservation_before_success(dut: Any) -> None:
    """Reject address, size and preauthorization reservation losses without a write."""
    cases = [
        {"reservation_offset": 8},
        {"reservation_size": 2},
        *({"lose_reservation_stage": stage} for stage in (1, 2, 9)),
    ]
    for case in cases:
        b = Private(dut)
        await b.reset()
        address = 0x80000000
        pattern = int.from_bytes(bytes(range(32)), "little")
        await store(b, address, pattern & ((1 << 64) - 1))
        await getm(b, address, pattern)
        actual = await local_atomic(b, address, 0, 0, sc=True, probe_stage=14, **case)
        assert actual == pattern


@cocotb.test()
async def local_owner_defers_read_and_check_sc_probes(dut: Any) -> None:
    """Read and reservation probes wait for installation at every local phase."""
    address = 0x80000000
    for sc in (False, True):
        stages = (1, 2, 9, 11, 12, 5, 6, 13) if sc else (1, 2, 9, 10, 11, 12, 5, 6, 13)
        for opcode in (0, 2):
            for stage in stages:
                b = Private(dut)
                await b.reset()
                await store(b, address, 11)
                await getm(b, address, 11)
                actual = await local_atomic(
                    b, address, 11, 99, sc=sc, probe_stage=stage, probe_opcode=opcode
                )
                if opcode == 0:
                    assert actual == 99
                else:
                    assert await collect_modified(b, address) == 99


@cocotb.test()
async def local_write_survives_dirty_eviction(dut: Any) -> None:
    """Preserve the installed atomic bytes in accepted and absorbed PutM records."""
    address = 0x80000000
    for sc in (False, True):
        for absorbed in (False, True):
            b = Private(dut)
            await b.reset()
            await store(b, address, 11)
            await getm(b, address, 11)
            await local_atomic(b, address, 11, 99, sc=sc, probe_stage=None)
            images = {address: 99}
            evicted = False
            for index in range(1, 17):
                other = address + index * 128
                images[other] = index
                await store(b, other, index)
                await getm(b, other, 0)
                await b.set(i_read_valid=1, i_read_kind=0, i_read_id=0, i_address=other)
                await b.tick()
                await b.set(i_read_valid=0)
                await b.wait("o_read_valid")
                assert b.get("o_read_data") == index
                await b.set(i_read_ready=1)
                await b.tick()
                await b.set(i_read_ready=0)
                if not b.get("o_w_valid"):
                    continue
                frozen = b.get("o_w")
                put = unpack(frozen, (1, 1, 1, b.p, 256, 1, CTAG_BITS))
                victim = put[3]
                assert put[4] == images[victim]
                absorb_this = absorbed and victim == address
                if absorb_this:
                    assert await collect_modified(b, victim) == 99
                else:
                    await b.set(i_w_ready=1)
                    await b.tick()
                    await b.set(i_w_ready=0)
                await b.tick(8)
                assert b.get("o_w") == frozen
                await b.set(
                    i_wa_valid=1,
                    i_wa=pack(
                        (1, put[0]),
                        (1, put[1]),
                        (1, put[2]),
                        (b.p, victim),
                        (1, absorb_this),
                        (6, 1 if absorb_this else 0),
                        (1, 0),
                    ),
                )
                await b.wait("o_wa_ready")
                await b.tick()
                await b.set(i_wa_valid=0)
                if victim == address:
                    evicted = True
                    break
            assert evicted and not b.get("o_fatal")


def put_ack(b: Private, put: tuple, absorbed: bool) -> int:
    """Pack the home's acknowledgement for a put record."""
    return pack(
        (1, put[0]),
        (1, put[1]),
        (1, put[2]),
        (b.p, put[3]),
        (1, absorbed),
        (6, 1 if absorbed else 0),
        (1, 0),
    )


@cocotb.test()
async def absorbed_ack_during_idle_selection_keeps_puts_moving(dut: Any) -> None:
    """Present a later put after a slot is cancelled on the edge the selector picks it."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    # Six sectors compete for the four ways of one set: two dirty victims.
    lines = [base + index * 128 for index in range(6)]
    for index, address in enumerate(lines):
        await store(b, address, 0x1000 + index)
        await getm(b, address, 0)
    assert b.get("wb_valid") == 3
    await b.wait("o_w_valid")
    first = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    assert first[1] == 0 and b.get("wb_select_q") == 0
    # A probe absorbs the unselected slot 1.
    second = (0, 1, 0, (b.get("wb_addr") >> b.p) & ((1 << b.p) - 1))
    await collect_modified(b, second[3])
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[9] and reply[10] == 1 and reply[11] == 0
    # W0 is accepted on one edge. On the next, the idle selector picks slot 1
    # from its pre-edge valid while slot 1's absorbed acknowledgement cancels it.
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(i_w_ready=0, i_wa_valid=1, i_wa=put_ack(b, second, True))
    assert not b.get("wb_selected_q") and b.get("o_wa_ready")
    await b.tick()
    assert b.get("wb_selected_q") and b.get("wb_select_q") == 1
    assert b.get("wb_valid") == 0
    await b.set(i_wa_valid=1, i_wa=put_ack(b, first, False))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    # Write back one dirty line: its put takes the lowest free slot, 0, and
    # the maintenance waits until no put slot is live.
    dirty = next(address for address in lines if address not in (first[3], second[3]))
    await b.set(i_maint_valid=1, i_maint_line=1, i_maint_address=dirty)
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    assert put[1] == 0 and put[3] == dirty and put[5]
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(i_w_ready=0, i_wa_valid=1, i_wa=put_ack(b, put, False))
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    await b.wait("o_maint_done")
    await b.set(i_maint_valid=0)
    assert not b.get("wb_live") and not b.get("o_fatal")


@cocotb.test()
async def waiting_load_blocks_when_same_sector_store_allocates(dut: Any) -> None:
    """Block a read already waiting in a slot when a same-sector store allocates."""
    b = Private(dut)
    await b.reset()
    sector_a = 0x80000020
    sector_b = 0x80000040
    sector_c = 0x80000080
    old_data = 0x1111222233334444
    new_data = 0xAAAABBBBCCCCDDDD

    # Install sector_a Modified so an unblocked read would hit stale data.
    await store(b, sector_a, old_data)
    await getm(b, sector_a, 0)

    # Hold sector_b at the store-buffer head with endpoint 0 waiting on GrantM.
    await store(b, sector_b, 0x5555)
    await b.wait("o_d_valid")
    demand_b = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    assert demand_b[0] == 1 and demand_b[2] == sector_b
    await b.set(i_d_ready=1)
    await b.tick()
    await b.set(i_d_ready=0)

    # Hold an unrelated probe reply so both the hit path and controller pause.
    probe = pack(
        (2, 0),
        (6, 9),
        (1, 0),
        (b.p, sector_c),
        (2, 2),
        (2, 0),
        (9, 0),
        (5, 0),
        (3, 0),
    )
    await b.set(i_p_valid=1, i_p=probe)
    await b.wait("o_p_ready")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")

    # Allocate load slot 0 to sector_a while no store record holds sector_a,
    # then let its write stage clear so it waits in the read slot.
    await b.set(
        i_read_valid=1,
        i_read_id=0,
        i_read_kind=0,
        i_read_size=3,
        i_address=sector_a,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.tick()
    assert b.get("rd_valid_q") == 1 and b.get("rd_ready_q") == 0
    assert b.get("rd_write_mask") == 0 and (b.get("rd_store_blocked") & 1) == 0

    # Push a store to sector_a; its new record must block the waiting read.
    await store(b, sector_a, new_data)
    assert (b.get("rd_store_blocked") & 1) == 1

    # Release the probe reply while sector_b still holds the head: read 0 must
    # stay blocked and never return stale data.
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    for _ in range(20):
        assert not b.get("o_read_valid") and b.get("rd_ready_q") == 0
        await b.tick()

    # Complete sector_b so sector_a installs locally, then verify new_data.
    await b.set(
        i_g_valid=1,
        i_g=pack(
            (3, 2),
            (9, demand_b[1]),
            (6, 0),
            (b.p, sector_b),
            (256, 0),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_c_valid")
    await b.set(i_c_ready=1)
    await b.tick()
    await b.set(
        i_c_ready=0,
        i_u_valid=1,
        i_u=pack((9, demand_b[1]), (6, 0), (b.p, sector_b)),
    )
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)
    await b.wait("o_pending_store", 0)
    await b.wait("o_read_valid")
    assert not b.get("o_read_error") and b.get("o_read_data") == new_data
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    assert not b.get("o_fatal")


@cocotb.test()
async def write_stage_load_blocks_on_valid_store_record(dut: Any) -> None:
    """Block a read in its write stage when a valid store record holds its sector."""
    b = Private(dut)
    await b.reset()
    sector_a = 0x80000020
    sector_b = 0x80000040
    old_data = 0x1111222233334444
    new_data = 0xDEADBEEFCAFEBABE

    # Install sector_a Modified so an unblocked read would hit stale data.
    await store(b, sector_a, old_data)
    await getm(b, sector_a, 0)

    # Hold sector_b at the head and queue sector_a behind it in a valid record.
    await store(b, sector_b, 0x5555)
    await b.wait("o_d_valid")
    demand_b = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    assert demand_b[0] == 1 and demand_b[2] == sector_b
    await b.set(i_d_ready=1)
    await b.tick()
    await b.set(i_d_ready=0)
    await store(b, sector_a, new_data)
    await b.wait("phase_q", 0)
    assert b.get("store_count") == 2

    # Issue load slot 0 to sector_a while the controller is Idle; on the next
    # cycle it is in its write stage and must remain blocked by sector_a's record.
    await b.set(
        i_read_valid=1,
        i_read_id=0,
        i_read_kind=0,
        i_read_size=3,
        i_address=sector_a,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    assert b.get("rd_write_mask") == 1
    assert (b.get("rd_store_blocked") & 1) == 1
    assert not b.get("rd_candidate")
    for _ in range(20):
        assert not b.get("o_read_valid") and b.get("rd_ready_q") == 0
        await b.tick()

    # Complete sector_b so sector_a installs locally, then verify new_data.
    await b.set(
        i_g_valid=1,
        i_g=pack(
            (3, 2),
            (9, demand_b[1]),
            (6, 0),
            (b.p, sector_b),
            (256, 0),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_c_valid")
    await b.set(i_c_ready=1)
    await b.tick()
    await b.set(
        i_c_ready=0,
        i_u_valid=1,
        i_u=pack((9, demand_b[1]), (6, 0), (b.p, sector_b)),
    )
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)
    await b.wait("o_pending_store", 0)
    await b.wait("o_read_valid")
    assert not b.get("o_read_error") and b.get("o_read_data") == new_data
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    assert not b.get("o_fatal")


@cocotb.test()
async def l1d_merge_credit_drain(dut: Any) -> None:
    """Reuse all eight IDs as their merged row answers leave the cache."""
    base = 0x80004000
    bursts = 16
    for gap in (True, False):
        b = Private(dut)
        await b.reset()
        await store(b, base, 0x1234)
        await getm(b, base, 0)
        await b.wait("o_pending_store", 0)
        # Hold an unrelated probe reply so the hit port cannot take any of
        # the eight loads before the controller sees the entire row.
        probe = pack(
            (2, 0),
            (6, 1),
            (1, 0),
            (b.p, base + 128),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 0),
        )
        await b.set(i_address=base, i_read_size=3, i_read_ready=1, i_p=probe)
        reused = 0
        for burst in range(bursts):
            if gap or burst == 0:
                await b.set(i_p_valid=1)
                await b.wait("o_p_ready")
                await b.tick()
                for slot in range(8):
                    await b.set(i_p_valid=0, i_read_valid=1, i_read_id=slot)
                    await b.tick()
                await b.set(i_read_valid=0)
            await b.wait("o_r_valid")
            await b.set(i_r_ready=1)
            await b.tick()
            await b.set(i_r_ready=0)
            await b.wait("merge_hit")
            peers = b.get("merge_hit_slots")
            assert peers.bit_count() == 7
            await b.tick()
            await b.wait("o_read_valid")

            # Capture the next probe alongside the first response. The CPU
            # presents each returned ID again on the very next edge.
            recycle = not gap and burst + 1 < bursts
            await b.set(i_p_valid=int(recycle))
            assert not recycle or b.get("o_p_ready")
            received = 0
            for _ in range(8):
                assert b.get("o_read_valid") and not b.get("o_read_error")
                slot = b.get("o_read_id")
                assert b.get("o_read_data") == 0x1234
                received |= 1 << slot
                await b.tick()
                await b.set(i_p_valid=0, i_read_valid=int(recycle), i_read_id=slot)
                if recycle and peers >> slot & 1 and b.perf_owed[0]:
                    reused += 1
            assert received == 0xFF
            if recycle:
                await b.tick()
                await b.set(i_read_valid=0)
            else:
                await b.tick(16)
                b.check_merge_drain(8 * (burst + 1), 1)  # One initial GetM.
        assert not b.get("o_fatal") and not b.get("rd_valid_q")
        assert gap or reused
        dut._log.info(
            f"row bursts gap={gap} hits={b.perf_hits} misses={b.perf_misses} "
            f"pre-debit peak={b.perf_peak} peer reuses while owed={reused}"
        )


@cocotb.test()
async def fast_hits_leave_controller_available(dut: Any) -> None:
    """Answer hits beside a held store miss without redundant lookups."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    await store(b, base, pattern & ((1 << 64) - 1))
    await getm(b, base, pattern)
    await b.wait("o_pending_store", 0)
    await b.wait("phase_q", 0)
    await b.tick(4)
    missing = base + 128
    await store(b, missing, 0xAABBCCDDEEFF)
    await b.wait("o_d_valid")
    await b.wait("phase_q", 0)
    demand = b.get("o_d")
    assert b.get("pending_miss_q")
    expected = {
        slot: (pattern >> (64 * (slot % 4))) & ((1 << 64) - 1) for slot in range(8)
    }
    received = {}
    controller_lookups = 0
    for cycle in range(40):
        ready = cycle >= 10 and cycle % 3 != 1
        await b.set(
            i_read_valid=int(cycle < 8),
            i_read_id=cycle % 8,
            i_address=base + 8 * (cycle % 4),
            i_read_ready=int(ready),
        )
        controller_lookups += int(b.get("phase_q") == 1 and b.get("operation_q") == 0)
        if b.get("o_read_valid") and ready:
            slot = b.get("o_read_id")
            assert slot not in received, f"duplicate read reply for slot {slot}"
            assert not b.get("o_read_error")
            received[slot] = b.get("o_read_data")
        assert b.get("o_d_valid") and b.get("o_d") == demand
        assert b.get("o_pending_store") and not b.get("o_fatal")
        await b.tick()
    assert received == expected
    assert controller_lookups == 0, (
        f"fast hits caused {controller_lookups} redundant controller lookup cycles"
    )
    await getm(b, missing, 0)
    await b.wait("o_pending_store", 0)
    assert await collect_modified(b, missing) == 0xAABBCCDDEEFF


@cocotb.test()
async def fast_hits_beside_full_resident_stores(dut: Any) -> None:
    """Keep hit replies and resident writes moving under full-buffer pressure."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    addresses = [base + 32 * (index + 1) for index in range(4)]
    for address in [base, *addresses]:
        await store(b, address, pattern & ((1 << 64) - 1))
        await getm(b, address, pattern)
        await b.wait("o_pending_store", 0)
    await b.wait("phase_q", 0)
    # Scattered stores use every record 1,024 cycles after the last miss.
    await b.tick(1024)

    records = int(dut.STORE_RECORDS.value)
    written = {address: pattern for address in addresses}
    received = {}
    writes = 0
    reads = 0
    credit = bool(b.get("o_store_ready"))
    saw_full = False
    redundant = 0
    full_offers = 0
    for cycle in range(240):
        full = b.get("store_count") == records and not b.get("pending_miss_q")
        saw_full |= full
        if b.get("first_lookup") and b.get("shadow_now"):
            redundant += 1
        full_offers += int(full and (b.get("path_req_q") or b.get("s2_valid_q")))
        write = writes < 24 and credit and (not saw_full or cycle % 2 == 0)
        read = saw_full and not write and reads < 8
        address = addresses[writes % 4] if write else base + 8 * (reads % 4)
        value = 0xABCDEF0000000000 + writes
        ready = cycle >= 18 and cycle % 3 != 1
        await b.set(
            i_address=address,
            i_write_mask=255 if write else 0,
            i_write_data=value,
            i_read_valid=int(read),
            i_read_id=reads % 8,
            i_read_ready=int(ready),
        )
        if write:
            written[address] = (written[address] & ~((1 << 64) - 1)) | value
            writes += 1
        if read:
            reads += 1
        if ready and b.get("o_read_valid"):
            slot = b.get("o_read_id")
            assert slot not in received, f"duplicate read reply for slot {slot}"
            assert not b.get("o_read_error")
            received[slot] = b.get("o_read_data")
        assert not b.get("o_d_valid"), "resident accesses unexpectedly requested home"
        assert not b.get("o_fatal")
        credit = bool(b.get("o_store_ready"))
        await b.tick()
        if writes == 24 and len(received) == 8 and not b.get("o_pending_store"):
            break
    assert saw_full and writes == 24 and reads == 8
    assert full_offers, "full-buffer load opportunity was not exercised"
    assert received == {
        slot: (pattern >> (64 * (slot % 4))) & ((1 << 64) - 1) for slot in range(8)
    }
    await b.set(i_write_mask=0, i_read_valid=0, i_read_ready=1)
    await b.wait("o_pending_store", 0)
    for address in addresses:
        assert await collect_modified(b, address) == written[address]
    assert redundant == 0, f"full resident buffer caused {redundant} shadow lookups"


@cocotb.test()
async def miss_burst_restores_early_shadow_lookup_beside_store_miss(dut: Any) -> None:
    """Decay confidence on store-miss-coincident misses, hold floor, reload on hit."""
    b = Private(dut)
    await b.reset()
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    await store(b, base, pattern & ((1 << 64) - 1))
    await getm(b, base, pattern)
    await b.wait("o_pending_store", 0)
    await b.wait("phase_q", 0)
    await b.tick(4)
    assert b.get("path_hit_conf_q") == 63

    async def complete_gets(cold: int, slots: int, tag_base: int) -> None:
        received = {}

        async def step() -> None:
            if b.get("o_read_valid"):
                assert not b.get("o_read_error")
                received[b.get("o_read_id")] = b.get("o_read_data")
            await b.tick()

        async def wait_sig(name: str) -> None:
            for _ in range(60):
                if b.get(name):
                    return
                await step()
            raise AssertionError(f"timed out waiting for {name} on {cold:#x}")

        await wait_sig("o_d_valid")
        demand_s = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
        assert demand_s[0] == 0 and demand_s[2] == cold
        await b.set(i_d_ready=1)
        await step()
        await b.set(
            i_d_ready=0,
            i_g_valid=1,
            i_g=pack(
                (3, 1),
                (9, demand_s[1]),
                (6, 0),
                (b.p, cold),
                (256, tag_base),
                (1, 0),
                (CTAG_BITS, 0),
            ),
        )
        await wait_sig("o_g_ready")
        await step()
        await b.set(i_g_valid=0)
        await wait_sig("o_c_valid")
        await b.set(i_c_ready=1)
        await step()
        await b.set(
            i_c_ready=0,
            i_u_valid=1,
            i_u=pack((9, demand_s[1]), (6, 0), (b.p, cold)),
        )
        await wait_sig("o_u_ready")
        await step()
        await b.set(i_u_valid=0)
        for _ in range(120):
            if b.get("o_read_valid"):
                assert not b.get("o_read_error")
                received[b.get("o_read_id")] = b.get("o_read_data")
            if len(received) == slots and b.get("phase_q") == 0:
                return
            await b.tick()
        raise AssertionError(
            f"cold batch {cold:#x} retired {len(received)}/{slots} reads"
        )

    # A cold hit-path miss without a pending store miss leaves confidence at 63.
    await b.set(i_read_valid=1, i_read_id=0, i_address=base + 96, i_read_ready=1)
    await b.tick()
    await b.set(i_read_valid=0)
    await complete_gets(base + 96, 1, 0x1111222233334444)
    assert b.get("path_hit_conf_q") == 63

    # Ten batches of 3 plus one batch of 2 cold reads during held store misses
    # decrement confidence 63 -> 32 (defer still on) -> 31 (defer drops).
    # Keep base in set 0, missing_store in set 1, and cold reads in set 2.
    missing_store = base + 32
    expected = 63
    for batch, count in [(i, 3) for i in range(10)] + [(10, 2)]:
        cold = base + 64 + 128 * batch
        store_val = 0xCAFE000000000000 + batch
        await store(b, missing_store, store_val)
        await b.wait("o_d_valid")
        await b.wait("phase_q", 0)
        assert b.get("pending_miss_q") and b.get("path_store_defer")
        # Issue back-to-back while phase_q == Idle so no controller claim refuses an offer.
        for cycle in range(count + 4):
            if cycle < count:
                await b.set(
                    i_read_valid=1,
                    i_read_id=cycle,
                    i_address=cold + 8 * cycle,
                    i_read_ready=1,
                )
            else:
                await b.set(i_read_valid=0)
            if b.get("s3_valid_q"):
                assert not b.get("path_hit")
                await b.tick()
                expected -= 1
                assert b.get("path_hit_conf_q") == expected
                assert bool(b.get("path_store_defer")) == (expected >= 32)
            else:
                await b.tick()
        await b.set(i_read_valid=0)
        await getm(b, missing_store, 0)
        await b.wait("o_pending_store", 0)
        await complete_gets(cold, count, 0x2222333344445555 + batch)
        assert await collect_modified(b, missing_store) == store_val
        assert b.get("path_hit_conf_q") == expected

    assert b.get("path_hit_conf_q") == 31

    # Floor check: another store-miss-coincident hit-path miss holds at 31 (no wrap).
    floor_cold = base + 64 + 128 * 11
    await store(b, missing_store, 0xCAFE00000000000B)
    await b.wait("o_d_valid")
    await b.wait("phase_q", 0)
    assert b.get("pending_miss_q") and not b.get("path_store_defer")
    await b.set(i_read_valid=1, i_read_id=0, i_address=floor_cold, i_read_ready=1)
    await b.tick()
    await b.set(i_read_valid=0)
    for _ in range(12):
        if b.get("s3_valid_q"):
            assert not b.get("path_hit")
            await b.tick()
            break
        await b.tick()
    else:
        raise AssertionError("floor check read did not reach hit-path stage 3")
    assert b.get("path_hit_conf_q") == 31 and not b.get("path_store_defer")
    await getm(b, missing_store, 0)
    await b.wait("o_pending_store", 0)
    await complete_gets(floor_cold, 1, 0x3333444455556666)
    assert await collect_modified(b, missing_store) == 0xCAFE00000000000B
    assert b.get("path_hit_conf_q") == 31

    # Hold a store miss at floor 31; low confidence leaves early shadow lookups active.
    await store(b, missing_store, 0xCAFEBABE12345678)
    await b.wait("o_d_valid")
    await b.wait("phase_q", 0)
    demand = b.get("o_d")
    assert b.get("pending_miss_q") and not b.get("path_store_defer")

    # A resident read while at floor 31 overlaps an early shadow lookup, answers
    # on the hit path, and reloads confidence straight back to 63.
    saw_shadow = False
    got_read = False
    await b.set(i_read_valid=1, i_read_id=2, i_address=base, i_read_ready=1)
    for cycle in range(12):
        if cycle == 1:
            await b.set(i_read_valid=0)
        saw_shadow |= bool(b.get("first_lookup") and b.get("shadow_now"))
        if b.get("o_read_valid"):
            assert b.get("o_read_id") == 2
            assert b.get("o_read_data") == (pattern & ((1 << 64) - 1))
            got_read = True
        assert b.get("o_d_valid") and b.get("o_d") == demand
        await b.tick()
    assert saw_shadow and got_read
    assert b.get("path_hit_conf_q") == 63 and b.get("path_store_defer")

    # Once confidence is restored, a hitting burst runs without controller lookups.
    controller_lookups = 0
    received = {}
    for cycle in range(20):
        await b.set(
            i_read_valid=int(cycle < 4),
            i_read_id=cycle % 8,
            i_address=base + 8 * (cycle % 4),
            i_read_ready=1,
        )
        controller_lookups += int(b.get("phase_q") == 1 and b.get("operation_q") == 0)
        if b.get("o_read_valid"):
            received[b.get("o_read_id")] = b.get("o_read_data")
        assert b.get("o_d_valid") and b.get("o_d") == demand
        await b.tick()
    assert len(received) == 4
    assert b.get("path_hit_conf_q") == 63
    assert controller_lookups == 0, (
        f"restored confidence still ran {controller_lookups} controller lookups"
    )

    await getm(b, missing_store, 0)
    await b.wait("o_pending_store", 0)
    assert await collect_modified(b, missing_store) == 0xCAFEBABE12345678


async def _lookup_pressure(dut: Any, depth: int, phase: int | None) -> int:
    """Count clocks from accepting ID 7 until its first controller lookup."""
    b = Private(dut)
    await b.reset()
    hot = 0x8000_0000
    cold = hot + 128
    for i in range(4):
        await store(b, hot + i * 32, 100 + i)
        await getm(b, hot + i * 32, 0)
        await b.wait("o_pending_store", 0)
    await b.wait("phase_q", 0)
    await b.tick(4)
    credit = bool(b.get("o_store_ready"))
    writes = hits = pops = masked = continuations = peak = 0
    live: set[int] = set()
    waited = -1
    for cycle in range(2100):
        pressure = cycle < 2052 and waited < 0
        write = pressure and credit and b.get("store_count") < depth and cycle != 3
        # Cycling through three sectors keeps the six-clock tag path.
        # Present an earlier slot one or two clocks before the sample
        # that controls the next continuation.
        hit = pressure and not write and cycle > 3 and cycle % 6 == phase
        rid = 7 if cycle == 3 else hits % 7
        addr = hot + 32 * (1 + writes % 3) if write else cold if cycle == 3 else hot
        await b.set(
            i_address=addr,
            i_write_mask=255 if write else 0,
            i_write_data=writes + 1,
            i_read_valid=int(hit or cycle == 3),
            i_read_id=rid,
            i_read_ready=1,
        )
        if hit:
            assert rid not in live
            live.add(rid)
            hits += 1
        writes += int(write)
        if b.get("o_read_valid"):
            live.remove(b.get("o_read_id"))
            assert b.get("o_read_data") == 100 and not b.get("o_read_error")
        if cycle > 3 and waited < 0:
            assert b.get("rd_valid_q") & 128 and b.get("rd_rr_q") == 0
            pops += b.get("store_pop")
            if b.get("store_pop") and b.get("store_continue"):
                assert not b.get("read_waiting_q")
                continuations += 1
            if (
                b.get("rd_pick") < 7
                and b.get("read_path_active")
                and not b.get("path_store_defer")
            ):
                assert not b.get("read_service_waiting")
                masked += 1
            peak = max(peak, b.get("waiting_store_selections_q"))
            if b.get("phase_q") == 1 and b.get("operation_q") == 0:
                assert b.get("selected_read_q") == 7
                waited = cycle - 4
        if b.get("o_d_valid"):
            break
        credit = bool(b.get("o_store_ready"))
        await b.tick()
    assert waited >= 0 and not live
    demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    assert demand[0] == 0 and demand[2] == cold
    await b.set(i_read_valid=0, i_write_mask=0, i_d_ready=1)
    await b.tick()
    await b.set(
        i_d_ready=0,
        i_g_valid=1,
        i_g=pack(
            (3, 1),
            (9, demand[1]),
            (6, 0),
            (b.p, cold),
            (256, 0xC01D),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_read_valid")
    assert (
        b.get("o_read_id") == 7
        and b.get("o_read_data") == 0xC01D
        and not b.get("o_read_error")
    )
    await b.set(i_c_ready=1)
    await b.wait("o_c_valid")
    await b.tick()
    await b.set(i_u_valid=1, i_u=pack((9, demand[1]), (6, 0), (b.p, cold)))
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)
    await b.wait("o_pending_store", 0)
    assert b.installed == b.acknowledged == writes + 4
    dut._log.info(
        "depth=%d phase=%s wait=%d pops=%d hits=%d masked=%d continuations=%d peak=%d",
        depth,
        phase,
        waited,
        pops,
        hits,
        masked,
        continuations,
        peak,
    )
    return waited


@cocotb.test()
@cocotb.parametrize(phase=[4, 5])
async def test_lookup_behind_hit_traffic(dut: Any, phase: int) -> None:
    """Align either hit stage with the store arbiter's demand sample."""
    waited = await _lookup_pressure(dut, 3, phase)
    assert waited < 128, f"Read 7 waited {waited} clocks for lookup"


@cocotb.test()
async def test_lookup_pressure_controls(dut: Any) -> None:
    """Remove the fresh hits or keep all four stores resident."""
    assert await _lookup_pressure(dut, 3, None) < 32
    assert await _lookup_pressure(dut, 4, 5) < 32


@cocotb.test()
async def test_eight_ready_replies_under_hits(dut: Any) -> None:
    """All eight IDs must leave within eight openings even with fresh hits."""
    b = Private(dut)
    await b.reset()
    base = 0x8000_0000
    await store(b, base, 123)
    await getm(b, base, 0)
    await b.wait("o_pending_store", 0)
    await b.wait("phase_q", 0)
    await b.tick(4)
    # The held output owns one of the eight IDs. Reuse only after handshake.
    for rid in range(8):
        await b.set(i_read_valid=1, i_read_id=rid, i_address=base)
        await b.tick()
    await b.set(i_read_valid=0)
    await b.wait("o_read_valid")
    held = b.get("o_read_id")
    for _ in range(31):
        assert b.get("o_read_valid") and b.get("o_read_id") == held
        assert b.get("o_read_data") == 123 and not b.get("o_read_error")
        await b.tick()
    assert b.get("rd_ready_q") == 255 ^ (1 << held)
    returned: list[int] = []
    for opening in range(16):
        await b.set(
            i_read_ready=1,
            i_read_valid=int(1 <= opening <= 8),
            i_read_id=returned[-1] if returned else 0,
        )
        assert b.get("o_read_valid") and not b.get("o_read_error")
        assert b.get("o_read_data") == 123
        returned.append(b.get("o_read_id"))
        await b.tick()
    assert sorted(returned[:8]) == sorted(returned[8:]) == list(range(8))
    assert not b.get("o_read_valid") and not b.get("rd_valid_q")


async def load_granule(b: Private, address: int) -> tuple[int, int, int]:
    """Read one dword and return it with the granule's other dword and tag."""
    await b.set(
        i_read_valid=1, i_read_id=1, i_read_kind=0, i_read_size=3, i_address=address
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.wait("o_read_valid")
    result = (b.get("o_read_data"), b.get("o_read_hi"), b.get("o_read_ctag"))
    assert not b.get("o_read_error")
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    return result


async def store_capability(
    b: Private, address: int, low: int, high: int, tag: int
) -> None:
    """Write one aligned 16-byte granule with its tag."""
    await b.wait("o_store_ready")
    await b.tick()
    await b.set(
        i_address=address,
        i_write_mask=255,
        i_write_data=low,
        i_write_cap=1,
        i_write_hi=high,
        i_write_ctag=tag,
    )
    await b.tick()
    await b.set(i_write_mask=0, i_write_cap=0, i_write_hi=0, i_write_ctag=0)
    assert b.get("o_write_done")


async def drain_stores(b: Private) -> None:
    """Wait until every buffered store is installed."""
    for _ in range(400):
        if not b.get("o_pending_store"):
            return
        await b.tick()
    raise AssertionError("buffered stores did not drain")


@cocotb.test(skip=not RVY)
async def buffered_hit_reuses_way_with_new_tag(dut: Any) -> None:
    """Alternate A/B/A stores and require the last tag to follow the promoted bytes."""
    b = Private(dut)
    await b.reset()
    a, other = 0x80000000, 0x80000020
    for addr in (a, other):
        await store(b, addr, 1)
        await getm(b, addr, 0)

    for tag in (1, 0):
        # Grant a fresh launch credit for each store. B supplies the
        # opposite tag to the one needed by the following hit on A.
        for addr, cap, value, ctag in (
            (a, 0, 0x11, 0),
            (other, 1, 0x22, 1 - tag),
            (a, 1, 0x33, tag),
        ):
            assert b.get("o_store_ready")
            await b.tick()
            await b.set(
                i_address=addr,
                i_write_data=value,
                i_write_mask=255,
                i_write_hi=value + 1,
                i_write_cap=cap,
                i_write_ctag=ctag,
            )
        await b.tick()
        await b.set(i_write_mask=0, i_write_cap=0, i_write_ctag=0)
        await b.wait("store_reuse_q")
        assert b.get("pending_addr_q") == a and b.get("pending_ctag_q") == tag
        await drain_stores(b)
        assert await load_granule(b, a) == (0x33, 0x34, tag)
        assert await load_granule(b, other) == (0x22, 0x23, 1 - tag)


@cocotb.test(skip=not RVY)
async def capability_read_returns_other_dword_and_tag(dut: Any) -> None:
    """Read a granule's other dword and tag; a scalar write clears the tag."""
    b = Private(dut)
    await b.reset()
    for name in ("i_write_cap", "i_write_hi", "i_write_ctag"):
        getattr(dut, name).value = 0
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    low0, high0 = 0x1111222233334444, 0x5555666677778888
    low1, high1 = 0x9999AAAABBBBCCCC, 0xDDDDEEEEFFFF0001
    # The first capability store acquires the sector; the second hits it.
    await store_capability(b, base, low0, high0, 1)
    await getm(b, base, pattern)
    await store_capability(b, base + 16, low1, high1, 1)
    await drain_stores(b)
    # Each dword of a granule answers with the other dword and the tag.
    assert await load_granule(b, base) == (low0, high0, 1)
    assert await load_granule(b, base + 8) == (high0, low0, 1)
    assert await load_granule(b, base + 16) == (low1, high1, 1)
    assert await load_granule(b, base + 24) == (high1, low1, 1)
    # One scalar byte in the low dword clears that granule's tag only.
    await store(b, base, 0xA5, 1)
    await drain_stores(b)
    changed = (low0 & ~0xFF) | 0xA5
    assert await load_granule(b, base) == (changed, high0, 0)
    assert await load_granule(b, base + 16) == (low1, high1, 1)
    # One scalar byte in the high dword clears the other granule's tag.
    await store(b, base + 24, 0x5A << 56, 128)
    await drain_stores(b)
    changed_high = (high1 & ~(0xFF << 56)) | (0x5A << 56)
    assert await load_granule(b, base + 16) == (low1, changed_high, 0)
    # A capability store with tag 0 over a tagged granule leaves it untagged;
    # one with tag 1 over an untagged granule tags it.
    await store_capability(b, base, low1, high1, 1)
    await store_capability(b, base + 16, low0, high0, 0)
    await drain_stores(b)
    assert await load_granule(b, base) == (low1, high1, 1)
    assert await load_granule(b, base + 16) == (low0, high0, 0)
    assert not b.get("o_fatal")


@cocotb.test(skip=not RVY)
async def capability_atomic_writes_granule_and_tag(dut: Any) -> None:
    """Check that a capability atomic writes both dwords and the tag in one local merge.

    AMOSWAP.Y and SC.Y present their write with i_write_cap: the granule's
    low dword, its high dword and the tag. Any other atomic's write clears
    the tag of the granule it writes and leaves the rest of it.
    """
    b = Private(dut)
    await b.reset()
    for name in ("i_write_cap", "i_write_hi", "i_write_ctag"):
        getattr(dut, name).value = 0
    base = 0x80000000
    pattern = int.from_bytes(bytes(range(32)), "little")
    low0, high0 = 0x1111222233334444, 0x5555666677778888
    low1, high1 = 0x9999AAAABBBBCCCC, 0xDDDDEEEEFFFF0001
    low2, high2 = 0x0123456789ABCDEF, 0x0F1E2D3C4B5A6978
    await store_capability(b, base, low0, high0, 1)
    await getm(b, base, pattern)
    await store_capability(b, base + 16, low1, high1, 0)
    await drain_stores(b)
    # AMOSWAP.Y on the untagged upper granule writes a tagged capability.
    await b.set(i_write_cap=1, i_write_hi=high2, i_write_ctag=1)
    await local_atomic(b, base + 16, low1, low2, probe_stage=None)
    await b.set(i_write_cap=0, i_write_hi=0, i_write_ctag=0)
    assert await load_granule(b, base + 16) == (low2, high2, 1)
    assert await load_granule(b, base + 24) == (high2, low2, 1)
    assert await load_granule(b, base) == (low0, high0, 1)
    # SC.Y with its reservation writes an untagged capability over the
    # tagged lower granule; the upper granule keeps its tag.
    await b.set(i_write_cap=1, i_write_hi=high1, i_write_ctag=0)
    await local_atomic(b, base, low0, low1, sc=True, probe_stage=None)
    await b.set(i_write_cap=0, i_write_hi=0, i_write_ctag=0)
    assert await load_granule(b, base) == (low1, high1, 0)
    assert await load_granule(b, base + 16) == (low2, high2, 1)
    # A tagged SC.Y over it tags it again.
    await b.set(i_write_cap=1, i_write_hi=high0, i_write_ctag=1)
    await local_atomic(b, base, low1, low0, sc=True, probe_stage=None)
    await b.set(i_write_cap=0, i_write_hi=0, i_write_ctag=0)
    assert await load_granule(b, base) == (low0, high0, 1)
    # An integer AMO on the upper granule's low dword clears its tag and
    # leaves its high dword.
    await local_atomic(b, base + 16, low2, 0x77, probe_stage=None)
    assert await load_granule(b, base + 16) == (0x77, high2, 0)
    assert await load_granule(b, base) == (low0, high0, 1)
    assert not b.get("o_fatal")


@cocotb.test(skip=not RVY)
async def read_grant_delivers_the_line_tags(dut: Any) -> None:
    """Check that a load that misses returns the tag its grant carries for its granule."""
    b = Private(dut)
    await b.reset()
    address = 0x80000040
    line = int.from_bytes(bytes(range(64, 96)), "little")
    await b.set(
        i_read_valid=1,
        i_read_id=2,
        i_read_kind=0,
        i_read_size=3,
        i_address=address + 16,
    )
    await b.tick()
    await b.set(i_read_valid=0)
    await b.wait("o_d_valid")
    demand = unpack(b.get("o_d"), (4, 9, b.p, 5, 3, 32, 1, 1, 1, 256, CTAG_BITS))
    await b.set(i_d_ready=1)
    await b.tick()
    # The grant tags the upper granule of the sector only.
    await b.set(
        i_d_ready=0,
        i_g_valid=1,
        i_g=pack(
            (3, 1),
            (9, demand[1]),
            (6, 0),
            (b.p, address),
            (256, line),
            (1, 0),
            (CTAG_BITS, 2),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    await b.wait("o_read_valid")
    mask = (1 << 64) - 1
    assert b.get("o_read_data") == (line >> 128) & mask
    assert b.get("o_read_hi") == (line >> 192) & mask
    assert b.get("o_read_ctag") == 1
    await b.set(i_read_ready=1)
    await b.tick()
    await b.set(i_read_ready=0)
    await b.wait("o_c_valid")
    await b.set(i_c_ready=1)
    await b.tick()
    await b.set(
        i_c_ready=0, i_u_valid=1, i_u=pack((9, demand[1]), (6, 0), (b.p, address))
    )
    await b.wait("o_u_ready")
    await b.tick()
    await b.set(i_u_valid=0)
    await b.tick(4)
    # The installed line answers from the array with the same tags.
    assert await load_granule(b, address) == (line & mask, (line >> 64) & mask, 0)
    assert await load_granule(b, address + 24) == (
        (line >> 192) & mask,
        (line >> 128) & mask,
        1,
    )
    assert not b.get("o_fatal")
