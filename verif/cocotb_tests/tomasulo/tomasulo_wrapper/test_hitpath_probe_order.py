#    Copyright 2026 John Goodacre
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

"""Same-address load order (CoRR) across an invalidating probe and the L1D hit path.

The real LQ, ROB and coherence port drive the real coherent L1D. An older load A
and a younger load B read one word. B is issued first and reaches the L1D hit
path while the line is resident (old value); an invalidating probe (the DMA
write's ProbeInvalidate) is injected at a swept cycle offset, so its capture
falls before, during and after B's hit-path stages. After the probe reply the
line holds the new value and A is issued, misses and reads the new value. RVWMO
forbids A = new with B = old once both retire, so B must replay (or read new).
"""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.clock_start import start_clock_low
from cocotb_tests.cache.test_coherence_endpoints import pack
from cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_cut import issue
from cocotb_tests.tomasulo.tomasulo_wrapper.test_coherent_stream_order import (
    StreamInterface,
)
from cocotb_tests.tomasulo.tomasulo_wrapper.test_tomasulo_wrapper import (
    OP_LW,
    RS_MEM,
    make_int_req,
)

SECTOR = 0x80008000
OLD = 0x11111111
NEW = 0x22222222
EXC_MEM_REPLAY = 24


def image(word: int) -> int:
    """Return a 32-byte sector image with the word at every 4-byte offset."""
    return sum(word << (32 * n) for n in range(8))


class OrderInterface(StreamInterface):
    """Record per-cycle hit-path and probe state beside the stream records."""

    def __init__(self, dut: Any) -> None:
        """Initialize the cycle trace."""
        super().__init__(dut)
        self.cycle = 0
        self.trace: list[dict[str, int]] = []
        self.b_tag: int | None = None
        self.b_slot: int | None = None
        self.b_returned = False
        self.b_launch = -1
        self.new_granted = False
        self.b_beat: int | None = None

    async def step(self) -> None:
        """Sample hit-path stages, probe service and the cut before the edge."""
        await Timer(1, unit="ps")
        c = self.dut.cache
        d = self.dut
        # After training, only NEW is supplied on the home grant bus.
        if (
            self.b_tag is not None
            and d.i_cache_g_valid.value
            and d.o_cache_g_ready.value
        ):
            self.new_granted = True
        if d.o_lq_mem_read_en.value and int(d.o_coherent_read_tag.value) == self.b_tag:
            assert self.b_slot is None and int(d.o_lq_mem_read_addr.value) == SECTOR
            self.b_slot = int(d.o_lq_mem_read_id.value)
            self.b_launch = self.cycle
        live = self.b_slot is not None and not self.b_returned
        self.trace.append(
            {
                "cycle": self.cycle,
                "s2": int(
                    live
                    and c.s2_valid_q.value
                    and int(c.s2_slot_q.value) == self.b_slot
                ),
                "answer": int(
                    live
                    and (
                        (c.s4_valid_q.value and int(c.s4_slot_q.value) == self.b_slot)
                        or (
                            c.bypass_path_s3.value
                            and int(c.s3_slot_q.value) == self.b_slot
                        )
                    )
                ),
                "probe": int(c.probe_valid_q.value),
            }
        )
        if (
            live
            and d.cache_read_valid.value
            and not d.i_cache_read_hold.value
            and int(d.cache_read_id.value) == self.b_slot
        ):
            assert not d.cache_read_error.value
            self.b_beat = int(d.cache_read_data.value)
            allowed = (OLD, NEW) if self.new_granted else (OLD,)
            assert self.b_beat in {word * 0x100000001 for word in allowed}
            self.b_returned = True
        self.cycle += 1
        await super().step()


async def serve(b: OrderInterface, served: set[int], word: int) -> None:
    """Complete every new request for the sector with the given word."""
    for index, (_, fields) in enumerate(b.requests):
        if index not in served and fields[2] == SECTOR:
            served.add(index)
            await b.complete(index, image(word))


