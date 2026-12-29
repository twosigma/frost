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

"""Integrated Matrix Extension (Zvvm 0.9.0) settings, oracle, and switch tests."""

from concurrent.futures import ThreadPoolExecutor
from itertools import product
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest

from subprocess_workers import bounded_subprocess_workers

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "verif")]
from fpga.common.zvvm import (  # noqa: E402
    BF16_FORMS,
    INT_FORMS,
    LANDED_MASK,
    SWITCHES,
    TILE_FORMS,
    VILL,
    ZVVM_STATE_APPS,
    Profile,
    check_app_profile,
    elaboration_oracle,
    native_defines,
    native_firmware,
    parse_verilator_switches,
    sync_cflags,
    tokenize_verilator_args,
)
from models.zvvm_ref import (  # noqa: E402
    CNAN,
    INF,
    MAXF,
    NV,
    NX,
    OF,
    RDN,
    RMM,
    RNE,
    RTZ,
    RUP,
    SEWS,
    UF,
    VLENS,
    TileWalk,
    VtypeState,
    aligned_mask,
    bf16_gemm,
    bf16_two_sum_exact,
    bf16_two_sum_rational,
    bf16_two_sum_window,
    c_register_mask,
    decode_matrix,
    decode_tile,
    dsp_pair,
    fp32_add_exact,
    frost_lambda,
    group_mask,
    int_gemm,
    log2,
    matrix_dispatch_illegal,
    matrix_head_illegal,
    matrix_word,
    permitted_lambdas,
    select_lambda,
    tile_illegal,
    tile_linear_span_eligible,
    tile_offset,
    tile_reference_illegal,
    tile_reg_idx,
    tile_word,
    vector_matrix_ok,
    vector_tile_ok,
    vtype_rule,
)
from test_run_cocotb import CocotbRunner, misa_expectations  # noqa: E402

del sys.path[:2]

BAD_VALUES = ("", "01", "true", "on", "x", "1'b1", " 1", "2", "-1", "1+0", "0||1")


def _independent_base_legal(
    vlen: int,
    vector: int,
    zfbfmin: int,
    zvfbfmin: int,
    zvfbfwma: int,
    dot4: int,
    fp_rolling: int,
    dot_fp_pair: int,
) -> bool:
    """Independent base-option acceptance predicate from cpu_ooo.sv."""
    if vector and zvfbfwma and not (zfbfmin and zvfbfmin):
        return False
    if fp_rolling and not (vector and vlen in (256, 512)):
        return False
    if dot_fp_pair and not (vector and vlen in (256, 512) and dot4):
        return False
    return True


def test_complete_option_acceptance_oracle() -> None:
    """Verify every accepted and rejected build across all landing masks."""
    # Six linear stages plus independent integer-without-tile landing orders.
    stage_masks = (0b000, 0b001, 0b001, 0b011, 0b111, 0b111)
    extra_masks = (0b010, 0b110)

    names = (
        "zvvm_tile",
        "zvvm_int",
        "zvvm_bf16",
        "zvvm_state",
        "vector",
        "zfbfmin",
        "zvfbfmin",
        "zvfbfwma",
        "dot4",
        "fp_rolling",
        "dot_fp_pair",
    )
    checked = 0
    accepted = 0
    off_legal_by_vlen = {128: 0, 256: 0, 512: 0}
    off_total_by_vlen = {128: 0, 256: 0, 512: 0}

    for mask in stage_masks:
        for vlen in (128, 256, 512):
            for bits in product((0, 1), repeat=len(names)):
                cfg = dict(zip(names, bits, strict=True))
                got = elaboration_oracle(vlen=vlen, landed_mask=mask, **cfg)
                checked += 1

                base_ok = _independent_base_legal(
                    vlen,
                    cfg["vector"],
                    cfg["zfbfmin"],
                    cfg["zvfbfmin"],
                    cfg["zvfbfwma"],
                    cfg["dot4"],
                    cfg["fp_rolling"],
                    cfg["dot_fp_pair"],
                )
                any_zvvm = bool(
                    cfg["zvvm_state"]
                    or cfg["zvvm_tile"]
                    or cfg["zvvm_int"]
                    or cfg["zvvm_bf16"]
                )
                zvvm_ok = not any_zvvm or (
                    bool(cfg["vector"])
                    and vlen in (128, 256, 512)
                    and (not cfg["zvvm_tile"] or bool(mask & 1))
                    and (not cfg["zvvm_int"] or bool(mask & 2))
                    and (not cfg["zvvm_bf16"] or bool(mask & 4))
                )
                want_ok = base_ok and zvvm_ok
                want_forms: frozenset[str] = frozenset()
                if want_ok:
                    forms: set[str] = set()
                    if cfg["zvvm_tile"]:
                        forms |= TILE_FORMS
                    if cfg["zvvm_int"]:
                        forms |= INT_FORMS
                    if cfg["zvvm_bf16"]:
                        forms |= BF16_FORMS
                    want_forms = frozenset(forms)

                assert got.accepted == want_ok
                if want_ok:
                    accepted += 1
                    assert got.has_zvvm_state == any_zvvm
                    assert got.decoded_forms == want_forms
                    assert got.reason is None
                else:
                    assert not got.has_zvvm_state
                    assert not got.decoded_forms
                    assert got.reason is not None

                if not any_zvvm:
                    off_total_by_vlen[vlen] += 1
                    off_legal_by_vlen[vlen] += int(got.accepted)

    for width, vector in product((128, 256, 512), (0, 1)):
        auto = elaboration_oracle(vector=vector, vlen=width)
        enabled = bool(vector)
        assert auto.accepted and auto.has_zvvm_state == enabled
        assert auto.decoded_forms == (
            TILE_FORMS | INT_FORMS | BF16_FORMS if enabled else frozenset()
        )
    assert checked == 36864
    assert accepted == 3788
    assert off_total_by_vlen == {128: 768, 256: 768, 512: 768}
    assert off_legal_by_vlen == {128: 156, 256: 276, 512: 276}

    # Independent landing orders without tile datapath still reject TILE=1.
    for mask in extra_masks:
        assert not elaboration_oracle(
            vlen=256, vector=1, landed_mask=mask, zvvm_tile=1
        ).accepted
        int_only = elaboration_oracle(
            vlen=256, vector=1, landed_mask=mask, zvvm_int=1, zvvm_tile=0, zvvm_bf16=0
        )
        assert int_only.accepted and int_only.decoded_forms == INT_FORMS
        bf16_res = elaboration_oracle(vlen=256, vector=1, landed_mask=mask, zvvm_bf16=1)
        assert bf16_res.accepted == bool(mask & 4)

    # Zvvbf16fp32mm depends only on VECTOR (Zve32f), not on existing BF16 switches.
    legal_base_bf16 = [
        (s, v, w) for s, v, w in product((0, 1), repeat=3) if not (w and not (s and v))
    ]
    assert len(legal_base_bf16) == 5
    for s, v, w in legal_base_bf16:
        res = elaboration_oracle(
            vlen=256,
            vector=1,
            landed_mask=0b111,
            zvvm_tile=0,
            zvvm_int=0,
            zvvm_bf16=1,
            zfbfmin=s,
            zvfbfmin=v,
            zvfbfwma=w,
        )
        assert res.accepted and res.decoded_forms == BF16_FORMS
    assert sum(1 for _, _, w in legal_base_bf16 if not w) == 4

    # Non-binary values are rejected.
    for bad in (-1, 2):
        assert not elaboration_oracle(
            vlen=256, vector=1, landed_mask=0b111, zvvm_state=bad
        ).accepted


