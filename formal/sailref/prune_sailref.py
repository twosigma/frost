#!/usr/bin/env python3
# Copyright (c) 2026 John Goodacre.
# Licensed under the Apache License, Version 2.0; see rvy_entry.sail.
"""Drop the modules of a `sail --sv` file that no kept module instantiates.

Sail writes a module for every function of the files it compiles, whether or
not the entry function reaches it: the RV32 permission mapping on an RV64
profile, the model's $[test] functions and the helpers only they call. Sail
0.20.3 writes some of these as expressions of hundreds of kilobytes. A module
is kept if it is one of the roots (the entry module, sail_toplevel and
initialize_registers, as make_sailref.sh names them) or its
name appears in the text of a kept module; every other module is removed,
and all text outside modules (types, functions, includes) is left as it is.
Removing a module that nothing instantiates does not change what any kept
module computes.

    prune_sailref.py IN.sv OUT.sv ROOT...
"""

import re
import sys


def main(src: str, dst: str, roots: list[str]) -> None:
    """Write src to dst keeping only the modules the roots reach."""
    text = open(src, encoding="ascii").read()
    parts = re.split(
        r"(^module \w+\s*[(;].*?^endmodule[^\n]*\n?)", text, flags=re.S | re.M
    )
    head = re.compile(r"module (\w+)\s*[(;]")
    mods = {}
    for p in parts:
        m = head.match(p)
        if m:
            mods[m.group(1)] = p
    missing = [r for r in roots if r not in mods]
    if missing:
        sys.exit(f"prune_sailref: no module {missing}")
    word = re.compile(r"\b\w+\b")
    deps = {
        n: {w for w in word.findall(b) if w in mods and w != n} for n, b in mods.items()
    }
    keep, todo = set(), list(roots)
    while todo:
        n = todo.pop()
        if n not in keep:
            keep.add(n)
            todo += deps[n]
    out = [
        p for p in parts if not (head.match(p) and head.match(p).group(1) not in keep)
    ]
    open(dst, "w", encoding="ascii").write("".join(out))
    print(f"prune_sailref: kept {len(keep)} of {len(mods)} modules")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
