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

"""The DDR layout of a capability design, for the host tools.

A design with capabilities and internal tags keeps one tag bit per granule in
the top of its DDR bank, where every access faults. ddr_layout.mk beside this
module is the one definition of the granule.
"""

import re
from pathlib import Path

_LAYOUT_MK = Path(__file__).with_name("ddr_layout.mk")


def _tag_granule_bytes() -> int:
    match = re.search(
        r"^override FROST_TAG_GRANULE_BYTES := (\d+)$",
        _LAYOUT_MK.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        raise RuntimeError(f"{_LAYOUT_MK} does not define FROST_TAG_GRANULE_BYTES")
    return int(match.group(1))


TAG_GRANULE_BYTES = _tag_granule_bytes()


def ddr_data_bytes(ddr_bytes: int, tag_table: bool = True) -> int:
    """Return the bytes of a DDR bank that software and images may use."""
    if not tag_table:
        return ddr_bytes
    return ddr_bytes - ddr_bytes // (8 * TAG_GRANULE_BYTES)