def test_profile_and_vtype_conversion() -> None:
    """Validate Profile rules, defaults, discovery, and vtype helpers."""
    assert LANDED_MASK == 0b111
    for switch in SWITCHES:
        for bad in ("", "true", "-1", "2", "01"):
            with pytest.raises(ValueError):
                Profile.from_env({switch: bad})

    off = dict.fromkeys(SWITCHES, "0")
    for vector, vlen in product((False, True), (128, 256, 512)):
        supported = vector
        for settings in product((None, "0", "1"), repeat=4):
            env = {
                k: v for k, v in zip(SWITCHES, settings, strict=True) if v is not None
            }
            if not supported and "1" in settings:
                with pytest.raises(ValueError, match="requires"):
                    Profile.from_env(env, vector, vlen)
                continue
            p = Profile.from_env(env, vector, vlen)
            want = tuple(supported and val != "0" for val in settings[1:])
            assert (p.tile, p.integer, p.bf16) == want
            assert p.has_state == (settings[0] == "1" or any(want))
            assert p.published == tuple(sorted(p.enabled))
            assert len(p.published) == sum(
                n * yes for n, yes in zip((2, 3, 1), want, strict=True)
            )
    default = Profile.from_env(off)
    assert not default.has_state
    assert default.defines == tuple(f"{s}=0" for s in SWITCHES)
    assert default.enabled == ()
    assert default.published == ()
    assert default.expected_vtype(0x10) == 0x10
    assert default.expected_vtype(0x10, vill=True) == VILL

    # The explicit profile starts empty. Each individual switch enables state.
    p512 = Profile(vlen=512)
    assert not p512.has_state
    for kw in ({"state": True}, {"tile": True}, {"integer": True}, {"bf16": True}):
        assert Profile(vlen=512, **kw).has_state
        with pytest.raises(ValueError, match="VECTOR=1"):
            Profile(vector=False, vlen=256, **kw)

    for defines in ({"zvvm_tile": 1}, {"zvvm_int": 1}, {"zvvm_bf16": 1}):
        assert not elaboration_oracle(
            vlen=256, vector=1, landed_mask=0b000, **defines
        ).accepted
    for vlen in VLENS:
        for int_en, bf16_en in ((0, 0), (1, 0), (0, 1), (1, 1)):
            prof = Profile.from_env(
                {
                    "FROST_VECTOR_ZVVM_TILE": "0",
                    "FROST_VECTOR_ZVVM_INT": str(int_en),
                    "FROST_VECTOR_ZVVM_BF16": str(bf16_en),
                },
                vlen=vlen,
            )
            assert prof.has_state == bool(int_en or bf16_en)
            assert prof.integer == bool(int_en)
            assert prof.bf16 == bool(bf16_en)
            assert not prof.tile
            assert prof.published == tuple(sorted(prof.enabled))
            want_enabled: list[str] = []
            want_forms: set[str] = set()
            if int_en:
                want_enabled.extend(("zvvi16i32mm", "zvvi8i32mm", "zvvi4i32mm"))
                want_forms |= INT_FORMS
            if bf16_en:
                want_enabled.append("zvvbf16fp32mm")
                want_forms |= BF16_FORMS
            assert prof.enabled == tuple(want_enabled)
            assert prof.decoded_forms == frozenset(want_forms)
    with pytest.raises(ValueError, match="VECTOR=1"):
        Profile(integer=True, vector=False, vlen=256)
    with pytest.raises(ValueError, match="VECTOR=1"):
        Profile(bf16=True, vector=False, vlen=256)

    # State-only and tile-enabled profiles work at all three widths.
    for vlen in VLENS:
        state_only = Profile.from_env(off | {"FROST_VECTOR_ZVVM_STATE": "1"}, vlen=vlen)
        assert state_only.has_state
        assert state_only.enabled == ()
        assert state_only.published == ()
        assert state_only.decoded_forms == frozenset()
        assert state_only.expected_vtype(0x10) == 0x1000000000000010
        assert (
            state_only.expected_vtype(0x0F, bs=1, altfmt_a=1, altfmt_b=0)
            == 0x2C0000000000000F
        )
        assert state_only.expected_vtype(0x10, vill=True, bs=1, altfmt_a=1) == VILL
        assert state_only.convert_base_vtype(0x10) == 0x1000000000000010
        assert state_only.convert_base_vtype(VILL) == VILL
        with pytest.raises(ValueError):
            state_only.convert_base_vtype(0x100)

        tile_on = Profile.from_env(off | {"FROST_VECTOR_ZVVM_TILE": "1"}, vlen=vlen)
        assert tile_on.has_state and tile_on.tile
        assert tile_on.enabled == ("zvvmtls", "zvvmttls")
        assert tile_on.published == tile_on.enabled
        assert tile_on.decoded_forms == TILE_FORMS
        assert tile_on.expected_vtype(0x10) == 0x1000000000000010


def test_vtype_state_rules() -> None:
    """Check singleton lambda, named sequence, reserved bits, and switch-off match."""
    for sew in SEWS:
        for vlen in VLENS:
            assert frost_lambda(sew) in permitted_lambdas(vlen, sew)
        for cur in (0, 1, 2, 4, 8, 16, 32, 64):
            for req in (0, 1, 2, 4, 8, 16, 32, 64):
                assert select_lambda(cur, req, [frost_lambda(sew)]) == frost_lambda(sew)

    # Named 8-step sequence.
    hw = VtypeState(enabled=True)
    arch = VILL
    steps = (
        ("imm", 0x10, 0x1000000000000010, 0b00),
        ("reg", 0x6C00000000000010, 0x1C00000000000010, 0b01),
        ("imm", 0x0F, 0x2C0000000000000F, 0b01),
        ("reg", (1 << 56) | 0x10, VILL, 0b00),
        ("imm", 0x00, 0x3000000000000000, 0b00),
        ("reg", 0x0600000000000010, 0x1600000000000010, 0b11),
        ("reg", (1 << 8) | 0x10, VILL, 0b00),
        ("imm", 0x10, 0x1000000000000010, 0b00),
    )
    for kind, val, want, want_altfmt in steps:
        arch = vtype_rule(arch, kind, val)
        got = hw.update(kind, val)
        assert got == want == arch
        assert hw.altfmt == want_altfmt

    # Existing test reserved-bit inputs: 88 legal off vs 94 legal on for vsetvl.
    bench = [*range(256), *(0xC0 | (1 << bit) for bit in range(8, 64))]
    for enabled, expected_legal, bit62 in (
        (False, 88, VILL),
        (True, 94, 0x3000000000000000),
    ):
        legal = 0
        for val in bench:
            st = VtypeState(enabled=enabled)
            if st.update("reg", val) != VILL:
                legal += 1
        assert legal == expected_legal
        st62 = VtypeState(enabled=enabled)
        assert st62.update("reg", 1 << 62) == bit62
        for bit in (8, 9, 10):
            imm_st = VtypeState(enabled=enabled)
            assert imm_st.update("imm", 0xC0 | (1 << bit)) == VILL


