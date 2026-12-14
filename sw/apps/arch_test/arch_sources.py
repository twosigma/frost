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

"""Shared source and reference identities for the two architecture builds."""

from pathlib import Path

APP = Path(__file__).resolve().parent
# One complete program per fused operation and precision. The corpus uses
# dynamic RNE throughout. rounding.S supplies the other modes and nonfinite
# inputs without rewriting or truncating the pinned programs.
B15_SAMPLE = (
    "rv32i_m/F/src/fmadd_b15/fmadd_b15-006.S",
    "rv32i_m/F/src/fmsub_b15/fmsub_b15-045.S",
    "rv32i_m/F/src/fnmadd_b15/fnmadd_b15-047.S",
    "rv32i_m/F/src/fnmsub_b15/fnmsub_b15-037.S",
    "rv32i_m/D/src/fmadd.d_b15/fmadd.d_b15-001.S",
    "rv32i_m/D/src/fmsub.d_b15/fmsub.d_b15-122.S",
    "rv32i_m/D/src/fnmadd.d_b15/fnmadd.d_b15-072.S",
    "rv32i_m/D/src/fnmsub.d_b15/fnmsub.d_b15-133.S",
)
ROUNDING = APP / "local/b15/src/rounding.S"
FLI_H = APP / "local/Zfa_H/src/fli_h.S"


def relative_source(source: Path, root: Path) -> Path:
    """Use the same relative name in discovery, builds and outcome files."""
    if source.is_relative_to(APP / "local"):
        return source.relative_to(APP)
    return source.relative_to(root)


def reference_name(source: Path) -> Path:
    """Preserve every path component below src, including duplicate basenames."""
    suite, extension, src, *rest = source.parts
    if src != "src" or not rest:
        raise ValueError(f"Invalid architecture source: {source}")
    return Path(suite, extension, *rest).with_suffix(".reference_output")


def discover_b15(root: Path) -> list[Path]:
    """Inventory all nested F/D files, independently of the simulation budget."""
    return sorted(
        path
        for ext in ("F", "D")
        for path in (root / "rv32i_m" / ext / "src").glob("*_b15/**/*.S")
    )


def b15_sample(root: Path) -> list[Path]:
    """Select the reviewed DDR sample, including the local companion."""
    return [*(root / path for path in B15_SAMPLE), ROUNDING]
