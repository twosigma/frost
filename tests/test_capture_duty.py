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

"""Exercise the firmware's actual deadline accounting across interrupt interleavings."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _body(source: str, name: str) -> str:
    """Extract a complete C function without substituting its accounting logic."""
    start = source.index(name + "(void)")
    opening = source.index("{", start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[opening:end]


@pytest.fixture(scope="module")
def duty_program(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the real collectors with controllable cycle and interrupt sources."""
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("no C compiler")
    directory = tmp_path_factory.mktemp("capture-duty")
    original = (ROOT / "sw/apps/copy_pair/copy_pair.c").read_text()
    source = directory / "duty.c"
    source.write_text(
        """
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#define PERIODIC_CYCLES 131072u
static volatile uint32_t interrupt_count;
static uint32_t observed_interrupts, trap_failure;
static uint64_t first_deadline = 1000, duty_cycles, now;
static int64_t clock_offset_low = 100, clock_offset_high = 104;
static int injection, clock_mode, reads;
static uint64_t rdcycle64(void) {
    if (injection) { ++interrupt_count; injection = 0; }
    return now + (clock_mode && reads++ ? 4 : 0);
}
static uint64_t rdtime64(void) { return now - (clock_mode == 2 ? 200 : 100); }
static void periodic_observe(void)
"""
        + _body(original, "periodic_observe")
        + "\nstatic unsigned periodic_clock_check(void)\n"
        + _body(original, "periodic_clock_check")
        + """
int main(int argc, char **argv) {
    int scenario = atoi(argv[1]);
    interrupt_count = 1;
    now = 1200;
    if (scenario == 1) { injection = 1; now += PERIODIC_CYCLES; }
    if (scenario == 2) { interrupt_count = 2; now += PERIODIC_CYCLES; }
    if (scenario == 3) { now = 999; }
    periodic_observe();
    printf("first %u %lu %u\\n", observed_interrupts, (unsigned long)duty_cycles, trap_failure);
    if (scenario == 1) { now = PERIODIC_CYCLES + 1400; periodic_observe(); }
    printf("last %u %lu %u\\n", observed_interrupts, (unsigned long)duty_cycles, trap_failure);
    clock_mode = 1; reads = 0; now = 100100;
    printf("clock %u\\n", periodic_clock_check());
    clock_mode = 2; reads = 0;
    printf("changed_clock %u\\n", periodic_clock_check());
    return 0;
}
"""
    )
    binary = directory / "duty"
    subprocess.run(
        [compiler, "-O2", "-Wall", "-Werror", str(source), "-o", str(binary)],
        check=True,
    )
    return binary


@pytest.mark.parametrize(
    "scenario,first,last",
    [
        (0, (1, 200, 0), (1, 200, 0)),
        (1, (1, 131272, 0), (2, 131672, 0)),
        (2, (2, 131472, 0), (2, 131472, 0)),
        (3, (1, 0, 1), (1, 0, 1)),
    ],
)
def test_actual_duty_accounting(
    duty_program: Path, scenario: int, first: tuple[int, ...], last: tuple[int, ...]
) -> None:
    """Delayed collection can overcount but must not lose or double-consume an IRQ."""
    result = subprocess.run(
        [str(duty_program), str(scenario)], capture_output=True, text=True, check=True
    )
    assert result.stdout.splitlines() == [
        "first " + " ".join(map(str, first)),
        "last " + " ".join(map(str, last)),
        "clock 1",
        "changed_clock 0",
    ]
