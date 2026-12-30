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

"""Raw BF16 signatures, legality, boxing and model-comparison policy."""

from dataclasses import replace
from itertools import product
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "verif")]
from fpga.common.bf16 import Profile  # noqa: E402
from models.bf16_ref import (  # noqa: E402
    CONVERSIONS,
    GROUPS,
    MAC_CASES,
    NV,
    NX,
    VV,
    Image,
    arithmetic,
    box,
    check_vrf,
    decode,
    execute,
    geometry,
    probe,
)


del sys.path[:2]


@pytest.mark.parametrize(
    ("row", "vector", "want"),
    (
        ("100", False, ("zfbfmin",)),
        ("010", True, ("zvfbfmin",)),
        ("111", True, ("zfbfmin", "zvfbfmin", "zvfbfwma")),
    ),
)
def test_bf16_short_extension_list(
    row: str, vector: bool, want: tuple[str, ...]
) -> None:
    """Publish BF16 even when the list lacks half precision and AIA."""
    profile = Profile(row, vector=vector, half=False)
    base = ("i", "m", "a", "f", "d", "c") + (("v",) if vector else ())
    assert profile.device_tree(base) == (*base, *want)
    stale = ("zfbfmin", "zvfbfmin", "zvfbfwma")
    assert profile.device_tree((*base, *stale)) == (*base, *want)
    assert profile.device_tree((*base, "smaia")) == (*base, *want, "smaia")


def test_directed_bits_and_flags() -> None:
    """Include the independent tininess, cancellation and signed borrow witnesses."""
    for a, b, c, rm, expected, flags in MAC_CASES:
        assert arithmetic(VV, a, b, c, rm) == (expected, flags)
    for op, x, rm, expected, flags in CONVERSIONS:
        assert arithmetic(op, x, rm=rm) == (expected, flags)


