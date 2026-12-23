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

"""Generate self-checking fixed-point/divide corner programs with Spike results.

The data explicitly includes min*min, min/-1, division by zero, rounding ties
and maximum shifts. The two geometries are e64,m1 and e8,mf8, with masked and
unmasked operations. Narrowing clips use e32,m1 with 64-bit sources and
e8,mf8 with 16-bit sources. Expected register bytes and vxsat
come from the riscv-vector-tests patcher and merger, never a Python result
model. Heterogeneous lanes also check active-only saturation and sticky vxsat
against literal values before the recording point.
Run in the frost image. By default all 80 programs are prepared.
Use --test with exact file stems to select a subset, for example
--test vasub_vv_wide vasub_vv_fractional. Add --rtl to run the resulting
DDR p images after cleaning tests/ and setting FROST_VERILATOR_EXTRA_ARGS
to -GVECTOR=1 -GVLEN=<width> for the requested --vlen. Use a separate
--work-dir per width and selection. With --rtl --resume, --negative-control
reruns the first program with one flipped expected bit.

The integer_corners workflow dispatch uses --ci-matrix to select separate
averaging-subtract, signed-clip, unsigned-saturation and multiply-shift
shards for test-rvv. Each shard builds its own model and runs its selected
programs followed by the control. Fast Python checks the control here and
the matrix and references in test_riscv_vector_tests.py. Select both
with pytest tests/test_{riscv_vector_tests,vector_integer_corners}.py -k integer_corner.
"""

import argparse
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

# Matrix selection runs on the Actions host before the image is built.
FORMS = (
    Path(__file__).resolve().parents[1] / "hw/sim/vector_reference/integer_forms.json"
)
FIXED = re.compile(
    r"^v(aadd|aaddu|asub|asubu|sadd|saddu|ssub|ssubu|smul|ssrl|ssra|nclip|nclipu)\."
)
DIVIDE = re.compile(r"^v(div|divu|rem|remu)\.")
VLENS = (128, 256, 512)
CI_SHARDS = {
    "averaging-subtract": [
        "vasub_vv_wide",
        "vasub_vv_fractional",
        "vasub_vx_wide",
        "vasub_vx_fractional",
        "vasubu_vv_wide",
        "vasubu_vv_fractional",
        "vasubu_vx_wide",
        "vasubu_vx_fractional",
    ],
    "signed-clip": [
        "vnclip_wi_wide",
        "vnclip_wi_fractional",
        "vnclip_wv_wide",
        "vnclip_wv_fractional",
        "vnclip_wx_wide",
        "vnclip_wx_fractional",
    ],
    "unsigned-saturation": [
        "vsaddu_vi_wide",
        "vsaddu_vi_fractional",
        "vsaddu_vv_wide",
        "vsaddu_vv_fractional",
        "vsaddu_vx_wide",
        "vsaddu_vx_fractional",
        "vssubu_vv_wide",
        "vssubu_vv_fractional",
        "vssubu_vx_wide",
        "vssubu_vx_fractional",
    ],
    "multiply-shift": [
        "vsmul_vv_wide",
        "vsmul_vv_fractional",
        "vsmul_vx_wide",
        "vsmul_vx_fractional",
        "vssra_vi_wide",
        "vssra_vi_fractional",
        "vssra_vv_wide",
        "vssra_vv_fractional",
        "vssra_vx_wide",
        "vssra_vx_fractional",
    ],
}


def programs(tests: list[str] | None = None) -> dict[str, tuple[str, bool]]:
    """Resolve exact stems before building any Spike inputs."""
    available = {}
    for form in json.loads(FORMS.read_text()):
        if FIXED.match(form) or DIVIDE.match(form):
            for fractional in (False, True):
                suffix = "_fractional" if fractional else "_wide"
                name = form.replace(".", "_") + suffix
                if name in available:
                    raise ValueError(f"duplicate generated program {name}")
                available[name] = (form, fractional)
    if tests is None:
        return available
    if not tests or len(tests) != len(set(tests)):
        raise ValueError("empty or duplicate corner selection")
    unknown = set(tests) - available.keys()
    if unknown:
        raise ValueError(f"unknown corner programs: {sorted(unknown)}")
    return {name: available[name] for name in tests}


def ci_matrix() -> list[dict[str, object]]:
    """Schedule each selected program once at each width."""
    programs([name for names in CI_SHARDS.values() for name in names])
    return [
        {
            "vlen": vlen,
            "mode": "corners",
            "part": shard,
            "tests": " ".join(names),
            "step_minutes": 60,
            "job_minutes": 112,
        }
        for vlen in reversed(VLENS)
        for shard, names in CI_SHARDS.items()
    ]