def test_decode_and_legality_reference() -> None:
    """Check matrix/tile encodings, vm=0 rejection, C-overlap, and masked v0 store."""
    named_matrix = {
        0xE6410457: "vwmmacc.vv",
        0xEA410457: "vqmmacc.vv",
        0xEE410457: "v8wmmacc.vv",
        0x56411457: "vfwmmacc.vv",
    }
    for word, op in named_matrix.items():
        assert matrix_word(op, 8, 2, 4) == word
        assert decode_matrix(word) == op
        assert not vector_matrix_ok(word & ~(1 << 25), True, True)
        assert not vector_matrix_ok(word, False, False)

    for f6 in range(64):
        for f3 in range(8):
            for vm in (0, 1):
                w = (
                    (f6 << 26)
                    | (vm << 25)
                    | (4 << 20)
                    | (2 << 15)
                    | (f3 << 12)
                    | (8 << 7)
                    | 0x57
                )
                assert vector_matrix_ok(w, True, True) == (w in named_matrix)
                assert vector_matrix_ok(w, True, False) == (
                    w in named_matrix and f3 == 0
                )
                assert vector_matrix_ok(w, False, True) == (
                    w in named_matrix and f3 == 1
                )

    # Exhaustive 393,216 register triples against explicit 32-bit register masks.
    legal_count = 0
    for vlen in VLENS:
        ec = vlen // 32
        for lm in range(4):
            lmul = 1 << lm
            for vd in range(32):
                for vs1 in range(32):
                    for vs2 in range(32):
                        cset = group_mask(vd, ec)
                        aset = group_mask(vs1, lmul)
                        bset = group_mask(vs2, lmul)
                        bad = bool(
                            (vd % ec)
                            or (vs1 % lmul)
                            or (vs2 % lmul)
                            or ((cset | aset | bset) & ~0xFFFFFFFF)
                            or (cset & (aset | bset))
                        )
                        assert (
                            matrix_dispatch_illegal(vlen, 0, 2, lm, vd, vs1, vs2, 0)
                            == bad
                        )
                        if not bad:
                            legal_count += 1
                            assert c_register_mask(vlen, vd) == cset
                            assert aligned_mask(vs1, lm) == aset
    assert legal_count == 12044
    assert matrix_dispatch_illegal(256, 0, 2, 0, 8, 15, 2, 0)
    assert not matrix_dispatch_illegal(512, 0, 2, 0, 0, 16, 16, 0)
    assert matrix_dispatch_illegal(512, 0, 2, 0, 0, 15, 16, 0)
    assert matrix_dispatch_illegal(512, 0, 2, 3, 16, 0, 24, 0)
    assert not matrix_dispatch_illegal(512, 0, 2, 3, 16, 0, 8, 0)
    assert not matrix_dispatch_illegal(256, 0, 2, 0, 8, 2, 2, 0)

    # Head predicate: LMUL 8 VL 4 rejected, LMUL 1 VL 1 accepted, BF16 altfmt checked.
    assert matrix_head_illegal(4, 3, 0, False, 0, 0)
    assert not matrix_head_illegal(1, 0, 0, False, 0, 0)
    assert matrix_head_illegal(8, 0, 1, False, 1, 1)
    assert matrix_head_illegal(8, 0, 0, True, 1, 0)
    assert matrix_head_illegal(8, 0, 0, True, 0, 1)
    assert not matrix_head_illegal(8, 0, 0, True, 1, 1)

    # Tile words and legality.
    for (store, tr, code, vm), expected in (
        ((False, False, 0, 1), 0x12B57107),
        ((True, False, 0, 1), 0x12B57127),
        ((False, True, 0, 1), 0x16B57107),
        ((True, True, 0, 1), 0x16B57127),
        ((False, False, 1, 1), 0x32B57107),
        ((True, False, 0, 0), 0x10B57127),
    ):
        w = tile_word(store, tr, code, vm, 11, 10, 2)
        assert w == expected
        assert vector_tile_ok(w, True)
        assert not vector_tile_ok(w, False)
        assert decode_tile(w) is not None
    assert not vector_tile_ok(0x1AB57107, True)

    # Masked store from v0 is legal; masked load to v0 is illegal.
    assert not tile_illegal(256, True, 0, 0, 0, 0, 2, 0, 8)
    assert tile_illegal(256, False, 0, 0, 0, 0, 2, 0, 8)
    for vlen in VLENS:
        for vsew in range(4):
            for vlmul in range(8):
                for code in range(8):
                    for vm in (0, 1):
                        for store in (False, True):
                            for vd in (0, 1, 4, 8):
                                for vl in (0, 1, 4, 8, 16):
                                    assert tile_illegal(
                                        vlen, store, code, vm, vd, 0, vsew, vlmul, vl
                                    ) == tile_reference_illegal(
                                        vlen, store, code, vm, vd, 0, vsew, vlmul, vl
                                    )


