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

"""Build the VCU118 flash device tree with the selected vector profile."""

import argparse
from pathlib import Path
import subprocess
import sys

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "linux/buildroot-external/board/frost")
)
from frost_boot_image import dts_isa_properties  # noqa: E402


def main() -> None:
    """Replace the hart's ISA properties while retaining the flash node."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--vlen", type=int, choices=(128, 256, 512), required=True)
    parser.add_argument(
        "--rvy-hybrid",
        action="store_true",
        help="list the extensions of the RVY hybrid design's vector build",
    )
    args = parser.parse_args()
    try:
        properties = dts_isa_properties(True, args.vlen, rvy_hybrid=args.rvy_hybrid)
    except ValueError as error:
        parser.error(str(error))
    dts = args.source.read_text(encoding="utf-8")
    dts += f"\n&{{/cpus/cpu@0}} {{\n{properties}\n}};\n"
    dtb = subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb"],
        input=dts.encode(),
        stdout=subprocess.PIPE,
        check=True,
        timeout=15,
    ).stdout
    args.output.write_bytes(dtb)


if __name__ == "__main__":
    main()
