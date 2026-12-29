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

"""Generate mixed TestRIG traces within Sail's implemented instruction set."""

import random
from pathlib import Path

from testrig import fp_ext, vector
from testrig.run_stats import MAX_REQUEST_WORDS
from testrig.vector_segments import _enc_store, _enc_vmem, _enc_vsetivli

BASE = 9
DATA = 5
AVL = 7
VL = 12
RESULT = 10
STRIDE = 6
DESTINATION = 24
SOURCE_A = 8
SOURCE_B = 16
FENCE = 0x0330000F
FFLAGS = 0x001
FRM = 0x002
VSTART = 0x008
LMUL_CODE = {-3: 5, -2: 6, -1: 7, 0: 0, 1: 1, 2: 2, 3: 3}
MEMORY = ("bram", "ddr")
FP16_VALUES = (0x0000, 0x8000, 0x0001, 0x03FF, 0x3C00, 0x7BFF, 0x7C00, 0x7D00, 0x7E00)
BF16_VALUES = (0x0000, 0x8000, 0x0001, 0x007F, 0x3F80, 0x7F7F, 0x7F80, 0x7FA0, 0x7FC0)
FP32_VALUES = (0x00000001, 0x3F808000, 0xBF808000, 0x7F7FFFFF, 0x7F800001, 0x7FC00000)
HALF_OPS = (
    ("vfadd", 0),
    ("vfsub", 2),
    ("vfmul", 0x24),
    ("vfdiv", 0x20),
    ("vfmin", 4),
    ("vfmax", 6),
)