async def run_offset(dut: Any, offset: int) -> dict[str, Any]:
    """Run one probe offset and return the observed outcome."""
    for signal in dut:
        if signal._name.startswith(("i_cache_", "i_probe_", "i_seed_", "i_reply_")):
            signal.value = 0
    b = OrderInterface(dut)
    await b.reset_dut()
    b.set_fu_ready(RS_MEM, True)
    b.set_commit_hold(True)
    dut.i_coherent_store_ready.value = 1
    dut.i_cache_d_ready.value = 255
    for _ in range(25):
        await b.step()
    served: set[int] = set()
    # Install the sector (old value) through a load of its second dword, so the
    # L0 keeps no copy of the word that A and B read.
    seed = await b.dispatch(make_int_req(pc=0x3000, rd=5))
    await issue(b, seed, OP_LW, SECTOR + 8)
    await b.wait_request(SECTOR)
    await serve(b, served, OLD)
    await b.wait_value(seed, OLD)
    b.set_commit_hold(False)
    for _ in range(10):
        await b.step()
    b.set_commit_hold(True)
    assert any(c["tag"] == seed for c in b.commits)
    older = await b.dispatch(make_int_req(pc=0x4000, rd=8))
    younger = await b.dispatch(make_int_req(pc=0x4004, rd=9))
    b.b_tag = younger
    await issue(b, younger, OP_LW, SECTOR)
    issue_cycle = b.cycle
    for _ in range(offset):
        await b.step()
    # Invalidating probe (ProbeInvalidate, reason Write) with immediate cut
    # service and reply acceptance.
    dut.i_probe_delay_admit.value = 0
    dut.i_probe_delay_inval.value = 0
    dut.i_reply_ready.value = 1
    dut.i_probe.value = pack(
        (2, 1), (6, 1), (1, 0), (32, SECTOR), (2, 2), (2, 1), (9, 0), (5, 0), (3, 0)
    )
    dut.i_probe_valid.value = 1
    capture_cycle = -1
    for _ in range(100):
        await Timer(1, unit="ps")
        if int(dut.o_probe_ready.value):
            capture_cycle = b.cycle
            await b.step()
            break
        await b.step()
    assert capture_cycle >= 0, "probe was not captured"
    dut.i_probe_valid.value = 0
    reply_cycle = -1
    for _ in range(100):
        await Timer(1, unit="ps")
        if int(dut.o_reply_valid.value):
            reply_cycle = b.cycle
            await b.step()
            break
        await b.step()
    assert reply_cycle >= 0, "probe reply did not arrive"
    dut.i_reply_ready.value = 0
    # The DMA write is ordered at the home after the reply: every later request
    # for the sector reads the new value.
    await issue(b, older, OP_LW, SECTOR)
    for _ in range(200):
        await serve(b, served, NEW)
        if older in b.values and younger in b.values:
            break
        await b.step()
    assert older in b.values and younger in b.values, (b.values, b.requests)
    replay_flag = bool(int(dut.core.u_rob.rob_replay.value) >> younger & 1)
    assert b.b_returned and b.values[older] == NEW and b.values[younger] in (OLD, NEW)
    a_value, b_value = b.values[older], b.values[younger]
    assert (b.b_beat, b_value) in {(w * 0x100000001, w) for w in (OLD, NEW)}
    b.b_tag = None  # A reissued B belongs to a different generation.
    if b_value == OLD:
        assert b.b_launch <= reply_cycle and replay_flag
        await b.retire({older: NEW, younger: OLD}, younger)
    else:
        await b.retire(
            {older: NEW, younger: NEW},
            overlapping=younger if b.b_launch <= reply_cycle else None,
        )
    if b.live:
        assert replay_flag
        # Only the younger load spanned this cut. A conservative replay
        # must still name B, have no writeback and make forward progress.
        assert capture_cycle <= reply_cycle and int(dut.o_trap_pending.value)
        assert int(dut.o_trap_cause.value) == EXC_MEM_REPLAY
        await b.restart(SECTOR, image(NEW), NEW)
    else:
        assert not replay_flag
    answer_cycles = [
        t["cycle"] for t in b.trace if t["answer"] and t["cycle"] >= issue_cycle
    ]
    s2_cycles = [t["cycle"] for t in b.trace if t["s2"] and t["cycle"] >= issue_cycle]
    overlap = [
        t["cycle"]
        for t in b.trace
        if t["answer"] and t["probe"] and capture_cycle <= t["cycle"] <= reply_cycle
    ]
    return {
        "offset": offset,
        "older": older,
        "younger": younger,
        "a_value": a_value,
        "b_value": b_value,
        "b_replay_flag": replay_flag,
        "issue": issue_cycle,
        "capture": capture_cycle,
        "reply": reply_cycle,
        "s2": s2_cycles,
        "answer": answer_cycles,
        "answer_during_probe": overlap,
    }


@cocotb.test()
async def corr_hit_path_across_invalidating_probe(dut: Any) -> None:
    """Sweep the probe capture across B's hit path; no older-new/younger-old retirement."""
    start_clock_low(dut, 10, i_rst_n=0)
    results = []
    for offset in range(0, 12):
        r = await run_offset(dut, offset)
        results.append(r)
        dut._log.info("CORR %s", r)
    # The sweep must reach the reviewed case: a hit-path answer (stage-3 bypass
    # or stage-4 buffered) while the invalidating probe is in service.
    assert any(r["answer_during_probe"] for r in results), results
    assert any(r["b_value"] == OLD for r in results), results
    # The offsets must also bracket B's hit path: a probe captured before B
    # enters it (B misses and reads the new value) and one captured after B's
    # hit-path answer. A change of hit-path depth that moves the window out of
    # the swept offsets fails one of these.
    assert any(r["b_value"] == NEW and not r["answer"] for r in results), results
    assert any(r["answer"] and r["capture"] > r["answer"][0] for r in results), results
