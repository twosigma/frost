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

"""Check the complete debug slice against the configured cached region."""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.synthesis
@pytest.mark.parametrize(
    ("base", "cached_base", "error"),
    (
        (0x17C00, 0x80000000, None),
        (0x7FFFFC00, 0x80000000, None),
        (0x7FFFFE00, 0x80000000, "overlaps cached memory"),
        (0x80000000, 0x80000000, "overlaps cached memory"),
        (0xBFFFFFFF, 0x80000000, "overlaps cached memory"),
        (0xC0000000, 0x80000000, None),
        (0xFFFFFC00, 0x80000000, None),
        (0xFFFFFC01, 0x80000000, "wraps the 32-bit address space"),
        (0x17C00, 0x1800000000, None),
    ),
)
def test_debug_slice_boundaries(base: int, cached_base: int, error: str | None) -> None:
    """Reject overlap and wrap, while allowing unmapped debug-unused slices."""
    yosys = shutil.which("yosys")
    if yosys is None:
        pytest.skip("Yosys is required")
    script = (
        f"read_verilog -sv -DSYNTHESIS -DFROST_CPU_DEBUG_BASE=32'h{base:x} "
        f"-DFROST_PMA_CACHED_BASE=64'h{cached_base:x} "
        "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv hw/rtl/lib/cache/cache_perf_pkg.sv "
        "hw/rtl/lib/cache/coherence_pkg.sv hw/rtl/cpu_top/cpu_top.sv"
    )
    result = subprocess.run(
        [yosys, "-Q", "-T", "-p", script],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    if error is None:
        assert result.returncode == 0, output
    else:
        assert result.returncode != 0, output
        location = re.search(r"cpu_top\.sv:(\d+): ERROR:.*\$fatal", output)
        assert location is not None, output
        source = (ROOT / "hw/rtl/cpu_top/cpu_top.sv").read_text().splitlines()
        assert error in source[int(location[1]) - 1], output