def source(form: str, vlen: int, fractional: bool) -> tuple[str, dict[str, object]]:
    """Emit operands and reference-recording points for one form and geometry."""
    narrow = form.startswith("vnclip")
    sew = 8 if fractional else (32 if narrow else 64)
    aw = sew * (2 if narrow else 1)
    lmul = "mf8" if fractional else "m1"
    aw_mask = (1 << aw) - 1
    mask = (1 << sew) - 1
    minimum = 1 << (aw - 1)
    pairs = [
        (minimum, 1 << (sew - 1)),
        (minimum, mask),
        (aw_mask, 0),
        (aw_mask, sew - 1),
        (3, 1),
        (1, 1),
        (0, 1),
        ((1 << (sew - 1)) - 1, 1),
        (0, mask),
        (minimum, 1),
        ((1 << sew) - 1, 1),
        ((1 << sew) + 1, 1),
    ]
    lines = [
        '#include "riscv_test.h"',
        '#include "test_macros.h"',
        "RVTEST_RV64UVX",
        "RVTEST_CODE_BEGIN",
        "vsetvli t0, x0, e8,m1,tu,mu",
    ]
    data = [".balign 64", "resultdata:", f".zero {vlen // 8}"]
    count = 0
    encoded = []
    mixed = []
    rounds = range(4) if FIXED.match(form) else range(1)
    for rounding in rounds:
        for masked in (False, True):
            for a, b in pairs:
                label = f"case_{count}"
                # Whole-register setup is independent of the tested LMUL/SEW.
                for reg, values, width, registers in (
                    (8, [a & aw_mask], aw, 2 if narrow and not fractional else 1),
                    (16, [b & mask], sew, 1),
                    (24, [0xA5], 8, 1),
                    (0, [0x55], 8, 1),
                ):
                    data += [".balign 64", f"{label}_{reg}:"]
                    raw = int(values[0]).to_bytes(width // 8, "little")
                    raw *= (registers * vlen // 8) // len(raw)
                    data.append(".byte " + ",".join(str(byte) for byte in raw))
                    lines += [
                        f"la a0, {label}_{reg}",
                        f"vl{registers}re8.v v{reg}, (a0)",
                    ]
                lines += [
                    f"csrwi vxrm, {rounding}",
                    "csrwi vxsat, 0",
                    f"vsetvli t0, x0, e{sew},{lmul},tu,mu",
                ]
                suffix = form.rsplit(".", 1)[1]
                if suffix.endswith("v"):
                    operand = "v16"
                elif suffix.endswith("x"):
                    lines.append(f"li a3, 0x{b & mask:x}")
                    operand = "a3"
                else:
                    immediate = b & 31
                    if not form.startswith(("vssr", "vnclip")) and immediate >= 16:
                        immediate -= 32
                    operand = str(immediate)
                if not rounding and not masked:
                    effective = b & mask
                    if suffix.endswith("i"):
                        effective = int(operand) & mask
                    encoded.append(
                        {
                            "vs2": a & aw_mask,
                            "operand": operand,
                            "value": effective,
                            "shift": effective % aw
                            if form.startswith(("vssr", "vnclip"))
                            else None,
                        }
                    )
                lines += [
                    f"{form} v24, v8, {operand}" + (", v0.t" if masked else ""),
                    "la a0, resultdata",
                    "vs1r.v v24, (a0)",
                    # Patcher records one whole destination register plus vxsat.
                    ".word 0x003c000b",
                ]
                count += 1
    # At least two lanes even at VLEN=128, e8,mf8. Only lane 1 can
    # saturate. For division both quotients and remainders differ by lane.
    if form == "vsadd.vv" or DIVIDE.match(form):
        saturating = form == "vsadd.vv"
        lanes = [(2, 1), (mask >> 1, 1)] if saturating else [(17, 3), (10, 3)]
        scenarios = (
            [
                (0x55, 2, 0, 0),
                (0xAA, 2, 0, 1),
                (0xFF, 1, 0, 0),
                (0x55, 2, 1, 1),
                (0xFF, 1, 1, 1),
            ]
            if saturating
            else [(0xFF, 2, 0, 0)]
        )
        for bits, avl, initial, expected in scenarios:
            label = f"case_{count}"
            for reg, payload in (
                (8, b"".join(a.to_bytes(sew // 8, "little") for a, _ in lanes)),
                (16, b"".join(b.to_bytes(sew // 8, "little") for _, b in lanes)),
                (24, bytes([0xA5]) * (vlen // 8)),
                (0, bytes([bits])),
            ):
                raw = payload.ljust(vlen // 8, b"\0")
                data += [
                    ".balign 64",
                    f"{label}_{reg}:",
                    ".byte " + ",".join(map(str, raw)),
                ]
                lines += [f"la a0, {label}_{reg}", f"vl1re8.v v{reg}, (a0)"]
            operand = "v16" if form.endswith("v") else "a3"
            lines += [
                "li a3, 3",
                f"csrwi vxsat, {initial}",
                f"vsetivli t0, {avl}, e{sew},{lmul},tu,mu",
                f"{form} v24, v8, {operand}, v0.t",
                "csrr t1, vxsat",
                f"li t2, {expected}",
                "beq t1, t2, 1f",
                f"li TESTNUM, {count + 1}",
                "j fail",
                "1:",
                "la a0, resultdata",
                "vs1r.v v24, (a0)",
                ".word 0x003c000b",
            ]
            mixed.append(
                {
                    "lanes": lanes,
                    "mask_byte": bits,
                    "vl": avl,
                    "vxsat_in": initial,
                    "vxsat_out": expected,
                }
            )
            count += 1
    lines += [
        "li TESTNUM, 1",
        "TEST_PASSFAIL",
        "RVTEST_CODE_END",
        ".data",
        "RVTEST_DATA_BEGIN",
        *data,
        "RVTEST_DATA_END",
    ]
    return "\n".join(lines) + "\n", {
        "form": form,
        "sew": sew,
        "source_eew": aw,
        "lmul": lmul,
        "cases": count,
        "rounding_modes": list(rounds),
        "masked_and_unmasked": True,
        "operand_pairs": pairs,
        "encoded_operands": encoded,
        "mixed_cases": mixed,
    }


def check_rounding_results(
    path: Path, form: str, vlen: int, geometry: str, operand: str
) -> None:
    """Require 12 complete Spike comparisons per rounding and mask combination."""
    check = r"\s*TEST_CASE\(\d+, t0, 0x[0-9a-fA-F]+, "
    word = check + r"ld t0, 0\(a0\); addi a0, a0, 8\)"
    block = (
        r"csrwi vxrm, ([0-3])\ncsrwi vxsat, 0\n"
        rf"vsetvli t0, x0, {geometry},tu,mu\n"
        r"(?:li a3, 0x[0-9a-f]+\n)?"
        rf"{re.escape(form)} v24, v8, {operand}(, v0\.t)?\n"
        r"la a0, resultdata\nvs1r\.v v24, \(a0\)\n"
        rf"(?:{word}){{{vlen // 64}}}{check}csrr t0, vxsat\)"
    )
    text = path.read_text()
    observed = Counter(re.findall(block, text))
    expected = {(str(rm), mask): 12 for rm in range(4) for mask in ("", ", v0.t")}
    if observed != expected or text.count("TEST_CASE(") != 96 * (vlen // 64 + 1):
        raise ValueError(
            f"{path.stem}: incomplete Spike checks for v24 and vxsat: {observed}"
        )


def check_single_width(path: Path, form: str, fractional: bool, vlen: int) -> None:
    """Require full Spike comparisons for single-width fixed-point operations."""
    geometry = "e8,mf8" if fractional else "e64,m1"
    immediate = r"\d+" if form == "vssra.vi" else r"-?\d+"
    operand = {"i": immediate, "v": "v16", "x": "a3"}[form[-1]]
    check_rounding_results(path, form, vlen, geometry, operand)


def check_signed_clips(path: Path, form: str, fractional: bool, vlen: int) -> None:
    """Require complete Spike checks for a signed narrowing clip program."""
    geometry = "e8,mf8" if fractional else "e32,m1"
    operand = {"i": r"\d+", "v": "v16", "x": "a3"}[form[-1]]
    check_rounding_results(path, form, vlen, geometry, operand)


def prepare(work: Path, vlen: int, tests: list[str] | None = None) -> list[str]:
    """Record reference results and merge them into the corner programs."""
    import test_riscv_vector_tests as suite

    selected = programs(tests)
    work.mkdir(parents=True, exist_ok=True)
    for directory in suite.PIPELINE_DIRECTORIES:
        (work / directory).mkdir(exist_ok=True)
    # The merger walks the entire input directory. Exclude old selections.
    generated = programs()
    for directory, pattern in (
        ("stage1", "*.S"),
        ("stage2", "*.S"),
        ("patch", "*.patch"),
    ):
        for stale in (work / directory).glob(pattern):
            if stale.stem in generated:
                stale.unlink()
    (work / "results.json").unlink(missing_ok=True)
    (work / "manifest.json").unlink(missing_ok=True)
    manifest = []
    for name, (form, fractional) in selected.items():
        text, detail = source(form, vlen, fractional)
        (work / "stage1" / f"{name}.S").write_text(text)
        print(f"Preparing {name}", flush=True)
        error = suite.build_and_patch(work, name, vlen)
        if error:
            raise RuntimeError(f"{name}: {error}")
        manifest.append(
            {"name": name, "vlen": vlen, "spike_isa": suite.spike_isa(vlen), **detail}
        )
    suite.merge_stage2(work)
    for name, (form, fractional) in selected.items():
        path = work / "stage2" / f"{name}.S"
        if form.startswith(
            ("vasub.", "vasubu.", "vsaddu.", "vssubu.", "vsmul.", "vssra.")
        ):
            check_single_width(path, form, fractional, vlen)
        elif form.startswith("vnclip."):
            check_signed_clips(path, form, fractional, vlen)
    (work / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return list(selected)


def check_execution(
    report: Path, output: str, returncode: int, failed_check: int | None = None
) -> int:
    """Require one real run, with only the injected guest failure allowed."""
    cases = ElementTree.parse(report).findall(".//testcase")
    cycles = re.search(r"Run 1 completed after ([1-9]\d*) cycles", output)
    if (
        len(cases) != 1
        or cases[0].get("name") != "test_real_program"
        or cases[0].find("skipped") is not None
        or cases[0].find("error") is not None
        or "Simulation assertions armed after reset" not in output
        or not cycles
    ):
        raise RuntimeError("missing, skipped or incomplete cocotb run")
    failures = cases[0].findall("failure")
    if failed_check is None:
        if (
            returncode
            or failures
            or "<<FAIL>>" in output
            or "Run 1 PASSED: Program printed success marker" not in output
        ):
            raise RuntimeError("missing successful guest verdict")
    else:
        # RVTEST_FAIL encodes TESTNUM in gp before printing the UART marker.
        marker = f"#{(failed_check << 1) | 1:08x} <<FAIL>>"
        if (
            returncode != 2
            or len(failures) != 1
            or failures[0].get("type") != "AssertionError"
            or failures[0].get("message")
            != "Run 1 failed: program printed <<FAIL>> marker"
            or marker not in output
            or "Run 1 PASSED" in output
        ):
            raise RuntimeError(f"negative control requires the guest verdict {marker}")
    return int(cycles[1])


def main() -> None:
    """Build the reference corpus and optionally run each complete RTL program."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vlen", type=int, choices=VLENS, default=256)
    parser.add_argument(
        "--ci-matrix", action="store_true", help="print the opt-in CI matrix and exit"
    )
    parser.add_argument(
        "--test", action="extend", nargs="+", help="exact program stems"
    )
    parser.add_argument(
        "--work-dir", type=Path, default=Path(".pytest_cache/vector_corners")
    )
    parser.add_argument("--rtl", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--negative-control", action="store_true")
    args = parser.parse_args()
    if args.ci_matrix:
        print(json.dumps({"include": ci_matrix()}))
        return
    import test_riscv_vector_tests as suite
    from test_riscv_tests import check_pass_fail, run_simulation

    if args.rtl and args.test:
        flags = os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split()
        for key, value in (("VECTOR", 1), ("VLEN", args.vlen)):
            expected = f"-G{key}={value}"
            if [f for f in flags if f.startswith(f"-G{key}=")] != [expected]:
                parser.error(
                    f"filtered RTL runs require {expected} in FROST_VERILATOR_EXTRA_ARGS"
                )
    work = args.work_dir.resolve()
    if args.resume:
        manifest = json.loads((work / "manifest.json").read_text())
        names = [row["name"] for row in manifest]
        if names != list(programs(args.test)) or any(
            row.get("vlen", None if args.test else args.vlen) != args.vlen
            for row in manifest
        ):
            parser.error("resume requires the same programs and VLEN")
    else:
        names = prepare(work, args.vlen, args.test)
    print(f"Prepared {len(names)} complete programs at VLEN {args.vlen}", flush=True)
    if not args.rtl:
        return
    report = suite.TESTS_DIR / os.environ.get("COCOTB_RESULTS_FILE", "results.xml")
    if args.negative_control:
        path = work / "stage2" / f"{names[0]}.S"
        original = path.read_text()
        match = re.search(
            r"TEST_CASE\((\d+),\s*t0,\s*(0x[0-9a-fA-F]+), ld t0,", original
        )
        assert match, "reference program has no expected register value"
        changed = (
            original[: match.start(2)]
            + hex(int(match.group(2), 16) ^ 1)
            + original[match.end(2) :]
        )
        try:
            path.write_text(changed)
            error = suite.compile_for_frost(path, args.vlen)
            if error:
                raise RuntimeError(error)
            report.unlink(missing_ok=True)
            result = run_simulation(
                os.environ.get("SIM", "verilator"),
                max_cycles=suite.DEFAULT_RTL_MAX_CYCLES,
                coverage_label="vector_corner_negative",
            )
            if result is None:
                raise RuntimeError("negative control timed out")
            output = (result.stdout or "") + (result.stderr or "")
            (work / "negative.log").write_text(output)
            check_execution(report, output, result.returncode, int(match[1]))
            (work / "negative.xml").write_bytes(report.read_bytes())
            status, message = check_pass_fail(result)
            assert status == "FAIL" and "<<FAIL>>" in output, message
            print(
                f"Negative control detected the corrupted expectation in {names[0]} check {match[1]}",
                flush=True,
            )
        finally:
            path.write_text(original)
        return
    results = (
        json.loads((work / "results.json").read_text())
        if args.resume and (work / "results.json").exists()
        else []
    )
    assert all(row["status"] == "PASS" for row in results), (
        "resume requires a passing prefix; retain the failed log and remove its result first"
    )
    assert [row["name"] for row in results] == names[: len(results)]
    for name in names[len(results) :]:
        start = time.monotonic()
        error = suite.compile_for_frost(work / "stage2" / f"{name}.S", args.vlen)
        if error:
            raise RuntimeError(error)
        report.unlink(missing_ok=True)
        result = run_simulation(
            os.environ.get("SIM", "verilator"),
            max_cycles=suite.DEFAULT_RTL_MAX_CYCLES,
            coverage_label=f"vector_corner_{name}",
        )
        if result is None:
            raise RuntimeError(f"{name}: simulation timed out")
        output = (result.stdout or "") + (result.stderr or "")
        (work / f"{name}.rtl.log").write_text(output)
        status, message = check_pass_fail(result)
        cycles = None
        if status == "PASS":
            cycles = check_execution(report, output, result.returncode)
            (work / f"{name}.xml").write_bytes(report.read_bytes())
        elapsed = round(time.monotonic() - start, 3)
        results.append(
            {
                "name": name,
                "vlen": args.vlen,
                "status": status,
                "message": message,
                "cycles": cycles,
                "wall_seconds": elapsed,
            }
        )
        (work / "results.json").write_text(json.dumps(results, indent=2) + "\n")
        print(
            f"{len(results)}/{len(names)} {name}: {status} {elapsed}s {message}",
            flush=True,
        )
        if status != "PASS":
            raise RuntimeError(f"{name}: {message}")


def test_integer_corner_control(tmp_path: Path) -> None:
    """A timeout, skipped run or different failure cannot satisfy the bit flip."""
    import pytest

    report = tmp_path / "results.xml"
    xml = (
        '<testsuite><testcase name="test_real_program">'
        '<failure type="AssertionError" message="Run 1 failed: program printed '
        '&lt;&lt;FAIL&gt;&gt; marker"/></testcase></testsuite>'
    )
    report.write_text(xml)
    log = "Simulation assertions armed after reset\n#00000005 <<FAIL>>\nRun 1 completed after 27 cycles"
    assert check_execution(report, log, 2, 2) == 27
    for status, output in (
        (0, log),
        (137, log),
        (2, log.replace("#00000005", "#00000007")),
    ):
        with pytest.raises(RuntimeError, match="negative control"):
            check_execution(report, output, status, 2)
    report.write_text(xml.replace("program printed", "timeout waiting for"))
    with pytest.raises(RuntimeError, match="negative control"):
        check_execution(report, log, 2, 2)
    report.write_text(xml.replace("<failure ", "<skipped "))
    with pytest.raises(RuntimeError, match="skipped"):
        check_execution(report, log, 2, 2)


if __name__ == "__main__":
    main()
