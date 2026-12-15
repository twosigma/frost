#!/usr/bin/env python3
# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Make one reference text for the purecap and the Zyhybrid builds.

make_sailref.sh generates each entry function with the purecap profile and
again with the hybrid profile (rv64_rvy_hybrid.json, which differs only in
Zyhybrid being supported). The two texts must then be equal or differ only
in the constant cheri_has_zyhybrid of its setup module; anything else is an
error. The output is the purecap text with that line, if any, selected by
FROST_RVY_HYBRID:

    merge_hybrid.py PURECAP.sv HYBRID.sv OUT.sv
"""

import re
import sys

CONSTANT = re.compile(r"^(\s*)cheri_has_zyhybrid_1 = 1'h([01]);$")


def main(argv: list[str]) -> int:
    """Write the merged text, or report why the two texts cannot merge."""
    purecap_path, hybrid_path, out_path = argv
    with open(purecap_path, encoding="utf-8") as f:
        purecap_text = f.read()
    purecap = purecap_text.splitlines()
    with open(hybrid_path, encoding="utf-8") as f:
        hybrid = f.read().splitlines()
    if len(purecap) != len(hybrid):
        print(
            f"{hybrid_path}: {len(hybrid)} lines, purecap {len(purecap)}",
            file=sys.stderr,
        )
        return 1
    out = []
    merged = 0
    for number, (p, h) in enumerate(zip(purecap, hybrid), 1):
        if p == h:
            out.append(p)
            continue
        mp, mh = CONSTANT.match(p), CONSTANT.match(h)
        if not (mp and mh and mp.group(2) == "0" and mh.group(2) == "1"):
            print(
                f"{hybrid_path}:{number}: differs beyond cheri_has_zyhybrid",
                file=sys.stderr,
            )
            return 1
        indent = mp.group(1)
        out += [
            "`ifdef FROST_RVY_HYBRID",
            f"{indent}cheri_has_zyhybrid_1 = 1'h1;",
            "`else",
            p,
            "`endif",
        ]
        merged += 1
    if merged > 1:
        print(
            f"{hybrid_path}: {merged} cheri_has_zyhybrid lines, expected at most 1",
            file=sys.stderr,
        )
        return 1
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + ("\n" if purecap_text.endswith("\n") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
