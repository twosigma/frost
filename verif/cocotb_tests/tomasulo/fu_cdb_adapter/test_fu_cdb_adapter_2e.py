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

"""Two-entry FU CDB adapter unit tests."""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import Timer

from .fu_cdb_adapter_interface import FuCdbAdapterInterface, MASK64, MASK_TAG
from .fu_cdb_adapter_model import FuComplete

CLOCK_PERIOD_NS = 10


def is_younger(entry_tag: int, flush_tag: int, head: int) -> bool:
    """Return True when entry_tag is strictly younger than flush_tag from head."""
    entry_age = (entry_tag - head) & MASK_TAG
    flush_age = (flush_tag - head) & MASK_TAG
    return entry_age > flush_age


class TwoEntryAdapterInterface(FuCdbAdapterInterface):
    """Interface wrapper adding o_result_full and i_fu_result_younger helpers."""

    async def reset_dut(self, cycles: int = 5) -> None:
        """Reset DUT and drive i_fu_result_younger low."""
        self.dut.i_fu_result_younger.value = 0
        await super().reset_dut(cycles)

    def read_result_full(self) -> bool:
        """Read o_result_full."""
        return bool(int(self.dut.o_result_full.value))

    def drive_input_younger(self, younger: bool) -> None:
        """Drive precomputed i_fu_result_younger."""
        self.dut.i_fu_result_younger.value = int(younger)


class TwoEntryAdapterModel:
    """Reference FIFO model for fu_cdb_adapter with DEPTH=2."""

    def __init__(self) -> None:
        """Start empty."""
        self.queue: list[FuComplete] = []
        self.last_held_value: int | None = None

    def reset(self) -> None:
        """Clear buffered state."""
        self.queue.clear()
        self.last_held_value = None

    def output(
        self,
        fu_result: FuComplete,
        flush_en: bool = False,
        flush_tag: int = 0,
        rob_head_tag: int = 0,
    ) -> tuple[FuComplete, bool, bool]:
        """Return (o_fu_complete, o_result_pending, o_result_full)."""
        pending = len(self.queue) >= 1
        full = len(self.queue) == 2
        if pending:
            pkt = self.queue[0].copy()
            if flush_en and is_younger(pkt.tag, flush_tag, rob_head_tag):
                pkt.valid = False
            return pkt, pending, full
        pkt = fu_result.copy()
        if pkt.valid and flush_en and is_younger(pkt.tag, flush_tag, rob_head_tag):
            pkt.valid = False
        return pkt, pending, full

    def step(
        self,
        fu_result: FuComplete,
        grant: bool = False,
        flush: bool = False,
        flush_en: bool = False,
        flush_tag: int = 0,
        rob_head_tag: int = 0,
    ) -> None:
        """Advance model by one clock edge."""
        old_len = len(self.queue)
        idle_capture = fu_result.value if (old_len == 0 and fu_result.valid) else None

        if flush:
            self.queue.clear()
            self.last_held_value = idle_capture
            return

        next_q: list[FuComplete] = []
        if old_len >= 1:
            q0 = self.queue[0]
            q0_killed = flush_en and is_younger(q0.tag, flush_tag, rob_head_tag)
            if not q0_killed and not grant:
                next_q.append(q0.copy())
        if old_len == 2:
            q1 = self.queue[1]
            q1_killed = flush_en and is_younger(q1.tag, flush_tag, rob_head_tag)
            if not q1_killed:
                next_q.append(q1.copy())
        if old_len < 2 and fu_result.valid:
            in_killed = flush_en and is_younger(fu_result.tag, flush_tag, rob_head_tag)
            if not in_killed and not (old_len == 0 and grant):
                next_q.append(fu_result.copy())

        self.queue = next_q
        if self.queue:
            self.last_held_value = self.queue[0].value
        else:
            self.last_held_value = idle_capture


