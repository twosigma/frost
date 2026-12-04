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
"""Make rvy_entry.sail from the CHERI Alliance Sail model's execute clauses.

Each clause named in CLAUSES is taken from the model's text and becomes a Sail
function rvy_clause_<NAME>. The rewrite is the one the earlier hand copies
made, applied mechanically and refused for anything else:

  * a register read Y(r) or X(r) of one of the clause's register operands
    becomes the argument rvy_y_r (Capability) or rvy_x_r (xlenbits);
  * the clause's one register write Y(rd) = e; or X(rd) = e; becomes
    let rvy_rd : Capability = e; or let rvy_rd : xlenbits = e; and must be
    the last statement before the clause's closing RETIRE_SUCCESS, which
    becomes rvy_rd;
  * other operands of the clause (immediates) become arguments of the type
    the model's `union clause instruction` gives them;
  * every other character of the body, comments included, is the model's.

A clause that reads or writes anything else (pcc, the program counter,
memory, CSRs), raises an exception, or writes more than once is refused. A
mapping or function defined in the clause file and called from an extracted
body is copied verbatim, since the reference is compiled only against the
model's files up to cheri_cap_common.sail. For each clause an entry
rvy_ref_c_<name> is generated too, taking a capability operand as
{tag, metadata, address} through bitsToCap and returning a capability as
RvyCapOut. The template rvy_entry.sail.in supplies everything else.

The model is read from a git work tree at a named commit (git show), so the
working tree's state does not matter. The output's header records the commit
and the sha256 of every model file read.

    extract_clauses.py generate --model DIR [--rev REV] [--out FILE] [--manifest JSON]
    extract_clauses.py check    --model DIR [--entry FILE] [--manifest JSON]
    extract_clauses.py check    --model-files DIR [--entry FILE]
    extract_clauses.py split    --model DIR --clauses YADD,... --out FILE

`generate` writes rvy_entry.sail (default: beside this script) from the model
at REV (default HEAD). `check` reads the commit and file hashes recorded in
the committed rvy_entry.sail, reads the model at that commit (or, with
--model-files, from a plain directory holding the model's files), fails if a
file's hash differs from the recorded one, regenerates, and fails if the
result differs from the committed file by one byte. Exit status: 0 equal,
1 different, 2 usage or extraction error. `split` (option (c) of the pilot
study, section 4.4) writes each named clause, body verbatim, as a function
rvy_exec_<NAME> with an entry calling it, to be compiled after the whole
model so that the entry reaches one clause without passing through execute.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "rvy_entry.sail.in")
DEFAULT_OUT = os.path.join(HERE, "rvy_entry.sail")
CLAUSE_FILE = "model/cheri/cheri_insts.sail"

# The clauses extracted, in output order: what rvy_cap_unit implements
# (inspection, then manipulation), then YADD and YADDRW (int_alu_shim).
CLAUSES = [
    "YBASER",
    "YTOPR",
    "YLENR",
    "YPERMR",
    "YTAGR",
    "YTYPER",
    "YHIR",
    "YEQ",
    "YSS",
    "YAMASK",
    "YPERMC",
    "YHIW",
    "YBNDSW",
    "YBNDSWI",
    "YBNDSRW",
    "YBLD",
    "YSEALE",
    "YUNSEALS",
    "YADD",
    "YADDRW",
]

# Identifiers whose appearance in an extracted body means it does more than
# a register-to-register function (checked outside comments).
FORBIDDEN = [
    "PCC",
    "PC",
    "nextPC",
    "set_next_pc",
    "set_next_pcc",
    "Memory_Exception",
    "CHERI_Exception",
    "Illegal_Instruction",
    "RETIRE_FAIL",
    "return",
    "throw",
    "ddc",
    "DDC",
    "mem_read",
    "mem_write",
    "csr",
    "ExecutionResult",
]

WRITE_TYPE = {"Y": "Capability", "X": "xlenbits"}
READ_PREFIX = {"Y": "rvy_y_", "X": "rvy_x_"}


class ExtractError(Exception):
    """A clause or model file the extraction refuses."""


def code_mask(text):
    """Return the text with comments and string literals blanked (same length).

    Sail block comments nest.
    """
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                raise ExtractError("unterminated block comment")
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 1
        else:
            i += 1
    return "".join(out)


def match_brace(mask, open_pos):
    """Index of the brace closing the one at open_pos (in the mask)."""
    depth = 0
    for i in range(open_pos, len(mask)):
        c = mask[i]
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
            if depth == 0:
                if c != "}":
                    raise ExtractError(f"unbalanced brackets at offset {i}")
                return i
    raise ExtractError(f"no closing brace for offset {open_pos}")


def depth_at(mask, start, end):
    """Bracket depth of every position of mask[start:end], relative to start."""
    depths, d = [], 0
    for i in range(start, end):
        c = mask[i]
        if c in "{([":
            depths.append(d)
            d += 1
        elif c in "})]":
            d -= 1
            depths.append(d)
        else:
            depths.append(d)
    return depths


def line_of(text, pos):
    """Return the 1-based line number of offset pos in text."""
    return text.count("\n", 0, pos) + 1


def find_union_types(mask, name):
    """Return the operand types `union clause instruction` gives clause name."""
    m = re.search(
        rf"^union\s+clause\s+instruction\s*=\s*{re.escape(name)}\s*:\s*(.*)$",
        mask,
        re.M,
    )
    if not m:
        raise ExtractError(f"{name}: no `union clause instruction` in the clause file")
    t = m.group(1).strip()
    if t.startswith("(") and t.endswith(")"):
        t = t[1:-1]
    parts, d, cur = [], 0, ""
    for c in t:
        if c == "," and d == 0:
            parts.append(cur.strip())
            cur = ""
            continue
        d += c in "(["
        d -= c in ")]"
        cur += c
    if cur.strip():
        parts.append(cur.strip())
    return parts


def find_clause(text, mask, name):
    """Return the start, brace offsets and operand names of name's execute clause."""
    pat = re.compile(
        rf"^function\s+clause\s+execute\s*\(?\s*{re.escape(name)}\s*\(([^)]*)\)\s*\)?\s*=\s*\{{",
        re.M,
    )
    hits = list(pat.finditer(mask))
    if len(hits) != 1:
        raise ExtractError(f"{name}: {len(hits)} execute clauses found, expected 1")
    m = hits[0]
    open_pos = m.end() - 1
    close_pos = match_brace(mask, open_pos)
    args = [a.strip() for a in m.group(1).split(",")]
    return m.start(), open_pos, close_pos, args


