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

Programs of loads, stores and arithmetic run through the production
unit with a simulated reorder buffer, vector memory table and line client.
The client stalls requests and returns responses after random delays in
random order. An in-order reference checks every accepted
sector and VRF writeback, including stores later overwritten. Programs copy
selected registers to memory for a final byte-image check. Overlap counters
check concurrency. A directed FP case holds both memory contexts through
flags and a full flush after retirement.
Integer streams check uninterrupted feed, retired writes across a flush,
source hazards, widening accumulator halves and memory ordering. Mixed
integer programs check each instruction's enabled bytes and saturation,
configuration changes and synchronous reset with live work. Restart
cases sweep active positions, empty bodies and off-head scalar results.
Seeded mixed integer programs compare individual instructions with Spike.
Crypto streams check the head bounds service, dependent bypasses, key
broadcast, empty issues and draining reservations across a speculative flush.
Masked reductions and viota.m race individual source overwrites and stores of
the result, with a full flush after the conflicting pair retires.

Cancellation cases hold a checked sector's reply across a flush and a new
allocation, including reuse of both the ROB tag and the VMT index.
"""

import ctypes
import math
import os
import random
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.rvy_pointers import rvy_pointer_operand
from cocotb_tests.vector.memory_service import Command, Service
from cocotb_tests.vector.test_vec_crypto_exec import execute as execute_crypto
from cocotb_tests.vector.test_vec_engine import Model
from cocotb_tests.vector.test_vec_head_mmu import (
    SPLIT_FRAMES,
    SPLIT_VPN,
    ReversedPageLoad,
)
from cocotb_tests.vector.test_vec_unit_offhead import (
    MASK64,
    ROB_DEPTH,
    VecUnitBench,
    enc_vadd_vx,
    enc_vle32,
    enc_vmv_vx,
    enc_vmv_xs,
    enc_vse32,
    make_vtype,
    unpack_fu_complete,
)
from cocotb_tests.vector.vector_options import vector_option
from config import RVY

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
for _p in (_REPO_ROOT, _VERIF_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fpga.common.zvvm import Profile as ZvvmProfile  # noqa: E402
from models.zvvm_ref import TileWalk, bf16_gemm, int_gemm, matrix_word, tile_word  # noqa: E402

BASE = 0x8000_4000
_LIBM = ctypes.CDLL("libm.so.6")
_LIBM.fmaf.argtypes = (ctypes.c_float, ctypes.c_float, ctypes.c_float)
_LIBM.fmaf.restype = ctypes.c_float


def f32_to_u32(val: float) -> int:
    """Pack a Python float as IEEE-754 binary32 bits with RISC-V canonical NaN."""
    if math.isnan(val):
        return 0x7FC0_0000
    return struct.unpack("<I", struct.pack("<f", val))[0]


def u32_to_f32(bits: int) -> float:
    """Unpack IEEE-754 binary32 bits as a Python float."""
    return struct.unpack("<f", struct.pack("<I", bits & 0xFFFF_FFFF))[0]


def enc_vfadd_vv(vd: int, vs2: int, vs1: int) -> int:
    """Encode vfadd.vv vd, vs2, vs1 (unmasked OPFVV add)."""
    return (
        (0x00 << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (1 << 12)
        | (vd << 7)
        | 0x57
    )


def enc_vfmacc_vv(vd: int, vs1: int, vs2: int) -> int:
    """Encode vfmacc.vv vd, vs1, vs2 (unmasked OPFVV fused multiply-add)."""
    return (
        (0x2C << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (1 << 12)
        | (vd << 7)
        | 0x57
    )


def enc_vfmv_vf(vd: int, fs1: int = 1) -> int:
    """Encode vfmv.v.f vd, fs1 (unmasked OPFVF broadcast)."""
    return (
        (0x17 << 26)
        | (1 << 25)
        | (0 << 20)
        | (fs1 << 15)
        | (5 << 12)
        | (vd << 7)
        | 0x57
    )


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


# Reference operation, funct6 and optional fixed vs1 field.
CRYPTO = {
    "vaesem.vs": ("EM", 0x29, 2),
    "vaesem.vv": ("EM", 0x28, 2),
    "vaesef.vs": ("EF", 0x29, 3),
    "vaesef.vv": ("EF", 0x28, 3),
    "vaesdm.vs": ("DM", 0x29, 0),
    "vaesdm.vv": ("DM", 0x28, 0),
    "vaesdf.vs": ("DF", 0x29, 1),
    "vaesdf.vv": ("DF", 0x28, 1),
    "vaesz.vs": ("Z", 0x29, 7),
    "vaeskf1": ("KF1", 0x22, 1),
    "vaeskf2": ("KF2", 0x2A, 2),
    "vghsh": ("GHSH", 0x2C, None),
    "vgmul": ("GMUL", 0x28, 17),
    "vsha2cl": ("CL", 0x2F, None),
    "vsha2ch": ("CH", 0x2E, None),
    "vsha2ms": ("MS", 0x2D, None),
}
MATRICES = ("vqmmacc.vv", "vfwmmacc.vv")
# Masked forms, with vs1 selecting the seed (or the viota.m subopcode).
MASKED = {
    "vredsum": (0, 2),
    "vwredsum": (0x31, 0),
    "vfredosum": (3, 1),
    "viota": (0x14, 2),
}


@dataclass(frozen=True)
class Op:
    """One instruction in an e32 program, with optional byte-width memory access."""

    kind: str
    vd: int = 0
    vs1: int = 0
    vs2: int = 0
    addr: int = 0
    scalar: int = 0
    e8: bool = False

    def insn(self) -> int:
        """Return the instruction word."""
        if self.kind in MATRICES:
            return matrix_word(self.kind, self.vd, self.vs1, self.vs2)
        if self.kind in CRYPTO:
            _, f6, fixed = CRYPTO[self.kind]
            field = self.vs1 if fixed is None else fixed
            return (
                f6 << 26
                | 1 << 25
                | self.vs2 << 20
                | field << 15
                | 2 << 12
                | self.vd << 7
                | 0x77
            )
        if self.kind in MASKED:
            f6, f3 = MASKED[self.kind]
            vs1 = 16 if self.kind == "viota" else self.vs1
            return (
                (f6 << 26)
                | (self.vs2 << 20)
                | (vs1 << 15)
                | (f3 << 12)
                | (self.vd << 7)
                | 0x57
            )
        if self.kind in ("vle", "vse"):
            word = (enc_vle32 if self.kind == "vle" else enc_vse32)(self.vd)
            return word & ~(7 << 12) if self.e8 else word
        if self.kind == "vleff":
            return enc_vle32(self.vd) | (16 << 20)
        if self.kind == "vlse":
            return enc_vle32(self.vd) | (2 << 26) | (11 << 20)
        if self.kind in ("vsaddu", "vrgather"):
            op = 0x20 if self.kind == "vsaddu" else 0x0C
            return (
                (op << 26) | (1 << 25) | self.vs2 << 20 | 4 << 12 | self.vd << 7 | 0x57
            )
        if self.kind == "vadd":
            return enc_vadd_vx(self.vd, self.vs2)
        if self.kind == "vdot4a":
            return 0xB2002057 | self.vs2 << 20 | self.vs1 << 15 | self.vd << 7
        if self.kind == "vwaddu":
            return 0xC2002057 | self.vs2 << 20 | self.vs1 << 15 | self.vd << 7
        if self.kind == "vnsrl":
            return 0xB200B057 | self.vs2 << 20 | self.vd << 7  # vnsrl.wi by one
        if self.kind == "vadc":
            return 0x40000057 | self.vs2 << 20 | self.vs1 << 15 | self.vd << 7
        if self.kind == "vsext":
            return 0x4A03A057 | self.vs2 << 20 | self.vd << 7  # vsext.vf2
        if self.kind == "vmv8r":
            return 0x9E03B057 | self.vs2 << 20 | self.vd << 7
        if self.kind == "vmv":
            return enc_vmv_vx(self.vd)
        if self.kind == "vfadd":
            return enc_vfadd_vv(self.vd, self.vs2, self.vs1)
        if self.kind == "vfmacc":
            return enc_vfmacc_vv(self.vd, self.vs1, self.vs2)
        if self.kind == "vfmv":
            return enc_vfmv_vf(self.vd)
        if self.kind in ("vmul", "vwmul", "vwmacc"):
            f6 = {"vmul": 0x25, "vwmul": 0x3B, "vwmacc": 0x3D}[self.kind]
            return (
                f6 << 26
                | 1 << 25
                | self.vs2 << 20
                | self.vs1 << 15
                | 2 << 12
                | self.vd << 7
                | 0x57
            )
        assert self.kind == "vmacc"
        return enc_vmacc_vv(self.vd, self.vs1, self.vs2)


class Reference:
    """Architectural model: 32 registers of VLEN bits and a byte memory."""

    def __init__(self, vlen: int, mem: dict[int, int], lmul: int = 1) -> None:
        """Start from the given memory image."""
        self.vlen = vlen
        self.lmul = lmul
        self.regs = [0] * 32
        self.mem = dict(mem)

    def elems(self, r: int) -> list[int]:
        """Return the e32 elements of register group r..r+lmul-1."""
        epr = self.vlen // 32
        out: list[int] = []
        for g in range(self.lmul):
            reg = self.regs[r + g]
            out.extend((reg >> (32 * i)) & 0xFFFF_FFFF for i in range(epr))
        return out

    def put(self, r: int, values: list[int]) -> None:
        """Write the e32 elements of register group r..r+lmul-1."""
        epr = self.vlen // 32
        for g in range(self.lmul):
            chunk = values[g * epr : (g + 1) * epr]
            self.regs[r + g] = sum(
                (v & 0xFFFF_FFFF) << (32 * i) for i, v in enumerate(chunk)
            )

    def run(self, op: Op) -> None:
        """Execute one instruction in program order."""
        nbytes = self.vlen // 8
        groups = self.lmul // 4 if op.e8 else self.lmul
        if op.kind in ("vle", "vleff", "vlse"):
            for g in range(groups):
                base = op.addr + g * nbytes * (2 if op.kind == "vlse" else 1)
                data = bytes(
                    self.mem.get(
                        base + (b // 4 * 8 + b % 4 if op.kind == "vlse" else b), 0
                    )
                    for b in range(nbytes)
                )
                self.regs[op.vd + g] = int.from_bytes(data, "little")
        elif op.kind == "vse":
            for g in range(groups):
                base = op.addr + g * nbytes
                data = self.regs[op.vd + g].to_bytes(nbytes, "little")
                for b in range(nbytes):
                    self.mem[base + b] = data[b]
        elif op.kind == "vqmmacc.vv":
            int_gemm(
                self.regs,
                self.vlen,
                self.lmul,
                4,
                self.lmul * self.vlen // 32,
                True,
                True,
                op.vs1,
                op.vs2,
                op.vd,
            )
        elif op.kind == "vfwmmacc.vv":
            bf16_gemm(
                self.regs,
                self.vlen,
                self.lmul,
                self.lmul * self.vlen // 32,
                0,
                op.vs1,
                op.vs2,
                op.vd,
            )
        elif op.kind in CRYPTO:
            model = Model(self.vlen)
            model.regs = self.regs
            name, f6, fixed = CRYPTO[op.kind]
            execute_crypto(
                model,
                name,
                32,
                self.lmul * self.vlen // 32,
                0,
                1,
                op.vd,
                op.vs2,
                op.vs1,
                0,
                f6,
                2,
                fixed or 0,
            )
        elif op.kind == "viota":
            bits = self.regs[op.vs2] & self.regs[0]
            values = self.elems(op.vd)
            for i in range(len(values)):
                if self.regs[0] >> i & 1:
                    values[i] = (bits & ((1 << i) - 1)).bit_count()
            self.put(op.vd, values)
        elif op.kind in MASKED:
            mask = MASK64 if op.kind == "vwredsum" else 0xFFFF_FFFF
            reduction = self.regs[op.vs1] & mask
            for i, value in enumerate(self.elems(op.vs2)):
                if self.regs[0] >> i & 1:
                    if op.kind == "vfredosum":
                        reduction = f32_to_u32(
                            u32_to_f32(reduction) + u32_to_f32(value)
                        )
                    else:
                        reduction += ctypes.c_int32(value).value
            self.regs[op.vd] = (self.regs[op.vd] & ~mask) | (reduction & mask)
        elif op.kind == "vsaddu":
            self.put(
                op.vd, [min(e + op.scalar, 0xFFFF_FFFF) for e in self.elems(op.vs2)]
            )
        elif op.kind == "vrgather":
            values = self.elems(op.vs2)
            self.put(op.vd, [values[op.scalar]] * len(values))
        elif op.kind == "vfdiv_mixed":
            # Exactly 1/2 on even lanes and 1/3 rounded to nearest on odd lanes.
            x, y = self.elems(op.vs2), self.elems(op.vs1)
            assert set(x) == {0x3F800000} and set(y) == {0x40000000, 0x40400000}
            self.put(op.vd, [0x3F000000 if v == 0x40000000 else 0x3EAAAAAB for v in y])
        elif op.kind == "vadd":
            self.put(op.vd, [e + op.scalar for e in self.elems(op.vs2)])
        elif op.kind in ("vwaddu", "vwmul", "vwmacc"):
            wide = []
            old = self.elems(op.vd) + self.elems(op.vd + self.lmul)
            for i, (a, b) in enumerate(zip(self.elems(op.vs2), self.elems(op.vs1))):
                value = a + b
                if op.kind != "vwaddu":
                    value = ctypes.c_int32(a).value * ctypes.c_int32(b).value
                    if op.kind == "vwmacc":
                        value += old[2 * i] | (old[2 * i + 1] << 32)
                wide.extend([value, value >> 32])
            self.put(op.vd, wide)
            self.put(op.vd + self.lmul, wide[len(wide) // 2 :])
        elif op.kind == "vnsrl":
            parts = self.elems(op.vs2) + self.elems(op.vs2 + self.lmul)
            self.put(
                op.vd,
                [(lo >> 1) | (hi << 31) for lo, hi in zip(parts[::2], parts[1::2])],
            )
        elif op.kind == "vadc":
            carry = self.regs[0]
            pairs = zip(self.elems(op.vs2), self.elems(op.vs1))
            self.put(
                op.vd, [a + b + (carry >> i & 1) for i, (a, b) in enumerate(pairs)]
            )
        elif op.kind == "vsext":
            # The low half of the element list is one source group of LMUL / 2.
            halves = [h for e in self.elems(op.vs2) for h in (e & 0xFFFF, e >> 16)]
            count = len(halves) // 2
            self.put(op.vd, [ctypes.c_int16(h).value for h in halves[:count]])
        elif op.kind == "vdot4a":
            x, y, acc = self.elems(op.vs1), self.elems(op.vs2), self.elems(op.vd)
            for i in range(len(acc)):
                left = struct.unpack("<4b", x[i].to_bytes(4, "little"))
                right = struct.unpack("<4b", y[i].to_bytes(4, "little"))
                acc[i] += sum(j * k for j, k in zip(left, right))
            self.put(op.vd, acc)
        elif op.kind == "vmv8r":
            self.regs[op.vd : op.vd + 8] = self.regs[op.vs2 : op.vs2 + 8]
        elif op.kind == "vmv":
            self.put(op.vd, [op.scalar] * (self.lmul * (self.vlen // 32)))
        elif op.kind == "vfmv":
            self.put(op.vd, [op.scalar & 0xFFFF_FFFF] * (self.lmul * (self.vlen // 32)))
        elif op.kind == "vfdiv":
            # Directed CSR test divides one by positive zero.
            assert set(self.elems(op.vs2)) == {0x3F800000} and set(
                self.elems(op.vs1)
            ) == {0}
            self.put(op.vd, [0x7F800000] * len(self.elems(op.vs2)))
        elif op.kind == "vfadd":
            lhs, rhs = self.elems(op.vs2), self.elems(op.vs1)
            self.put(
                op.vd,
                [f32_to_u32(u32_to_f32(x) + u32_to_f32(y)) for x, y in zip(lhs, rhs)],
            )
        elif op.kind == "vfmacc":
            x, y, acc = self.elems(op.vs1), self.elems(op.vs2), self.elems(op.vd)
            self.put(
                op.vd,
                [
                    f32_to_u32(
                        _LIBM.fmaf(u32_to_f32(xi), u32_to_f32(yi), u32_to_f32(ai))
                    )
                    for xi, yi, ai in zip(x, y, acc)
                ],
            )
        else:
            x, y, acc = self.elems(op.vs1), self.elems(op.vs2), self.elems(op.vd)
            assert op.kind in ("vmul", "vmacc")
            self.put(
                op.vd,
                [
                    (acc[i] if op.kind == "vmacc" else 0) + x[i] * y[i]
                    for i in range(len(x))
                ],
            )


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
        self.pmu_memory = [0, 0]
        self.ref = Reference(self.vlen, mem)
        self.service = Service(self.vlen // 8)
        self.plans: dict[int, list[Command]] = {}
        self.queue: list[Command] = []
        self.slots: dict[int, tuple[int, int]] = {}
        self.checked_release = 0
        self.retired_memory: set[int] = set()
        self.checking = False
        self.response_delay: int | None = None
        self.first_reply_delay: int | None = None
        self.flush_retired = False
        self.flushed = False
        self.early_load = vector_option(dut, "EARLY_LOAD")
        self.stride_span = vector_option(dut, "STRIDE_SPAN")

    def sector_address(self, kind: str) -> int:
        """Return an address from which a load of this kind is checked by sector.

        With STRIDE_SPAN a stride-8 load inside one page is a span instead, so
        this one crosses into the next page after its second word.
        """
        crosses = kind == "vlse" and self.stride_span
        return BASE + 4096 - 16 if crosses else BASE

    def note(self, name: str, hit: bool) -> None:
        """Count an overlap event."""
        if hit:
            self.events[name] = self.events.get(name, 0) + 1

    def predict(self, program: list[Op], lmul: int) -> None:
        """Snapshot architectural bytes at each instruction, before driving the unit."""
        self.ref.lmul = lmul
        self.service = Service(self.vlen // 8)
        self.plans.clear()
        self.retired_memory.clear()
        self.checking = True
        for gen, op in enumerate(program):
            self.ref.run(op)
            if op.kind not in ("vle", "vleff", "vlse", "vse"):
                continue
            parts: dict[int, Command] = {}
            width = self.vlen // 8
            groups = lmul // 4 if op.e8 else lmul
            # With STRIDE_SPAN a stride-8 load inside one page is one span.
            span = op.kind in ("vle", "vse") or (
                self.stride_span
                and op.kind == "vlse"
                and op.addr % 4096 + 2 * width * groups - 4 <= 4096
            )
            for b in range(width * groups):
                pa = op.addr + (b // 4 * 8 + b % 4 if op.kind == "vlse" else b)
                part = 0 if span else pa >> 5
                if part not in parts:
                    parts[part] = Command(gen, op.kind == "vse", span)
                value = self.ref.regs[op.vd + b // width] >> (8 * (b % width)) & 255
                parts[part].add(pa, op.vd * width + b, value)
            self.plans[gen] = list(parts.values())

    def check_memory_edge(self, values: dict[str, int], sample: dict[str, Any]) -> None:
        """Check the pre-edge command, service, writeback and VMT handshakes."""
        d = self.dut
        service = self.service
        release = self.checked_release
        self.checked_release = 0
        if values["i_commit_valid"]:
            for idx, (tag, gen) in self.slots.items():
                if tag == values["i_commit_tag"] and gen not in self.retired_memory:
                    self.retired_memory.add(gen)
                    if not self.plans[gen][0].span:
                        assert all(c.finished for c in self.plans[gen])
                        self.checked_release = 1 << idx
        if d.vmu_done.value:
            idx = int(d.vmu_vmt_done_idx.value)
            cmd = service.done(idx, bool(d.vmu_vmt_done_valid.value))
            assert cmd.generation == self.slots[idx][1]
            if cmd.span:
                assert not (release >> idx & 1)
                release |= 1 << idx
        else:
            assert not d.vmu_vmt_done_valid.value
        assert sample["done_mask"] == release, (self.cycle, sample, release, self.slots)
        for idx in range(4):
            if release >> idx & 1:
                _, gen = self.slots.pop(idx)
                assert gen in self.retired_memory and all(
                    c.finished for c in self.plans[gen]
                )
        if d.vmu_cmd_valid.value and d.vmu_ready.value:
            cmd = self.queue.pop(0)
            idx = int(d.vmem_desc_vmt_idx_q.value)
            assert self.slots[idx][1] == cmd.generation
            assert cmd.span == (cmd.generation in self.retired_memory)
            assert bool(d.vmem_desc_free_vmt_q.value) == cmd.span
            assert bool(d.vmem_desc_run_sector_q.value) == (not cmd.span)
            assert bool(d.vmem_desc_is_store_q.value) == cmd.store
            service.start(cmd, idx, early=self.early_load)
        sample["req"] = service.offer(d, bool(values["i_lc_req_ready"]), self.cycle)
        if d.vmu_xw_en.value:
            service.writeback(
                int(d.vmu_xw_addr.value),
                int(d.vmu_xw_be.value),
                int(d.vmu_xw_data.value),
            )
        if values["i_lc_resp_valid"]:
            cmd, _ = service.outstanding[values["i_lc_resp_id"]]
            self.note(
                "younger_load_answered_first",
                any(p.returned.keys() != p.sectors.keys() for p in cmd.after),
            )
            service.response(
                values["i_lc_resp_id"], values["i_lc_resp_data"], self.cycle
            )

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Drive one cycle's inputs, sample every output before the edge, clock."""
        dut = self.dut
        b = self.bench
        await FallingEdge(dut.i_clk)
        values = {**b.state, **b.pulse_defaults, **pulses}
        for name, value in values.items():
            getattr(dut, name).value = (
                rvy_pointer_operand(b.rf_result) if name == "i_rf_read_data" else value
            )
        await Timer(1, unit="ns")
        b.sample_rf(values)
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
            "head_desc_run_sector": int(dut.u_head_mmu.o_desc_run_sector.value),
            "head_desc_stride2": int(dut.u_head_mmu.o_desc_stride2.value),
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
        # Sample before the edge. The observer captures the handshakes on
        # this edge and exposes their registered pulses after the next one.
        pmu = int(dut.o_vec_pmu_pulse_q.value)
        assert (pmu >> 6) & 3 == self.pmu_memory.pop(0), (self.cycle, pmu)
        write = s["req"] is not None and s["req"][2]
        self.pmu_memory.append(int(bool(s["xw"] and s["xw_be"])) | (int(write) << 1))
        assert ((pmu >> 9) & 7).bit_count() <= 1
        assert not pmu & (1 << 3) or pmu & (1 << 2)
        assert not pmu & (1 << 15)  # config/trap lives in the CSR file
        if self.checking:
            self.check_memory_edge(values, s)
        vmu_busy = not int(dut.vmu_idle.value)
        self.note("aux_beside_memory", bool(int(dut.pop_non_grp.value)) and vmu_busy)
        self.note("group_beside_memory", bool(int(dut.pop_grp.value)) and vmu_busy)
        self.note(
            "group_beside_waiting_descriptor",
            bool(int(dut.pop_grp.value))
            and bool(int(dut.vmem_desc_valid_q.value))
            and not s["cmd_accept"],
        )
        self.note(
            "memory_beside_arith",
            bool(int(dut.vmu_accept.value)) and not int(dut.eng_idle.value),
        )
        self.note("two_memory_commands", int(dut.u_vmu.ctx_live_q.value) == 3)
        self.note("two_queued_descriptors", bool(int(dut.vmem_tail_valid_q.value)))
        self.note(
            "enqueue_and_dequeue",
            bool(int(dut.desc_launch_valid.value)) and bool(int(dut.vmu_accept.value)),
        )
        live = int(dut.u_vmu.ctx_live_q.value) & int(dut.u_vmu.ctx_store_q.value)
        masks = int(dut.u_vmu.ctx_mask_q.value)
        wr = int(dut.e_wr_mask.value)
        # A posted store waits in a context or in the posted-store record.
        self.note(
            "memory_beside_posted_store",
            bool(int(dut.vmu_accept.value))
            and (live != 0 or bool(int(dut.u_vmu.rec_valid_q.value))),
        )
        self.note(
            "forwarded_store",
            bool(int(dut.vmu_accept.value))
            and bool(int(dut.vmem_desc_is_store_q.value))
            and (int(dut.vmu_load_mask.value) & int(dut.vmem_desc_mask_q.value)) != 0,
        )
        self.note("store_in_record", bool(int(dut.u_vmu.rec_valid_q.value)))
        self.note(
            "arith_beside_captured_store",
            bool(int(dut.pop.value))
            and any(live >> c & 1 and wr & (masks >> (32 * c)) for c in range(2)),
        )
        fp_owners = int(dut.u_engine.u_fp_exec.u_contexts.valid_q.value)
        self.note("two_fp_contexts", fp_owners == 3)
        self.note("fp_beside_memory", bool(int(dut.pop_fp_exec.value)) and vmu_busy)
        self.note(
            "memory_beside_fp",
            bool(int(dut.vmu_accept.value)) and fp_owners != 0,
        )
        desc_mask = int(dut.vmem_desc_mask_q.value)
        arith_wr = int(dut.arith_res_wr_q.value)
        arith_rd = int(dut.arith_res_rd_q.value)
        # An early load waits with its register write, not in the queue.
        held = int(dut.vmu_wb_hold.value) if self.early_load else 0
        self.note(
            "vle_write_held_by_fp",
            fp_owners != 0
            and any(
                held >> c & 1
                and arith_rd & (masks >> (32 * c)) & 0xFFFFFFFF
                and not arith_wr & (masks >> (32 * c)) & 0xFFFFFFFF
                for c in range(2)
            ),
        )
        self.note(
            "vle_war_held_by_fp",
            bool(int(dut.vmem_desc_valid_q.value))
            and not bool(int(dut.vmem_desc_is_store_q.value))
            and bool(int(dut.desc_arith_hazard.value))
            and (desc_mask & arith_wr) == 0
            and fp_owners != 0,
        )
        self.observe()
        await RisingEdge(dut.i_clk)
        self.cycle += 1
        return s

    def observe(self) -> None:
        """Sample any case-specific signals before the clock edge."""

    def respond(self) -> dict[str, int]:
        """Pick this cycle's response among the requests whose delay has passed."""
        ready = [p for p in self.pending if p["due"] <= self.cycle]
        if ready and (self.response_delay == 0 or self.rng.random() < 0.6):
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
        # cycle was already advanced by step. Zero extra cycles means
        # service on the very next edge, subject to response arbitration.
        delay = (
            self.response_delay
            if self.response_delay is not None
            else self.rng.choice([0, 1, 2, 5, 9, 17, 23])
        )
        if self.first_reply_delay is not None:
            delay, self.first_reply_delay = self.first_reply_delay, None
        self.pending.append({"id": rid, "data": payload, "due": self.cycle + delay})

    def release_vmt(self, done_mask: int) -> None:
        """Return slots after this edge's allocation, including on the last edge."""
        for idx in range(4):
            if done_mask >> idx & 1:
                assert idx not in self.free_vmt, f"VMT entry {idx} freed twice"
                self.free_vmt.append(idx)

    async def run(self, program: list[Op], limit: int = 20000, lmul: int = 1) -> None:
        """Dispatch, complete and retire the program; wait until the unit drains."""
        b = self.bench
        self.predict(program, lmul)
        lmul_code = {1: 0, 2: 1, 4: 2, 8: 3}[lmul]
        vtype = make_vtype(32, lmul_code=lmul_code)
        b.set_state(i_vl=lmul * (self.vlen // 32), i_vtype=vtype, i_grant=1)
        rob: list[dict[str, Any]] = []
        next_op = 0
        next_tag = 0
        commit: dict[str, int] = {}
        cdb_at: dict[int, int] = {}
        for _ in range(limit):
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
                    if vmem:
                        assert vmt not in self.slots
                        self.slots[vmt] = next_tag, next_op
                        self.queue.extend(self.plans[next_op])
                    rob.append(
                        {
                            "tag": next_tag,
                            "op": op,
                            "alloc": self.cycle,
                            "generation": next_op,
                        }
                    )
                    next_tag = (next_tag + 1) % ROB_DEPTH
                    next_op += 1
            if rob:
                # Do not expose stale head metadata when the matrix tag is
                # reused in an empty ROB. Allocation writes it on this edge.
                first = rob[0]["alloc"] == self.cycle and rob[0]["op"].kind in MATRICES
                b.set_state(i_rob_empty=int(first), i_head_tag=rob[0]["tag"])
                head_op = rob[0]["op"]
                b.set_state(i_rf_read_data=head_op.addr)
            else:
                b.set_state(i_rob_empty=1, i_head_tag=next_tag)
            if (
                self.flush_retired
                and not self.flushed
                and not rob
                and not pulses
                and int(self.dut.vmem_tail_valid_q.value)
            ):
                pulses.update(i_flush_all=1, i_flush_spec=1)
                self.flushed = True
                self.note("retired_queue_flush", True)
            pulses.update(self.respond())
            b.set_state(i_lc_req_ready=int(self.rng.random() < 0.8))
            s = await self.step(pulses)
            self.accept(s["req"])
            self.release_vmt(s["done_mask"])
            if s["comp"]["valid"]:
                assert rob and s["comp"]["tag"] == rob[0]["tag"], (s["comp"], rob)
                tag = rob[0]["tag"]
                gen = rob[0]["generation"]
                assert s["comp"]["exception"] == 0 and tag not in cdb_at
                if rob[0]["op"].kind in MATRICES:
                    assert s["comp"]["value"] == rob[0]["op"].scalar
                elif rob[0]["op"].kind in CRYPTO:
                    assert s["comp"]["value"] == rob[0]["op"].insn()
                else:
                    assert gen in self.plans
                    assert not b.operands[tag], (
                        "missing RF request",
                        tag,
                        b.operands[tag],
                    )
                    assert self.plans[gen][0].span or all(
                        c.finished for c in self.plans[gen]
                    )
                cdb_at[tag] = self.cycle
            # The registered commit bus follows raw retirement by one cycle.
            # Memory, crypto and matrix operations need a head completion first.
            if rob:
                head = rob[0]
                if head["op"].kind in (
                    "vle",
                    "vleff",
                    "vlse",
                    "vse",
                    *CRYPTO,
                    *MATRICES,
                ):
                    ok = (
                        head["tag"] in cdb_at
                        and self.cycle - cdb_at[head["tag"]] >= 1
                        and not s["commit_hold"]
                    )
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
                # Idle was sampled before the edge. The current commit
                # can still put the last instruction in the push register.
                and not pulses.get("i_commit_valid")
                and not self.pending
                and s["idle"]
                and len(self.free_vmt) == 4
            ):
                assert not self.queue and not self.slots and not self.checked_release
                assert self.retired_memory == self.plans.keys()
                # Sample a quiet edge past drain. A repeated last completion
                # or a late line request must still be attributed to an owner.
                quiet = await self.step({})
                assert quiet["idle"] and not quiet["comp"]["valid"]
                self.service.drain(
                    [cmd for plan in self.plans.values() for cmd in plan]
                )
                assert self.mem == self.ref.mem
                self.dut._log.info("Line latency in edges %s", self.service.latency)
                self.checking = False
                return
        raise AssertionError(
            f"program did not drain: op {next_op}/{len(program)}, rob {len(rob)}, "
            f"pending {len(self.pending)}, free VMT {self.free_vmt}"
        )


def initial_memory(rng: random.Random) -> dict[int, int]:
    """Return random source bytes for the first 8 KiB above BASE."""
    return {BASE + i: rng.randrange(256) for i in range(8192)}


async def check_program(
    dut: Any,
    seed: int,
    program: list[Op],
    *,
    lmul: int = 1,
    mem: dict[int, int] | None = None,
    response_delay: int | None = None,
    first_reply_delay: int | None = None,
) -> dict[str, int]:
    """Run program on the DUT and against the reference; return overlap counts."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(seed)
    init_mem = dict(mem) if mem is not None else initial_memory(rng)
    h = Harness(dut, rng, init_mem)
    h.response_delay = response_delay
    h.first_reply_delay = first_reply_delay
    await h.bench.reset()
    await h.run(program, lmul=lmul)
    assert sorted(h.free_vmt) == [0, 1, 2, 3]
    ref = Reference(h.vlen, init_mem, lmul=lmul)
    for op in program:
        ref.run(op)
    assert h.mem.keys() == ref.mem.keys(), h.mem.keys() ^ ref.mem.keys()
    check_memory(h, ref)
    return h.events


def check_memory(h: Harness, ref: Reference) -> None:
    """Report the first differing byte, including registers saved to memory."""
    for addr in sorted(set(ref.mem) | set(h.mem)):
        assert h.mem.get(addr, 0) == ref.mem.get(addr, 0), (
            f"byte {addr:#x}: unit {h.mem.get(addr, 0):#x}, reference {ref.mem.get(addr, 0):#x}"
        )


def stride(vlen: int) -> int:
    """Return the bytes of one register."""
    return vlen // 8


class SplitLoadHarness(Harness):
    """Use the head bench's split mapping and the memory-order byte checker."""

    def predict(self, program: list[Op], lmul: int) -> None:
        """Keep logical byte order while translating each expected sector."""
        super().predict(program, lmul)
        (cmd,) = self.plans[0]
        cmd.sectors = {
            (SPLIT_FRAMES[(va >> 12) - SPLIT_VPN] << 12) | (va & 4095): lanes
            for va, lanes in cmd.sectors.items()
        }
        self.split = ReversedPageLoad(self.vlen // 8)

    def observe(self) -> None:
        """Sample the head's walks and descriptor at the same edge as the VMU."""
        self.split.observe(self.dut)

    def respond(self) -> dict[str, int]:
        """Keep the first page outstanding until the second page has replied."""
        return self.split.respond(self.pending)


@cocotb.test()
async def test_reversed_page_replies(dut: Any) -> None:
    """Verify every byte, write strobe and VMT release of a translated load."""
    Clock(dut.i_clk, 10, unit="ns").start()
    base = (SPLIT_VPN << 12) + 4088
    size = len(dut.u_engine.o_xr_data) // 8
    # The instruction model reads virtual bytes. The line client reads
    # the same pattern at two nonadjacent physical addresses.
    mem = {base + i: i + 1 for i in range(size)}
    for i in range(size):
        page, offset = divmod(4088 + i, 4096)
        mem[(SPLIT_FRAMES[page] << 12) + offset] = i + 1
    h = SplitLoadHarness(dut, random.Random(81), mem)
    await h.bench.reset()
    h.bench.set_state(i_translate=1)
    await h.run([Op("vle", vd=8, addr=base)], limit=300)
    (cmd,) = h.service.history
    assert next(iter(cmd.issued)) >> 12 == SPLIT_FRAMES[0]
    assert next(iter(cmd.returned)) >> 12 == SPLIT_FRAMES[1]
    assert h.split.replies == [rid for rid, _ in reversed(cmd.issued.values())]
    assert len(cmd.written) == size and cmd.finished


class HeadRedirectHarness(Harness):
    """Redirect behind the head load while its address is being prepared."""

    restart = False
    redirected = False

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Keep the load and its consumers older than the redirecting branch."""
        await Timer(1, unit="ns")
        head = self.dut.u_head_mmu
        redirect = (
            not self.redirected
            and int(head.preparing_q.value)
            and int(head.state_q.value) == 6  # HM_SPAN2
        )
        if redirect:
            assert self.bench.state["i_head_tag"] == 0 and head.i_vec_idle.value
            pulses.update(
                i_flush_en=1, i_flush_tag=4, i_vcfg_commit_valid=int(self.restart)
            )
            assert not self.bench.operands[0]
            if self.restart:
                # Re-preparation reads the scalar base a second time.
                self.bench.operands[0].append(10)
            self.redirected = True
        sample = await super().step(pulses)
        if redirect:
            assert not sample["req_valid"] and not sample["comp"]["valid"]
            await Timer(1, unit="ns")
            assert (int(head.state_q.value) == 0) == self.restart
        return sample


@cocotb.test()
async def test_integer_load_across_redirect(dut: Any) -> None:
    """Keep a safe head on a younger redirect, but restart on a configuration change."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for restart in (False, True):
        rng = random.Random(0x51BA)
        mem = initial_memory(rng)
        h = HeadRedirectHarness(dut, rng, mem)
        h.restart = restart
        await h.bench.reset()
        program = [
            Op("vle", vd=4, addr=BASE),
            Op("vmul", vd=8, vs1=4, vs2=4),
            Op("vse", vd=8, addr=BASE + 2048),
        ]
        ref = Reference(h.vlen, mem, lmul=1)
        for op in program:
            ref.run(op)
        await h.run(program, lmul=1)
        assert h.redirected and not h.bench.operands[0]
        check_memory(h, ref)


class StreamHarness(Harness):
    """Record incoming beats and reserved writes across instruction boundaries."""

    def __init__(self, dut: Any, rng: random.Random) -> None:
        """Start with independent memory and an empty issue trace."""
        super().__init__(dut, rng, initial_memory(rng))
        self.feed: list[int] = []
        self.writes: list[int] = []
        self.flush_tail = False
        self.single_element = False

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Drive a short body or flush after retirement with a draining write."""
        if self.single_element:
            pulses["i_vl"] = 1
        if (
            self.flush_tail
            and not self.flushed
            and self.bench.state["i_rob_empty"]
            and not pulses.get("i_commit_valid")
            and int(self.dut.tail_wr.value)
        ):
            pulses.update(i_flush_all=1, i_flush_spec=1)
            self.flushed = True
        return await super().step(pulses)

    def observe(self) -> None:
        """Check write ownership and record the lane schedule."""
        d = self.dut
        unit = d.u_engine.u_int_exec
        if (int(unit.gm_read_q.value) | int(unit.red_read_q.value)) & 2:
            self.feed.append(self.cycle)
        if d.u_engine.aux_we.value:
            r = int(d.u_engine.aux_waddr.value)
            assert int(d.arith_res_wr.value) & (1 << r)
            self.writes.append(r)
        assert not d.o_vxsat_set.value and not d.o_fp_flags_valid.value


class CryptoHarness(StreamHarness):
    """Track launch and return slots independently of instruction retirement."""

    def observe(self) -> None:
        """Check the physical key address, issue class and outstanding writes."""
        d = self.dut
        c = d.u_engine.u_crypto_exec
        if d.push.value and int(d.push_class.value) & 4:
            assert not (int(d.push_stream.value) >> (len(d.push_stream) - 1))
        if c.read_fire.value and c.scalar_key.value:
            key = int(c.insn_q.value) >> 20 & 31
            first = bool(c.first_q.value)
            assert int(c.o_raddr.value) & 31 == (key if first else 0)
            self.note("key_read", first)
        if int(c.valid_q.value) & 1:
            self.feed.append(self.cycle)
        if c.o_we.value:
            r = int(c.o_waddr.value)
            assert int(d.arith_res_wr.value) & (1 << r)
            self.writes.append(self.cycle)
        self.note("handoff", bool(d.pop_crypto_exec.value) and not d.eng_idle.value)
        self.note("bypass", bool(c.launch.value) and bool(int(c.bypass_q[1].value)))
        assert not d.o_vxsat_set.value and not d.o_fp_flags_valid.value


@cocotb.test()
async def test_crypto_handoff(dut: Any) -> None:
    """Check mixed cores, scalar keys, dependent reads, flush and memory order."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for lm in (1, 4):
        traces = []
        for seed in (143, 716):
            h = CryptoHarness(dut, random.Random(seed))
            # Change operand bytes while repeating the same service delays.
            h.rng = random.Random(42)
            await h.bench.reset()
            await h.run(
                [Op("vle", vd=r, addr=BASE + 64 * r) for r in range(0, 32, lm)], lmul=lm
            )
            # Keep the VIQ populated behind a multiply. AES .vs and SHA
            # must not qualify as integer stream replacements.
            ops = [
                Op("vaesem.vs", vd=0, vs2=27),
                Op("vsha2ms", vd=4, vs2=16, vs1=24),
                Op("vghsh", vd=8, vs2=16, vs1=24),
                Op("vsha2cl", vd=12, vs2=16, vs1=24),
            ] * 3
            h.flush_tail = True
            await h.run([Op("vmacc", vd=0, vs2=16, vs1=24), *ops], lmul=lm)
            assert h.flushed and h.events["handoff"]
            assert h.events["key_read"] == 3
            dual_div = 256 if h.vlen >= 256 else 128
            exp_beats = 12 * (lm * h.vlen // dual_div)
            assert len(h.feed) == exp_beats
            if lm == 4:
                assert h.feed == list(range(h.feed[0], h.feed[0] + len(h.feed)))
            assert h.writes == [t + 5 for t in h.feed]
            # Read the preceding destination through vd, vs2 and vs1, plus
            # vaeskf1 WAW+RAW and a broadcast key from a pending group.
            await h.run(
                [
                    Op("vaesem.vs", vd=8, vs2=27),
                    Op("vaeskf1", vd=8, vs2=24),
                    Op("vaesef.vv", vd=8, vs2=24),
                    Op("vghsh", vd=8, vs2=16, vs1=24),
                    Op("vaesem.vv", vd=12, vs2=8),
                    Op("vgmul", vd=8, vs2=12),
                    Op("vsha2cl", vd=12, vs2=8, vs1=24),
                    Op("vsha2ch", vd=8, vs2=12, vs1=24),
                    Op("vsha2ms", vd=16, vs2=12, vs1=8),
                    Op("vaesem.vs", vd=4, vs2=16 + lm - 1),
                    Op("vle", vd=16, addr=BASE + 2048),
                    Op("vadd", vd=12, vs2=12, scalar=1),
                    Op("vmacc", vd=8, vs2=4, vs1=12),
                    *[
                        Op("vse", vd=r, addr=BASE + 4096 + 64 * r)
                        for r in (0, 4, 8, 12, 16)
                    ],
                ],
                lmul=lm,
            )
            if lm == 1 or h.vlen == 256:
                assert h.events["bypass"]
            traces.append(
                ([t - h.feed[0] for t in h.feed], [t - h.feed[0] for t in h.writes])
            )
        assert traces[0] == traces[1], "operand-dependent crypto schedule"

    # Exercise e64 streaming bypass for vclmul/vclmulh and (VLEN>=256) SHA-512,
    # verifying constant-time traces across seeds and speculative flush at tail_wr_q[9].
    def enc_vclmul_vv(vd: int, vs2: int, vs1: int) -> int:
        return 0x32002057 | vs2 << 20 | vs1 << 15 | vd << 7

    def enc_vclmulh_vx(vd: int, vs2: int) -> int:
        return 0x36006057 | vs2 << 20 | 16 << 15 | vd << 7

    def enc_vsha512_ms(vd: int, vs2: int, vs1: int) -> int:
        return 0xB6002077 | vs2 << 20 | vs1 << 15 | vd << 7

    e64_traces = []
    for seed in (311, 887):
        h = CryptoHarness(dut, random.Random(seed))
        b = h.bench
        await b.reset()
        vtype_e64 = make_vtype(64, lmul_code=1)  # m2
        vl_clmul = 4
        prog = [
            (enc_vclmul_vv(8, 16, 20), 0x1234_5678_9ABC_DEF0 ^ seed, vl_clmul, False),
            (enc_vclmulh_vx(12, 8), 0xFEDC_BA98_7654_3210 ^ seed, vl_clmul, False),
            (enc_vclmul_vv(12, 16, 20), 0, vl_clmul, False),  # WAW-only on v12
            (
                enc_vclmul_vv(24, 12, 8),
                0,
                vl_clmul,
                False,
            ),  # RAW on v12 (youngest wins)
        ]
        if h.vlen >= 256:
            prog += [
                (enc_vsha512_ms(8, 16, 24), 0, 4, True),
                (enc_vsha512_ms(0, 8, 24), 0, 4, True),  # wide SHA-512 S=6 bypass
            ]
        b.set_state(i_vtype=vtype_e64, i_vl=vl_clmul, i_vstart=0, i_rob_empty=0)
        for tag, (word, _, _, _) in enumerate(prog):
            await b.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_insn=word,
                i_alloc_is_varith=1,
                i_alloc_vtype=vtype_e64,
            )
        flushed_tail9 = False
        for tag, (_, scalar_v, vl_v, is_opve) in enumerate(prog):
            b.set_state(i_head_tag=tag, i_vl=vl_v, i_rob_empty=0)
            if is_opve:
                for _ in range(16):
                    s = await h.step({})
                    if s["comp"]["valid"]:
                        assert s["comp"]["tag"] == tag
                        break
                else:
                    raise AssertionError("OP-VE head completion timeout")
                await h.step({})
            b.set_state(i_head_tag=tag + 1, i_rob_empty=int(tag == len(prog) - 1))
            s = await h.step(
                dict(i_commit_valid=1, i_commit_tag=tag, i_commit_value=scalar_v)
            )
            assert not s["commit_hold"]
        for _ in range(80):
            pulses: dict[str, int] = {}
            if not flushed_tail9 and int(dut.tail_wr_q[9].value):
                pulses.update(i_flush_all=1, i_flush_spec=1)
                flushed_tail9 = True
            if (await h.step(pulses))["idle"]:
                break
        else:
            raise AssertionError("e64 crypto stream did not drain")
        assert flushed_tail9 and h.events.get("bypass"), h.events
        assert h.writes == [t + 5 for t in h.feed]
        e64_traces.append(
            ([t - h.feed[0] for t in h.feed], [t - h.feed[0] for t in h.writes])
        )
    assert e64_traces[0] == e64_traces[1], "operand-dependent e64 crypto schedule"


@cocotb.test()
async def test_crypto_empty_issue(dut: Any) -> None:
    """Only a real producer delays a later carry-less multiply."""
    Clock(dut.i_clk, 10, unit="ns").start()
    vtype = make_vtype(64)

    def vclmul(vd: int, vs2: int) -> int:
        # vclmul.vv vd, vs2, v20
        return 0x32002057 | vs2 << 20 | 20 << 15 | vd << 7

    program = [
        vclmul(8, 16),  # Empty body
        0xC180F057,  # vsetivli zero, 1, e64, m1, tu, mu
        vclmul(12, 16),
        vclmul(24, 8),  # Reads the untouched v8
        vclmul(28, 12),  # Waits for the write to v12
    ]
    for vl, start in ((0, 0), (1, 1)):
        h = CryptoHarness(dut, random.Random(143))
        b = h.bench
        await b.reset()
        b.set_state(i_vtype=vtype, i_vl=vl, i_vstart=start, i_rob_empty=0)
        for tag, word in enumerate(program):
            await b.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_insn=word,
                i_alloc_is_varith=int(tag != 1),
                i_alloc_is_vcfg=int(tag == 1),
                i_alloc_vtype=vtype,
            )
        for tag in range(len(program)):
            b.set_state(i_head_tag=tag + 1, i_rob_empty=int(tag == len(program) - 1))
            s = await h.step(
                dict(
                    i_commit_valid=1,
                    i_commit_tag=tag,
                    i_vcfg_commit_valid=int(tag == 1),
                )
            )
            assert not s["commit_hold"]
            b.set_state(i_vstart=0)
            if tag == 1:
                b.set_state(i_vl=1)
        for _ in range(32):
            if (await h.step({}))["idle"]:
                break
        else:
            raise AssertionError("crypto stream did not drain")
        assert len(h.feed) == 3 and h.events.get("handoff") == 2
        assert [t - h.feed[0] for t in h.feed] == [0, 2, 4], (vl, start, h.feed)
        assert h.writes == [t + 5 for t in h.feed]

    # Check WAW-only (vclmul and vaeskf1), 3-op WAW+RAW (vaesem -> vaeskf1 -> vaesem),
    # and scalar-key (vaesem.vs) waiting for full tail_wr drain.
    async def run_crypto_spacing(
        sew_bits: int, vl_val: int, words: list[int], is_opve: bool
    ) -> list[int]:
        h = CryptoHarness(dut, random.Random(519))
        b = h.bench
        await b.reset()
        vt = make_vtype(sew_bits)
        b.set_state(i_vtype=vt, i_vl=vl_val, i_vstart=0, i_rob_empty=0)
        for tag, word in enumerate(words):
            await b.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_insn=word,
                i_alloc_is_varith=1,
                i_alloc_vtype=vt,
            )
        if is_opve:
            # Complete all head OP-VE bounds checks first so instructions commit back to back.
            for tag in range(len(words)):
                b.set_state(i_head_tag=tag, i_rob_empty=0)
                for _ in range(16):
                    s = await h.step({})
                    if s["comp"]["valid"]:
                        assert s["comp"]["tag"] == tag
                        break
                else:
                    raise AssertionError("OP-VE head check timeout")
                await h.step({})
                b.set_state(i_head_tag=tag + 1, i_rob_empty=int(tag == len(words) - 1))
                s = await h.step(dict(i_commit_valid=1, i_commit_tag=tag))
                assert not s["commit_hold"]
        else:
            for tag in range(len(words)):
                b.set_state(i_head_tag=tag + 1, i_rob_empty=int(tag == len(words) - 1))
                s = await h.step(dict(i_commit_valid=1, i_commit_tag=tag))
                assert not s["commit_hold"]
        for _ in range(48):
            if (await h.step({}))["idle"]:
                break
        else:
            raise AssertionError("spacing sequence did not drain")
        assert h.writes == [t + 5 for t in h.feed]
        return [t - h.feed[0] for t in h.feed]

    # 1. vclmul WAW-only pair (vl=1): [0, 2] with zero WAW stall.
    assert await run_crypto_spacing(64, 1, [vclmul(12, 16), vclmul(12, 18)], False) == [
        0,
        2,
    ]
    # 2. vclmul m1 full-register WAW-only pair: zero stall across 4-wide (VLEN>=256) / 2-wide (VLEN=128) beats.
    full_cl = len(dut.u_engine.u_crypto_exec.o_wdata) // 64
    cl_beats = full_cl // (4 if full_cl >= 4 else 2)
    expected_full_cl = [0, 2] if cl_beats == 1 else list(range(2 * cl_beats))
    assert (
        await run_crypto_spacing(64, full_cl, [vclmul(12, 16), vclmul(12, 18)], False)
        == expected_full_cl
    )
    # 3. 3-op vclmul WAW+RAW (vl=1 and full 4-lane at VLEN>=256): [0, 2, 6] (bypass 5'b10100).
    assert await run_crypto_spacing(
        64, 1, [vclmul(12, 16), vclmul(12, 18), vclmul(24, 12)], False
    ) == [0, 2, 6]
    if full_cl >= 4:
        assert await run_crypto_spacing(
            64, 4, [vclmul(12, 16), vclmul(12, 18), vclmul(24, 12)], False
        ) == [0, 2, 6]

    # 4. vaeskf1 WAW-only pair, 3-op vaesem -> vaeskf1 -> vaesem ([0, 2, 4], distances two and four),
    # and vaesem.vs scalar-key hazard waiting for full tail_wr drain.
    def enc_vaeskf1(vd: int, vs2: int) -> int:
        return 0x8A00A077 | vs2 << 20 | vd << 7

    def enc_vaesem_vv(vd: int, vs2: int) -> int:
        return 0xA2012077 | vs2 << 20 | vd << 7

    def enc_vaesem_vs(vd: int, vs2: int) -> int:
        return 0xA6012077 | vs2 << 20 | vd << 7

    kf1_feed = await run_crypto_spacing(
        32, 4, [enc_vaeskf1(8, 16), enc_vaeskf1(8, 20)], True
    )
    assert len(kf1_feed) == 2 and kf1_feed[1] < 6, kf1_feed
    key_feed = await run_crypto_spacing(
        32, 4, [enc_vaesem_vv(8, 16), enc_vaesem_vs(12, 8)], True
    )
    assert len(key_feed) == 2 and key_feed[1] >= 10, key_feed

    # Queue vaesem -> vaeskf1 -> vaesem behind a vmacc so all three sit in VIQ together:
    # check the distance-two and distance-four hits together.
    def enc_vghsh_vv(vd: int, vs2: int, vs1: int) -> int:
        return 0xB2002077 | vs2 << 20 | vs1 << 15 | vd << 7

    def enc_vgmul_vv(vd: int, vs2: int) -> int:
        return 0xA208A077 | vs2 << 20 | vd << 7

    def enc_vsha2cl_vv(vd: int, vs2: int, vs1: int) -> int:
        return 0xBE002077 | vs2 << 20 | vs1 << 15 | vd << 7

    def enc_vsha2ch_vv(vd: int, vs2: int, vs1: int) -> int:
        return 0xBA002077 | vs2 << 20 | vs1 << 15 | vd << 7

    def enc_vsha2ms_vv(vd: int, vs2: int, vs1: int) -> int:
        return 0xB6002077 | vs2 << 20 | vs1 << 15 | vd << 7

    ghash_operands: list[int] = []

    async def run_queued_opve(
        words_after_vmacc: list[int],
        *,
        vl_val: int = 4,
        vl_vals: list[int] | None = None,
        lmul_code: int = 0,
        seed: int | None = None,
        expect_byp: tuple[int, int] | None = None,
        expect_byp_hi: tuple[int, int] | None = None,
    ) -> tuple[list[int], bool]:
        hq = CryptoHarness(dut, random.Random(733 if seed is None else seed))
        bq = hq.bench
        await bq.reset()
        if seed is not None:
            # Load the operands into the reset-free VRF with identical service delays.
            hq.rng = random.Random(42)
            await hq.run(
                [Op("vle", vd=r, addr=BASE + 64 * r) for r in (8, 12, 16, 20, 24)]
            )
        vt32 = make_vtype(32, lmul_code=lmul_code)
        bq.set_state(i_vtype=vt32, i_vl=vl_val, i_vstart=0, i_rob_empty=0)
        prefix = (
            [enc_vmacc_vv(4, 16, 20), enc_vmacc_vv(4, 4, 20)]
            if vl_vals is not None
            else [enc_vmacc_vv(4, 16, 20)]
        )
        n_pre = len(prefix)
        all_words = [*prefix, *words_after_vmacc]
        for tag, word in enumerate(all_words):
            await bq.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_insn=word,
                i_alloc_is_varith=1,
                i_alloc_vtype=vt32,
            )
        for tag in range(len(all_words)):
            op_vl = (
                vl_vals[tag - n_pre]
                if (tag >= n_pre and vl_vals is not None)
                else vl_val
            )
            bq.set_state(i_head_tag=tag, i_vl=op_vl, i_rob_empty=0)
            if tag >= n_pre:
                for _ in range(16):
                    s = await hq.step({})
                    if s["comp"]["valid"]:
                        assert s["comp"]["tag"] == tag
                        break
                else:
                    raise AssertionError("queued OP-VE head check timeout")
                await hq.step({})
            bq.set_state(
                i_head_tag=tag if vl_vals is not None else tag + 1,
                i_vl=op_vl,
                i_rob_empty=int(tag == len(all_words) - 1),
            )
            s = await hq.step(dict(i_commit_valid=1, i_commit_tag=tag))
            assert not s["commit_hold"]
        cq = dut.u_engine.u_crypto_exec
        saw = False
        for _ in range(96):
            s = await hq.step({})
            if seed is not None and cq.ghash_launch.value:
                # The first read uses vs2 = v16, with both 128-bit groups active.
                assert int(cq.active.value) == 0b1111
                ghash_operands.append(int(cq.i_rdata.value) & ((1 << 256) - 1))
            if expect_byp is not None and int(cq.launch.value):
                port, pat = expect_byp
                # Bits 6 and 5 are the AES taps at distances two and three.
                hits = (int(cq.bypass_q[1].value) >> (5 * port)) & 31
                hits |= ((int(cq.aes_now_q[1].value) >> (2 * port)) & 1) << 6
                hits |= ((int(cq.aes_hit_q[1].value) >> (2 * port)) & 1) << 5
                if hits == pat:
                    if expect_byp_hi is None:
                        saw = True
                    else:
                        hi_port, hi_pat = expect_byp_hi
                        hi = (int(cq.bypass_hi_q[1].value) >> (5 * hi_port)) & 31
                        hi |= (
                            (int(cq.aes_now_q[1].value) >> (2 * hi_port + 1)) & 1
                        ) << 6
                        hi |= (
                            (int(cq.aes_hit_q[1].value) >> (2 * hi_port + 1)) & 1
                        ) << 5
                        if hi == hi_pat:
                            saw = True
            if s["idle"]:
                break
        else:
            raise AssertionError("queued OP-VE sequence did not drain")
        assert hq.writes == [t + 5 for t in hq.feed]
        return [t - hq.feed[0] for t in hq.feed], saw

    # The youngest write supplies the low half in each chain.
    for middle in (enc_vaeskf1(8, 20), enc_vaesem_vv(8, 20), enc_vaeskf1(8, 8)):
        feed, saw = await run_queued_opve(
            [enc_vaesem_vv(8, 16), middle, enc_vaesem_vv(8, 24)],
            expect_byp=(2, 0b1010000),
        )
        assert feed == [0, 2, 4] and saw, (middle, feed, saw)

    # AES producers supply all e32 consumers at S=2. GHASH and SHA use S=4.
    vlen_crypto = len(dut.u_engine.u_crypto_exec.o_wdata)
    feed_vs_vd, _ = await run_queued_opve([enc_vaesem_vs(8, 16), enc_vaesem_vs(8, 20)])
    assert feed_vs_vd == [0, 2], feed_vs_vd
    feed_aes_gh, _ = await run_queued_opve(
        [enc_vaesem_vv(8, 16), enc_vghsh_vv(12, 8, 24)]
    )
    assert feed_aes_gh == [0, 2], feed_aes_gh
    feed_gh_aes, _ = await run_queued_opve(
        [enc_vghsh_vv(8, 16, 20), enc_vaesem_vv(12, 8)]
    )
    assert feed_gh_aes == [0, 4], feed_gh_aes
    feed_gh_waw, saw_gh_waw = await run_queued_opve(
        [enc_vghsh_vv(8, 16, 20), enc_vaeskf1(8, 20), enc_vghsh_vv(8, 24, 28)],
        expect_byp=(2, 0b1010000),
    )
    assert feed_gh_waw == [0, 2, 4], feed_gh_waw
    assert saw_gh_waw, "expected two matching writers on vghsh WAW+RAW"
    feed_sha_sha, _ = await run_queued_opve(
        [enc_vsha2cl_vv(8, 16, 20), enc_vsha2ch_vv(12, 8, 24)]
    )
    assert feed_sha_sha == [0, 4], feed_sha_sha
    feed_sha_aes, _ = await run_queued_opve(
        [enc_vsha2cl_vv(8, 16, 20), enc_vaesem_vv(12, 8)]
    )
    assert feed_sha_aes == [0, 4], feed_sha_aes
    # Both handoffs use the earliest tap. The SHA result must reach GHASH
    # through vs1 before AES reads the GHASH destination through vs2.
    feed_mixed, sha_hit = await run_queued_opve(
        [enc_vsha2ch_vv(8, 16, 20), enc_vghsh_vv(12, 16, 8), enc_vaesem_vv(24, 12)],
        expect_byp=(1, 0b10000),
    )
    assert feed_mixed == [0, 4, 8] and sha_hit, feed_mixed
    feed_rounds, saw_rounds = await run_queued_opve(
        [
            enc_vsha2cl_vv(8, 16, 20),
            enc_vsha2ch_vv(16, 8, 20),
            enc_vsha2cl_vv(8, 16, 24),
        ],
        vl_val=min(8, vlen_crypto // 32),
        expect_byp=(2, 0b00001),
        expect_byp_hi=(0, 0b10000) if vlen_crypto >= 256 else None,
    )
    assert feed_rounds == [0, 4, 8] and saw_rounds, feed_rounds
    if vlen_crypto >= 256:
        feed_aes_aes_dual, _ = await run_queued_opve(
            [enc_vaesem_vv(8, 16), enc_vaesem_vv(12, 8)], vl_val=8
        )
        assert feed_aes_aes_dual == [0, 2], feed_aes_aes_dual
        feed_aes_sha_dual, _ = await run_queued_opve(
            [enc_vaesem_vv(8, 16), enc_vsha2cl_vv(12, 8, 24)], vl_val=8
        )
        assert feed_aes_sha_dual == [0, 2], feed_aes_sha_dual
        feed_aes_gh_dual, _ = await run_queued_opve(
            [enc_vaesem_vv(8, 16), enc_vghsh_vv(12, 8, 24)], vl_val=8
        )
        assert feed_aes_gh_dual == [0, 2], feed_aes_gh_dual
        feed_gh_gh_dual, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vghsh_vv(12, 8, 24)], vl_val=8
        )
        assert feed_gh_gh_dual == [0, 4], feed_gh_gh_dual
        # Direct S=4 handoff from GHASH and GMUL to AES, KF1, and SHA-256 across all ports.
        for prod_insn in (enc_vghsh_vv(8, 16, 20), enc_vgmul_vv(8, 16)):
            for cons_insn, exp_port in (
                (enc_vaesem_vv(12, 8), 0),  # AES vs2
                (enc_vaesem_vv(8, 24), 2),  # AES vd
                (enc_vaesem_vs(8, 24), 2),  # AES .vs disjoint key, RAW on vd
                (enc_vaeskf1(12, 8), 0),  # KF1 vs2
                (enc_vsha2cl_vv(12, 8, 24), 0),  # SHA-256 CL vs2
                (enc_vsha2ch_vv(12, 24, 8), 1),  # SHA-256 CH vs1
                (enc_vsha2ms_vv(12, 8, 24), 0),  # SHA-256 MS vs2
                (enc_vsha2cl_vv(8, 16, 24), 2),  # SHA-256 CL vd
            ):
                feed_s4, saw_s4 = await run_queued_opve(
                    [prod_insn, cons_insn],
                    vl_val=8,
                    expect_byp=(exp_port, 0b10000),
                    expect_byp_hi=(exp_port, 0b10000),
                )
                assert feed_s4 == [0, 4], (hex(prod_insn), hex(cons_insn), feed_s4)
                assert saw_s4, (hex(prod_insn), hex(cons_insn))
        # Broadcast key aliasing GHASH vd (both base v8 and interior m2 reg v9) must drain.
        feed_gh_key_base, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vs(12, 8)], vl_val=8
        )
        assert len(feed_gh_key_base) == 2 and feed_gh_key_base[1] >= 10, (
            feed_gh_key_base
        )
        vl_int = 2 * (vlen_crypto // 32)
        b1_int = vl_int // 8
        feed_gh_key_int, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vs(12, 9)],
            vl_val=vl_int,
            lmul_code=1,
        )
        assert feed_gh_key_int[b1_int] - feed_gh_key_int[0] >= b1_int + 9, (
            feed_gh_key_int
        )
        # Mixed-vl pairs (4,8), (8,4), and (12,16) (m2 at VLEN=256 / m1 both 256b slices at VLEN=512).
        feed_4_8, saw_4_8 = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vv(12, 8)],
            vl_val=8,
            vl_vals=[4, 8],
            expect_byp=(0, 0b10000),
            expect_byp_hi=(0, 0b00000),
        )
        assert feed_4_8 == [0, 4] and saw_4_8, (feed_4_8, saw_4_8)
        feed_8_4, saw_8_4 = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vsha2cl_vv(12, 8, 24)],
            vl_val=8,
            vl_vals=[8, 4],
            expect_byp=(0, 0b10000),
            expect_byp_hi=(0, 0b10000),
        )
        assert feed_8_4 == [0, 4] and saw_8_4, (feed_8_4, saw_8_4)
        lm_16 = 0 if vlen_crypto >= 512 else 1
        feed_12_16, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vv(12, 8)],
            vl_val=16,
            vl_vals=[12, 16],
            lmul_code=lm_16,
        )
        assert feed_12_16 == [0, 1, 4, 5], feed_12_16
        # The low half sees both writers, the high half only GHASH.
        for p3_insn in (enc_vaesem_vv(12, 8), enc_vsha2cl_vv(12, 8, 24)):
            feed_3op, saw_3op = await run_queued_opve(
                [enc_vghsh_vv(8, 16, 20), enc_vaeskf1(8, 24), p3_insn],
                vl_val=8,
                vl_vals=[8, 4, 8],
                expect_byp=(0, 0b1010000),
                expect_byp_hi=(0, 0b10000),
            )
            assert feed_3op == [0, 2, 4] and saw_3op, (hex(p3_insn), feed_3op, saw_3op)
        # Alternating dependent GHASH -> AES -> GHASH -> AES train:
        # 4-op m1 (vl=8) runs at [0, 4, 6, 10]; 4-op m4 (vl=32, B=4) has zero read bubbles.
        feed_alt_m1, _ = await run_queued_opve(
            [
                enc_vghsh_vv(8, 16, 20),
                enc_vaesem_vv(12, 8),
                enc_vghsh_vv(8, 12, 20),
                enc_vaesem_vv(12, 8),
            ],
            vl_val=8,
        )
        assert feed_alt_m1 == [0, 4, 6, 10], feed_alt_m1
        feed_alt_m4, _ = await run_queued_opve(
            [
                enc_vghsh_vv(8, 16, 20),
                enc_vaesem_vv(12, 8),
                enc_vghsh_vv(8, 12, 20),
                enc_vaesem_vv(12, 8),
            ],
            vl_val=32,
            lmul_code=2 if vlen_crypto == 256 else 1,
        )
        assert feed_alt_m4 == list(range(16)), feed_alt_m4
        # Zvkt fixed-control differing-data timing check on GHASH -> AES -> SHA.
        feed_ct0, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vv(12, 8), enc_vsha2cl_vv(24, 12, 8)],
            vl_val=8,
            seed=101,
        )
        feed_ct1, _ = await run_queued_opve(
            [enc_vghsh_vv(8, 16, 20), enc_vaesem_vv(12, 8), enc_vsha2cl_vv(24, 12, 8)],
            vl_val=8,
            seed=909,
        )
        assert len(ghash_operands) == 2 and ghash_operands[0] != ghash_operands[1]
        assert feed_ct0 == [0, 4, 6] and feed_ct0 == feed_ct1, (feed_ct0, feed_ct1)


