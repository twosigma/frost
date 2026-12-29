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

"""Bit-exact architectural reference for the Integrated Matrix Extension (Zvvm 0.9.0)."""

from collections.abc import Callable
from fractions import Fraction

XLEN_MASK = (1 << 64) - 1
M32 = 0xFFFFFFFF
FULL_VRF_MASK = 0xFFFFFFFF
VILL = 1 << 63

VLENS = (128, 256, 512)
SEWS = (8, 16, 32, 64)
LMULS = (1, 2, 4, 8)

NX, UF, OF, DZ, NV = 1, 2, 4, 8, 16
CNAN, INF, MAXF = 0x7FC00000, 0x7F800000, 0x7F7FFFFF
RNE, RTZ, RDN, RUP, RMM, RTO = range(6)
FP_MODES = {"RNE": RNE, "RTZ": RTZ, "RDN": RDN, "RUP": RUP, "RMM": RMM}
_FP_BIAS = 700

MATRIX_OPS = {
    (0x39, 0): "vwmmacc.vv",
    (0x3A, 0): "vqmmacc.vv",
    (0x3B, 0): "v8wmmacc.vv",
    (0x15, 1): "vfwmmacc.vv",
}
TILE_OPS = {
    (0x07, 0): "vmtl.v",
    (0x27, 0): "vmts.v",
    (0x07, 1): "vmttl.v",
    (0x27, 1): "vmtts.v",
}


def log2(x: int) -> int:
    """Return exact log2 of a positive power of two."""
    if x <= 0 or (x & (x - 1)) != 0:
        raise ValueError(f"not a positive power of two: {x}")
    return x.bit_length() - 1


