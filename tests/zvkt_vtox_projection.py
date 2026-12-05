#!/usr/bin/env python3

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

"""Validate the production-source region used by the off-head proof."""

from pathlib import Path
import re


def check_projection(root: Path) -> None:
    """Reject any executable change between the source and the proof region."""
    source = (root / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv").read_text()
    spans = []
    for signature in ("logic [3:0] aligned_group_parts", "logic is_younger"):
        start = source.index("  function automatic " + signature + "(")
        end = source.index("  endfunction", start) + len("  endfunction\n")
        spans.append(source[start:end])
    start = source.index("  localparam int unsigned Blocks = VLEN / 64;")
    end = source.index(
        "  // --------------------------------------------------------------------------\n"
        "  // Head MMU & Vector Memory Unit",
        start,
    )
    spans.append(source[start:end])

    def tokens(text: str) -> list[str]:
        text = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.DOTALL)
        return re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*|[0-9]+|[^\s]", text)

    projection = (root / "formal/zvkt_vtox_body.svh").read_text()
    if tokens(projection) != tokens("\n".join(spans)):
        raise ValueError("Off-head source projection differs from vec_unit.sv")