@cocotb.test()
async def test_continuous_integer_issue(dut: Any) -> None:
    """Stream independent destinations through retirement, then flush and store."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for lm in (1, 4):
        h = StreamHarness(dut, random.Random(0xA17 + lm))
        await h.bench.reset()
        await h.run(
            [Op("vmv", vd=r, scalar=0xA5A5A5A5 + r) for r in range(0, 32, lm)],
            lmul=lm,
        )
        products = [Op("vmacc", vd=r, vs1=4, vs2=8) for r in range(12, 32, lm)]
        reductions = [
            Op(kind, vd=r, vs1=4, vs2=8)
            for r, kind in enumerate(("vredsum", "vwredsum") * 3, 12)
        ]
        h.flush_tail = True
        await h.run(products + reductions, lmul=lm)
        assert h.flushed
        beats = h.vlen // (64 * int(dut.u_engine.u_int_exec.MUL_LANES.value))
        red_beats = max(1, h.vlen // 256)
        prod_beats = len(products) * lm * beats
        expected = prod_beats + len(reductions) * lm * red_beats
        assert len(h.feed) == expected, (lm, h.feed)
        if lm * beats >= 2:
            assert h.feed[:prod_beats] == list(
                range(h.feed[0], h.feed[0] + prod_beats)
            ), h.feed
        else:
            assert all(
                a < b for a, b in zip(h.feed[:prod_beats], h.feed[1:prod_beats])
            ), h.feed
        if lm == 4:
            assert h.feed == list(range(h.feed[0], h.feed[0] + expected)), h.feed
        else:
            # The first reduction waits for a free write clock after the MAC.
            # A single-beat reduction then leaves one issue clock between
            # instructions. At VLEN 512 the two read beats can hand off.
            transition = {128: 4, 256: 3, 512: 2}[h.vlen]
            first_reduction = h.feed[prod_beats - 1] + transition
            assert h.feed[prod_beats:] == [
                first_reduction + 2 * i + beat
                for i in range(len(reductions))
                for beat in range(red_beats)
            ], h.feed
        assert h.writes == [r for r in range(12, 32) for _ in range(beats)] + [
            op.vd for op in reductions
        ]
        await h.run(
            [
                Op("vse", vd=r, addr=BASE + r * stride(h.vlen))
                for r in range(12, 32, lm)
            ],
            lmul=lm,
        )


@cocotb.test()
async def test_one_beat_reduction_after_product(dut: Any) -> None:
    """Separate returns when a single-element reduction follows a product."""
    Clock(dut.i_clk, 10, unit="ns").start()
    h = StreamHarness(dut, random.Random(0x51A))
    await h.bench.reset()
    # Only element zero is nonzero, so the reference's full-width multiply
    # and masked reduction give exactly the one-element architectural state.
    regs = (0, 1, 2, 3, 4, 5)
    for r in regs:
        addr = BASE + r * stride(h.vlen)
        for i in range(stride(h.vlen)):
            h.ref.mem[addr + i] = h.mem[addr + i] = r + 1 if i == 0 else 0
    await h.run([Op("vle", vd=r, addr=BASE + r * stride(h.vlen)) for r in regs])
    h.single_element = True
    await h.run(
        [
            Op("vmacc", vd=3, vs1=1, vs2=2),
            Op("vredsum", vd=4, vs1=1, vs2=2),
            Op("vmacc", vd=5, vs1=1, vs2=2),
            Op("vwredsum", vd=4, vs1=3, vs2=2),
        ]
    )
    assert len(h.feed) == 4 and h.writes == [3, 4, 5, 4]
    h.single_element = False
    await h.run([Op("vse", vd=r, addr=BASE + 4096 + r * stride(h.vlen)) for r in regs])


@cocotb.test()
async def test_integer_stream_dependencies(dut: Any) -> None:
    """Exercise old vd, mask and seed hazards with several live writebacks."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for lm in (1, 4):
        h = StreamHarness(dut, random.Random(0xB17 + lm))
        await h.bench.reset()
        await h.run(
            [Op("vle", vd=r, addr=BASE + r * stride(h.vlen)) for r in range(0, 32, lm)],
            lmul=lm,
        )
        dot = Op("vdot4a", vd=12, vs1=4, vs2=8)
        h.flush_tail = True
        await h.run([dot] * 4, lmul=lm)
        assert h.flushed
        beats = h.vlen // (64 * int(dut.u_engine.u_int_exec.MUL_LANES.value))
        if lm == 4 and h.vlen >= 256:
            assert h.feed[-1] - h.feed[0] + 1 == 4 * lm * beats, h.feed
        h.feed.clear()
        mac = Op("vmacc", vd=12, vs1=4, vs2=8)
        await h.run([mac] * 4, lmul=lm)
        if lm == 4 and h.vlen >= 256:
            assert h.feed[-1] - h.feed[0] + 1 == 4 * lm * beats, h.feed
        await h.run(
            [
                Op("vmul", vd=0, vs1=4, vs2=8),
                dot,
                Op("vdot4a", vd=16, vs1=8, vs2=12),
                Op("vmacc", vd=12, vs1=16, vs2=8),
                Op("vmul", vd=16, vs1=8, vs2=12),
                Op("vredsum", vd=20, vs1=4, vs2=8),
                Op("vmacc", vd=16, vs1=8, vs2=12),
                Op("vwredsum", vd=24, vs1=20, vs2=4),
                Op("vmul", vd=28, vs1=4, vs2=16),
                Op("vwmul", vd=16, vs1=4, vs2=8),
                Op("vwmacc", vd=16, vs1=4, vs2=8),
                Op("vwmacc", vd=16, vs1=4, vs2=8),
                Op("vle", vd=4, addr=BASE + 4096),
                Op("vse", vd=16, addr=BASE + 6144),
                Op("vse", vd=16 + lm, addr=BASE + 6656),
                Op("vmacc", vd=8, vs1=4, vs2=16),
                *(
                    Op("vse", vd=r, addr=BASE + r * stride(h.vlen))
                    for r in range(0, 32, lm)
                ),
            ],
            lmul=lm,
        )