def toplevel_defs(text, mask):
    """Name -> (start, end) of each top-level mapping/function (not clauses)."""
    defs = {}
    for m in re.finditer(
        r"^(mapping|function)\s+(?!clause\b)([A-Za-z_][A-Za-z0-9_']*)", mask, re.M
    ):
        name = m.group(2)
        j = m.end()
        eq = mask.find("=", j)
        k = eq + 1
        while k < len(mask) and mask[k] in " \t\n":
            k += 1
        if k < len(mask) and mask[k] == "{":
            end = match_brace(mask, k) + 1
        else:
            nl = re.compile(r"\n(?=\S)").search(mask, k)
            end = nl.start() if nl else len(mask)
        defs[name] = (m.start(), end)
    return defs


def rewrite_clause(name, text, mask, union_types):
    """Rewrite clause name as rvy_clause_<name>, or raise ExtractError."""
    start, open_pos, close_pos, args = find_clause(text, mask, name)
    if len(args) != len(union_types):
        raise ExtractError(
            f"{name}: {len(args)} operands in the clause, {len(union_types)} in the union"
        )
    body = text[open_pos + 1 : close_pos]
    bmask = mask[open_pos + 1 : close_pos]
    depths = depth_at(bmask, 0, len(bmask))
    regs = [a for a, t in zip(args, union_types) if t == "regidx"]
    others = [(a, t) for a, t in zip(args, union_types) if t != "regidx"]
    if "rd" not in regs:
        raise ExtractError(f"{name}: no rd operand")

    edits = []  # (start, end, replacement) in body coordinates
    # The one register write.
    writes = [
        m for m in re.finditer(r"(?<![\w'])([XY])\(\s*(\w+)\s*\)\s*=(?!=)", bmask)
    ]
    if len(writes) != 1:
        raise ExtractError(f"{name}: {len(writes)} register writes, expected 1")
    w = writes[0]
    if w.group(2) != "rd" or depths[w.start()] != 0:
        raise ExtractError(f"{name}: the write is not a top-level write of rd")
    pre = bmask[: w.start()].rstrip(" \t")
    if pre and not pre.endswith("\n") and not pre.rstrip().endswith(";"):
        raise ExtractError(f"{name}: the write does not start a statement")
    kind = w.group(1)
    edits.append((w.start(), w.end(), f"let rvy_rd : {WRITE_TYPE[kind]} ="))
    # Its statement must be the last before RETIRE_SUCCESS, which ends the body.
    semi = None
    for i in range(w.end(), len(bmask)):
        if bmask[i] == ";" and depths[i] == 0:
            semi = i
            break
    if semi is None:
        raise ExtractError(f"{name}: the write has no terminating ';'")
    tail = bmask[semi + 1 :]
    tm = re.fullmatch(r"\s*RETIRE_SUCCESS\s*", tail)
    if not tm:
        raise ExtractError(f"{name}: the write is not followed only by RETIRE_SUCCESS")
    rs = semi + 1 + tail.index("RETIRE_SUCCESS")
    edits.append((rs, rs + len("RETIRE_SUCCESS"), "rvy_rd"))
    # Register reads.
    params = []
    for m in re.finditer(r"(?<![\w'])([XY])\(\s*(\w+)\s*\)", bmask):
        if m.start() == w.start():
            continue
        k, r = m.group(1), m.group(2)
        if r not in regs or r == "rd":
            raise ExtractError(f"{name}: read {k}({r}) of a non-operand or of rd")
        p = READ_PREFIX[k] + r
        if (p, k) not in params:
            params.append((p, k))
        edits.append((m.start(), m.end(), p))
    # Refuse anything else.
    for ident in FORBIDDEN + regs:
        for m in re.finditer(rf"(?<![\w']){re.escape(ident)}(?![\w'])", bmask):
            if not any(s <= m.start() < e for s, e, _ in edits):
                raise ExtractError(
                    f"{name}: body uses `{ident}` at line {line_of(text, open_pos + 1 + m.start())}"
                )
    edits.sort()
    out, pos = [], 0
    for s, e, rep in edits:
        out.append(body[pos:s])
        out.append(rep)
        pos = e
    out.append(body[pos:])
    new_body = "".join(out)
    # Order the arguments as the clause's operands are ordered.
    order = {a: i for i, a in enumerate(args)}
    params.sort(key=lambda pk: (order[pk[0][len(READ_PREFIX[pk[1]]) :]], pk[1]))
    sig = [f"{p} : {WRITE_TYPE[k]}" for p, k in params]
    sig += [f"{a} : {t}" for a, t in others]
    ret = WRITE_TYPE[kind]
    first, last = line_of(text, start), line_of(text, close_pos)
    head = f"// {CLAUSE_FILE} lines {first}-{last}: {' '.join(mask[start:open_pos].split())}\n"
    fn = "{}function rvy_clause_{}({}) -> {} = {{{}}}\n".format(
        head, name, ", ".join(sig), ret, new_body
    )
    called = set(
        re.findall(r"(?<![\w'])([A-Za-z_][A-Za-z0-9_']*)\s*\(", code_mask(new_body))
    )
    return fn, [(p, k) for p, k in params] + [(a, t) for a, t in others], ret, called


