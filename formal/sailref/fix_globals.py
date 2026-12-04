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

# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
"""Give each module of a `sail --sv` file its own copy of the Sail global constants.

Sail 0.19.1 declares every top-level `let` of the model as a variable in the
compilation-unit scope, drives it from an instance of a `sail_setup_let_<n>`
module inside `sail_toplevel`, and reads it by bare name in any module. A
synthesis front end has no net for a variable outside every module. The
constants take no inputs, so this script removes the compilation-unit
declarations and, in each module that reads one, declares it locally and
instantiates the same setup module to drive it. `sail_toplevel` keeps its own
instances and gains the declarations. Nothing a module computes changes.

    fix_globals.py IN.sv OUT.sv
"""

import re
import sys


def main(src: str, dst: str) -> None:
    """Write src to dst with each module given its own copy of the globals."""
    text = open(src, encoding="ascii").read()
    inst = re.compile(
        r"^\s*sail_setup_let_(\d+) sail_inst_let_\d+\(([^)]*)\);\s*$", re.M
    )
    setup: dict[str, list[str]] = {}
    for m in inst.finditer(text):
        names = [n.strip() for n in m.group(2).split(",") if n.strip()]
        if names:
            setup[m.group(1)] = names
    owner = {n: k for k, names in setup.items() for n in names}
    types: dict[str, str] = {}
    kept = []
    for line in text.split("\n"):
        m = re.fullmatch(r"(\S.*\S) (\w+);", line)
        if m and m.group(2) in owner and not line.startswith(("typedef", "localparam")):
            types[m.group(2)] = m.group(1)
            continue
        kept.append(line)
    missing = sorted(set(owner) - set(types))
    if missing:
        sys.exit(f"fix_globals: no compilation-unit declaration for {missing}")
    out = []
    lines = iter(kept)
    touched = 0
    for line in lines:
        m = re.match(r"module (\w+)\s*[(;]", line)
        if not m:
            out.append(line)
            continue
        name = m.group(1)
        header = [line]
        while not header[-1].rstrip().endswith(";"):
            header.append(next(lines))
        body = []
        for inner in lines:
            body.append(inner)
            if inner.startswith("endmodule"):
                break
        blob = "\n".join(body)
        used = {
            n for n in owner if re.search(rf"(?<![\w.]){re.escape(n)}(?![\w(])", blob)
        }
        extra = []
        if name == "sail_toplevel":
            extra = [f"    {types[n]} {n};" for k in setup for n in setup[k]]
        elif used and not name.startswith("sail_setup_let_"):
            touched += 1
            for k in sorted({owner[n] for n in used}, key=int):
                extra += [f"    {types[n]} {n};" for n in setup[k]]
                extra.append(
                    f"    sail_setup_let_{k} rvy_glet_{k}({', '.join(setup[k])});"
                )
        elif used:
            # A setup module that reads an earlier constant.
            touched += 1
            for k in sorted({owner[n] for n in used}, key=int):
                extra += [f"    {types[n]} {n};" for n in setup[k]]
                extra.append(
                    f"    sail_setup_let_{k} rvy_glet_{k}({', '.join(setup[k])});"
                )
        out += header + extra + body
    open(dst, "w", encoding="ascii").write("\n".join(out))
    print(f"fix_globals: {len(types)} constants, {touched} modules given local copies")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