@cocotb.test()
async def test_auxiliary_arithmetic_beside_memory(dut: Any) -> None:
    """Independent multiply-adds run beside loads; dependent ones wait for the data."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [
        Op("vmv", vd=1, scalar=3),
        Op("vmv", vd=2, scalar=5),
        Op("vmv", vd=6, scalar=7),
        *(Op("vmv", vd=8 + k, scalar=0) for k in range(6)),
    ]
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
async def test_single_arithmetic_drain(dut: Any) -> None:
    """A lone broadcast must finish even if the unit was idle at commit."""
    Clock(dut.i_clk, 10, unit="ns").start()
    h = Harness(dut, random.Random(17), {})
    await h.bench.reset()
    await h.run([Op("vmv", vd=1, scalar=0x1122_3344)])
    value = await h.bench.run_vtox_expect(enc_vmv_xs(1), sew=32, vl=1)
    assert value == 0x1122_3344


@cocotb.test()
async def test_load_overwrites_packed_source(dut: Any) -> None:
    """A load into the last source registers waits for the final packed beat."""
    r = stride(len(dut.u_engine.o_xr_data))
    program = [Op("vle", vd=v, addr=BASE + v * r) for v in (0, 8, 16)]
    for k in range(4):
        out = BASE + 4096 + 16 * k * r
        program += [
            Op("vadc", vd=24, vs2=8, vs1=16),
            Op("vle", vd=22, addr=BASE + 2048 + 4 * k * r, e8=True),
            Op("vse", vd=24, addr=out),
            Op("vsext", vd=24, vs2=16),
            Op("vle", vd=18, addr=BASE + 2048 + (4 * k + 2) * r, e8=True),
            Op("vse", vd=24, addr=out + 8 * r),
        ]
    await check_program(dut, 0x2A4, program, lmul=8, response_delay=0)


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


class DrainTogetherHarness(Harness):
    """Line up both completion requests, with the store in context zero.

    An older store keeps the posted-store record busy, so this one stays in its
    context. Both contexts ask for completion together. The store wins
    the first cycle and the load follows one cycle later.
    """

    def __init__(
        self, dut: Any, mem: dict[int, int], record: set[int], store: set[int]
    ) -> None:
        """Take the sectors of the store in the record and of the other one."""
        super().__init__(dut, random.Random(0xFA57), mem)
        self.response_delay = 0
        self.record = record
        self.store = store
        self.address: dict[int, int] = {}
        self.fast_turn = vector_option(dut, "FAST_TURN")
        self.first_load: int | None = None
        self.last_beat = False
        self.last_write: int | None = None
        self.issued: int | None = None
        # The first command after the last write: its cycle and the live contexts
        self.accepted: tuple[int, int] | None = None

    def accept(self, req: tuple[int, int, int, int, int] | None) -> None:
        """Remember the sector of each outstanding identity."""
        super().accept(req)
        if req is not None:
            self.address[req[0]] = req[1]

    def respond(self) -> dict[str, int]:
        """Hold the older store's replies, and the other one's last until it is due."""
        hold = self.record if self.issued is None else set()
        # Allow the following command to arrive before the fast completion.
        if self.fast_turn and self.last_write is None:
            loads = {self.address[p["id"]] for p in self.pending}
            loads -= self.record | self.store
            if loads and self.first_load is None:
                self.first_load = self.cycle
            if self.first_load is not None and self.cycle < self.first_load + 3:
                hold = hold | loads
        left = [p for p in self.pending if self.address[p["id"]] in self.store]
        # An ack clears the store identity at the next edge. In fast
        # mode the load asks to complete on its write edge, so answer
        # while its last beat is still in the aligner.
        finish = self.final_load_beat() if self.fast_turn else self.last_beat
        if len(left) == 1 and not finish:
            hold = hold | self.store
        for reply in self.pending:
            if self.address[reply["id"]] not in hold:
                self.pending.remove(reply)
                return {
                    "i_lc_resp_valid": 1,
                    "i_lc_resp_id": reply["id"],
                    "i_lc_resp_data": reply["data"],
                }
        return {}

    def final_load_beat(self) -> bool:
        """One active load identity and its final beat in the aligner."""
        u = self.dut.u_vmu
        loads = int(u.buf_valid_q.value) & ~int(u.buf_store_q.value)
        return (
            int(u.ctx_live_q.value) == 3
            and bool(int(u.rec_valid_q.value))
            and bool(int(u.wb_last_beat.value))
            and loads.bit_count() == 1
        )

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Let the aligner settle before choosing the next response."""
        sample = await super().step(pulses)
        await Timer(1, unit="ns")
        return sample

    def observe(self) -> None:
        """Find the load's last beat and write, and the issue that waits for it."""
        u = self.dut.u_vmu
        if self.last_beat:
            assert int(self.dut.vmu_xw_en.value)
            self.last_write = self.cycle
        elif self.last_write is not None and self.issued is None:
            if int(self.dut.pop.value):
                self.issued = self.cycle
            if self.accepted is None and int(self.dut.vmu_accept.value):
                self.accepted = self.cycle, int(u.ctx_live_q.value)
        self.last_beat = self.final_load_beat()
        self.note("completion_collision", int(u.ctx_can_retire.value) == 3)


