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

"""Run the vector bring-up programs on Spike, the reference simulator.

The programs in sw/apps/vec_* check the RISC-V vector extension: configuration
and CSRs, loads and stores, string routines, integer and floating-point dot
products, vector cryptography, and bit manipulation. The same sources run on
FROST through sw/common/common.mk and on Spike through
sw/apps/vec_common/spike/Makefile.spike (HTIF console, -DVT_SPIKE). A program
that passes validates its expected values without vector hardware. Source
comments identify restart and reserved-encoding cases checked only on RTL
because the reference simulator does not support them.

The programs in PROGRAMS are each built and run at 128, 256 and 512 bits.
Each 128-bit build also runs at 256 and 512 bits to check that it works at
wider vector lengths. The integer, floating-point and crypto
execution suites and the reserved-memory suite run at their build widths.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from subprocess_workers import bounded_subprocess_workers
from vector_string_shards import STRING_SHARDS

REPO_ROOT = Path(__file__).resolve().parents[1]
APPS_DIR = REPO_ROOT / "sw" / "apps"
SPIKE_MAKEFILE = "../vec_common/spike/Makefile.spike"

PROGRAMS = (
    "vec_smoke",
    "vec_ldst",
    "vec_string",
    "vec_string_sweep",
    "vec_libc",
    "vec_dot_int",
    "vec_dot_fp",
    "vec_f32",
    "vec_crypto",
    "vec_zvbb",
)

# (build VLEN, run VLEN): each length on its own, then the 128-bit build on
# wider hardware.
LENGTH_PAIRS = ((128, 128), (256, 256), (512, 512), (128, 256), (128, 512))

SPIKE_EXTENSIONS = "zicsr_zifencei_zba_zbb_zfa_zfh_zvfh_zvfhmin_zvbb_zvbc_zvkt_zvkg_zvkned_zvknhb_zvksed_zvksh"
# Zvfh left out: vec_dot_fp then builds with -DVT_NO_ZVFH and checks half
# precision through conversions only (Zvfhmin).
ZVFHMIN_EXTENSIONS = "zicsr_zifencei_zba_zbb_zfa_zfhmin_zvfhmin_zvbb_zvbc_zvkt_zvkg_zvkned_zvknhb_zvksed_zvksh"

SPIKE_TIMEOUT_SECONDS = 300

pytestmark = pytest.mark.skipif(
    shutil.which("spike") is None or shutil.which("riscv64-linux-gcc") is None,
    reason="needs spike and riscv64-linux-gcc (the frost image)",
)


def build_program(
    program: str,
    build_vlen: int,
    build_dir: Path,
    extensions: str = SPIKE_EXTENSIONS,
    extra_cflags: str = "",
) -> tuple[Path, str]:
    """Build a Spike ELF into build_dir and return (elf_path, effective_extensions)."""
    if program == "vec_dot_fp" and extensions == SPIKE_EXTENSIONS:
        # Match the scalar half subset in the program's Makefile and keep vector Zvfh.
        extensions = extensions.replace("_zfh_", "_zfhmin_")
    build = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            SPIKE_MAKEFILE,
            f"VLEN={build_vlen}",
            f"BUILD={build_dir}",
            f"EXTS={extensions}",
            f"EXTRA_CFLAGS={extra_cflags}",
        ],
        cwd=APPS_DIR / program,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"{program} did not build:\n{build.stderr[-2000:]}"
    return build_dir / f"sw_vlen{build_vlen}.elf", extensions


def run_elf_on_spike(
    program: str,
    build_vlen: int,
    run_vlen: int,
    elf_path: Path,
    extensions: str,
) -> str:
    """Run a built Spike ELF and assert it reports <<PASS>>."""
    run = subprocess.run(
        [
            "spike",
            f"--isa=rv64imafdcv_{extensions}_zvl{run_vlen}b",
            "-m0x80000000:0x400000",
            str(elf_path),
        ],
        capture_output=True,
        text=True,
        timeout=SPIKE_TIMEOUT_SECONDS,
        check=False,
    )
    output = run.stdout + run.stderr
    assert run.returncode == 0 and "<<PASS>>" in output, (
        f"{program} (built for {build_vlen}, run at {run_vlen}) exit "
        f"{run.returncode}:\n{output[-2000:]}"
    )
    return output


def build_and_run(
    program: str,
    build_vlen: int,
    run_vlen: int,
    build_dir: Path,
    extensions: str = SPIKE_EXTENSIONS,
    extra_cflags: str = "",
) -> str:
    """Build a program for Spike, run it, and return its console output."""
    elf_path, eff_extensions = build_program(
        program,
        build_vlen,
        build_dir,
        extensions=extensions,
        extra_cflags=extra_cflags,
    )
    return run_elf_on_spike(program, build_vlen, run_vlen, elf_path, eff_extensions)


@pytest.fixture(scope="module")
def _spike_program_results(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[tuple[str, int, int], str | BaseException]:
    """Build each selected (program, build_vlen) once and run selected pairs in parallel."""
    selected: list[tuple[str, int, int]] = []
    for item in request.session.items:
        if getattr(item, "originalname", None) != "test_program_passes_on_spike":
            continue
        callspec = getattr(item, "callspec", None)
        if callspec is None:
            continue
        params = callspec.params
        key = (
            str(params["program"]),
            int(params["build_vlen"]),
            int(params["run_vlen"]),
        )
        if key not in selected:
            selected.append(key)
    if not selected:
        return {}
    root = tmp_path_factory.mktemp("spike_programs")
    unique_builds = list(dict.fromkeys((prog, bv) for prog, bv, _ in selected))
    workers = bounded_subprocess_workers(4)
    built: dict[tuple[str, int], tuple[Path, str] | BaseException] = {}

    def _do_build(
        item: tuple[str, int],
    ) -> tuple[tuple[str, int], tuple[Path, str] | BaseException]:
        prog, bv = item
        try:
            return item, build_program(prog, bv, root / f"{prog}_v{bv}")
        except BaseException as exc:  # noqa: BLE001
            return item, exc

    if workers > 1 and len(unique_builds) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(unique_builds))) as pool:
            for bkey, build_out in pool.map(_do_build, unique_builds):
                built[bkey] = build_out
    else:
        for bkey in unique_builds:
            _, build_out = _do_build(bkey)
            built[bkey] = build_out

    results: dict[tuple[str, int, int], str | BaseException] = {}

    def _do_run(
        item: tuple[str, int, int],
    ) -> tuple[tuple[str, int, int], str | BaseException]:
        prog, bv, rv = item
        build_res = built[(prog, bv)]
        if isinstance(build_res, BaseException):
            return item, build_res
        elf_path, eff_ext = build_res
        try:
            return item, run_elf_on_spike(prog, bv, rv, elf_path, eff_ext)
        except BaseException as exc:  # noqa: BLE001
            return item, exc

    if workers > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(selected))) as pool:
            for skey, run_out in pool.map(_do_run, selected):
                results[skey] = run_out
    else:
        for skey in selected:
            _, run_out = _do_run(skey)
            results[skey] = run_out
    return results


@pytest.mark.parametrize(("build_vlen", "run_vlen"), LENGTH_PAIRS)
@pytest.mark.parametrize("program", PROGRAMS)
def test_program_passes_on_spike(
    program: str,
    build_vlen: int,
    run_vlen: int,
    _spike_program_results: dict[tuple[str, int, int], str | BaseException],
) -> None:
    """The program passes all its checks on Spike."""
    outcome = _spike_program_results[(program, build_vlen, run_vlen)]
    if isinstance(outcome, BaseException):
        raise outcome
    assert " 0 failures" in outcome


def test_string_shards_preserve_every_case(tmp_path: Path) -> None:
    """The independently built CI pieces cover the complete quick sweep once."""

    def cases(name: str, flags: str) -> tuple[Counter[int], Counter[str]]:
        output = build_and_run(
            "vec_string_sweep",
            128,
            128,
            tmp_path / name,
            extra_cflags=f"{flags} -DVEC_STRING_TRACE",
        )
        assert " 0 failures" in output
        result = Counter(
            int(key, 16)
            for key in re.findall(r"^CASE (0x[0-9a-f]+)$", output, re.MULTILINE)
        )
        assert result and set(result.values()) == {1}, name
        checks = Counter(
            {
                section: int(count)
                for section, count in re.findall(
                    r"^SECTION (\w+) cycles=\d+ checks=(\d+)", output, re.MULTILINE
                )
            }
        )
        assert checks
        return result, checks

    jobs = [
        ("complete", "-DVT_QUICK"),
        *((part.name, part.cflags) for part in STRING_SHARDS),
    ]
    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(lambda item: cases(item[0], item[1]), jobs))
    else:
        outcomes = [cases(name, flags) for name, flags in jobs]

    complete, complete_checks = outcomes[0]
    assert sum(complete_checks.values()) - complete_checks["dispatch"] == 360_950
    assert complete_checks["dispatch"] == 11_810
    selected: Counter[int] = Counter()
    selected_checks: Counter[str] = Counter()
    section_pieces: Counter[str] = Counter()
    for part, (keys, checks) in zip(STRING_SHARDS, outcomes[1:], strict=True):
        selected.update(keys)
        selected_checks.update(checks)
        section_pieces.update(checks.keys())
        if part.section == 8:
            per_input = sum(
                (length + 8 if part.prefix_ops & 1 else 0)
                + (length + 7 if part.prefix_ops & 2 else 0)
                + (length + 2 if part.prefix_ops & 4 and part.direction & 1 else 0)
                + (length + 1 if part.prefix_ops & 4 and part.direction & 2 else 0)
                for length in range(part.first, part.last + 1)
            )
            expected = (
                per_input
                * part.sources.bit_count()
                * (part.align_last - part.align_first + 1)
            )
            if part.first == 0 and part.sources & 1 and part.align_first == 0:
                expected += 4 if part.prefix_ops & 2 else 0
                expected += 1 if part.prefix_ops & 4 and part.direction & 1 else 0
            assert checks == {"prefix": expected + 1}, part.name
    assert selected == complete
    for length in (
        0,
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        16,
        17,
        31,
        32,
        33,
        63,
        64,
        65,
        71,
        72,
        73,
        79,
        80,
        81,
        119,
        120,
        121,
        127,
        128,
        129,
        255,
        256,
        257,
        258,
        259,
        260,
        261,
        262,
        263,
        264,
        265,
        383,
        384,
        385,
        511,
        512,
        513,
    ):
        for variant in range(9):
            assert (10 << 48 | length << 16 | variant) in complete
    assert (10 << 48 | 9) in complete
    for length in range(0, 201, 7):
        assert (10 << 48 | length << 16 | 10) in complete
    for length in (0, 1, 7, 8, 9, 127, 128, 129, 255, 256, 257, 264, 384, 512, 513):
        assert (10 << 48 | length << 16 | 11) in complete
    # Each independent page-sensitive piece repeats the zero-trap assertion.
    for section in ("page_end", "prefix", "page_cross", "dispatch"):
        selected_checks[section] -= section_pieces[section] - 1
    assert selected_checks == complete_checks

    # Keep the value and boundary grids explicit, independently of
    # the shard definitions and the combined program's range selectors.
    for length in range(0, 301, 7):
        for value_index in range(7):
            assert (4 << 48 | length << 16 | value_index) in complete
    for length in (63, 64, 65):
        for displacement_index in range(21):
            assert (3 << 48 | length << 16 | displacement_index) in complete
    for length in range(81):
        for alignment in range(8):
            for source in range(3):
                for operation in (0, 32, 64, 96):
                    key = 8 << 48 | length << 16 | operation + alignment * 3 + source
                    assert key in complete


def test_dot_fp_without_zvfh_on_spike(tmp_path: Path) -> None:
    """Half-precision checks pass through conversions on a Zvfhmin-only core."""
    build_and_run(
        "vec_dot_fp",
        128,
        128,
        tmp_path,
        extensions=ZVFHMIN_EXTENSIONS,
        extra_cflags="-DVT_NO_ZVFH",
    )


def test_stale_disassembly_is_not_linked(tmp_path: Path) -> None:
    """The disassembly a FROST build leaves in a program's directory is not linked."""
    apps = tmp_path / "apps"
    for name in ("vec_common", "vec_zvbb"):
        shutil.copytree(APPS_DIR / name, apps / name)
    (apps / "vec_zvbb" / "sw.S").write_text("this is not assembly\n")
    build = subprocess.run(
        ["make", "-s", "-f", SPIKE_MAKEFILE, f"BUILD={tmp_path / 'build'}"],
        cwd=apps / "vec_zvbb",
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, build.stderr[-1000:]


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_integer_execution_program(vlen: int, tmp_path: Path) -> None:
    """The fixed register-image expectations agree with the reference ISA."""
    build_and_run(
        "vec_integer_test", vlen, vlen, tmp_path, extra_cflags=f"-DVEC_VLEN={vlen}"
    )


def test_integer_program_negative_control(tmp_path: Path) -> None:
    """Flipping an expected destination bit must be detected by the program."""
    with pytest.raises(AssertionError, match="1 failures"):
        build_and_run(
            "vec_integer_test",
            128,
            128,
            tmp_path,
            extra_cflags="-DVEC_VLEN=128 -DVEC_NEGATIVE_CONTROL",
        )


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_fp_execution_program(vlen: int, tmp_path: Path) -> None:
    """Check FP images, flags and Spike's traps on all reserved-frm probes."""
    build_and_run(
        "vec_fp_test", vlen, vlen, tmp_path, extra_cflags=f"-DVEC_VLEN={vlen}"
    )


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_fp_transcript(vlen: int, tmp_path: Path) -> None:
    """Independent register and CSR observations for the two FP schedules."""
    output = build_and_run("vec_fp_transcript", 128, vlen, tmp_path)
    rows = [line.split() for line in output.splitlines() if line.startswith("FP ")]
    assert [int(row[1]) for row in rows] == list(range(5))
    assert [int(row[2], 16) for row in rows] == [16, 0, 0, 24, 24]
    elements = 32 if vlen == 512 else 16
    middle = elements // 2
    for ordinal, row in enumerate(rows):
        assert len(row) == 4 + elements // 2 and int(row[3], 16) == 0
        group = [
            (int(word, 16) >> shift) & 0xFFFFFFFF
            for word in row[4:]
            for shift in (0, 32)
        ]
        enabled = (0, 2, 5, 7, middle)
        for i, value in enumerate(group):
            if i not in enabled:
                assert value == 0xA5000000 | i
        active = [group[i] for i in enabled]
        if ordinal in (1, 4):
            assert active == [0x40800000] * 5
        else:
            assert active == [0x40400000 if ordinal == 0 else 0x41300000] * 4 + [
                0x7FC00000
            ]
    assert rows[2][4:] == rows[3][4:]
    assert rows[1][4:] == rows[4][4:]
    trains = [line.split() for line in output.splitlines() if line.startswith("RAND ")]
    assert [int(row[1]) for row in trains] == list(range(10))
    for trial, row in enumerate(trains):
        assert middle < int(row[2]) <= elements
        assert int(row[3], 16) >> 5 == trial % 5 and int(row[4], 16) == 0
        assert len(row) == 5 + elements


def test_fp_program_negative_control(tmp_path: Path) -> None:
    """A wrong FP expected result must fail the program."""
    with pytest.raises(AssertionError, match="1 failures"):
        build_and_run(
            "vec_fp_test",
            128,
            128,
            tmp_path,
            extra_cflags="-DVEC_VLEN=128 -DVEC_NEGATIVE_CONTROL",
        )


@pytest.mark.parametrize(
    ("program", "operation"),
    (("vec_fp_test", "add"), ("vec_integer_test", "aaddu")),
)
def test_skipped_vector_operation(program: str, operation: str, tmp_path: Path) -> None:
    """Omitting the operation on the second image must expose the old vd."""
    with pytest.raises(AssertionError, match=f"FAIL {operation} line"):
        build_and_run(
            program,
            128,
            128,
            tmp_path,
            extra_cflags="-DVEC_VLEN=128 -DVEC_OMIT_OPERATION",
        )


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_crypto_execution_program(vlen: int, tmp_path: Path) -> None:
    """Crypto register groups and reserved geometry agree with the reference ISA."""
    build_and_run(
        "vec_crypto_exec_test", vlen, vlen, tmp_path, extra_cflags=f"-DVEC_VLEN={vlen}"
    )


@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_mem_reserved_forms_program(vlen: int, tmp_path: Path) -> None:
    """Exhaustive unit-stride legality matches Spike at each vector length."""
    output = build_and_run("vec_mem_reserved_forms_test", vlen, vlen, tmp_path)
    assert " 0 failures" in output


def test_mem_first_pass_failure_survives_clean_replay(tmp_path: Path) -> None:
    """Only the fast runner sees the injected illegal instruction."""
    with pytest.raises(AssertionError, match="FAIL defined mop00") as failure:
        build_and_run(
            "vec_mem_reserved_forms_test",
            128,
            128,
            tmp_path,
            extra_cflags="-DVEC_NEGATIVE_CONTROL",
        )
    output = str(failure.value)
    assert "case=7979" in output and "completed=214/214 mismatches=1" in output
    assert "replay mismatches=0" in output and "<<FAIL>>" in output


def _run_mem_reserved_forms_on_sail(vlen: int, work_dir: Path) -> tuple[int, str, str]:
    """Build and run vec_mem_reserved_forms_test on sail_riscv_sim for one VLEN."""
    work_dir.mkdir(parents=True, exist_ok=True)
    build = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            SPIKE_MAKEFILE,
            f"VLEN={vlen}",
            f"BUILD={work_dir}",
            f"EXTS={SPIKE_EXTENSIONS}",
        ],
        cwd=APPS_DIR / "vec_mem_reserved_forms_test",
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"build failed:\n{build.stderr[-2000:]}"
    term_log = work_dir / f"sail_vlen{vlen}.log"
    testrig = REPO_ROOT / "verif" / "testrig"
    run = subprocess.run(
        [
            "sail_riscv_sim",
            # The sweep triggers 8,114 deliberate illegal-instruction traps
            # through a non-mret M-mode handler, which trips Sail's heuristic.
            "--disable-trap-loop-detection",
            "--config-override",
            str(testrig / "sail_frost.json"),
            "--config-override",
            str(testrig / f"sail_frost_vlen{vlen}.json"),
            "--terminal-log",
            str(term_log),
            str(work_dir / f"sw_vlen{vlen}.elf"),
        ],
        capture_output=True,
        text=True,
        timeout=SPIKE_TIMEOUT_SECONDS,
        check=False,
    )
    term = term_log.read_text(encoding="utf-8") if term_log.exists() else ""
    return run.returncode, run.stdout, term