async def setup(dut: Any) -> tuple[TwoEntryAdapterInterface, TwoEntryAdapterModel]:
    """Start clock, reset DUT, and return interface and reference model."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut_if = TwoEntryAdapterInterface(dut)
    model = TwoEntryAdapterModel()
    await dut_if.reset_dut()
    return dut_if, model


def check_state(
    dut_if: TwoEntryAdapterInterface,
    model: TwoEntryAdapterModel,
    fu_result: FuComplete,
    flush_en: bool = False,
    flush_tag: int = 0,
    rob_head_tag: int = 0,
    ctx: str = "",
) -> None:
    """Assert DUT outputs match the reference model."""
    exp_pkt, exp_pend, exp_full = model.output(
        fu_result, flush_en=flush_en, flush_tag=flush_tag, rob_head_tag=rob_head_tag
    )
    dut_pkt = dut_if.read_fu_complete()
    dut_pend = dut_if.read_result_pending()
    dut_full = dut_if.read_result_full()

    assert dut_pend == exp_pend, f"[{ctx}] pending: DUT={dut_pend} exp={exp_pend}"
    assert dut_full == exp_full, f"[{ctx}] full: DUT={dut_full} exp={exp_full}"
    assert dut_pkt.valid == exp_pkt.valid, (
        f"[{ctx}] valid: DUT={dut_pkt.valid} exp={exp_pkt.valid}"
    )
    if exp_pkt.valid:
        assert dut_pkt == exp_pkt, f"[{ctx}] pkt: DUT={dut_pkt} exp={exp_pkt}"
    if model.last_held_value is not None:
        assert dut_if.read_held_value() == model.last_held_value, (
            f"[{ctx}] held_value: DUT={dut_if.read_held_value():#x} "
            f"exp={model.last_held_value:#x}"
        )


@cocotb.test()
async def test_fill_stream_and_drain(dut: Any) -> None:
    """Fill 0 -> 1 -> 2, stream at occupancy 1, and drain 2 -> 1 -> 0 in FIFO order."""
    dut_if, model = await setup(dut)

    # Idle pass-through granted captures o_held_value and stays empty.
    r0 = FuComplete(valid=True, tag=1, value=0x1111_0001)
    dut_if.drive_fu_result(tag=r0.tag, value=r0.value)
    dut_if.drive_grant()
    await Timer(1, unit="ns")
    check_state(dut_if, model, r0, ctx="passthrough-granted")
    model.step(r0, grant=True)
    await dut_if.step()
    dut_if.clear_grant()
    dut_if.clear_fu_result()
    await Timer(1, unit="ns")
    check_state(dut_if, model, FuComplete(), ctx="post-passthrough-held-value")

    # Fill 0 -> 1 (ungranted).
    r1 = FuComplete(valid=True, tag=2, value=0x2222_0002)
    dut_if.drive_fu_result(tag=r1.tag, value=r1.value)
    await Timer(1, unit="ns")
    check_state(dut_if, model, r1, ctx="fill-0-to-1")
    model.step(r1, grant=False)
    await dut_if.step()
    await Timer(1, unit="ns")
    assert dut_if.read_result_pending() and not dut_if.read_result_full()

    # Stream at occupancy 1: grant r1 while r2 arrives -> stays at occupancy 1 with r2.
    r2 = FuComplete(valid=True, tag=3, value=0x3333_0003, fp_flags=0x05)
    dut_if.drive_fu_result(tag=r2.tag, value=r2.value, fp_flags=r2.fp_flags)
    dut_if.drive_grant()
    await Timer(1, unit="ns")
    check_state(dut_if, model, r2, ctx="stream-at-1")
    model.step(r2, grant=True)
    await dut_if.step()
    dut_if.clear_grant()
    await Timer(1, unit="ns")
    check_state(dut_if, model, FuComplete(), ctx="after-stream-at-1")

    # Fill 1 -> 2 (r2 ungranted, r3 arrives).
    r3 = FuComplete(valid=True, tag=4, value=0x4444_0004, exception=True, exc_cause=2)
    dut_if.drive_fu_result(
        tag=r3.tag, value=r3.value, exception=r3.exception, exc_cause=r3.exc_cause
    )
    await Timer(1, unit="ns")
    check_state(dut_if, model, r3, ctx="fill-1-to-2")
    model.step(r3, grant=False)
    await dut_if.step()
    dut_if.clear_fu_result()
    await Timer(1, unit="ns")
    assert dut_if.read_result_pending() and dut_if.read_result_full()
    check_state(dut_if, model, FuComplete(), ctx="at-full-2")

    # Drain 2 -> 1 -> 0 in strict FIFO order (r2 then r3).
    dut_if.drive_grant()
    await Timer(1, unit="ns")
    check_state(dut_if, model, FuComplete(), ctx="drain-r2")
    model.step(FuComplete(), grant=True)
    await dut_if.step()
    await Timer(1, unit="ns")
    assert dut_if.read_result_pending() and not dut_if.read_result_full()
    check_state(dut_if, model, FuComplete(), ctx="drain-r3")
    model.step(FuComplete(), grant=True)
    await dut_if.step()
    dut_if.clear_grant()
    await Timer(1, unit="ns")
    assert not dut_if.read_result_pending() and not dut_if.read_result_full()
    check_state(dut_if, model, FuComplete(), ctx="empty-after-drain")


@cocotb.test()
async def test_partial_flush_all_two_entry_combinations(dut: Any) -> None:
    """Exercise all four slot0/slot1 kill combinations including wraparound."""
    dut_if, model = await setup(dut)

    # (head, flush_tag, slot0_tag, slot1_tag, exp_remaining_tags)
    cases = [
        # Kill slot0 only (younger arrived first: OOO arrival!), slot1 survives and compacts
        (28, 30, 1, 29, [29]),
        # Kill slot1 only, slot0 survives at front
        (28, 30, 29, 2, [29]),
        # Kill both slots across wraparound
        (28, 29, 31, 0, []),
        # Keep both slots (including flush_tag boundary equality)
        (28, 31, 30, 31, [30, 31]),
    ]

    for head, ftag, t0, t1, exp_tags in cases:
        model.reset()
        await dut_if.reset_dut()

        p0 = FuComplete(valid=True, tag=t0, value=0xA000 + t0)
        p1 = FuComplete(
            valid=True,
            tag=t1,
            value=0xB000 + t1,
            exception=True,
            exc_cause=2,
            fp_flags=0x15,
        )

        dut_if.drive_fu_result(tag=p0.tag, value=p0.value)
        model.step(p0, grant=False)
        await dut_if.step()

        dut_if.drive_fu_result(
            tag=p1.tag,
            value=p1.value,
            exception=p1.exception,
            exc_cause=p1.exc_cause,
            fp_flags=p1.fp_flags,
        )
        model.step(p1, grant=False)
        await dut_if.step()
        dut_if.clear_fu_result()
        await Timer(1, unit="ns")
        assert dut_if.read_result_full()

        # Apply partial flush without grant.
        dut_if.drive_partial_flush(flush_tag=ftag, rob_head_tag=head)
        await Timer(1, unit="ns")
        check_state(
            dut_if,
            model,
            FuComplete(),
            flush_en=True,
            flush_tag=ftag,
            rob_head_tag=head,
            ctx=f"pflush-h{head}-f{ftag}-t{t0}-t{t1}",
        )
        model.step(
            FuComplete(), grant=False, flush_en=True, flush_tag=ftag, rob_head_tag=head
        )
        await dut_if.step()
        dut_if.clear_partial_flush()
        await Timer(1, unit="ns")

        # Check the full packet after compaction, including the surviving
        # back entry's value, exception and flags.
        observed: list[int] = []
        for _ in range(3):
            check_state(
                dut_if, model, FuComplete(), ctx="after partial-flush compaction"
            )
            pkt = dut_if.read_fu_complete()
            if pkt.valid:
                observed.append(pkt.tag)
                dut_if.drive_grant()
                model.step(FuComplete(), grant=True)
                await dut_if.step()
                dut_if.clear_grant()
                await Timer(1, unit="ns")
        assert observed == exp_tags, (
            f"case h={head} f={ftag} ({t0},{t1}): observed={observed} exp={exp_tags}"
        )


@cocotb.test()
async def test_partial_flush_occ1_with_simultaneous_arrival(dut: Any) -> None:
    """At occupancy 1, killing slot0 while an older arrival enters must preserve the arrival."""
    dut_if, model = await setup(dut)

    # Young slot0 (tag=12) held while head=0, flush_tag=8.
    young = FuComplete(valid=True, tag=12, value=0xDEAD_0012)
    dut_if.drive_fu_result(tag=young.tag, value=young.value)
    model.step(young, grant=False)
    await dut_if.step()

    # Partial flush kills slot0 (12 > 8) on the exact cycle older tag=5 arrives.
    older = FuComplete(valid=True, tag=5, value=0xCAFE_0005)
    dut_if.drive_fu_result(tag=older.tag, value=older.value)
    dut_if.drive_partial_flush(flush_tag=8, rob_head_tag=0)
    await Timer(1, unit="ns")
    # Front output is suppressed because slot0 is killed.
    assert not dut_if.read_fu_complete().valid
    check_state(
        dut_if,
        model,
        older,
        flush_en=True,
        flush_tag=8,
        rob_head_tag=0,
        ctx="occ1-kill0-keepin",
    )
    model.step(older, grant=False, flush_en=True, flush_tag=8, rob_head_tag=0)
    await dut_if.step()
    dut_if.clear_fu_result()
    dut_if.clear_partial_flush()
    await Timer(1, unit="ns")

    assert dut_if.read_result_pending() and not dut_if.read_result_full()
    out = dut_if.read_fu_complete()
    assert out == older, f"surviving arrival lost or corrupted: {out}"


@cocotb.test()
async def test_full_flush_and_reset_while_full(dut: Any) -> None:
    """Full flush and reset while occupancy == 2 clear both slots cleanly."""
    dut_if, model = await setup(dut)

    for use_reset in (False, True):
        model.reset()
        await dut_if.reset_dut()
        for t in (6, 7):
            p = FuComplete(valid=True, tag=t, value=0x5000 + t)
            dut_if.drive_fu_result(tag=p.tag, value=p.value)
            model.step(p, grant=False)
            await dut_if.step()
        dut_if.clear_fu_result()
        await Timer(1, unit="ns")
        assert dut_if.read_result_full()

        if use_reset:
            model.reset()
            await dut_if.reset_dut()
        else:
            dut_if.drive_flush()
            model.step(FuComplete(), flush=True)
            await dut_if.step()
            dut_if.clear_flush()
        await Timer(1, unit="ns")
        assert not dut_if.read_result_pending() and not dut_if.read_result_full()
        assert not dut_if.read_fu_complete().valid


@cocotb.test()
async def test_random_stress_scoreboard(dut: Any) -> None:
    """1,000-cycle randomized stress with grants, partial flushes, wraparound, and full flushes."""
    dut_if, model = await setup(dut)
    rng = random.Random(cocotb.RANDOM_SEED)

    for cycle in range(1000):
        # Producer obeys o_result_full backpressure.
        can_send = not dut_if.read_result_full()
        if can_send and rng.random() < 0.65:
            fu_result = FuComplete(
                valid=True,
                tag=rng.randint(0, MASK_TAG),
                value=rng.randint(0, MASK64),
                exception=rng.random() < 0.08,
                exc_cause=rng.randint(0, 0x1F),
                fp_flags=rng.randint(0, 0x1F),
            )
            dut_if.drive_fu_result(
                tag=fu_result.tag,
                value=fu_result.value,
                exception=fu_result.exception,
                exc_cause=fu_result.exc_cause,
                fp_flags=fu_result.fp_flags,
            )
        else:
            fu_result = FuComplete()
            dut_if.clear_fu_result()

        flush = rng.random() < 0.04
        flush_en = (not flush) and (rng.random() < 0.18)
        rob_head_tag = rng.randint(0, MASK_TAG) if flush_en else 0
        flush_tag = rng.randint(0, MASK_TAG) if flush_en else 0

        if flush:
            dut_if.drive_flush()
        else:
            dut_if.clear_flush()
        if flush_en:
            dut_if.drive_partial_flush(flush_tag=flush_tag, rob_head_tag=rob_head_tag)
        else:
            dut_if.clear_partial_flush()

        await Timer(1, unit="ns")
        exp_pkt, _, _ = model.output(
            fu_result, flush_en=flush_en, flush_tag=flush_tag, rob_head_tag=rob_head_tag
        )
        grant = (not flush) and exp_pkt.valid and (rng.random() < 0.5)
        if grant:
            dut_if.drive_grant()
        else:
            dut_if.clear_grant()

        await Timer(1, unit="ns")
        check_state(
            dut_if,
            model,
            fu_result,
            flush_en=flush_en,
            flush_tag=flush_tag,
            rob_head_tag=rob_head_tag,
            ctx=f"rand-{cycle}",
        )

        model.step(
            fu_result,
            grant=grant,
            flush=flush,
            flush_en=flush_en,
            flush_tag=flush_tag,
            rob_head_tag=rob_head_tag,
        )
        await dut_if.step()

    cocotb.log.info("=== Two-entry adapter random stress passed (1000 cycles) ===")