async def load_beside_store(dut: Any, program: list[Op]) -> DrainTogetherHarness:
    """Run behind a load of v6 that competes with a store for completion."""
    vlen = len(dut.u_engine.o_xr_data)
    first, second = BASE + 4096, BASE + 4352
    offsets = range(0, stride(vlen), 32)
    Clock(dut.i_clk, 10, unit="ns").start()
    h = DrainTogetherHarness(
        dut,
        initial_memory(random.Random(0xFA58)),
        {first + b for b in offsets},
        {second + b for b in offsets},
    )
    await h.bench.reset()
    await h.run(
        [
            Op("vmv", vd=2, scalar=0x1111),
            Op("vmv", vd=4, scalar=0x2222),
            Op("vse", vd=2, addr=first),
            Op("vse", vd=4, addr=second),
            Op("vle", vd=6, addr=BASE),
            *program,
        ]
    )
    check_memory(h, h.ref)
    assert h.events.get("completion_collision", 0) == 1, h.events
    return h


@cocotb.test()
async def test_load_reuses_released_register(dut: Any) -> None:
    """A load may start before an older load of the same register completes."""
    h = await load_beside_store(
        dut,
        [
            Op("vle", vd=6, addr=BASE + 256),
            Op("vadd", vd=8, vs2=6, scalar=5),
            Op("vse", vd=8, addr=BASE + 4608),
        ],
    )
    # With FAST_TURN the second load takes the store's context in its done
    # cycle, while the first load is still live in context 1. Without it, the
    # second load starts only after both contexts have left the live state.
    assert h.last_write is not None and h.accepted is not None
    cycle, live = h.accepted
    if vector_option(dut, "FAST_TURN"):
        assert (cycle - h.last_write, live) == (1, 0b10), (h.last_write, h.accepted)
    else:
        assert cycle - h.last_write > 2 and live == 0, (h.last_write, h.accepted)