def test_profiles() -> None:
    """Check every feature combination without relying on implied model options."""
    for switch in (
        "FROST_ZFBFMIN",
        "FROST_VECTOR_ZVFBFMIN",
        "FROST_VECTOR_ZVFBFWMA",
        "FROST_VECTOR_BF16_ROLLING",
        "FROST_VECTOR_ZVFH",
    ):
        for invalid in ("", "true", "-1", "2"):
            with pytest.raises(ValueError):
                Profile.from_env({switch: invalid}, True)
    for s, v, a, rolling, half, vector in product((False, True), repeat=6):
        row = "".join(str(int(x)) for x in (s, v, a))
        if (a and not (s and v)) or (rolling and not v) or (v and not vector):
            with pytest.raises(ValueError):
                Profile(row, vector, rolling, half)
            continue
        profile = Profile(row, vector, rolling, half)
        expected_published = profile.enabled
        assert profile.published == expected_published
        base: tuple[str, ...] = ("i", "m", "a", "f", "d", "c", "zfhmin")
        if vector:
            base += ("v", "zvfhmin", "zvfh")
        extensions = profile.device_tree((*base, "zfbfmin", "smaia"))
        assert {"zfbfmin", "zvfbfmin", "zvfbfwma"}.intersection(extensions) == set(
            expected_published
        )
        if "zfbfmin" in expected_published:
            assert extensions.index("zfbfmin") < extensions.index("zfhmin")
        if "zvfbfmin" in expected_published:
            anchor = "zvfh" if half else "zvfhmin"
            assert extensions.index("zvfbfmin") < extensions.index(anchor)
        if "zvfbfwma" in expected_published:
            assert extensions.index("zvfbfmin") < extensions.index("zvfbfwma")
        assert ("zvfh" in extensions) == (half and vector)
        assert ("zvfhmin" in extensions) == vector
        assert (
            Profile.from_env(dict(x.split("=") for x in profile.defines), vector)
            == profile
        )
        assert ("zvfh" in profile.spike.split("_")) == (half and vector)
        assert ("zvl256b" in profile.spike) == vector
    default = Profile.from_env({}, True)
    assert default == Profile("111", True, True, True)
    assert default == Profile.from_env({"FROST_VECTOR_BF16_ROLLING": "1"}, True)
    assert default.published == ("zfbfmin", "zvfbfmin", "zvfbfwma")
    for vlen in (128, 256, 512):
        if vlen == 128:
            with pytest.raises(ValueError, match="requires VLEN 256 or 512"):
                Profile("111", rolling=True, vlen=vlen)
            with pytest.raises(ValueError, match="requires VLEN 256 or 512"):
                Profile.from_env({"FROST_VECTOR_BF16_ROLLING": "1"}, True, vlen=vlen)
        for row in ("000", "100", "010", "110", "111"):
            env = dict(
                zip(
                    ("FROST_ZFBFMIN", "FROST_VECTOR_ZVFBFMIN", "FROST_VECTOR_ZVFBFWMA"),
                    row,
                    strict=True,
                )
            )
            implicit = Profile.from_env(env, True, vlen=vlen)
            assert implicit.published == Profile(row).enabled
            expect_rolling = vlen in (256, 512) and row[1] == "1"
            assert implicit == Profile(row, rolling=expect_rolling, vlen=vlen)
            assert [
                ext for ext in implicit.spike.split("_") if ext.startswith("zvl")
            ] == [f"zvl{vlen}b"]
            assert Profile.from_env(
                {**env, "FROST_VECTOR_BF16_ROLLING": "0"}, True, vlen=vlen
            ) == Profile(row, vlen=vlen)
    with pytest.raises(ValueError, match="rolling needs Zvfbfmin"):
        Profile.from_env(
            {
                "FROST_VECTOR_ZVFBFMIN": "0",
                "FROST_VECTOR_ZVFBFWMA": "0",
                "FROST_VECTOR_BF16_ROLLING": "1",
            },
            True,
        )
    assert Profile.from_env({}, False) == Profile("100", False, False, True)
    assert Profile.from_env({"FROST_ZFBFMIN": "0"}, False) == Profile(
        "000", False, False, True
    )
    with pytest.raises(ValueError, match="Zvfbfmin needs VECTOR"):
        Profile.from_env({"FROST_VECTOR_ZVFBFMIN": "1"}, False)
    for s, v, a, rolling, half, vector in product((False, True), repeat=6):
        row = "".join(str(int(x)) for x in (s, v, a))
        if (a and not (s and v)) or (rolling and not v) or (v and not vector):
            continue
        for word, enabled, value, flags in (
            (0x448100D3, s, box(0x3F80, 16), NX),
            (0x406100D3, s, box(0x3F800000, 32), 0),
            (0x4A2E90D7, v, 0x3F80, NX),
            (0x4A469457, v, 0x3F800000, 0),
            (0xEE621457, a, 0x40400000, 0),
            (0xEE405457, a, 0x40400000, 0),
        ):
            old = probe(word)
            got = execute(word, old, row, vector=vector)
            if not enabled:
                assert got.trap == (2, old.pc, word) and got.after == old
                continue
            assert (
                not got.trap and got.after.flags == flags and got.after.pc == old.pc + 4
            )
            if got.shape:
                assert got.after.read(got.shape.dest.start, 0, got.shape.dw) == value
            else:
                assert got.after.fp[1] == value


def test_legality_and_sticky_flags() -> None:
    """Check reserved encodings, full SEW and LMUL, bounds, FS, VS and dynamic rm."""
    for bad in (0x4A2E10D7, 0x4A2ED0D7, 0xEA621457, 0x402010D7):
        assert decode(bad) is None
    for word in (0xEEA21457, 0xEEA05457, 0xEE651457, 0xEC021457):
        assert execute(word, probe(word, vt=9)).trap
    # At m1, reject each masked v0 role independently, including vd.
    for word in (0xEC021457, 0xEC601457, 0xEC621057):
        assert decode(word) == VV and execute(word, probe(word)).trap
    assert not execute(0xEE021457, probe(0xEE021457)).trap
    assert not execute(0x4AA69457, probe(0x4AA69457, vt=9)).trap
    for vt in range(512):
        allowed = vt < 256 and (vt >> 3 & 7) == 1 and vt & 7 in GROUPS
        assert bool(geometry(0xEE821857, vt, 1, 0)) == allowed
    for lm, (_, _, scale) in GROUPS.items():
        n = scale * 4
        for length, start in product(range(n + 2), (*range(n + 1), 255, 65535)):
            assert bool(geometry(0xEE821857, 8 | lm, length, start)) == (
                length <= n and start < n
            )
    for fs, vs, frm, rm in product(range(4), range(4), range(8), range(8)):
        old = Image(fs=fs, vs=vs, frm=frm, flags=8, vl=0, start=1)
        for word in (0x4A2E90D7, 0x4A469457, 0xEE621457, 0xEE405457):
            got = execute(word, old)
            assert bool(got.trap) == (not fs or not vs or frm >= 5)
            assert got.after.flags == 8 and got.after.start == (1 if got.trap else 0)
        for word in (0x448100D3, 0x406100D3):
            got = execute(word | (rm << 12), old)
            assert bool(got.trap) == (not fs or (frm if rm == 7 else rm) >= 5)
    for row in ("000", "100", "010", "110", "111", "001", "011", "101"):
        for word in (0xEE621457, 0xEE405457):
            assert bool(execute(word, Image(), row).trap) == (row != "111")
            assert execute(word, Image(), row, vector=False).trap


