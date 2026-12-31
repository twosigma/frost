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

"""Fast checks of the TestRIG vector-instruction trace generator.

verif/testrig/vector.py writes the traces that tests/test_testrig.py --vector
replays on FROST and the Sail model. These check that each trace word is the
instruction its comment names, that traces are reproducible, that the Sail
configurations differ only in VLEN and are accepted, and, with two Sail
instances standing in for the two implementations, that the traces are
deterministic and sensitive to the vector length.
"""

import importlib
import json
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIF_DIR = REPO_ROOT / "verif"
if str(VERIF_DIR) not in sys.path:
    sys.path.insert(0, str(VERIF_DIR))
vector = importlib.import_module("testrig.vector")
vector_segments = importlib.import_module("testrig.vector_segments")
test_testrig = importlib.import_module("test_testrig")

WORD = re.compile(r"^\.4byte (0x[0-9a-f]{8})\s+# (.+)$")
TRACE_WORD = re.compile(r"(?m)(?=^[ \t]*\.(?:2|4)byte[ \t]+)")


def test_traces_are_reproducible(tmp_path: Path) -> None:
    """The same seed gives the same traces, and a different seed does not."""
    first = vector.write_tests(tmp_path / "a", 3, 7, 20, 128)
    again = vector.write_tests(tmp_path / "b", 3, 7, 20, 128)
    other = vector.write_tests(tmp_path / "c", 3, 8, 20, 128)
    assert [p.read_text() for p in first] == [p.read_text() for p in again]
    assert [p.read_text() for p in first] != [p.read_text() for p in other]


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_trace_shape(vlen: int) -> None:
    """Setup and read-out are kept whole; the read-out covers every element."""
    lines = vector.trace(random.Random(1), vlen, 10)
    assert lines.count(".noshrink") == 2 and lines.count(".shrink") == 1
    tail = lines[len(lines) - 1 - lines[::-1].index(".noshrink") :]
    readout = [w for w in tail if "vmv.x.s" in w or "vslidedown" in w]
    # v0..v31: one vmv.x.s per element, and a slide for every element but 0.
    elements = vlen // vector.ELEMENT_BITS
    assert len(readout) == 32 * (2 * elements - 1)


def test_random_vector_fields() -> None:
    """Inspect final words for v31 reachability and source-width conflicts."""
    rng = random.Random(1755)
    fields: set[int] = set()
    for lm in (1, 2, 4, 8):
        for word, _ in vector._random_operations(rng, lm, 2000):
            f3 = (word >> 12) & 7
            source = (word >> 15) & 31
            regs = [(word >> 7) & 31, (word >> 20) & 31]
            if f3 in (0, 2):
                regs.append(source)
            if f3 in (4, 6):
                assert source == 14
            assert all(reg % lm == 0 for reg in regs)
            assert word >> 25 & 1 or 0 not in regs
            fields.update(i for i, reg in enumerate(regs) if reg == 31)
    assert fields == {0, 1, 2}


def test_unsupported_vlen_rejected(tmp_path: Path) -> None:
    """Only the vector lengths with a Sail configuration are accepted."""
    with pytest.raises(ValueError):
        vector.write_tests(tmp_path, 1, 1, 10, 64)