def entry_for(name, params, ret):
    """rvy_ref_c_<name>: capability operands as {tag, metadata, address}."""
    sig, call, n = [], [], 0
    for p, k in params:
        if k == "Y":
            n += 1
            sig.append(f"tag{n} : bool, meta{n} : xlenbits, addr{n} : xlenbits")
            call.append(f"bitsToCap(tag{n}, meta{n} @ addr{n})")
        elif k == "X":
            v = p[len("rvy_x_") :] + "_val"
            sig.append(f"{v} : xlenbits")
            call.append(v)
        else:
            sig.append(f"{p} : {k}")
            call.append(p)
    body = "rvy_clause_{}({})".format(name, ", ".join(call))
    if ret == "Capability":
        rt, body = "RvyCapOut", f"rvy_out({body})"
    else:
        rt = ret
    return "RVY_ATTR_C\nfunction rvy_ref_c_{}({}) -> {} =\n  {}\n".format(
        name.lower(), ", ".join(sig), rt, body
    )


def read_model(args, rev):
    """(commit, {path: bytes}) for the clause file."""
    paths = [CLAUSE_FILE]
    if args.model_files:
        data = {}
        for p in paths:
            with open(os.path.join(args.model_files, p), "rb") as f:
                data[p] = f.read()
        return None, data
    commit = subprocess.run(
        ["git", "-C", args.model, "rev-parse", "--verify", rev + "^{commit}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    data = {}
    for p in paths:
        data[p] = subprocess.run(
            ["git", "-C", args.model, "show", f"{commit}:{p}"],
            check=True,
            capture_output=True,
        ).stdout
    return commit, data


def sha(b):
    """Return the sha256 of b as hex."""
    return hashlib.sha256(b).hexdigest()


def generate(commit, files):
    """Return rvy_entry.sail made from the model files and the template."""
    text = files[CLAUSE_FILE].decode("utf-8")
    mask = code_mask(text)
    defs = toplevel_defs(text, mask)
    fns, entries, deps, seen = [], [], [], set()
    for name in CLAUSES:
        fn, params, ret, called = rewrite_clause(
            name, text, mask, find_union_types(mask, name)
        )
        fns.append(fn)
        entries.append(entry_for(name, params, ret))
        todo = sorted(c for c in called if c in defs)
        while todo:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            s, e = defs[c]
            deps.append(
                (
                    s,
                    c,
                    f"// {CLAUSE_FILE} lines {line_of(text, s)}-{line_of(text, e)}: {c} (called from an extracted clause)\n{text[s:e].rstrip()}\n",
                )
            )
            sub = set(
                re.findall(r"(?<![\w'])([A-Za-z_][A-Za-z0-9_']*)\s*\(", mask[s:e])
            )
            todo += sorted(x for x in sub if x in defs and x not in seen)
    deps.sort()
    with open(TEMPLATE, "rb") as f:
        tmpl_b = f.read()
    tmpl = tmpl_b.decode("utf-8")
    for marker in ("@RVY_CLAUSES@", "@RVY_CLAUSE_ENTRIES@"):
        if tmpl.count(f"\n{marker}\n") != 1:
            raise ExtractError(
                f"template: marker {marker} must appear once on its own line"
            )
    banner = [
        "// GENERATED by formal/sailref/extract_clauses.py from rvy_entry.sail.in and",
        "// the CHERI Alliance Sail model. Do not edit; edit the template or the",
        "// script and run `extract_clauses.py generate`. `extract_clauses.py check`",
        "// fails if this file is not what the model at the commit below gives.",
        "// rvy-model-commit: %s" % (commit or "unknown"),
    ]
    for p in sorted(files):
        banner.append(f"// rvy-model-file: {p} sha256 {sha(files[p])}")
    banner.append(f"// rvy-template: rvy_entry.sail.in sha256 {sha(tmpl_b)}")
    banner.append("// rvy-clauses: {}".format(" ".join(CLAUSES)))
    clauses = "// ---- Extracted from the model (rewritten as described above) ----\n\n"
    clauses += "".join(d.rstrip("\n") + "\n\n" for _, _, d in deps)
    clauses += "\n".join(fns).rstrip("\n")
    ents = "// ---- One entry per extracted clause ----\n\n" + "\n".join(
        entries
    ).rstrip("\n")
    lines = tmpl.split("\n")
    # The banner goes after the template's licence header (its first blank line).
    cut = lines.index("")
    out = (
        "\n".join(lines[:cut])
        + "\n\n"
        + "\n".join(banner)
        + "\n"
        + "\n".join(lines[cut:])
    )
    out = out.replace("\n@RVY_CLAUSES@\n", "\n" + clauses + "\n")
    out = out.replace("\n@RVY_CLAUSE_ENTRIES@\n", "\n" + ents + "\n")
    return out


def split(commit, files, names, toplevel_attr):
    """Option (c): each named clause as a function of its own, body verbatim.

    rvy_exec_<NAME>(operands) -> ExecutionResult is the clause with nothing
    rewritten: it still reads and writes the model's registers. It is meant to
    be compiled after every file of the model, with an entry that calls it
    instead of `execute`.
    """
    text = files[CLAUSE_FILE].decode("utf-8")
    mask = code_mask(text)
    out = [
        "// GENERATED by extract_clauses.py split: execute clauses of the model as",
        "// functions of their own, bodies verbatim.",
        "// rvy-model-commit: %s" % (commit or "unknown"),
    ]
    for p in sorted(files):
        out.append(f"// rvy-model-file: {p} sha256 {sha(files[p])}")
    out.append("")
    for name in names:
        start, open_pos, close_pos, args = find_clause(text, mask, name)
        types = find_union_types(mask, name)
        if len(args) != len(types):
            raise ExtractError(f"{name}: operand count differs from the union")
        sig = ", ".join(f"{a} : {t}" for a, t in zip(args, types))
        out.append(
            f"// {CLAUSE_FILE} lines {line_of(text, start)}-{line_of(text, close_pos)}"
        )
        out.append(
            f"function rvy_exec_{name}({sig}) -> ExecutionResult = {text[open_pos : close_pos + 1]}"
        )
        out.append("")
        out.append(toplevel_attr)
        out.append(
            "function rvy_exec_entry_{}({}) -> ExecutionResult = rvy_exec_{}({})".format(
                name.lower(), sig, name, ", ".join(args)
            )
        )
        out.append("")
    return "\n".join(out)


def parse_header(entry_text):
    """Return the model commit and file hashes an rvy_entry.sail records."""
    commit = None
    hashes = {}
    for m in re.finditer(r"^// rvy-model-commit: (\S+)$", entry_text, re.M):
        commit = m.group(1)
    for m in re.finditer(
        r"^// rvy-model-file: (\S+) sha256 ([0-9a-f]{64})$", entry_text, re.M
    ):
        hashes[m.group(1)] = m.group(2)
    return commit, hashes


def write_manifest(path, mode, commit, files, out_path, out_text, status):
    """Write the run's JSON manifest to path, if a path is given."""
    if not path:
        return
    with open(path, "w") as f:
        json.dump(
            {
                "mode": mode,
                "status": status,
                "model_commit": commit,
                "model_files": {p: sha(b) for p, b in sorted(files.items())},
                "template": {
                    "path": TEMPLATE,
                    "sha256": sha(open(TEMPLATE, "rb").read()),
                },
                "script": {
                    "path": os.path.abspath(__file__),
                    "sha256": sha(open(os.path.abspath(__file__), "rb").read()),
                },
                "output": {"path": out_path, "sha256": sha(out_text.encode("utf-8"))},
                "clauses": CLAUSES,
            },
            f,
            indent=2,
        )
        f.write("\n")


def main():
    """Run the command line; return the exit status."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=["generate", "check", "split"])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--model", help="git work tree of the Sail model")
    src.add_argument(
        "--model-files", help="plain directory holding the model's files (check)"
    )
    ap.add_argument("--rev", default=None, help="model commit (generate; default HEAD)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output file (generate)")
    ap.add_argument(
        "--entry", default=DEFAULT_OUT, help="committed file to check (check)"
    )
    ap.add_argument(
        "--manifest", help="write a JSON record of what was read and produced"
    )
    ap.add_argument(
        "--clauses", default="YADD", help="split: clause names, comma-separated"
    )
    ap.add_argument(
        "--attr",
        default="$[sv_toplevel { finish = false, inout_regs = true }]",
        help="split: attribute line put before each entry",
    )
    args = ap.parse_args()
    try:
        if args.mode == "split":
            commit, files = read_model(args, args.rev or "HEAD")
            out = split(
                commit, files, [c for c in args.clauses.split(",") if c], args.attr
            )
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(out)
            print(
                f"extract_clauses: wrote {args.out} (split {args.clauses}, model {commit})"
            )
            return 0
        if args.mode == "generate":
            if args.model_files:
                raise ExtractError(
                    "generate needs --model (a git work tree): the commit is recorded"
                )
            commit, files = read_model(args, args.rev or "HEAD")
            out = generate(commit, files)
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(out)
            write_manifest(
                args.manifest, "generate", commit, files, args.out, out, "written"
            )
            print(
                f"extract_clauses: wrote {args.out} ({len(CLAUSES)} clauses, model {commit})"
            )
            return 0
        with open(args.entry, encoding="utf-8") as f:
            committed = f.read()
        commit, hashes = parse_header(committed)
        if not hashes or (args.model and not commit):
            raise ExtractError(
                f"{args.entry} has no rvy-model-commit/rvy-model-file header"
            )
        commit_read, files = read_model(args, commit)
        if commit_read is None:
            commit_read = commit  # --model-files: the hashes pin the content
        bad = [p for p in hashes if p not in files or sha(files[p]) != hashes[p]]
        if bad or set(files) != set(hashes):
            for p in sorted(set(bad) | (set(files) ^ set(hashes))):
                print(
                    f"extract_clauses: model file {p}: recorded {hashes.get(p)}, read {sha(files[p]) if p in files else None}",
                    file=sys.stderr,
                )
            write_manifest(
                args.manifest,
                "check",
                commit_read,
                files,
                args.entry,
                committed,
                "model-differs",
            )
            return 1
        out = generate(commit_read, files)
        if out != committed:
            sys.stdout.writelines(
                difflib.unified_diff(
                    committed.splitlines(True),
                    out.splitlines(True),
                    args.entry + " (committed)",
                    args.entry + " (from the model)",
                )
            )
            write_manifest(
                args.manifest, "check", commit_read, files, args.entry, out, "differs"
            )
            print(
                f"extract_clauses: {args.entry} differs from what the model at {commit_read} gives",
                file=sys.stderr,
            )
            return 1
        write_manifest(
            args.manifest, "check", commit_read, files, args.entry, out, "equal"
        )
        print(
            f"extract_clauses: {args.entry} equals the extraction from model {commit_read} ({CLAUSE_FILE} sha256 {sha(files[CLAUSE_FILE])})"
        )
        return 0
    except (ExtractError, subprocess.CalledProcessError, OSError, ValueError) as e:
        print(f"extract_clauses: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
