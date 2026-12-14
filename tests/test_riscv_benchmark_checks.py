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

"""Exercise the actual riscv-tests drivers with and without injected faults."""

from pathlib import Path
import shutil
import subprocess

import pytest

from test_riscv_tests import BENCH_DIR, BENCHMARKS, RISCV_TESTS_APP_DIR


def corrupt(driver: str, fault: str) -> str:
    """Change only a temporary copy, after Make has selected the real driver."""
    if fault in ("untouched", "miss first product"):
        before, kernel = driver.split("setStats(1);")
        work, after = kernel.split("setStats(0);")
        if "multiply(" in work:
            # Keep any counter reads around the loop in place.
            guard = "0" if fault == "untouched" else "i != 0"
            work = work.replace("results_data[i] =", f"if ({guard}) results_data[i] =")
        else:
            work = ""
        return before + "setStats(1);" + work + "setStats(0);" + after
    if fault == "stuck instret":
        before, after = driver.split("setStats(1);")
        return before + "#undef read_csr\n#define read_csr(reg) 0\nsetStats(1);" + after
    if fault in ("qsort", "rsort"):
        # The same error in both calls used to corrupt the golden array too.
        before, main = driver.split("int main(")
        body, tail = before.rsplit("}", 1)
        data = "arr" if fault == "qsort" else "arrIn"
        return body + f"  {data}[0] = 0;\n}}" + tail + "int main(" + main
    if fault == "nan":
        before, after = driver.split('asm volatile("fence");')
        return before + 'asm volatile("fence"); c[m*n-1] = __builtin_nan("");' + after
    if fault == "zero matrix":
        # The target's scalar reference used the same corrupted operand.
        before, after = driver.split("memset(c,")
        return before + "memset(a, 0, sizeof a); memset(c," + after
    before, after = driver.split("setStats(0);")
    return before + "setStats(0); " + fault + after


@pytest.mark.skipif(
    not BENCH_DIR.is_dir()
    or not shutil.which("spike")
    or not shutil.which("riscv64-linux-gcc"),
    reason="requires the riscv-tests checkout, Spike and the cross compiler",
)
@pytest.mark.parametrize(
    ("bench", "fault"),
    [
        ("dhrystone", "Int_Glob++;"),
        ("dhrystone", "Arr_1_Glob[38]++;"),
        ("dhrystone", "Arr_2_Glob[8][7]++;"),
        ("dhrystone", "Ptr_Glob->Ptr_Comp = Ptr_Glob;"),
        ("dhrystone", "Next_Ptr_Glob->variant.var_1.Str_Comp[29]++;"),
        ("dhrystone", "Str_1_Loc[30] = '!';"),
        ("dhrystone", "Int_2_Loc++;"),
        ("qsort", "qsort"),
        ("rsort", "rsort"),
        ("median", "untouched"),
        ("multiply", "untouched"),
        ("multiply", "miss first product"),
        ("multiply", "stuck instret"),
        ("vvadd", "untouched"),
        ("spmv", "untouched"),
        ("mm", "nan"),
        ("mm", "zero matrix"),
    ],
)
def test_benchmark_rejects_corruption(tmp_path: Path, bench: str, fault: str) -> None:
    """A good run must exit zero and the injected fault must exit one on Spike."""
    app = tmp_path / "sw/apps/riscv_tests"
    app.mkdir(parents=True)
    for name in ("lib", "common"):
        (app.parents[1] / name).symlink_to(RISCV_TESTS_APP_DIR.parents[1] / name)
    for name in ("Makefile.bench", "riscv-tests", "bench"):
        (app / name).symlink_to(RISCV_TESTS_APP_DIR / name)

    # Use upstream HTIF startup and exit in place of UART on Spike. Keep
    # Makefile.bench's real compiler flags (including fast math) and sw/lib.
    common = BENCH_DIR / "common"
    syscalls, _ = (common / "syscalls.c").read_text().split("void* memcpy(")
    (app / "htif.c").write_text(syscalls)
    # sw/lib expects a heap. Upstream crt.S reserves 128 KiB after _end
    # for the first hart's TLS and stack.
    (app / "spike.ld").write_text(
        (common / "test.ld").read_text()
        + "\n_heap_start = _end + 0x40000;\n_heap_end = _heap_start + 0x10000;\n"
    )
    make = [
        "make",
        "-s",
        "-f",
        "Makefile.bench",
        f"BENCH={bench}",
        f"CRT0={common / 'crt.S'}",
        "LINKER_SCRIPT=spike.ld",
        "SYSCALLS=htif.c",
    ]
    selected = subprocess.check_output(
        [*make, "-f", "-", "sources"],
        input="sources: $(BENCH_C_SRC)\n\t@echo $(BENCH_C_SRC)\n",
        cwd=app,
        text=True,
        timeout=30,
    ).split()
    driver = next(p for p in selected if Path(p).name == BENCHMARKS[bench][1][0])
    original = (app / driver).read_text()
    for expected in (0, 1):
        sources = selected.copy()
        if expected:
            (app / "fault.c").write_text(corrupt(original, fault))
            sources[sources.index(driver)] = "fault.c"
        exe = f"run{expected}.elf"
        subprocess.run(
            [
                *make,
                f"BENCH_C_SRC={' '.join(sources)}",
                f"EXECUTABLE_ELF_FILE={exe}",
                exe,
            ],
            cwd=app,
            check=True,
            timeout=60,
        )
        result = subprocess.run(
            ["spike", "--isa=rv64gc_zba_zbb_zbc_zbs_zbkb_zbkc_zicond", exe],
            cwd=app,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == expected, result.stdout + result.stderr
