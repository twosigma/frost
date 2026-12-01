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

"""Register and memory ordering of vec_unit's arithmetic and memory overlap.

Programs of retired e32/m1 vector loads, stores and arithmetic run through the
production unit with a modelled reorder buffer, vector memory table and line
client. The line client stalls requests and returns responses after random
delays in random order. Every program ends by storing the registers it uses,
and memory must equal an architectural reference that executes the program in
order. Each test also counts the overlap it is meant to exercise.
"""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.vector.test_vec_unit_offhead import (
    MASK64,
    ROB_DEPTH,
    VecUnitBench,
    enc_vadd_vx,
    enc_vle32,
    enc_vmv_vx,
    enc_vse32,
    make_vtype,
    unpack_fu_complete,
)

BASE = 0x8000_4000


def enc_vmacc_vv(vd: int, vs1: int, vs2: int) -> int:
    """Encode vmacc.vv vd, vs1, vs2 (an auxiliary-executor multiply-add)."""
    return (
        (0b101101 << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (2 << 12)
        | (vd << 7)
        | 0x57
    )


@dataclass(frozen=True)
class Op:
    """One instruction: vle, vleff, vlse, vse, vadd, vmv or vmacc."""

    kind: str
    vd: int = 0
    vs1: int = 0
    vs2: int = 0
    addr: int = 0
    scalar: int = 0

    def insn(self) -> int:
        """Return the instruction word."""
        if self.kind == "vle":
            return enc_vle32(self.vd)
        if self.kind == "vleff":
            return enc_vle32(self.vd) | (16 << 20)
        if self.kind == "vlse":
            return enc_vle32(self.vd) | (2 << 26) | (11 << 20)
        if self.kind == "vse":
            return enc_vse32(self.vd)
        if self.kind == "vadd":
            return enc_vadd_vx(self.vd, self.vs2)
        if self.kind == "vmv":
            return enc_vmv_vx(self.vd)
        assert self.kind == "vmacc"
        return enc_vmacc_vv(self.vd, self.vs1, self.vs2)


class Reference:
    """Architectural model: 32 registers of VLEN bits and a byte memory."""

    def __init__(self, vlen: int, mem: dict[int, int]) -> None:
        """Start from the given memory image."""
        self.vlen = vlen
        self.regs = [0] * 32
        self.mem = dict(mem)

    def elems(self, r: int) -> list[int]:
        """Return the e32 elements of register r."""
        return [
            (self.regs[r] >> (32 * i)) & 0xFFFF_FFFF for i in range(self.vlen // 32)
        ]

    def put(self, r: int, values: list[int]) -> None:
        """Write the e32 elements of register r."""
        self.regs[r] = sum((v & 0xFFFF_FFFF) << (32 * i) for i, v in enumerate(values))

    def run(self, op: Op) -> None:
        """Execute one instruction in program order."""
        nbytes = self.vlen // 8
        if op.kind in ("vle", "vleff", "vlse"):
            data = bytes(
                self.mem.get(
                    op.addr + (b // 4 * 8 + b % 4 if op.kind == "vlse" else b), 0
                )
                for b in range(nbytes)
            )
            self.regs[op.vd] = int.from_bytes(data, "little")
        elif op.kind == "vse":
            data = self.regs[op.vd].to_bytes(nbytes, "little")
            for b in range(nbytes):
                self.mem[op.addr + b] = data[b]
        elif op.kind == "vadd":
            self.put(op.vd, [e + op.scalar for e in self.elems(op.vs2)])
        elif op.kind == "vmv":
            self.put(op.vd, [op.scalar] * (self.vlen // 32))
        else:
            x, y, acc = self.elems(op.vs1), self.elems(op.vs2), self.elems(op.vd)
            self.put(op.vd, [acc[i] + x[i] * y[i] for i in range(len(x))])


class Harness:
    """Reorder buffer, vector memory table and line-client model around vec_unit."""

    def __init__(self, dut: Any, rng: random.Random, mem: dict[int, int]) -> None:
        """Attach to the DUT with a random but reproducible service schedule."""
        self.dut = dut
        self.bench = VecUnitBench(dut)
        self.rng = rng
        self.mem = dict(mem)
        self.vlen = self.bench.vlen
        self.free_vmt = [0, 1, 2, 3]
        self.pending: list[dict[str, int]] = []
        self.events: dict[str, int] = {}
        self.cycle = 0

    def note(self, name: str, hit: bool) -> None:
        """Count an overlap event."""
        if hit:
            self.events[name] = self.events.get(name, 0) + 1

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Drive one cycle's inputs, sample every output before the edge, clock."""
        dut = self.dut
        b = self.bench
        await FallingEdge(dut.i_clk)
        values = {**b.state, **b.pulse_defaults, **pulses}
        for name, value in values.items():
            getattr(dut, name).value = value
        await Timer(1, unit="ns")
        s: dict[str, Any] = {
            "comp": unpack_fu_complete(int(dut.o_vtox_complete.value)),
            "idle": int(dut.o_idle.value),
            "commit_hold": int(dut.o_commit_hold.value),
            "done_mask": int(dut.o_vmt_done_mask.value),
            "desc_launch": int(dut.desc_launch_valid.value),
            "req_valid": int(dut.o_lc_req_valid.value),
            "xw": int(dut.vmu_xw_en.value),
            "xw_addr": int(dut.vmu_xw_addr.value),
            "xw_data": int(dut.vmu_xw_data.value),
            "xw_be": int(dut.vmu_xw_be.value),
            "cmd_valid": int(dut.vmu_cmd_valid.value),
            "cmd_ready": int(dut.vmu_ready.value),
            "cmd_accept": int(dut.vmu_accept.value),
            "cmd_sector": int(dut.vmem_desc_run_sector_q.value),
            "cmd_free_vmt": int(dut.vmem_desc_free_vmt_q.value),
            "sector_busy": int(dut.u_vmu.sector_busy.value),
            "req": None,
        }
        if int(dut.o_lc_req_valid.value) and values["i_lc_req_ready"]:
            s["req"] = (
                int(dut.o_lc_req_id.value),
                int(dut.o_lc_req_addr.value),
                int(dut.o_lc_req_write.value),
                int(dut.o_lc_req_data.value),
                int(dut.o_lc_req_mask.value),
            )
        vmu_busy = not int(dut.vmu_idle.value)
        self.note("aux_beside_memory", bool(int(dut.pop_non_grp.value)) and vmu_busy)
        self.note("group_beside_memory", bool(int(dut.pop_grp.value)) and vmu_busy)
        self.note(
            "memory_beside_arith",
            bool(int(dut.vmu_accept.value)) and not int(dut.eng_idle.value),
        )
        self.note("two_memory_commands", int(dut.u_vmu.ctx_live_q.value) == 3)
        live = int(dut.u_vmu.ctx_live_q.value) & int(dut.u_vmu.ctx_store_q.value)
        masks = int(dut.u_vmu.ctx_mask_q.value)
        wr = int(dut.e_wr_mask.value)
        self.note(
            "memory_beside_posted_store",
            bool(int(dut.vmu_accept.value)) and live != 0,
        )
        self.note(
            "arith_beside_captured_store",
            bool(int(dut.pop.value))
            and any(live >> c & 1 and wr & (masks >> (32 * c)) for c in range(2)),
        )
        await RisingEdge(dut.i_clk)
        self.cycle += 1
        return s

    def respond(self) -> dict[str, int]:
        """Pick this cycle's response among the requests whose delay has passed."""
        ready = [p for p in self.pending if p["due"] <= self.cycle]
        if ready and self.rng.random() < 0.6:
            pick = self.rng.choice(ready)
            self.pending.remove(pick)
            return {
                "i_lc_resp_valid": 1,
                "i_lc_resp_id": pick["id"],
                "i_lc_resp_data": pick["data"],
            }
        return {}

    def accept(self, req: tuple[int, int, int, int, int] | None) -> None:
        """Apply a request taken on the last edge; the home keeps admitted order."""
        if req is None:
            return
        rid, addr, write, data, mask = req
        assert all(p["id"] != rid for p in self.pending), f"identity {rid} reused"
        assert addr % 32 == 0
        if write:
            for b in range(32):
                if mask >> b & 1:
                    self.mem[addr + b] = (data >> (8 * b)) & 255
            payload = 0
        else:
            self.note("read_requests", True)
            payload = int.from_bytes(
                bytes(self.mem.get(addr + b, 0) for b in range(32)), "little"
            )
        delay = self.rng.choice([1, 2, 5, 9, 17, 23])
        self.pending.append({"id": rid, "data": payload, "due": self.cycle + delay})

    async def run(self, program: list[Op], limit: int = 20000) -> None:
        """Dispatch, complete and retire the program; wait until the unit drains."""
        b = self.bench
        vtype = make_vtype(32)
        b.set_state(i_vl=self.vlen // 32, i_vtype=vtype, i_grant=1)
        rob: list[dict[str, Any]] = []
        next_op = 0
        next_tag = 0
        commit: dict[str, int] = {}
        cdb_at: dict[int, int] = {}
        freed: list[int] = []
        for _ in range(limit):
            # A table entry released on the last edge can be allocated again
            # one cycle later, as in the production table.
            self.free_vmt += freed
            freed = []
            pulses: dict[str, int] = dict(commit)
            commit = {}
            if next_op < len(program) and len(rob) < 8:
                op = program[next_op]
                vmem = op.kind in ("vle", "vleff", "vlse", "vse")
                if not vmem or self.free_vmt:
                    vmt = self.free_vmt.pop(0) if vmem else 0
                    pulses.update(
                        i_alloc=1,
                        i_alloc_tag=next_tag,
                        i_alloc_is_varith=int(not vmem),
                        i_alloc_is_vmem=int(vmem),
                        i_alloc_is_vload=int(op.kind in ("vle", "vleff", "vlse")),
                        i_alloc_vtype=vtype,
                        i_alloc_vmt_idx=vmt,
                        i_alloc_insn=op.insn(),
                    )
                    rob.append({"tag": next_tag, "op": op, "alloc": self.cycle})
                    next_tag = (next_tag + 1) % ROB_DEPTH
                    next_op += 1
            if rob:
                b.set_state(i_rob_empty=0, i_head_tag=rob[0]["tag"])
                head_op = rob[0]["op"]
                b.set_state(
                    i_rf_read_data=8
                    if head_op.kind == "vlse"
                    and int(self.dut.o_rf_read_addr.value) == 11
                    else head_op.addr or BASE
                )
            else:
                b.set_state(i_rob_empty=1, i_head_tag=next_tag)
            pulses.update(self.respond())
            b.set_state(i_lc_req_ready=int(self.rng.random() < 0.8))
            s = await self.step(pulses)
            self.accept(s["req"])
            for idx in range(4):
                if s["done_mask"] >> idx & 1:
                    assert idx not in self.free_vmt + freed, (
                        f"VMT entry {idx} freed twice"
                    )
                    freed.append(idx)
            if s["comp"]["valid"] and rob and s["comp"]["tag"] == rob[0]["tag"]:
                assert s["comp"]["exception"] == 0
                cdb_at.setdefault(rob[0]["tag"], self.cycle)
            # Retire the head on this cycle; the registered commit bus carries
            # it on the next. Arithmetic retires two cycles after allocation,
            # memory one cycle after its completion entered the reorder buffer.
            if rob:
                head = rob[0]
                if head["op"].kind in ("vle", "vleff", "vlse", "vse"):
                    ok = head["tag"] in cdb_at and self.cycle - cdb_at[head["tag"]] >= 1
                else:
                    ok = self.cycle - head["alloc"] >= 2 and not s["commit_hold"]
                if ok:
                    rob.pop(0)
                    commit = {
                        "i_commit_valid": 1,
                        "i_commit_tag": head["tag"],
                        "i_commit_value": head["op"].scalar & MASK64,
                        "i_head_tag": (head["tag"] + 1) % ROB_DEPTH,
                    }
                    cdb_at.pop(head["tag"], None)
            if (
                next_op == len(program)
                and not rob
                and not commit
                and not self.pending
                and s["idle"]
                and len(self.free_vmt) + len(freed) == 4
            ):
                return
        raise AssertionError(
            f"program did not drain: op {next_op}/{len(program)}, rob {len(rob)}, "
            f"pending {len(self.pending)}, free VMT {self.free_vmt}"
        )


def initial_memory(rng: random.Random) -> dict[int, int]:
    """Return random source bytes for the first 8 KiB above BASE."""
    return {BASE + i: rng.randrange(256) for i in range(8192)}


async def check_program(dut: Any, seed: int, program: list[Op]) -> dict[str, int]:
    """Run program on the DUT and against the reference; return overlap counts."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(seed)
    mem = initial_memory(rng)
    h = Harness(dut, rng, mem)
    await h.bench.reset()
    await h.run(program)
    ref = Reference(h.vlen, mem)
    for op in program:
        ref.run(op)
    for addr in sorted(set(ref.mem) | set(h.mem)):
        assert h.mem.get(addr, 0) == ref.mem.get(addr, 0), (
            f"byte {addr:#x}: unit {h.mem.get(addr, 0):#x}, reference {ref.mem.get(addr, 0):#x}"
        )
    return h.events


def stride(vlen: int) -> int:
    """Return the bytes of one register."""
    return vlen // 8


@cocotb.test()
async def test_checked_sector_handoff(dut: Any) -> None:
    """Fault-only-first and stride-two commands preserve data and request bounds."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = []
    reads = 0
    for k, offset in enumerate((0, 4, 12, 28)):
        for j, kind in enumerate(("vleff", "vlse")):
            start = BASE + k * 256 + offset
            span = r if kind == "vleff" else 2 * r - 4
            reads += (start + span - 1) // 32 - start // 32 + 1
            program += [
                Op(kind, vd=4, addr=start),
                Op("vadd", vd=4, vs2=4, scalar=k + 1),
                Op("vse", vd=4, addr=BASE + 4096 + (2 * k + j) * r),
            ]
    events = await check_program(dut, 0x3A1 + vlen, program)
    assert events.get("read_requests", 0) == reads, events


@cocotb.test()
async def test_checked_sector_cancellation(dut: Any) -> None:
    """Flush pending descriptors, stalled requests, responses and partial writes."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for kind in ("vleff", "vlse"):
        for phase in ("handoff", "request", "response", "writeback"):
            rng = random.Random(0x3A2)
            h = Harness(dut, rng, initial_memory(rng))
            b = h.bench
            await b.reset()
            vtype = make_vtype(32) | 3  # m8 spans several checked sectors.
            b.set_state(
                i_vl=h.vlen // 4,
                i_vtype=vtype,
                i_grant=1,
                i_rob_empty=0,
                i_head_tag=0,
                i_rf_read_data=BASE,
                i_lc_req_ready=int(phase != "request"),
            )
            await h.step(
                dict(
                    i_alloc=1,
                    i_alloc_tag=0,
                    i_alloc_is_vmem=1,
                    i_alloc_is_vload=1,
                    i_alloc_vmt_idx=0,
                    i_alloc_vtype=vtype,
                    i_alloc_insn=Op(kind, vd=8).insn(),
                )
            )
            cancel_next = False
            cancelled = False
            quiet = 0
            for _ in range(300):
                b.set_state(
                    i_rf_read_data=8
                    if kind == "vlse" and int(dut.o_rf_read_addr.value) == 11
                    else BASE
                )
                pulses: dict[str, int] = {}
                if cancel_next:
                    pulses.update(i_flush_all=1, i_flush_spec=1)
                    b.set_state(i_rob_empty=1, i_head_tag=1, i_lc_req_ready=1)
                    cancelled = True
                    cancel_next = False
                if cancelled or phase == "writeback":
                    pulses.update(h.respond())
                s = await h.step(pulses)
                h.accept(s["req"])
                assert not s["comp"]["valid"] and s["done_mask"] == 0
                assert not int(dut.o_vmu_fatal.value)
                if cancelled:
                    assert not s["req_valid"] and not s["xw"]
                    quiet = quiet + 1 if s["idle"] and not h.pending else 0
                    if quiet == 5:
                        break
                else:
                    cancel_next = bool(
                        (phase == "handoff" and s["desc_launch"])
                        or (phase == "request" and s["req_valid"])
                        or (phase == "response" and s["req"] is not None)
                        or (phase == "writeback" and s["xw"])
                    )
            else:
                raise AssertionError(f"cancel did not drain: {kind=} {phase=}")


@cocotb.test()
async def test_retired_span_after_sector_cancel(dut: Any) -> None:
    """A retired span waits for a cancelled sector's response before entering the VMU."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for kind in ("vleff", "vlse"):
        for old_error in (0, 1):
            rng = random.Random(0x3A3)
            h = Harness(dut, rng, initial_memory(rng))
            b = h.bench
            await b.reset()
            vtype = make_vtype(32)
            b.set_state(
                i_vl=h.vlen // 32,
                i_vtype=vtype,
                i_grant=1,
                i_rob_empty=0,
                i_head_tag=0,
                i_rf_read_data=BASE,
                i_lc_req_ready=1,
            )
            await h.step(
                dict(
                    i_alloc=1,
                    i_alloc_tag=0,
                    i_alloc_is_vmem=1,
                    i_alloc_is_vload=1,
                    i_alloc_vmt_idx=0,
                    i_alloc_vtype=vtype,
                    i_alloc_insn=Op(kind, vd=8).insn(),
                )
            )
            for _ in range(200):
                b.set_state(
                    i_rf_read_data=8
                    if kind == "vlse" and int(dut.o_rf_read_addr.value) == 11
                    else BASE
                )
                s = await h.step({})
                h.accept(s["req"])
                assert not s["comp"]["valid"] and not s["done_mask"]
                if h.pending:
                    break
            else:
                raise AssertionError(f"checked sector never issued: {kind=}")
            assert len(h.pending) == 1
            b.set_state(i_rob_empty=1, i_head_tag=1)
            s = await h.step(dict(i_flush_all=1, i_flush_spec=1))
            assert not s["req_valid"] and not s["xw"]
            for _ in range(3):
                s = await h.step({})
                assert not s["comp"]["valid"] and not s["done_mask"]
                assert not s["req_valid"] and not s["xw"]

            # Distinct registers and sectors leave only the checked-sector
            # isolation rule holding this otherwise independent retired load.
            address = BASE + 0x404
            b.set_state(i_rob_empty=0, i_head_tag=1, i_rf_read_data=address)
            await h.step(
                dict(
                    i_alloc=1,
                    i_alloc_tag=1,
                    i_alloc_is_vmem=1,
                    i_alloc_is_vload=1,
                    i_alloc_vmt_idx=1,
                    i_alloc_vtype=vtype,
                    i_alloc_insn=Op("vle", vd=4).insn(),
                )
            )
            completed_at: int | None = None
            retired = False
            held = 0
            for cycle in range(250):
                pulses: dict[str, int] = {}
                if completed_at is not None and cycle == completed_at + 2:
                    pulses.update(i_commit_valid=1, i_commit_tag=1)
                    b.set_state(i_rob_empty=1, i_head_tag=2)
                    retired = True
                s = await h.step(pulses)
                assert len(h.pending) == 1
                assert not s["req_valid"] and not s["xw"] and not s["done_mask"]
                assert not s["cmd_accept"] and not s["cmd_ready"]
                assert s["sector_busy"] and not int(dut.o_vmu_fatal.value)
                if s["comp"]["valid"]:
                    assert completed_at is None and s["comp"]["tag"] == 1
                    assert not s["comp"]["exception"]
                    completed_at = cycle
                if s["cmd_valid"]:
                    assert retired and s["cmd_free_vmt"] and not s["cmd_sector"]
                    held += 1
                    if held == 8:
                        break
            else:
                raise AssertionError(
                    "ordinary span did not retire behind cancelled sector"
                )

            old = h.pending.pop()
            accepted = 0
            released = 0
            written: dict[int, int] = {}
            quiet = 0
            for cycle in range(400):
                pulses = (
                    dict(
                        i_lc_resp_valid=1,
                        i_lc_resp_id=old["id"],
                        i_lc_resp_data=old["data"],
                        i_lc_resp_error=old_error,
                    )
                    if cycle == 0
                    else h.respond()
                )
                s = await h.step(pulses)
                h.accept(s["req"])
                assert not s["comp"]["valid"] and not int(dut.o_vmu_fatal.value)
                if s["sector_busy"]:
                    assert not s["cmd_accept"] and not s["req_valid"] and not s["xw"]
                accepted += s["cmd_accept"]
                assert s["done_mask"] in (0, 2), "cancelled VMT entry was released"
                released += int(s["done_mask"] == 2)
                if s["req"] is not None:
                    _, addr, write, _, _ = s["req"]
                    assert (
                        not write
                        and address // 32
                        <= addr // 32
                        <= (address + h.vlen // 8 - 1) // 32
                    )
                if s["xw"]:
                    assert s["xw_addr"] == 4, "cancelled load wrote its destination"
                    for byte in range(h.vlen // 8):
                        if s["xw_be"] >> byte & 1:
                            assert byte not in written, "destination byte written twice"
                            written[byte] = (s["xw_data"] >> (8 * byte)) & 255
                quiet = quiet + 1 if s["idle"] and not h.pending else 0
                if quiet == 5:
                    break
            else:
                raise AssertionError(
                    "retired span did not drain after cancelled response"
                )
            assert accepted == released == 1
            assert written == {
                byte: h.mem[address + byte] for byte in range(h.vlen // 8)
            }
            span_requests = (address + h.vlen // 8 - 1) // 32 - address // 32 + 1
            assert h.events["read_requests"] == 1 + span_requests


@cocotb.test()
async def test_auxiliary_arithmetic_beside_memory(dut: Any) -> None:
    """Independent multiply-adds run beside loads; dependent ones wait for the data."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [
        Op("vmv", vd=1, scalar=3),
        Op("vmv", vd=2, scalar=5),
        Op("vmv", vd=6, scalar=7),
    ]
    # Reset leaves the vector RAM unchanged, including cancelled load bytes.
    program += [Op("vmv", vd=8 + k, scalar=0) for k in range(6)]
    for k in range(6):
        program += [
            Op("vle", vd=4, addr=BASE + k * r),
            # Independent of v4: may run while the load is in flight.
            Op("vmacc", vd=6, vs1=1, vs2=2),
            # Reads v4: must see the loaded data.
            Op("vmacc", vd=8 + k, vs1=4, vs2=1),
            Op("vse", vd=8 + k, addr=BASE + 4096 + k * r),
        ]
    program += [Op("vse", vd=6, addr=BASE + 6144)]
    events = await check_program(dut, 0x2A2 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("aux_beside_memory", 0) > 0, events


@cocotb.test()
async def test_memory_beside_older_arithmetic(dut: Any) -> None:
    """Loads start beside older arithmetic on other registers; hazards still wait."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [Op("vmv", vd=v, scalar=v + 2) for v in range(1, 7)]
    for k in range(6):
        program += [
            # Older and independent of v4: the load may start while it runs.
            Op("vmacc", vd=6, vs1=1, vs2=2),
            Op("vle", vd=4, addr=BASE + k * r),
            # Reads the load's data.
            Op("vmacc", vd=5, vs1=4, vs2=1),
            # Read what the arithmetic before them wrote.
            Op("vse", vd=6, addr=BASE + 4096 + 2 * k * r),
            Op("vse", vd=5, addr=BASE + 4096 + (2 * k + 1) * r),
            # Overwrites a source of the first multiply-add of the next round.
            Op("vle", vd=2, addr=BASE + (k + 8) * r),
        ]
    events = await check_program(dut, 0x2A3 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("memory_beside_arith", 0) > 0, events


@cocotb.test()
async def test_loads_share_the_memory_unit(dut: Any) -> None:
    """Independent loads overlap in the memory unit; their consumer waits for both."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [Op("vmv", vd=6, scalar=1)]
    for k in range(8):
        program += [
            Op("vle", vd=1, addr=BASE + 2 * k * r),
            Op("vle", vd=2, addr=BASE + (2 * k + 1) * r),
            Op("vmacc", vd=6, vs1=1, vs2=2),
        ]
    program += [Op("vse", vd=6, addr=BASE + 6144)]
    events = await check_program(dut, 0x2B2 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("two_memory_commands", 0) > 0, events


@cocotb.test()
async def test_arith_overwrites_captured_store_source(dut: Any) -> None:
    """Arithmetic may overwrite a store's source once every byte is captured."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [Op("vmv", vd=4, scalar=9)]
    for k in range(8):
        program += [
            Op("vse", vd=4, addr=BASE + 2 * k * r),
            Op("vadd", vd=4, vs2=4, scalar=k + 1),
            Op("vse", vd=4, addr=BASE + (2 * k + 1) * r),
        ]
    events = await check_program(dut, 0x2C1 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("arith_beside_captured_store", 0) > 0, events


@cocotb.test()
async def test_copy_posts_stores(dut: Any) -> None:
    """A copy loop's next load starts while the previous store waits for its acknowledgement."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = []
    for k in range(10):
        program += [
            Op("vle", vd=1, addr=BASE + k * r),
            Op("vse", vd=1, addr=BASE + 4096 + k * r),
        ]
    # A store and a load of the same bytes, and two stores to one sector.
    program += [
        Op("vmv", vd=3, scalar=0x5A5A5A5A),
        Op("vse", vd=3, addr=BASE + 4096),
        Op("vle", vd=2, addr=BASE + 4096),
        Op("vse", vd=2, addr=BASE + 6144),
        Op("vse", vd=1, addr=BASE + 6144),
    ]
    events = await check_program(dut, 0x2C2 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("memory_beside_posted_store", 0) > 0, events


@cocotb.test()
async def test_register_hazards_through_memory(dut: Any) -> None:
    """Loads, stores and arithmetic on shared registers keep program order."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    rng = random.Random(77 + vlen)
    program = [Op("vmv", vd=v, scalar=v * 11) for v in range(1, 6)]
    for k in range(40):
        kind = rng.choice(["vle", "vse", "vadd", "vmacc", "vmv"])
        vd = rng.randrange(1, 6)
        if kind in ("vle", "vse"):
            program.append(Op(kind, vd=vd, addr=BASE + rng.randrange(8) * r))
        elif kind == "vmacc":
            program.append(
                Op(kind, vd=vd, vs1=rng.randrange(1, 6), vs2=rng.randrange(1, 6))
            )
        else:
            program.append(
                Op(kind, vd=vd, vs2=rng.randrange(1, 6), scalar=rng.randrange(1 << 32))
            )
    program += [Op("vse", vd=v, addr=BASE + 4096 + v * r) for v in range(1, 6)]
    events = await check_program(dut, 0x51 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