class _Trace:
    """Emit instructions and attach checks to observable RVFI replies."""

    def __init__(self, rng: random.Random, vlen: int, memory: str) -> None:
        """Initialize the vector context, data base and mask."""
        self.rng = rng
        self.vlen = vlen
        self.lines = [f"# VLEN {vlen}, {memory} data addresses", ".noshrink"]
        self.instructions = 0
        self.li(DATA, vector.MSTATUS_FS_DIRTY | vector.MSTATUS_VS_DIRTY)
        self.emit(vector._csrrs(0, vector.CSR_MSTATUS, DATA), "csrs mstatus, t0")
        self.emit(vector._csrrs(RESULT, vector.CSR_VLENB, 0), "csrr a0, vlenb", trap=0)
        self.check("rd_wdata", vlen // 8, "configured vector length")
        # Select a page per trace and keep every access within it.
        page = rng.randrange(8, 64)
        if memory == "ddr":
            # LUI sign extends on RV64; form the unsigned DDR base in two steps.
            self.emit(vector._lui(BASE, 0x40000 + page), "lui s1, DDR page / 2")
            self.emit(vector._i_type(0x13, 1, BASE, BASE, 1), "slli s1, s1, 1")
        else:
            self.emit(vector._lui(BASE, page), "lui s1, BRAM page")
        self.configure(8, 0)
        self.fill(0, rng.getrandbits(8), vary_lanes=True)

    def emit(self, word: int, text: str, *, trap: int | None = None) -> None:
        size = 4 if word & 3 == 3 else 2
        self.lines.append(f".{size}byte 0x{word:0{size * 2}x}  # {text}")
        self.instructions += 1
        if trap is not None:
            self.check("trap", trap, text)

    def check(self, field: str, value: int, text: str) -> None:
        self.lines.append(f'.assert {field} == {value:#x} "{text}"')

    def li(self, rd: int, value: int) -> None:
        """Load a sign-extended 32-bit value."""
        low = (value + 0x800) % 0x1000 - 0x800
        high = ((value - low) >> 12) & 0xFFFFF
        if not high:
            self.emit(vector._addi(rd, 0, low), f"addi x{rd}, zero, {low}")
        else:
            self.emit(vector._lui(rd, high), f"lui x{rd}, {high:#x}")
            if low:
                # ADDIW truncates before sign extension at the positive limit.
                self.emit(
                    vector._i_type(0x1B, 0, rd, rd, low), f"addiw x{rd}, x{rd}, {low}"
                )

    def vlmax(self, sew: int, group: int) -> int:
        return self.vlen * (1 << (3 + group)) // (8 * sew)

    def configure(
        self,
        sew: int,
        group: int,
        avl: int | None = None,
        *,
        tail_agnostic: bool = False,
        mask_agnostic: bool = False,
    ) -> None:
        vtype = (vector.SEW_FIELD[sew] << 3) | LMUL_CODE[group]
        vtype |= (int(tail_agnostic) << 6) | (int(mask_agnostic) << 7)
        policies = (
            f"{'ta' if tail_agnostic else 'tu'},{'ma' if mask_agnostic else 'mu'}"
        )
        if avl is None:
            word = vector._vsetvli(VL, 0, vtype)
        elif avl <= 31:
            word = _enc_vsetivli(VL, avl, vtype)
        else:
            self.li(AVL, avl)
            word = vector._vsetvli(VL, AVL, vtype)
        expected_vl = self.vlmax(sew, group) if avl is None else avl
        requested = "VLMAX" if avl is None else str(avl)
        self.emit(
            word, f"set e{sew}, LMUL 2^{group}, {policies}, AVL {requested}", trap=0
        )
        self.check("rd_wdata", expected_vl, "configured active length")

    def fill(self, reg: int, value: int, *, vary_lanes: bool = False) -> None:
        self.li(DATA, value)
        if vary_lanes:
            self.emit(vector._op_v(0x14, 1, 0, 17, 2, reg), f"vid.v v{reg}")
            self.emit(
                vector._op_v(0x0B, 1, reg, DATA, 4, reg), f"vxor.vx v{reg}, v{reg}, t0"
            )
        else:
            self.emit(vector._op_v(0x17, 1, 0, DATA, 4, reg), f"vmv.v.x v{reg}, t0")

    def fp_status(self) -> None:
        self.emit(vector._csrwi(FRM, self.rng.randrange(5)), "set frm")
        self.emit(vector._csrwi(FFLAGS, self.rng.choice((0, 0, 1))), "seed fflags")

    def read_flags(self) -> None:
        self.emit(vector._csrrs(RESULT, FFLAGS, 0), "csrr a0, fflags", trap=0)

    def read_memory(self, size: int) -> None:
        width = min(8, size)
        funct3, name = {1: (4, "lbu"), 2: (5, "lhu"), 4: (6, "lwu"), 8: (3, "ld")}[
            width
        ]
        for offset in range(0, size, width):
            self.emit(
                vector._i_type(0x03, funct3, RESULT, BASE, offset),
                f"{name} a0, {offset}(s1)",
                trap=0,
            )

    def store_result(self, sew: int, vm: int = 1) -> None:
        self.emit(
            _enc_vmem(True, 1, 0, vm, 0, BASE, sew, DESTINATION),
            f"vse{sew}.v v{DESTINATION}, (s1)",
            trap=0,
        )

    def read_vector(
        self,
        sew: int,
        group: int,
        *,
        active_vl: int | None = None,
        vm: int = 1,
        read_tail: bool = False,
    ) -> None:
        """Expose defined vector elements through integer destinations."""
        self.configure(sew, group, active_vl)
        if active_vl is None and vm:
            self.emit(
                vector._op_v(0x10, 1, DESTINATION, 0, 2, RESULT),
                f"vmv.x.s a0, v{DESTINATION}",
                trap=0,
            )
        self.store_result(sew, vm)
        if read_tail and active_vl is not None and active_vl < self.vlmax(sew, group):
            # An unmasked store observes the undisturbed tail. vstart excludes
            # the active prefix, including its mask-agnostic lanes.
            self.configure(sew, group)
            self.li(DATA, active_vl)
            self.emit(
                vector._i_type(0x73, 1, 0, DATA, VSTART), "csrw vstart, t0", trap=0
            )
            self.store_result(sew)
        self.emit(FENCE, "fence rw,rw")
        self.read_memory(self.vlmax(sew, group) * sew // 8)

    def sample_vl(self, sew: int, group: int) -> int:
        limit = self.vlmax(sew, group)
        return self.rng.choice((0, 1, limit - 1, limit, self.rng.randrange(limit + 1)))


def _half(trace: _Trace) -> None:
    group = trace.rng.randint(-2, 3)
    trace.configure(16, group)
    trace.fill(SOURCE_A, trace.rng.choice(FP16_VALUES), vary_lanes=True)
    trace.fill(SOURCE_B, trace.rng.choice(FP16_VALUES))
    trace.fill(DESTINATION, trace.rng.getrandbits(16))
    vl = trace.sample_vl(16, group)
    tail_agnostic = bool(trace.rng.randrange(2))
    mask_agnostic = bool(trace.rng.randrange(2))
    name, funct6 = trace.rng.choice(HALF_OPS)
    vm = trace.rng.randrange(2)
    masked_readback = mask_agnostic and not vm
    if tail_agnostic or masked_readback:
        # Preserve a defined memory value wherever the result store skips lanes.
        trace.store_result(16)
    trace.configure(
        16, group, vl, tail_agnostic=tail_agnostic, mask_agnostic=mask_agnostic
    )
    trace.fp_status()
    trace.emit(
        vector._op_v(funct6, vm, SOURCE_A, SOURCE_B, 1, DESTINATION),
        f"{name}.vv",
        trap=0,
    )
    trace.read_flags()
    # The memory readback only stores defined lanes under an agnostic policy.
    trace.read_vector(
        16,
        group,
        active_vl=vl if tail_agnostic or masked_readback else None,
        vm=0 if masked_readback else 1,
        read_tail=masked_readback and not tail_agnostic,
    )


def _scalar_bfloat(trace: _Trace) -> None:
    trace.li(DATA, trace.rng.choice(FP32_VALUES))
    trace.emit(fp_ext.op_fp(fp_ext.FMV_W_X, 0, DATA, 0, 1), "fmv.w.x f1, t0")
    trace.fp_status()
    rm = trace.rng.choice((0, 1, 2, 3, 4, 7))
    trace.emit(fp_ext.op_fp(0x22, 8, 1, rm, 2), "fcvt.bf16.s f2, f1", trap=0)
    trace.emit(fp_ext.op_fp(fp_ext.FMV_X_D, 0, 2, 0, RESULT), "fmv.x.d a0, f2", trap=0)
    trace.read_flags()
    trace.emit(fp_ext.op_fp(0x20, 6, 2, 0, 3), "fcvt.s.bf16 f3, f2", trap=0)
    trace.emit(fp_ext.op_fp(fp_ext.FMV_X_D, 0, 3, 0, RESULT), "fmv.x.d a0, f3", trap=0)
    trace.read_flags()


def _bfloat(trace: _Trace) -> None:
    group = trace.rng.randint(-2, 2)
    subop = trace.rng.choice(("widen", "narrow", "vv", "vf"))
    dst_sew, dst_group = (16, group) if subop == "narrow" else (32, group + 1)
    src_sew, src_group = (32, group + 1) if subop == "narrow" else (16, group)
    trace.configure(dst_sew, dst_group)
    trace.fill(DESTINATION, trace.rng.getrandbits(dst_sew))
    trace.configure(src_sew, src_group)
    values = BF16_VALUES if src_sew == 16 else FP32_VALUES
    trace.fill(SOURCE_A, trace.rng.choice(values), vary_lanes=True)
    if subop == "vv":
        trace.fill(SOURCE_B, trace.rng.choice(BF16_VALUES))
    elif subop == "vf":
        # Sail widens the scalar before checking active elements. Finite values
        # keep that step from setting NV on an inactive signaling NaN.
        trace.li(DATA, trace.rng.choice(BF16_VALUES[:6]))
        trace.emit(fp_ext.op_fp(fp_ext.FMV_H_X, 0, DATA, 0, 6), "fmv.h.x f6, t0")
    trace.configure(16, group, trace.sample_vl(16, group))
    trace.fp_status()
    vm = trace.rng.randrange(2)
    funct6, funct3, field, name = {
        "widen": (0x12, 1, 13, "vfwcvtbf16.f.f.v"),
        "narrow": (0x12, 1, 29, "vfncvtbf16.f.f.w"),
        "vv": (0x3B, 1, SOURCE_B, "vfwmaccbf16.vv"),
        "vf": (0x3B, 5, 6, "vfwmaccbf16.vf"),
    }[subop]
    trace.emit(
        vector._op_v(funct6, vm, SOURCE_A, field, funct3, DESTINATION), name, trap=0
    )
    trace.read_flags()
    trace.read_vector(dst_sew, dst_group)


def _crypto(trace: _Trace) -> None:
    # Use whole, nonoverlapping element groups and vstart = 0.
    name, sew, bits, opcode, funct6, funct3, field = trace.rng.choice(
        (
            ("vclmul.vv", 64, 64, 0x57, 0x0C, 2, SOURCE_B),
            ("vclmulh.vv", 64, 64, 0x57, 0x0D, 2, SOURCE_B),
            ("vaesem.vv", 32, 128, 0x77, 0x28, 2, 2),
            ("vgmul.vv", 32, 128, 0x77, 0x28, 2, 17),
            ("vsha2ms.vv", 64, 256, 0x77, 0x2D, 2, SOURCE_B),
            ("vsha2ms.vv", 32, 128, 0x77, 0x2D, 2, SOURCE_B),
        )
    )
    min_lmul = (max(1, bits // trace.vlen) - 1).bit_length()
    group = trace.rng.randint(min_lmul, 3)
    trace.configure(sew, group)
    for reg in (SOURCE_A, SOURCE_B, DESTINATION):
        trace.fill(reg, trace.rng.getrandbits(32), vary_lanes=True)
    elements = bits // sew
    vl = trace.rng.randint(1, trace.vlmax(sew, group) // elements) * elements
    trace.configure(sew, group, vl)
    vm = trace.rng.randrange(2) if opcode == 0x57 else 1
    word = vector._op_v(funct6, vm, SOURCE_A, field, funct3, DESTINATION)
    trace.emit((word & ~0x7F) | opcode, name, trap=0)
    trace.read_vector(sew, group)


def _memory(trace: _Trace) -> None:
    sew = trace.rng.choice((8, 16, 32, 64))
    group = trace.rng.randint(vector.SEW_FIELD[sew] - 3, 3)
    lanes = min(8, trace.vlmax(sew, group))
    stride = (sew // 8) * trace.rng.choice((1, 2))
    size = (lanes * stride + 7) & ~7
    for offset in range(0, size, 8):
        trace.li(DATA, trace.rng.getrandbits(32))
        trace.emit(_enc_store(DATA, BASE, offset, 3), f"sd t0, {offset}(s1)")
    trace.configure(sew, group)
    trace.fill(DESTINATION, trace.rng.getrandbits(32))
    trace.configure(sew, group, lanes)
    trace.li(STRIDE, stride)
    trace.emit(
        _enc_vmem(False, 1, 2, trace.rng.randrange(2), STRIDE, BASE, sew, DESTINATION),
        f"vlse{sew}.v",
        trap=0,
    )
    trace.read_vector(sew, group)


def _compressed_and_cmo(trace: _Trace) -> None:
    halfword = bool(trace.rng.randrange(2))
    offset = trace.rng.randrange(0, 4, 2 if halfword else 1)
    imm = ((offset & 1) << 6) | ((offset >> 1) << 5)
    fields = (1 << 7) | imm | (2 << 2)  # rs1' = s1, rd'/rs2' = a0
    trace.li(RESULT, trace.rng.getrandbits(32))
    store, name = (0x8C00, "c.sh") if halfword else (0x8800, "c.sb")
    trace.emit(store | fields, f"{name} a0, {offset}(s1)", trap=0)
    op = trace.rng.choice(("clean", "flush", "inval"))
    # Dirty-line invalidation is not required to write back the new byte.
    ops = ("clean", "inval") if op == "inval" else (op,)
    for name in ops:
        imm12 = {"inval": 0, "clean": 1, "flush": 2}[name]
        trace.emit(vector._i_type(0x0F, 2, 0, BASE, imm12), f"cbo.{name} (s1)", trap=0)
    load, name = (
        trace.rng.choice(((0x8400, "c.lhu"), (0x8440, "c.lh")))
        if halfword
        else (0x8000, "c.lbu")
    )
    trace.emit(load | fields, f"{name} a0, {offset}(s1)", trap=0)
    trace.emit(0x9C61 | (2 << 7) | (5 << 2), "c.not a0", trap=0)
    mop = trace.rng.randrange(1, 16, 2)
    trace.emit(0x6001 | (mop << 7), f"c.mop.{mop}", trap=0)


def _fault(trace: _Trace) -> None:
    # 0x40000 is immediately above the Sail/FROST low-BRAM aperture.
    trace.emit(vector._lui(STRIDE, 0x40), "lui t1, 0x40")
    choice = trace.rng.randrange(3)
    tval = 0x40000
    if choice == 0:
        trace.configure(32, 0, 1)
        trace.emit(
            _enc_vmem(False, 1, 0, 1, 0, STRIDE, 32, DESTINATION),
            "faulting vle32.v",
            trap=1,
        )
        cause = 5
    elif choice == 1:
        trace.emit(vector._i_type(0x0F, 2, 0, STRIDE, 4), "faulting cbo.zero", trap=1)
        cause = 7
    else:
        trace.configure(32, 1, 1)
        tval = vector._op_v(0, 1, SOURCE_A, SOURCE_B, 0, DESTINATION + 1)
        trace.emit(tval, "misgrouped vadd.vv", trap=1)
        cause = 2
    trace.emit(vector._csrrs(RESULT, 0x342, 0), "csrr a0, mcause", trap=0)
    trace.check("rd_wdata", cause, "exception cause")
    trace.emit(vector._csrrs(RESULT, 0x343, 0), "csrr a0, mtval", trap=0)
    trace.check("rd_wdata", tval, "exception value")


STRANDS = (
    _half,
    _bfloat,
    _scalar_bfloat,
    _crypto,
    _memory,
    _compressed_and_cmo,
    _fault,
)


def write_tests(
    directory: Path,
    count: int,
    seed: int,
    vlen: int,
    memory: str,
    groups: int,
) -> list[Path]:
    """Write seeded mixed programs with shuffled instruction-family groups."""
    if vlen not in vector.VECTOR_LENGTHS or memory not in MEMORY:
        raise ValueError("unsupported vector or memory configuration")
    if count < 1 or groups < 1:
        raise ValueError("test and group counts must be positive")
    rng = random.Random(seed)
    directory.mkdir(parents=True, exist_ok=False)
    schedule = list(STRANDS)
    paths = []
    for index in range(count):
        trace = _Trace(rng, vlen, memory)
        for strand_index in range(index * groups, (index + 1) * groups):
            slot = strand_index % len(schedule)
            if slot == 0:
                rng.shuffle(schedule)
            strand = schedule[slot]
            trace.lines.append(f"# {strand.__name__.lstrip('_')}")
            strand(trace)
            if trace.instructions > MAX_REQUEST_WORDS:
                raise ValueError(f"trace {index} exceeds {MAX_REQUEST_WORDS} DII words")
        path = directory / f"campaign_{seed}_{index:05d}.S"
        path.write_text("\n".join(trace.lines) + "\n", encoding="utf-8")
        paths.append(path)
    return paths
