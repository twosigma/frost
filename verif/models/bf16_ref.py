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

"""Independent raw-instruction and integer arithmetic oracle for RISC-V BF16."""

from collections.abc import Callable
from dataclasses import dataclass, replace

NV, DZ, OF, UF, NX = 16, 8, 4, 2, 1
WIDEN, NARROW, VV, VF = (
    "vfwcvtbf16.f.f.v",
    "vfncvtbf16.f.f.w",
    "vfwmaccbf16.vv",
    "vfwmaccbf16.vf",
)
SW, SN = "fcvt.s.bf16", "fcvt.bf16.s"
ENCODINGS = {
    WIDEN: (0xFC0FF07F, 0x48069057),
    NARROW: (0xFC0FF07F, 0x480E9057),
    VV: (0xFC00707F, 0xEC001057),
    VF: (0xFC00707F, 0xEC005057),
    SW: (0xFFF0007F, 0x40600053),
    SN: (0xFFF0007F, 0x44800053),
}
# Narrow registers, wide registers and elements per 64 VLEN bits.
GROUPS = {6: (1, 1, 1), 7: (1, 1, 2), 0: (1, 2, 4), 1: (2, 4, 8), 2: (4, 8, 16)}
Check = Callable[[str, int, int, int, int], tuple[int, int]]


def decode(word: int) -> str | None:
    """Identify BF16 only. Neighbors retain their own ISA rules."""
    return next(
        (op for op, (mask, bits) in ENCODINGS.items() if word & mask == bits), None
    )


def fields(word: int) -> tuple[int, int, int, bool]:
    """Extract vd, vs2, vs1 or selector, and vm."""
    return word >> 7 & 31, word >> 20 & 31, word >> 15 & 31, bool(word & (1 << 25))


def disassemble(word: int) -> str:
    """Print the exact registers and operand roles in a probe."""
    op = decode(word)
    d, a, b, vm = fields(word)
    if not op:
        return f".word 0x{word:08x}"
    if op in (SW, SN):
        return f"{op} f{d}, f{b}, rm={word >> 12 & 7}"
    rhs = f"v{b}, " if op == VV else f"f{b}, " if op == VF else ""
    return f"{op} v{d}, {rhs}v{a}" + ("" if vm else ", v0.t")


def box(x: int, width: int) -> int:
    """Box a raw scalar result in FLEN=64."""
    return (2**64 - 2**width) | x


def unbox(x: int, width: int) -> int:
    """Treat a malformed source as a quiet NaN of the requested format."""
    if x >> width != (1 << (64 - width)) - 1:
        return 0x7FC0 if width == 16 else 0x7FC00000
    return x % (1 << width)


@dataclass(frozen=True)
class Number:
    """Exact signed finite coefficient, exponent and special case class."""

    negative: bool
    m: int
    e: int
    nan: bool
    snan: bool
    inf: bool

    @classmethod
    def unpack(cls, x: int, p: int) -> "Number":
        """Decode p-bit precision with an eight-bit exponent."""
        exponent = (x >> (p - 1)) & 255
        implicit = 1 << (p - 1)
        f = x % implicit
        nan = exponent == 255 and f != 0
        return cls(
            bool(x >> (p + 7)),
            f + implicit * (exponent != 0),
            max(1, exponent) - 127,
            nan,
            nan and f < implicit // 2,
            exponent == 255 and f == 0,
        )


def rounded(z: int, negative: bool, p: int, rm: int) -> tuple[int, int]:
    """Round a nonnegative magnitude in units of 2^-266 in two independent ways."""
    sign = int(negative) << (p + 7)
    if z == 0:
        return sign, 0
    h = z.bit_length() - 267
    outward = (rm == 2 and negative) or (rm == 3 and not negative)

    def units(e: int) -> tuple[int, bool]:
        shift = e - p + 267
        q, r = divmod(z << max(-shift, 0), 1 << max(shift, 0))
        half = (r * 2) - (1 << max(shift, 0))
        inc = (outward and r != 0) or (
            rm in (0, 4) and (half > 0 or (half == 0 and (rm == 4 or bool(q & 1))))
        )
        return q + inc, r != 0

    unlimited, _ = units(h)
    exponent = h + (unlimited == (1 << p))
    if exponent > 127:
        inf = 255 << (p - 1)
        return sign | (inf if rm in (0, 4) or outward else inf - 1), OF | NX
    stored, inexact = units(max(h, -126))
    bits = (max(h + 126, 0) << (p - 1)) + stored
    return sign | bits, (NX | (UF if exponent < -126 else 0)) if inexact else 0