@cocotb.test()
async def test_load_drains_with_store(dut: Any) -> None:
    """A load beside a store that completes first frees its registers on time."""
    h = await load_beside_store(
        dut,
        [Op("vadd", vd=8, vs2=6, scalar=5), Op("vse", vd=8, addr=BASE + 4608)],
    )
    # Without FAST_TURN the add waits for the load's completion, which here
    # follows the store's. With it, the add issues right after the last write.
    assert h.last_write is not None and h.issued is not None
    wait = 1 if vector_option(dut, "FAST_TURN") else 3
    assert h.issued - h.last_write == wait, (h.last_write, h.issued)


@cocotb.test()
@cocotb.parametrize(lmul=[1, 2])
async def test_early_load_write_order(dut: Any, lmul: int) -> None:
    """A younger load into the same registers may be answered first but writes last."""
    vlen = len(dut.u_engine.o_xr_data)
    span = lmul * stride(vlen)
    program = []
    for k in range(14):
        program += [
            Op("vle", vd=4, addr=BASE + 2 * k * span),
            Op("vle", vd=4, addr=BASE + (2 * k + 1) * span),
            Op("vse", vd=4, addr=BASE + 4096 + k * span),
        ]
    # At VLEN 128 even LMUL 2 fits in one sector. Random delays can
    # let all 14 older loads finish before their younger replies. Hold
    # the first sector back and keep random service for the remaining IDs.
    events = await check_program(
        dut, 0x3E1 + 16 * lmul + vlen, program, lmul=lmul, first_reply_delay=128
    )
    dut._log.info(f"VLEN={vlen} LMUL={lmul} overlap events {events}")
    answered = events.get("younger_load_answered_first", 0)
    assert bool(answered) == vector_option(dut, "EARLY_LOAD"), events


