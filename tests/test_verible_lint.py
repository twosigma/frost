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

"""Check the scope of Verible lint waivers."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_ram_memory_primitive_waiver() -> None:
    """Allow the untyped XPM selector and diagnose a later untyped Depth."""
    verible = shutil.which("verible-verilog-lint")
    if verible is None:
        pytest.skip("verible-verilog-lint is missing")
    rtl = Path(__file__).resolve().parents[1] / "hw/rtl/lib/ram/sdp_ram_byte_en.sv"
    source = rtl.read_text(encoding="utf-8")
    assert "parameter MEMORY_PRIMITIVE =" in source
    rule = "explicit-parameter-storage-type"
    command = [verible, "--ruleset=none", f"--rules={rule}", "-"]

    original = subprocess.run(
        command, input=source, capture_output=True, text=True, timeout=30, check=False
    )
    assert original.returncode == 0, original.stdout + original.stderr

    before, declaration, after = source.partition("localparam int unsigned Depth =")
    assert declaration, "Expected a typed Depth declaration"
    depth_line = before.count("\n") + 1
    untyped_depth = subprocess.run(
        command,
        input=f"{before}localparam Depth ={after}",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    diagnostics = untyped_depth.stdout + untyped_depth.stderr
    assert untyped_depth.returncode == 1, (
        f"Expected a diagnostic for Depth\n{diagnostics}"
    )
    assert any(
        f":{depth_line}:" in line and line.endswith(f"[{rule}]")
        for line in diagnostics.splitlines()
    ), diagnostics
