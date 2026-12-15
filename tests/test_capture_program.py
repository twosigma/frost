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

"""Execute capture verdict logic with controlled counter reads and kernel stubs."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def capture_verdict_program(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the application's actual runner and main with memory access stubbed.

    The architecture-specific kernel bodies are outside this test's scope. Keep
    the declarations, window accounting and final verdict directly from the C
    source so an earlier failed window must survive a later successful one.
    """
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("no C compiler")
    directory = tmp_path_factory.mktemp("capture-verdict")
    original = (ROOT / "sw/apps/dram_timing/dram_timing.c").read_text()
    declarations = original.split("__attribute__((noipa))", 1)[0]
    runner = original[original.index("static void run(") :]
    source = directory / "capture.c"
    source.write_text(
        declarations
        + "static uint64_t rows_kernel(unsigned conflict) { return conflict; }\n"
        + "static uint32_t sampled_chase(void) { return 0; }\n"
        + "static uint64_t banks_kernel(unsigned one_bank) { return one_bank; }\n"
        + runner
    )
    (directory / "perf_capture.h").write_text(
        """
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
typedef struct { uint64_t cycles; } capture_result_t;
static volatile uint64_t capture_sink;
#define CAPTURE_SEED 0x13579bdu
#define uart_printf printf
static int capture_init(void) {
    if (getenv("CAPTURE_INCOMPLETE_BANK")) {
        puts("<<FAIL>> incomplete bank");
        return 0;
    }
    return 1;
}
static void capture_prime(unsigned dirty, unsigned shift) {}
static void capture_prepare(capture_result_t *r) {}
static void capture_begin(capture_result_t *r) {}
static void capture_end(capture_result_t *r) {}
static void pair_window_begin(void) {}
static void pair_window_end(void) {}
static uintptr_t capture_address(uintptr_t address, unsigned shift) { return address; }
static uint32_t capture_random(uint32_t value) { return value + 1; }
static uint32_t capture_chase(volatile uint64_t *p, uint32_t words, uint32_t hops) {
    return 0;
}
static uint64_t rdcycle64(void) {
    static unsigned reads;
    unsigned window = reads / 2;
    int zero_window = atoi(getenv("CAPTURE_ZERO_WINDOW"));
    uint64_t value = window * 100 + ((int)window != zero_window && reads % 2 ? 10 : 0);
    ++reads;
    return value;
}
static void capture_print(const char *name, uint32_t bytes, uint32_t moved,
                          const capture_result_t *r) {
    printf("OBSERVED %s %lu\\n", name, (unsigned long)r->cycles);
}
"""
    )
    binary = directory / "capture"
    built = subprocess.run(
        [
            compiler,
            "-O2",
            "-Wall",
            "-Werror",
            "-DDRAM_TIMING_KERNELS=3",
            "-o",
            str(binary),
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert built.returncode == 0, built.stderr
    return binary


@pytest.mark.parametrize("zero_window", [-1, 0, 1])
def test_capture_verdict_retains_every_zero_cycle_window(
    capture_verdict_program: Path, zero_window: int
) -> None:
    """Exercise early/late zero counters and a successful control in the C runner."""
    run = subprocess.run(
        [str(capture_verdict_program)],
        env={**os.environ, "CAPTURE_ZERO_WINDOW": str(zero_window)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    for index, name in enumerate(("chase_dram", "chase_dram_dirty")):
        assert f"OBSERVED {name} {0 if index == zero_window else 10}\n" in run.stdout
    assert run.returncode == (zero_window >= 0), run.stdout + run.stderr
    marker = "<<FAIL>>" if zero_window >= 0 else "<<PASS>>"
    assert run.stdout.endswith(marker + "\n")


def test_capture_rejects_incomplete_bank(capture_verdict_program: Path) -> None:
    """A failed counter setup must stop the runner before the first window."""
    run = subprocess.run(
        [str(capture_verdict_program)],
        env={**os.environ, "CAPTURE_INCOMPLETE_BANK": "1", "CAPTURE_ZERO_WINDOW": "-1"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.returncode == 1
    assert run.stdout == "<<FAIL>> incomplete bank\n"