@cocotb.test()
async def test_group_issues_beside_waiting_load(dut: Any) -> None:
    """A disjoint add issues while a third load waits. Its consumer sees the loaded bytes."""
    r = stride(len(dut.u_engine.o_xr_data))
    program = [
        Op("vmv", vd=8, scalar=31),
        Op("vle", vd=1, addr=BASE),
        Op("vle", vd=2, addr=BASE + r),
        Op("vle", vd=3, addr=BASE + 2 * r),
        Op("vadd", vd=8, vs2=8, scalar=9),
        Op("vadd", vd=9, vs2=3, scalar=7),
        Op("vse", vd=8, addr=BASE + 4096),
        Op("vse", vd=9, addr=BASE + 4096 + r),
    ]
    events = await check_program(dut, 0x2C7, program, response_delay=180)
    assert events.get("group_beside_waiting_descriptor", 0) > 0, events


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
        Op("vse", vd=2, addr=BASE + 7168),  # preserve the observed version
        Op("vse", vd=2, addr=BASE + 6144),
        Op("vse", vd=1, addr=BASE + 6144),
    ]
    events = await check_program(dut, 0x2C2 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")
    assert events.get("memory_beside_posted_store", 0) > 0, events
    assert events.get("forwarded_store", 0) > 0, events
    assert events.get("store_in_record", 0) > 0, events


@cocotb.test()
async def test_whole_move_memory_order(dut: Any) -> None:
    """LMUL=1 loads and stores alias the last of eight reserved registers."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    program = [
        *(Op("vmv", vd=k, scalar=k) for k in range(8, 16)),
        Op("vle", vd=15, addr=BASE),
        Op("vmv8r", vd=16, vs2=8),
        Op("vadd", vd=7, vs2=23, scalar=13),
        Op("vmv8r", vd=24, vs2=16),
        Op("vse", vd=31, addr=BASE + 4096),
        Op("vle", vd=23, addr=BASE + r),
        Op("vmv8r", vd=24, vs2=16),
        Op("vse", vd=7, addr=BASE + 4096 + r),
        *(Op("vse", vd=24 + k, addr=BASE + 4096 + (2 + k) * r) for k in range(8)),
    ]
    await check_program(dut, 0x8F + vlen, program, response_delay=35)


@cocotb.test()
async def test_mixed_width_memory_order(dut: Any) -> None:
    """Chain eight wide registers and two writes per narrow destination."""
    vlen = len(dut.u_engine.o_xr_data)
    r = 4 * stride(vlen)
    program = [
        Op("vle", vd=8, addr=BASE),
        Op("vle", vd=12, addr=BASE + r),
        Op("vwaddu", vd=16, vs2=8, vs1=12),
        Op("vnsrl", vd=24, vs2=16),
        Op("vadd", vd=28, vs2=24, scalar=13),
        Op("vse", vd=20, addr=BASE + 4096),
        Op("vle", vd=20, addr=BASE + 2 * r),
        Op("vnsrl", vd=16, vs2=16),
        Op("vse", vd=16, addr=BASE + 4096 + r),
        Op("vse", vd=24, addr=BASE + 4096 + 2 * r),
        Op("vse", vd=28, addr=BASE + 4096 + 3 * r),
    ]
    await check_program(dut, 0x52 + vlen, program, lmul=4, response_delay=35)


@cocotb.test()
async def test_register_hazards_through_memory(dut: Any) -> None:
    """Loads, stores and arithmetic on shared registers keep program order."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    rng = random.Random(77 + vlen)
    program = [Op("vmv", vd=v, scalar=v * 11) for v in range(1, 6)]
    program.append(Op("vmv", vd=0, scalar=0xAD79))
    for k in range(40):
        kind = rng.choice(
            [
                "vle",
                "vleff",
                "vlse",
                "vse",
                "vadd",
                "vmacc",
                "vmv",
                "vredsum",
                "vwredsum",
                "viota",
            ]
        )
        vd = rng.randrange(1, 6)
        if kind in ("vle", "vleff", "vlse", "vse"):
            program.append(Op(kind, vd=vd, addr=BASE + rng.randrange(8) * r))
        elif kind == "viota":
            program.append(Op(kind, vd=vd, vs2=vd % 5 + 1))
        elif kind in ("vmacc", "vredsum", "vwredsum"):
            program.append(
                Op(kind, vd=vd, vs1=rng.randrange(1, 6), vs2=rng.randrange(1, 6))
            )
        else:
            program.append(
                Op(kind, vd=vd, vs2=rng.randrange(1, 6), scalar=rng.randrange(1 << 32))
            )
    program += [Op("vse", vd=v, addr=BASE + 4096 + v * r) for v in range(6)]
    events = await check_program(dut, 0x51 + vlen, program)
    dut._log.info(f"VLEN={vlen} overlap events {events}")


@dataclass(frozen=True)
class FpDivide(Op):
    """An unmasked e32 divide for exception and mixed-return tests."""

    def insn(self) -> int:
        """Encode vfdiv.vv vd, vs2, vs1."""
        return (
            (0x20 << 26)
            | (1 << 25)
            | (self.vs2 << 20)
            | (self.vs1 << 15)
            | (1 << 12)
            | (self.vd << 7)
            | 0x57
        )


def two_memory_commands(dut: Any) -> bool:
    """Both contexts live, or one context and a store in the posted-store record."""
    live = int(dut.u_vmu.ctx_live_q.value)
    return live == 3 or (live != 0 and bool(int(dut.u_vmu.rec_valid_q.value)))


class CsrMemoryHarness(Harness):
    """Hold two memory contexts through FP completion and a full flush."""

    def __init__(self, dut: Any, mem: dict[int, int]) -> None:
        """Use a fixed service schedule with delayed memory acknowledgements."""
        super().__init__(dut, random.Random(0xC52), mem)
        self.fp_retired = False
        self.flags_seen = 0
        self.flushed = False
        self.two_context_flags = False
        self.pending_released = False

    def respond(self) -> dict[str, int]:
        """Release memory only after the FP flag publication has been observed."""
        return super().respond() if self.flags_seen else {}

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Check CSR ownership before each edge, including the flush edge."""
        dut = self.dut
        # The last instruction is already retired; this flush must preserve
        # its CSR effect and both retired memory contexts.
        if (
            self.bench.state["i_rob_empty"]
            and int(dut.non_grp_busy_q.value)
            and two_memory_commands(dut)
            and not self.flushed
        ):
            pulses = {**pulses, "i_flush_all": 1, "i_flush_spec": 1}
            self.flushed = True
        if pulses.get("i_commit_valid") and pulses.get("i_commit_tag") == 5:
            self.fp_retired = True

        # Harness.step samples before the edge. Observe CSR outputs at that
        # same point so a last-cycle flag pulse cannot escape its reservation.
        async def observe() -> None:
            await FallingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            pending = int(dut.o_csr_pending.value)
            valid = int(dut.o_fp_flags_valid.value)
            assert not (pending & 1), "non-saturating work reserved vxsat"
            if self.fp_retired and not self.flags_seen:
                assert pending & 2, "FP CSR ownership disappeared before its flags"
            if valid:
                assert pending & 2, "flags published without FP CSR ownership"
                assert int(dut.o_fp_flags.value) == 8, "expected divide-by-zero only"
                self.flags_seen += 1
                self.two_context_flags |= two_memory_commands(dut)
            if self.flags_seen and not pending:
                self.pending_released = True

        observer = cocotb.start_soon(observe())
        sample = await super().step(pulses)
        await observer
        return sample


@cocotb.test()
async def test_fp_csr_pending_with_posted_store_and_two_contexts(dut: Any) -> None:
    """A flushed retired divide keeps CSR ownership while a captured store drains."""
    Clock(dut.i_clk, 10, unit="ns").start()
    h = CsrMemoryHarness(dut, initial_memory(random.Random(0xC52)))
    await h.bench.reset()
    await h.run(
        [
            Op("vmv", vd=1, scalar=0x11223344),
            Op("vmv", vd=2, scalar=0x3F800000),
            Op("vmv", vd=3, scalar=0),
            Op("vse", vd=1, addr=BASE + 4096),
            Op("vle", vd=4, addr=BASE),
            FpDivide("vfdiv", vd=1, vs2=2, vs1=3),
        ]
    )
    assert h.flushed and h.two_context_flags and h.pending_released
    assert h.flags_seen == 1
    before = bytes(h.mem[BASE + 4096 + b] for b in range(h.vlen // 8))
    assert before == bytes.fromhex("44332211") * (h.vlen // 32), (
        "posted store captured overwritten FP data"
    )
    # Read back the FP destination through a subsequent store. It must contain
    # infinity even though the earlier store of the same register was posted.
    await h.run([Op("vse", vd=1, addr=BASE + 6144)])
    after = bytes(h.mem[BASE + 6144 + b] for b in range(h.vlen // 8))
    assert after == bytes.fromhex("0000807f") * (h.vlen // 32)
    assert int(dut.o_csr_pending.value) == 0


def initial_fp_memory(rng: random.Random) -> dict[int, int]:
    """Fill 8 KiB above BASE with small exact IEEE-754 binary32 values."""
    palette = (-2.0, -1.0, -0.5, 0.5, 1.0, 1.5, 2.0, 3.0)
    mem: dict[int, int] = {}
    for word in range(2048):
        raw = struct.pack("<f", rng.choice(palette))
        for b, byte in enumerate(raw):
            mem[BASE + 4 * word + b] = byte
    return mem


class MaskedHarness(Harness):
    """Observe a single masked producer and one conflicting memory operation."""

    def __init__(self, dut: Any, rng: random.Random, mem: dict[int, int]) -> None:
        """Track enabled bytes on the arithmetic write port."""
        super().__init__(dut, rng, mem)
        self.writes: list[int] = []
        self.retired = False

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Flush the empty ROB after delivery of the pair's last commit."""
        if self.retired and not self.flushed:
            pulses.update(i_flush_all=1, i_flush_spec=1)
            self.flushed = True
        if pulses.get("i_commit_valid") and self.events.get("issue"):
            self.retired = True
        return await super().step(pulses)

    def observe(self) -> None:
        """Count real issue, conflicting head service, blocked launch and writes."""
        d = self.dut
        e = d.u_engine
        self.note("issue", bool(int(d.pop.value)))
        self.note(
            "overlap",
            bool(int(d.u_head_mmu.preparing_q.value)) and not int(d.eng_idle.value),
        )
        waiting = bool(int(d.vmem_desc_valid_q.value))
        # An early load enters at once. Its register write waits for the producer.
        early = self.early_load and waiting and bool(int(d.desc_early.value))
        held = early or (self.early_load and bool(int(d.vmu_wb_hold.value)))
        blocked = waiting and not early and bool(int(d.desc_arith_hazard.value))
        if blocked or (held and not int(d.eng_idle.value)):
            self.note("blocked", True)
            self.note("blocked_flush", bool(int(d.i_flush_all.value)))
        if blocked:
            assert not int(d.vmu_accept.value)
        # W0 carries arithmetic. A simultaneous W1 memory write is independent.
        port = 0
        width = self.vlen // 8
        if (int(e.rf_we.value) >> port) & 1:
            address = (int(e.rf_waddr.value) >> (5 * port)) & 31
            enables = (int(e.rf_wbe.value) >> (width * port)) & ((1 << width) - 1)
            assert address == 24 and enables
            self.writes.append(enables)


@cocotb.test()
@cocotb.parametrize(kind=list(MASKED))
async def test_masked_memory_order(dut: Any, kind: str) -> None:
    """Younger source overwrites and stores of vd respect a retired producer."""
    Clock(dut.i_clk, 10, unit="ns").start()
    vlen = len(dut.u_engine.o_xr_data)
    rng = random.Random(0xED + vlen)
    # Wide integer reductions consume 128b/256b beats, so run them at e32/m8
    # (vle8 has EMUL=2, overwriting the last two of eight vs2 registers) to
    # keep the reduction reading across the younger memory op's retirement and
    # flush at every VLEN. At e32/m4, vle8 has EMUL=1 and overwrites only the
    # last of four vs2 registers. viota.m reads a single mask register and has
    # no vs1.
    iota = kind == "viota"
    int_red = kind in ("vredsum", "vwredsum")
    lmul = 1 if iota else 8 if int_red else 4
    vl = lmul * (vlen // 32)
    targets = [0, 8, 24] if iota else [4, 0, 14, 24] if int_red else [4, 0, 11, 24]
    init_regs = (
        ((0, 0), (8, 1024), (24, 1536))
        if int_red
        else (
            (0, 0),
            (4, 512),
            (8, 1024),
            (24, 1536),
        )
    )
    dump_regs = (0, 8, 24) if int_red else (0, 4, 8, 24)
    for target in targets:
        mem = initial_fp_memory(rng) if kind == "vfredosum" else initial_memory(rng)
        mask = rng.getrandbits(vl) | 1 | (1 << (vl - 1))
        mask &= ~2
        for i, byte in enumerate(mask.to_bytes(vlen // 8, "little")):
            mem[BASE + i] = byte
        if iota:
            mem[BASE + 1024] |= 1
        init = [Op("vle", vd=reg, addr=BASE + offset) for reg, offset in init_regs]
        pair = [
            Op(kind, vd=24, vs1=4, vs2=8),
            Op(
                "vse" if target == 24 else "vle",
                vd=target,
                addr=BASE + 2048,
                e8=not iota,
            ),
        ]
        dump = [
            Op("vse", vd=reg, addr=BASE + 4096 + 512 * i)
            for i, reg in enumerate(dump_regs)
        ]
        h = MaskedHarness(dut, rng, mem)
        await h.bench.reset()
        await h.run(init, lmul=lmul)
        await h.run(pair, lmul=lmul, limit=2000)
        await h.run(dump, lmul=lmul)
        ref = Reference(vlen, mem, lmul=lmul)
        for op in init + pair + dump:
            ref.run(op)
        dut._log.info(
            "%s target=v%d clocks=%d events=%s writes=%s",
            kind,
            target,
            h.cycle,
            h.events,
            h.writes,
        )
        # RVY's capability check holds the memory operation two cycles longer.
        # An integer reduction may finish its source register reads by then at
        # VLEN 128, and at VLEN 256 when loads do not enter early: nothing is
        # left to block a load, and only the results are checked. The store of
        # vd still waits for the reduction.
        outrun = (
            RVY
            and vlen <= (128 if h.early_load else 256)
            and kind in ("vredsum", "vwredsum")
            and target != 24
            and not h.events.get("blocked")
        )
        assert (
            (h.events.get("blocked_flush") == 1 or outrun)
            and h.events.get("issue") == 1
            and h.events.get("overlap")
        ), f"undecided {kind} v{target}: {h.events}"
        # Reductions write once. viota.m writes active 64-bit beats (two e32 elements each).
        if iota:
            expected = []
            for beat in range(vlen // 64):
                be = 0
                for lane in range(2):
                    idx = 2 * beat + lane
                    if idx < vl and ((mask >> idx) & 1):
                        be |= 0xF << (4 * lane)
                if be:
                    expected.append(be << (8 * beat))
        else:
            expected = [0xFF if kind == "vwredsum" else 0xF]
        assert h.writes == expected, (kind, target, h.writes, expected)
        check_memory(h, ref)


@cocotb.test()
async def test_fp_overlap_and_memory_ordering(dut: Any) -> None:
    """Randomized overlapping FP ops and loads/stores preserve WAR, RAW and WAW order."""
    vlen = len(dut.u_engine.o_xr_data)
    r = stride(vlen)
    palette = (-2.0, -1.0, -0.5, 0.5, 1.0, 1.5, 2.0, 3.0)
    total_events: dict[str, int] = {}
    for lmul, regs in ((1, (1, 2, 3, 4, 5, 6)), (2, (2, 4, 6, 8, 10))):
        rng = random.Random(0xF900 + lmul * 31 + vlen)
        mem = initial_fp_memory(rng)
        program: list[Op] = [
            Op(
                "vfmv",
                vd=v,
                scalar=0xFFFF_FFFF_0000_0000 | f32_to_u32(palette[i % len(palette)]),
            )
            for i, v in enumerate(regs)
        ]
        program.append(Op("vmv", vd=0, scalar=0xAD79AD79))
        # Seed a few back-to-back overlapping FP pairs followed by conflicting
        # and disjoint loads, then a randomized stream on the small register pool.
        span = lmul * r
        for k in range(3):
            a, b_reg, c, d, e = regs[0], regs[1], regs[2], regs[3], regs[4]
            program += [
                Op("vfmacc", vd=c, vs1=a, vs2=b_reg),
                Op("vfmacc", vd=e, vs1=d, vs2=a),
                Op("vle", vd=b_reg if k % 2 == 0 else a, addr=BASE + (k + 1) * span),
                Op("vse", vd=c, addr=BASE + 4096 + 2 * k * span),
                Op("vse", vd=e, addr=BASE + 4096 + (2 * k + 1) * span),
            ]
        for _ in range(45):
            kind = rng.choice(
                [
                    "vle",
                    "vleff",
                    "vlse",
                    "vse",
                    "vfadd",
                    "vfmacc",
                    "vfmacc",
                    "vfmv",
                    "vfredosum",
                ]
            )
            vd = rng.choice(regs)
            if kind in ("vle", "vleff", "vlse", "vse"):
                program.append(Op(kind, vd=vd, addr=BASE + rng.randrange(6) * span))
            elif kind == "vfmv":
                val = 0xFFFF_FFFF_0000_0000 | f32_to_u32(rng.choice(palette))
                program.append(Op(kind, vd=vd, scalar=val))
            else:
                vs1 = rng.choice(regs)
                vs2 = rng.choice(regs)
                program.append(Op(kind, vd=vd, vs1=vs1, vs2=vs2))
        program += [
            Op("vse", vd=v, addr=BASE + 6144 + i * span) for i, v in enumerate(regs)
        ]
        events = await check_program(
            dut, 0xF90 + lmul * 17 + vlen, program, lmul=lmul, mem=mem
        )
        for key, count in events.items():
            total_events[key] = total_events.get(key, 0) + count
        dut._log.info(f"VLEN={vlen} LMUL={lmul} FP/mem overlap events {events}")
    assert total_events.get("two_fp_contexts", 0) > 0, total_events
    assert total_events.get("fp_beside_memory", 0) > 0, total_events
    assert total_events.get("memory_beside_fp", 0) > 0, total_events
    held = (
        "vle_write_held_by_fp"
        if vector_option(dut, "EARLY_LOAD")
        else "vle_war_held_by_fp"
    )
    assert total_events.get(held, 0) > 0, total_events

    # Observe full register groups through memory after clients exchange
    # ownership. A load reuses the divide source while its early lane waits.
    # Two fast AES handoffs are bracketed by four-clock families. A packed
    # saturating write feeds a gather, then a store snapshots that result
    # before the next packed write reuses its destination.
    mem = initial_memory(random.Random(0xB34))
    for i, byte in enumerate(struct.pack("<ff", 2.0, 3.0) * (r // 4)):
        mem[BASE + i] = byte
    mixed = [
        Op("vmv", vd=2, scalar=0x3F800000),
        Op("vle", vd=4, addr=BASE),
        Op("vle", vd=8, addr=BASE + 256),
        Op("vle", vd=10, addr=BASE + 512),
        Op("vle", vd=12, addr=BASE + 768),
        FpDivide("vfdiv_mixed", vd=6, vs2=2, vs1=4),
        Op("vle", vd=4, addr=BASE + 1024),
        Op("vfadd", vd=14, vs2=6, vs1=2),
        Op("vse", vd=14, addr=BASE + 4096),
        Op("vsha2cl", vd=8, vs2=10, vs1=12),
        Op("vghsh", vd=10, vs2=12, vs1=8),
        Op("vaesem.vv", vd=4, vs2=10),
        Op("vaesem.vv", vd=12, vs2=4),
        Op("vghsh", vd=8, vs2=12, vs1=10),
        Op("vsaddu", vd=10, vs2=8, scalar=0x70000000),
        Op("vrgather", vd=12, vs2=10, scalar=vlen // 16 - 1),
        Op("vse", vd=12, addr=BASE + 4352),
        Op("vsaddu", vd=12, vs2=6, scalar=0xD0000000),
        Op("vse", vd=10, addr=BASE + 4608),
        Op("vse", vd=12, addr=BASE + 4864),
        Op("vse", vd=8, addr=BASE + 5120),
    ]
    await check_program(dut, 0xB34, mixed, lmul=2, mem=mem, response_delay=11)


@cocotb.test()
async def test_full_retired_queue_survives_flush(dut: Any) -> None:
    """Two queued stores retain their ownership and data across a younger flush."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(0xAD017)
    mem = initial_memory(rng)
    h = Harness(dut, rng, mem)
    h.response_delay = 180
    h.flush_retired = True
    await h.bench.reset()
    program = [
        Op("vle", vd=8, addr=BASE),
        Op("vle", vd=9, addr=BASE + 128),
        Op("vse", vd=8, addr=BASE + 4096),
        Op("vse", vd=9, addr=BASE + 4224),
    ]
    await h.run(program)
    reference = Reference(h.vlen, mem)
    for op in program:
        reference.run(op)
    assert h.mem == reference.mem
    for event in (
        "two_memory_commands",
        "two_queued_descriptors",
        "retired_queue_flush",
    ):
        assert h.events.get(event, 0) > 0, h.events
    dut._log.info("Full retired queue events %s", h.events)


class AcceptErrorHarness(Harness):
    """Fail a waiting load's response on the edge the unit accepts another command."""

    def __init__(self, dut: Any, mem: dict[int, int]) -> None:
        """Hold every response, so the first load still waits at the acceptance."""
        super().__init__(dut, random.Random(0xE44), mem)
        self.response_delay = 1000
        self.kind: dict[int, int] = {}
        self.addr: dict[int, int] = {}
        self.error_addr: int | None = None

    def respond(self) -> dict[str, int]:
        """Return nothing: the only response is the injected error."""
        return {}

    def accept(self, req: tuple[int, int, int, int, int] | None) -> None:
        """Remember each identity's kind and sector."""
        super().accept(req)
        if req is not None:
            self.kind[req[0]] = req[2]
            self.addr[req[0]] = req[1]

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Drive the cycle; on the first acceptance beside a waiting load, fail it."""
        dut = self.dut
        b = self.bench
        await FallingEdge(dut.i_clk)
        values = {**b.state, **b.pulse_defaults, **pulses}
        for name, value in values.items():
            getattr(dut, name).value = (
                rvy_pointer_operand(b.rf_result) if name == "i_rf_read_data" else value
            )
        await Timer(1, unit="ns")
        b.sample_rf(values)
        waiting = [p for p in self.pending if not self.kind[p["id"]]]
        if self.error_addr is None and int(dut.vmu_accept.value) and waiting:
            pick = waiting[0]
            self.pending.remove(pick)
            self.error_addr = self.addr[pick["id"]]
            dut.i_lc_resp_valid.value = 1
            dut.i_lc_resp_id.value = pick["id"]
            dut.i_lc_resp_error.value = 1
            await Timer(1, unit="ns")
            # Only this fatal edge cancels live service. No normal done
            # or writeback may be synthesized for either command.
            self.service.response(pick["id"], 0, self.cycle, error=True)
            self.checking = False
            # The unit keeps its accept decision independent of the response.
            assert int(dut.vmu_accept.value), "the error withdrew the acceptance"
        s: dict[str, Any] = {
            "comp": unpack_fu_complete(int(dut.o_vtox_complete.value)),
            "idle": int(dut.o_idle.value),
            "commit_hold": int(dut.o_commit_hold.value),
            "done_mask": int(dut.o_vmt_done_mask.value),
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
        if self.checking:
            self.check_memory_edge(values, s)
        else:
            assert not s["done_mask"] and not dut.vmu_xw_en.value
        await RisingEdge(dut.i_clk)
        self.cycle += 1
        return s


@cocotb.test()
async def test_load_error_on_accept_edge(dut: Any) -> None:
    """A load-response error on the edge another command is accepted stops the unit.

    The accepted command is dropped into the fatal state; the simulation checks
    on the predicted register reports and the registered overlap verdict must
    not treat it as live.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    vlen = len(dut.u_engine.o_xr_data)
    h = AcceptErrorHarness(dut, initial_memory(random.Random(0xE44)))
    await h.bench.reset()
    # The second load is accepted beside the first; the add reads only its
    # register, so the registered verdict holds the add on the dropped load.
    program = [
        Op("vle", vd=1, addr=BASE),
        Op("vle", vd=2, addr=BASE + 2 * stride(vlen)),
        Op("vadd", vd=3, vs2=2, scalar=1),
    ]
    try:
        await h.run(program, limit=300)
    except AssertionError as err:
        assert "program did not drain" in str(err), err
    else:
        raise AssertionError("the program drained after a fatal response error")
    assert h.error_addr is not None, "no acceptance beside a waiting load"
    assert h.error_addr in range(BASE, BASE + stride(vlen), 32)
    assert h.plans[0][0].errors == {h.error_addr}
    assert int(dut.o_vmu_fatal.value) == 1
    assert int(dut.o_vmu_fatal_addr.value) == h.error_addr
    # The command accepted on the error edge was dropped: it never requested
    # its sector.
    second = (BASE + 2 * stride(vlen)) & ~31
    assert second not in h.addr.values(), "the dropped load issued a request"
    assert not h.plans[1][0].sectors.keys() & set(h.addr.values())


# A load into v8, arithmetic that reads it, a load into the registers that the
# arithmetic writes, and a store of that second load's data.
HELD_WRITE_PROGRAM = [
    Op("vle", vd=8, addr=BASE),
    Op("vadd", vd=12, vs2=8, scalar=1),
    Op("vle", vd=12, addr=BASE + 1024),
    Op("vse", vd=12, addr=BASE + 4096),
]


class HeldWriteHarness(Harness):
    """Keep a retired load's register write held by older arithmetic.

    The response of the first load is withheld, so the arithmetic that reads it
    stays queued. The second load is accepted beside them with EARLY_LOAD: it
    reads memory at once, and its write to the arithmetic's registers waits.
    """

    def __init__(self, dut: Any, rng: random.Random, mem: dict[int, int]) -> None:
        """Withhold the first load's responses."""
        super().__init__(dut, rng, mem)
        self.response_delay = 0
        self.older = range(BASE, BASE + self.vlen // 8)
        self.held = range(BASE + 1024, BASE + 1024 + self.vlen // 8)
        self.withheld = [self.older]
        self.sector_of: dict[int, int] = {}
        self.commits = 0
        self.writes: list[tuple[int, int]] = []

    def accept(self, req: tuple[int, int, int, int, int] | None) -> None:
        """Remember which sector each identity asks for."""
        super().accept(req)
        if req is not None:
            self.sector_of[req[0]] = req[1]

    def respond(self) -> dict[str, int]:
        """Answer the oldest due request outside the withheld ranges."""
        for p in self.pending:
            if p["due"] <= self.cycle and not any(
                self.sector_of[p["id"]] in r for r in self.withheld
            ):
                self.pending.remove(p)
                return {
                    "i_lc_resp_valid": 1,
                    "i_lc_resp_id": p["id"],
                    "i_lc_resp_data": p["data"],
                }
        return {}

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Count the retired instructions."""
        self.commits += pulses.get("i_commit_valid", 0)
        return await super().step(pulses)

    def held_write(self) -> int:
        """Return the registers of the loads whose writes are held."""
        hold = int(self.dut.vmu_wb_hold.value)
        masks = int(self.dut.vmu_ctx_mask.value)
        held = 0
        for c in range(2):
            if hold >> c & 1:
                held |= (masks >> (32 * c)) & 0xFFFFFFFF
        return held

    def data_returned(self) -> bool:
        """Return whether every response of the second load has arrived."""
        load = self.plans[2][0]
        return load.returned.keys() == load.sectors.keys()

    def observe(self) -> None:
        """Record every memory write of a register."""
        super().observe()
        if int(self.dut.vmu_xw_en.value):
            self.writes.append((self.cycle, int(self.dut.vmu_xw_addr.value)))


class HeldFlushHarness(HeldWriteHarness):
    """Flush younger work while the second load's write is held."""

    def __init__(
        self, dut: Any, rng: random.Random, mem: dict[int, int], *, partial: bool
    ) -> None:
        """Choose a full flush or a partial flush behind a younger branch."""
        super().__init__(dut, rng, mem)
        self.partial = partial
        self.ready = False
        self.stage = 0
        self.flush_cycle = -1
        self.held_after = 0

    async def step(self, pulses: dict[str, int]) -> dict[str, Any]:
        """Add the flush after every instruction of the program has retired."""
        if self.ready and self.flush_cycle < 0:
            if not self.partial:
                pulses = {**pulses, "i_flush_all": 1, "i_flush_spec": 1}
                self.flush_cycle = self.cycle
            else:
                # A branch (tag 4, never given to the unit) is at the head, with
                # a speculative vadd behind it. The branch mispredicts.
                pulses = {**pulses, "i_head_tag": 4, "i_rob_empty": 0}
                if self.stage == 0:
                    pulses.update(
                        i_alloc=1,
                        i_alloc_tag=5,
                        i_alloc_is_varith=1,
                        i_alloc_vtype=make_vtype(32),
                        i_alloc_insn=Op("vadd", vd=20, vs2=20, scalar=1).insn(),
                    )
                elif self.stage == 2:
                    pulses.update(i_flush_en=1, i_flush_tag=4)
                    self.flush_cycle = self.cycle
                self.stage += 1
        return await super().step(pulses)

    def observe(self) -> None:
        """Require a held write across the flush, and release it later."""
        super().observe()
        held = self.held_write()
        if self.flush_cycle == self.cycle:
            assert held == 1 << 12, f"no held write at the flush: {held:#x}"
        if self.flush_cycle >= 0 and self.cycle < self.flush_cycle + 20:
            # The flush takes nothing from the retired work.
            assert held == 1 << 12, f"the flush released the write: {held:#x}"
            assert not [w for w in self.writes if w[1] == 12], self.writes
            self.held_after += 1
        elif self.flush_cycle >= 0:
            self.withheld = []
        elif (
            self.commits == len(HELD_WRITE_PROGRAM)
            and held == 1 << 12
            and self.data_returned()
        ):
            self.ready = True


@cocotb.test()
@cocotb.parametrize(flush=["full", "partial"])
async def test_write_hold_survives_younger_flush(dut: Any, flush: str) -> None:
    """A younger flush while a retired load's write is held does not disturb it.

    The load's data are in the sector buffers when the flush comes. After the
    older load answers, the older arithmetic issues, the hold ends and the
    younger load overwrites the arithmetic's result, as in program order.
    Without EARLY_LOAD nothing is held.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(0x1F1)
    mem = initial_memory(rng)
    h = HeldFlushHarness(dut, rng, mem, partial=flush == "partial")
    await h.bench.reset()
    if not h.early_load:
        h.withheld = []
    await h.run(HELD_WRITE_PROGRAM, limit=2000)
    ref = Reference(h.vlen, mem)
    for op in HELD_WRITE_PROGRAM:
        ref.run(op)
    check_memory(h, ref)
    assert h.writes, "the loads wrote no register"
    if h.early_load:
        assert h.flush_cycle >= 0 and h.held_after == 20, (h.flush_cycle, h.held_after)
        assert min(c for c, r in h.writes if r == 12) > h.flush_cycle
    else:
        assert h.flush_cycle < 0 and not h.held_write()


class HeldErrorHarness(HeldWriteHarness):
    """Fail a memory response while the second load's write is held."""

    def __init__(
        self, dut: Any, rng: random.Random, mem: dict[int, int], *, bad: str
    ) -> None:
        """Fail the older load's response, or the held load's own."""
        super().__init__(dut, rng, mem)
        self.bad = self.older if bad == "older" else self.held
        if bad == "held":
            self.withheld.append(self.held)
        self.ready = False
        self.error_addr: int | None = None
        self.held_at_error = 0
        self.after_error: list[tuple[int, str]] = []

    def respond(self) -> dict[str, int]:
        """Send the single failing response once the write is held."""
        if self.error_addr is not None:
            return {}
        if not self.ready:
            return super().respond()
        pick = next(p for p in self.pending if self.sector_of[p["id"]] in self.bad)
        self.pending.remove(pick)
        self.error_addr = self.sector_of[pick["id"]]
        self.service.response(pick["id"], 0, self.cycle, error=True)
        self.checking = False
        return {"i_lc_resp_valid": 1, "i_lc_resp_id": pick["id"], "i_lc_resp_error": 1}

    def observe(self) -> None:
        """Arm the error while a write is held, then watch for stray activity."""
        super().observe()
        d = self.dut
        held = self.held_write()
        if self.error_addr is None:
            load_waits = self.bad is self.older and self.data_returned()
            load_waits |= self.bad is self.held and any(
                self.sector_of[p["id"]] in self.held for p in self.pending
            )
            if self.commits == len(HELD_WRITE_PROGRAM) and held == 1 << 12:
                self.ready |= load_waits
            return
        if not self.after_error:
            self.held_at_error = held
        for name, active in (
            ("write", int(d.vmu_xw_en.value)),
            ("done", int(d.vmu_done.value)),
            ("vmt release", int(d.o_vmt_done_mask.value)),
            ("completion", unpack_fu_complete(int(d.o_vtox_complete.value))["valid"]),
            ("request", int(d.o_lc_req_valid.value)),
        ):
            if active:
                self.after_error.append((self.cycle, name))
        self.after_error.append((self.cycle, "observed"))


@cocotb.test()
@cocotb.parametrize(bad=["older", "held"])
async def test_response_error_while_write_held(dut: Any, bad: str) -> None:
    """A response error while a retired load's write is held stops the unit.

    The error has priority over the held data: no register is written and
    nothing completes, whether the older load or the held load fails.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(0xE88)
    h = HeldErrorHarness(dut, rng, initial_memory(rng), bad=bad)
    await h.bench.reset()
    if not h.early_load:
        dut._log.info("no write hold without EARLY_LOAD")
        return
    try:
        await h.run(HELD_WRITE_PROGRAM, limit=600)
    except AssertionError as err:
        assert "program did not drain" in str(err), err
    else:
        raise AssertionError("the program drained after a fatal response error")
    assert h.error_addr in (h.older if bad == "older" else h.held)
    assert h.held_at_error == 1 << 12, f"no held write at the error: {h.held_at_error}"
    assert int(dut.o_vmu_fatal.value) == 1
    assert int(dut.o_vmu_fatal_addr.value) == h.error_addr
    assert len(h.after_error) > 100 and not [
        e for e in h.after_error if e[1] != "observed"
    ], h.after_error
    assert not h.writes, h.writes


@cocotb.test()
async def test_next_edge_response(dut: Any) -> None:
    """Zero additional delay permits a response on the next rising edge."""
    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(0xBEA7)
    h = Harness(dut, rng, initial_memory(rng))
    await h.bench.reset()
    h.response_delay = 0
    await h.run([Op("vle", vd=4, addr=BASE), Op("vse", vd=4, addr=BASE + 512)])
    assert h.service.latency.keys() == {1}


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
            address = h.sector_address(kind)
            await b.reset()
            vtype = make_vtype(32) | 3  # m8 spans several checked sectors.
            b.set_state(
                i_vl=h.vlen // 4,
                i_vtype=vtype,
                i_grant=1,
                i_rob_empty=0,
                i_head_tag=0,
                i_rf_read_data=address,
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
                b.set_state(i_rf_read_data=address)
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


async def _cancel_pending_sector(
    dut: Any, kind: str, *, vl: int | None = None
) -> Harness:
    """Cancel v8 at tag and VMT index zero, retaining its accepted line reply."""
    rng = random.Random(0x3A3)
    h = Harness(dut, rng, initial_memory(rng))
    b = h.bench
    address = h.sector_address(kind)
    await b.reset()
    vtype = make_vtype(32)
    b.set_state(
        i_vl=h.vlen // 32 if vl is None else vl,
        i_vtype=vtype,
        i_grant=1,
        i_rob_empty=0,
        i_head_tag=0,
        i_rf_read_data=address,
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
            else address
        )
        s = await h.step({})
        if s["cmd_accept"]:
            assert s["cmd_sector"] and not s["cmd_free_vmt"]
        h.accept(s["req"])
        assert not s["comp"]["valid"] and not s["done_mask"]
        if h.pending:
            break
    else:
        raise AssertionError(f"checked sector never issued: {kind=}")
    assert len(h.pending) == 1 and s["sector_busy"]
    assert s["req"][1:3] == (address & ~31, 0)
    b.set_state(i_rob_empty=1, i_head_tag=1)
    s = await h.step(dict(i_flush_all=1, i_flush_spec=1))
    assert not s["req_valid"] and not s["xw"]
    assert not s["comp"]["valid"] and not s["done_mask"]
    for _ in range(3):
        s = await h.step({})
        assert not s["comp"]["valid"] and not s["done_mask"]
        assert not s["req_valid"] and not s["xw"]
    return h


@cocotb.test()
async def test_checked_sector_reuses_cancelled_slot(dut: Any) -> None:
    """Drain an old error while a new checked load owns the same ROB and VMT slot."""
    Clock(dut.i_clk, 10, unit="ns").start()
    h = await _cancel_pending_sector(dut, "vleff", vl=4)
    b = h.bench
    address = BASE + 0x404  # Gather the odd words of a different sector.
    insn = Op("vlse", vd=4).insn()
    # With STRIDE_SPAN a load that restarts at element 1 keeps the sector run.
    start = int(h.stride_span)
    b.set_state(i_rob_empty=0, i_head_tag=0, i_rf_read_data=address, i_vstart=start)
    alloc = dict(
        i_alloc=1,
        i_alloc_tag=0,
        i_alloc_is_vmem=1,
        i_alloc_is_vload=1,
        i_alloc_vmt_idx=0,
        i_alloc_vtype=make_vtype(32),
        i_alloc_insn=insn,
    )
    # The strided instruction waits at the head until the VMU is idle.
    for cycle in range(8):
        s = await h.step(alloc if cycle == 0 else {})
        assert s["sector_busy"] and not s["desc_launch"] and not s["cmd_accept"]
        assert not s["req_valid"] and not s["xw"] and not s["done_mask"]
        assert not s["comp"]["valid"] and not int(dut.o_vmu_fatal.value)
        assert not int(dut.o_vmem_vs_dirty.value)
    head = dut.u_head_mmu
    assert int(head.head_vmem_q.value) and int(head.head_insn_q.value) == insn
    assert int(head.head_tag_q.value) == int(head.head_vmt_idx_q.value) == 0
    assert not int(head.i_vec_idle.value)

    old = h.pending.pop()
    h.response_delay = 5
    events = []
    commit_at = None
    for cycle in range(200):
        b.set_state(
            i_rf_read_data=8 if int(dut.o_rf_read_addr.value) == 11 else address
        )
        if cycle == 0:
            pulses = dict(
                i_lc_resp_valid=1,
                i_lc_resp_id=old["id"],
                i_lc_resp_data=old["data"],
                i_lc_resp_error=1,
            )
        else:
            pulses = h.respond()
            if pulses:
                events.append("good")
        if cycle == commit_at:
            pulses.update(i_commit_valid=1, i_commit_tag=0)
            b.set_state(i_rob_empty=1, i_head_tag=1)
            events.append("commit")
        s = await h.step(pulses)
        assert not int(dut.o_vmu_fatal.value) and not int(dut.vmu_run_error.value)
        assert not int(dut.o_vl_trim_valid.value) and not int(
            dut.o_vmem_head_fault.value
        )
        if "good" not in events:
            assert not int(dut.o_vmem_vs_dirty.value)
        if s["sector_busy"] and "accept" not in events:
            assert not s["desc_launch"] and not s["cmd_accept"]
        if s["cmd_accept"]:
            assert s["cmd_sector"] and not s["cmd_free_vmt"]
            assert int(dut.vmem_desc_stride2_q.value)
            events.append("accept")
        if s["req"] is not None:
            assert s["req"][1:3] == (address & ~31, 0)
            h.accept(s["req"])
            events.append("read")
        if s["xw"]:
            assert s["xw_addr"] == 4
            assert s["xw_be"] == 0xFFFF & (0xFFFF << 4 * start)
            expected = bytes(
                h.mem[address + 8 * i + j] for i in range(start, 4) for j in range(4)
            )
            written = s["xw_data"].to_bytes(h.vlen // 8, "little")
            assert written[4 * start : 16] == expected
            events.append("write")
        if s["comp"]["valid"]:
            assert s["comp"]["tag"] == 0 and not s["comp"]["exception"]
            commit_at = cycle + 2
            events.append("complete")
        if s["done_mask"]:
            assert s["done_mask"] == 1
            events.append("release")
        if commit_at is not None and cycle >= commit_at + 5 and s["idle"]:
            break
    else:
        raise AssertionError(f"Replacement load did not drain: {events}")
    assert events == [
        "accept",
        "read",
        "good",
        "write",
        "complete",
        "commit",
        "release",
    ]
    assert not h.pending


@cocotb.test()
async def test_retired_span_after_sector_cancel(dut: Any) -> None:
    """A retired span waits for a cancelled sector's response before entering the VMU."""
    Clock(dut.i_clk, 10, unit="ns").start()
    for kind in ("vleff", "vlse"):
        for old_error in (0, 1):
            h = await _cancel_pending_sector(dut, kind)
            b = h.bench
            vtype = make_vtype(32)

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


def _zvvm_tile_enabled(vlen: int) -> bool:
    """Return True when FROST_VECTOR_ZVVM_TILE=1 is active in this build."""
    return ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    ).tile


@cocotb.test()
async def test_zvvm_tile_memorder(dut: Any) -> None:
    """Verify linear and element-run tile ops beside vector arithmetic, VMU, and uncached fallback."""
    vlen = len(dut.u_engine.o_xr_data)
    if not _zvvm_tile_enabled(vlen):
        return

    Clock(dut.i_clk, 10, unit="ns").start()
    rng = random.Random(20260401)
    vlen_bytes = vlen // 8
    epr32 = vlen // 32

    # Populate cached DDR [BASE..BASE+0x1000) and uncached BRAM [0x10000..0x10200).
    init_mem: dict[int, int] = {}
    for off in range(0x1000):
        init_mem[BASE + off] = (off * 37 + 0x13) & 0xFF
    unc_mem: dict[int, int] = {
        0x0001_0000 + off: (off * 53 + 0x91) & 0xFF for off in range(0x200)
    }

    h = Harness(dut, rng, init_mem)
    h.checking = False
    b = h.bench
    b.scalar_regs[11] = 8  # stride-8 trap check for STRIDE_SPAN=1!
    b.scalar_regs[12] = 5  # non-natural LD=5
    b.scalar_regs[13] = 1 << 62  # zero-test before shift -> ld_bytes = 0
    b.state["i_unc_port_ready"] = 1
    b.pulse_defaults.update(
        i_unc_resp_valid=0,
        i_unc_resp_data=0,
        i_unc_resp_error=0,
    )

    # Reset the unit.
    await b.tick(i_rst=1)
    await b.tick(i_rst=1)
    await b.tick(i_rst=0)

    # Architectural model: 32 registers of VLEN bits + cached/uncached byte images.
    arch_regs = [0] * 32
    arch_mem = dict(init_mem)
    arch_unc = dict(unc_mem)

    def read_elem(reg_base: int, flat_idx: int) -> int:
        r = reg_base + (flat_idx // epr32)
        lane = flat_idx % epr32
        return (arch_regs[r] >> (32 * lane)) & 0xFFFF_FFFF

    def write_elem(reg_base: int, flat_idx: int, val: int) -> None:
        r = reg_base + (flat_idx // epr32)
        lane = flat_idx % epr32
        mask = ~(0xFFFF_FFFF << (32 * lane))
        arch_regs[r] = (arch_regs[r] & mask) | ((val & 0xFFFF_FFFF) << (32 * lane))

    def apply_tile_ref(
        store: bool,
        trans: bool,
        lmul: int,
        vl: int,
        vd: int,
        base: int,
        rs2_val: int,
        vm: int = 1,
    ) -> None:
        walk = TileWalk(vlen, 32, lmul, not trans, base, rs2_val)
        for i in range(vl):
            if vm or ((arch_regs[0] >> i) & 1):
                pa = walk.addr
                re = walk.reg_elem()
                target = arch_unc if pa < 0x40000 else arch_mem
                if store:
                    val = read_elem(vd, re)
                    for k in range(4):
                        target[pa + k] = (val >> (8 * k)) & 0xFF
                else:
                    val = sum((target.get(pa + k, 0) << (8 * k)) for k in range(4))
                    write_elem(vd, re, val)
            walk.advance()

    async def exec_stream(
        ops: list[dict[str, Any]], *, lmul: int, vl: int
    ) -> tuple[list[int], int, int]:
        """Run a mixed stream of vector arith, vmv.x.s, and tile loads/stores."""
        lmul_code = {1: 0, 2: 1, 4: 2, 8: 3}[lmul]
        vtype = make_vtype(32, lmul_code=lmul_code)
        b.set_state(i_vl=vl, i_vtype=vtype, i_grant=1, i_vstart=0)
        rob: list[dict[str, Any]] = []
        next_op = 0
        next_tag = 0
        commit: dict[str, int] = {}
        cdb_at: dict[int, int] = {}
        vtox_results: list[int] = []
        unc_due: tuple[int, int] | None = None
        linear_tile_spans = 0
        elem_run_tiles = 0

        for _ in range(12000):
            pulses: dict[str, int] = dict(commit)
            commit = {}
            if unc_due is not None and h.cycle == unc_due[0]:
                pulses.update(i_unc_resp_valid=1, i_unc_resp_data=unc_due[1])
                unc_due = None
            if next_op < len(ops) and len(rob) < 8:
                op = ops[next_op]
                is_vmem = op["kind"] == "vmem"
                is_vtox = op["kind"] == "vtox"
                if not is_vmem or h.free_vmt:
                    vmt = h.free_vmt.pop(0) if is_vmem else 0
                    pulses.update(
                        i_alloc=1,
                        i_alloc_tag=next_tag,
                        i_alloc_is_varith=int(not is_vmem),
                        i_alloc_is_vtox=int(is_vtox),
                        i_alloc_is_vmem=int(is_vmem),
                        i_alloc_is_vload=int(is_vmem and not op["store"]),
                        i_alloc_vtype=vtype,
                        i_alloc_vmt_idx=vmt,
                        i_alloc_insn=op["insn"],
                    )
                    rob.append(
                        {"tag": next_tag, "op": op, "alloc": h.cycle, "vmt": vmt}
                    )
                    next_tag = (next_tag + 1) % ROB_DEPTH
                    next_op += 1
            if rob:
                head_op = rob[0]["op"]
                b.set_state(
                    i_rob_empty=0,
                    i_head_tag=rob[0]["tag"],
                    i_rf_read_data=head_op.get("addr", BASE),
                )
            else:
                b.set_state(i_rob_empty=1, i_head_tag=next_tag)
            pulses.update(h.respond())
            pulses["i_lc_req_ready"] = int(rng.random() < 0.75)
            s = await h.step(pulses)
            h.accept(s["req"])

            # Track descriptor types: tiles must NEVER launch checked sectors
            # or stride2 gathers (note: vec_unit ORs run_element into
            # vmem_desc_run_sector_q, so check u_head_mmu.o_desc_run_sector
            # directly on descriptor launch).
            if s["desc_launch"]:
                assert not s["head_desc_run_sector"], (
                    "tile must never launch checked sector"
                )
                assert not s["head_desc_stride2"], "tile must never set stride2"
            if s["cmd_accept"]:
                assert not int(dut.vmem_desc_stride2_q.value), (
                    "tile must never set stride2"
                )
                if s["cmd_free_vmt"]:
                    linear_tile_spans += 1
                else:
                    elem_run_tiles += 1

            # Handle uncached BRAM beats for HM_TILE_RESTART fallback.
            if int(dut.o_unc_req_valid.value):
                ua = int(dut.o_unc_req_addr.value)
                uw = int(dut.o_unc_req_write.value)
                if uw:
                    wd = int(dut.o_unc_req_wdata.value)
                    ws = int(dut.o_unc_req_wstrb.value)
                    base8 = ua & ~7
                    for lane in range(8):
                        if (ws >> lane) & 1:
                            unc_mem[base8 + lane] = (wd >> (8 * lane)) & 0xFF
                    unc_due = (h.cycle + 2, 0)
                else:
                    base8 = ua & ~7
                    rd = sum(
                        unc_mem.get(base8 + lane, 0) << (8 * lane) for lane in range(8)
                    )
                    unc_due = (h.cycle + 2, rd)

            if s["comp"]["valid"]:
                assert not s["comp"]["exception"], s["comp"]
                tag = s["comp"]["tag"]
                cdb_at[tag] = h.cycle
                if any(r["tag"] == tag and r["op"]["kind"] == "vtox" for r in rob):
                    vtox_results.append(s["comp"]["value"] & 0xFFFF_FFFF)
            h.release_vmt(s["done_mask"])
            if rob:
                head = rob[0]
                if head["op"]["kind"] in ("vmem", "vtox"):
                    ok = (
                        head["tag"] in cdb_at
                        and h.cycle - cdb_at[head["tag"]] >= 1
                        and not s["commit_hold"]
                    )
                else:
                    ok = h.cycle - head["alloc"] >= 2 and not s["commit_hold"]
                if ok:
                    rob.pop(0)
                    cdb_at.pop(head["tag"], None)
                    commit = {
                        "i_commit_valid": 1,
                        "i_commit_tag": head["tag"],
                        "i_commit_value": head["op"].get("scalar", 0) & MASK64,
                        "i_head_tag": (head["tag"] + 1) % ROB_DEPTH,
                    }
            if (
                next_op == len(ops)
                and not rob
                and not commit
                and not pulses.get("i_commit_valid")
                and not h.pending
                and unc_due is None
                and s["idle"]
                and len(h.free_vmt) == 4
            ):
                break
        else:
            raise AssertionError("tile memorder stream timed out")

        return vtox_results, linear_tile_spans, elem_run_tiles

    # Stream 1 (m1, VL=epr32): linear-span tiles overlapping arithmetic, tile-to-tile
    # RAW/WAW, STRIDE_SPAN=1 rs2=8 check, uncached HM_TILE_RESTART fallback, and vmv.x.s!
    s1_ops: list[dict[str, Any]] = [
        # Linear vmtl.v v4, (BASE+0x000), x0
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 0, 10, 4),
            "addr": BASE + 0x000,
        },
        # Dependent vadd.vx v8, v4, scalar=0x11112222
        {"kind": "arith", "insn": enc_vadd_vx(8, 4), "scalar": 0x1111_2222},
        # Independent linear vmttl.v v12, (BASE+0x080), x11 (rs2=8: must stay linear!)
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, True, 0, 1, 11, 10, 12),
            "addr": BASE + 0x080,
        },
        # Linear vmts.v v8, (BASE+0x200), x0
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 1, 0, 10, 8),
            "addr": BASE + 0x200,
        },
        # Linear vmtts.v v12, (BASE+0x240), x11 (rs2=8)
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 1, 11, 10, 12),
            "addr": BASE + 0x240,
        },
        # RAW load back from BASE+0x200 into v16 + off-head vmv.x.s consumer
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 0, 10, 16),
            "addr": BASE + 0x200,
        },
        {"kind": "vtox", "insn": enc_vmv_xs(16)},
        # Linear-shaped tile pointing at uncached BRAM -> HM_TILE_RESTART -> uncached beats!
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 0, 10, 20),
            "addr": 0x0001_0000,
        },
        # Store v20 to cached DDR BASE+0x280 so we check every byte!
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 1, 0, 10, 20),
            "addr": BASE + 0x280,
        },
    ]
    vtox, s1_lin, s1_run = await exec_stream(s1_ops, lmul=1, vl=epr32)
    assert sorted(h.free_vmt) == [0, 1, 2, 3]
    assert s1_lin >= 6 and s1_run == 0, (s1_lin, s1_run)

    # Apply exact architectural reference for Stream 1.
    apply_tile_ref(False, False, 1, epr32, 4, BASE + 0x000, 0)
    for i in range(epr32):
        write_elem(8, i, (read_elem(4, i) + 0x1111_2222) & 0xFFFF_FFFF)
    apply_tile_ref(False, True, 1, epr32, 12, BASE + 0x080, 8)
    apply_tile_ref(True, False, 1, epr32, 8, BASE + 0x200, 0)
    apply_tile_ref(True, True, 1, epr32, 12, BASE + 0x240, 8)
    apply_tile_ref(False, False, 1, epr32, 16, BASE + 0x200, 0)
    assert vtox == [read_elem(16, 0)], (vtox, hex(read_elem(16, 0)))
    apply_tile_ref(False, False, 1, epr32, 20, 0x0001_0000, 0)
    apply_tile_ref(True, False, 1, epr32, 20, BASE + 0x280, 0)

    for off in range(0x300):
        assert h.mem[BASE + off] == arch_mem[BASE + off], (
            f"Stream 1 mem mismatch at +{off:#x}: {h.mem[BASE + off]:#x} != {arch_mem[BASE + off]:#x}"
        )

    # Stream 2 (m2, VL=2*epr32): non-linear element-run tiles (LD=5, LD=2^62,
    # transposed & non-transposed, masked v0 store 0x10c57027) behind busy arith!
    vl_m2 = 2 * epr32
    s2_ops: list[dict[str, Any]] = [
        # Seed v0 mask = 0x55555555 via vmv.v.x v0
        {"kind": "arith", "insn": enc_vmv_vx(0), "scalar": 0x5555_5555},
        # Older linear vle32.v v2, (BASE+0x300) + vadd.vx v2, v2, 7 to keep VIQ/VMU busy
        {"kind": "vmem", "store": False, "insn": enc_vle32(2), "addr": BASE + 0x300},
        {"kind": "arith", "insn": enc_vadd_vx(2, 2), "scalar": 0x0000_0007},
        # Non-linear vmtl.v v4, (BASE+0x400), x12 (LD=5)
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 12, 10, 4),
            "addr": BASE + 0x400,
        },
        # Dependent arithmetic consuming non-linear tile load v4..v5
        {"kind": "arith", "insn": enc_vadd_vx(6, 4), "scalar": 0x0102_0304},
        # Non-linear vmts.v v6, (BASE+0x600), x12 (LD=5)
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 1, 12, 10, 6),
            "addr": BASE + 0x600,
        },
        # Non-linear vmttl.v v8, (BASE+0x400), x12 (LD=5)
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, True, 0, 1, 12, 10, 8),
            "addr": BASE + 0x400,
        },
        # Non-linear vmtts.v v8, (BASE+0x800), x12 (LD=5)
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 1, 12, 10, 8),
            "addr": BASE + 0x800,
        },
        # LD = 2^62 (x13): zero-test before shift -> ld_bytes = 0 -> reads base repeatedly
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 13, 10, 10),
            "addr": BASE + 0x400,
        },
        # Dump v10..v11 linearly via vse32.v to BASE+0xA00
        {"kind": "vmem", "store": True, "insn": enc_vse32(10), "addr": BASE + 0xA00},
        # The 0x55 mask skips the last word of each transposed line.
        # The first active word on the next line must use the new address.
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 0, 12, 10, 6),
            "addr": BASE + 0xC00,
        },
        # Masked v0 store vmts.v v0, (BASE+0xB00), x12, v0.t (legal!)
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 0, 12, 10, 0),
            "addr": BASE + 0xB00,
        },
    ]
    _, s2_lin, s2_run = await exec_stream(s2_ops, lmul=2, vl=vl_m2)
    assert sorted(h.free_vmt) == [0, 1, 2, 3]
    assert s2_lin >= 2 and s2_run >= 5, (s2_lin, s2_run)

    # Apply exact architectural reference for Stream 2.
    for i in range(vl_m2):
        write_elem(0, i, 0x5555_5555)
    for i in range(vl_m2):
        val = sum(arch_mem[BASE + 0x300 + 4 * i + k] << (8 * k) for k in range(4))
        write_elem(2, i, (val + 7) & 0xFFFF_FFFF)
    apply_tile_ref(False, False, 2, vl_m2, 4, BASE + 0x400, 5)
    for i in range(vl_m2):
        write_elem(6, i, (read_elem(4, i) + 0x0102_0304) & 0xFFFF_FFFF)
    apply_tile_ref(True, False, 2, vl_m2, 6, BASE + 0x600, 5)
    apply_tile_ref(False, True, 2, vl_m2, 8, BASE + 0x400, 5)
    apply_tile_ref(True, True, 2, vl_m2, 8, BASE + 0x800, 5)
    apply_tile_ref(False, False, 2, vl_m2, 10, BASE + 0x400, 1 << 62)
    for g in range(2):
        data = arch_regs[10 + g].to_bytes(vlen_bytes, "little")
        for bi in range(vlen_bytes):
            arch_mem[BASE + 0xA00 + g * vlen_bytes + bi] = data[bi]
    apply_tile_ref(True, True, 2, vl_m2, 6, BASE + 0xC00, 5, vm=0)
    apply_tile_ref(True, False, 2, vl_m2, 0, BASE + 0xB00, 5, vm=0)

    for off in range(0x1000):
        assert h.mem[BASE + off] == arch_mem[BASE + off], (
            f"Stream 2 mem mismatch at +{off:#x}: {h.mem[BASE + off]:#x} != {arch_mem[BASE + off]:#x}"
        )

    # The tile driver has its own retirement loop. A final arithmetic
    # commit in an otherwise idle unit must also drain here.
    await exec_stream(
        [{"kind": "arith", "insn": enc_vmv_vx(1), "scalar": 0x1122_3344}],
        lmul=1,
        vl=epr32,
    )
    quiet = await h.step({})
    assert quiet["idle"] and not quiet["comp"]["valid"]
    value = await b.run_vtox_expect(enc_vmv_xs(1), sew=32, vl=1)
    assert value == 0x1122_3344