def arithmetic(op: str, a: int, b: int = 0, c: int = 0, rm: int = 0) -> tuple[int, int]:
    """Compute one active result with arbitrary precision integers and no host FP."""
    assert 0 <= rm <= 4
    if op in (SW, SN, WIDEN, NARROW):
        p = 24 if op in (SN, NARROW) else 8
        x = Number.unpack(a, p)
        if x.nan:
            return (0x7FC0 if p == 24 else 0x7FC00000), NV if x.snan else 0
        if x.inf:
            return (a >> 16 if p == 24 else a << 16), 0
        return rounded(x.m << (x.e + 267 - p), x.negative, 32 - p, rm)
    assert op in (VV, VF)
    x, y, t = Number.unpack(a, 8), Number.unpack(b, 8), Number.unpack(c, 24)
    prod_sign = x.negative != y.negative
    invalid = x.snan or y.snan or t.snan or (x.inf and y.m == 0) or (y.inf and x.m == 0)
    infinite = (x.inf or y.inf) and not (x.nan or y.nan)
    invalid |= infinite and t.inf and prod_sign != t.negative
    if invalid or x.nan or y.nan or t.nan:
        return 0x7FC00000, NV if invalid else 0
    if infinite or t.inf:
        return (
            0xFF800000 if (prod_sign if infinite else t.negative) else 0x7F800000
        ), 0
    product = (x.m * y.m) << (x.e + y.e + 252)
    addend = t.m << (t.e + 243)
    total = (-product if prod_sign else product) + (-addend if t.negative else addend)
    negative = (
        total < 0 if total else (prod_sign if prod_sign == t.negative else rm == 2)
    )
    return rounded(abs(total), negative, 24, rm)


@dataclass(frozen=True)
class Shape:
    """Storage spans and byte widths for an accepted vector word."""

    dest: range
    a: range
    b: range
    dw: int
    aw: int
    mixed: bool
    vm: bool

    def masks(self) -> tuple[int, int]:
        """Compute whole-register reservations even on an empty body."""
        wr = sum(1 << r for r in self.dest)
        rw = wr | sum(1 << r for r in set(self.a) | set(self.b))
        return rw | int(not self.vm), wr


def geometry(word: int, vt: int, vl: int, start: int, vlen: int = 256) -> Shape | None:
    """Apply an interval oracle only to recognized BF16 vector forms."""
    op = decode(word)
    assert op in (WIDEN, NARROW, VV, VF)
    lm = vt & 7
    if vt >> 8 or (vt >> 3 & 7) != 1 or lm not in GROUPS:
        return None
    narrow, wide, scale = GROUPS[lm]
    limit = scale * vlen // 64
    if not (0 <= start < limit and 0 <= vl <= limit):
        return None
    d, a, b, vm = fields(word)
    dn, an = (narrow, wide) if op == NARROW else (wide, narrow)
    dst, src = range(d, d + dn), range(a, a + an)
    second = range(b, b + narrow) if op == VV else range(0)
    for group in (dst, src, second):
        if group and (
            group.start % len(group) or group.stop > 32 or (not vm and 0 in group)
        ):
            return None
    overlap = bool(set(dst).intersection(src))
    if op in (VV, VF) and (overlap or set(dst).intersection(second)):
        return None
    if op == NARROW and overlap and d != a:
        return None
    if op == WIDEN and overlap and (lm >= 6 or dst.stop != src.stop):
        return None
    return Shape(
        dst,
        src,
        second,
        2 if op == NARROW else 4,
        4 if op == NARROW else 2,
        overlap,
        vm,
    )


