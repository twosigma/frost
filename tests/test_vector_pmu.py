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

"""CPU-independent checks for the vector useful-work contract."""

import importlib
import re
from pathlib import Path
import subprocess

import pytest

from vector_pmu import APP, cases, check_output


@pytest.mark.parametrize("vlen", (256, 512))
@pytest.mark.parametrize("lanes", (2, 4))
@pytest.mark.parametrize("mul_lanes", (4, 8))
def test_matrix_geometry(vlen: int, lanes: int, mul_lanes: int) -> None:
    """Check full-lane rates independently against VLEN and element width."""
    table = cases(vlen, fp_lanes=lanes, mul_lanes=mul_lanes)
    long_products = {
        "int_mul_e8_m4",
        "int_mul_e16_m4",
        "int_mul_e32_m4",
        "int_mul_e64_m4",
        "dot4_m4_chain",
    }
    for name, row in table.items():
        expected_trips = 33 if row.tier == "A1" else 9
        if vlen == 512 and name in long_products:
            expected_trips = 65
        assert row.sim_trips(vlen) == expected_trips
    products_per_reg = vlen // (64 * mul_lanes) if vlen == 512 else 1
    sectors_per_reg = vlen // 256
    assert {c.event for c in table.values()} == {
        "GRP",
        "MUL",
        "DOT",
        "FP",
        "CRYPTO",
        "LD",
        "ST",
    }
    for sew in (8, 16, 32, 64):
        for op, rate in (
            ("int_alu", 1),
            ("int_mul", products_per_reg),
            ("int_mac", products_per_reg),
            ("int_red", sectors_per_reg),
        ):
            case = table[f"{op}_e{sew}_m4"]
            assert case.width == sew and case.beats == case.groups * rate
        if sew != 8:
            for op in ("fma_m8", "add", "mul"):
                case = table[f"fp{sew}_{op}"]
                assert case.width == sew and case.beats == case.groups * vlen // (
                    lanes * sew
                )
        assert table[f"vdiv_e{sew}"].beats == vlen // sew
    for name in (
        "fp16w32_fma_m4",
        "fp32w64_fma_m4",
        "vfmin_e32",
        "vmfeq_e32",
        "fp32_redmax",
    ):
        case = table[name]
        assert case.beats == case.groups * vlen // (lanes * case.width)
    assert table["vfcvt_fx_e32_m8"].beats == 32 * sectors_per_reg
    assert table["vfdiv_e64"].beats == 8 * sectors_per_reg
    for name in ("sat_e8", "sat_e16", "sat_e32", "sat_e64", "clip_e16", "frac_e16"):
        assert table[name].beats == products_per_reg
    assert table["frac_e16"].event == (
        "MUL" if vlen == 512 and mul_lanes == 8 else "GRP"
    )
    for name in ("wmul_e8", "wmac_e16", "wmac_e32"):
        assert table[name].beats == 8 * products_per_reg
    assert table["mask_half_e8"].divisor == 2
    assert table["mask_logic"].beats == vlen // 64
    assert (
        table["mask_prefix"].beats == 1 and table["mask_prefix"].divisor == 512 // vlen
    )
    assert table["slide_e32"].beats == 4 and table["slide_e32"].divisor == 1
    assert (
        table["gather_e32"].beats == 4 * vlen // 32 and table["gather_e32"].divisor == 1
    )
    assert (
        table["compress_e32"].beats == 4 * vlen // 32
        and table["compress_e32"].divisor == 1
    )
    assert table["dot4_m4_chain"].beats == 4 * products_per_reg
    assert table["dot4_ld_m2"].beats == 24 * products_per_reg
    for name in (
        "vle32_m8_warm",
        "vse32_m8_warm",
        "vlse32_s8",
        "vlse32_s64",
        "vluxei32",
        "vlseg4e32",
    ):
        case = table[name]
        assert case.beats * 32 // case.divisor == (vlen // 8) * case.groups * (
            4 if name == "vlseg4e32" else 1
        )