def frost_lambda(sew: int) -> int:
    """Return the supported Zvvm lambda for a legal SEW (4, 2, 1, 1)."""
    if sew not in SEWS:
        raise ValueError(f"unsupported SEW: {sew}")
    return max(1, 32 // sew)


def lambda_code(sew: int) -> int:
    """Return the vtype[62:60] encoding for a legal SEW (3, 2, 1, 1)."""
    return {8: 3, 16: 2, 32: 1, 64: 1}.get(sew, 0)


# ------------------------------------------------------------------ encodings
def matrix_word(op: str, vd: int, vs1: int, vs2: int, vm: int = 1) -> int:
    """Encode a Zvvm 0.9.0 matrix multiply-accumulate instruction word."""
    lookup = {name: key for key, name in MATRIX_OPS.items()}
    f6, f3 = lookup[op]
    return (
        (f6 << 26)
        | ((vm & 1) << 25)
        | ((vs2 & 31) << 20)
        | ((vs1 & 31) << 15)
        | (f3 << 12)
        | ((vd & 31) << 7)
        | 0x57
    )


def tile_word(
    store: bool,
    transpose: bool,
    override_code: int,
    vm: int,
    rs2: int,
    rs1: int,
    vd: int,
) -> int:
    """Encode a Zvvm 0.9.0 tile load or store instruction word."""
    return (
        ((override_code & 7) << 29)
        | (1 << 28)
        | (int(transpose) << 26)
        | ((vm & 1) << 25)
        | ((rs2 & 31) << 20)
        | ((rs1 & 31) << 15)
        | (7 << 12)
        | ((vd & 31) << 7)
        | (0x27 if store else 0x07)
    )


def vector_matrix_ok(insn: int, int_enabled: bool, bf16_enabled: bool) -> bool:
    """Match riscv_pkg::vector_matrix_ok(insn, int_enabled, bf16_enabled)."""
    if (insn & 0x7F) != 0x57 or not ((insn >> 25) & 1):
        return False
    f6 = (insn >> 26) & 0x3F
    f3 = (insn >> 12) & 7
    return (int_enabled and f3 == 0 and f6 in (0x39, 0x3A, 0x3B)) or (
        bf16_enabled and f3 == 1 and f6 == 0x15
    )


def vector_tile_ok(insn: int, tile_enabled: bool) -> bool:
    """Match riscv_pkg::vector_tile_ok(insn, tile_enabled)."""
    return (
        tile_enabled
        and (insn & 0x7F) in (0x07, 0x27)
        and ((insn >> 12) & 7) == 7
        and ((insn >> 27) & 3) == 2
    )


def decode_matrix(insn: int) -> str | None:
    """Return the matrix compute mnemonic for an unmasked Zvvm 0.9.0 word."""
    if not vector_matrix_ok(insn, True, True):
        return None
    return MATRIX_OPS[((insn >> 26) & 0x3F, (insn >> 12) & 7)]


def decode_tile(insn: int) -> str | None:
    """Return the tile memory mnemonic for a Zvvm 0.9.0 word."""
    if not vector_tile_ok(insn, True):
        return None
    return TILE_OPS[(insn & 0x7F, (insn >> 26) & 1)]


# ------------------------------------------------------------------ vtype state
def permitted_lambdas(vlen: int, sew: int) -> list[int]:
    """Return all spec-permitted lambda values for (VLEN, SEW)."""
    return [
        1 << k
        for k in range(7)
        if vlen % (sew << (2 * k)) == 0 and vlen // (sew << (2 * k)) in (1, 2, 4, 8, 16)
    ]


def select_lambda(cur: int, req: int, supported: list[int]) -> int:
    """Apply the Zvvm vtype lambda WARL selection rule."""
    if not supported:
        return 0
    if req == 0:
        return cur if cur in supported else max(supported)
    below = [x for x in supported if x <= req]
    return req if req in supported else (max(below) if below else min(supported))


def vtype_base_illegal(low8: int) -> bool:
    """Check ELEN=64 base legality of vtype[7:0]."""
    sew = (low8 >> 3) & 7
    lmul = low8 & 7
    if sew > 3 or lmul == 4:
        return True
    return lmul > 4 and (8 << sew) > (64 >> (8 - lmul))


def vtype_rule(
    cur: int,
    kind: str,
    value: int,
    supported: Callable[[int], list[int]] = lambda sew: [frost_lambda(sew)],
) -> int:
    """Compute architectural next vtype for kind in {'imm', 'reg'}."""
    low = value & 0xFF
    reserved = (
        (value >> 8)
        if kind == "imm"
        else (((value >> 8) & ((1 << 49) - 1)) | (value >> 63))
    )
    if reserved or vtype_base_illegal(low):
        return VILL
    cur_code = (cur >> 60) & 7
    cur_lam = 1 << (cur_code - 1) if cur_code else 0
    if kind == "imm":
        req, fmt = 0, (cur >> 57) & 7
    else:
        req_code = (value >> 60) & 7
        req = 1 << (req_code - 1) if req_code else 0
        fmt = (value >> 57) & 7
    lam = select_lambda(cur_lam, req, supported(8 << ((low >> 3) & 7)))
    return ((log2(lam) + 1 if lam else 0) << 60) | (fmt << 57) | low


class VtypeState:
    """Hardware vtype model storing vill, vtype[7:0], and {bs, altfmt_A, altfmt_B}."""

    def __init__(self, enabled: bool = True) -> None:
        """Initialize vtype state with vill set."""
        self.enabled = enabled
        self.vill = 1
        self.low = 0
        self.fmt = 0

    def reset(self) -> None:
        """Reset to vill=1 with all other fields cleared."""
        self.vill = 1
        self.low = 0
        self.fmt = 0

    def update(self, kind: str, value: int) -> int:
        """Apply a retiring vsetvli/vsetivli ('imm') or vsetvl ('reg') update."""
        illegal_mask = (
            (VILL | (((1 << 49) - 1) << 8)) if self.enabled else (((1 << 56) - 1) << 8)
        )
        full = value & (0x7FF if kind == "imm" else XLEN_MASK)
        vill = bool((full & illegal_mask) or vtype_base_illegal(full & 0xFF))
        self.vill = int(vill)
        self.low = 0 if vill else (full & 0xFF)
        if self.enabled:
            if vill:
                self.fmt = 0
            elif kind == "reg":
                self.fmt = (full >> 57) & 7
        return self.read()

    def read(self) -> int:
        """Return the 64-bit architectural vtype CSR value."""
        if self.vill:
            return VILL
        if not self.enabled:
            return self.low
        lam = lambda_code(8 << ((self.low >> 3) & 7))
        return (lam << 60) | (self.fmt << 57) | self.low

    @property
    def altfmt(self) -> int:
        """Return {altfmt_B, altfmt_A} exported from csr_file."""
        if not self.enabled or self.vill:
            return 0
        altfmt_a = (self.fmt >> 1) & 1
        altfmt_b = self.fmt & 1
        return (altfmt_b << 1) | altfmt_a

    @property
    def tracked(self) -> int:
        """Return the 9-bit dispatch-tracked {vill, vtype[7:0]}."""
        return (self.vill << 8) | self.low


# ------------------------------------------------------------------ legality
def group_mask(base: int, regs: int) -> int:
    """Return a bitmask of regs consecutive registers starting at base."""
    return ((1 << regs) - 1) << base


def aligned_mask(base: int, regs_log2: int) -> int:
    """Return the aligned register-group mask containing base."""
    size = 1 << regs_log2
    return group_mask(base & ~(size - 1), size)


def c_register_mask(vlen: int, vd: int) -> int:
    """Return the VLEN/32 aligned C-register reservation mask."""
    return aligned_mask(vd, log2(vlen // 32))


def matrix_dispatch_illegal(
    vlen: int,
    vill: int,
    vsew: int,
    vlmul: int,
    vd: int,
    vs1: int,
    vs2: int,
    vstart_nonzero: int,
) -> bool:
    """Check matrix compute dispatch legality (independent of VL)."""
    if vlen not in VLENS:
        return True
    ec = log2(vlen // 32)
    p0 = vlmul & 3
    ov = max(ec, p0)
    return bool(
        vill
        or vsew != 2
        or (vlmul & 4)
        or vstart_nonzero
        or (vd & ((1 << ec) - 1))
        or ((vs1 | vs2) & ((1 << p0) - 1))
        or ((vd >> ov) == (vs1 >> ov))
        or ((vd >> ov) == (vs2 >> ov))
    )


def matrix_head_illegal(
    vl: int, vlmul: int, vstart: int, is_bf16: bool, altfmt_a: int, altfmt_b: int
) -> bool:
    """Check committed-state matrix head legality (VL divisibility, vstart, altfmt)."""
    return bool(
        (vl & ((1 << (vlmul & 3)) - 1))
        or vstart
        or (is_bf16 and not (altfmt_a and altfmt_b))
    )


def tile_illegal(
    vlen: int,
    store: bool,
    override_code: int,
    vm: int,
    vd: int,
    vill: int,
    vsew: int,
    vlmul: int,
    vl: int,
) -> bool:
    """Check Zvvm 0.9.0 tile load/store legality (hardware form)."""
    if vlen not in VLENS or vill or vsew > 3 or (vlmul & 4):
        return True
    lam_log2 = max(0, 2 - vsew)
    group_log2 = lam_log2 + (vlmul & 3)
    return bool(
        override_code not in (0, lam_log2 + 1)
        or (vl & ((1 << group_log2) - 1))
        or (vd & ((1 << (vlmul & 3)) - 1))
        or (not store and not vm and vd == 0)
    )


def tile_reference_illegal(
    vlen: int,
    store: bool,
    override_code: int,
    vm: int,
    vd: int,
    vill: int,
    vsew: int,
    vlmul: int,
    vl: int,
) -> bool:
    """Check Zvvm 0.9.0 tile legality in the specification's check order."""
    if vlen not in VLENS or vill or vsew > 3 or vlmul not in (0, 1, 2, 3):
        return True
    lmul = 1 << vlmul
    sew = 8 << vsew
    supported = frost_lambda(sew)
    lam = supported if override_code == 0 else (1 << (override_code - 1))
    if lam != supported:
        return True
    if vl % (lam * lmul):
        return True
    if vd % lmul or vd + lmul > 32:
        return True
    return not store and not vm and vd == 0


# ------------------------------------------------------------------ tile layout
def tile_reg_idx(i: int, regs: int, row_elems: int, epr: int) -> int:
    """Map sequential element index i to a flat register-group element index."""
    line, e = divmod(i, row_elems * regs)
    return (e // row_elems) * epr + line * row_elems + (e % row_elems)


def tile_offset(order_preserving: bool, i: int, linesize: int, ld: int) -> int:
    """Compute memory element offset for sequential element i."""
    line, e = divmod(i, linesize)
    return (line * ld + e) if order_preserving else (e * ld + line)


def tile_linear_span_eligible(
    order_preserving: bool, lam: int, lmul: int, ld: int, lines: int, m: int
) -> bool:
    """Return True when an unmasked zero-vstart tile is a single linear span."""
    if order_preserving:
        return lmul == 1 and ld == lam
    return lam == 1 and (lmul == 1 or (ld == m and lines == m))


class TileWalk:
    """Two-step tile address and register-index recurrence."""

    def __init__(
        self,
        vlen: int,
        sew: int,
        lmul: int,
        order_preserving: bool,
        base: int,
        rs2: int,
    ) -> None:
        """Initialize the tile walk recurrence for one geometry and base address."""
        eew = sew // 8
        lam = frost_lambda(sew)
        self.epr = vlen // sew
        self.lam = lam
        self.linesize = lam * lmul
        self.m = self.epr // lam
        natural = self.linesize if order_preserving else self.m
        ld = rs2 if rs2 != 0 else natural
        ld_bytes = (ld << log2(eew)) & XLEN_MASK
        self.elem_step, self.line_step = (
            (eew, ld_bytes) if order_preserving else (ld_bytes, eew)
        )
        self.i = 0
        self.e = 0
        self.line = 0
        self.line_addr = base & XLEN_MASK
        self.addr = base & XLEN_MASK

    def reg_elem(self) -> int:
        """Compute flat register-group element index {e_hi, line, e_lo}."""
        lb = log2(self.lam)
        mb = log2(self.m)
        return (
            ((self.e >> lb) << (lb + mb))
            | (self.line << lb)
            | (self.e & (self.lam - 1))
        )

    def advance(self) -> None:
        """Advance cursor to sequential element i + 1."""
        self.i += 1
        if self.e == self.linesize - 1:
            self.line_addr = (self.line_addr + self.line_step) & XLEN_MASK
            self.addr = self.line_addr
            self.e = 0
            self.line += 1
        else:
            self.addr = (self.addr + self.elem_step) & XLEN_MASK
            self.e += 1


# ------------------------------------------------------------------ integer GEMM
def _read_elem(vrf: list[int], vlen: int, base: int, width: int, idx: int) -> int:
    epr = vlen // width
    return (vrf[base + idx // epr] >> (width * (idx % epr))) & ((1 << width) - 1)


def _write_elem(
    vrf: list[int], vlen: int, base: int, width: int, idx: int, value: int
) -> None:
    epr = vlen // width
    reg = base + idx // epr
    shift = width * (idx % epr)
    mask = (1 << width) - 1
    vrf[reg] = (vrf[reg] & ~(mask << shift)) | ((value & mask) << shift)


def _sign_extend(value: int, width: int, signed: bool) -> int:
    return value - (1 << width) if signed and (value >> (width - 1)) else value


def dsp_pair(ahi: int, alo: int, b: int, correct: bool = True) -> tuple[int, int]:
    """Pack two signed 18-bit products into one 27x18 DSP with borrow correction."""
    a = (ahi << 18) + alo
    p = a * b
    lo = _sign_extend(p & 0x3FFFF, 18, True)
    return (p >> 18) + int(lo < 0 and correct), lo


def int_gemm(
    vrf: list[int],
    vlen: int,
    lmul: int,
    w: int,
    vl: int,
    signed_a: bool,
    signed_b: bool,
    vs1: int,
    vs2: int,
    vd: int,
    lam: int = 1,
) -> None:
    """Execute Zvvm integer matrix multiply-accumulate in place on vrf."""
    ea = 32 // w
    epr_a = vlen * w // 32
    epr_c = vlen // 32
    k_eff = lam * w * lmul
    m = (lmul * vlen // ea) // k_eff
    n = vl // (lam * lmul)
    for j in range(n):
        for i in range(m):
            cf = tile_reg_idx(i * m + j, m // lam, lam, epr_c)
            acc = _read_elem(vrf, vlen, vd, 32, cf)
            for k in range(k_eff):
                a_idx = tile_reg_idx(i * k_eff + k, lmul, lam * w, epr_a)
                b_idx = tile_reg_idx(j * k_eff + k, lmul, lam * w, epr_a)
                a = _sign_extend(_read_elem(vrf, vlen, vs1, ea, a_idx), ea, signed_a)
                b = _sign_extend(_read_elem(vrf, vlen, vs2, ea, b_idx), ea, signed_b)
                acc += a * b
            _write_elem(vrf, vlen, vd, 32, cf, acc)


# ------------------------------------------------------------------ BF16 GEMM
def _unpack_fp(bits: int, frac: int) -> tuple[int, str, int, int]:
    sign = bits >> (8 + frac)
    exp = (bits >> frac) & 255
    sig = bits & ((1 << frac) - 1)
    if exp == 255:
        if sig:
            kind = "snan" if not (sig >> (frac - 1)) else "qnan"
        else:
            kind = "inf"
        return sign, kind, 0, 0
    return sign, "fin", sig | ((1 << frac) if exp else 0), max(exp, 1) - 127 - frac


def _bf16_product(a: int, b: int) -> tuple[str, int, int, int, int]:
    sa, ca, ma, ea = _unpack_fp(a, 7)
    sb, cb, mb, eb = _unpack_fp(b, 7)
    if "nan" in ca or "nan" in cb:
        return "nan", 0, 0, 0, NV if "snan" in (ca, cb) else 0
    if "inf" in (ca, cb):
        if (ca == "fin" and ma == 0) or (cb == "fin" and mb == 0):
            return "nan", 0, 0, 0, NV
        return "inf", sa ^ sb, 0, 0, 0
    return "fin", sa ^ sb, ma * mb, ea + eb, 0


def round_fp32_exact(sign: int, mag: int, exp: int, mode: int) -> tuple[int, int]:
    """Round exact positive integer mag * 2**exp to FP32 with IEEE flags."""

    def cut(q: int) -> tuple[int, bool]:
        sh = q - exp
        if sh <= 0:
            return mag << -sh, False
        sig = mag >> sh
        rem = mag & ((1 << sh) - 1)
        half = 1 << (sh - 1)
        if mode == RTO:
            return sig | int(rem != 0), rem != 0
        up = {
            RNE: rem > half or (rem == half and bool(sig & 1)),
            RTZ: False,
            RDN: bool(sign and rem),
            RUP: bool(not sign and rem),
            RMM: rem >= half,
        }[mode]
        return sig + int(up), rem != 0

    lead = mag.bit_length() - 1 + exp
    full, _ = cut(lead - 23)
    full_lead = lead + (full >> 24)
    if full_lead > 127:
        to_inf = (
            mode in (RNE, RMM)
            or (mode == RDN and bool(sign))
            or (mode == RUP and not sign)
        )
        return (sign << 31) | (INF if to_inf else MAXF), OF | NX
    sig, inexact = cut(max(lead, -126) - 23)
    e = max(lead, -126)
    if sig >> 24:
        sig, e = sig >> 1, e + 1
    bits = (sign << 31) | ((e + 127 if sig >> 23 else 0) << 23) | (sig & 0x7FFFFF)
    flags = (NX if inexact else 0) | (UF if inexact and full_lead < -126 else 0)
    return bits, flags


def bf16_two_sum_exact(
    a0: int, b0: int, a1: int, b1: int, *, mode: int = RTO, neg_zero: bool = False
) -> tuple[int, int]:
    """Compute exact (S, flags) for a0*b0 + a1*b1 rounded to FP32 (default RTO)."""
    p = (_bf16_product(a0, b0), _bf16_product(a1, b1))
    fl = p[0][4] | p[1][4]
    if "nan" in (p[0][0], p[1][0]):
        return CNAN, fl
    infs = {q[1] for q in p if q[0] == "inf"}
    if len(infs) == 2:
        return CNAN, fl | NV
    if infs:
        return (infs.pop() << 31) | INF, fl
    total = sum((-m if s else m) << (e + _FP_BIAS) for _, s, m, e, _ in p)
    if total == 0:
        minus = neg_zero and all(q[1] and q[2] == 0 for q in p)
        return (0x80000000 if minus else 0), fl
    return round_fp32_exact(int(total < 0), abs(total), -_FP_BIAS, mode)


def fp32_add_exact(a: int, b: int, mode: int) -> tuple[int, int]:
    """Compute exact FP32 (a + b, flags) under rounding mode."""
    sa, ca, ma, ea = _unpack_fp(a, 23)
    sb, cb, mb, eb = _unpack_fp(b, 23)
    if "nan" in ca or "nan" in cb:
        return CNAN, NV if "snan" in (ca, cb) else 0
    if ca == cb == "inf" and sa != sb:
        return CNAN, NV
    if "inf" in (ca, cb):
        return (a if ca == "inf" else b), 0
    total = ((-ma if sa else ma) << (ea + _FP_BIAS)) + (
        (-mb if sb else mb) << (eb + _FP_BIAS)
    )
    if total == 0:
        same = ma == 0 and mb == 0 and sa == sb
        return (sa if same else int(mode == RDN)) << 31, 0
    return round_fp32_exact(int(total < 0), abs(total), -_FP_BIAS, mode)


def _fp32_rational_value(encoding: int) -> Fraction:
    exp = encoding >> 23
    frac = encoding & 0x7FFFFF
    return Fraction(frac | (0x800000 if exp else 0)) * Fraction(2) ** (
        max(exp, 1) - 150
    )


def round_fp32_rational(x: Fraction, mode: int) -> tuple[int, int]:
    """Independent second FP32 rounding oracle using rational bracketing."""
    sign = int(x < 0)
    a = abs(x)
    away = {RDN: bool(sign), RUP: not sign}.get(mode)
    if a >= _fp32_rational_value(INF):
        to_inf = mode in (RNE, RMM) or bool(away)
        return (sign << 31) | (INF if to_inf else MAXF), OF | NX
    lo, hi = 0, INF
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _fp32_rational_value(mid) <= a:
            lo = mid
        else:
            hi = mid
    vlo = _fp32_rational_value(lo)
    vhi = _fp32_rational_value(lo + 1)
    if a == vlo:
        return (sign << 31) | lo, 0

    def take_high(v0: Fraction, v1: Fraction, odd: int) -> bool:
        if mode == RTZ:
            return False
        if mode == RTO:
            return not odd
        if away is not None:
            return away
        return a - v0 > v1 - a or (a - v0 == v1 - a and (mode == RMM or bool(odd)))

    k = lo + int(take_high(vlo, vhi, lo & 1))
    if k == INF:
        return (sign << 31) | INF, OF | NX
    fl = NX
    if a < Fraction(2) ** -126:
        step = Fraction(2) ** -150
        near = a >= Fraction(2) ** -126 - step
        if not (
            near
            and mode != RTO
            and take_high(Fraction(2) ** -126 - step, Fraction(2) ** -126, 1)
        ):
            fl |= UF
    return (sign << 31) | k, fl


def bf16_two_sum_rational(
    a0: int, b0: int, a1: int, b1: int, *, mode: int = RTO
) -> tuple[int, int] | None:
    """Compute finite (S, flags) using the independent rational oracle."""
    p = (_bf16_product(a0, b0), _bf16_product(a1, b1))
    if any(q[0] != "fin" for q in p):
        return None
    x = sum(((-1) ** s * m) * Fraction(2) ** e for _, s, m, e, _ in p)
    return round_fp32_rational(x, mode) if x else (0, 0)


def bf16_two_sum_window(
    a0: int,
    b0: int,
    a1: int,
    b1: int,
    *,
    guard_bits: int = 17,
    keep_loss: bool = True,
) -> tuple[int, int]:
    """Finite-width hardware model (17 guard bits, separate alignment loss)."""
    c0, s0, p0, e0, f0 = _bf16_product(a0, b0)
    c1, s1, p1, e1, f1 = _bf16_product(a1, b1)
    invalid = bool((f0 | f1) & NV) or (c0 == c1 == "inf" and s0 != s1)
    if invalid or "nan" in (c0, c1):
        return CNAN, NV if invalid else 0
    if "inf" in (c0, c1):
        return ((s0 if c0 == "inf" else s1) << 31) | INF, 0
    if p0 == 0 or (p1 != 0 and e1 > e0):
        s0, p0, e0, s1, p1, e1 = s1, p1, e1, s0, p0, e0
    d = e0 - e1 if p1 else 0
    x, y = p0 << guard_bits, p1 << guard_bits
    kept = (y >> d) if d <= 16 + guard_bits else 0
    discarded = ((y & ((1 << d) - 1)) != 0) if d <= 16 + guard_bits else (p1 != 0)
    kept |= int(discarded)
    v = (x - kept) if (s0 ^ s1) else (x + kept)
    sign, mag = (s0, v) if v >= 0 else (s1, -v)
    if mag == 0:
        return 0, 0
    lead = mag.bit_length() - 1 + e0 - guard_bits
    if lead > 127:
        return (sign << 31) | MAXF, OF | NX
    r = max(0, -126 - lead)
    norm = mag << (16 + guard_bits + 1 - mag.bit_length())
    drop = guard_bits - 7 + min(r, 25)
    sig = norm >> drop
    below = (norm & ((1 << drop) - 1)) != 0
    inexact = below or (discarded and keep_loss)
    sig |= int(inexact)
    bits = (sign << 31) | ((lead + 127 if sig >> 23 else 0) << 23) | (sig & 0x7FFFFF)
    fl = (NX if inexact else 0) | (UF if inexact and lead < -126 else 0)
    return bits, fl


def bf16_gemm(
    vrf: list[int],
    vlen: int,
    lmul: int,
    vl: int,
    frm: int,
    vs1: int,
    vs2: int,
    vd: int,
) -> int:
    """Execute vfwmmacc.vv in place on vrf under (G=1, psm=0, rto); return fflags."""
    rows = vlen // 32
    cols = vl // lmul
    acc_flags = 0
    for s in range(lmul):
        for j in range(cols):
            bw = (vrf[vs2 + s] >> (32 * j)) & M32
            b0, b1 = bw & 0xFFFF, (bw >> 16) & 0xFFFF
            out = 0
            for i in range(rows):
                aw = (vrf[vs1 + s] >> (32 * i)) & M32
                a0, a1 = aw & 0xFFFF, (aw >> 16) & 0xFFFF
                c = (vrf[vd + j] >> (32 * i)) & M32
                s_val, s_fl = bf16_two_sum_exact(a0, b0, a1, b1)
                c_next, a_fl = fp32_add_exact(c, s_val, frm)
                acc_flags |= s_fl | a_fl
                out |= c_next << (32 * i)
            vrf[vd + j] = out
    return acc_flags
