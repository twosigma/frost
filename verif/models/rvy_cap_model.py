# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reference model of the RV64Y capability format for the RVY unit benches.

Written from the riscv-cheri specification (rvy64-encoding.adoc) with Zylg,
with unbounded integers and no shared code with the RTL. The build decides
Zyhybrid (config.RVY_HYBRID): without it the P bit is reserved, with it P is
the pointer mode, legal only with X (riscv-hybrid-integration.adoc). A
register value is packed as riscv_pkg::yval_t:
{drv_x[24:0], ctag, meta[63:0], addr[63:0]}.
"""

from dataclasses import dataclass

from config import RVY_HYBRID

MASK64 = (1 << 64) - 1
MAX_E = 52
MW = 14

CT_BIT = 27
G_BIT = 43
P_BIT = 44
AP_LO = 45
# AP bit order from AP_LO: C, W, R, X, ASR, LM, LG, SL.
AP_C, AP_W, AP_R, AP_X, AP_ASR, AP_LM, AP_LG, AP_SL = range(8)

ROOT_META_PURECAP = 0xF01F_E800_0000_0000
"""Metadata of the Infinite capability: every permission, global, unsealed."""

ROOT_META = ROOT_META_PURECAP | (int(RVY_HYBRID) << P_BIT)
"""The build's Infinite capability: with Zyhybrid it is in Integer Pointer Mode."""

P_INVALID_META = (
    (ROOT_META & ~((1 << (AP_LO + AP_X)) | (1 << (AP_LO + AP_ASR)))) | (1 << P_BIT)
    if RVY_HYBRID
    else ROOT_META | (1 << P_BIT)
)
"""Metadata failing integrity through P alone: the reserved bit without
Zyhybrid, P without X (Zyhybrid-1) with it."""

# YPERMR / YPERMC bit field.
PERM_W, PERM_LM, PERM_LG, PERM_SL, PERM_G, PERM_C = range(6)
PERM_ASR, PERM_X, PERM_R = 16, 17, 18
PERM_ONES = (0x1F << 19) | (0x3F << 10)


@dataclass(frozen=True)
class Decoded:
    """Decoded bounds and the fields the RTL keeps beside the metadata."""

    malformed: bool
    base: int
    top: int
    exponent: int
    t_msb: int
    r: int
    t_hi: bool
    b_hi: bool


def _ap(meta: int, bit: int) -> bool:
    return bool((meta >> (AP_LO + bit)) & 1)


def decode(addr: int, meta: int, hybrid: bool = RVY_HYBRID) -> Decoded:
    """Decode bounds and integrity ("Calculation of Variables" onwards)."""
    ef = (meta >> 26) & 1
    te = (meta >> 14) & 0x7
    be = meta & 0x7
    t_field = (meta >> 17) & 0x1FF
    b_field = (meta >> 3) & 0x7FF
    if ef:
        exponent = 0
        t_low, b_low, lmsb = te, be, 0
    else:
        exponent = MAX_E - ((te << 3) | be)
        t_low, b_low, lmsb = 0, 0, 1
    t12 = (t_field << 3) | t_low
    b = (b_field << 3) | b_low
    lcout = 1 if t12 < (b & 0xFFF) else 0
    t = ((((b >> 12) + lcout + lmsb) & 0x3) << 12) | t12

    bounds_bad = not ef and (
        (exponent == MAX_E and b != 0)
        or (exponent == MAX_E - 1 and (b >> 13) & 1 == 1)
        or exponent < 0
    )
    reserved_bad = (
        ((meta >> 53) & 0x7F) != 0
        or ((meta >> 28) & 0x7FFF) != 0
        or (bool((meta >> P_BIT) & 1) and not hybrid)
    )
    c, w, r_perm, x = (_ap(meta, i) for i in (AP_C, AP_W, AP_R, AP_X))
    perms_bad = (
        (c and not (r_perm or w))
        or (_ap(meta, AP_LM) and not (c and r_perm))
        or (_ap(meta, AP_ASR) and not x)
        or (_ap(meta, AP_LG) and not (c and r_perm))
        or (_ap(meta, AP_SL) and not (c and w))
        or (hybrid and bool((meta >> P_BIT) & 1) and not x)
    )
    malformed = bounds_bad or reserved_bad or perms_bad

    e = exponent & 0x3F
    r = (b - (1 << (MW - 2))) & 0x3FFF
    a_mid = (addr >> e) & 0x3FFF if e < 64 else 0
    a_hi = a_mid < r
    b_hi = b < r
    t_hi = t < r
    a_top = addr >> (e + MW)
    base = (((a_top + int(b_hi) - int(a_hi)) << (e + MW)) | (b << e)) & MASK64
    top = (((a_top + int(t_hi) - int(a_hi)) << (e + MW)) | (t << e)) & ((1 << 65) - 1)
    if exponent < MAX_E - 1 and (((top >> 63) - (base >> 63)) & 0x3) > 1:
        top ^= 1 << 64
    if malformed:
        base, top = 0, 0
    return Decoded(malformed, base, top, e, t >> 12, r, t_hi, b_hi)


