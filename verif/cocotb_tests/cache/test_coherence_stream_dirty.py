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

"""Check dirty ownership, delayed writeback and speculative grant handling."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.cache.test_coherence_home import unpack
from cocotb_tests.cache.test_coherence_l1d_stream import StreamPrivate

from config import RVY

# RVY capability tags at the end of the D, R, W and G payloads.
CTAG_BITS = 2 if RVY else 0


class DirtyStream(StreamPrivate):
    """Record a hint checked before its sector becomes a frozen writeback."""

    def __init__(self, dut: Any) -> None:
        """Initialize the final-admission hazard witness."""
        super().__init__(dut)
        self.checked_before_freeze = False

    async def tick(self, count: int = 1) -> None:
        """Observe eligibility beside the independent dirty-victim pipeline."""
        for _ in range(count):
            if (
                not self.get("i_rst")
                and self.get("hint_valid_q")
                and self.get("hint_checked_q")
                and self.get("hint_eligible_q")
                and self.get("hint_addr_q") == 0x80000060
                and not self.get("wb_live")
            ):
                self.checked_before_freeze = True
            await super().tick()

    async def send_shared_grant(
        self, index: int, data: int, *, error: bool = False
    ) -> None:
        """Send a GrantS with the specified payload and error bit."""
        ep, request = self.requests[index]
        self.owners[ep].error = error
        if error:
            self.owners[ep].error_payload = data
        await self.set(
            i_g_valid=1,
            i_g=pack(
                (3, 0),
                (9, request[1]),
                (6, self.tid(ep)),
                (self.p, request[2]),
                (256, data),
                (1, error),
                (CTAG_BITS, 0),
            ),
        )
        await self.wait("o_g_ready")
        await self.tick()
        await self.set(i_g_valid=0)

    async def frozen_hint_sector(self) -> None:
        """Evict a Modified hint target after its registered eligibility check."""
        await self.reset()
        await self.set(i_address=0x80000060, i_write_mask=255, i_write_data=0xDEADBEEF)
        await self.tick()
        await self.set(i_write_mask=0)
        await self.requests_at_least(1)
        await self.grant(0)
        await self.release(0)
        await self.issue(0, 0x80000260)
        await self.requests_at_least(2)
        await self.issue(1, 0x80000000)
        await self.issue(2, 0x80000020)
        await self.issue(3, 0x80000040)
        for _ in range(100):
            if (
                self.get("phase_q") == 2
                and self.get("lookup_addr_q") == 0x80000040
                and self.get("array_valid")
            ):
                break
            await self.tick()
        else:
            raise AssertionError("Third training lookup did not occur")
        await self.grant(1)
        await self.release(1)
        await self.wait("o_w_valid")
        assert self.checked_before_freeze
        put = unpack(self.get("o_w"), (1, 1, 1, self.p, 256, 1, CTAG_BITS))
        assert put[3] == 0x80000060 and put[4] & ((1 << 64) - 1) == 0xDEADBEEF
        await self.tick(60)
        assert not any(r[2] == 0x80000060 and r[0] == 0 for _, r in self.requests)
        assert not self.get("o_fatal")


@cocotb.test()
async def frozen_sector_excludes_hint_through_absorption(dut: Any) -> None:
    """Return frozen dirty bytes to a probe while rejecting its stale hint."""
    b = DirtyStream(dut)
    await b.frozen_hint_sector()
    await b.set(
        i_p_valid=1,
        i_p=pack(
            (2, 0),
            (6, 17),
            (1, 0),
            (b.p, 0x80000060),
            (2, 2),
            (2, 0),
            (9, 0),
            (5, 0),
            (3, 3),
        ),
    )
    await b.wait("o_p_ready")
    await b.tick()
    await b.set(i_p_valid=0)
    await b.wait("o_r_valid")
    reply = unpack(
        b.get("o_r"), (2, 6, 1, 1, b.p, 2, 1, 1, 256, 1, 1, 1, 1, 1, CTAG_BITS)
    )
    assert reply[7] and reply[9]
    assert reply[8] & ((1 << 64) - 1) == 0xDEADBEEF
    await b.tick(20)
    assert b.get("o_r_valid") and b.get("wb_live")
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(
        i_r_ready=0,
        i_wa_valid=1,
        i_wa=pack(
            (1, 0), (1, reply[10]), (1, 0), (b.p, 0x80000060), (1, 1), (6, 17), (1, 0)
        ),
    )
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    assert not b.get("wb_live") and not b.get("o_fatal")


@cocotb.test()
async def dirty_writeback_error_remains_fatal(dut: Any) -> None:
    """Preserve dirty-data failure handling while look-ahead is active."""
    b = DirtyStream(dut)
    await b.reset()
    await b.set(i_address=0x80000260, i_write_mask=255, i_write_data=0xDEADBEEF)
    await b.tick()
    await b.set(i_write_mask=0)
    await b.requests_at_least(1)
    await b.grant(0)
    await b.release(0)
    await b.issue(0, 0x80000000)
    await b.issue(1, 0x80000020)
    await b.issue(2, 0x80000040)
    await b.requests_at_least(5)
    hint = next(
        i for i, (_, request) in enumerate(b.requests) if request[2] == 0x80000060
    )
    assert b.get("ld_prefetch_q") >> b.requests[hint][0] & 1
    await b.grant(hint)
    await b.wait("o_w_valid")
    put = unpack(b.get("o_w"), (1, 1, 1, b.p, 256, 1, CTAG_BITS))
    await b.set(i_w_ready=1)
    await b.tick()
    await b.set(
        i_w_ready=0,
        i_wa_valid=1,
        i_wa=pack((1, 0), (1, put[1]), (1, 0), (b.p, put[3]), (1, 0), (6, 0), (1, 1)),
    )
    await b.wait("o_wa_ready")
    await b.tick()
    await b.set(i_wa_valid=0)
    await b.wait("o_fatal")
    assert b.get("o_fatal_addr") == 0x80000260


@cocotb.test()
async def installed_hint_evicted_before_attached_retry(dut: Any) -> None:
    """Answer an attached load from its hint's grant; reacquire for an attached LR.

    The hint's sector is evicted before the LR retries, so the LR acquires it
    again. The attached load needs no retry.
    """
    b = DirtyStream(dut)
    for kind in (0, 1):
        await b.reset()
        for slot in range(3):
            await b.issue(slot, 0x80000000 + 32 * slot)
        await b.requests_at_least(5)
        target = 0x80000060
        hint = next(
            i for i, (_, fields) in enumerate(b.requests) if fields[2] == target
        )
        await b.issue(3, target, kind=kind)
        await b.issue(4, target + 512)
        for _ in range(400):
            other = next(
                (
                    i
                    for i, (_, fields) in enumerate(b.requests)
                    if fields[2] == target + 512
                ),
                None,
            )
            if other is not None:
                break
            await b.tick()
        else:
            raise AssertionError(f"Missing request for {target + 512:#x}")
        assert b.get("rd_wait_q") & 8

        # An LR's retry ignores the hint's data, so its grant carries zeros.
        hint_data = (
            0 if kind else sum(b.word(target + 8 * w) << (64 * w) for w in range(4))
        )
        await b.send_shared_grant(hint, hint_data)
        for _ in range(100):
            if (
                b.get("operation_q") == 2
                and b.get("phase_q") != 0
                and b.get("grant_ep_q") == b.requests[hint][0]
            ):
                break
            await b.tick()
        else:
            raise AssertionError("Speculative grant did not own the array service")
        await b.send_shared_grant(other, b.word(target + 512))
        for _ in range(150):
            if b.get("o_c_valid") >> b.requests[other][0] & 1:
                break
            await b.tick()
        else:
            raise AssertionError("Conflicting grant did not install")
        await b.accept_completion(hint)
        await b.tick(40)
        if kind:
            assert b.get("rd_wait_release_q") & 8
            assert not b.get("rd_ready_q") & 8
        else:
            assert b.get("rd_ready_q") & 8 or (
                b.get("o_read_valid") and b.get("o_read_id") == 3
            )
        assert len([fields for _, fields in b.requests if fields[2] == target]) == 1
        await b.release(other)
        await b.release(hint)
        await b.drain(5)
        assert sorted(b.responses) == [
            (0, b.word(0x80000000), 0),
            (1, b.word(0x80000020), 0),
            (2, b.word(0x80000040), 0),
            (3, b.word(target), 0),
            (4, b.word(target + 512), 0),
        ]


@cocotb.test()
@cocotb.parametrize(attached_kind=[None, 0, 1], retry_error=[False, True])
async def failed_hint_requires_a_fresh_demand_grant(
    dut: Any, attached_kind: int | None, retry_error: bool
) -> None:
    """Release an errored hint and resolve any load or LR from a fresh grant."""
    dut.eviction_stall.refuse.value = 0
    b = DirtyStream(dut)
    await b.reset()
    base, target = 0x80000000, 0x80000060
    for slot in range(3):
        await b.issue(slot, base + 32 * slot)
    await b.requests_at_least(5)
    hint = next(i for i, (_, fields) in enumerate(b.requests) if fields[2] == target)
    hint_ep, hint_request = b.requests[hint]
    assert hint_request[0] == 0 and b.get("ld_prefetch_q") >> hint_ep & 1

    await b.set(i_read_ready=1)
    if attached_kind is not None:
        await b.issue(3, target, kind=attached_kind)
        for _ in range(100):
            if b.get("rd_wait_q") & 8:
                break
            await b.tick()
        else:
            raise AssertionError("Demand did not attach to the hint")
        assert int(dut.rd_wait_ep_q[3].value) == hint_ep
    assert [i for i, (_, fields) in enumerate(b.requests) if fields[2] == target] == [
        hint
    ]

    await b.send_shared_grant(hint, (1 << 256) - 1, error=True)
    await b.wait("o_c_valid", 1 << hint_ep)
    assert b.completion(hint) == (hint_request[1], b.tid(hint_ep), target, 2, 0)
    await b.accept_completion(hint)
    assert b.get("live") >> hint_ep & 1, "Hint released its credit before U"
    await b.release(hint)
    assert not (b.get("live") >> hint_ep & 1), "U did not release the hint credit"

    if attached_kind is None:
        await b.tick(20)
        assert sum(fields[2] == target for _, fields in b.requests) == 1
        await b.issue(3, target)
        # The three unanswered demand requests and four speculative
        # requests can occupy every nonzero endpoint. Return a different
        # hint's credit so the new demand has a slot of its own.
        if not b.get("load_ep_free"):
            # Wait until the demand needs credit. Releasing before lookup
            # allows the stream to reuse the free endpoint for another hint.
            await b.wait("rd_miss_q", 0xF)
            other = next(
                i
                for i, (ep, fields) in enumerate(b.requests)
                if i not in b.completed
                and fields[2] != target
                and b.get("ld_prefetch_q") >> ep & 1
            )
            await b.grant(other)
            await b.release(other)

    for _ in range(250):
        retries = [
            i
            for i, (_, fields) in enumerate(b.requests)
            if i != hint and fields[2] == target
        ]
        if retries:
            break
        await b.tick()
    else:
        raise AssertionError("Failed hint did not lead to a fresh demand request")
    (retry,) = retries
    assert b.requests[retry][1][0] == (2 if attached_kind == 1 else 0)
    await b.tick(10)
    assert not b.responses, (
        "Failed hint produced a CPU response before any demand grant"
    )
    assert not b.get("o_fatal")

    await b.grant(retry, error=retry_error)
    assert b.completion(retry)[3] == (2 if retry_error else 0)
    await b.release(retry)
    await b.drain(4)
    await b.tick(10)
    assert len(b.responses) == 4
    assert sorted(response for response in b.responses if response[0] != 3) == [
        (slot, b.word(base + 32 * slot), 0) for slot in range(3)
    ]
    ((_, data, error),) = [response for response in b.responses if response[0] == 3]
    assert error == retry_error
    if not retry_error:
        assert data == b.word(target)
    assert not b.get("o_fatal")


@cocotb.test()
@cocotb.parametrize(zero=[False, True], refuse=[False, True])
async def full_store_overlaps_both_dirty_victims(
    dut: Any, zero: bool, refuse: bool
) -> None:
    """Install lower and twin sectors on victim transfer and refresh owner samples."""
    from cocotb_tests.cache.test_coherence_l1d import store

    dut.eviction_stall.refuse.value = 0
    b = StreamPrivate(dut)
    await b.reset()
    base, replacement = 0x80000000, 0x80000200
    for index, address in enumerate((base, base + 32)):
        await store(b, address, 0xABC000 + index)
        await b.requests_at_least(index + 1)
        await b.grant(index)
        await b.release(index)
    assert not b.get("wb_live") and not b.get("rd_valid_q")
    # Hold local service while both full sectors assemble, preserving the
    # same GetMZero request for scalar stores and cbo.zero.
    await b.probe(0x80004000)
    if zero:
        await b.set(i_address=replacement, i_write_mask=255, i_write_zero=1)
        await b.tick()
        await b.set(i_write_mask=0, i_write_zero=0)
        await b.tick()
    else:
        for offset in range(0, 64, 8):
            await store(b, replacement + offset, 0xDEF000 + offset)
    assert b.get("store_count") == 2
    await b.set(i_r_ready=1)
    await b.tick()
    await b.set(i_r_ready=0)
    await b.requests_at_least(3)
    ep, request = b.requests[2]
    assert request[0] == 10 and request[2] == replacement
    await b.set(
        i_g_valid=1,
        i_g=pack(
            (3, 6),
            (9, request[1]),
            (6, b.tid(ep)),
            (b.p, replacement),
            (256, 0),
            (1, 0),
            (CTAG_BITS, 0),
        ),
    )
    await b.wait("o_g_ready")
    await b.tick()
    await b.set(i_g_valid=0)
    operations = []
    refused = False
    sampled_after_update = False
    for _ in range(200):
        overlap = b.get("active") and b.get("eviction_update")
        owner_sample = b.get("look_owner_conflict")
        if overlap:
            assert b.get("phase_q") == 4 and b.get("update_ready")
            assert b.get("look_snapshot_valid_q")
            operations.append(b.get("operation_q"))
            if refuse and not refused:
                # Inject one refusal at the array interface, masking both
                # sides of its handshake so the victim transfers alone.
                # The real array is already idle after its reply; this is a
                # controller backpressure test, not a reachable array delay.
                dut.eviction_stall.refuse.value = 1
                await b.set()
                assert not b.get("update_ready")
                await b.tick()
                assert b.get("phase_q") == 5, "Refusal must retain the ordinary Update"
                dut.eviction_stall.refuse.value = 0
                await b.set()
                assert b.get("update_ready")
                refused = True
                overlap = False
        await b.tick()
        if overlap:
            assert b.get("phase_q") == 6, "Accepted overlap must skip Update"
            assert not b.get("look_snapshot_valid_q")
            sampled_after_update = True
        if sampled_after_update:
            assert b.get("look_owner_conflict_q") == owner_sample
            if b.get("phase_q") == 0:
                assert not b.get("look_snapshot_valid_q"), (
                    "Pop must invalidate the sample"
                )
                await b.tick()
                assert b.get("look_snapshot_valid_q")
                sampled_after_update = False
        if b.get("o_c_valid") & (1 << ep):
            break
    else:
        raise AssertionError("The paired installation did not complete")
    assert operations == [2, 9], "Both GrantOp and TwinOp must overlap dirty transfers"
    assert refused == refuse
    assert b.get("wb_live") == 3
    assert not b.get("o_pending_store") and not b.get("o_fatal")
    await b.release(2)