@cocotb.test()
async def test_integer_write_order(dut: Any) -> None:
    """Compare each intermediate integer result through the production issue queue."""
    from .integer_stream import (
        Stream,
        check_accumulator_spacing,
        check_carry_masks,
        check_reduction_spacing,
        crypto_chain,
        dependencies,
        dot_chain,
        geometries,
        mask_chain,
        top_register_chain,
    )
    from .test_vec_engine import start_clock_in_reset

    start_clock_in_reset(dut, 10)
    h = Stream(dut, 0x51DE)
    await h.bench.reset()
    await h.transfer(True)
    await h.program(dependencies(h.vlen))
    assert h.peak == 7 and h.events.get("hold"), (h.peak, h.events)
    assert h.events.get("replace") and h.events.get("red_stall"), h.events
    assert h.events.get("partial_lane"), h.events
    assert h.events.get("iota_handoff"), h.events
    await check_reduction_spacing(h)
    await h.program(mask_chain(h.vlen))
    await h.program(crypto_chain(h.vlen))
    await h.program(geometries(h.vlen))
    assert h.events.get("sat"), h.events
    await check_accumulator_spacing(h)
    await h.program(dot_chain(h.vlen))
    await h.program(top_register_chain(h.vlen))
    await check_carry_masks(h)
    await h.transfer(False)
    dut._log.info(
        "Checked %d arithmetic instructions, %d writes, VIQ peak %d, events %s",
        len(h.issues),
        h.writes,
        h.peak,
        h.events,
    )