@pytest.fixture(scope="module")
def _sail_reserved_forms_results(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[int, tuple[int, str, str] | BaseException]:
    """Run all selected VLEN Sail sweeps concurrently."""
    if shutil.which("sail_riscv_sim") is None:
        return {}
    selected: list[int] = []
    for item in request.session.items:
        if getattr(item, "originalname", None) != "test_mem_reserved_forms_on_sail":
            continue
        callspec = getattr(item, "callspec", None)
        if callspec is None:
            continue
        vlen = int(callspec.params["vlen"])
        if vlen not in selected:
            selected.append(vlen)
    if not selected:
        return {}
    root = tmp_path_factory.mktemp("sail_reserved")
    workers = bounded_subprocess_workers(len(selected))

    def _run_one(vlen: int) -> tuple[int, tuple[int, str, str] | BaseException]:
        try:
            return vlen, _run_mem_reserved_forms_on_sail(vlen, root / f"v{vlen}")
        except BaseException as exc:  # noqa: BLE001
            return vlen, exc

    results: dict[int, tuple[int, str, str] | BaseException] = {}
    if workers > 1 and len(selected) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for vlen, outcome in pool.map(_run_one, selected):
                results[vlen] = outcome
    else:
        for vlen in selected:
            _, outcome = _run_one(vlen)
            results[vlen] = outcome
    return results


@pytest.mark.skipif(
    shutil.which("sail_riscv_sim") is None,
    reason="needs sail_riscv_sim (the frost image)",
)
@pytest.mark.parametrize("vlen", (128, 256, 512))
def test_mem_reserved_forms_on_sail(
    vlen: int,
    _sail_reserved_forms_results: dict[int, tuple[int, str, str] | BaseException],
) -> None:
    """Exhaustive unit-stride legality matches the Sail RISC-V model."""
    outcome = _sail_reserved_forms_results[vlen]
    if isinstance(outcome, BaseException):
        raise outcome
    returncode, stdout, term = outcome
    assert returncode == 0 and "<<PASS>>" in term and " 0 failures" in term, (
        f"sail_riscv_sim (VLEN {vlen}) exit {returncode}:\n"
        f"{stdout[-1000:]}\n{term[-1000:]}"
    )


def test_crypto_program_negative_control(tmp_path: Path) -> None:
    """A wrong crypto expected result must fail the program."""
    with pytest.raises(AssertionError, match="1 failures"):
        build_and_run(
            "vec_crypto_exec_test",
            128,
            128,
            tmp_path,
            extra_cflags="-DVEC_VLEN=128 -DVEC_NEGATIVE_CONTROL",
        )


@pytest.mark.parametrize("keep_shared_timer", (True, False))
def test_perf_timer_has_symmetric_compiled_intervals(
    keep_shared_timer: bool, tmp_path: Path
) -> None:
    """Both calls share one compiled interval; forcing inline is detected."""
    bench = APPS_DIR / "vec_perf_bench"
    source = (bench / "bench.c").read_text()
    if not keep_shared_timer:
        source = source.replace(
            "__attribute__((noinline)) ", "__attribute__((always_inline)) inline "
        )
    candidate = tmp_path / "bench.c"
    candidate.write_text(source)
    assembly = tmp_path / "bench.s"
    subprocess.run(
        [
            "riscv64-linux-gcc",
            "-O2",
            "-march=rv64imafdcv_zicsr_zicntr",
            "-mabi=lp64d",
            "-ffreestanding",
            "-fno-pie",
            "-fno-stack-protector",
            "-fno-tree-vectorize",
            "-fno-tree-loop-distribute-patterns",
            "-ffp-contract=off",
            "-S",
            str(candidate),
            "-o",
            str(assembly),
            "-I",
            str(bench),
            "-I",
            str(APPS_DIR / "vec_common"),
            "-I",
            str(REPO_ROOT / "sw/lib/include"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    text = assembly.read_text()
    timer = re.search(r"(?ms)^measure:\n(.*?)^\s*\.size\s+measure,", text)
    if not keep_shared_timer:
        assert timer is None, "negative control no longer exposes timer inlining"
        return
    assert timer is not None, "the measurement function was inlined or cloned"
    assert len(re.findall(r"(?m)^\s*call\s+measure\s*$", text)) == 2
    reads = list(re.finditer(r"(?m)^\s*csrr\s+[^,]+,\s*cycle\s*$", timer[1]))
    assert len(reads) == 2
    interval = timer[1][reads[0].end() : reads[1].start()]
    instructions = [
        line.strip().split()[0]
        for line in interval.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "."))
    ]
    assert instructions == ["jalr", "fence"], interval
    assert "rw,rw" in interval.replace(" ", "")


def test_perf_vector_copy_and_popcount(tmp_path: Path) -> None:
    """The fixed-size m1 copy and popcount process every word in vectors."""
    obj = tmp_path / "kernels.o"
    subprocess.run(
        [
            "riscv64-linux-gcc",
            f"-march=rv64imafdcv_{SPIKE_EXTENSIONS}_zvl128b",
            "-mabi=lp64d",
            "-fno-pie",
            "-DVPERF_STABLE_LAYOUT",
            "-DVSTR_STABLE_LAYOUT",
            "-c",
            str(APPS_DIR / "vec_perf_bench" / "kernels.S"),
            "-o",
            str(obj),
        ],
        check=True,
    )
    for symbol, expected in (
        ("copy_m1_v", ("e8,m1,", "vle8.v", "vse8.v")),
        ("popcount_v", ("e64,", "vle64.v", "vcpop.v", "vse64.v")),
    ):
        body = subprocess.check_output(
            ["riscv64-linux-objdump", "-d", f"--disassemble={symbol}", str(obj)],
            text=True,
        )
        for token in expected:
            assert token in body, body
        # No scalar data loads or stores, including compressed forms.
        assert not re.search(r"\s(?:c\.)?(?:l[bhwd]u?|s[bhwd]|cpop)\s", body), body