@dataclass(frozen=True)
class Image:
    """Immutable architectural state. VRF bytes are little endian in register order."""

    vrf: bytes = bytes(1024)
    fp: tuple[int, ...] = (0,) * 32
    vt: int = 8
    vl: int = 1
    start: int = 0
    frm: int = 0
    flags: int = 0
    vxrm: int = 0
    vxsat: int = 0
    pc: int = 0x80000000
    fs: int = 3
    vs: int = 3

    @property
    def size(self) -> int:
        """Return vlenb."""
        return len(self.vrf) // 32

    def read(self, reg: int, i: int, width: int) -> int:
        """Read one element from the frozen pre-image."""
        index = reg * self.size + i * width
        return int.from_bytes(self.vrf[index : index + width], "little")

    def active(self, i: int, vm: bool) -> bool:
        """Use the original mask, even when an unmasked result targets v0."""
        return self.start <= i < self.vl and (
            vm or bool(self.vrf[i // 8] & (1 << (i % 8)))
        )


@dataclass(frozen=True)
class Outcome:
    """Trap tuple is cause, epc, tval. Writes maps byte offsets to active data."""

    after: Image
    trap: tuple[int, int, int] | None
    writes: dict[int, int]
    shape: Shape | None = None
    delta: int = 0


def execute(
    word: int,
    old: Image,
    row: str = "111",
    *,
    vector: bool = True,
    check: Check | None = None,
) -> Outcome:
    """Execute one BF16 word, optionally checking SoftFloat on every active operation."""
    op = decode(word)
    assert op is not None, disassemble(word)
    fault = Outcome(old, (2, old.pc, word), {})
    if not old.fs:
        return fault
    d, a, b, vm = fields(word)
    scalar = op in (SW, SN)
    mode = (word >> 12 & 7) if scalar else 7
    rm = old.frm if mode == 7 else mode
    if rm > 4:
        return fault

    def evaluate(x: int, y: int = 0, z: int = 0) -> tuple[int, int]:
        value = arithmetic(op, x, y, z, rm)
        if check:
            other = check(op, x, y, z, rm)
            assert value == other, (op, x, y, z, rm, value, other)
        return value

    if scalar:
        if row[0] != "1":
            return fault
        width = 16 if op == SW else 32
        result, flags = evaluate(unbox(old.fp[b], width))
        registers = list(old.fp)
        registers[d] = box(result, 48 - width)
        return Outcome(
            replace(
                old, fp=tuple(registers), flags=old.flags | flags, pc=old.pc + 4, fs=3
            ),
            None,
            {},
            delta=flags,
        )
    if not vector or not old.vs or row[1] != "1" or (op in (VV, VF) and row != "111"):
        return fault
    shape = geometry(word, old.vt, old.vl, old.start, old.size * 8)
    if not shape:
        return fault
    flags = 0
    writes: dict[int, int] = {}
    result_bytes = bytearray(old.vrf)
    for i in range(old.start, old.vl):
        if not old.active(i, vm):
            continue
        x = old.read(a, i, shape.aw)
        y = old.read(b, i, 2) if op == VV else unbox(old.fp[b], 16) if op == VF else 0
        z = old.read(d, i, 4) if op in (VV, VF) else 0
        value, raised = evaluate(x, y, z)
        flags |= raised
        offset = d * old.size + i * shape.dw
        payload = value.to_bytes(shape.dw, "little")
        result_bytes[offset : offset + shape.dw] = payload
        writes.update(enumerate(payload, offset))
    return Outcome(
        replace(
            old,
            vrf=bytes(result_bytes),
            start=0,
            pc=old.pc + 4,
            flags=old.flags | flags,
            vs=3,
            fs=3 if flags else old.fs,
        ),
        None,
        writes,
        shape,
        flags,
    )


def check_vrf(
    old: Image, expected: Outcome, got: bytes | bytearray, *, isa: bool = False
) -> None:
    """Allow whole-element ones only for ISA agnostic regions on a nonempty body."""
    ref = expected.after.vrf
    shape = expected.shape
    if not isa or not shape or old.start >= old.vl:
        assert got == ref
        return
    lo = shape.dest.start * old.size
    hi = shape.dest.stop * old.size
    assert len(got) == len(ref) and got[:lo] == ref[:lo] and got[hi:] == ref[hi:]
    for i, at in enumerate(range(lo, hi, shape.dw)):
        actual = got[at : at + shape.dw]
        if actual == ref[at : at + shape.dw]:
            continue
        assert i >= old.start and not old.active(i, shape.vm)
        assert shape.mixed or old.vt & (64 if i >= old.vl else 128)
        assert actual == bytes([255]) * shape.dw


# Raw inputs, mode, fused result and per-operation exception delta.
MAC_CASES = (
    (0x7F80, 0, 0x7FC00000, 0, 0x7FC00000, NV),
    (0x7FC1, 0x7F80, 0xFF800000, 0, 0x7FC00000, 0),
    (0xFF80, 0x4000, 0x7F800000, 0, 0x7FC00000, NV),
    (0x3F80, 0x3F80, 0xBF800000, 2, 0x80000000, 0),
    (0x3F80, 0x3F80, 0xBF800000, 0, 0, 0),
    (0x8000, 0x3F80, 0x80000000, 3, 0x80000000, 0),
    (0x7F00, 0x4000, 0xFF7FFFFF, 0, 0x73800000, 0),
    (0x0080, 0x3380, 1, 0, 2, UF | NX),
    (1, 1, 0x3F800000, 3, 0x3F800001, NX),
    (0x7F7F, 0x7F7F, 0, 1, 0x7F7FFFFF, OF | NX),
    (0x8001, 1, 0x3F800000, 2, 0x3F7FFFFF, NX),
    (0x8001, 1, 0x3F800000, 0, 0x3F800000, NX),
    (0x0080, 0x3380, 0x007FFFFF, 0, 0x00800000, UF | NX),
    (0x0080, 0x33C0, 0x007FFFFF, 0, 0x00800000, NX),
)
CONVERSIONS = (
    (WIDEN, 1, 0, 0x10000, 0),
    (WIDEN, 0x7F, 0, 0x007F0000, 0),
    (WIDEN, 0x8000, 0, 0x80000000, 0),
    (WIDEN, 0x7F81, 0, 0x7FC00000, NV),
    (WIDEN, 0xFFC1, 0, 0x7FC00000, 0),
    (NARROW, 0x3F808000, 0, 0x3F80, NX),
    (NARROW, 0x3F808000, 4, 0x3F81, NX),
    (NARROW, 0x3F818000, 0, 0x3F82, NX),
    (NARROW, 0x00010000, 0, 1, 0),
    (NARROW, 0x00008000, 0, 0, UF | NX),
    (NARROW, 0x00008000, 4, 1, UF | NX),
    (NARROW, 0x80000001, 2, 0x8001, UF | NX),
    (NARROW, 0x80000001, 3, 0x8000, UF | NX),
    (NARROW, 0x007F8000, 0, 0x80, UF | NX),
    (NARROW, 0x007FC000, 0, 0x80, NX),
    (NARROW, 0x7F7FFFFF, 0, 0x7F80, OF | NX),
    (NARROW, 0x7F7FFFFF, 1, 0x7F7F, NX),
    (NARROW, 0xFF800001, 0, 0x7FC0, NV),
    (NARROW, 0xFFC12345, 0, 0x7FC0, 0),
)


def probe(
    word: int,
    *,
    vt: int = 8,
    vl: int = 1,
    start: int = 0,
    flags: int = 0,
    vlen: int = 256,
) -> Image:
    """Make a fresh register image for the directed instruction and alias cases."""
    size = vlen // 8
    regs = bytearray((i * 73 + 17) & 255 for i in range(32 * size))
    regs[:size] = bytes(size)
    fp = [box(0x3F80, 16)] * 32
    if decode(word) == SN:
        fp[2] = box(0x3F808000, 32)
    if word == 0xEC405457:
        fp[0] = box(0x7F81, 16)
    for r, x in (
        (2, 0x3F808000),
        (4, 0x3F80 if decode(word) == WIDEN else 0x4000),
        (6, 0x3F80),
        (8, 0x3F800000),
    ):
        regs[size * r : size * r + 4] = x.to_bytes(4, "little")
    if word in (0x48A69457, 0x488E9457, 0x49069457, 0x490E9457):
        regs[0] = 2
        regs[10 * size + 2 : 10 * size + 4] = bytes.fromhex("803f")
        regs[8 * size + 4 : 8 * size + 8] = bytes.fromhex("0080803f")
    return Image(bytes(regs), tuple(fp), vt, vl, start, flags=flags)