@cocotb.test()
async def test_integer_reset(dut: Any) -> None:
    """Discard live integer, prefix, permutation and crypto work on synchronous reset."""
    from .integer_stream import IntegerOp, interrupt
    from .test_vec_engine import start_clock_in_reset

    start_clock_in_reset(dut, 10)
    n = len(dut.u_engine.o_xr_data) // 8
    for op in (
        IntegerOp("divu", 8, vs2=16, sew=64, log_lm=3, vl=n, vx=True, scalar=3),
        IntegerOp("remu", 8, vs2=16, vl=4, vx=True, scalar=3),
        IntegerOp("msltu", 0, 24, 16, sew=8, log_lm=3, vl=8 * n),
        IntegerOp("madc", 0, 16, 8, sew=8, log_lm=3, vl=8 * n, vm=0),
        IntegerOp("smul", 8, 16, 16, sew=8, log_lm=1, vl=2 * n),
        IntegerOp("dotss", 8, 16, 24, log_lm=2, vl=n),
        IntegerOp("redsum", 8, 16, 24, log_lm=2, vl=n),
        IntegerOp("rgather", 8, 16, 24, log_lm=2, vl=n),
        IntegerOp("compress", 8, 16, 24, sew=8, vl=n - 1),
        IntegerOp("iota", 8, vs2=16, log_lm=2, vl=n),
        IntegerOp("vsha2ms", 8, 16, 24, sew=64, log_lm=2, vl=n // 2),
    ):
        await interrupt(dut, op)


@cocotb.test()
async def test_integer_restarts(dut: Any) -> None:
    """Check every active start index at the supported whole-move and arithmetic sizes."""
    from .integer_stream import Stream, restarts, scalar_edges
    from .test_vec_engine import start_clock_in_reset

    start_clock_in_reset(dut, 10)
    h = Stream(dut, 0xB0D1)
    await h.bench.reset()
    masks_and_scalars = (
        1 << (h.vlen - 1),
        0x8123_4567_89AB_CDEF,
        (1 << h.vlen) - 1,
        3 << 63,
        1 << 64,
        0x0123_4567_0123_4567,
    )
    for r, value in enumerate(masks_and_scalars):
        for i, byte in enumerate(
            value.to_bytes(h.vlen // 8, "little"), BASE + r * h.vlen // 8
        ):
            h.mem[i] = h.ref.mem[i] = byte
    await h.transfer(True)
    for ops in restarts(h.vlen):
        await h.program(ops)
    await h.transfer(False)
    scalar_cases = await scalar_edges(h)
    dut._log.info(
        "Checked %d restart cases, %d writes and %d scalar results",
        len(h.issues),
        h.writes,
        scalar_cases,
    )


@cocotb.test()
async def test_integer_spike(dut: Any) -> None:
    """Compare a reproducible mixed integer stream with Spike instruction by instruction."""
    import os

    from .integer_spike import SpikeStream, program, spike_reference
    from .test_vec_engine import start_clock_in_reset

    start_clock_in_reset(dut, 10)
    vlen = len(dut.u_engine.o_xr_data)
    seeds = os.environ.get("FROST_VEC_INT_SEEDS", str(0xF057 + vlen))
    with spike_reference() as reference:
        for raw in seeds.split(","):
            seed = int(raw, 0)
            ops = program(vlen, seed)
            dut._log.info(
                "Integer Spike VLEN %d seed %#x instructions %d", vlen, seed, len(ops)
            )
            h = SpikeStream(dut, seed, reference)
            await h.bench.reset()
            await h.transfer(True)
            await h.program(ops)
            await h.transfer(False)
            assert len(h.issues) == len(ops)
            dut._log.info(
                "Matched %d Spike instructions, %d writes, seed %#x",
                len(h.issues),
                h.writes,
                seed,
            )
