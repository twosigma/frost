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

"""Check the provider selector replicas at every hart child boundary."""

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "formal"))
from check_fetch_queue_refinement import (  # noqa: E402
    esc,
    expose_transition,
    flop_bits,
    git_source,
    match_state,
    probe,
    run_yosys,
    top_cases,
    UNROLL_LIMIT,
    REFERENCE_BY_PATH,
)

HART = "hw/rtl/cpu_top/frost_hart.sv"
OWNER = "hw/rtl/cpu_top/frost_fetch_owner.sv"


def prove(mutation=False):
    """Prove reset, inductive selector equality and all parent observations."""
    work = (
        ROOT
        / "sim_build/fetch_provider_equivalence"
        / ("mutation" if mutation else "reference")
    )
    work.mkdir(parents=True, exist_ok=True)
    (unit,) = next(
        c.units for c in top_cases(ROOT) if c.name == "synthesis/generic/platform_top"
    )
    modules = []
    for kind in ("gold", "gate"):
        source = git_source(HART) if kind == "gold" else (ROOT / HART).read_text()
        owner = git_source(OWNER) if kind == "gold" else (ROOT / OWNER).read_text()
        if kind == "gold":
            # Use one two-word selector for payload, validation and drain.
            # Keep the owner's hold, reload and bypass logic inside the proof.
            source = source.replace("  logic [1:0] provider_ctl_q, provider_btb_q;", "")
            for net in ("provider_btb_q", "provider_ctl_q"):
                source = source.replace(f".o_{net}({net}),", "")
                source = source.replace(net + "[", "provider_q[")
                assert net not in source
                owner = "".join(
                    line for line in owner.splitlines(keepends=True) if net not in line
                )
        if mutation and kind == "gate":
            needle = "provider_ctl_q <= i_provider_sel;"
            assert owner.count(needle) == 1
            owner = owner.replace(needle, "provider_ctl_q <= ~i_provider_sel;")
        path = work / f"{kind}.sv"
        path.write_text(source)
        owner_path = work / f"{kind}_owner.sv"
        owner_path.write_text(owner)
        replacements = {ROOT / HART: str(path), ROOT / OWNER: str(owner_path)}
        sources = [replacements.get(Path(s), s) for s in unit.sources]
        assert all(sources.count(p) == 1 for p in replacements.values())
        argfile = work / f"{kind}.f"
        argfile.write_text(
            shlex.join(
                [
                    "--top",
                    "frost_hart",
                    "--no-synthesis-define",
                    "--no-proc",
                    "--best-effort-hierarchy",
                    f"--unroll-limit={UNROLL_LIMIT}",
                    *unit.options,
                    *sources,
                ]
            )
            + "\n"
        )
        rc, tail = run_yosys(
            work,
            f"elaborate_{kind}",
            [
                f"read_slang -f {argfile}",
                "hierarchy -check -top frost_hart",
                "proc -norom",
                "flatten frost_hart/c:u_fetch_owner",
                "expose -evert frost_hart/c:*",
                "hierarchy -top frost_hart",
                "flatten",
                "opt_clean",
                "dffunmap",
                "check -assert",
                f"write_json {work}/{kind}.json",
            ],
            ROOT,
            600,
        )
        assert rc == 0, tail
        modules.append(
            json.loads((work / f"{kind}.json").read_text())["modules"]["frost_hart"]
        )
    gold, gate = modules
    states = [flop_bits(m) for m in modules]
    paired = match_state(gold, gate, *states)
    free = [
        sorted(set(states[0]) - set(paired)),
        sorted(set(states[1]) - set(paired.values())),
    ]
    assert not free[0], free[0]
    assert len(free[1]) == 4, free[1]
    for nxt, suffix in ((False, "q"), (True, "d")):
        probe(gold, states[0], "provider_q", f"selector_{suffix}", nxt)
        for net in ("provider_ctl_q", "provider_btb_q"):
            probe(gate, states[1], net, f"{net}_{suffix}", nxt)
    assert set(free[1]) == set(
        gate["ports"]["provider_ctl_q_q"]["bits"]
        + gate["ports"]["provider_btb_q_q"]["bits"]
    )
    for i, module in enumerate(modules):
        expose_transition(
            module,
            states[i],
            list(paired) if i == 0 else list(paired.values()),
            free[i],
            len(free[1 - i]),
            reference=i == 0,
        )
    inputs = {
        n: len(p["bits"])
        for m in modules
        for n, p in m["ports"].items()
        if p["direction"] == "input"
    }
    assert all(n in gold["ports"] and n in gate["ports"] for n in inputs)
    sv = "module proof(\n" + ",\n".join(
        f"input wire [{w - 1}:0] {esc(n)}" for n, w in inputs.items()
    )
    sv += ",output wire proof_base, output wire proof_step);\n"
    for tag, module in zip(("g", "c"), modules, strict=True):
        connects = []
        for n, p in module["ports"].items():
            if p["direction"] == "input":
                connects.append(f".{esc(n)}({esc(n)})")
            else:
                sv += f"wire [{len(p['bits']) - 1}:0] {esc(tag + '_' + n)};\n"
                connects.append(f".{esc(n)}({esc(tag + '_' + n)})")
        sv += (
            ("gold" if tag == "g" else "gate")
            + " "
            + tag
            + "("
            + ",\n".join(connects)
            + ");\n"
        )
    for suffix in ("q", "d"):
        sv += f"wire relation_{suffix} = (g_selector_{suffix} == c_provider_ctl_q_{suffix}) && (g_selector_{suffix} == c_provider_btb_q_{suffix});\n"
    compare = [
        n
        for n, p in gold["ports"].items()
        if p["direction"] == "output" and not n.startswith("selector_")
    ]
    sv += (
        "wire equal = "
        + " &&\n".join(f"({esc('g_' + n)} == {esc('c_' + n)})" for n in compare)
        + ";\n"
    )
    sv += "assign proof_base = !i_rst || relation_d;\n"
    sv += "assign proof_step = !relation_q || (relation_d && equal);\nendmodule\n"
    (work / "miter.sv").write_text(sv)
    (work / "transition.json").write_text(
        json.dumps({"modules": {"gold": gold, "gate": gate}})
    )
    witness = work / "counterexample.json"
    witness.unlink(missing_ok=True)
    rc, tail = run_yosys(
        work,
        "prove",
        [
            f"read_json {work}/transition.json",
            f"read_slang --top proof --single-unit {work}/miter.sv",
            "prep -top proof -flatten",
            "check -assert",
            "select -assert-none t:$*dff* t:$mem*",
            "xprop -required -formal -assume-def-inputs",
            "opt -full -keepdc",
            f"sat -verify -set-assumes -prove proof_base 1 -dump_json {witness} proof",
            f"sat -verify -set-assumes -prove proof_step 1 -dump_json {witness} proof",
        ],
        ROOT,
        600,
    )
    if mutation:
        assert rc != 0 and witness.exists(), tail
    else:
        assert rc == 0 and not witness.exists(), tail
    record = dict(
        reference=REFERENCE_BY_PATH[HART],
        source_sha256={
            kind: hashlib.sha256((work / f"{kind}.sv").read_bytes()).hexdigest()
            for kind in ("gold", "gate", "gold_owner", "gate_owner")
        },
        proved=not mutation,
        mutation_caught=mutation,
        paired_state_bits=len(paired),
        related_gate_bits=len(free[1]),
        unmatched_gold=0,
        unmatched_gate=0,
    )
    (work / "result.json").write_text(json.dumps(record, indent=2) + "\n")
    print(record, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mutation", action="store_true")
    prove(parser.parse_args().mutation)