def test_tile_walk_integer_and_bf16_oracles() -> None:
    """Exercise tile cursor recurrence, DSP borrow split, and BF16 witness vectors."""
    # Directed tile walk: vmtl.v v8 at e32, m2, VL 4, LD 5.
    walk = TileWalk(256, 32, 2, True, 0x1000, 5)
    got_walk = []
    for _ in range(4):
        got_walk.append((walk.addr - 0x1000, walk.reg_elem()))
        walk.advance()
    assert got_walk == [(0, 0), (4, 8), (20, 1), (24, 9)]
    assert tile_reg_idx(1, 2, 1, 8) == 8
    assert tile_offset(True, 2, 2, 5) == 5
    assert tile_linear_span_eligible(True, 1, 1, 1, 4, 8)
    assert not tile_linear_span_eligible(False, 1, 4, 8, 4, 8)

    # DSP pair packing borrow correction.
    for ahi in (-128, -1, 0, 127, 255):
        for alo in (-128, -1, 0, 127, 255):
            for b in (-128, -1, 0, 127, 255):
                assert dsp_pair(ahi, alo, b) == (ahi * b, alo * b)
    assert dsp_pair(1, -1, 1, correct=False) != (1, -1)

    # Small integer GEMM smoke test at VLEN 128, int8, LMUL 1.
    vrf = [0] * 32
    vrf[0] = 0x04030201  # row 0 of A: [1, 2, 3, 4]
    vrf[4] = 0x01010101  # col 0 of B: [1, 1, 1, 1]
    int_gemm(vrf, 128, 1, 4, 1, True, True, 0, 4, 8)
    assert (vrf[8] & 0xFFFFFFFF) == 10

    # BF16 reference vectors: exact integer, independent rational, and 17-guard lane.
    vectors = (
        (0x7F00, 0x8001, 0x4B00, 0x1914, 0xBC7FFFFF, NX),
        (0x0001, 0x7F00, 0x8001, 0x7601, 0x3C7FFFBF, NX),
        (0x0001, 0x7F00, 0x3F81, 0xB1E7, 0x3C7FFFF9, NX),
        (0x7F00, 0x8000, 0x1F80, 0xAEA5, 0x8EA50000, 0),
        (0x0001, 0x0001, 0x0000, 0x0000, 0x00000001, UF | NX),
        (0x8001, 0x0001, 0x0000, 0x0000, 0x80000001, UF | NX),
        (0x5F80, 0x5F80, 0xBF80, 0x3F80, MAXF, NX),
        (0x5F80, 0x5F80, 0x3F80, 0x3F80, MAXF, OF | NX),
    )
    for a0, b0, a1, b1, want_bits, want_flags in vectors:
        assert bf16_two_sum_exact(a0, b0, a1, b1) == (want_bits, want_flags)
        assert bf16_two_sum_rational(a0, b0, a1, b1) == (want_bits, want_flags)
        assert bf16_two_sum_window(a0, b0, a1, b1) == (want_bits, want_flags)
    # 16-guard counterexample fails at 16 guards; dropping alignment loss loses NX.
    assert bf16_two_sum_window(0x0001, 0x7F00, 0x3F81, 0xB1E7, guard_bits=16) == (
        0x3C7FFFFB,
        NX,
    )
    assert bf16_two_sum_window(0x7F00, 0x8001, 0x4B00, 0x1914, keep_loss=False) == (
        0xBC7FFFFF,
        0,
    )

    # Single-step BF16 accumulate differs from two chained widening FMAs.
    vrf_bf = [0] * 32
    vrf_bf[0] = (0x3E3D << 16) | 0x41C3
    vrf_bf[4] = (0x3B01 << 16) | 0x4030
    vrf_bf[8] = 0xBE5FEB97
    bf16_gemm(vrf_bf, 128, 1, 1, RNE, 0, 4, 8)
    assert (vrf_bf[8] & 0xFFFFFFFF) == 0x4285A039

    # Signed zero under all five rounding modes (C = -0, S = +0).
    for mode, want_zero in (
        (RNE, 0x00000000),
        (RTZ, 0x00000000),
        (RDN, 0x80000000),
        (RUP, 0x00000000),
        (RMM, 0x00000000),
    ):
        assert fp32_add_exact(0x80000000, 0x00000000, mode) == (want_zero, 0)

    # Nonfinite invalid products raise NV even when C is already qNaN.
    vrf_nan = [0] * 32
    vrf_nan[0] = 0x7F80  # +inf
    vrf_nan[4] = 0x0000  # 0 -> 0 * inf raises NV
    vrf_nan[8] = CNAN
    flags = bf16_gemm(vrf_nan, 128, 1, 1, RNE, 0, 4, 8)
    assert (vrf_nan[8] & 0xFFFFFFFF) == CNAN and (flags & NV) != 0
    assert bf16_two_sum_exact(0x7F80, 0x3F80, 0xFF80, 0x3F80) == (CNAN, NV)
    assert bf16_two_sum_exact(0x7F80, 0x3F80, 0x0000, 0x0000) == (INF, 0)
    assert log2(256 // 32) == 3


@pytest.mark.parametrize("switch", SWITCHES)
@pytest.mark.parametrize("value", BAD_VALUES)
def test_cocotb_runner_rejects_bad_zvvm_values(
    monkeypatch: pytest.MonkeyPatch, switch: str, value: str
) -> None:
    """Reject non-binary spellings of every Zvvm switch in CocotbRunner."""
    with patch.dict(os.environ):
        for name in (*SWITCHES, "FROST_VERILATOR_EXTRA_ARGS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(switch, value)
        with pytest.raises(ValueError, match=switch):
            CocotbRunner.for_test("vec_cfg_unit_v256")._verilator_extra_args_string()


def test_cocotb_runner_zvvm_state_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """FROST_VECTOR_ZVVM_STATE reaches Verilator and separates build signatures."""
    with patch.dict(os.environ):
        for name in (*SWITCHES, "FROST_VERILATOR_EXTRA_ARGS"):
            monkeypatch.delenv(name, raising=False)
        sigs = {CocotbRunner.for_test("vec_cfg_unit_v256")._verilator_build_signature()}
        for val in ("0", "1"):
            monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", val)
            args = CocotbRunner.for_test(
                "vec_cfg_unit_v256"
            )._verilator_extra_args_string()
            assert f"-DFROST_VECTOR_ZVVM_STATE={val}" in args.split()
            sigs.add(
                CocotbRunner.for_test("vec_cfg_unit_v256")._verilator_build_signature()
            )
        assert len(sigs) == 3


def test_zvvm_runner_syncs_firmware_and_unit_oracle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner resolves Zvvm once and keeps RTL, firmware EXTRA_CFLAGS, and unit oracle aligned."""
    apps_dir = str(ROOT / "sw" / "apps")
    if apps_dir not in sys.path:
        sys.path.insert(0, apps_dir)
    import compile_app as compile_app_mod

    def record_compile(test_name: str) -> tuple[str, str | None, dict[str, str]]:
        seen: list[str | None] = []

        def fake_compile(*_args: object, **_kwargs: object) -> bool:
            seen.append(os.environ.get("EXTRA_CFLAGS"))
            return True

        monkeypatch.setattr(compile_app_mod, "compile_app", fake_compile)
        with patch.dict(os.environ):
            runner = CocotbRunner.for_test(test_name)
            env = runner.setup_environment()
            rtl_args = env["FROST_VERILATOR_EXTRA_ARGS"]
            assert runner._compile_app()
        return rtl_args, seen[0], env

    with patch.dict(os.environ):
        for name in (*SWITCHES, "FROST_VERILATOR_EXTRA_ARGS", "EXTRA_CFLAGS"):
            monkeypatch.delenv(name, raising=False)

        # With no overrides the RTL chooses the geometry defaults. The
        # software and oracle see all three groups at every supported width.
        for width in VLENS:
            rtl, cflags, env = record_compile(f"vec_vsetvl_test_v{width}")
            assert not any(name in rtl for name in SWITCHES)
            assert cflags == f"-DVEC_VLEN={width} " + " ".join(
                f"-D{name}=1" for name in SWITCHES
            )
            assert all(env[name] == "1" for name in SWITCHES)
        for key in SWITCHES[1:]:
            monkeypatch.setenv(key, "0")
        # Explicit datapath opt-out leaves EXTRA_CFLAGS and base state unchanged.
        rtl, cflags, env = record_compile("vec_vsetvl_test_v256")
        assert "-DFROST_VECTOR_ZVVM_STATE=1" not in rtl.split()
        assert cflags == "-DVEC_VLEN=256"
        assert "FROST_VECTOR_ZVVM_STATE" not in env
        rtl_rec, cflags_rec, _ = record_compile("vec_cfg_recovery_test")
        assert "-DFROST_VECTOR_ZVVM_STATE=1" not in rtl_rec.split()
        assert cflags_rec is None

        # (b) Env-only FROST_VECTOR_ZVVM_STATE=1 propagates to RTL, firmware, and unit oracle.
        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        rtl, cflags, env = record_compile("vec_vsetvl_test_v256")
        assert "-DFROST_VECTOR_ZVVM_STATE=1" in rtl.split()
        assert cflags == "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1"
        assert env["FROST_VECTOR_ZVVM_STATE"] == "1"

        rtl_128, cflags_128, _ = record_compile("vec_vsetvl_test_v128")
        assert "-DFROST_VECTOR_ZVVM_STATE=1" in rtl_128.split()
        assert cflags_128 == "-DVEC_VLEN=128 -DFROST_VECTOR_ZVVM_STATE=1"

        rtl_rec, cflags_rec, env_rec = record_compile("vec_cfg_recovery_test")
        assert "-DFROST_VECTOR_ZVVM_STATE=1" in rtl_rec.split()
        assert cflags_rec == "-DFROST_VECTOR_ZVVM_STATE=1"
        assert env_rec["FROST_VECTOR_ZVVM_STATE"] == "1"

        with patch.dict(os.environ):
            unit_env = CocotbRunner.for_test("vec_cfg_unit_v256").setup_environment()
        assert (
            "-DFROST_VECTOR_ZVVM_STATE=1"
            in unit_env["FROST_VERILATOR_EXTRA_ARGS"].split()
        )
        assert unit_env["FROST_VECTOR_ZVVM_STATE"] == "1"
        assert Profile.from_runner(
            unit_env, unit_env["FROST_VERILATOR_EXTRA_ARGS"], vector=True, vlen=256
        ).has_state

        # (c) Raw -D and +define+ in FROST_VERILATOR_EXTRA_ARGS (including shell-quoted
        # forms, with env unset) keep RTL, firmware, and unit oracle aligned.
        monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)
        for raw_flag in (
            "-DFROST_VECTOR_ZVVM_STATE=1",
            "--DFROST_VECTOR_ZVVM_STATE=1",
            "+define+FROST_VECTOR_ZVVM_STATE=1",
            "+define+FOO=1+FROST_VECTOR_ZVVM_STATE=1",
            "'-DFROST_VECTOR_ZVVM_STATE=1'",
            '-D"FROST_VECTOR_ZVVM_STATE=1"',
            "'+define+FROST_VECTOR_ZVVM_STATE=1'",
            '-DFROST_VECTOR_ZVVM_STATE="1"',
        ):
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", raw_flag)
            rtl, cflags, env = record_compile("vec_vsetvl_test_v256")
            assert raw_flag in rtl.split()
            assert cflags == "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1"
            assert env["FROST_VECTOR_ZVVM_STATE"] == "1"

            rtl_rec, cflags_rec, env_rec = record_compile("vec_cfg_recovery_test")
            assert raw_flag in rtl_rec.split()
            assert cflags_rec == "-DFROST_VECTOR_ZVVM_STATE=1"
            assert env_rec["FROST_VECTOR_ZVVM_STATE"] == "1"

            with patch.dict(os.environ):
                unit_env = CocotbRunner.for_test(
                    "vec_cfg_unit_v256"
                ).setup_environment()
            assert unit_env["FROST_VECTOR_ZVVM_STATE"] == "1"
            # Direct unit-oracle check even if FROST_VECTOR_ZVVM_STATE is stripped from env.
            raw_only_env = {
                k: v for k, v in unit_env.items() if k != "FROST_VECTOR_ZVVM_STATE"
            }
            assert Profile.from_runner(
                raw_only_env,
                raw_only_env["FROST_VERILATOR_EXTRA_ARGS"],
                vector=True,
                vlen=256,
            ).has_state

        # (c2) Unrelated quoted EXTRA_CFLAGS survive Zvvm flag augmentation verbatim.
        monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        monkeypatch.setenv("EXTRA_CFLAGS", '-I"dir with space" -DOTHER=7')
        _, cflags_quoted, _ = record_compile("vec_cfg_recovery_test")
        assert (
            cflags_quoted == '-I"dir with space" -DOTHER=7 -DFROST_VECTOR_ZVVM_STATE=1'
        )
        assert (
            sync_cflags(
                Profile(state=True),
                "-I'another path' -DMSG=\"hi there\"",
                emit=True,
            )
            == "-I'another path' -DMSG=\"hi there\" -DFROST_VECTOR_ZVVM_STATE=1"
        )
        monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
        monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)

        # (d) Pinned-registry entries stay aligned without duplicate EXTRA_CFLAGS.
        monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
        for vlen in (128, 256):
            rtl, cflags, env = record_compile(f"vec_vsetvl_test_zvvm_v{vlen}")
            assert "-DFROST_VECTOR_ZVVM_STATE=1" in rtl.split()
            assert cflags == f"-DVEC_VLEN={vlen} -DFROST_VECTOR_ZVVM_STATE=1"
            assert env["FROST_VECTOR_ZVVM_STATE"] == "1"

            with patch.dict(os.environ):
                unit_env = CocotbRunner.for_test(
                    f"vec_cfg_unit_zvvm_v{vlen}"
                ).setup_environment()
            assert (
                "-DFROST_VECTOR_ZVVM_STATE=1"
                in unit_env["FROST_VERILATOR_EXTRA_ARGS"].split()
            )
            assert unit_env["FROST_VECTOR_ZVVM_STATE"] == "1"

            with patch.dict(os.environ):
                for key in SWITCHES:
                    os.environ.pop(key, None)
                tile_rtl, tile_cflags, tile_env = record_compile(
                    f"vec_tile_lsu_test_v{vlen}"
                )
                assert not any(key in tile_rtl for key in SWITCHES)
                assert tile_cflags == f"-DVEC_VLEN={vlen} " + " ".join(
                    f"-D{k}=1" for k in SWITCHES
                )
                assert all(tile_env[k] == "1" for k in SWITCHES)
        monkeypatch.delenv("FROST_VECTOR_ZVVM_TILE")

        res_rtl, res_cflags, res_env = record_compile(
            "vec_mem_reserved_forms_test_zvvm_tile_v256"
        )
        assert "-DFROST_VECTOR_ZVVM_TILE=1" in res_rtl.split()
        assert (
            res_cflags
            == "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1"
        )
        assert res_env["FROST_VECTOR_ZVVM_TILE"] == "1"

        # (d2) Env-only FROST_VECTOR_ZVVM_TILE=1 propagates to RTL, firmware, and unit oracle.
        monkeypatch.setenv("FROST_VECTOR_ZVVM_TILE", "1")
        rtl_t, cflags_t, env_t = record_compile("vec_mem_reserved_forms_test_v256")
        assert "-DFROST_VECTOR_ZVVM_TILE=1" in rtl_t.split()
        assert (
            cflags_t
            == "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_TILE=1"
        )
        assert env_t["FROST_VECTOR_ZVVM_TILE"] == "1"
        mmu_env = CocotbRunner.for_test("vec_head_mmu_v256").setup_environment()
        assert (
            "-DFROST_VECTOR_ZVVM_TILE=1"
            in mmu_env["FROST_VERILATOR_EXTRA_ARGS"].split()
        )
        assert Profile.from_runner(
            mmu_env, mmu_env["FROST_VERILATOR_EXTRA_ARGS"], vector=True, vlen=256
        ).tile
        monkeypatch.delenv("FROST_VECTOR_ZVVM_TILE", raising=False)

        monkeypatch.setenv("FROST_VECTOR_ZVVM_TILE", "0")
        # (e) Explicit zero via env or raw -D/+define+ agrees with off firmware/oracle.
        for env_val, raw_val in (
            ("0", None),
            (None, "-DFROST_VECTOR_ZVVM_STATE=0"),
            (None, "+define+FROST_VECTOR_ZVVM_STATE=0"),
            ("0", "-DFROST_VECTOR_ZVVM_STATE=0"),
        ):
            monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)
            monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
            if env_val is not None:
                monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", env_val)
            if raw_val is not None:
                monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", raw_val)
            rtl, cflags, env = record_compile("vec_vsetvl_test_v256")
            assert cflags == "-DVEC_VLEN=256"
            assert env["FROST_VECTOR_ZVVM_STATE"] == "0"
            assert not Profile.from_runner(
                env, env["FROST_VERILATOR_EXTRA_ARGS"], vector=True, vlen=256
            ).has_state
            # VLEN=512 accepts explicit zero.
            _, cflags512, env512 = record_compile("vec_vsetvl_test_v512")
            assert cflags512 == "-DVEC_VLEN=512"
            assert env512["FROST_VECTOR_ZVVM_STATE"] == "0"


def test_zvvm_runner_rejects_conflicting_and_illegal_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject conflicting env/RTL/EXTRA_CFLAGS definitions and unsupported configs."""
    apps_dir = str(ROOT / "sw" / "apps")
    if apps_dir not in sys.path:
        sys.path.insert(0, apps_dir)
    import compile_app as compile_app_mod

    monkeypatch.setattr(compile_app_mod, "compile_app", lambda *_a, **_k: True)

    with patch.dict(os.environ):
        for name in (*SWITCHES, "FROST_VERILATOR_EXTRA_ARGS", "EXTRA_CFLAGS"):
            monkeypatch.delenv(name, raising=False)

        # Env vs raw Verilator define conflicts.
        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "-DFROST_VECTOR_ZVVM_STATE=0")
        # The runner installs VEC_VLEN before checking for a conflict.
        # Restore it before monkeypatch records any later flag overrides.
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="FROST_VECTOR_ZVVM_STATE"):
                CocotbRunner.for_test("vec_vsetvl_test_v256").setup_environment()
        assert "EXTRA_CFLAGS" not in os.environ

        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "0")
        monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="FROST_VECTOR_ZVVM_STATE"):
                CocotbRunner.for_test("vec_vsetvl_test_zvvm_v256").setup_environment()
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="FROST_VECTOR_ZVVM_STATE"):
                CocotbRunner.for_test("vec_cfg_unit_zvvm_v256").setup_environment()

        # Conflicting explicit EXTRA_CFLAGS (both before for_test and post-init).
        for key in SWITCHES[1:]:
            monkeypatch.setenv(key, "0")
        monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)
        monkeypatch.setenv("EXTRA_CFLAGS", "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=1")
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="conflicts with effective RTL"):
                CocotbRunner.for_test("vec_vsetvl_test_v256")._compile_app()

        monkeypatch.setenv("EXTRA_CFLAGS", "-DVEC_VLEN=256 -DFROST_VECTOR_ZVVM_STATE=0")
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="conflicts with effective RTL"):
                CocotbRunner.for_test("vec_vsetvl_test_zvvm_v256")._compile_app()

        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        monkeypatch.setenv("EXTRA_CFLAGS", "-D FROST_VECTOR_ZVVM_STATE=0")
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="conflicts with effective RTL"):
                CocotbRunner.for_test("vec_cfg_recovery_test")._compile_app()

        # Bare -D, -U, and non-binary EXTRA_CFLAGS rejected.
        for bad_cflag in (
            "-DFROST_VECTOR_ZVVM_STATE",
            "-D FROST_VECTOR_ZVVM_STATE",
            "-UFROST_VECTOR_ZVVM_STATE",
            "-U FROST_VECTOR_ZVVM_STATE",
            "-DFROST_VECTOR_ZVVM_STATE=2",
            "-DFROST_VECTOR_ZVVM_STATE=1 -DFROST_VECTOR_ZVVM_STATE=0",
        ):
            with pytest.raises(ValueError, match="FROST_VECTOR_ZVVM_STATE"):
                sync_cflags(Profile(state=True), bad_cflag, emit=True)

        for key in SWITCHES[1:]:
            monkeypatch.delenv(key)
        # A matrix option is valid at VLEN 512 but still requires a vector unit.
        monkeypatch.delenv("EXTRA_CFLAGS", raising=False)
        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        with patch.dict(os.environ):
            env = CocotbRunner.for_test("vec_vsetvl_test_v512").setup_environment()
            assert env["FROST_VECTOR_ZVVM_STATE"] == "1"
        with pytest.raises(ValueError, match="requires VECTOR=1"):
            CocotbRunner.for_test("hello_world").setup_environment()

        monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)
        monkeypatch.setenv("FROST_VECTOR_ZVVM_TILE", "1")
        with patch.dict(os.environ):
            env = CocotbRunner.for_test("vec_vsetvl_test_v512").setup_environment()
            assert env["FROST_VECTOR_ZVVM_STATE"] == "1"
        with pytest.raises(ValueError, match="requires VECTOR=1"):
            CocotbRunner.for_test("hello_world").setup_environment()
        monkeypatch.delenv("FROST_VECTOR_ZVVM_TILE", raising=False)

        for switch in ("FROST_VECTOR_ZVVM_INT", "FROST_VECTOR_ZVVM_BF16"):
            monkeypatch.setenv(switch, "1")
            with patch.dict(os.environ):
                env = CocotbRunner.for_test("vec_vsetvl_test_v512").setup_environment()
                assert env[switch] == "1"
            with pytest.raises(ValueError, match="requires VECTOR=1"):
                CocotbRunner.for_test("hello_world").setup_environment()
            monkeypatch.delenv(switch, raising=False)

        # B1a: raw Verilator -U undefines (attached, separated, quoted, after +define+ or pinned entry).
        for bad_undef in (
            "--UFROST_VECTOR_ZVVM_STATE",
            "--DFROST_VECTOR_ZVVM_STATE=1 --U FROST_VECTOR_ZVVM_STATE",
            "-DFROST_VECTOR_ZVVM_STATE=1 -UFROST_VECTOR_ZVVM_STATE",
            "+define+FROST_VECTOR_ZVVM_STATE=1 -UFROST_VECTOR_ZVVM_STATE",
            "-DFROST_VECTOR_ZVVM_STATE=1 -U FROST_VECTOR_ZVVM_STATE",
            "-UFROST_VECTOR_ZVVM_STATE",
            "'-UFROST_VECTOR_ZVVM_STATE'",
            '-U "FROST_VECTOR_ZVVM_STATE"',
        ):
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", bad_undef)
            for test_name in (
                "vec_vsetvl_test_v256",
                "vec_cfg_recovery_test",
                "vec_cfg_unit_v256",
            ):
                with patch.dict(os.environ):
                    with pytest.raises(ValueError, match="cannot be undefined"):
                        CocotbRunner.for_test(test_name).setup_environment()
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "-UFROST_VECTOR_ZVVM_STATE")
        for pinned in ("vec_vsetvl_test_zvvm_v256", "vec_cfg_unit_zvvm_v256"):
            with patch.dict(os.environ):
                with pytest.raises(ValueError, match="cannot be undefined"):
                    CocotbRunner.for_test(pinned).setup_environment()

        # B1c: separated -D NAME=VAL spellings and malformed/unclosed quotes rejected.
        for bad_sep in (
            "--D FROST_VECTOR_ZVVM_STATE=1",
            "-D FROST_VECTOR_ZVVM_STATE=1",
            "-D FROST_VECTOR_ZVVM_STATE=0",
            "-D FROST_VECTOR_ZVVM_STATE",
            "'-D' 'FROST_VECTOR_ZVVM_STATE=1'",
        ):
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", bad_sep)
            with patch.dict(os.environ):
                with pytest.raises(ValueError, match="attached Verilator syntax"):
                    CocotbRunner.for_test("vec_vsetvl_test_v256").setup_environment()

        for bad_quote in (
            "'-DFROST_VECTOR_ZVVM_STATE=1",
            '-D"FROST_VECTOR_ZVVM_STATE=1',
        ):
            monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", bad_quote)
            with patch.dict(os.environ):
                with pytest.raises(ValueError):
                    CocotbRunner.for_test("vec_vsetvl_test_v256").setup_environment()
        with pytest.raises(ValueError):
            sync_cflags(Profile(state=True), '-I"unclosed path', emit=True)

        # Quoted conflicting RTL value and VLEN rejected.
        monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
        monkeypatch.setenv(
            "FROST_VERILATOR_EXTRA_ARGS", "'-DFROST_VECTOR_ZVVM_STATE=0'"
        )
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="FROST_VECTOR_ZVVM_STATE"):
                CocotbRunner.for_test("vec_vsetvl_test_v256").setup_environment()
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", "'-GVLEN=512'")
        with patch.dict(os.environ):
            with pytest.raises(ValueError, match="Conflicting VLEN"):
                CocotbRunner.for_test("vec_vsetvl_test_v256").setup_environment()
        monkeypatch.delenv("FROST_VERILATOR_EXTRA_ARGS", raising=False)
        monkeypatch.delenv("FROST_VECTOR_ZVVM_STATE", raising=False)

        assert parse_verilator_switches({}, "+define+A+FROST_VECTOR_ZVVM_STATE=1") == {
            "FROST_VECTOR_ZVVM_STATE": "1"
        }
        assert parse_verilator_switches(
            {},
            "-GDDR_MODEL_LATENCY=32'h10 -DFROST_VECTOR_ZVVM_STATE=1 -GDDR_MODEL_REORDER=1'b1",
        ) == {"FROST_VECTOR_ZVVM_STATE": "1"}