def _drv_bits(d: Decoded) -> int:
    return (
        (d.exponent << 19)
        | (d.t_msb << 17)
        | (d.r << 3)
        | (int(d.t_hi) << 2)
        | (int(d.b_hi) << 1)
        | int(d.malformed)
    )


_DRV_ZERO = _drv_bits(decode(0, 0))


def pack(addr: int, meta: int = ROOT_META, tag: bool = True) -> int:
    """Pack a register value as riscv_pkg::ymake does."""
    drv = _drv_bits(decode(addr & MASK64, meta))
    return (
        ((drv ^ _DRV_ZERO) << 129)
        | (int(tag) << 128)
        | ((meta & MASK64) << 64)
        | (addr & MASK64)
    )


def addr_of(value: int) -> int:
    """Return the address of a packed register value."""
    return value & MASK64


def meta_of(value: int) -> int:
    """Return the metadata of a packed register value."""
    return (value >> 64) & MASK64


def tag_of(value: int) -> bool:
    """Return the capability tag of a packed register value."""
    return bool((value >> 128) & 1)


def perms_word(meta: int) -> int:
    """Return the YPERMR bit field of a capability's metadata."""
    word = PERM_ONES
    if decode(0, meta).malformed:
        return word
    word |= int(_ap(meta, AP_W)) << PERM_W
    word |= int(_ap(meta, AP_LM)) << PERM_LM
    word |= int(_ap(meta, AP_LG)) << PERM_LG
    word |= int(_ap(meta, AP_SL)) << PERM_SL
    word |= ((meta >> G_BIT) & 1) << PERM_G
    word |= int(_ap(meta, AP_C)) << PERM_C
    word |= ((meta >> 60) & 0xF) << 6
    word |= int(_ap(meta, AP_ASR)) << PERM_ASR
    word |= int(_ap(meta, AP_X)) << PERM_X
    word |= int(_ap(meta, AP_R)) << PERM_R
    return word


def representable(addr: int, new_addr: int, meta: int) -> bool:
    """Whether new_addr is in the Representable Range of (addr, meta)."""
    old, new = decode(addr & MASK64, meta), decode(new_addr & MASK64, meta)
    return (
        not old.malformed
        and not new.malformed
        and old.base == new.base
        and old.top == new.top
    )


def ymoder(meta: int) -> int:
    """YMODER: 1 for Integer Pointer Mode; 0 without X or failing integrity."""
    if decode(0, meta).malformed or not _ap(meta, AP_X):
        return 0
    return (meta >> P_BIT) & 1


def ymodew(value: int, rs2: int) -> int:
    """YMODEW of a packed value with rs2 (insns/scmode_32bit.adoc).

    The tag is cleared if the capability is sealed or fails integrity;
    otherwise a capability granting X takes rs2's bit 0 as P.
    """
    addr, meta, tag = addr_of(value), meta_of(value), tag_of(value)
    cleared = bool((meta >> CT_BIT) & 1) or decode(addr, meta).malformed
    if not cleared and _ap(meta, AP_X):
        meta = (meta & ~(1 << P_BIT)) | ((rs2 & 1) << P_BIT)
    return pack(addr, meta, tag and not cleared)