def test_words_match_the_assembler(tmp_path: Path) -> None:
    """Every word is what the assembler produces for the text beside it."""
    gcc = shutil.which("riscv64-linux-gcc")
    objdump = shutil.which("riscv64-linux-objdump")
    if gcc is None or objdump is None:
        pytest.skip("riscv64-linux-gcc is not installed (it is in the frost image)")
    entries = []
    for path in vector.write_tests(tmp_path / "t", 4, 3, 30, 256):
        for line in path.read_text().splitlines():
            match = WORD.match(line)
            if match:
                entries.append((int(match.group(1), 16), match.group(2)))
    source = tmp_path / "all.S"
    # The comments carry the assembly; csrr and vector names need the vector march.
    source.write_text("\n".join(text.split("  #")[0] for _, text in entries) + "\n")
    obj = tmp_path / "all.o"
    subprocess.run(
        [
            gcc,
            "-march=rv64imafdv_zicsr",
            "-mabi=lp64d",
            "-c",
            str(source),
            "-o",
            str(obj),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    raw = subprocess.run(
        [objdump, "-d", str(obj)], check=True, capture_output=True, text=True
    ).stdout
    words = [
        int(match.group(1), 16)
        for match in re.finditer(r"^\s+[0-9a-f]+:\s+([0-9a-f]{8})\s", raw, re.MULTILINE)
    ]
    assert words
    assert words == [word for word, _ in entries]


def test_vlen_configs_differ_only_in_vlen() -> None:
    """The three Sail overlays are one file with a different V.vlen_exp."""
    overlays = {}
    for vlen in vector.VECTOR_LENGTHS:
        overlay = test_testrig.load_sail_json(test_testrig.sail_vector_overlay(vlen))
        assert overlay["extensions"]["V"].pop("vlen_exp") == vlen.bit_length() - 1
        overlays[vlen] = overlay
    assert overlays[128] == overlays[256] == overlays[512]


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_sail_vector_config_validates(tmp_path: Path, vlen: int) -> None:
    """The merged configuration is accepted and enables V at the given length."""
    sail = shutil.which("sail_riscv_sim")
    if sail is None:
        pytest.skip("sail_riscv_sim is not installed (it is in the frost image)")
    config = test_testrig.write_sail_config(30, tmp_path, vlen=vlen)
    result = subprocess.run(
        [sail, "--config-override", str(config), "--validate-config"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    isa = subprocess.run(
        [sail, "--config-override", str(config), "--print-isa-string"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    base, *extensions = isa.strip().split("_")
    assert base == "rv64imafdcbvy" and "zyhybrid" in extensions, isa
    assert json.loads(config.read_text())["extensions"]["V"]["vlen_exp"] == (
        vlen.bit_length() - 1
    )


def _compare_two_sail(
    tmp_path: Path, trace_dir: Path, vlen_a: int | None, vlen_b: int | None
) -> subprocess.CompletedProcess[str]:
    """Run QuickCheckVEngine between two Sail instances, in scalar or vector mode."""
    sail = shutil.which("sail_riscv_sim")
    engine = shutil.which("QCVEngine")
    if sail is None or engine is None:
        pytest.skip("sail_riscv_sim or QCVEngine is not installed (frost image)")
    port_a, port_b = test_testrig.free_ports()
    processes = []
    try:
        for port, vlen in ((port_a, vlen_a), (port_b, vlen_b)):
            config_dir = tmp_path / f"sail_{port}"
            config_dir.mkdir()
            config = test_testrig.write_sail_config(30, config_dir, vlen=vlen)
            processes.append(
                subprocess.Popen(
                    [
                        sail,
                        "--config-override",
                        str(config),
                        "--disable-trap-loop-detection",
                        "--rvfi-dii",
                        str(port),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        for process, port in zip(processes, (port_a, port_b), strict=True):
            test_testrig.wait_for_sail_listener(process, port)
        return subprocess.run(
            [
                engine,
                "-a",
                str(port_a),
                "-b",
                str(port_b),
                "-r",
                vector.ARCHITECTURE
                if vlen_a or vlen_b
                else test_testrig.DEFAULT_ARCHITECTURE,
                "-d",
                str(trace_dir),
                "-v",
                "1",
                "-S",
                "--no-save",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    finally:
        for process in processes:
            process.kill()
            process.wait()


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_two_sail_instances_agree(tmp_path: Path, vlen: int) -> None:
    """Sail agrees with itself on the traces, so a mismatch is a real difference."""
    traces = tmp_path / "traces"
    vector.write_tests(traces, 4, 11, 20, vlen)
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )


def test_traces_see_the_vector_length(tmp_path: Path) -> None:
    """Sail at VLEN 256 against Sail at VLEN 128 is reported as a failure."""
    traces = tmp_path / "traces"
    vector.write_tests(traces, 2, 11, 20, 256)
    result = _compare_two_sail(tmp_path, traces, 256, 128)
    assert result.returncode != 0 or "Failure." in result.stdout.replace(
        "No Failure", ""
    )


def test_arguments() -> None:
    """--vector implies a vector length, and bad values are rejected."""
    arguments = test_testrig.parse_arguments(["--vector", "3"])
    assert arguments.vlen == 128 and arguments.vector == 3
    assert test_testrig.parse_arguments(["--trace", "x.S", "--vlen", "256"]).vlen == 256
    assert test_testrig.parse_arguments([]).vlen is None
    assert not arguments.vector_source_widths and not arguments.vector_directed
    for bad in (["--vector", "-1"], ["--vector", "2", "--vector-length", "0"]):
        with pytest.raises(SystemExit):
            test_testrig.parse_arguments(bad)
    with pytest.raises(SystemExit):
        test_testrig.parse_arguments(["--vector", "2", "--sscofpmf"])
    for option in ("--vector-source-widths", "--vector-directed"):
        with pytest.raises(SystemExit):
            test_testrig.parse_arguments([option, "--vlen", "128"])


@pytest.mark.parametrize("vector_directed", (False, True))
@pytest.mark.parametrize(
    ("vlen", "instructions"), ((128, 3467), (256, 5003), (512, 8075))
)
def test_vector_directed_replay(
    tmp_path: Path, vlen: int, instructions: int, vector_directed: bool
) -> None:
    """Plan all generated and directed CI traces for the selected width."""
    options = [
        "--vector",
        "12",
        "--vector-length",
        "20",
        "--vector-source-widths",
        "--seed",
        "42",
        "--vlen",
        str(vlen),
    ]
    if vector_directed:
        options.append("--vector-directed")
    arguments = test_testrig.parse_arguments(options)
    config = test_testrig.write_sail_config(30, tmp_path, vlen=vlen)
    plan = test_testrig.prepare_inputs(arguments, tmp_path, config)
    trace_dir = tmp_path / "vector"
    assert plan.command == ["-d", str(trace_dir)]
    expected = (47, instructions + 27881) if vector_directed else (15, instructions)
    assert (plan.traces, plan.instructions) == expected
    assert len(list(trace_dir.glob("vector_42_*.S"))) == 12
    for family in ("integer", "fp", "memory"):
        filename = f"vector_source_widths_{family}.S"
        assert (trace_dir / filename).read_bytes() == (
            VERIF_DIR / "testrig" / filename
        ).read_bytes()
    for filename, words, checks in (
        ("vector_state_results.S", 82, 67),
        ("vector_fractional_lmul.S", 54, 62),
        ("vector_fp_results_flags.S", 74, 51),
        ("vector_fli_h.S", 119, 174),
        ("vector_fma.S", 186, 146),
        ("vector_fp_compare.S", 206, 264),
        ("vector_fp_convert.S", 210, 209),
        ("vector_cached_load.S", 13, 4),
        ("vector_cached_store.S", 12, 4),
        ("vector_misaligned_ddr.S", 23, 10),
        ("vector_unit_stride.S", 926, 336),
        ("vector_int_compare.S", 261, 210),
        ("vector_strided.S", 1846, 629),
        ("vector_indexed.S", 1924, 645),
        ("vector_fof.S", 326, 208),
        ("vector_vstart_resume.S", 838, 338),
        ("vector_uncached.S", 953, 493),
        ("vector_scalar_nc_io_order.S", 89, 72),
        ("vector_prepare_pte_order.S", 62, 21),
        ("vector_page_reuse.S", 759, 201),
        ("vector_posted_order.S", 104, 110),
        ("vector_int_widen_narrow.S", 1753, 871),
        ("vector_fixed_point.S", 1701, 1206),
        ("vector_fp_single.S", 1446, 1068),
        ("vector_whole_reg.S", 826, 662),
        ("vector_fp_widen.S", 1519, 1149),
        ("vector_permutes.S", 1876, 714),
        ("vector_reductions.S", 1731, 796),
        ("vector_carry_borrow.S", 1875, 763),
        ("vector_mask_ops.S", 1424, 603),
        ("vector_int_mul_add.S", 1707, 554),
        ("vector_int_vx_merge.S", 2956, 1303),
    ):
        trace = trace_dir / filename
        assert trace.is_file() == vector_directed
        if vector_directed:
            assert trace.read_bytes() == (VERIF_DIR / "testrig" / filename).read_bytes()
            lines = trace.read_text().splitlines()
            assert sum(line.startswith(".4byte ") for line in lines) == words
            assert sum(line.startswith(".assert ") for line in lines) == checks
    _check_vector_store_readbacks(trace_dir.glob("*.S"))


_LMUL_NUM_DEN = {
    0: (1, 1),
    1: (2, 1),
    2: (4, 1),
    3: (8, 1),
    5: (1, 8),
    6: (1, 4),
    7: (1, 2),
}
_VMEM_WIDTH_BYTES = {0: 1, 5: 2, 6: 4, 7: 8}
_SCALAR_LOAD_WIDTH_BYTES = {0: 1, 4: 1, 1: 2, 5: 2, 2: 4, 6: 4, 3: 8}
_INT_RD_OPCODES = frozenset(
    {0x03, 0x13, 0x17, 0x1B, 0x2F, 0x33, 0x37, 0x3B, 0x53, 0x57, 0x67, 0x6F, 0x73}
)


def _vlmax(vlen: int, sew: int, lmul_code: int) -> int:
    num, den = _LMUL_NUM_DEN[lmul_code]
    return (vlen * num) // (sew * den)


def _signed12(word: int) -> int:
    imm = (word >> 20) & 0xFFF
    return imm - 0x1000 if imm & 0x800 else imm


def _signed5(value: int) -> int:
    return value - 32 if value & 16 else value


def _signed32(value: int) -> int:
    value &= 0xFFFF_FFFF
    return value - 0x1_0000_0000 if value & 0x8000_0000 else value


def _sext64(value: int) -> int:
    value &= 0xFFFF_FFFF_FFFF_FFFF
    return value - 0x1_0000_0000_0000_0000 if value & 0x8000_0000_0000_0000 else value


def _lmul_regs(lmul_code: int) -> int:
    num, den = _LMUL_NUM_DEN[lmul_code]
    return max(1, num // den)


def _update_int_reg_tracking(reg_val: dict[int, int | None], word: int) -> None:
    """Track simple scalar constant arithmetic and clear on any other rd write."""
    opcode = word & 0x7F
    if opcode not in _INT_RD_OPCODES:
        return
    if opcode == 0x57:
        funct3 = (word >> 12) & 7
        if funct3 != 7 and not (funct3 == 2 and (word >> 26) == 0x10):
            return
    rd = (word >> 7) & 0x1F
    if rd == 0:
        return
    if opcode == 0x37:  # lui
        reg_val[rd] = _signed32(word & 0xFFFF_F000)
        return
    if opcode == 0x13:
        funct3 = (word >> 12) & 7
        rs1 = (word >> 15) & 0x1F
        src = reg_val.get(rs1)
        if src is None:
            reg_val[rd] = None
        elif funct3 == 0:  # addi
            reg_val[rd] = _sext64(src + _signed12(word))
        elif funct3 == 1 and (word >> 26) == 0:  # slli
            shamt = (word >> 20) & 0x3F
            reg_val[rd] = _sext64((src & 0xFFFF_FFFF_FFFF_FFFF) << shamt)
        elif funct3 == 5 and (word >> 26) == 0:  # srli
            shamt = (word >> 20) & 0x3F
            reg_val[rd] = _sext64((src & 0xFFFF_FFFF_FFFF_FFFF) >> shamt)
        else:
            reg_val[rd] = None
        return
    if opcode == 0x33 and ((word >> 12) & 7) == 6 and (word >> 25) == 0:  # or
        a = reg_val.get((word >> 15) & 0x1F)
        b = reg_val.get((word >> 20) & 0x1F)
        if a is not None and b is not None:
            reg_val[rd] = _sext64(
                (a & 0xFFFF_FFFF_FFFF_FFFF) | (b & 0xFFFF_FFFF_FFFF_FFFF)
            )
            return
    reg_val[rd] = None


def _read_vgroup(
    regs: list[bytearray | None], base: int, count: int
) -> bytearray | None:
    if count == 0:
        return bytearray()
    if base + count > 32:
        return None
    out = bytearray()
    for reg in regs[base : base + count]:
        if reg is None:
            return None
        out.extend(reg)
    return out


def _write_vgroup(
    regs: list[bytearray | None], base: int, count: int, buf: bytearray, vlenb: int
) -> None:
    for offset in range(count):
        regs[base + offset] = bytearray(buf[offset * vlenb : (offset + 1) * vlenb])


def _invalidate_vgroup(
    vrf: dict[int, list[bytearray | None]], base: int, count: int
) -> None:
    for regs in vrf.values():
        for reg in range(base, min(32, base + count)):
            regs[reg] = None


def _update_vec_reg_tracking(
    vrf: dict[int, list[bytearray | None]],
    reg_val: dict[int, int | None],
    sew: int | None,
    lmul_code: int | None,
    vl_by_vlen: dict[int, int] | None,
    word: int,
) -> None:
    """Track simple unmasked vector index builders and invalidate untracked writes."""
    opcode = word & 0x7F
    if opcode == 0x07:
        width = (word >> 12) & 7
        if width not in _VMEM_WIDTH_BYTES:
            return
        vd = (word >> 7) & 0x1F
        mop = (word >> 26) & 3
        umop = (word >> 20) & 0x1F
        if mop == 0 and umop == 0x08:
            count = ((word >> 29) & 7) + 1
            _invalidate_vgroup(vrf, vd, count)
            return
        if sew is None or lmul_code is None or lmul_code not in _LMUL_NUM_DEN:
            _invalidate_vgroup(vrf, vd, 8)
            return
        num, den = _LMUL_NUM_DEN[lmul_code]
        if mop in (1, 3):
            count = max(1, num // den)
        elif mop == 0 and umop == 0x0B:
            count = 1
        else:
            eew = _VMEM_WIDTH_BYTES[width] * 8
            count = min(8, max(1, (eew * num + sew * den - 1) // (sew * den)))
        _invalidate_vgroup(vrf, vd, count)
        return
    if opcode != 0x57:
        return
    funct3 = (word >> 12) & 7
    if funct3 == 7:
        return
    funct6 = word >> 26
    if funct6 == 0x10 and funct3 == 2:  # vmv.x.s / vcpop.m / vfirst.m
        return
    vd = (word >> 7) & 0x1F
    if sew is None or lmul_code is None or vl_by_vlen is None:
        _invalidate_vgroup(vrf, vd, 8)
        return
    vm = (word >> 25) & 1
    vs2 = (word >> 20) & 0x1F
    vs1 = (word >> 15) & 0x1F
    count = _lmul_regs(lmul_code)
    elem_bytes = sew // 8
    mask = (1 << sew) - 1

    if vm == 1 and funct6 == 0x17 and funct3 in (3, 4) and vs2 == 0:  # vmv.v.i / .x
        sval = _signed5(vs1) if funct3 == 3 else reg_val.get(vs1)
        if sval is None:
            _invalidate_vgroup(vrf, vd, count)
            return
        enc = (sval & mask).to_bytes(elem_bytes, "little")
        for v, vl in vl_by_vlen.items():
            vlenb = v // 8
            buf = (
                bytearray(count * vlenb)
                if vl == _vlmax(v, sew, lmul_code)
                else _read_vgroup(vrf[v], vd, count)
            )
            if buf is None:
                _invalidate_vgroup({v: vrf[v]}, vd, count)
                continue
            for idx in range(vl):
                buf[idx * elem_bytes : (idx + 1) * elem_bytes] = enc
            _write_vgroup(vrf[v], vd, count, buf, vlenb)
        return
    if vm == 1 and funct6 == 0x10 and funct3 == 6 and vs2 == 0:  # vmv.s.x
        sval = reg_val.get(vs1)
        if sval is None:
            _invalidate_vgroup(vrf, vd, 1)
            return
        enc = (sval & mask).to_bytes(elem_bytes, "little")
        for v, vl in vl_by_vlen.items():
            if vl > 0 and vrf[v][vd] is not None:
                vrf[v][vd][0:elem_bytes] = enc  # type: ignore[index]
        return
    if vm == 1 and funct6 == 0x0E and funct3 == 6:  # vslide1up.vx
        sval = reg_val.get(vs1)
        if sval is None:
            _invalidate_vgroup(vrf, vd, count)
            return
        enc0 = (sval & mask).to_bytes(elem_bytes, "little")
        for v, vl in vl_by_vlen.items():
            vlenb = v // 8
            src = _read_vgroup(vrf[v], vs2, count)
            dst = (
                bytearray(count * vlenb)
                if vl == _vlmax(v, sew, lmul_code)
                else _read_vgroup(vrf[v], vd, count)
            )
            if src is None or dst is None:
                _invalidate_vgroup({v: vrf[v]}, vd, count)
                continue
            if vl > 0:
                dst[0:elem_bytes] = enc0
                for idx in range(1, vl):
                    dst[idx * elem_bytes : (idx + 1) * elem_bytes] = src[
                        (idx - 1) * elem_bytes : idx * elem_bytes
                    ]
            _write_vgroup(vrf[v], vd, count, dst, vlenb)
        return
    if vm == 1 and funct6 == 0x14 and funct3 == 2 and vs2 == 0 and vs1 == 0x11:  # vid.v
        for v, vl in vl_by_vlen.items():
            vlenb = v // 8
            dst = (
                bytearray(count * vlenb)
                if vl == _vlmax(v, sew, lmul_code)
                else _read_vgroup(vrf[v], vd, count)
            )
            if dst is None:
                _invalidate_vgroup({v: vrf[v]}, vd, count)
                continue
            for idx in range(vl):
                dst[idx * elem_bytes : (idx + 1) * elem_bytes] = (idx & mask).to_bytes(
                    elem_bytes, "little"
                )
            _write_vgroup(vrf[v], vd, count, dst, vlenb)
        return
    if vm == 1 and funct6 in (0x0B, 0x25) and funct3 == 3:  # vxor.vi / vsll.vi
        imm = (_signed5(vs1) & mask) if funct6 == 0x0B else (vs1 & (sew - 1))
        for v, vl in vl_by_vlen.items():
            vlenb = v // 8
            src = _read_vgroup(vrf[v], vs2, count)
            dst = (
                bytearray(count * vlenb)
                if vl == _vlmax(v, sew, lmul_code)
                else _read_vgroup(vrf[v], vd, count)
            )
            if src is None or dst is None:
                _invalidate_vgroup({v: vrf[v]}, vd, count)
                continue
            for idx in range(vl):
                val = int.from_bytes(
                    src[idx * elem_bytes : (idx + 1) * elem_bytes], "little"
                )
                out = ((val ^ imm) if funct6 == 0x0B else (val << imm)) & mask
                dst[idx * elem_bytes : (idx + 1) * elem_bytes] = out.to_bytes(
                    elem_bytes, "little"
                )
            _write_vgroup(vrf[v], vd, count, dst, vlenb)
        return
    _invalidate_vgroup(vrf, vd, min(8, 2 * count))


def _check_vector_mem_store_readbacks(
    trace: Path,
    blocks: list[str],
    words: list[int],
    *,
    allow_vstart_write: bool = False,
) -> None:
    """Verify immediate readback for unit-stride, mask, strided, indexed, segment and whole-register stores."""
    for block in blocks:
        assert block.lstrip().startswith(".4byte "), (
            f"{trace.name}: compressed instruction not allowed in vector store trace"
        )
    vl_by_vlen: dict[int, int] | None = None
    sew: int | None = None
    lmul: int | None = None
    vill = False
    reg_val: dict[int, int | None] = {0: 0}
    vrf: dict[int, list[bytearray | None]] = {
        v: [None] * 32 for v in vector.VECTOR_LENGTHS
    }
    for index, word in enumerate(words):
        opcode = word & 0x7F
        if opcode == 0x73:
            funct3 = (word >> 12) & 7
            if funct3 in (1, 2, 3, 5, 6, 7):
                csr = (word >> 20) & 0xFFF
                assert csr != 0x301, f"{trace.name}: misa access is disallowed"
                rs1_or_uimm = (word >> 15) & 0x1F
                is_write = funct3 in (1, 5) or rs1_or_uimm != 0
                assert allow_vstart_write or not (csr == 0x008 and is_write), (
                    f"{trace.name}: unexpected vstart write at index {index}"
                )
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            uimm = (word >> 15) & 0x1F
            sew_code = (vtype >> 3) & 7
            sew = 8 << sew_code
            lmul = vtype & 7
            if (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            ):
                vill = True
                vl_by_vlen = {v: 0 for v in vector.VECTOR_LENGTHS}
            else:
                vill = False
                vl_by_vlen = {
                    v: min(uimm, _vlmax(v, sew, lmul)) for v in vector.VECTOR_LENGTHS
                }
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            rs1 = (word >> 15) & 0x1F
            rd = (word >> 7) & 0x1F
            assert rs1 == 0 and rd != 0, (
                f"{trace.name}: dynamic vsetvli at index {index} hides VL"
            )
            vtype = (word >> 20) & 0xFF
            sew_code = (vtype >> 3) & 7
            sew = 8 << sew_code
            lmul = vtype & 7
            if (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            ):
                vill = True
                vl_by_vlen = {v: 0 for v in vector.VECTOR_LENGTHS}
            else:
                vill = False
                vl_by_vlen = {v: _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS}
        elif word & 0xFE00_707F == 0x8000_7057:  # vsetvl
            raise AssertionError(f"{trace.name}: vsetvl at index {index} hides VL")
        elif test_testrig.run_stats.is_vector_store(word):
            if re.search(r'(?m)^\.assert trap == 1(?:[ \t]+"|[ \t]*$)', blocks[index]):
                continue  # The replay enforces the trap assertion on each such store.
            assert re.search(r"(?m)^\.assert trap == 0\b", blocks[index]), (
                f"{trace.name}: retiring vector store at index {index} needs trap == 0"
            )
            assert ((word >> 28) & 1) == 0, (
                f"{trace.name}: reserved mew=1 store at index {index}"
            )
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            nfields = nf + 1
            rs2_or_sumop = (word >> 20) & 0x1F
            width = (word >> 12) & 7
            rs1 = (word >> 15) & 0x1F
            is_vsm = mop == 0 and rs2_or_sumop == 0x0B
            is_whole = mop == 0 and rs2_or_sumop == 0x08
            if is_whole:
                assert nf in (0, 1, 3, 7) and width == 0 and bool((word >> 25) & 1), (
                    f"{trace.name}: illegal whole-register store at index {index}"
                )
                per_vlen = {
                    v: set(range(nfields * (v // 8))) for v in vector.VECTOR_LENGTHS
                }
            else:
                assert not vill and vl_by_vlen is not None and sew is not None, (
                    f"{trace.name}: store before valid vset* config"
                )
                if mop == 0:
                    assert rs2_or_sumop in (0, 0x0B), (
                        f"{trace.name}: unsupported unit-stride sumop at index {index}"
                    )
                    if is_vsm:
                        assert nf == 0 and width == 0 and bool((word >> 25) & 1)
                        per_vlen = {
                            v: set(range((vl + 7) // 8)) for v, vl in vl_by_vlen.items()
                        }
                    else:
                        elem_bytes = _VMEM_WIDTH_BYTES[width]
                        seg_bytes = nfields * elem_bytes
                        per_vlen = {
                            v: set(range(vl * seg_bytes))
                            for v, vl in vl_by_vlen.items()
                        }
                elif mop == 2:  # strided or strided-segment
                    elem_bytes = _VMEM_WIDTH_BYTES[width]
                    seg_bytes = nfields * elem_bytes
                    stride = 0 if rs2_or_sumop == 0 else reg_val.get(rs2_or_sumop)
                    assert stride is not None, (
                        f"{trace.name}: unknown stride x{rs2_or_sumop} at index {index}"
                    )
                    per_vlen = {
                        v: {
                            i * stride + byte
                            for i in range(vl)
                            for byte in range(seg_bytes)
                        }
                        for v, vl in vl_by_vlen.items()
                    }
                else:  # indexed or indexed-segment (mop in (1, 3))
                    index_bytes = _VMEM_WIDTH_BYTES[width]
                    elem_bytes = sew // 8
                    seg_bytes = nfields * elem_bytes
                    per_vlen = {}
                    for v, vl in vl_by_vlen.items():
                        vlenb = v // 8
                        needed_regs = (vl * index_bytes + vlenb - 1) // vlenb
                        idx_buf = _read_vgroup(vrf[v], rs2_or_sumop, needed_regs)
                        assert idx_buf is not None, (
                            f"{trace.name}: unknown index vector v{rs2_or_sumop} "
                            f"at index {index}"
                        )
                        written: set[int] = set()
                        for i in range(vl):
                            offset = int.from_bytes(
                                idx_buf[i * index_bytes : (i + 1) * index_bytes],
                                "little",
                            )
                            elem_range = set(range(offset, offset + seg_bytes))
                            if mop == 1:
                                assert written.isdisjoint(elem_range), (
                                    f"{trace.name}: unordered indexed store at index "
                                    f"{index} has overlapping active elements"
                                )
                            written.update(elem_range)
                        per_vlen[v] = written
            required = set().union(*per_vlen.values())
            always_active = set.intersection(*per_vlen.values())
            covered: set[int] = set()
            asserted_offsets: set[int] = set()
            scan = index + 1
            while scan < len(words):
                next_word = words[scan]
                next_op = next_word & 0x7F
                next_f3 = (next_word >> 12) & 7
                next_rd = (next_word >> 7) & 0x1F
                if (
                    next_op == 0x03
                    and next_f3 in _SCALAR_LOAD_WIDTH_BYTES
                    and ((next_word >> 15) & 0x1F) == rs1
                    and next_rd not in (0, rs1)
                ):
                    offset = _signed12(next_word)
                    load_bytes = _SCALAR_LOAD_WIDTH_BYTES[next_f3]
                    byte_range = set(range(offset, offset + load_bytes))
                    covered.update(byte_range)
                    if re.search(r"(?m)^\.assert rd_wdata == ", blocks[scan]):
                        asserted_offsets.update(byte_range)
                    scan += 1
                    continue
                break
            assert required <= covered, (
                f"{trace.name}: vector store at index {index} missing immediate "
                f"scalar readback for bytes {sorted(required - covered)}"
            )
            if not required:
                assert 0 in asserted_offsets, (
                    f"{trace.name}: zero-length vector store at index {index} "
                    "needs a sentinel readback assertion"
                )
            else:
                assert always_active <= asserted_offsets or (
                    is_vsm and len(always_active) != len(required)
                ), (
                    f"{trace.name}: vector store at index {index} missing rd_wdata "
                    "assertion on always-active bytes"
                )
        _update_vec_reg_tracking(vrf, reg_val, sew, lmul, vl_by_vlen, word)
        _update_int_reg_tracking(reg_val, word)


def _check_nc_io_order_readbacks(
    trace: Path, blocks: list[str], words: list[int]
) -> None:
    """Allow only the tested scalar operation before complete vector readback."""
    stores = [
        i
        for i, word in enumerate(words)
        if test_testrig.run_stats.is_vector_store(word)
    ]
    windows = (
        ((0x0004B503,), 0x123),
        ((0x00B4B023, 0x0004B503), 0x345),
        ((0x00093503,), 0x234),
        ((0x00C93023, 0x00093503), 0x456),
    )
    assert len(stores) == len(windows), "Expected NC/IO load and store cases"
    omit: set[int] = set()
    for index, (window, value) in zip(stores, windows, strict=True):
        assert tuple(words[index + 1 : index + 1 + len(window)]) == window, (
            "NC/IO operation must immediately follow its vector store, without a fence or CSR"
        )
        for offset in range(1, len(window) + 1):
            assert re.search(r"(?m)^\.assert trap == 0\b", blocks[index + offset])
            omit.add(index + offset)
        readback = blocks[index + len(window)]
        assert re.search(r"(?m)^\.assert rd_addr == 10\b", readback)
        assert re.search(rf"(?m)^\.assert rd_wdata == {value:#x}\b", readback)
    # The generic checker still requires every vector byte and value assertion.
    # Only the explicitly checked scalar ordering windows are elided.
    _check_vector_mem_store_readbacks(
        trace,
        [b for i, b in enumerate(blocks) if i not in omit],
        [w for i, w in enumerate(words) if i not in omit],
    )


def _check_prepare_pte_order_readbacks(
    trace: Path, blocks: list[str], words: list[int]
) -> None:
    """Require the translated load immediately after the invalid-to-valid store."""
    stores = [
        i
        for i, word in enumerate(words)
        if test_testrig.run_stats.is_vector_store(word)
    ]
    assert len(stores) == 1, "Expected one vector PTE store"
    index = stores[0]
    assert tuple(words[index : index + 3]) == (0x02047427, 0x0204F487, 0x00043503), (
        "Translated load must immediately follow the PTE store without a fence or CSR"
    )
    for offset in (0, 1):
        assert re.search(r"(?m)^\.assert trap == 0\b", blocks[index + offset])
    assert re.search(r"(?m)^\.assert rd_wdata == 0x200040c7\b", blocks[index + 2])
    # The checked translated load is the only allowed intervening operation.
    # Preserve the general all-byte scalar readback requirement for the PTE.
    _check_vector_mem_store_readbacks(
        trace,
        blocks[: index + 1] + blocks[index + 2 :],
        words[: index + 1] + words[index + 2 :],
    )


def _check_posted_order_readbacks(
    trace: Path, blocks: list[str], words: list[int]
) -> None:
    """Require each overlapping operation immediately after its vector store."""
    stores = [
        i
        for i, word in enumerate(words)
        if test_testrig.run_stats.is_vector_store(word)
    ]
    # The cached store and what follows it at once, without a fence or CSR:
    # a load of its bytes, a store into its sector, an uncached load and
    # store, a fence, and an AMO with an LR/SC pair.
    windows = {
        0x02046427: (0x02046487,),  # vse32.v v8, (s0): vle32.v v9, (s0)
        0x020F65A7: (0x020FE627,),  # vse32.v v11, (t5): vse32.v v12, (t6)
        0x0206E727: (0x0204E787, 0x0204E727),  # vse32.v v14, (a3): uncached load, store
        0x0207E627: (0x0FF0000F,),  # vse32.v v12, (a5): fence
        0x020E6727: (
            0x006E252F,
            0x100EA52F,
            0x186EA5AF,
        ),  # vse32.v v14, (t3): AMO, LR, SC
    }
    seen = []
    omit: set[int] = set()
    for index in stores:
        window = windows.get(words[index])
        if window is None or index in omit:
            continue
        assert tuple(words[index + 1 : index + 1 + len(window)]) == window, (
            f"{trace.name}: the overlapping operation must follow its store at once"
        )
        for offset in range(1, len(window) + 1):
            if window[offset - 1] != 0x0FF0000F:
                assert re.search(r"(?m)^\.assert trap == 0\b", blocks[index + offset])
            omit.add(index + offset)
        seen.append(words[index])
    assert sorted(seen) == sorted(windows), f"{trace.name}: missing an overlap case"
    # A trace-wide occurrence cannot establish that an observation was
    # made after its store. Bind these fixture windows to adjacent reads,
    # including the base's effective value before each instruction.
    regs: dict[int, int | None] = {0: 0}
    bases = []
    for word in words:
        bases.append(regs.get(word >> 15 & 31))
        _update_int_reg_tracking(regs, word)

    def result(pos: int, rd: int, value: int) -> None:
        assert (words[pos] >> 7) & 31 == rd
        assert re.search(rf"(?m)^\.assert rd_addr == {rd}\b", blocks[pos])
        assert re.search(rf"(?m)^\.assert rd_wdata == {value:#x}\b", blocks[pos])

    def readback(pos: int, base: int, address: int, values: tuple[int, ...]) -> int:
        for n, value in enumerate(values):
            word = words[pos]
            assert word & 0x707F == 0x6003 and (word >> 15) & 31 == base
            assert bases[pos] == address and _signed12(word) == 4 * n
            result(pos, 10, value)
            pos += 1
        return pos

    cached = 0x80010000
    # The other overlap starts with a load. Check the overwrite and the
    # copy of the original bytes independently, in their own intervals.
    assert words.count(0x0203E687) == 1
    load = words.index(0x0203E687)
    assert words[load + 1] == 0x0203E5A7
    assert bases[load] == bases[load + 1] == cached + 128
    for pos in (load, load + 1):
        assert re.search(r"(?m)^\.assert trap == 0\b", blocks[pos])
    copy = readback(load + 2, 7, cached + 128, (0x44,) * 4)
    assert words[copy] == 0x020EE6A7 and bases[copy] == cached + 192
    readback(copy + 1, 29, cached + 192, (0x31, 0x32, 0x33, 0x34))
    for store_word, base, offset, expected in (
        (0x02046427, 8, 0, (0x99, 0x11, 0x11, 0x11)),
        (0x020F65A7, 30, 256, (0x44, 0x44, 0x55, 0x55, 0x55, 0x55)),
        (0x0206E727, 13, 320, (0x77,) * 4),
        (0x0207E627, 15, 448, (0x55,) * 4),
        (0x020E6727, 28, 512, (0x87, 0x10, 0x77, 0x77)),
    ):
        index = words.index(store_word)
        assert bases[index] == cached + offset
        assert re.search(r"(?m)^\.assert trap == 0\b", blocks[index])
        if base == 30:
            assert bases[index + 1] == cached + 264
        if base == 13:
            assert bases[index + 1] == bases[index + 2] == 0x20000
        if base == 28:
            assert bases[index + 1 : index + 4] == [
                cached + 512,
                cached + 516,
                cached + 516,
            ]
            # One-shot SC success is a FROST expectation in this fixture.
            for k, (rd, value) in enumerate(((10, 0x77), (10, 0x77), (11, 0)), 1):
                result(index + k, rd, value)
        after = readback(
            index + 1 + len(windows[store_word]), base, cached + offset, expected
        )
        if base == 8:
            assert words[after] == 0x020E64A7 and bases[after] == cached + 64
            readback(after + 1, 28, cached + 64, expected)
        if base == 13:
            assert words[after] == 0x020767A7 and bases[after] == cached + 384
            after = readback(after + 1, 14, cached + 384, (0x61, 0x62, 0x63, 0x64))
            readback(after, 9, 0x20000, (0x77,) * 4)
    _check_vector_mem_store_readbacks(
        trace,
        [b for i, b in enumerate(blocks) if i not in omit],
        [w for i, w in enumerate(words) if i not in omit],
    )


@pytest.mark.parametrize(
    "mutation", ("early", "base", "clobber", "value", "rd", "old", "amo", "lr", "sc")
)
def test_posted_order_rejects_missing_evidence(mutation: str) -> None:
    """Keep the same trace-wide instructions or remove only an assertion."""
    trace = VERIF_DIR / "testrig" / "vector_posted_order.S"
    blocks = TRACE_WORD.split(trace.read_text())[1:]
    words = [int(b.split()[1], 0) for b in blocks]
    _check_posted_order_readbacks(trace, blocks, words)
    i = words.index(0x014F6503)
    if mutation == "early":
        blocks.insert(words.index(0x020F65A7), blocks.pop(i))
    elif mutation == "base":
        blocks[i] = blocks[i].replace("0x014f6503", "0x014fe503")
    elif mutation == "clobber":
        blocks.insert(i, ".4byte 0x004f0f13  # addi t5, t5, 4\n")
    elif mutation == "value":
        blocks[i] = blocks[i].replace("== 0x55", "== 0x44")
    elif mutation == "rd":
        blocks[i] = blocks[i].replace("rd_addr == 10", "rd_addr == 11")
    elif mutation == "old":
        pos = words.index(0x00CEE503)
        blocks[pos] = blocks[pos].replace("== 0x34", "== 0x44")
    else:
        pos = words.index(
            {"amo": 0x006E252F, "lr": 0x100EA52F, "sc": 0x186EA5AF}[mutation]
        )
        blocks[pos] = re.sub(r"(?m)^\.assert rd_wdata .*", "", blocks[pos])
    with pytest.raises(AssertionError):
        _check_posted_order_readbacks(
            trace, blocks, [int(b.split()[1], 0) for b in blocks]
        )


def _check_vector_store_readbacks(traces: Iterable[Path]) -> None:
    """Each vector store must assert a trap or read back all written elements."""
    for trace in traces:
        blocks = TRACE_WORD.split(trace.read_text())[1:]
        words = [int(block.split()[1], 0) for block in blocks]
        stores = [
            index
            for index, word in enumerate(words)
            if test_testrig.run_stats.is_vector_store(word)
        ]
        if trace.name == "vector_prepare_pte_order.S":
            _check_prepare_pte_order_readbacks(trace, blocks, words)
            continue
        if trace.name == "vector_scalar_nc_io_order.S":
            _check_nc_io_order_readbacks(trace, blocks, words)
            continue
        if trace.name == "vector_posted_order.S":
            _check_posted_order_readbacks(trace, blocks, words)
            continue
        if trace.name in (
            "vector_unit_stride.S",
            "vector_misaligned_ddr.S",
            "vector_strided.S",
            "vector_indexed.S",
            "vector_segment.S",
            "vector_whole_reg.S",
            "vector_vstart_resume.S",
            "vector_uncached.S",
        ):
            assert stores, f"{trace.name}: expected vector stores"
            _check_vector_mem_store_readbacks(
                trace,
                blocks,
                words,
                allow_vstart_write=(
                    trace.name in ("vector_vstart_resume.S", "vector_uncached.S")
                ),
            )
            continue
        if trace.name != "vector_cached_store.S":
            for store in stores:
                assert re.search(
                    r'(?m)^\.assert trap == 1(?:[ \t]+"|[ \t]*$)', blocks[store]
                ), f"{trace.name}: vector store needs a trap or scalar readback check"
            continue  # The replay enforces the trap assertion on each such store.

        (store,) = stores
        assert words[store] == 0x0204_6427  # vse32.v v8, (s0), unmasked
        assert re.search(r"(?m)^\.assert trap == 0\b", blocks[store])

        # Fix the setup so the store starts at lane zero with two active
        # lanes at a fresh base, and nothing else can initialize that memory.
        assert words[:store] == [
            0x6000_0293,  # addi t0, zero, 0x600
            0x3002_A073,  # csrs mstatus, t0
            0x4000_8437,  # lui s0, 0x40008
            0x0014_1413,  # slli s0, s0, 1
            0xC101_7657,  # vsetivli a2, 2, e32, m1, tu, mu
            0x0070_0313,  # addi t1, zero, 7
            0x0050_0393,  # addi t2, zero, 5
            0x5E03_C457,  # vmv.v.x v8, t2
            0x4203_6457,  # vmv.s.x v8, t1
        ], f"{trace.name}: unexpected vector store setup"
        assert re.search(r"(?m)^\.assert rd_wdata == 0x2\b", blocks[4])

        # Read consecutive stored addresses immediately, with both values
        # asserted in the replay.
        assert words[store + 1 :] == [
            0x0004_6503,  # lwu a0, 0(s0)
            0x0044_6503,  # lwu a0, 4(s0)
        ], f"{trace.name}: expected two immediate scalar reads"
        for block, value in zip(blocks[store + 1 :], (7, 5), strict=True):
            assert re.search(rf"(?m)^\.assert rd_wdata == {value:#x}\b", block)


@pytest.mark.parametrize(
    ("position", "encoding", "error"),
    [
        pytest.param("before", "0x80037057", "unexpected.*setup", id="vsetvl-before"),
        pytest.param(
            "after", "0x01037057", "immediate scalar reads", id="vsetvli-after"
        ),
        pytest.param(
            "after", "0x80037057", "immediate scalar reads", id="vsetvl-after"
        ),
        pytest.param("before", "0x0080d073", "unexpected.*setup", id="write-vstart"),
        pytest.param("before", "0x00642023", "unexpected.*setup", id="prestore"),
        pytest.param("before", "0xc018", "unexpected.*setup", id="compressed-prestore"),
    ],
)
def test_vector_store_readback_rejects_extra_instruction(
    tmp_path: Path, position: str, encoding: str, error: str
) -> None:
    """Setup and readback cannot change VL, vstart or prior memory contents."""
    trace = tmp_path / "vector_cached_store.S"
    lines = (VERIF_DIR / "testrig" / trace.name).read_text().splitlines()
    anchor = "0x02046427" if position == "before" else "0x00046503"
    index = next(
        i for i, line in enumerate(lines) if line.startswith(f".4byte {anchor} ")
    )
    size = 2 if len(encoding) == 6 else 4
    lines.insert(index, f".{size}byte {encoding}")
    trace.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([trace])


def test_vector_store_readback_rejects_vsetvli_before_store(tmp_path: Path) -> None:
    """The extra configuration can raise VL without changing the word count."""
    trace = tmp_path / "vector_cached_store.S"
    source = (VERIF_DIR / "testrig" / trace.name).read_text()
    trace.write_text(
        source.replace("0x00500393", "0x01037057").replace("0x5e03c457", "0x5e02b457")
    )
    with pytest.raises(AssertionError, match="unexpected.*setup"):
        _check_vector_store_readbacks([trace])


def test_vector_source_width_store_needs_trap_or_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source-width entry needs the same check as a directed store."""
    trace = tmp_path / "unobserved_vector_store.S"
    source = (VERIF_DIR / "testrig" / "vector_cached_store.S").read_text()
    trace.write_text(source.split(".4byte 0x00046503", 1)[0])
    monkeypatch.setattr(test_testrig, "VECTOR_SOURCE_WIDTH_TRACES", (trace,))
    arguments = test_testrig.parse_arguments(
        ["--vector", "1", "--vector-source-widths", "--seed", "42"]
    )
    config = test_testrig.write_sail_config(30, tmp_path, vlen=128)
    test_testrig.prepare_inputs(arguments, tmp_path, config)
    with pytest.raises(AssertionError, match="unobserved_vector_store.S: vector store"):
        _check_vector_store_readbacks((tmp_path / "vector").glob("*.S"))


def test_vector_fp_compare_trace_covers_predicates() -> None:
    """Check encoded predicate, operand form, SEW and mask coverage."""
    trace = VERIF_DIR / "testrig" / "vector_fp_compare.S"
    vv, vf = 0b001, 0b101
    compare_forms = {
        0x18: (vv, vf),  # vmfeq
        0x19: (vv, vf),  # vmfle
        0x1B: (vv, vf),  # vmflt
        0x1C: (vv, vf),  # vmfne
        0x1D: (vf,),  # vmfgt
        0x1F: (vf,),  # vmfge
    }
    vtype = 0
    observed = set()
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            assert vtype & 7 == 0  # LMUL 1
            assert (word >> 15) & 31 == 2  # Immediate AVL
        elif word & 0x7F == 0x57:  # OP-V
            funct6, form = word >> 26, (word >> 12) & 7
            if funct6 in compare_forms and form in (vv, vf):
                unmasked = bool(word & (1 << 25))
                if not unmasked:
                    assert vtype & 0xC0 == 0xC0  # ta, ma
                sew = 8 << ((vtype >> 3) & 7)
                observed.add((sew, funct6, form, unmasked))

    expected = {
        (sew, funct6, form, True)
        for sew in (32, 64)
        for funct6, forms in compare_forms.items()
        for form in forms
    }
    expected.add((64, 0x1B, vv, False))
    assert observed == expected


def test_vector_fp_convert_trace_covers_forms() -> None:
    """Check the encoded conversion forms, widths and guard."""
    trace = VERIF_DIR / "testrig" / "vector_fp_convert.S"
    single = {0, 1, 2, 3, 6, 7}
    widening = {8, 9, 10, 11, 12, 14, 15}
    narrowing = set(range(16, 24))
    vtype = 0
    observed = set()
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            assert vtype & 7 == 0  # LMUL 1
            assert (word >> 15) & 31 == 2  # Immediate AVL
        elif word & 0xFC00_707F == 0x4800_1057:  # FP conversion
            sew = 8 << ((vtype >> 3) & 7)
            selector = (word >> 15) & 31
            unmasked = bool(word & (1 << 25))
            if not unmasked:
                assert vtype & 0xC0 == 0x40  # ta, mu
            observed.add((sew, selector, unmasked))

    expected = {(32, selector, True) for selector in single | widening | narrowing}
    expected.update((64, selector, True) for selector in single)
    expected.add((32, 1, False))  # Masked signed conversion from float
    assert observed == expected


def test_vector_unit_stride_trace_covers_forms() -> None:
    """Check unit-stride load/store widths, masking, vlm/vsm, VL regimes and no misa."""
    trace = VERIF_DIR / "testrig" / "vector_unit_stride.S"
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    forms_seen: set[tuple[str, int, bool]] = set()
    regimes_seen: set[tuple[str, str]] = set()
    policies_seen: set[tuple[str, int]] = set()
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
        elif opcode in (0x07, 0x27) and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            umop = (word >> 20) & 0x1F
            assert mop == 0 and nf == 0 and umop in (0, 0x0B)
            unmasked = bool((word >> 25) & 1)
            eew = _VMEM_WIDTH_BYTES[(word >> 12) & 7] * 8
            if umop == 0x0B:
                kind = "vlm" if opcode == 0x07 else "vsm"
            else:
                kind = "vle" if opcode == 0x07 else "vse"
            forms_seen.add((kind, eew, unmasked))
            sew = 8 << ((vtype >> 3) & 7)
            lmul = vtype & 7
            if avl_mode == "vlmax":
                regimes_seen.add((kind, "vlmax"))
            elif vl_imm == 0:
                regimes_seen.add((kind, "zero"))
            elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
                regimes_seen.add((kind, "below_vlmax"))
            policies_seen.add((kind, vtype & 0xC0))

    expected_forms = {
        (kind, eew, unmasked)
        for kind in ("vle", "vse")
        for eew in (8, 16, 32, 64)
        for unmasked in (True, False)
    }
    expected_forms.update({("vlm", 8, True), ("vsm", 8, True)})
    assert forms_seen == expected_forms
    for kind in ("vle", "vse", "vlm", "vsm"):
        assert (kind, "below_vlmax") in regimes_seen
        assert (kind, "vlmax") in regimes_seen
    assert ("vle", 0x00) in policies_seen  # tu, mu


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        pytest.param(
            "vsetvli-after", "missing immediate scalar readback", id="vsetvli"
        ),
        pytest.param(
            "vsetvl-after", "missing immediate scalar readback", id="vsetvl-after"
        ),
        pytest.param("vsetvl-before", "vsetvl", id="vsetvl-before"),
        pytest.param(
            "vstart-after", "missing immediate scalar readback", id="vstart-after"
        ),
        pytest.param("vstart-before", "vstart write", id="vstart-before"),
        pytest.param(
            "drop-readback", "missing immediate scalar readback", id="drop-load"
        ),
        pytest.param(
            "overwrite-before-readback",
            "missing immediate scalar readback",
            id="overwrite",
        ),
        pytest.param(
            "drop-vsm-readback", "missing immediate scalar readback", id="drop-vsm"
        ),
    ],
)
def test_vector_store_readback_covers_each_element(
    tmp_path: Path, mutation: str, error: str
) -> None:
    """Every unit-stride and mask store must read back all bytes immediately."""
    source_trace = VERIF_DIR / "testrig" / "vector_unit_stride.S"
    _check_vector_store_readbacks([source_trace])

    mutated = tmp_path / "vector_unit_stride.S"
    lines = source_trace.read_text().splitlines()
    if mutation == "drop-vsm-readback":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x02b480a7 ")
        )
        # Remove the lbu reading byte 0 after vsm.v.
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0004c503 ")
        )
        del lines[drop_idx]
    else:
        # Target the first vse8.v v8, (s1) (0x02048427).
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x02048427 ")
        )
        first_load = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0004c503 ")
        )
        if mutation == "vsetvli-after":
            lines.insert(
                first_load, ".4byte 0x00007657  # vsetvli a2, zero, e8, m1, tu, mu"
            )
        elif mutation == "vsetvl-after":
            lines.insert(first_load, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vsetvl-before":
            lines.insert(anchor, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vstart-after":
            lines.insert(first_load, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "vstart-before":
            lines.insert(anchor, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "drop-readback":
            del lines[first_load]
        elif mutation == "overwrite-before-readback":
            lines.insert(first_load, ".4byte 0x00648023  # sb t1, 0(s1)")
    mutated.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([mutated])


def test_vector_integer_compare_trace_covers_predicates() -> None:
    """Check the e32 predicate forms and e64 equality and ordering."""
    trace = VERIF_DIR / "testrig" / "vector_int_compare.S"
    words = [
        int(line.split()[1], 16)
        for line in trace.read_text().splitlines()
        if line.startswith(".4byte ")
    ]
    configurations = [
        index for index, word in enumerate(words) if word & 0x707F == 0x7057
    ]
    assert [words[index] for index in configurations] == [0xC102_7657, 0xC181_7657]
    _, e64 = configurations
    assert words[e64 + 1] == 0xC210_25F3  # csrr a1, vtype
    vv, vi, vx = 0, 3, 4
    forms = {
        0x18: (vv, vi, vx),  # vmseq
        0x19: (vv, vi, vx),  # vmsne
        0x1A: (vv, vx),  # vmsltu
        0x1B: (vv, vx),  # vmslt
        0x1C: (vv, vi, vx),  # vmsleu
        0x1D: (vv, vi, vx),  # vmsle
        0x1E: (vi, vx),  # vmsgtu
        0x1F: (vi, vx),  # vmsgt
    }
    observed = [
        (
            32 if index < e64 else 64,
            word >> 26,
            (word >> 12) & 7,
            bool(word & (1 << 25)),
        )
        for index, word in enumerate(words)
        if word & 0x7F == 0x57
        and word >> 26 in forms
        and (word >> 12) & 7 in (vv, vi, vx)
    ]
    expected = {
        (32, predicate, form, True)
        for predicate, variants in forms.items()
        for form in variants
    }
    expected.add((32, 0x1B, vx, False))
    expected.update((64, predicate, vv, True) for predicate in (0x18, 0x1A, 0x1B))
    assert len(observed) == len(expected)
    assert set(observed) == expected


def test_vector_strided_trace_covers_forms() -> None:
    """Check strided load/store widths, masking, strides, VL regimes and no misa."""
    trace = VERIF_DIR / "testrig" / "vector_strided.S"
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    reg_val: dict[int, int | None] = {0: 0}
    forms_seen: set[tuple[str, int, bool]] = set()
    regimes_seen: set[tuple[str, str]] = set()
    stride_kinds_seen: set[tuple[str, str]] = set()
    eq_stride_widths: set[tuple[str, int]] = set()
    policies_seen: set[tuple[str, int]] = set()
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
        elif opcode in (0x07, 0x27) and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            rs2 = (word >> 20) & 0x1F
            assert mop == 2 and nf == 0
            unmasked = bool((word >> 25) & 1)
            elem_bytes = _VMEM_WIDTH_BYTES[(word >> 12) & 7]
            eew = elem_bytes * 8
            kind = "vlse" if opcode == 0x07 else "vsse"
            forms_seen.add((kind, eew, unmasked))
            stride = 0 if rs2 == 0 else reg_val.get(rs2)
            assert stride is not None
            if rs2 == 0:
                stride_kinds_seen.add((kind, "zero_x0"))
            elif stride == 0:
                stride_kinds_seen.add((kind, "zero_reg"))
            elif stride < 0:
                stride_kinds_seen.add((kind, "negative"))
            elif stride == elem_bytes:
                stride_kinds_seen.add((kind, "equal_eew"))
                eq_stride_widths.add((kind, eew))
            else:
                stride_kinds_seen.add((kind, "positive"))
            sew = 8 << ((vtype >> 3) & 7)
            lmul = vtype & 7
            if avl_mode == "vlmax":
                regimes_seen.add((kind, "vlmax"))
            elif vl_imm == 0:
                regimes_seen.add((kind, "zero"))
            elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
                regimes_seen.add((kind, "below_vlmax"))
            policies_seen.add((kind, vtype & 0xC0))
        _update_int_reg_tracking(reg_val, word)

    expected_forms = {
        (kind, eew, unmasked)
        for kind in ("vlse", "vsse")
        for eew in (8, 16, 32, 64)
        for unmasked in (True, False)
    }
    assert forms_seen == expected_forms
    for kind in ("vlse", "vsse"):
        assert (kind, "below_vlmax") in regimes_seen
        assert (kind, "vlmax") in regimes_seen
        for stride_kind in ("positive", "negative", "zero_x0", "zero_reg", "equal_eew"):
            assert (kind, stride_kind) in stride_kinds_seen
        for eew in (8, 16, 32, 64):
            assert (kind, eew) in eq_stride_widths
    assert ("vlse", 0x00) in policies_seen  # tu, mu


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        pytest.param(
            "vsetvli-after", "missing immediate scalar readback", id="vsetvli"
        ),
        pytest.param(
            "vsetvl-after", "missing immediate scalar readback", id="vsetvl-after"
        ),
        pytest.param("vsetvl-before", "vsetvl", id="vsetvl-before"),
        pytest.param(
            "vstart-after", "missing immediate scalar readback", id="vstart-after"
        ),
        pytest.param("vstart-before", "vstart write", id="vstart-before"),
        pytest.param(
            "drop-pos-readback", "missing immediate scalar readback", id="drop-pos"
        ),
        pytest.param(
            "drop-neg-readback", "missing immediate scalar readback", id="drop-neg"
        ),
        pytest.param(
            "drop-zero-readback", "missing immediate scalar readback", id="drop-zero"
        ),
        pytest.param(
            "overwrite-before-readback",
            "missing immediate scalar readback",
            id="overwrite",
        ),
    ],
)
def test_strided_store_readback_covers_each_element(
    tmp_path: Path, mutation: str, error: str
) -> None:
    """Every strided store must read back all written bytes immediately."""
    source_trace = VERIF_DIR / "testrig" / "vector_strided.S"
    _check_vector_store_readbacks([source_trace])

    mutated = tmp_path / "vector_strided.S"
    lines = source_trace.read_text().splitlines()
    if mutation == "drop-neg-readback":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x0bd98427 ")
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0xffd9c503 ")  # lbu a0, -3(s3)
        )
        del lines[drop_idx]
    elif mutation == "drop-zero-readback":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x0a048427 ")
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0004c503 ")  # lbu a0, 0(s1)
        )
        del lines[drop_idx]
    else:
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x0bd48427 ")
        )
        first_load = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0004c503 ")
        )
        if mutation == "vsetvli-after":
            lines.insert(
                first_load, ".4byte 0x00007657  # vsetvli a2, zero, e8, m1, tu, mu"
            )
        elif mutation == "vsetvl-after":
            lines.insert(first_load, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vsetvl-before":
            lines.insert(anchor, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vstart-after":
            lines.insert(first_load, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "vstart-before":
            lines.insert(anchor, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "drop-pos-readback":
            del lines[first_load]
        elif mutation == "overwrite-before-readback":
            lines.insert(first_load, ".4byte 0x00648023  # sb t1, 0(s1)")
    mutated.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([mutated])


def test_vector_indexed_trace_covers_forms() -> None:
    """Check indexed load/store widths, ordering, masking, cross-width, VL and no misa."""
    trace = VERIF_DIR / "testrig" / "vector_indexed.S"
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    forms_seen: set[tuple[str, int, bool]] = set()
    regimes_seen: set[tuple[str, str]] = set()
    cross_width_seen: set[tuple[str, str]] = set()
    policies_seen: set[tuple[str, int]] = set()
    in_place_gather = False
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
        elif opcode in (0x07, 0x27) and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            vs2 = (word >> 20) & 0x1F
            vd = (word >> 7) & 0x1F
            assert mop in (1, 3) and nf == 0
            unmasked = bool((word >> 25) & 1)
            idx_eew = _VMEM_WIDTH_BYTES[(word >> 12) & 7] * 8
            if opcode == 0x07:
                kind = "vluxei" if mop == 1 else "vloxei"
                if vd == vs2:
                    in_place_gather = True
            else:
                kind = "vsuxei" if mop == 1 else "vsoxei"
            forms_seen.add((kind, idx_eew, unmasked))
            sew = 8 << ((vtype >> 3) & 7)
            lmul = vtype & 7
            direction = "load" if opcode == 0x07 else "store"
            if idx_eew < sew:
                cross_width_seen.add((direction, "narrow_idx"))
            elif idx_eew > sew:
                cross_width_seen.add((direction, "wide_idx"))
            if avl_mode == "vlmax":
                regimes_seen.add((kind, "vlmax"))
            elif vl_imm == 0:
                regimes_seen.add((kind, "zero"))
            elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
                regimes_seen.add((kind, "below_vlmax"))
            policies_seen.add((direction, vtype & 0xC0))

    expected_forms = {
        (kind, idx_eew, unmasked)
        for kind in ("vluxei", "vloxei", "vsuxei", "vsoxei")
        for idx_eew in (8, 16, 32, 64)
        for unmasked in (True, False)
    }
    assert forms_seen == expected_forms
    for kind in ("vluxei", "vloxei", "vsuxei", "vsoxei"):
        assert (kind, "below_vlmax") in regimes_seen
        assert (kind, "vlmax") in regimes_seen
    for direction in ("load", "store"):
        assert (direction, "narrow_idx") in cross_width_seen
        assert (direction, "wide_idx") in cross_width_seen
    assert ("load", 0x00) in policies_seen  # tu, mu
    assert ("load", 0xC0) in policies_seen  # ta, ma
    assert in_place_gather


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        pytest.param(
            "vsetvli-after", "missing immediate scalar readback", id="vsetvli"
        ),
        pytest.param(
            "vsetvl-after", "missing immediate scalar readback", id="vsetvl-after"
        ),
        pytest.param("vsetvl-before", "vsetvl", id="vsetvl-before"),
        pytest.param(
            "vstart-after", "missing immediate scalar readback", id="vstart-after"
        ),
        pytest.param("vstart-before", "vstart write", id="vstart-before"),
        pytest.param(
            "drop-ux-readback", "missing immediate scalar readback", id="drop-ux"
        ),
        pytest.param(
            "drop-ox-readback", "missing immediate scalar readback", id="drop-ox"
        ),
        pytest.param(
            "drop-vlmax-high-readback",
            "missing immediate scalar readback",
            id="drop-vlmax-high",
        ),
        pytest.param(
            "overwrite-before-readback",
            "missing immediate scalar readback",
            id="overwrite",
        ),
    ],
)
def test_indexed_store_readback_covers_each_element(
    tmp_path: Path, mutation: str, error: str
) -> None:
    """Every indexed store must read back all written bytes immediately."""
    source_trace = VERIF_DIR / "testrig" / "vector_indexed.S"
    _check_vector_store_readbacks([source_trace])

    mutated = tmp_path / "vector_indexed.S"
    lines = source_trace.read_text().splitlines()
    if mutation == "drop-ox-readback":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x0f048427 ")
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0844c503 ")  # lbu a0, 132(s1)
        )
        del lines[drop_idx]
    elif mutation == "drop-vlmax-high-readback":
        # Last masked VLMAX vsuxei32.v v8, (s1), v16, v0.t (0x0504e427).
        anchor = [
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x0504e427 ")
        ][-1]
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0784b503 ")  # ld a0, 120(s1)
        )
        del lines[drop_idx]
    else:
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x07048427 ")
        )
        first_load = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0844c503 ")  # lbu a0, 132(s1)
        )
        if mutation == "vsetvli-after":
            lines.insert(
                first_load, ".4byte 0x00007657  # vsetvli a2, zero, e8, m1, tu, mu"
            )
        elif mutation == "vsetvl-after":
            lines.insert(first_load, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vsetvl-before":
            lines.insert(anchor, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vstart-after":
            lines.insert(first_load, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "vstart-before":
            lines.insert(anchor, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "drop-ux-readback":
            del lines[first_load]
        elif mutation == "overwrite-before-readback":
            lines.insert(first_load, ".4byte 0x08648223  # sb t1, 132(s1)")
    mutated.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([mutated])


def test_vector_segment_trace_covers_forms() -> None:
    """Check unit-stride and strided segment field counts, widths, masking and no misa."""
    trace = VERIF_DIR / "testrig" / "vector_segment.S"
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    reg_val: dict[int, int | None] = {0: 0}
    nfields_seen: set[tuple[str, int]] = set()
    width_mask_seen: set[tuple[str, int, bool]] = set()
    regimes_seen: set[tuple[str, str]] = set()
    stride_kinds_seen: set[tuple[str, str]] = set()
    emuls_seen: set[tuple[str, tuple[int, int]]] = set()
    policies_seen: set[tuple[str, int]] = set()
    for line in trace.read_text().splitlines():
        if not line.startswith(".4byte "):
            continue
        word = int(line.split()[1], 16)
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
        elif opcode in (0x07, 0x27) and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            rs2_or_umop = (word >> 20) & 0x1F
            assert mop in (0, 2) and 1 <= nf <= 7
            if mop == 0:
                assert rs2_or_umop == 0
            nfields = nf + 1
            unmasked = bool((word >> 25) & 1)
            elem_bytes = _VMEM_WIDTH_BYTES[(word >> 12) & 7]
            eew = elem_bytes * 8
            if mop == 0:
                kind = "vlseg" if opcode == 0x07 else "vsseg"
            else:
                kind = "vlsseg" if opcode == 0x07 else "vssseg"
                stride = 0 if rs2_or_umop == 0 else reg_val.get(rs2_or_umop)
                assert stride is not None
                if rs2_or_umop == 0:
                    stride_kinds_seen.add((kind, "zero_x0"))
                elif stride == 0:
                    stride_kinds_seen.add((kind, "zero_reg"))
                elif stride < 0:
                    stride_kinds_seen.add((kind, "negative"))
                else:
                    stride_kinds_seen.add((kind, "positive"))
            nfields_seen.add((kind, nfields))
            width_mask_seen.add((kind, eew, unmasked))
            sew = 8 << ((vtype >> 3) & 7)
            lmul = vtype & 7
            num, den = _LMUL_NUM_DEN[lmul]
            emul_num = num * eew
            emul_den = den * sew
            if emul_num % emul_den == 0:
                emul_ratio = (emul_num // emul_den, 1)
            else:
                emul_ratio = (1, emul_den // emul_num)
            emuls_seen.add((kind, emul_ratio))
            if avl_mode == "vlmax":
                regimes_seen.add((kind, "vlmax"))
            elif vl_imm == 0:
                regimes_seen.add((kind, "zero"))
            elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
                regimes_seen.add((kind, "below_vlmax"))
            policies_seen.add((kind, vtype & 0xC0))
        _update_int_reg_tracking(reg_val, word)

    for kind in ("vlseg", "vsseg"):
        for nfields in range(2, 9):
            assert (kind, nfields) in nfields_seen
        for regime in ("below_vlmax", "vlmax", "zero"):
            assert (kind, regime) in regimes_seen
    for kind in ("vlsseg", "vssseg"):
        for nfields in (2, 3, 4, 8):
            assert (kind, nfields) in nfields_seen
        for regime in ("below_vlmax", "zero"):
            assert (kind, regime) in regimes_seen
        for stride_kind in ("positive", "negative", "zero_x0", "zero_reg"):
            assert (kind, stride_kind) in stride_kinds_seen
    for kind in ("vlseg", "vsseg", "vlsseg", "vssseg"):
        for eew in (8, 16, 32, 64):
            assert (kind, eew, True) in width_mask_seen
        assert any(k == kind and not unmasked for k, _, unmasked in width_mask_seen)
        assert (kind, (2, 1)) in emuls_seen
    assert ("vlseg", (1, 2)) in emuls_seen and ("vsseg", (1, 2)) in emuls_seen
    assert ("vlseg", 0x00) in policies_seen and ("vlsseg", 0x00) in policies_seen


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        pytest.param(
            "vsetvli-after", "missing immediate scalar readback", id="vsetvli"
        ),
        pytest.param(
            "vsetvl-after", "missing immediate scalar readback", id="vsetvl-after"
        ),
        pytest.param("vsetvl-before", "vsetvl", id="vsetvl-before"),
        pytest.param(
            "vstart-after", "missing immediate scalar readback", id="vstart-after"
        ),
        pytest.param("vstart-before", "vstart write", id="vstart-before"),
        pytest.param(
            "drop-unit-field",
            "missing immediate scalar readback",
            id="drop-unit-field",
        ),
        pytest.param(
            "drop-strided-field",
            "missing immediate scalar readback",
            id="drop-strided-field",
        ),
        pytest.param(
            "drop-neg-field",
            "missing immediate scalar readback",
            id="drop-neg-field",
        ),
        pytest.param(
            "overwrite-before-readback",
            "missing immediate scalar readback",
            id="overwrite",
        ),
    ],
)
def test_segment_store_readback_covers_each_element(
    tmp_path: Path, mutation: str, error: str
) -> None:
    """Every unit-stride and strided segment store must read back all bytes."""
    source_trace = VERIF_DIR / "testrig" / "vector_segment.S"
    _check_vector_store_readbacks([source_trace])

    mutated = tmp_path / "vector_segment.S"
    lines = source_trace.read_text().splitlines()
    if mutation == "drop-strided-field":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x2bd4e427 ")
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0044e503 ")  # lwu a0, 4(s1)
        )
        del lines[drop_idx]
    elif mutation == "drop-neg-field":
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x4bd9e427 ")
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0049e503 ")  # lwu a0, 4(s3)
        )
        del lines[drop_idx]
    else:
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0x2204ef27 ")
        )
        first_load = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".4byte 0x0044e503 ")  # lwu a0, 4(s1)
        )
        if mutation == "vsetvli-after":
            lines.insert(
                first_load, ".4byte 0x01007657  # vsetvli a2, zero, e32, m1, tu, mu"
            )
        elif mutation == "vsetvl-after":
            lines.insert(first_load, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vsetvl-before":
            lines.insert(anchor, ".4byte 0x80037057  # vsetvl zero, t1, t0")
        elif mutation == "vstart-after":
            lines.insert(first_load, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "vstart-before":
            lines.insert(anchor, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "drop-unit-field":
            del lines[first_load]
        elif mutation == "overwrite-before-readback":
            lines.insert(first_load, ".4byte 0x0064a223  # sw t1, 4(s1)")
    mutated.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([mutated])


def test_vector_fof_trace_covers_forms() -> None:
    """Check fault-only-first widths, masking, vl trimming, elem-0 traps and no misa."""
    trace = VERIF_DIR / "testrig" / "vector_fof.S"
    blocks = TRACE_WORD.split(trace.read_text())[1:]
    words = [int(block.split()[1], 0) for block in blocks]
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    scalar_fault_checked = False
    trim_widths: set[int] = set()
    trap_widths: set[int] = set()
    masked_trim_seen = False
    masked_trap_seen = False
    masked_no_trim_seen = False
    m2_trim_seen = False
    vlmax_trim_seen = False
    zero_vl_seen = False
    for index, (block, word) in enumerate(zip(blocks, words, strict=True)):
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
        elif opcode == 0x03 and re.search(r"(?m)^\.assert trap == 1\b", block):
            scalar_fault_checked = True
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
        elif opcode == 0x07 and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            nf = (word >> 29) & 7
            lumop = (word >> 20) & 0x1F
            assert mop == 0 and nf == 0 and lumop == 0x10
            unmasked = bool((word >> 25) & 1)
            eew = _VMEM_WIDTH_BYTES[(word >> 12) & 7] * 8
            lmul = vtype & 7
            assert not test_testrig.run_stats.is_vector_store(word)
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                if unmasked:
                    trap_widths.add(eew)
                else:
                    masked_trap_seen = True
            else:
                assert re.search(r"(?m)^\.assert trap == 0\b", block)
                if avl_mode == "imm" and vl_imm == 0:
                    zero_vl_seen = True
                    continue
                # Find the following csrr ..., vl assertion before the next vset*
                vl_read = None
                for scan in range(index + 1, len(words)):
                    next_w = words[scan]
                    if (next_w & 0x707F) == 0x7057:
                        break
                    if (next_w & 0xFFF0_707F) == 0xC200_2073:  # csrr rd, vl
                        m = re.search(
                            r"(?m)^\.assert rd_wdata == (0x[0-9a-f]+)\b", blocks[scan]
                        )
                        assert m is not None
                        vl_read = int(m.group(1), 16)
                        break
                assert vl_read is not None
                if avl_mode == "vlmax":
                    if vl_read < 4:
                        vlmax_trim_seen = True
                elif vl_read < vl_imm:
                    if unmasked:
                        trim_widths.add(eew)
                        if lmul == 1:
                            m2_trim_seen = True
                    else:
                        masked_trim_seen = True
                elif not unmasked and vl_read == vl_imm:
                    masked_no_trim_seen = True

    assert scalar_fault_checked
    assert trim_widths == {8, 16, 32, 64}
    assert trap_widths == {8, 16, 32, 64}
    assert masked_trim_seen and masked_trap_seen and masked_no_trim_seen
    assert m2_trim_seen and vlmax_trim_seen and zero_vl_seen


def test_vector_int_widen_narrow_trace_covers_forms() -> None:
    """Check all 41 widening, extending and narrowing integer encodings and corners."""
    trace = VERIF_DIR / "testrig" / "vector_int_widen_narrow.S"
    blocks = TRACE_WORD.split(trace.read_text())[1:]
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    retired_forms: set[tuple[str, int, int, int | None]] = set()
    sews_by_group: dict[str, set[int]] = {}
    ext_sews: dict[int, set[int]] = {}
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    overlaps_seen: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    ivv, mvv, ivi, ivx, mvx = 0, 2, 3, 4, 6
    wadd_f6 = {0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37}
    wmul_f6 = {0x38, 0x3A, 0x3B}
    wmacc_f6 = {0x3C, 0x3D, 0x3E, 0x3F}
    narrow_f6 = {0x2C, 0x2D}

    for block in blocks:
        assert block.lstrip().startswith(".4byte ")
        word = int(block.split()[1], 16)
        if word == 0x42E0_2557:
            ctrl_count += 1
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301  # No misa access
            continue
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
            continue
        if word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
            continue
        if opcode != 0x57:
            continue

        f6 = word >> 26
        f3 = (word >> 12) & 7
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        group = ""
        sub: int | None = None
        if f3 in (mvv, mvx) and f6 in wadd_f6:
            group = "wadd"
        elif f3 == mvv and f6 == 0x12 and 2 <= vs1 <= 7:
            group = "ext"
            sub = vs1
        elif f3 in (ivv, ivi, ivx) and f6 in narrow_f6:
            group = "narrow"
        elif f3 in (mvv, mvx) and f6 in wmul_f6:
            group = "wmul"
        elif f3 in (mvv, mvx) and f6 in wmacc_f6:
            group = "wmacc"
        else:
            continue

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            continue
        assert re.search(r"(?m)^\.assert trap == 0\b", block)

        retired_forms.add((group, f6, f3, sub))
        sews_by_group.setdefault(group, set()).add(sew)
        if group == "ext" and sub is not None:
            ext_sews.setdefault(sub, set()).add(sew)
        masking_by_group.setdefault(group, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")

        if group == "wadd" and f6 in {0x30, 0x31, 0x32, 0x33} and vs2 == vd + 1:
            overlaps_seen.add("wadd_upper")
        if group == "wadd" and f6 in {0x34, 0x35, 0x36, 0x37} and vs2 == vd:
            overlaps_seen.add("wadd_inplace")
        if group == "ext" and vs2 == vd + 1:
            overlaps_seen.add("ext_upper")
        if group == "narrow" and vs2 == vd:
            overlaps_seen.add("narrow_low")

    expected_forms: set[tuple[str, int, int, int | None]] = set()
    expected_forms.update(("wadd", f6, f3, None) for f6 in wadd_f6 for f3 in (mvv, mvx))
    expected_forms.update(("ext", 0x12, mvv, sub) for sub in range(2, 8))
    expected_forms.update(
        ("narrow", f6, f3, None) for f6 in narrow_f6 for f3 in (ivv, ivi, ivx)
    )
    expected_forms.update(("wmul", f6, f3, None) for f6 in wmul_f6 for f3 in (mvv, mvx))
    expected_forms.update(
        ("wmacc", f6, f3, None) for f6 in (0x3C, 0x3D, 0x3F) for f3 in (mvv, mvx)
    )
    expected_forms.add(("wmacc", 0x3E, mvx, None))
    assert len(expected_forms) == 41
    assert retired_forms == expected_forms

    for group in ("wadd", "narrow", "wmul", "wmacc"):
        assert sews_by_group[group] == {8, 16, 32}
    assert ext_sews == {
        2: {64},
        3: {64},
        4: {32, 64},
        5: {32, 64},
        6: {16, 32, 64},
        7: {16, 32, 64},
    }
    for group in ("wadd", "ext", "narrow", "wmul", "wmacc"):
        assert masking_by_group[group] == {True, False}
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]
    assert {0x00, 0xC0} <= policies_seen  # tu, mu and ta, ma
    assert {0, 1, 7} <= lmuls_seen  # m1, m2, mf2
    assert overlaps_seen == {"wadd_upper", "wadd_inplace", "ext_upper", "narrow_low"}
    assert traps_seen == 5
    assert ctrl_count == 1


def test_vector_fixed_point_trace_covers_forms() -> None:
    """Check fixed-point forms, rounding modes, saturation and illegal overlap traps."""
    trace = VERIF_DIR / "testrig" / "vector_fixed_point.S"
    raw_lines = [
        line
        for line in trace.read_text().splitlines()
        if line.startswith((".4byte ", ".assert "))
    ]
    blocks: list[str] = []
    for line in raw_lines:
        if line.startswith(".4byte "):
            blocks.append(line)
        else:
            blocks[-1] += "\n" + line

    vtype = 0
    avl_mode = ""
    vl_imm = 0
    vxrm = 0
    retired_forms: set[tuple[str, int, int]] = set()
    sews_by_group: dict[str, set[int]] = {}
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    vxrm_by_group: dict[str, set[int]] = {}
    vxrm_readbacks_checked: set[int] = set()
    pending_vxrm_readback: int | None = None
    vxsat_checked: set[int] = set()
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    overlaps_seen: set[str] = set()
    trap_kinds: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    ivv, mvv, ivi, ivx, mvx = 0, 2, 3, 4, 6
    sat_f6 = {0x20, 0x21, 0x22, 0x23}
    avg_f6 = {0x08, 0x09, 0x0A, 0x0B}
    sshift_f6 = {0x2A, 0x2B}
    nclip_f6 = {0x2E, 0x2F}

    for block in blocks:
        assert block.lstrip().startswith(".4byte ")
        word = int(block.split()[1], 16)
        if word == 0x42F0_2557:
            ctrl_count += 1
        opcode = word & 0x7F
        is_vxrm_read = (
            opcode == 0x73
            and ((word >> 12) & 7) == 2
            and ((word >> 20) & 0xFFF) == 0x00A
        )
        if pending_vxrm_readback is not None:
            assert is_vxrm_read, "every vxrm write must be followed by csrr vxrm"
            assert f'rd_wdata == {pending_vxrm_readback:#x} "' in block
            vxrm_readbacks_checked.add(pending_vxrm_readback)
            pending_vxrm_readback = None
            continue
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            assert csr != 0x301  # No misa access
            if csr == 0x00A and ((word >> 12) & 7) == 5:  # csrwi vxrm, uimm
                vxrm = (word >> 15) & 3
                pending_vxrm_readback = vxrm
            if csr == 0x009 and ((word >> 12) & 7) == 2:  # csrr a0, vxsat
                if 'rd_wdata == 0x0 "' in block:
                    vxsat_checked.add(0)
                if 'rd_wdata == 0x1 "' in block:
                    vxsat_checked.add(1)
            continue
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
            continue
        if word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
            continue
        if opcode != 0x57:
            continue

        f6 = word >> 26
        f3 = (word >> 12) & 7
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if f3 == mvv and f6 == 0x30 and vd == vs2 and lmul == 0:
                trap_kinds.add("widen_low_vs2")
            elif f3 == mvv and f6 == 0x3B and vd == vs1 and lmul == 0:
                trap_kinds.add("widen_low_vs1")
            elif f3 == mvv and f6 == 0x30 and vd == vs2 and lmul == 7:
                trap_kinds.add("widen_frac")
            elif f3 == mvv and f6 == 0x3C and vs2 == vd + 1:
                trap_kinds.add("wmacc_upper")
            elif f3 == ivv and f6 == 0x2E and vd == vs2 + 1:
                trap_kinds.add("nclip_upper")
            elif f3 == ivv and f6 == 0x20 and not vm and vd == 0:
                trap_kinds.add("masked_v0")
            elif f3 == ivv and f6 == 0x2E and sew == 64:
                trap_kinds.add("nclip_e64")
            elif f3 == ivi and f6 == 0x2F and lmul == 3:
                trap_kinds.add("nclip_m8")
            continue

        group = ""
        if f3 in (ivv, ivi, ivx) and f6 in sat_f6:
            group = "sat"
        elif f3 in (mvv, mvx) and f6 in avg_f6:
            group = "avg"
        elif f3 in (ivv, ivx) and f6 == 0x27:
            group = "smul"
        elif f3 in (ivv, ivi, ivx) and f6 in sshift_f6:
            group = "sshift"
        elif f3 in (ivv, ivi, ivx) and f6 in nclip_f6:
            group = "nclip"
        else:
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        retired_forms.add((group, f6, f3))
        sews_by_group.setdefault(group, set()).add(sew)
        masking_by_group.setdefault(group, set()).add(vm)
        vxrm_by_group.setdefault(group, set()).add(vxrm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")

        if group == "sat" and vd == vs2:
            overlaps_seen.add("sat_inplace")
        if group == "nclip" and vd == vs2:
            overlaps_seen.add("nclip_low")

    expected_forms: set[tuple[str, int, int]] = set()
    expected_forms.update(
        ("sat", f6, f3) for f6 in (0x20, 0x21) for f3 in (ivv, ivi, ivx)
    )
    expected_forms.update(("sat", f6, f3) for f6 in (0x22, 0x23) for f3 in (ivv, ivx))
    expected_forms.update(("avg", f6, f3) for f6 in avg_f6 for f3 in (mvv, mvx))
    expected_forms.update(("smul", 0x27, f3) for f3 in (ivv, ivx))
    expected_forms.update(
        ("sshift", f6, f3) for f6 in sshift_f6 for f3 in (ivv, ivi, ivx)
    )
    expected_forms.update(
        ("nclip", f6, f3) for f6 in nclip_f6 for f3 in (ivv, ivi, ivx)
    )
    assert len(expected_forms) == 32
    assert retired_forms == expected_forms

    for group in ("sat", "avg", "smul", "sshift"):
        assert sews_by_group[group] == {8, 16, 32, 64}
    assert sews_by_group["nclip"] == {8, 16, 32}
    for group in ("sat", "avg", "smul", "sshift", "nclip"):
        assert masking_by_group[group] == {True, False}
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]
    for group in ("avg", "smul", "sshift", "nclip"):
        assert vxrm_by_group[group] == {0, 1, 2, 3}
    assert pending_vxrm_readback is None
    assert vxrm_readbacks_checked == {0, 1, 2, 3}
    assert vxsat_checked == {0, 1}
    assert {0x00, 0xC0} <= policies_seen  # tu, mu and ta, ma
    assert {0, 1, 7} <= lmuls_seen  # m1, m2, mf2
    assert overlaps_seen == {"sat_inplace", "nclip_low"}
    assert traps_seen == 8
    assert trap_kinds == {
        "widen_low_vs2",
        "widen_low_vs1",
        "widen_frac",
        "wmacc_upper",
        "nclip_upper",
        "masked_v0",
        "nclip_e64",
        "nclip_m8",
    }
    assert ctrl_count == 1


def test_vector_fp_single_trace_covers_forms() -> None:
    """Check single-width FP forms, frm readbacks, flags, classes and traps."""
    trace = VERIF_DIR / "testrig" / "vector_fp_single.S"
    raw_lines = [
        line
        for line in trace.read_text().splitlines()
        if line.startswith((".4byte ", ".assert "))
    ]
    blocks: list[str] = []
    for line in raw_lines:
        if line.startswith(".4byte "):
            blocks.append(line)
        else:
            blocks[-1] += "\n" + line

    vtype = 0
    avl_mode = ""
    vl_imm = 0
    frm = 0
    retired_forms: set[tuple[str, int, int, int | None]] = set()
    sews_by_group: dict[str, set[int]] = {}
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    frm_by_group: dict[str, set[int]] = {}
    frm_by_muldiv_op: dict[str, set[int]] = {}
    frm_readbacks_checked: set[int] = set()
    pending_frm_readback: int | None = None
    fflags_checked: set[int] = set()
    vfclass_bits: dict[int, set[int]] = {32: set(), 64: set()}
    in_vfclass_readback = False
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    inplace_seen = False
    trap_kinds: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    opfvv, opfvf = 1, 5
    addsub_f6 = {0x00, 0x02, 0x27}
    muldiv_f6 = {0x20, 0x21, 0x24}
    minmax_f6 = {0x04, 0x06}
    sgnj_f6 = {0x08, 0x09, 0x0A}

    for block in blocks:
        assert block.lstrip().startswith(".4byte ")
        word = int(block.split()[1], 16)
        if word == 0x42D0_2557:
            ctrl_count += 1
        opcode = word & 0x7F
        is_frm_read = (
            opcode == 0x73
            and ((word >> 12) & 7) == 2
            and ((word >> 20) & 0xFFF) == 0x002
        )
        if pending_frm_readback is not None:
            assert is_frm_read, "every frm write must be followed by csrr frm"
            assert f'rd_wdata == {pending_frm_readback:#x} "' in block
            frm_readbacks_checked.add(pending_frm_readback)
            pending_frm_readback = None
            continue
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            assert csr != 0x301  # No misa access
            if csr == 0x002 and ((word >> 12) & 7) == 5:  # csrwi frm, uimm
                frm = (word >> 15) & 7
                pending_frm_readback = frm
            elif csr == 0x003 and ((word >> 12) & 7) == 5:  # csrwi fcsr, uimm
                frm = ((word >> 15) & 0x1F) >> 5
            elif csr == 0x001 and ((word >> 12) & 7) == 2:  # csrr a1, fflags
                m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
                if m is not None:
                    fflags_checked.add(int(m.group(1), 16))
            continue
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
            continue
        if word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
            continue
        if opcode != 0x57:
            continue

        f6 = word >> 26
        f3 = (word >> 12) & 7
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        if in_vfclass_readback and f6 == 0x10 and f3 == 2 and vs1 == 0:
            m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
            if m is not None:
                val = int(m.group(1), 16)
                if val in {1 << k for k in range(10)} and sew in vfclass_bits:
                    vfclass_bits[sew].add(val)
            continue

        if f3 not in (opfvv, opfvf):
            continue

        in_vfclass_readback = False

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if f6 == 0x00 and f3 == opfvv and sew == 8:
                trap_kinds.add("e8_fp")
            elif f6 == 0x02 and f3 == opfvv and frm == 5:
                trap_kinds.add("reserved_frm")
            elif f6 == 0x04 and f3 == opfvv and not vm and vd == 0:
                trap_kinds.add("masked_v0")
            elif f6 == 0x00 and f3 == opfvv and lmul == 1 and (vd & 1):
                trap_kinds.add("misaligned_m2")
            elif f6 == 0x17 and f3 == opfvf and vm and vs2 != 0:
                trap_kinds.add("reserved_vfmv_vf")
            elif f6 == 0x10 and f3 == opfvf and not vm:
                trap_kinds.add("reserved_vfmv_sf")
            continue

        group = ""
        sub: int | None = None
        if f6 in addsub_f6:
            group = "addsub"
        elif f6 in muldiv_f6 or (f6 == 0x13 and f3 == opfvv and vs1 == 0):
            group = "muldivsqrt"
            sub = vs1 if f6 == 0x13 else None
        elif f6 == 0x13 and f3 == opfvv and vs1 in (4, 5):
            group = "estimate"
            sub = vs1
        elif f6 in minmax_f6:
            group = "minmax"
        elif f6 in sgnj_f6:
            group = "sgnj"
        elif f6 == 0x13 and f3 == opfvv and vs1 == 16:
            group = "classify"
            sub = vs1
            in_vfclass_readback = True
        elif f6 == 0x17 and f3 == opfvf:
            group = "mergemove"
            sub = 1 if vm else 0
        elif f6 == 0x10 and ((f3 == opfvf and vs2 == 0) or (f3 == opfvv and vs1 == 0)):
            group = "mergemove"
            sub = 0
        else:
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        retired_forms.add((group, f6, f3, sub))
        sews_by_group.setdefault(group, set()).add(sew)
        masking_by_group.setdefault(group, set()).add(vm)
        frm_by_group.setdefault(group, set()).add(frm)
        if f6 == 0x24:
            frm_by_muldiv_op.setdefault("vfmul", set()).add(frm)
        elif f6 == 0x20:
            frm_by_muldiv_op.setdefault("vfdiv", set()).add(frm)
        elif f6 == 0x21:
            frm_by_muldiv_op.setdefault("vfrdiv", set()).add(frm)
        elif f6 == 0x13 and f3 == opfvv and vs1 == 0:
            frm_by_muldiv_op.setdefault("vfsqrt", set()).add(frm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")

        if group == "addsub" and vd == vs2:
            inplace_seen = True

    expected_forms: set[tuple[str, int, int, int | None]] = {
        ("addsub", 0x00, opfvv, None),
        ("addsub", 0x00, opfvf, None),
        ("addsub", 0x02, opfvv, None),
        ("addsub", 0x02, opfvf, None),
        ("addsub", 0x27, opfvf, None),
        ("muldivsqrt", 0x24, opfvv, None),
        ("muldivsqrt", 0x24, opfvf, None),
        ("muldivsqrt", 0x20, opfvv, None),
        ("muldivsqrt", 0x20, opfvf, None),
        ("muldivsqrt", 0x21, opfvf, None),
        ("muldivsqrt", 0x13, opfvv, 0),
        ("estimate", 0x13, opfvv, 4),
        ("estimate", 0x13, opfvv, 5),
        ("minmax", 0x04, opfvv, None),
        ("minmax", 0x04, opfvf, None),
        ("minmax", 0x06, opfvv, None),
        ("minmax", 0x06, opfvf, None),
        ("sgnj", 0x08, opfvv, None),
        ("sgnj", 0x08, opfvf, None),
        ("sgnj", 0x09, opfvv, None),
        ("sgnj", 0x09, opfvf, None),
        ("sgnj", 0x0A, opfvv, None),
        ("sgnj", 0x0A, opfvf, None),
        ("classify", 0x13, opfvv, 16),
        ("mergemove", 0x17, opfvf, 0),
        ("mergemove", 0x17, opfvf, 1),
        ("mergemove", 0x10, opfvf, 0),
        ("mergemove", 0x10, opfvv, 0),
    }
    assert len(expected_forms) == 28
    assert retired_forms == expected_forms

    all_groups = (
        "addsub",
        "muldivsqrt",
        "estimate",
        "minmax",
        "sgnj",
        "classify",
        "mergemove",
    )
    for group in all_groups:
        assert sews_by_group[group] == {32, 64}
        assert masking_by_group[group] == {True, False}
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]
    assert frm_by_group["addsub"] == {0, 1, 2, 3, 4}
    assert frm_by_group["muldivsqrt"] == {0, 1, 2, 3, 4}
    assert frm_by_group["estimate"] == {0, 1, 2, 3, 4}
    for op_name in ("vfmul", "vfdiv", "vfrdiv", "vfsqrt"):
        assert frm_by_muldiv_op[op_name] == {0, 1, 2, 3, 4}
    assert pending_frm_readback is None
    assert frm_readbacks_checked == {0, 1, 2, 3, 4, 5}
    assert 0 in fflags_checked
    fflags_or = 0
    for bits in fflags_checked:
        fflags_or |= bits
    assert fflags_or == 0x1F
    all_classes = {1 << k for k in range(10)}
    assert vfclass_bits[32] == all_classes
    assert vfclass_bits[64] == all_classes
    assert {0x00, 0xC0} <= policies_seen  # tu, mu and ta, ma
    assert {0, 1, 7} <= lmuls_seen  # m1, m2, mf2
    assert inplace_seen
    assert traps_seen == 6
    assert trap_kinds == {
        "e8_fp",
        "reserved_frm",
        "masked_v0",
        "misaligned_m2",
        "reserved_vfmv_vf",
        "reserved_vfmv_sf",
    }
    assert ctrl_count == 1


def test_vector_whole_reg_trace_covers_forms() -> None:
    """Check all 20 whole-register forms, mode independence, vstart and traps."""
    trace = VERIF_DIR / "testrig" / "vector_whole_reg.S"
    blocks = TRACE_WORD.split(trace.read_text())[1:]
    words = [int(block.split()[1], 0) for block in blocks]
    reg_val: dict[int, int | None] = {0: 0}
    vill = False
    vl_zero = False
    sew = 0
    lmul = 0
    vtype_raw = 0
    retired_forms: set[tuple[str, int, int]] = set()
    vill_retiring: set[str] = set()
    vl0_retiring: set[str] = set()
    vl0_faults: set[str] = set()
    mismatched_vtype_retiring: set[str] = set()
    odd_addr_retiring: set[str] = set()
    non8_load_offsets: set[tuple[int, int]] = set()
    page_cross_retiring: set[str] = set()
    p1_fault_vstarts: dict[int, int] = {}
    p1_resumed: set[int] = set()
    p0_store_fault_seen = False
    illegal_traps: set[str] = set()
    vill_csr_checks = 0
    ctrl_count = 0
    pending_p1_eew: int | None = None

    for idx, (block, word) in enumerate(zip(blocks, words, strict=True)):
        if word == 0x42C0_2557:  # vmv.x.s a0, v12 control
            ctrl_count += 1
        opcode = word & 0x7F
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            assert csr != 0x301  # No misa access
            rs1_or_uimm = (word >> 15) & 0x1F
            f3 = (word >> 12) & 7
            assert not (csr == 0x008 and (f3 in (1, 5) or rs1_or_uimm != 0))
            if csr == 0xC21 and f3 == 2:  # csrr vtype
                if re.search(r'(?m)^\.assert rd_wdata == 0x8000000000000000 "', block):
                    vill_csr_checks += 1
            elif csr == 0x008 and f3 == 2 and pending_p1_eew is not None:  # csrr vstart
                m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
                if m is not None:
                    val = int(m.group(1), 16)
                    if val > 0:
                        p1_fault_vstarts[pending_p1_eew] = val
                    elif val == 0 and pending_p1_eew in p1_fault_vstarts:
                        p1_resumed.add(pending_p1_eew)
                        pending_p1_eew = None
        elif word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype_raw = (word >> 20) & 0xFF
            uimm = (word >> 15) & 0x1F
            sew_code = (vtype_raw >> 3) & 7
            sew = 8 << sew_code
            lmul = vtype_raw & 7
            vill = (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            )
            vl_zero = vill or uimm == 0
        elif word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype_raw = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            sew_code = (vtype_raw >> 3) & 7
            sew = 8 << sew_code
            lmul = vtype_raw & 7
            vill = (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            )
            vl_zero = vill
        elif opcode in (0x07, 0x27) and ((word >> 12) & 7) in _VMEM_WIDTH_BYTES:
            mop = (word >> 26) & 3
            umop = (word >> 20) & 0x1F
            assert mop == 0 and umop == 0x08
            nf = (word >> 29) & 7
            nr = nf + 1
            mew = (word >> 28) & 1
            vm = (word >> 25) & 1
            width = (word >> 12) & 7
            eew = _VMEM_WIDTH_BYTES[width] * 8
            vd = (word >> 7) & 0x1F
            rs1 = (word >> 15) & 0x1F
            base = reg_val.get(rs1)
            kind = "vl" if opcode == 0x07 else "vs"
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                if mew == 1:
                    illegal_traps.add(f"{kind}_mew1")
                elif vm == 0:
                    illegal_traps.add(f"{kind}_vm0")
                elif kind == "vs" and width != 0:
                    illegal_traps.add(f"vs_width_{eew}")
                elif nf not in (0, 1, 3, 7):
                    illegal_traps.add(f"{kind}_nf{nf}")
                elif (vd & nf) != 0:
                    illegal_traps.add(
                        f"{kind}_misalign_nr{nr}{'_vill' if vill else ''}"
                    )
                elif base == 0xC000_0000:
                    if vl_zero and not vill:
                        vl0_faults.add(kind)
                    elif kind == "vs":
                        p0_store_fault_seen = True
                elif base == 0xBFFF_FFF8 and kind == "vl" and nr == 1:
                    pending_p1_eew = eew
            else:
                assert re.search(r"(?m)^\.assert trap == 0\b", block)
                assert mew == 0 and vm == 1 and nf in (0, 1, 3, 7) and (vd & nf) == 0
                if kind == "vs":
                    assert width == 0
                retired_forms.add((kind, nr, eew))
                if vill:
                    vill_retiring.add(f"{kind}{nr}")
                elif vl_zero:
                    vl0_retiring.add(f"{kind}{nr}")
                if sew == 8 and lmul == 5 and (vtype_raw & 0xC0) == 0xC0:
                    mismatched_vtype_retiring.add(f"{kind}{nr}")
                assert base is not None
                addr = base & 0xFFFF_FFFF_FFFF_FFFF
                if addr & 1:
                    odd_addr_retiring.add(f"{kind}{nr}")
                if kind == "vl" and nr == 1 and (addr & 7) in (2, 4):
                    non8_load_offsets.add((eew, addr & 7))
                if (addr & 0xFFF) == 0xFF8:
                    page_cross_retiring.add(f"{kind}{nr}")
        _update_int_reg_tracking(reg_val, word)

    expected_forms = {
        ("vl", nr, eew) for nr in (1, 2, 4, 8) for eew in (8, 16, 32, 64)
    } | {("vs", nr, 8) for nr in (1, 2, 4, 8)}
    assert len(expected_forms) == 20
    assert retired_forms == expected_forms
    assert vill_csr_checks >= 2
    assert {"vl1", "vs1", "vl2", "vs2"} <= vill_retiring
    assert {"vl1", "vs1"} <= vl0_retiring
    assert vl0_faults == {"vl", "vs"}
    assert {"vl2", "vs2"} <= mismatched_vtype_retiring
    assert {"vl1", "vs1"} <= odd_addr_retiring
    assert {(16, 2), (32, 4)} <= non8_load_offsets
    assert {"vl2", "vs2"} <= page_cross_retiring
    assert p1_fault_vstarts == {8: 8, 16: 4, 32: 2, 64: 1}
    assert p1_resumed == {8, 16, 32, 64}
    assert p0_store_fault_seen
    expected_illegal_traps = {
        "vl_misalign_nr2_vill",
        "vs_misalign_nr2_vill",
        "vl_misalign_nr2",
        "vl_misalign_nr4",
        "vl_misalign_nr8",
        "vs_misalign_nr2",
        "vs_misalign_nr4",
        "vs_misalign_nr8",
        "vl_nf2",
        "vl_nf4",
        "vl_nf5",
        "vl_nf6",
        "vs_nf2",
        "vs_nf4",
        "vs_nf5",
        "vs_nf6",
        "vl_vm0",
        "vs_vm0",
        "vs_width_16",
        "vs_width_32",
        "vs_width_64",
        "vl_mew1",
        "vs_mew1",
    }
    assert illegal_traps == expected_illegal_traps
    assert ctrl_count == 1


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        pytest.param(
            "drop-always-active",
            "missing immediate scalar readback",
            id="drop-always-active",
        ),
        pytest.param(
            "drop-vlen512-byte",
            "missing immediate scalar readback",
            id="drop-vlen512-byte",
        ),
        pytest.param(
            "drop-odd-byte",
            "missing immediate scalar readback",
            id="drop-odd-byte",
        ),
        pytest.param(
            "drop-vill-readback",
            "missing immediate scalar readback",
            id="drop-vill-readback",
        ),
        pytest.param(
            "drop-assert",
            "missing rd_wdata assertion",
            id="drop-assert",
        ),
        pytest.param(
            "overwrite-before-readback",
            "missing immediate scalar readback",
            id="overwrite",
        ),
        pytest.param("vstart-before", "vstart write", id="vstart-before"),
        pytest.param("vsetvl-before", "vsetvl", id="vsetvl-before"),
    ],
)
def test_whole_reg_store_readback_covers_each_element(
    tmp_path: Path, mutation: str, error: str
) -> None:
    """Every retiring whole-register store must read back all written bytes."""
    source_trace = VERIF_DIR / "testrig" / "vector_whole_reg.S"
    _check_vector_store_readbacks([source_trace])

    mutated = tmp_path / "vector_whole_reg.S"
    lines = source_trace.read_text().splitlines()
    if mutation == "drop-vlen512-byte":
        # Target vs8r.v v16, (s4) (0xe28a0827) and drop its last 512-bit dw readback (504(s4)).
        anchor = next(
            i for i, line in enumerate(lines) if line.startswith(".4byte 0xe28a0827 ")
        )
        drop_idx = next(
            i for i in range(anchor + 1, len(lines)) if "# ld a0, 504(s4)" in lines[i]
        )
        del lines[drop_idx]
    elif mutation == "drop-odd-byte":
        # Target odd-address vs1r.v v8, (s5) (0x028a8427) and drop byte 63 readback.
        anchor = next(
            i
            for i, line in enumerate(lines)
            if line.startswith(".4byte 0x028a8427 ") and "odd-address" in lines[i + 1]
        )
        drop_idx = next(
            i for i in range(anchor + 1, len(lines)) if "# lbu a0, 63(s5)" in lines[i]
        )
        del lines[drop_idx]
    elif mutation == "drop-vill-readback":
        # Target vs1r.v v8, (s5) under vill=1 and drop its first readback.
        anchor = next(
            i
            for i, line in enumerate(lines)
            if line.startswith(".4byte 0x028a8427 ") and "vill1" in lines[i + 1]
        )
        drop_idx = next(
            i for i in range(anchor + 1, len(lines)) if "# ld a0, 0(s5)" in lines[i]
        )
        del lines[drop_idx]
    elif mutation == "drop-assert":
        # Target vs1r.v v8, (s1) (0x02848427) and remove rd_wdata assertion on offset 0.
        anchor = next(
            i
            for i, line in enumerate(lines)
            if line.startswith(".4byte 0x02848427 ") and "base" in lines[i + 1]
        )
        drop_idx = next(
            i
            for i in range(anchor + 1, len(lines))
            if lines[i].startswith(".assert rd_wdata == ")
        )
        del lines[drop_idx]
    else:
        anchor = next(
            i
            for i, line in enumerate(lines)
            if line.startswith(".4byte 0x02848427 ") and "base" in lines[i + 1]
        )
        first_load = next(
            i for i in range(anchor + 1, len(lines)) if "# ld a0, 0(s1)" in lines[i]
        )
        if mutation == "drop-always-active":
            del lines[first_load]
        elif mutation == "overwrite-before-readback":
            lines.insert(first_load, ".4byte 0x0064b023  # sd t1, 0(s1)")
        elif mutation == "vstart-before":
            lines.insert(anchor, ".4byte 0x00805073  # csrwi vstart, 0")
        elif mutation == "vsetvl-before":
            lines.insert(anchor, ".4byte 0x80037057  # vsetvl zero, t1, t0")
    mutated.write_text("\n".join(lines) + "\n")
    with pytest.raises(AssertionError, match=error):
        _check_vector_store_readbacks([mutated])


def test_vector_fp_widen_trace_covers_forms() -> None:
    """Check all 18 widening FP encodings, all 5 frm modes, flags, LMULs, overlaps and traps."""
    trace = VERIF_DIR / "testrig" / "vector_fp_widen.S"
    blocks = TRACE_WORD.split(trace.read_text())[1:]
    opfvv, opfvf = 0b001, 0b101
    widen_f6s = {
        0x30: "waddsub",
        0x32: "waddsub",
        0x34: "waddsub_w",
        0x36: "waddsub_w",
        0x38: "wmul",
        0x3C: "wfma",
        0x3D: "wfma",
        0x3E: "wfma",
        0x3F: "wfma",
    }
    vtype = 0
    vill = False
    avl_mode = ""
    vl_imm = 0
    frm = 0
    pending_frm_readback: int | None = None
    frm_readbacks_checked: set[int] = set()
    retired_forms: set[tuple[int, int]] = set()
    frm_by_op: dict[tuple[int, int], set[int]] = {}
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    fflags_checked: set[int] = set()
    legal_overlaps: set[str] = set()
    trap_kinds: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    for block in blocks:
        word = int(block.split()[1], 0)
        if word == 0x42A0_2557:  # vmv.x.s a0, v10 control
            ctrl_count += 1
        opcode = word & 0x7F
        if pending_frm_readback is not None:
            assert (
                opcode == 0x73
                and ((word >> 12) & 7) == 2
                and ((word >> 20) & 0xFFF) == 0x002
            ), f"expected csrr frm after csrwi frm={pending_frm_readback}"
            assert re.search(
                rf'(?m)^\.assert rd_wdata == {pending_frm_readback:#x} "', block
            )
            frm_readbacks_checked.add(pending_frm_readback)
            pending_frm_readback = None
            continue
        if opcode == 0x73 and ((word >> 12) & 7) in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            f3 = (word >> 12) & 7
            rs1_or_uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or rs1_or_uimm != 0))
            if csr == 0x002 and f3 == 5:  # csrwi frm, uimm
                frm = rs1_or_uimm & 7
                pending_frm_readback = frm
            elif csr == 0x001 and f3 == 2:  # csrr fflags
                m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
                if m is not None:
                    fflags_checked.add(int(m.group(1), 16))
            continue
        if word & 0xC000_707F == 0xC000_7057:  # vsetivli
            vtype = (word >> 20) & 0xFF
            vl_imm = (word >> 15) & 0x1F
            avl_mode = "imm"
            sew_code = (vtype >> 3) & 7
            lmul = vtype & 7
            sew = 8 << sew_code
            vill = (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            )
            continue
        if word & 0x8000_707F == 0x0000_7057:  # vsetvli
            vtype = (word >> 20) & 0xFF
            assert ((word >> 15) & 0x1F) == 0 and ((word >> 7) & 0x1F) != 0
            avl_mode = "vlmax"
            sew_code = (vtype >> 3) & 7
            lmul = vtype & 7
            sew = 8 << sew_code
            vill = (
                sew_code > 3
                or lmul not in _LMUL_NUM_DEN
                or sew * _LMUL_NUM_DEN[lmul][1] > 64 * _LMUL_NUM_DEN[lmul][0]
            )
            continue
        if opcode != 0x57:
            continue
        f6 = word >> 26
        f3 = (word >> 12) & 7
        if f3 not in (opfvv, opfvf) or f6 not in widen_f6s:
            continue
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7
        group = widen_f6s[f6]

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add("vill")
            elif sew == 64:
                trap_kinds.add("sew64")
            elif sew == 8:
                trap_kinds.add("sew8")
            elif lmul == 3:
                trap_kinds.add("lmul_m8")
            elif frm == 5:
                trap_kinds.add("reserved_frm")
            elif not vm and vd == 0:
                trap_kinds.add("masked_v0")
            elif not vm and vs2 == 0:
                trap_kinds.add("masked_vs2_v0")
            elif lmul == 0 and (vd & 1):
                trap_kinds.add("misaligned_vd")
            elif group == "waddsub_w" and lmul == 0 and (vs2 & 1):
                trap_kinds.add("misaligned_vs2")
            elif group == "waddsub_w" and f3 == opfvv and (vs1 & ~1) == (vs2 & ~1):
                trap_kinds.add("wide_src_overlap")
            elif group == "wfma" and f3 == opfvv and (vs2 & ~1) == (vd & ~1):
                trap_kinds.add("fwfma_vs2_overlap")
            elif group == "wfma" and f3 == opfvv and (vs1 & ~1) == (vd & ~1):
                trap_kinds.add("fwfma_vs1_overlap")
            elif lmul == 7 and vd == vs2:
                trap_kinds.add("mf2_overlap")
            elif lmul == 0 and vd == vs2:
                trap_kinds.add("low_half_overlap")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill and sew == 32
        retired_forms.add((f6, f3))
        frm_by_op.setdefault((f6, f3), set()).add(frm)
        masking_by_group.setdefault(group, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)
        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")
        if group == "waddsub" and vs2 == vd + 1:
            legal_overlaps.add("upper_vs2")
        elif group == "wmul" and f3 == opfvv and vs1 == vd + 1:
            legal_overlaps.add("upper_vs1")
        elif group == "waddsub_w" and vd == vs2:
            legal_overlaps.add("inplace_wide")

    expected_forms = {(f6, f3) for f6 in widen_f6s for f3 in (opfvv, opfvf)}
    assert len(expected_forms) == 18
    assert retired_forms == expected_forms
    for f6, f3 in expected_forms:
        if (
            f6 != 0x38
        ):  # All 16 rounding-capable widening encodings cover all 5 frm modes
            assert frm_by_op[(f6, f3)] == {0, 1, 2, 3, 4}, (
                hex(f6),
                f3,
                frm_by_op[(f6, f3)],
            )
    assert pending_frm_readback is None
    assert frm_readbacks_checked == {0, 1, 2, 3, 4, 5}
    for group in ("waddsub", "waddsub_w", "wmul", "wfma"):
        assert masking_by_group[group] == {True, False}
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]
    assert {0x00, 0x01, 0x05, 0x10} <= fflags_checked
    assert {0x00, 0xC0} <= policies_seen
    assert {7, 0, 1, 2} <= lmuls_seen  # mf2, m1, m2, m4
    assert legal_overlaps == {"upper_vs2", "upper_vs1", "inplace_wide"}
    assert traps_seen == 14
    assert trap_kinds == {
        "sew64",
        "sew8",
        "lmul_m8",
        "reserved_frm",
        "misaligned_vd",
        "misaligned_vs2",
        "masked_v0",
        "masked_vs2_v0",
        "low_half_overlap",
        "mf2_overlap",
        "wide_src_overlap",
        "fwfma_vs2_overlap",
        "fwfma_vs1_overlap",
        "vill",
    }
    assert ctrl_count == 1


def test_vector_permutes_trace_covers_forms() -> None:
    """Check all 17 permute encodings, widths, modes, corners and traps."""
    trace = VERIF_DIR / "testrig" / "vector_permutes.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    opivv, opmvv, opivi, opivx, opfvf, opmvx = 0, 2, 3, 4, 5, 6
    retired_forms: set[tuple[str, int, int, int | None]] = set()
    sews_by_group: dict[str, set[int]] = {}
    ei16_sews: set[int] = set()
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    uimm5_high_ops: set[tuple[int, int]] = set()
    inplace_ops: set[str] = set()
    ei16_self_e16 = False
    compress_v0_mask = False
    fflags_zero_checked = False
    trap_kinds: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_imm = 0

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x42B0_2557:
            ctrl_count += 1

        if opcode == 0x73 and f3 == 2:
            csr = (word >> 20) & 0xFFF
            if csr == 0x001 and re.search(r'(?m)^\.assert rd_wdata == 0x0 "', block):
                fflags_zero_checked = True
            continue

        if opcode != 0x57:
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_imm = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                avl_mode = "vlmax" if rs1 == 0 and rd != 0 else "reg"
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill and f6 == 0x0E and f3 == opivi:
                trap_kinds.add("slide_vill")
            elif vill and f6 == 0x27 and f3 == opivi:
                trap_kinds.add("vmvr_vill")
            elif f6 == 0x0E and f3 == opivx and vd == vs2:
                trap_kinds.add("vslideup_overlap")
            elif f6 == 0x0E and f3 == opmvx and vd == vs2:
                trap_kinds.add("vslide1up_overlap")
            elif f6 == 0x0E and f3 == opfvf and sew == 8:
                trap_kinds.add("vfslide1_e8")
            elif f6 == 0x0E and f3 == opfvf and vd == vs2:
                trap_kinds.add("vfslide1up_overlap")
            elif f6 == 0x0C and f3 == opivv and vd == vs2:
                trap_kinds.add("vrgather_vd_vs2")
            elif f6 == 0x0C and f3 == opivv and vd == vs1:
                trap_kinds.add("vrgather_vd_vs1")
            elif f6 == 0x0E and f3 == opivv and sew == 8 and lmul == 3:
                trap_kinds.add("ei16_emul16")
            elif f6 == 0x0E and f3 == opivv and sew == 32 and vs2 == vs1:
                trap_kinds.add("ei16_src_overlap")
            elif (
                f6 == 0x0E and f3 == opivv and sew == 32 and lmul == 1 and vs1 == vd + 1
            ):
                trap_kinds.add("ei16_vd_vs1")
            elif f6 == 0x0E and f3 == opivv and sew == 8 and lmul == 0 and (vs1 & 1):
                trap_kinds.add("ei16_misaligned_vs1")
            elif f6 == 0x17 and f3 == opmvv and not vm:
                trap_kinds.add("compress_vm0")
            elif f6 == 0x17 and f3 == opmvv and vd == vs2:
                trap_kinds.add("compress_vd_vs2")
            elif f6 == 0x17 and f3 == opmvv and vd == vs1:
                trap_kinds.add("compress_vd_vs1")
            elif f6 == 0x17 and f3 == opmvv and vs2 == vs1:
                trap_kinds.add("compress_vs2_vs1")
            elif f6 == 0x27 and f3 == opivi and not vm:
                trap_kinds.add("vmvr_vm0")
            elif f6 == 0x27 and f3 == opivi and vs1 == 2:
                trap_kinds.add("vmvr_reserved_nr")
            elif f6 == 0x27 and f3 == opivi and vs1 == 1 and (vd & 1):
                trap_kinds.add("vmvr_misaligned_vd")
            elif f6 == 0x27 and f3 == opivi and vs1 == 3 and (vs2 & 3):
                trap_kinds.add("vmvr_misaligned_vs2")
            elif f6 == 0x0F and f3 == opivi and not vm and vd == 0:
                trap_kinds.add("masked_v0_dst")
            elif f6 == 0x0C and f3 == opivi and not vm and vs2 == 0:
                trap_kinds.add("masked_v0_vs2")
            continue

        # Only count explicitly asserted permute test instructions (ignore readback vslidedown helpers)
        if not re.search(r"(?m)^\.assert trap == 0\b", block):
            continue

        group = ""
        sub: int | None = None
        if f6 in (0x0E, 0x0F) and f3 in (opivx, opivi):
            group = "slide"
        elif f6 in (0x0E, 0x0F) and f3 == opmvx:
            group = "slide1_int"
        elif f6 in (0x0E, 0x0F) and f3 == opfvf:
            group = "slide1_fp"
        elif (f6 == 0x0C and f3 in (opivv, opivx, opivi)) or (
            f6 == 0x0E and f3 == opivv
        ):
            group = "gather"
        elif f6 == 0x17 and f3 == opmvv:
            group = "compress"
        elif f6 == 0x27 and f3 == opivi:
            group = "whole_move"
            sub = vs1
        else:
            continue

        retired_forms.add((group, f6, f3, sub))
        sews_by_group.setdefault(group, set()).add(sew)
        if f6 == 0x0E and f3 == opivv:
            ei16_sews.add(sew)
            if sew == 16 and vs2 == vs1:
                ei16_self_e16 = True
        masking_by_group.setdefault(group, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")

        if f3 == opivi and f6 in (0x0C, 0x0E, 0x0F) and vs1 >= 16:
            uimm5_high_ops.add((f6, vs1))
        if vd == vs2:
            if f6 == 0x0F and f3 in (opivx, opivi):
                inplace_ops.add("vslidedown")
            elif f6 == 0x0F and f3 == opmvx:
                inplace_ops.add("vslide1down")
            elif f6 == 0x0F and f3 == opfvf:
                inplace_ops.add("vfslide1down")
            elif f6 == 0x27 and f3 == opivi:
                inplace_ops.add("vmvr")
        if group == "compress" and vs1 == 0:
            compress_v0_mask = True

    expected_forms: set[tuple[str, int, int, int | None]] = {
        ("slide", 0x0E, opivx, None),
        ("slide", 0x0E, opivi, None),
        ("slide", 0x0F, opivx, None),
        ("slide", 0x0F, opivi, None),
        ("slide1_int", 0x0E, opmvx, None),
        ("slide1_int", 0x0F, opmvx, None),
        ("slide1_fp", 0x0E, opfvf, None),
        ("slide1_fp", 0x0F, opfvf, None),
        ("gather", 0x0C, opivv, None),
        ("gather", 0x0C, opivx, None),
        ("gather", 0x0C, opivi, None),
        ("gather", 0x0E, opivv, None),
        ("compress", 0x17, opmvv, None),
        ("whole_move", 0x27, opivi, 0),
        ("whole_move", 0x27, opivi, 1),
        ("whole_move", 0x27, opivi, 3),
        ("whole_move", 0x27, opivi, 7),
    }
    assert len(expected_forms) == 17
    assert retired_forms == expected_forms

    for group in ("slide", "slide1_int", "gather", "compress", "whole_move"):
        assert sews_by_group[group] == {8, 16, 32, 64}
    assert sews_by_group["slide1_fp"] == {32, 64}
    assert ei16_sews == {8, 16, 32, 64}

    for group in ("slide", "slide1_int", "slide1_fp", "gather"):
        assert masking_by_group[group] == {True, False}
    for group in ("compress", "whole_move"):
        assert masking_by_group[group] == {True}

    for group in (
        "slide",
        "slide1_int",
        "slide1_fp",
        "gather",
        "compress",
        "whole_move",
    ):
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]

    assert {0x00, 0xC0} <= policies_seen  # tu, mu and ta, ma
    assert {0, 1, 2, 5, 6, 7} <= lmuls_seen  # m1, m2, m4, mf8, mf4, mf2
    assert {
        (0x0E, 16),
        (0x0F, 16),
        (0x0F, 31),
        (0x0C, 16),
        (0x0C, 31),
    } <= uimm5_high_ops
    assert inplace_ops == {"vslidedown", "vslide1down", "vfslide1down", "vmvr"}
    assert ei16_self_e16
    assert compress_v0_mask
    assert fflags_zero_checked
    assert traps_seen == 22
    assert trap_kinds == {
        "vslideup_overlap",
        "vslide1up_overlap",
        "vfslide1up_overlap",
        "vrgather_vd_vs2",
        "vrgather_vd_vs1",
        "ei16_emul16",
        "ei16_src_overlap",
        "ei16_vd_vs1",
        "ei16_misaligned_vs1",
        "compress_vd_vs2",
        "compress_vd_vs1",
        "compress_vs2_vs1",
        "compress_vm0",
        "vmvr_misaligned_vd",
        "vmvr_misaligned_vs2",
        "vmvr_reserved_nr",
        "vmvr_vm0",
        "masked_v0_dst",
        "masked_v0_vs2",
        "vfslide1_e8",
        "slide_vill",
        "vmvr_vill",
    }
    assert ctrl_count == 1


def test_vector_reductions_trace_covers_forms() -> None:
    """Check all 16 base-V reduction encodings, widths, frm modes, corners and traps."""
    trace = VERIF_DIR / "testrig" / "vector_reductions.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    opivv, opfvv, opmvv = 0, 1, 2
    int_red_f6 = set(range(8))
    wint_red_f6 = {0x30, 0x31}
    fp_red_f6 = {0x01, 0x03, 0x05, 0x07}
    wfp_red_f6 = {0x31, 0x33}
    fp_sum_ops = {(0x01, opfvv), (0x03, opfvv), (0x31, opfvv), (0x33, opfvv)}

    retired_forms: set[tuple[str, int, int]] = set()
    sews_by_group: dict[str, set[int]] = {}
    masking_by_group: dict[str, set[bool]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    frm_by_op: dict[tuple[int, int], set[int]] = {}
    frm_readbacks_checked: set[int] = set()
    fflags_checked: set[int] = set()
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    legal_overlaps: set[str] = set()
    widen_m8_groups: set[str] = set()
    trap_kinds: set[str] = set()
    traps_seen = 0
    ctrl_count = 0

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_imm = 0
    frm = 0
    pending_frm_readback: int | None = None

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x4320_2557:
            ctrl_count += 1

        if pending_frm_readback is not None:
            assert opcode == 0x73 and f3 == 2 and ((word >> 20) & 0xFFF) == 0x002
            m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
            assert m is not None and int(m.group(1), 16) == pending_frm_readback
            frm_readbacks_checked.add(pending_frm_readback)
            pending_frm_readback = None
            continue

        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or uimm != 0))
            if csr == 0x002 and f3 == 5:
                frm = uimm & 7
                pending_frm_readback = frm
            elif csr == 0x001 and f3 == 2:
                m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
                if m is not None:
                    fflags_checked.add(int(m.group(1), 16))
            continue

        if opcode != 0x57:
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_imm = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                avl_mode = "vlmax" if rs1 == 0 and rd != 0 else "reg"
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        group = ""
        if f3 == opmvv and f6 in int_red_f6:
            group = "int_red"
        elif f3 == opivv and f6 in wint_red_f6:
            group = "wint_red"
        elif f3 == opfvv and f6 in fp_red_f6:
            group = "fp_red"
        elif f3 == opfvv and f6 in wfp_red_f6:
            group = "wfp_red"
        else:
            continue

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add("vill")
            elif frm == 5 and group == "fp_red":
                trap_kinds.add("reserved_frm")
            elif group == "wint_red" and sew == 64:
                trap_kinds.add("vwredsumu_e64" if f6 == 0x30 else "vwredsum_e64")
            elif group == "wfp_red" and sew == 64:
                trap_kinds.add("vfwredusum_e64" if f6 == 0x31 else "vfwredosum_e64")
            elif group == "fp_red" and sew == 8:
                trap_kinds.add("vfredosum_e8")
            elif group == "wfp_red" and sew == 8:
                trap_kinds.add("vfwredosum_e8")
            elif group == "wint_red" and vs1 == vs2:
                trap_kinds.add("vwred_src_overlap")
            elif group == "wfp_red" and vs1 == vs2:
                trap_kinds.add("vfwred_src_overlap")
            elif group == "int_red" and not vm and vs2 == 0:
                trap_kinds.add("int_masked_vs2_v0")
            elif group == "int_red" and not vm and vs1 == 0:
                trap_kinds.add("int_masked_vs1_v0")
            elif group == "fp_red" and not vm and vs2 == 0:
                trap_kinds.add("fp_masked_vs2_v0")
            elif group == "fp_red" and not vm and vs1 == 0:
                trap_kinds.add("fp_masked_vs1_v0")
            elif group == "int_red" and lmul == 1 and (vs2 & 1):
                trap_kinds.add("misaligned_vs2_m2")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill
        retired_forms.add((group, f6, f3))
        sews_by_group.setdefault(group, set()).add(sew)
        masking_by_group.setdefault(group, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if (f6, f3) in fp_sum_ops:
            frm_by_op.setdefault((f6, f3), set()).add(frm)
        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_imm == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")

        if vd == vs2 == vs1:
            legal_overlaps.add(f"{group}_self")
        if not vm and vd == 0:
            legal_overlaps.add(f"{group}_masked_v0")
        if lmul == 3 and group in ("wint_red", "wfp_red") and (vd & 1):
            widen_m8_groups.add(group)

    expected_forms: set[tuple[str, int, int]] = (
        {("int_red", f6, opmvv) for f6 in int_red_f6}
        | {("wint_red", f6, opivv) for f6 in wint_red_f6}
        | {("fp_red", f6, opfvv) for f6 in fp_red_f6}
        | {("wfp_red", f6, opfvv) for f6 in wfp_red_f6}
    )
    assert len(expected_forms) == 16
    assert retired_forms == expected_forms

    assert sews_by_group["int_red"] == {8, 16, 32, 64}
    assert sews_by_group["wint_red"] == {8, 16, 32}
    assert sews_by_group["fp_red"] == {32, 64}
    assert sews_by_group["wfp_red"] == {32}

    for group in ("int_red", "wint_red", "fp_red", "wfp_red"):
        assert masking_by_group[group] == {True, False}
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]

    for op_key in fp_sum_ops:
        assert frm_by_op[op_key] == {0, 1, 2, 3, 4}, (op_key, frm_by_op[op_key])
    assert pending_frm_readback is None
    assert frm_readbacks_checked == {0, 1, 2, 3, 4, 5}
    assert {0x00, 0x01, 0x05, 0x10} <= fflags_checked
    assert {0x00, 0xC0} <= policies_seen
    assert {0, 1, 3, 5, 6, 7} <= lmuls_seen
    assert {
        "int_red_self",
        "fp_red_self",
        "int_red_masked_v0",
        "wint_red_masked_v0",
        "fp_red_masked_v0",
        "wfp_red_masked_v0",
    } <= legal_overlaps
    assert widen_m8_groups == {"wint_red", "wfp_red"}
    assert traps_seen == 15
    assert trap_kinds == {
        "vwredsumu_e64",
        "vwredsum_e64",
        "vfwredusum_e64",
        "vfwredosum_e64",
        "vfredosum_e8",
        "vfwredosum_e8",
        "vwred_src_overlap",
        "vfwred_src_overlap",
        "int_masked_vs2_v0",
        "int_masked_vs1_v0",
        "fp_masked_vs2_v0",
        "fp_masked_vs1_v0",
        "misaligned_vs2_m2",
        "reserved_frm",
        "vill",
    }
    assert ctrl_count == 1


def test_vector_carry_borrow_trace_covers_forms() -> None:
    """Check all 15 base-V carry/borrow encodings, widths, simm5, overlaps and traps."""
    trace = VERIF_DIR / "testrig" / "vector_carry_borrow.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    opivv, opivi, opivx = 0, 3, 4
    expected_forms: set[tuple[int, int, int]] = {
        (0x10, 0, opivv),
        (0x10, 0, opivx),
        (0x10, 0, opivi),
        (0x11, 0, opivv),
        (0x11, 0, opivx),
        (0x11, 0, opivi),
        (0x11, 1, opivv),
        (0x11, 1, opivx),
        (0x11, 1, opivi),
        (0x12, 0, opivv),
        (0x12, 0, opivx),
        (0x13, 0, opivv),
        (0x13, 0, opivx),
        (0x13, 1, opivv),
        (0x13, 1, opivx),
    }

    retired_forms: set[tuple[int, int, int]] = set()
    sews_by_form: dict[tuple[int, int, int], set[int]] = {}
    simm5_seen: set[tuple[int, int, int]] = set()
    regimes_seen: set[str] = set()
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    legal_overlaps: set[str] = set()
    vxsat_zero_checks = 0
    traps_seen = 0
    trap_kinds: set[str] = set()
    ctrl_count = 0
    multibyte_mask_vl = False

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_imm = 0

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x4330_2557:
            ctrl_count += 1

        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or uimm != 0))
            if csr == 0x009 and f3 == 2:
                m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
                if m is not None and int(m.group(1), 16) == 0:
                    vxsat_zero_checks += 1
            continue

        if opcode != 0x57:
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_imm = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                avl_mode = "vlmax" if rs1 == 0 and rd != 0 else "reg"
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        if f3 not in (opivv, opivi, opivx) or f6 not in (0x10, 0x11, 0x12, 0x13):
            continue

        vm = (word >> 25) & 1
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7
        form = (f6, vm, f3)

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add("vill")
            elif f6 in (0x10, 0x12) and vm == 1:
                trap_kinds.add(f"reserved_vm1_{f6:x}_{f3}")
            elif f6 in (0x12, 0x13) and f3 == opivi:
                trap_kinds.add(f"reserved_vi_{f6:x}_{vm}")
            elif f6 in (0x10, 0x12) and vm == 0 and vd == 0:
                trap_kinds.add(f"vd_v0_{f6:x}")
            elif vm == 0 and vs2 == 0:
                trap_kinds.add(f"vs2_v0_{f6:x}")
            elif vm == 0 and f3 == opivv and vs1 == 0:
                trap_kinds.add(f"vs1_v0_{f6:x}")
            elif lmul == 1 and f6 == 0x10 and (vd & 1):
                trap_kinds.add("misaligned_vd_m2")
            elif lmul == 1 and f6 == 0x11 and (vs2 & 1):
                trap_kinds.add("misaligned_vs2_m2")
            elif lmul == 1 and f6 == 0x12 and (vs1 & 1):
                trap_kinds.add("misaligned_vs1_m2")
            elif lmul == 1 and f6 == 0x11 and vd == vs2 + 1:
                trap_kinds.add("vmadc_upper_vs2_m2")
            elif lmul == 1 and f6 == 0x13 and f3 == opivv and vd == vs1 + 1:
                trap_kinds.add("vmsbc_upper_vs1_m2")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill
        assert form in expected_forms
        retired_forms.add(form)
        sews_by_form.setdefault(form, set()).add(sew)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if f3 == opivi:
            simm5_seen.add((f6, vm, vs1))

        if avl_mode == "vlmax":
            regimes_seen.add("vlmax")
        elif vl_imm == 0:
            regimes_seen.add("zero")
        elif all(vl_imm < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_seen.add("below_vlmax")
        if avl_mode == "imm" and vl_imm >= 20 and f6 in (0x11, 0x13):
            multibyte_mask_vl = True

        if f6 in (0x10, 0x12) and f3 == opivv:
            if vd == vs2 == vs1:
                legal_overlaps.add(f"self_{f6:x}")
            elif vd == vs2:
                legal_overlaps.add("vd_eq_vs2")
            elif vd == vs1:
                legal_overlaps.add("vd_eq_vs1")
        if f6 in (0x11, 0x13) and vm == 0 and vd == 0:
            legal_overlaps.add(f"mask_vd_v0_{f6:x}")
        if f6 in (0x11, 0x13) and vm == 1 and (vs2 == 0 or (f3 == opivv and vs1 == 0)):
            legal_overlaps.add(f"vm1_src_v0_{f6:x}")
        if f6 in (0x11, 0x13) and lmul == 1 and vd == vs2:
            legal_overlaps.add("m2_mask_low_vs2")
        if f6 in (0x11, 0x13) and lmul == 1 and f3 == opivv and vd == vs1:
            legal_overlaps.add("m2_mask_low_vs1")
        if f6 in (0x11, 0x13) and lmul == 1 and (vd & 1):
            legal_overlaps.add("m2_mask_odd_vd")

    assert len(expected_forms) == 15
    assert retired_forms == expected_forms
    for form in expected_forms:
        assert sews_by_form[form] == {8, 16, 32, 64}, (form, sews_by_form[form])
    for f6, vm in ((0x10, 0), (0x11, 0), (0x11, 1)):
        assert (f6, vm, 0x1F) in simm5_seen  # -1
        assert (f6, vm, 0x10) in simm5_seen  # -16
        assert (f6, vm, 0x0F) in simm5_seen  # +15
    assert {"below_vlmax", "vlmax", "zero"} <= regimes_seen
    assert {0x00, 0xC0} <= policies_seen
    assert {0, 1, 2, 3, 5, 6, 7} <= lmuls_seen
    assert multibyte_mask_vl
    assert vxsat_zero_checks >= 2
    assert {
        "vd_eq_vs2",
        "vd_eq_vs1",
        "self_10",
        "self_12",
        "mask_vd_v0_11",
        "mask_vd_v0_13",
        "vm1_src_v0_11",
        "vm1_src_v0_13",
        "m2_mask_low_vs2",
        "m2_mask_low_vs1",
        "m2_mask_odd_vd",
    } <= legal_overlaps
    assert traps_seen == 20
    assert trap_kinds == {
        "reserved_vm1_10_0",
        "reserved_vm1_10_4",
        "reserved_vm1_10_3",
        "reserved_vm1_12_0",
        "reserved_vm1_12_4",
        "reserved_vi_12_0",
        "reserved_vi_13_1",
        "reserved_vi_13_0",
        "vd_v0_10",
        "vd_v0_12",
        "vs2_v0_10",
        "vs1_v0_12",
        "vs2_v0_11",
        "vs1_v0_13",
        "vmadc_upper_vs2_m2",
        "vmsbc_upper_vs1_m2",
        "misaligned_vd_m2",
        "misaligned_vs2_m2",
        "misaligned_vs1_m2",
        "vill",
    }
    assert ctrl_count == 1


def test_vector_mask_ops_trace_covers_forms() -> None:
    """Check all 15 base-V mask-register encodings, >64b scans, SEWs, overlaps and traps."""
    trace = VERIF_DIR / "testrig" / "vector_mask_ops.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    opmvv = 2
    logic_f6 = set(range(0x18, 0x20))
    scalar_vs1 = {16, 17}  # vcpop.m, vfirst.m (f6 == 0x10)
    scan_vs1 = {1, 2, 3}  # vmsbf.m, vmsof.m, vmsif.m (f6 == 0x14)
    elem_vs1 = {16, 17}  # viota.m, vid.v (f6 == 0x14)

    retired_forms: set[tuple[str, int, int]] = set()
    masking_by_group: dict[str, set[bool]] = {}
    sews_by_elem: dict[int, set[int]] = {}
    regimes_by_group: dict[str, set[str]] = {}
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    legal_overlaps: set[str] = set()
    block1_groups: set[str] = set()
    vfirst_minus_one = False
    vfirst_block1 = False
    traps_seen = 0
    trap_kinds: set[str] = set()
    ctrl_count = 0

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_val = 0
    reg_val: dict[int, int | None] = {0: 0}

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x4350_2557:
            ctrl_count += 1

        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or uimm != 0))
            continue

        if opcode != 0x57:
            _update_int_reg_tracking(reg_val, word)
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_val = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                if rs1 == 0 and rd != 0:
                    avl_mode = "vlmax"
                    vl_val = 0
                else:
                    avl_mode = "reg"
                    rv = reg_val.get(rs1)
                    vl_val = rv if rv is not None else 0
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        group = ""
        form_id: tuple[str, int, int] | None = None
        if f3 == opmvv and f6 in logic_f6:
            group = "logic"
            form_id = ("logic", f6, 0)
        elif f3 == opmvv and f6 == 0x10 and vs1 in scalar_vs1:
            group = "scalar"
            form_id = ("scalar", f6, vs1)
        elif f3 == opmvv and f6 == 0x14 and vs1 in scan_vs1:
            group = "scan"
            form_id = ("scan", f6, vs1)
        elif f3 == opmvv and f6 == 0x14 and vs1 in elem_vs1:
            group = "elem"
            form_id = ("elem", f6, vs1)
        else:
            continue

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add("vill")
            elif group == "logic" and not vm:
                trap_kinds.add(f"logic_vm0_{f6:x}")
            elif group == "scan" and vd == vs2:
                trap_kinds.add(f"scan_vd_vs2_{vs1}")
            elif group == "scan" and not vm and vd == 0:
                trap_kinds.add(f"scan_masked_v0_{vs1}")
            elif group == "elem" and vs1 == 16 and vd == vs2:
                trap_kinds.add("viota_vd_vs2")
            elif group == "elem" and vs1 == 16 and lmul == 1 and vs2 == vd + 1:
                trap_kinds.add("viota_upper_vd_m2")
            elif group == "elem" and not vm and vd == 0:
                trap_kinds.add(f"elem_masked_v0_{vs1}")
            elif group == "elem" and vs1 == 17 and vs2 != 0:
                trap_kinds.add("vid_vs2_nz")
            elif group == "elem" and lmul == 1 and (vd & 1):
                trap_kinds.add(f"elem_misaligned_m2_{vs1}")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill
        assert form_id is not None
        retired_forms.add(form_id)
        masking_by_group.setdefault(group, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if group == "elem":
            sews_by_elem.setdefault(vs1, set()).add(sew)
        if group == "scalar" and vs1 == 17:
            m = re.search(r'(?m)^\.assert rd_wdata == (0x[0-9a-f]+) "', block)
            if m is not None:
                val = int(m.group(1), 16)
                if val == 0xFFFFFFFFFFFFFFFF:
                    vfirst_minus_one = True
                elif val >= 64:
                    vfirst_block1 = True

        if avl_mode == "vlmax":
            regimes_by_group.setdefault(group, set()).add("vlmax")
        elif vl_val == 0:
            regimes_by_group.setdefault(group, set()).add("zero")
        elif all(vl_val < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_by_group.setdefault(group, set()).add("below_vlmax")
        if vl_val >= 80:
            block1_groups.add(group)

        if group == "logic":
            if vd == vs2 == vs1 == 0:
                legal_overlaps.add("logic_self_v0")
            elif vd == vs2 and (vd & 1) and lmul == 1:
                legal_overlaps.add("logic_m2_odd_vd_vs2")
            elif vd == vs1 and (vd & 1) and lmul == 1:
                legal_overlaps.add("logic_m2_odd_vd_vs1")
        elif group == "scalar" and not vm and vs2 == 0:
            legal_overlaps.add(f"scalar_masked_vs2_v0_{vs1}")
        elif group == "scan":
            if vm and vd == 0:
                legal_overlaps.add("scan_unmasked_vd_v0")
            if not vm and vs2 == 0:
                legal_overlaps.add("scan_masked_vs2_v0")
        elif group == "elem":
            if vm and vd == 0:
                legal_overlaps.add(f"elem_unmasked_vd_v0_{vs1}")
            if not vm and vs1 == 16 and vs2 == 0:
                legal_overlaps.add("viota_masked_vs2_v0")

    expected_forms: set[tuple[str, int, int]] = (
        {("logic", f6, 0) for f6 in logic_f6}
        | {("scalar", 0x10, vs1) for vs1 in scalar_vs1}
        | {("scan", 0x14, vs1) for vs1 in scan_vs1}
        | {("elem", 0x14, vs1) for vs1 in elem_vs1}
    )
    assert len(expected_forms) == 15
    assert retired_forms == expected_forms

    assert masking_by_group["logic"] == {True}
    for group in ("scalar", "scan", "elem"):
        assert masking_by_group[group] == {True, False}
    for group in ("logic", "scalar", "scan", "elem"):
        assert {"below_vlmax", "vlmax", "zero"} <= regimes_by_group[group]
    assert sews_by_elem[16] == {8, 16, 32, 64}
    assert sews_by_elem[17] == {8, 16, 32, 64}
    assert {"logic", "scalar", "scan"} <= block1_groups
    assert vfirst_minus_one and vfirst_block1
    assert {0x00, 0xC0} <= policies_seen
    assert {0, 1, 2, 3, 5, 6, 7} <= lmuls_seen
    assert {
        "logic_self_v0",
        "logic_m2_odd_vd_vs2",
        "logic_m2_odd_vd_vs1",
        "scalar_masked_vs2_v0_16",
        "scalar_masked_vs2_v0_17",
        "scan_unmasked_vd_v0",
        "scan_masked_vs2_v0",
        "elem_unmasked_vd_v0_16",
        "elem_unmasked_vd_v0_17",
        "viota_masked_vs2_v0",
    } <= legal_overlaps
    assert traps_seen == 16
    assert trap_kinds == {
        "logic_vm0_19",
        "logic_vm0_1b",
        "scan_vd_vs2_1",
        "scan_vd_vs2_2",
        "scan_vd_vs2_3",
        "scan_masked_v0_1",
        "scan_masked_v0_2",
        "scan_masked_v0_3",
        "viota_vd_vs2",
        "viota_upper_vd_m2",
        "elem_masked_v0_16",
        "elem_masked_v0_17",
        "vid_vs2_nz",
        "elem_misaligned_m2_16",
        "elem_misaligned_m2_17",
        "vill",
    }
    assert ctrl_count == 1


def test_vector_int_mul_add_trace_covers_forms() -> None:
    """Check all 8 base-V int-mul-add encodings, SEWs, masking, policies, overlaps and traps."""
    trace = VERIF_DIR / "testrig" / "vector_int_mul_add.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    mul_add_f6 = {0x29, 0x2B, 0x2D, 0x2F}
    mul_add_f3 = {2, 6}

    retired_forms: set[tuple[int, int]] = set()
    sews_by_form: dict[tuple[int, int], set[int]] = {}
    masking_by_form: dict[tuple[int, int], set[bool]] = {}
    regimes_seen: set[str] = set()
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    legal_overlaps: set[str] = set()
    traps_seen = 0
    trap_kinds: set[str] = set()
    ctrl_count = 0

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_val = 0
    reg_val: dict[int, int | None] = {0: 0}

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x4370_2557:
            ctrl_count += 1

        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or uimm != 0))
            continue

        if opcode != 0x57:
            _update_int_reg_tracking(reg_val, word)
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_val = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                if rs1 == 0 and rd != 0:
                    avl_mode = "vlmax"
                    vl_val = 0
                else:
                    avl_mode = "reg"
                    rv = reg_val.get(rs1)
                    vl_val = rv if rv is not None else 0
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        if f3 not in mul_add_f3 or f6 not in mul_add_f6:
            continue

        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7
        form_id = (f6, f3)

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add(f"vill_{f3}")
            elif not vm and vd == 0 and lmul == 1:
                trap_kinds.add("m2_masked_vd_v0")
            elif not vm and vd == 0:
                trap_kinds.add(f"masked_vd_v0_{f6:x}")
            elif not vm and vs2 == 0:
                trap_kinds.add(f"masked_vs2_v0_{f6:x}")
            elif not vm and f3 == 2 and vs1 == 0:
                trap_kinds.add(f"masked_vs1_v0_{f6:x}")
            elif lmul == 1 and (vd & 1):
                trap_kinds.add(f"m2_misaligned_vd_{f3}")
            elif lmul == 1 and f3 == 2 and (vs1 & 1):
                trap_kinds.add("m2_misaligned_vs1")
            elif lmul == 1 and (vs2 & 1):
                trap_kinds.add("m2_misaligned_vs2")
            elif lmul == 2 and (vd & 3):
                trap_kinds.add("m4_misaligned_vd")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill
        retired_forms.add(form_id)
        sews_by_form.setdefault(form_id, set()).add(sew)
        masking_by_form.setdefault(form_id, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if avl_mode == "vlmax":
            regimes_seen.add("vlmax")
        elif vl_val == 0:
            regimes_seen.add("zero")
        elif all(vl_val < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_seen.add("below_vlmax")

        if f3 == 2:
            if vd == vs1 == vs2:
                legal_overlaps.add("vd_vs1_vs2")
            elif vd == vs1:
                legal_overlaps.add(f"vd_vs1_{f6:x}")
            elif vd == vs2:
                legal_overlaps.add("vd_vs2")
            elif vs1 == vs2 and vs1 != 0:
                legal_overlaps.add("vs1_vs2")
            if vm and vd == 0:
                legal_overlaps.add("unmasked_vd_v0")
            if vm and vs1 == 0 and vs2 == 0:
                legal_overlaps.add("unmasked_vs1_vs2_v0")

    expected_forms = {(f6, f3) for f6 in mul_add_f6 for f3 in mul_add_f3}
    assert len(expected_forms) == 8
    assert retired_forms == expected_forms
    for form_id in expected_forms:
        assert sews_by_form[form_id] == {8, 16, 32, 64}, form_id
        assert masking_by_form[form_id] == {True, False}, form_id

    assert {"below_vlmax", "vlmax", "zero"} <= regimes_seen
    assert {0x00, 0xC0} <= policies_seen
    assert {0, 1, 2, 3, 5, 6, 7} <= lmuls_seen
    assert {
        "vd_vs1_2d",
        "vd_vs1_29",
        "vd_vs2",
        "vs1_vs2",
        "vd_vs1_vs2",
        "unmasked_vd_v0",
        "unmasked_vs1_vs2_v0",
    } <= legal_overlaps
    assert traps_seen == 16
    assert trap_kinds == {
        "masked_vd_v0_2d",
        "masked_vd_v0_2f",
        "masked_vd_v0_29",
        "masked_vd_v0_2b",
        "masked_vs2_v0_2d",
        "masked_vs2_v0_29",
        "masked_vs1_v0_2f",
        "masked_vs1_v0_2b",
        "m2_masked_vd_v0",
        "m2_misaligned_vd_2",
        "m2_misaligned_vd_6",
        "m2_misaligned_vs1",
        "m2_misaligned_vs2",
        "m4_misaligned_vd",
        "vill_2",
        "vill_6",
    }
    assert ctrl_count == 1


def test_vector_int_vx_merge_trace_covers_forms() -> None:
    """Check all 18 remaining non-segment integer encodings, div corners, overlaps and traps."""
    trace = VERIF_DIR / "testrig" / "vector_int_vx_merge.S"
    text = trace.read_text()
    blocks = TRACE_WORD.split(text)[1:]
    assert blocks

    vx_forms = {
        (0x03, 4),
        (0x09, 4),
        (0x25, 4),
        (0x28, 4),
        (0x29, 4),
        (0x04, 4),
        (0x05, 4),
        (0x06, 4),
        (0x07, 4),
        (0x24, 6),
        (0x27, 6),
        (0x26, 6),
        (0x20, 6),
        (0x21, 6),
        (0x22, 6),
        (0x23, 6),
    }
    merge_forms = {(0x17, 0), (0x17, 4)}
    div_f6 = {0x20, 0x21, 0x22, 0x23}

    retired_forms: set[tuple[int, int]] = set()
    sews_by_form: dict[tuple[int, int], set[int]] = {}
    masking_by_form: dict[tuple[int, int], set[bool]] = {}
    div_zero_sews: dict[int, set[int]] = {}
    div_neg1_sews: dict[int, set[int]] = {}
    regimes_seen: set[str] = set()
    policies_seen: set[int] = set()
    lmuls_seen: set[int] = set()
    legal_overlaps: set[str] = set()
    traps_seen = 0
    trap_kinds: set[str] = set()
    ctrl_count = 0

    vtype = 0
    vill = False
    avl_mode = "imm"
    vl_val = 0
    reg_val: dict[int, int | None] = {0: 0}

    for block in blocks:
        word_match = re.match(r"^\.4byte (0x[0-9a-f]{8})\b", block)
        assert word_match is not None
        word = int(word_match.group(1), 16)
        opcode = word & 0x7F
        f3 = (word >> 12) & 0x7

        if word == 0x4340_2557:
            ctrl_count += 1

        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            uimm = (word >> 15) & 0x1F
            assert csr != 0x301  # No misa access
            assert not (csr == 0x008 and (f3 in (1, 5) or uimm != 0))
            continue

        if opcode != 0x57:
            _update_int_reg_tracking(reg_val, word)
            continue

        if f3 == 7:
            if (word >> 30) == 0b11:
                vtype = (word >> 20) & 0x3FF
                vl_val = (word >> 15) & 0x1F
                avl_mode = "imm"
            else:
                vtype = (word >> 20) & 0x7FF
                rs1 = (word >> 15) & 0x1F
                rd = (word >> 7) & 0x1F
                if rs1 == 0 and rd != 0:
                    avl_mode = "vlmax"
                    vl_val = 0
                else:
                    avl_mode = "reg"
                    rv = reg_val.get(rs1)
                    vl_val = rv if rv is not None else 0
            sew_code = (vtype >> 3) & 7
            lmul_code = vtype & 7
            vill = (
                sew_code > 3
                or lmul_code == 4
                or (lmul_code in (5, 6, 7) and (lmul_code - 8) < (sew_code - 3))
            )
            continue

        f6 = (word >> 26) & 0x3F
        vm = bool((word >> 25) & 1)
        vs2 = (word >> 20) & 0x1F
        vs1 = (word >> 15) & 0x1F
        vd = (word >> 7) & 0x1F
        form_id = (f6, f3)
        is_vx = form_id in vx_forms
        is_merge = form_id in merge_forms and not vm
        if not (is_vx or is_merge):
            continue

        sew = 8 << ((vtype >> 3) & 7)
        lmul = vtype & 7

        if re.search(r"(?m)^\.assert trap == 1\b", block):
            traps_seen += 1
            if vill:
                trap_kinds.add(f"vill_{f6:x}_{f3}")
            elif is_merge and vd == 0:
                trap_kinds.add(f"merge_vd_v0_{f3}")
            elif is_merge and vs2 == 0:
                trap_kinds.add(f"merge_vs2_v0_{f3}")
            elif is_merge and f3 == 0 and vs1 == 0:
                trap_kinds.add("merge_vs1_v0")
            elif is_vx and not vm and vd == 0:
                trap_kinds.add(f"vx_masked_vd_v0_{f6:x}")
            elif is_vx and not vm and vs2 == 0:
                trap_kinds.add(f"vx_masked_vs2_v0_{f6:x}")
            elif lmul == 1 and (vd & 1):
                trap_kinds.add(f"m2_misaligned_vd_{f6:x}")
            elif lmul == 1 and (vs2 & 1):
                trap_kinds.add(f"m2_misaligned_vs2_{f6:x}")
            elif lmul == 1 and is_merge and f3 == 0 and (vs1 & 1):
                trap_kinds.add("m2_misaligned_merge_vs1")
            elif lmul == 2 and (vd & 3):
                trap_kinds.add("m4_misaligned_vd")
            continue

        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        assert not vill
        retired_forms.add(form_id)
        sews_by_form.setdefault(form_id, set()).add(sew)
        masking_by_form.setdefault(form_id, set()).add(vm)
        policies_seen.add(vtype & 0xC0)
        lmuls_seen.add(lmul)

        if f3 == 6 and f6 in div_f6 and vl_val > 0:
            rv = reg_val.get(vs1)
            if rv is not None:
                sew_mask = (1 << sew) - 1
                low = rv & sew_mask
                if low == 0:
                    div_zero_sews.setdefault(f6, set()).add(sew)
                elif low == sew_mask:
                    div_neg1_sews.setdefault(f6, set()).add(sew)

        if avl_mode == "vlmax":
            regimes_seen.add("vlmax")
        elif vl_val == 0:
            regimes_seen.add("zero")
        elif all(vl_val < _vlmax(v, sew, lmul) for v in vector.VECTOR_LENGTHS):
            regimes_seen.add("below_vlmax")

        if is_vx:
            if vd == vs2 and vd != 0:
                legal_overlaps.add("vx_vd_vs2")
            if vm and vd == 0 and vs2 == 0:
                legal_overlaps.add("vx_unmasked_vd_vs2_v0")
        elif is_merge:
            if f3 == 0:
                if vd == vs2 == vs1:
                    legal_overlaps.add("merge_vv_all_eq")
                elif vd == vs2:
                    legal_overlaps.add("merge_vv_vd_vs2")
                elif vd == vs1:
                    legal_overlaps.add("merge_vv_vd_vs1")
                elif vs1 == vs2:
                    legal_overlaps.add("merge_vv_vs1_vs2")
            elif vd == vs2:
                legal_overlaps.add("merge_vx_vd_vs2")

    expected_forms = vx_forms | merge_forms
    assert len(expected_forms) == 18
    assert retired_forms == expected_forms
    for form_id in expected_forms:
        assert sews_by_form[form_id] == {8, 16, 32, 64}, form_id
    for form_id in vx_forms:
        assert masking_by_form[form_id] == {True, False}, form_id
    for form_id in merge_forms:
        assert masking_by_form[form_id] == {False}, form_id

    for f6 in div_f6:
        assert div_zero_sews[f6] == {8, 16, 32, 64}, hex(f6)
        assert div_neg1_sews[f6] == {8, 16, 32, 64}, hex(f6)

    assert {"below_vlmax", "vlmax", "zero"} <= regimes_seen
    assert {0x00, 0xC0} <= policies_seen
    assert {0, 1, 2, 3, 5, 6, 7} <= lmuls_seen
    assert {
        "vx_vd_vs2",
        "vx_unmasked_vd_vs2_v0",
        "merge_vv_vd_vs2",
        "merge_vv_vd_vs1",
        "merge_vv_vs1_vs2",
        "merge_vv_all_eq",
        "merge_vx_vd_vs2",
    } <= legal_overlaps
    assert traps_seen == 20
    assert trap_kinds == {
        "vx_masked_vd_v0_3",
        "vx_masked_vd_v0_25",
        "vx_masked_vd_v0_27",
        "vx_masked_vd_v0_21",
        "vx_masked_vs2_v0_9",
        "vx_masked_vs2_v0_5",
        "vx_masked_vs2_v0_26",
        "vx_masked_vs2_v0_23",
        "merge_vd_v0_0",
        "merge_vd_v0_4",
        "merge_vs2_v0_0",
        "merge_vs1_v0",
        "merge_vs2_v0_4",
        "m2_misaligned_vd_3",
        "m2_misaligned_vs2_21",
        "m2_misaligned_merge_vs1",
        "m4_misaligned_vd",
        "vill_3_4",
        "vill_21_6",
        "vill_17_0",
    }
    assert ctrl_count == 1


def test_vector_segments_replay_and_coverage(tmp_path: Path) -> None:
    """Check --vector-segments determinism, pinned digests, readbacks, all 252 forms, SEW!=EEW, FoF/vstart and traps."""
    args = test_testrig.parse_arguments(["--vector-segments"])
    assert args.vector_segments and args.vlen == 128
    with pytest.raises(SystemExit):
        test_testrig.parse_arguments(["--vector-segments", "--vector", "1"])

    # Pin per-file SHA-256 digests of the CI-generated traces at DEFAULT_SEED
    # and confirm determinism and seed sensitivity.
    expected_digests = {
        "01_segment_unit_stride.S": "c6b02c9224ec1881df45ecf75fe4cd5e319e770cc435f24b46e5c68a67c63434",
        "02_segment_strided.S": "5cb073d5a2535c0e390f21abea9a447d770f9e1258f453a9e290185241f72db9",
        "03_segment_indexed_load.S": "bbf03bd621de6a3bf6ae33cd14d0fb7998168ac22fa0ea79b3dcc94d1c9972f0",
        "04_segment_indexed_store.S": "14a0855dd20339b8cfbbb2d223a9fd15bf197a78423a9a424e542e79444bb6d3",
        "05_segment_fof.S": "dbb50c34ec67e311d41236822e6277d2d035d7c569f695e68f5ad9ede3a16d90",
    }
    assert vector_segments.trace_digests() == expected_digests
    regen_a = vector_segments.write_traces(tmp_path / "regen_a")
    regen_b = vector_segments.write_traces(tmp_path / "regen_b")
    alt_seed = vector_segments.write_traces(tmp_path / "alt_seed", seed=12345)
    for pa, pb, pc in zip(regen_a, regen_b, alt_seed, strict=True):
        assert pa.read_bytes() == pb.read_bytes()
        assert pa.read_bytes() != pc.read_bytes()

    config = test_testrig.write_sail_config(30, tmp_path, vlen=128)
    plan = test_testrig.prepare_inputs(args, tmp_path, config)
    seg_dir = tmp_path / "vector_segments"
    assert plan.command == ["-d", str(seg_dir)]
    assert (plan.traces, plan.instructions) == (6, 8166 + 2159)

    traces = sorted(seg_dir.glob("*.S"))
    assert [p.name for p in traces] == [
        *vector_segments.TRACE_NAMES,
        "vector_segment.S",
    ]
    seg_directed = seg_dir / "vector_segment.S"
    assert (
        seg_directed.read_bytes()
        == (VERIF_DIR / "testrig" / "vector_segment.S").read_bytes()
    )
    seg_lines = seg_directed.read_text().splitlines()
    assert sum(line.startswith(".4byte ") for line in seg_lines) == 2159
    assert sum(line.startswith(".assert ") for line in seg_lines) == 1126

    # Every retiring segment store across all 6 traces must read back all written bytes immediately.
    for trace in traces:
        blocks = TRACE_WORD.split(trace.read_text())[1:]
        words = [int(block.split()[1], 0) for block in blocks]
        _check_vector_mem_store_readbacks(trace, blocks, words)

    # Decode all retired segment encodings across the 5 generated traces:
    # all 9 classes x nf 2..8 x eew 8/16/32/64 = 252, SEW != EEW, masking/tails/VL=0/VLMAX, FoF/vstart, traps.
    generated_traces = [seg_dir / name for name in vector_segments.TRACE_NAMES]
    retired_seg_forms: set[tuple[bool, int, int, bool, int]] = set()
    xwidth_unit_strided: set[tuple[bool, int, int, int]] = set()
    xwidth_indexed_ieew: set[tuple[bool, int]] = set()
    xwidth_fof_eew: set[int] = set()
    masked_kinds: set[tuple[bool, int, bool]] = set()
    policies_seen: set[int] = set()
    regimes_seen: set[tuple[str, str]] = set()
    traps_by_kind: set[str] = set()
    fof_trims_vl1 = 0
    fof_trim_vl2 = False
    fof_vlmax_trim = False
    fof_vl0_no_trap = False
    vstart_fault_seen = False
    vstart_resume_clear_seen = False
    ctrl_count = 0
    ctrl_order: int | None = None

    for trace in traces:
        blocks = TRACE_WORD.split(trace.read_text())[1:]
        for idx, block in enumerate(blocks):
            if int(block.split()[1], 0) == vector_segments.CONTROL_INSN:
                ctrl_count += 1
                if trace.name == "01_segment_unit_stride.S":
                    ctrl_order = idx

    for trace in generated_traces:
        blocks = TRACE_WORD.split(trace.read_text())[1:]
        vtype = 0
        sew = 8
        vill = False
        avl_mode = ""
        vl_imm = 0
        for block in blocks:
            word = int(block.split()[1], 0)
            opcode = word & 0x7F
            f3 = (word >> 12) & 7
            if opcode == 0x57 and f3 == 7:
                is_ivli = (word >> 30) == 0b11
                vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
                sew_code = (vtype >> 3) & 7
                lmul_code = vtype & 7
                vill = sew_code > 3 or lmul_code == 4
                sew = 8 << min(sew_code, 3)
                avl_mode = "imm" if is_ivli else "vlmax"
                vl_imm = (word >> 15) & 0x1F if is_ivli else 0
                continue
            if opcode == 0x73 and f3 == 2 and ((word >> 20) & 0xFFF) == 0x008:
                if 'rd_wdata == 0x1 "non-FoF vlseg2e32 fault vstart==1"' in block:
                    vstart_fault_seen = True
                if (
                    'rd_wdata == 0x0 "non-FoF vlseg2e32 resume clears vstart==0"'
                    in block
                ):
                    vstart_resume_clear_seen = True
                continue
            if opcode == 0x73 and f3 == 2 and ((word >> 20) & 0xFFF) == 0xC20:
                if 'rd_wdata == 0x1 "vlseg' in block and "trimmed vl==1" in block:
                    fof_trims_vl1 += 1
                if 'rd_wdata == 0x2 "elem2 vlseg3e32ff trimmed vl==2"' in block:
                    fof_trim_vl2 = True
                if 'rd_wdata == 0x1 "vlmax vlseg2e32ff trimmed vl==1"' in block:
                    fof_vlmax_trim = True
                if 'rd_wdata == 0x0 "vl==0 vlseg2e32ff vl==0"' in block:
                    fof_vl0_no_trap = True
                continue
            if opcode not in (0x07, 0x27) or f3 not in _VMEM_WIDTH_BYTES:
                continue
            nf = (word >> 29) & 7
            if nf == 0:
                continue
            is_store = opcode == 0x27
            mop = (word >> 26) & 3
            umop = (word >> 20) & 0x1F
            vm = bool((word >> 25) & 1)
            vd = (word >> 7) & 0x1F
            is_fof = not is_store and mop == 0 and umop == 0x10
            eew = _VMEM_WIDTH_BYTES[f3] * 8
            nfields = nf + 1
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                if vill:
                    traps_by_kind.add(f"vill_{mop}_{int(is_fof)}")
                elif "elem0 mid-seg" in block:
                    traps_by_kind.add("access_fof_elem0_midseg")
                elif "access fault" in block:
                    traps_by_kind.add(
                        "access_fof_elem0" if is_fof else "access_non_fof_elem1"
                    )
                elif "xwidth nf*EMUL=10" in block:
                    traps_by_kind.add("nf_emul_10_xwidth")
                elif "nf*EMUL=10" in block:
                    traps_by_kind.add(f"nf_emul_10_{mop}_{int(is_fof)}_{int(is_store)}")
                elif "nf*EMUL" in block:
                    traps_by_kind.add(
                        f"nf_emul_gt8_{mop}_{int(is_fof)}_{int(is_store)}"
                    )
                elif "vd+nf" in block:
                    traps_by_kind.add(f"reg_wrap_{mop}_{int(is_fof)}")
                elif "upper vs2" in block:
                    traps_by_kind.add("idx_overlap_upper_vs2")
                elif "m2 vd[8..11]" in block:
                    traps_by_kind.add("idx_overlap_upper_vd")
                elif "overlap" in block:
                    traps_by_kind.add(f"idx_overlap_{int(is_store)}")
                elif not vm and (vd == 0 or (mop in (1, 3) and umop == 0)):
                    traps_by_kind.add(f"masked_v0_{mop}_{int(is_fof)}")
                elif "misaligned" in block:
                    traps_by_kind.add(f"misaligned_{mop}_{int(is_fof)}")
                continue
            assert re.search(r"(?m)^\.assert trap == 0\b", block)
            retired_seg_forms.add((is_store, mop, nfields, is_fof, eew))
            if not is_fof and mop in (0, 2) and sew != eew:
                xwidth_unit_strided.add((is_store, mop, nfields, eew))
            if mop in (1, 3) and sew != eew:
                xwidth_indexed_ieew.add((is_store, eew))
            if is_fof and sew != eew:
                xwidth_fof_eew.add(eew)
            if not vm:
                masked_kinds.add((is_store, mop, is_fof))
                policies_seen.add(vtype & 0xC0)
            family = "fof" if is_fof else f"{'store' if is_store else 'load'}_mop{mop}"
            if avl_mode == "vlmax":
                regimes_seen.add((family, "vlmax"))
            elif vl_imm == 0:
                regimes_seen.add((family, "zero"))

    expected_forms: set[tuple[bool, int, int, bool, int]] = set()
    for nfields in range(2, 9):
        for eew in (8, 16, 32, 64):
            expected_forms.add((False, 0, nfields, False, eew))  # vlseg
            expected_forms.add((True, 0, nfields, False, eew))  # vsseg
            expected_forms.add((False, 2, nfields, False, eew))  # vlsseg
            expected_forms.add((True, 2, nfields, False, eew))  # vssseg
            expected_forms.add((False, 1, nfields, False, eew))  # vluxseg
            expected_forms.add((False, 3, nfields, False, eew))  # vloxseg
            expected_forms.add((True, 1, nfields, False, eew))  # vsuxseg
            expected_forms.add((True, 3, nfields, False, eew))  # vsoxseg
            expected_forms.add((False, 0, nfields, True, eew))  # vlseg*ff
    assert len(expected_forms) == 252
    assert retired_seg_forms == expected_forms
    # Every unit-stride and strided (nf 2..8, eew 8/16/32/64) tested with SEW != EEW
    assert len(xwidth_unit_strided) == 112
    assert xwidth_indexed_ieew == {
        (False, 8),
        (False, 16),
        (False, 32),
        (False, 64),
        (True, 8),
        (True, 32),
    }
    assert xwidth_fof_eew == {16, 64}
    assert {
        (False, 0, False),
        (True, 0, False),
        (False, 2, False),
        (True, 2, False),
        (False, 1, False),
        (False, 3, False),
        (True, 1, False),
        (False, 0, True),
    } <= masked_kinds
    assert {0x00, 0xC0} <= policies_seen  # tu,mu and ta,ma
    assert {
        ("load_mop0", "zero"),
        ("load_mop0", "vlmax"),
        ("store_mop0", "zero"),
        ("store_mop0", "vlmax"),
        ("load_mop2", "zero"),
        ("load_mop2", "vlmax"),
        ("store_mop2", "zero"),
        ("load_mop1", "zero"),
        ("load_mop3", "vlmax"),
        ("store_mop1", "zero"),
        ("store_mop3", "vlmax"),
        ("fof", "zero"),
        ("fof", "vlmax"),
    } <= regimes_seen
    assert fof_trims_vl1 == 28
    assert fof_trim_vl2 and fof_vlmax_trim and fof_vl0_no_trap
    assert vstart_fault_seen and vstart_resume_clear_seen
    assert {
        "nf_emul_10_xwidth",
        "nf_emul_10_0_0_0",
        "nf_emul_10_0_0_1",
        "nf_emul_10_2_0_0",
        "nf_emul_10_1_0_0",
        "nf_emul_10_1_0_1",
        "nf_emul_10_0_1_0",
        "nf_emul_gt8_0_0_0",
        "nf_emul_gt8_0_0_1",
        "nf_emul_gt8_2_0_0",
        "nf_emul_gt8_2_0_1",
        "nf_emul_gt8_1_0_0",
        "nf_emul_gt8_1_0_1",
        "nf_emul_gt8_0_1_0",
        "reg_wrap_0_0",
        "reg_wrap_2_0",
        "reg_wrap_1_0",
        "reg_wrap_0_1",
        "idx_overlap_0",
        "idx_overlap_1",
        "idx_overlap_upper_vs2",
        "idx_overlap_upper_vd",
        "access_fof_elem0",
        "access_fof_elem0_midseg",
        "access_non_fof_elem1",
    } <= traps_by_kind
    assert ctrl_count == 1 and ctrl_order == 147
    assert vector_segments.trace_stats()["01_segment_unit_stride.S"][3] == 0x42EADAAC


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_vector_segments_two_sail_agree(tmp_path: Path, vlen: int) -> None:
    """Two Sail instances agree on all five generated segment traces at each VLEN."""
    traces = tmp_path / "seg"
    vector_segments.write_traces(traces)
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )


def test_vector_ext_replay_and_coverage(tmp_path: Path) -> None:
    """Check --vector-ext CLI, trace counts, Zvfhmin/base-e16 conversion coverage, and zero Zvfh arithmetic."""
    args = test_testrig.parse_arguments(["--vector-ext"])
    assert args.vector_ext and args.vlen == 128
    with pytest.raises(SystemExit):
        test_testrig.parse_arguments(["--vector-ext", "--vector", "1"])
    with pytest.raises(SystemExit):
        test_testrig.parse_arguments(["--vector-ext", "--vector-segments"])

    config = test_testrig.write_sail_config(30, tmp_path, vlen=128)
    plan = test_testrig.prepare_inputs(args, tmp_path, config)
    ext_dir = tmp_path / "vector_ext"
    assert plan.command == ["-d", str(ext_dir)]
    assert (plan.traces, plan.instructions) == (
        8,
        738 + 1260 + 1370 + 1158 + 2138 + 698 + 1318 + 1212,
    )

    zvfhmin_trace = ext_dir / "vector_zvfhmin.S"
    assert (
        zvfhmin_trace.read_bytes()
        == (VERIF_DIR / "testrig" / "vector_zvfhmin.S").read_bytes()
    )
    lines = zvfhmin_trace.read_text().splitlines()
    assert sum(line.startswith(".4byte ") for line in lines) == 738
    assert sum(line.startswith(".assert ") for line in lines) == 512

    # Verify every non-trapping OPFVV/OPFVF instruction in vector_zvfhmin.S is either
    # one of the two Zvfhmin conversions (vs1=12, 20) or one of the six base-V SEW=16
    # int16<->FP32 conversions (vs1=10, 11, 16, 17, 22, 23): zero Zvfh arithmetic!
    blocks = TRACE_WORD.split(zvfhmin_trace.read_text())[1:]
    retired_subs: set[tuple[int, int]] = set()
    frm_modes_vfncvt: set[int] = set()
    frm_readbacks: set[int] = set()
    masked_subs: set[int] = set()
    policies_seen: set[int] = set()
    vlmax_lmuls: set[int] = set()
    vl0_subs: set[int] = set()
    traps_seen: set[str] = set()
    ctrl_orders: list[int] = []

    sew = 8
    lmul = 0
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    frm = 0
    for idx, block in enumerate(blocks):
        word = int(block.split()[1], 0)
        opcode = word & 0x7F
        f3 = (word >> 12) & 7
        f6 = (word >> 26) & 0x3F
        vm = (word >> 25) & 1
        vs1 = (word >> 15) & 0x1F
        if word == 0x4210_2557:
            ctrl_orders.append(idx)
        # No misa reads and no vstart writes.
        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            assert csr != 0x301, "vector_zvfhmin.S must not access misa"
            assert csr != 0x008, "vector_zvfhmin.S must not write vstart"
            if csr == 0x002 and f3 == 5:  # csrwi frm, uimm
                frm = vs1
            elif csr == 0x002 and f3 == 2:  # csrr rd, frm
                m_rd = re.search(r"rd_wdata == 0x([0-9a-f]+)", block)
                if m_rd:
                    frm_readbacks.add(int(m_rd.group(1), 16))
        if opcode == 0x57 and f3 == 7:
            is_ivli = (word >> 30) == 0b11
            vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
            sew_code = (vtype >> 3) & 7
            lmul = vtype & 7
            sew = 8 << min(sew_code, 3) if sew_code <= 3 else 128
            avl_mode = "imm" if is_ivli else "vlmax"
            vl_imm = vs1 if is_ivli else 0
            continue
        if opcode == 0x57 and f3 in (1, 5):
            assert f3 == 1 and f6 == 0x12, (
                f"Unexpected non-conversion vector FP op in vector_zvfhmin.S: 0x{word:08x}"
            )
            assert vs1 in {10, 11, 12, 16, 17, 20, 22, 23}, (
                f"Zvfh-only conversion subopcode {vs1} found in vector_zvfhmin.S"
            )
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                if "m8" in block:
                    traps_seen.add(f"m8_{vs1}")
                elif "FP8" in block:
                    traps_seen.add(f"e8_{vs1}")
                elif "EEW 128" in block:
                    traps_seen.add(f"e64_{vs1}")
                elif "misaligned" in block:
                    traps_seen.add(f"misaligned_{vs1}")
                elif "vd==v0" in block:
                    traps_seen.add(f"v0_vd_{vs1}")
                elif "vs2==v0" in block:
                    traps_seen.add(f"v0_vs2_{vs1}")
                elif "fractional overlap" in block:
                    traps_seen.add("overlap_frac")
                elif "overlap" in block:
                    traps_seen.add(f"overlap_{vs1}")
                elif "frm=5" in block:
                    traps_seen.add("frm5")
                elif "vill" in block:
                    traps_seen.add(f"vill_{vs1}")
                continue
            assert re.search(r"(?m)^\.assert trap == 0\b", block)
            retired_subs.add((sew, vs1))
            if vs1 == 20 and sew == 16 and avl_mode == "imm" and vl_imm > 0:
                frm_modes_vfncvt.add(frm)
            if vm == 0:
                masked_subs.add(vs1)
                policies_seen.add(vtype & 0xC0)
            if avl_mode == "vlmax" and vs1 in (12, 20):
                vlmax_lmuls.add(lmul)
            if avl_mode == "imm" and vl_imm == 0:
                vl0_subs.add(vs1)

    assert retired_subs == {
        (16, 10),
        (16, 11),
        (16, 12),
        (16, 16),
        (16, 17),
        (16, 20),
        (16, 22),
        (16, 23),
    }
    assert frm_modes_vfncvt == {0, 1, 2, 3, 4}
    assert frm_readbacks == {0, 1, 2, 3, 4}
    assert masked_subs == {12, 20}
    assert policies_seen == {0x00, 0xC0}
    assert vlmax_lmuls == {6, 7, 0, 1, 2}  # mf4, mf2, m1, m2, m4
    assert vl0_subs == {12, 20}
    assert traps_seen == {
        "m8_12",
        "m8_20",
        "e8_12",
        "e8_20",
        "e64_12",
        "e64_20",
        "misaligned_12",
        "misaligned_20",
        "v0_vd_12",
        "v0_vd_20",
        "v0_vs2_12",
        "v0_vs2_20",
        "overlap_12",
        "overlap_20",
        "overlap_frac",
        "frm5",
        "vill_12",
        "vill_20",
    }
    assert ctrl_orders == [30]

    zvbb_trace = ext_dir / "vector_zvbb.S"
    assert (
        zvbb_trace.read_bytes()
        == (VERIF_DIR / "testrig" / "vector_zvbb.S").read_bytes()
    )
    zvbb_lines = zvbb_trace.read_text().splitlines()
    assert sum(line.startswith(".4byte ") for line in zvbb_lines) == 1260
    assert sum(line.startswith(".assert ") for line in zvbb_lines) == 808

    zvbb_blocks = TRACE_WORD.split(zvbb_trace.read_text())[1:]
    zvbb_slots_by_sew: set[tuple[int, int, int, int]] = set()
    zvbb_masked_slots: set[tuple[int, int]] = set()
    zvbb_policies: set[int] = set()
    zvbb_vl0: set[int] = set()
    zvbb_vlmax_lmuls: set[int] = set()
    zvbb_traps = 0
    zvbb_ctrl_orders: list[int] = []
    sew = 8
    lmul = 0
    vtype = 0
    avl_mode = ""
    vl_imm = 0
    for idx, block in enumerate(zvbb_blocks):
        word = int(block.split()[1], 0)
        opcode = word & 0x7F
        f3 = (word >> 12) & 7
        f6 = (word >> 26) & 0x3F
        vm = (word >> 25) & 1
        vs1 = (word >> 15) & 0x1F
        if word == 0x4220_2557:
            zvbb_ctrl_orders.append(idx)
        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            assert csr != 0x301, "vector_zvbb.S must not access misa"
            assert csr != 0x008, "vector_zvbb.S must not write vstart"
        if opcode == 0x57 and f3 == 7:
            is_ivli = (word >> 30) == 0b11
            vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
            sew_code = (vtype >> 3) & 7
            lmul = vtype & 7
            sew = 8 << min(sew_code, 3) if sew_code <= 3 else 128
            avl_mode = "imm" if is_ivli else "vlmax"
            vl_imm = vs1 if is_ivli else 0
            continue
        if opcode != 0x57:
            continue
        is_zvbb = (
            (f6 == 0x01 and f3 in (0, 4))
            or (f6 == 0x12 and f3 == 2 and vs1 in (8, 9, 10, 12, 13, 14))
            or (f6 in (0x14, 0x15) and f3 in (0, 3, 4))
            or (f6 == 0x35 and f3 in (0, 3, 4))
        )
        if not is_zvbb:
            continue
        if re.search(r"(?m)^\.assert trap == 1\b", block):
            zvbb_traps += 1
            continue
        assert re.search(r"(?m)^\.assert trap == 0\b", block)
        slot_vs1 = vs1 if (f6 == 0x12 and f3 == 2) else -1
        zvbb_slots_by_sew.add((sew, f6, f3, slot_vs1))
        if vm == 0:
            zvbb_masked_slots.add((f6, f3))
            zvbb_policies.add(vtype & 0xC0)
        if avl_mode == "imm" and vl_imm == 0:
            zvbb_vl0.add(f6)
        if avl_mode == "vlmax":
            zvbb_vlmax_lmuls.add(lmul)

    expected_single = {
        (0x01, 0, -1),
        (0x01, 4, -1),
        (0x12, 2, 8),
        (0x12, 2, 9),
        (0x12, 2, 10),
        (0x12, 2, 12),
        (0x12, 2, 13),
        (0x12, 2, 14),
        (0x14, 0, -1),
        (0x14, 3, -1),
        (0x14, 4, -1),
        (0x15, 0, -1),
        (0x15, 3, -1),
        (0x15, 4, -1),
    }
    expected_wsll = {(0x35, 0, -1), (0x35, 3, -1), (0x35, 4, -1)}
    expected_all = {(s, *slot) for s in (8, 16, 32, 64) for slot in expected_single} | {
        (s, *slot) for s in (8, 16, 32) for slot in expected_wsll
    }
    assert zvbb_slots_by_sew == expected_all
    assert {(0x01, 0), (0x12, 2), (0x35, 0)} <= zvbb_masked_slots
    assert zvbb_policies == {0x00, 0xC0}
    assert {0x01, 0x12, 0x15, 0x35} <= zvbb_vl0
    assert zvbb_vlmax_lmuls == {5, 6, 7, 0, 1, 2, 3}  # mf8..m8
    assert zvbb_traps == 20
    assert zvbb_ctrl_orders == [24]

    # Zvbc + Zvkned + Zvkg trace
    crypto_trace = ext_dir / "vector_zvbc_zvkned_zvkg.S"
    assert (
        crypto_trace.read_bytes()
        == (VERIF_DIR / "testrig" / "vector_zvbc_zvkned_zvkg.S").read_bytes()
    )
    c_lines = crypto_trace.read_text().splitlines()
    assert sum(line.startswith(".4byte ") for line in c_lines) == 1370
    assert sum(line.startswith(".assert ") for line in c_lines) == 553
    c_blocks = TRACE_WORD.split(crypto_trace.read_text())[1:]
    zvbc_retired: set[tuple[int, int, int]] = set()
    opve_retired: set[tuple[int, int, int]] = set()
    zvbc_masked = 0
    c_traps = 0
    c_ctrl_orders: list[int] = []
    sew = 8
    for idx, block in enumerate(c_blocks):
        word = int(block.split()[1], 0)
        opcode = word & 0x7F
        f3 = (word >> 12) & 7
        f6 = (word >> 26) & 0x3F
        vm = (word >> 25) & 1
        vs1 = (word >> 15) & 0x1F
        if word == 0x4230_2557:
            c_ctrl_orders.append(idx)
        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301
        if opcode == 0x57 and f3 == 7:
            is_ivli = (word >> 30) == 0b11
            vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
            sew_code = (vtype >> 3) & 7
            sew = 8 << min(sew_code, 3) if sew_code <= 3 else 128
            continue
        if opcode == 0x57 and f6 in (0x0C, 0x0D) and f3 in (2, 6):
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                c_traps += 1
            elif re.search(r"(?m)^\.assert trap == 0\b", block):
                zvbc_retired.add((sew, f6, f3))
                if vm == 0:
                    zvbc_masked += 1
        elif opcode == 0x77 and f3 == 2:
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                c_traps += 1
            elif re.search(r"(?m)^\.assert trap == 0\b", block):
                sub = vs1 if f6 in (0x28, 0x29) else -1
                opve_retired.add((sew, f6, sub))
    assert zvbc_retired == {
        (64, 0x0C, 2),
        (64, 0x0C, 6),
        (64, 0x0D, 2),
        (64, 0x0D, 6),
    }
    assert zvbc_masked >= 2
    assert opve_retired == {
        (32, 0x28, 0),
        (32, 0x28, 1),
        (32, 0x28, 2),
        (32, 0x28, 3),
        (32, 0x29, 0),
        (32, 0x29, 1),
        (32, 0x29, 2),
        (32, 0x29, 3),
        (32, 0x29, 7),
        (32, 0x22, -1),
        (32, 0x2A, -1),
        (32, 0x28, 17),
        (32, 0x2C, -1),
    }
    assert c_traps >= 70
    assert c_ctrl_orders == [36]

    # Zvknhb SHA-2 trace
    sha_trace = ext_dir / "vector_zvknhb.S"
    assert (
        sha_trace.read_bytes()
        == (VERIF_DIR / "testrig" / "vector_zvknhb.S").read_bytes()
    )
    s_lines = sha_trace.read_text().splitlines()
    assert sum(line.startswith(".4byte ") for line in s_lines) == 1158
    assert sum(line.startswith(".assert ") for line in s_lines) == 266
    s_blocks = TRACE_WORD.split(sha_trace.read_text())[1:]
    sha_retired: set[tuple[int, int]] = set()
    s_traps = 0
    s_ctrl_orders: list[int] = []
    sew = 8
    for idx, block in enumerate(s_blocks):
        word = int(block.split()[1], 0)
        opcode = word & 0x7F
        f3 = (word >> 12) & 7
        f6 = (word >> 26) & 0x3F
        if word == 0x4240_2557:
            s_ctrl_orders.append(idx)
        if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
            assert ((word >> 20) & 0xFFF) != 0x301
        if opcode == 0x57 and f3 == 7:
            is_ivli = (word >> 30) == 0b11
            vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
            sew_code = (vtype >> 3) & 7
            sew = 8 << min(sew_code, 3) if sew_code <= 3 else 128
            continue
        if opcode == 0x77 and f3 == 2 and f6 in (0x2D, 0x2E, 0x2F):
            if re.search(r"(?m)^\.assert trap == 1\b", block):
                s_traps += 1
            elif re.search(r"(?m)^\.assert trap == 0\b", block):
                sha_retired.add((sew, f6))
    assert sha_retired == {
        (32, 0x2D),
        (32, 0x2E),
        (32, 0x2F),
        (64, 0x2D),
        (64, 0x2E),
        (64, 0x2F),
    }
    assert s_traps >= 60
    assert s_ctrl_orders == [56]

    # Zvfh single-width arith/FMA (29 modes) and cmp/misc/red (33 modes) = 62 modes at SEW=16
    def _scan_zvfh(
        trace_path: Path, ctrl_word: int
    ) -> tuple[
        set[tuple[int, int, int, int]],
        dict[tuple[int, int, int, int], set[int]],
        set[int],
        int,
        list[int],
    ]:
        blocks = TRACE_WORD.split(trace_path.read_text())[1:]
        modes: set[tuple[int, int, int, int]] = set()
        frm_by_mode: dict[tuple[int, int, int, int], set[int]] = {}
        frm_rb: set[int] = set()
        traps = 0
        ctrls: list[int] = []
        sew = 8
        frm = 0
        frm_verified = False
        for idx, block in enumerate(blocks):
            word = int(block.split()[1], 0)
            opcode = word & 0x7F
            f3 = (word >> 12) & 7
            f6 = (word >> 26) & 0x3F
            vm = (word >> 25) & 1
            vs1 = (word >> 15) & 0x1F
            if word == ctrl_word:
                ctrls.append(idx)
            if opcode == 0x73 and f3 in (1, 2, 3, 5, 6, 7):
                csr = (word >> 20) & 0xFFF
                assert csr != 0x301 and csr != 0x008
                if csr == 0x003 and f3 == 5:
                    frm = ((word >> 15) & 0x1F) >> 5
                    frm_verified = True
                elif csr == 0x002 and f3 == 5:
                    frm = (word >> 15) & 7
                    frm_verified = False
                elif csr == 0x002 and f3 == 2:
                    m_rd = re.search(r"rd_wdata == 0x([0-9a-f]+)", block)
                    if m_rd:
                        got_frm = int(m_rd.group(1), 16)
                        assert got_frm == frm
                        frm_rb.add(got_frm)
                        frm_verified = True
            if opcode == 0x57 and f3 == 7:
                is_ivli = (word >> 30) == 0b11
                vtype = ((word >> 20) & 0x3FF) if is_ivli else ((word >> 20) & 0x7FF)
                sew_code = (vtype >> 3) & 7
                sew = 8 << min(sew_code, 3) if sew_code <= 3 else 128
                continue
            if opcode == 0x57 and f3 in (1, 5):
                if re.search(r"(?m)^\.assert trap == 1\b", block):
                    traps += 1
                    continue
                sub = vs1 if f6 in (0x12, 0x13) else (vm if f6 == 0x17 else -1)
                mode = (sew, f6, f3, sub)
                modes.add(mode)
                if frm_verified:
                    frm_by_mode.setdefault(mode, set()).add(frm)
        return modes, frm_by_mode, frm_rb, traps, ctrls

    arith_trace = ext_dir / "vector_zvfh_arith_fma.S"
    assert (
        sum(line.startswith(".4byte ") for line in arith_trace.read_text().splitlines())
        == 2138
    )
    assert (
        sum(
            line.startswith(".assert ") for line in arith_trace.read_text().splitlines()
        )
        == 1783
    )
    a_modes, a_frm_by_mode, a_frm, a_traps, a_ctrls = _scan_zvfh(
        arith_trace, 0x4250_2557
    )
    assert len(a_modes) == 29 and all(s == 16 for s, _, _, _ in a_modes)
    for mode in a_modes:
        assert a_frm_by_mode[mode] == {0, 1, 2, 3, 4}, (mode, a_frm_by_mode.get(mode))
    assert a_frm == {0, 1, 2, 3, 4}
    assert a_traps >= 8
    assert a_ctrls == [25]

    misc_trace = ext_dir / "vector_zvfh_cmp_misc_red.S"
    assert (
        sum(line.startswith(".4byte ") for line in misc_trace.read_text().splitlines())
        == 698
    )
    assert (
        sum(line.startswith(".assert ") for line in misc_trace.read_text().splitlines())
        == 353
    )
    m_modes, m_frm_by_mode, m_frm, m_traps, m_ctrls = _scan_zvfh(
        misc_trace, 0x4260_2557
    )
    assert len(m_modes) == 33 and all(s == 16 for s, _, _, _ in m_modes)
    for f6 in (0x01, 0x03, 0x31, 0x33):
        assert m_frm_by_mode[(16, f6, 1, -1)] == {0, 1, 2, 3, 4}, hex(f6)
    assert m_frm == {0, 1, 2, 3, 4}
    assert m_traps >= 6
    assert m_ctrls == [39]
    assert a_modes.isdisjoint(m_modes) and len(a_modes | m_modes) == 62

    # Zvfh widening (18 modes at e16) and conversions (13 at e16 + 6 at e8 = 19 modes) -> 99 Zvfh + 2 Zvfhmin = 101 FP16 modes!
    widen_trace = ext_dir / "vector_zvfh_widen.S"
    assert (
        sum(line.startswith(".4byte ") for line in widen_trace.read_text().splitlines())
        == 1318
    )
    assert (
        sum(
            line.startswith(".assert ") for line in widen_trace.read_text().splitlines()
        )
        == 954
    )
    w_modes, w_frm_by_mode, w_frm, w_traps, w_ctrls = _scan_zvfh(
        widen_trace, 0x4270_2557
    )
    assert len(w_modes) == 18 and all(s == 16 for s, _, _, _ in w_modes)
    for mode in w_modes:
        if mode[1] != 0x38:  # vfwmul.vv/.vf are exact in f32
            assert w_frm_by_mode[mode] == {0, 1, 2, 3, 4}, (
                mode,
                w_frm_by_mode.get(mode),
            )
    assert w_frm == {0, 1, 2, 3, 4}
    assert w_traps >= 9
    assert w_ctrls == [26]

    cvt_trace = ext_dir / "vector_zvfh_cvt.S"
    assert (
        sum(line.startswith(".4byte ") for line in cvt_trace.read_text().splitlines())
        == 1212
    )
    assert (
        sum(line.startswith(".assert ") for line in cvt_trace.read_text().splitlines())
        == 1060
    )
    cv_modes, cv_frm_by_mode, cv_frm, cv_traps, cv_ctrls = _scan_zvfh(
        cvt_trace, 0x4280_2557
    )
    cv_e16 = {m for m in cv_modes if m[0] == 16}
    cv_e8 = {m for m in cv_modes if m[0] == 8}
    assert len(cv_e16) == 13 and len(cv_e8) == 6
    assert (16, 0x12, 1, 21) in cv_e16  # vfncvt.rod.f.f.w
    for mode in cv_modes:
        sew_m, _, _, sub_m = mode
        if (sew_m == 16 and sub_m in {0, 1, 2, 3, 8, 9, 18, 19}) or (
            sew_m == 8 and sub_m in {16, 17}
        ):
            assert cv_frm_by_mode[mode] == {0, 1, 2, 3, 4}, (
                mode,
                cv_frm_by_mode.get(mode),
            )
    assert cv_frm == {0, 1, 2, 3, 4}
    assert cv_traps >= 12
    assert cv_ctrls == [27]
    all_zvfh = a_modes | m_modes | w_modes | cv_modes
    assert len(all_zvfh) == 99
    zvfhmin_modes = {(16, 0x12, 1, 12), (16, 0x12, 1, 20)}
    assert all_zvfh.isdisjoint(zvfhmin_modes) and len(all_zvfh | zvfhmin_modes) == 101


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_vector_ext_two_sail_agree(tmp_path: Path, vlen: int) -> None:
    """Two Sail instances agree on all vector extension traces at each VLEN."""
    traces = tmp_path / "ext"
    traces.mkdir()
    for trace in test_testrig.VECTOR_EXT_TRACES:
        shutil.copyfile(trace, traces / trace.name)
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )


def test_zvfhmin_runs_without_zvfh(tmp_path: Path) -> None:
    """vector_zvfhmin.S passes on Sail with Zvfhmin enabled and Zvfh explicitly disabled."""
    sail = shutil.which("sail_riscv_sim")
    engine = shutil.which("QCVEngine")
    if sail is None or engine is None:
        pytest.skip("sail_riscv_sim or QCVEngine is not installed (frost image)")
    traces = tmp_path / "zvfhmin_only"
    traces.mkdir()
    src = VERIF_DIR / "testrig" / "vector_zvfhmin.S"
    shutil.copyfile(src, traces / src.name)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_path = test_testrig.write_sail_config(30, cfg_dir, vlen=128)
    cfg_data = json.loads(cfg_path.read_text())
    cfg_data["extensions"]["Zvfhmin"] = {"supported": True}
    cfg_data["extensions"]["Zvfh"] = {"supported": False}
    cfg_path.write_text(json.dumps(cfg_data, indent=2) + "\n")
    port_a, port_b = test_testrig.free_ports()
    procs = [
        subprocess.Popen(
            [
                sail,
                "--config-override",
                str(cfg_path),
                "--disable-trap-loop-detection",
                "--rvfi-dii",
                str(port),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for port in (port_a, port_b)
    ]
    try:
        for proc, port in zip(procs, (port_a, port_b), strict=True):
            test_testrig.wait_for_sail_listener(proc, port)
        result = subprocess.run(
            [
                engine,
                "-a",
                str(port_a),
                "-b",
                str(port_b),
                "-r",
                vector.ARCHITECTURE,
                "-d",
                str(traces),
                "-v",
                "1",
                "-S",
                "--no-save",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert result.returncode == 0 and "No Failure" in result.stdout, (
            result.stdout[-2000:] + result.stderr[-2000:]
        )
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_vector_vstart_resume_two_sail_agree(tmp_path: Path, vlen: int) -> None:
    """Two Sail instances agree on vector_vstart_resume.S at each VLEN."""
    traces = tmp_path / "vstart"
    traces.mkdir()
    src = VERIF_DIR / "testrig" / "vector_vstart_resume.S"
    (traces / src.name).write_bytes(src.read_bytes())
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )


@pytest.mark.parametrize(
    "trace_name",
    (
        "vector_uncached.S",
        "vector_scalar_nc_io_order.S",
        "vector_prepare_pte_order.S",
        "vector_page_reuse.S",
        "vector_posted_order.S",
    ),
)
def test_vector_uncached_words_match_assembler(tmp_path: Path, trace_name: str) -> None:
    """The instruction comments and encoded words agree with the assembler."""
    gcc = shutil.which("riscv64-linux-gcc")
    objdump = shutil.which("riscv64-linux-objdump")
    if gcc is None or objdump is None:
        pytest.skip("riscv64-linux-gcc is not installed (it is in the frost image)")
    entries = []
    for line in (VERIF_DIR / "testrig" / trace_name).read_text().splitlines():
        match = WORD.match(line)
        if match:
            entries.append((int(match.group(1), 16), match.group(2)))
    source = tmp_path / "uncached.S"
    source.write_text("\n".join(text.split("  #")[0] for _, text in entries) + "\n")
    obj = tmp_path / "uncached.o"
    subprocess.run(
        [
            gcc,
            "-march=rv64imafdv_zicsr",
            "-mabi=lp64d",
            "-c",
            str(source),
            "-o",
            str(obj),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    raw = subprocess.run(
        [objdump, "-d", str(obj)], check=True, capture_output=True, text=True
    ).stdout
    words = [
        int(match.group(1), 16)
        for match in re.finditer(r"^\s+[0-9a-f]+:\s+([0-9a-f]{8})\s", raw, re.MULTILINE)
    ]
    assert words == [word for word, _ in entries]


@pytest.mark.parametrize("vlen", vector.VECTOR_LENGTHS)
def test_vector_uncached_two_sail_agree(tmp_path: Path, vlen: int) -> None:
    """Two Sail instances agree on vector_uncached.S at each VLEN."""
    traces = tmp_path / "uncached"
    traces.mkdir()
    src = VERIF_DIR / "testrig" / "vector_uncached.S"
    (traces / src.name).write_bytes(src.read_bytes())
    result = _compare_two_sail(tmp_path, traces, vlen, vlen)
    assert result.returncode == 0 and "No Failure" in result.stdout, (
        result.stdout[-2000:] + result.stderr[-2000:]
    )


def test_readout_sees_every_register_and_vxsat() -> None:
    """The read-out reads v31 and vxsat as well as the other registers."""
    lines = vector.trace(random.Random(5), 128, 3)
    tail = lines[len(lines) - 1 - lines[::-1].index(".noshrink") :]
    text = "\n".join(tail)
    assert "vmv.x.s a3, v31" in text and "csr" in text and "vxsat" in text


@pytest.mark.parametrize("mutation", ("fence", "missing_vector_byte"))
def test_nc_io_order_readback_rejects_masked_hazard(
    tmp_path: Path, mutation: str
) -> None:
    """An intervening fence or omitted vector readback invalidates the trace."""
    trace = tmp_path / "vector_scalar_nc_io_order.S"
    text = (VERIF_DIR / "testrig" / trace.name).read_text()
    if mutation == "fence":
        marker = '.assert trap == 0 "cached vector store before NC load retires"'
        text = text.replace(marker, marker + "\n.4byte 0x0ff0000f  # fence", 1)
    else:
        text = text.replace(
            ".4byte 0x00c46503  # lwu x10, 12(x8)",
            ".4byte 0x00846503  # lwu x10, 8(x8)",
            1,
        )
    trace.write_text(text)
    with pytest.raises(AssertionError):
        _check_vector_store_readbacks([trace])


@pytest.mark.parametrize("mutation", ("fence", "missing_pte_readback"))
def test_prepare_pte_order_readback_rejects_masked_hazard(
    tmp_path: Path, mutation: str
) -> None:
    """A fence or missing full PTE readback invalidates the ordering trace."""
    trace = tmp_path / "vector_prepare_pte_order.S"
    text = (VERIF_DIR / "testrig" / trace.name).read_text()
    if mutation == "fence":
        marker = '.assert trap == 0 "vector PTE store retires"'
        text = text.replace(marker, marker + "\n.4byte 0x0ff0000f  # fence", 1)
    else:
        text = text.replace(
            ".4byte 0x00043503  # ld x10, 0(x8)",
            ".4byte 0x00042503  # lw x10, 0(x8)",
            1,
        )
    trace.write_text(text)
    with pytest.raises(AssertionError):
        _check_vector_store_readbacks([trace])