@pytest.mark.parametrize("switch", SWITCHES)
def test_fpga_build_step_tcl_includes_zvvm_switches(switch: str) -> None:
    """Check the four supported-vector defaults before the geometry guard."""
    script = (ROOT / "fpga/build/build_step.tcl").read_text()
    loops = re.findall(
        r"(?ms)^    foreach \{name default\} \{FROST_ZFBFMIN .*?^    \}$", script
    )
    assert len(loops) == 1
    words = loops[0].split("{name default} {")[1].split("}")[0].split()
    defaults = dict(zip(words[::2], words[1::2], strict=True))
    assert defaults[switch] == ("0" if switch.endswith("STATE") else "1")


@pytest.mark.parametrize("prefix", ("-G", "--G"))
def test_runner_matrix_geometry(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    """Check parameter parsing and protect the firmware and unit test widths."""
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    opaque = '''-DUNRELATED="keep  -GVLEN=32'h10 -DFROST_VEC_FP_ROLLING=other value"'''
    for vector, width in product((0, 1), (128, 256, 512)):
        raw = f"""{prefix}VECTOR=1'b{vector} {prefix}VLEN="32'd{width}" {opaque}"""
        monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", raw)
        with patch.dict(os.environ):
            runner = CocotbRunner.for_test("hello_world")
            p = runner._zvvm_profile()
            assert p.vlen == width and p.has_state == bool(vector)
            arguments = runner.setup_environment()["FROST_VERILATOR_EXTRA_ARGS"]
            assert opaque in arguments
            args = tokenize_verilator_args(arguments)
            assert f"-GVLEN={width}" in args and f"-GVECTOR={vector}" in args
    monkeypatch.setenv("FROST_VECTOR_ZVVM_STATE", "1")
    monkeypatch.setenv("FROST_VERILATOR_EXTRA_ARGS", f"{prefix}VLEN=128")
    for name in ("vec_vsetvl_test_v256", "vec_cfg_unit_v256"):
        with (
            patch.dict(os.environ),
            pytest.raises(ValueError, match="Conflicting VLEN"),
        ):
            CocotbRunner.for_test(name).setup_environment()
    assert misa_expectations(
        f"{prefix}VECTOR=1 {prefix}VECTOR_ADVERTISE=1 {prefix}PERF_COUNTERS=1"
    ) == {"FROST_EXPECT_MISA_V": "1", "FROST_EXPECT_MISA_X": "1"}


@pytest.mark.parametrize("registry_override", (False, True))
def test_runner_firmware_width_matches_vector_build(
    monkeypatch: pytest.MonkeyPatch, registry_override: bool
) -> None:
    """A mismatched firmware width fails even with one simulator VLEN setting."""
    for name in (*SWITCHES, "FROST_TEST_VLEN", "FROST_VERILATOR_EXTRA_ARGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(
        "EXTRA_CFLAGS", "-DVEC_VLEN=128" if registry_override else "-DVEC_VLEN=256"
    )
    with (
        patch.dict(os.environ),
        pytest.raises(
            ValueError, match="VLEN=128 conflicts with the firmware width VLEN=256"
        ),
    ):
        CocotbRunner(
            "cocotb_tests.test_real_program",
            "frost",
            app_name="vec_vsetvl_test",
            verilator_extra_args=("-GVECTOR=1", "-GVLEN=128"),
            extra_env=(("EXTRA_CFLAGS", "-DVEC_VLEN=256"),)
            if registry_override
            else (),
        ).setup_environment()


def test_native_firmware_uses_the_model_configuration() -> None:
    """Model flags and the C expectations must agree even without cocotb."""
    args = "FROST_VERILATOR_EXTRA_ARGS"
    flags = "-GVECTOR=1 -GVLEN=128 -GVECTOR_ADVERTISE=1"
    for app in ZVVM_STATE_APPS:
        env = {args: flags.replace("128", "256") if app == "opensbi_smoke" else flags}
        assert native_firmware(app, env)
        for name in SWITCHES:
            assert f"-D{name}=1" in env["EXTRA_CFLAGS"]
        if app == "opensbi_smoke":
            assert env[SWITCHES[0]] == "0"  # No separate state-only request.
            assert all(env[name] == "1" for name in SWITCHES[1:])
            assert Profile.from_env(env).has_state
        else:
            assert "-DVEC_VLEN=128" in env["EXTRA_CFLAGS"]
    env = dict.fromkeys(SWITCHES, "0")
    env[args] = flags + f" +define+{SWITCHES[1]}=0"
    assert set(native_defines(env)) == {
        f"-D{k}=0" for k in SWITCHES if k != SWITCHES[1]
    }
    assert native_firmware("vec_smoke", env)
    assert "FROST_VECTOR_ZVVM" not in env["EXTRA_CFLAGS"]
    env[SWITCHES[1]] = "1"
    with pytest.raises(ValueError, match=SWITCHES[1]):
        native_defines(env)
    with pytest.raises(ValueError, match=SWITCHES[1]):
        native_firmware("vec_smoke", env)
    env = {args: ""}
    assert not native_firmware("vec_smoke", env)
    assert "FROST_VECTOR_ZVVM" not in env.get("EXTRA_CFLAGS", "")
    # misa.V advertisement is independent of the bare-metal hardware.
    for advertise in (False, True):
        env = {
            args: "-GVECTOR=1 -GVLEN=512"
            + (" -GVECTOR_ADVERTISE=1" if advertise else "")
        }
        assert native_firmware("vec_smoke", env) is advertise
        assert "-DVEC_VLEN=512" in env["EXTRA_CFLAGS"]
        assert all(f"-D{name}=1" in env["EXTRA_CFLAGS"] for name in SWITCHES)
    with pytest.raises(ValueError, match="VLEN 256"):
        native_firmware("opensbi_smoke", {args: flags})
    hidden = {args: flags + " -GVECTOR_ADVERTISE=0"}
    assert not native_firmware("opensbi_smoke", hidden)
    assert all(hidden[name] == "0" for name in SWITCHES)
    scalar = {args: flags + " -GVECTOR_ADVERTISE=0 -GVECTOR=0"}
    assert not native_firmware("vec_smoke", scalar)
    assert "FROST_VECTOR_ZVVM" not in scalar.get("EXTRA_CFLAGS", "")
    # vec_matrix_test requires at least one compute group (integer or BF16).
    no_compute = {args: flags + " -DFROST_VECTOR_ZVVM_INT=0 -DFROST_VECTOR_ZVVM_BF16=0"}
    with pytest.raises(ValueError, match="vec_matrix_test requires"):
        native_firmware("vec_matrix_test", no_compute)
    with pytest.raises(ValueError, match="vec_matrix_test requires"):
        check_app_profile("vec_matrix_test", Profile(state=True, tile=True))
    check_app_profile("vec_matrix_test", Profile(integer=True))
    check_app_profile("vec_matrix_test", Profile(bf16=True))


def _run_cpu_ooo_zvvm_lint(work_dir: Path, flags: tuple[str, ...]) -> tuple[int, str]:
    """Run one Verilator --lint-only elaboration check on cpu_ooo."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "verilator",
        "--lint-only",
        "--timing",
        "-Wno-DECLFILENAME",
        "-Wno-TIMESCALEMOD",
        "-Wno-MODDUP",
        "-Wno-UNOPTFLAT",
        "--top-module",
        "cpu_ooo",
        "-f",
        str(ROOT / "hw/rtl/cpu_top/cpu_top.f"),
        *flags,
    ]
    result = subprocess.run(
        cmd,
        cwd=work_dir,
        env={**os.environ, "ROOT": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.returncode, result.stdout + "\n" + result.stderr


@pytest.fixture(scope="module")
def _zvvm_elaboration_results(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[tuple[str, ...], tuple[int, str]]:
    """Run all selected Verilator elaboration guard configurations in parallel."""
    if shutil.which("verilator") is None:
        return {}
    selected: list[tuple[str, ...]] = []
    for item in request.session.items:
        if (
            getattr(item, "originalname", None)
            != "test_cpu_ooo_zvvm_elaboration_guards"
        ):
            continue
        callspec = getattr(item, "callspec", None)
        if callspec is None:
            continue
        key = tuple(callspec.params["flags"])
        if key not in selected:
            selected.append(key)
    if not selected:
        return {}
    root = tmp_path_factory.mktemp("zvvm_lint")
    workers = bounded_subprocess_workers(4)
    if workers > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(selected))) as pool:
            futs = [
                (
                    flags,
                    pool.submit(_run_cpu_ooo_zvvm_lint, root / f"case_{idx}", flags),
                )
                for idx, flags in enumerate(selected)
            ]
            return {flags: fut.result() for flags, fut in futs}
    return {
        flags: _run_cpu_ooo_zvvm_lint(root / f"case_{idx}", flags)
        for idx, flags in enumerate(selected)
    }


@pytest.mark.skipif(shutil.which("verilator") is None, reason="requires Verilator")
@pytest.mark.parametrize(
    "flags,expect_ok,match_text",
    [
        (["-GVECTOR=1", "-GVLEN=512"], True, ""),
        *[
            (
                ["-GVECTOR=1", f"-GVLEN={width}", f"-GVECTOR_FP_LANES={lanes}"],
                True,
                "",
            )
            for width, lanes in ((128, 2), (256, 2), (256, 4), (512, 2), (512, 4))
        ],
        (
            [
                "-GVECTOR=0",
                "-GVLEN=256",
                "-DFROST_ZFBFMIN=1",
                "-DFROST_VECTOR_ZVFBFMIN=1",
                "-DFROST_VECTOR_ZVFBFWMA=1",
                "-DFROST_VECTOR_BF16_ROLLING=0",
                "-DFROST_VEC_FP_ROLLING=0",
                "-DFROST_DOT_FP_PAIR=0",
            ],
            True,
            "",
        ),
        *[([f"-GVLEN={vlen}", "-GVECTOR=1"], True, "") for vlen in (128, 256)],
        (
            [
                "-GVECTOR=1",
                "-GVLEN=512",
                "-DFROST_VECTOR_ZVVM_STATE=0",
                "-DFROST_VECTOR_ZVVM_TILE=0",
                "-DFROST_VECTOR_ZVVM_INT=0",
                "-DFROST_VECTOR_ZVVM_BF16=0",
            ],
            True,
            "",
        ),
        (["-GVECTOR=1", "-GVLEN=128", "-DFROST_VECTOR_ZVVM_STATE=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_STATE=1"], True, ""),
        *[
            (
                [
                    "-GVECTOR=1",
                    f"-GVLEN={vlen}",
                    "-DFROST_VECTOR_ZVVM_TILE=1",
                    "-DFROST_VECTOR_ZVVM_INT=1",
                    "-DFROST_VECTOR_ZVVM_BF16=1",
                ],
                True,
                "",
            )
            for vlen in VLENS
        ],
        (["-GVECTOR=1", "-GVLEN=128", "-DFROST_VECTOR_ZVVM_TILE=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_TILE=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=128", "-DFROST_VECTOR_ZVVM_INT=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_INT=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=128", "-DFROST_VECTOR_ZVVM_BF16=1"], True, ""),
        (["-GVECTOR=1", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_BF16=1"], True, ""),
        (
            [
                "-GVECTOR=1",
                "-GVLEN=128",
                "-DFROST_VECTOR_ZVVM_INT=1",
                "-DFROST_VECTOR_ZVVM_BF16=1",
            ],
            True,
            "",
        ),
        (
            [
                "-GVECTOR=1",
                "-GVLEN=256",
                "-DFROST_VECTOR_ZVVM_INT=1",
                "-DFROST_VECTOR_ZVVM_BF16=1",
            ],
            True,
            "",
        ),
        (
            ["-GVECTOR=0", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_TILE=1"],
            False,
            "requires VECTOR=1",
        ),
        (
            ["-GVECTOR=1", "-GVLEN=512", "-DFROST_VECTOR_ZVVM_TILE=1"],
            True,
            "",
        ),
        (
            ["-GVECTOR=0", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_STATE=1"],
            False,
            "requires VECTOR=1",
        ),
        (
            ["-GVECTOR=0", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_INT=1"],
            False,
            "requires VECTOR=1",
        ),
        (
            ["-GVECTOR=0", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_BF16=1"],
            False,
            "requires VECTOR=1",
        ),
        (
            ["-GVECTOR=1", "-GVLEN=512", "-DFROST_VECTOR_ZVVM_STATE=1"],
            True,
            "",
        ),
        (
            ["-GVECTOR=1", "-GVLEN=512", "-DFROST_VECTOR_ZVVM_INT=1"],
            True,
            "",
        ),
        (
            ["-GVECTOR=1", "-GVLEN=512", "-DFROST_VECTOR_ZVVM_BF16=1"],
            True,
            "",
        ),
        (
            ["-GVECTOR=1", "-GVLEN=256", "-DFROST_VECTOR_ZVVM_STATE=2"],
            False,
            "ZvvmStateValue2Bit",
        ),
    ],
)
def test_cpu_ooo_zvvm_elaboration_guards(
    _zvvm_elaboration_results: dict[tuple[str, ...], tuple[int, str]],
    flags: list[str],
    expect_ok: bool,
    match_text: str,
) -> None:
    """Check legal Zvvm configurations and diagnostics at elaboration."""
    returncode, output = _zvvm_elaboration_results[tuple(flags)]
    if expect_ok:
        assert returncode == 0, output[-4000:]
    else:
        assert returncode != 0, f"expected elaboration failure for {flags}"
        assert match_text in output, output[-4000:]