def test_crypto_checksums(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reproduce the checked 64-bit words using the instruction test models."""
    monkeypatch.syspath_prepend(str(APP.parents[2] / "verif"))
    aes = importlib.import_module("cocotb_tests.vector.test_vec_aes_group")
    sha = importlib.import_module("cocotb_tests.vector.test_vec_sha2_group")
    gh = importlib.import_module("cocotb_tests.vector.test_vec_ghash_group")
    k = sum(1 << (32 * i) for i in range(4))
    state = g = 0
    a = b = [0] * 4
    refs: dict[str, list[int]] = {
        key: [] for key in ("aes", "sha256", "sha512", "ghash")
    }
    for i in range(1, 8 * 257 + 1):
        state = aes.model("EM", 0, state, k)
        g = gh.zvkg(g, k, k, False)
        a = sha.model("CL", 32, a, [1] * 4, [1] * 4)
        b = sha.model("CL", 64, b, [1] * 4, [1] * 4)
        if i in (8, 72, 264, 2056):
            for words, value in zip(
                refs.values(), (state, a[0] + (a[1] << 32), b[0], g), strict=True
            ):
                words.append(value & ((1 << 64) - 1))
    source = (APP / "main.c").read_text()
    for name, words in refs.items():
        block = source.split(f"{name}[]", 1)[1].split("}", 1)[0]
        assert [int(v, 16) for v in re.findall(r"0x[0-9a-f]+", block)] == words


@pytest.mark.parametrize("vlen", (256, 512))
@pytest.mark.parametrize("lanes", (2, 4))
def test_telemetry_checks(vlen: int, lanes: int) -> None:
    """Reject missing, duplicated, misgraded, misrouted and dead PMU samples."""
    rows: list[str] = []
    for name, case in cases(vlen, fp_lanes=lanes).items():
        gate = case.tier == "A1"
        work = case.repeat * case.beats
        trips = case.sim_trips(vlen)
        cycles = work * trips
        rows.extend(
            (
                f"DELTA,{cycles - 1},{cycles - 1},{work * (trips - 1)}",
                "B,100,90,1,2,3,4,5,6",
                "C,100,10,0,0,0,0,1,3",
                f"VECUTIL_CSV,{name},{case.tier},B0,{trips},{cycles},{cycles},{trips * work},{100 / case.divisor:.2f},"
                + ("80,executor,PASS" if gate else "0,executor,INFO"),
            )
        )
    output = "\n".join(rows)
    assert check_output(output, vlen=vlen, fp_lanes=lanes) == len(
        cases(vlen, fp_lanes=lanes)
    )
    if vlen == 512:
        old = output.replace("int_mul_e8_m4,A1,B0,65,", "int_mul_e8_m4,A1,B0,33,")
        with pytest.raises(AssertionError, match="int_mul_e8_m4"):
            check_output(old, vlen=vlen, fp_lanes=lanes)
    with pytest.raises(AssertionError, match="fp16_fma_m8"):
        check_output(output, vlen=vlen, fp_lanes=4 if lanes == 2 else 2)
    with pytest.raises(AssertionError):
        check_output(output, vlen=512 if vlen == 256 else 256, fp_lanes=lanes)
    for invalid in (
        "\n".join(rows[1:]),
        output + "\n" + rows[0],
        output.replace("100.00", "99.99", 1),
        output.replace("80,executor,PASS", "0,executor,INFO", 1),
        output.replace(",1,2,3,4,5,6", ",1,0,3,4,5,6"),
        output.replace(",1,3\n", ",0,3\n"),
        output.replace("B0,33,2112,2112,2112,100.00", "B0,33,2641,2112,2112,79.97", 1),
    ):
        with pytest.raises(AssertionError):
            check_output(invalid, vlen=vlen, fp_lanes=lanes)


def test_perf_group_read(tmp_path: Path) -> None:
    """Decode reordered kernel IDs and fail closed for invalid group reads."""
    program = tmp_path / "read_group"
    source = """
#include "pmu_linux.h"
#include <assert.h>
int main(void) {
    struct group_read r = {.nr=8, .enabled=100, .running=100};
    struct sample out;
    unsigned selectors[NCOUNTERS] = {[3]=ACTIVE};
    uint64_t ids[8];
    for (int i=0; i<8; ++i) {
        ids[i]=UINT64_MAX-i;
        r.pair[7-i].id=ids[i];
        r.pair[7-i].value=i+1;
    }
    #define valid() decode_group(&r,sizeof r,ids,selectors,&out)
    assert(valid());
    assert(out.value[CYCLES]==1 && out.value[3]==8);
    assert(!decode_group(&r,sizeof r-8,ids,selectors,&out));
    r.nr=7;
    assert(!valid());
    r.nr=8;
    r.running=99;
    assert(!valid());
    r.running=r.enabled=0;
    assert(!valid());
    r.running=r.enabled=100;
    r.pair[0].id=ids[1];
    assert(!valid());
    r.pair[0].id=0;
    assert(!valid());
    r.pair[0].id=ids[7];
    r.pair[0].value=0;
    assert(!valid());
    selectors[3]=BOTH;
    assert(valid());
    r.pair[7].value=0;
    assert(!valid());
}
"""
    subprocess.run(
        ["cc", "-O2", "-I", str(APP), "-x", "c", "-", "-o", str(program)],
        text=True,
        input=source,
        check=True,
    )
    subprocess.run([str(program)], check=True)