@pytest.mark.parametrize("word", (0x48A69457, 0x488E9457))
def test_mixed_eew(word: int) -> None:
    """Distinguish strict preservation from whole-element ISA agnostic choices."""
    old = probe(word, vt=9, vl=3, start=1)
    result = execute(word, old)
    assert result.shape and result.shape.mixed
    width = result.shape.dw
    assert result.after.read(8, 1, width) == (0x3F80 if width == 2 else 0x3F800000)
    assert result.delta == (NX if width == 2 else 0)
    for index in (0, 1, 2, 3, 31):
        at = 256 + index * width
        data = bytearray(result.after.vrf)
        data[at : at + width] = bytes([255]) * width
        with pytest.raises(AssertionError):
            check_vrf(old, result, data)
        if index >= 2:
            check_vrf(old, result, data, isa=True)
            data[at] = 0
        with pytest.raises(AssertionError):
            check_vrf(old, result, data, isa=True)
    for image in (replace(old, start=3), replace(old, vl=0)):
        empty = execute(word, image)
        assert empty.after.vrf == old.vrf and not empty.writes and not empty.delta
        with pytest.raises(AssertionError):
            check_vrf(image, empty, bytes(1024), isa=True)
    disjoint = execute((word & ~(31 << 20)) | (16 << 20), old)
    assert disjoint.shape and not disjoint.shape.mixed
    for index in (2, 3):
        data = bytearray(disjoint.after.vrf)
        at = 256 + index * width
        data[at : at + width] = bytes([255]) * width
        with pytest.raises(AssertionError):
            check_vrf(old, disjoint, data, isa=True)


def test_masked_box_and_reservations() -> None:
    """No speculative scalar invalid and no missing high FP32 source word."""
    word = 0xEC405457
    image = probe(word, flags=8)
    for old in (image, replace(image, vl=0), replace(image, start=1)):
        result = execute(word, old)
        assert (
            result.after.flags == 8
            and result.after.vrf == old.vrf
            and not result.after.start
        )
    image = replace(image, vrf=bytes([1]) + image.vrf[1:])
    for bit in range(15, 64):
        f0 = box(0x7F81, 16) ^ (0 if bit == 15 else 1 << bit)
        result = execute(word, replace(image, fp=(f0, *image.fp[1:])))
        assert result.after.read(8, 0, 4) == 0x7FC00000
        assert result.delta == (NV if bit == 15 else 0)
    n = geometry(0x4B0E9457, 10, 1, 0)
    assert n and n.masks() == (0x00FF0F00, 0xF00)
    m = geometry(0xEC441857, 10, 48, 0)
    assert m and m.masks() == (0x00FF0FF1, 0x00FF0000)


def test_single_bit_neighbors() -> None:
    """Mutate all fields and reconstruct the expected operation from scalar/vector fields."""
    from models.bf16_ref import NARROW, SN, SW, VF, WIDEN

    for seed, bit in product(
        (0x448100D3, 0x406100D3, 0x4A2E90D7, 0x4A469457, 0xEE621457, 0xEE405457),
        range(32),
    ):
        w = seed ^ (1 << bit)
        expected = None
        if w & 127 == 0x53:
            expected = {0x448: SN, 0x406: SW}.get(w >> 20)
        if w & 127 == 0x57:
            form = w >> 12 & 7
            if w >> 26 == 0x12 and form == 1:
                expected = {13: WIDEN, 29: NARROW}.get(w >> 15 & 31)
            if w >> 26 == 0x3B:
                expected = {1: VV, 5: VF}.get(form)
        assert decode(w) == expected, hex(w)
