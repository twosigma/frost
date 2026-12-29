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

"""Check a queue refactor with identical state over every state and input.

This composes an implementation-only refactor with the representation proof.
The reference is an exact source snapshot from that proof; both hashes are saved.
No occupancy, one-hot, headroom, or selected-shape assumptions are used here.
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "formal"))
from check_fetch_queue_refinement import (  # noqa: E402
    FAULT_BIT,
    QUEUE,
    elaborate,
    esc,
    expose_transition,
    flop_bits,
    match_state,
    run_yosys,
)


def queue_widths(module):
    """Read the four-parcel input and the metadata of one fetch window."""
    ports = module["ports"]
    width, remainder = divmod(len(ports["i_push_parcels"]["bits"]), 4)
    meta = len(ports["i_push_meta"]["bits"])
    if remainder or not width or not meta:
        raise ValueError("invalid queue port widths")
    return width, meta


def prove(reference, name, width, meta, actual, raw):
    """Compare all outputs and all next-state bits under an exact state pairing."""
    work = ROOT / "sim_build/fetch_queue_transition" / name
    work.mkdir(parents=True, exist_ok=True)
    if actual:
        # Extract the queue instantiated by the current fetch stage. Metadata
        # includes both indirect targets and varies with the predictor.
        instance = work / "instance"
        instance.mkdir(exist_ok=True)
        width, meta = queue_widths(elaborate(instance, "gate", actual=True))
    parameters = (
        f"-GPARCEL_WIDTH={width} -GMETA_WIDTH={meta} -GPREPARED_DRAIN={int(not raw)}"
    )
    if actual:
        parameters += (
            f" -GSTOP_META_THRESH=7 -GCTL_RAW_LOW={width - 16} -GCTL_FAULT={FAULT_BIT}"
            f" -GCTL_ALLOWS_SLOT2={width - 17} -GCTL_SLOT2_START={width - 18}"
            f" -GCTL_CONTROL={width - 20}"
        )
    modules = []
    hashes = {}
    for kind, source in (("gold", reference), ("gate", ROOT / QUEUE)):
        snapshot = work / f"{kind}.sv"
        snapshot.write_bytes(source.read_bytes())
        hashes[kind] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        rc, tail = run_yosys(
            work,
            f"elaborate_{kind}",
            [
                f"read_slang --top fetch_parcel_queue --single-unit -DSYNTHESIS {parameters} {ROOT}/hw/rtl/lib/ram/sdp_dist_ram.sv {snapshot}",
                "hierarchy -top fetch_parcel_queue",
                "proc",
                "flatten",
                "opt_clean",
                "memory_collect",
                "memory_map -keepdc",
                "dffunmap",
                "opt_clean",
                "check -assert",
                f"write_json {work}/{kind}.json",
            ],
            ROOT,
            600,
        )
        assert rc == 0, tail
        modules.append(
            json.loads((work / f"{kind}.json").read_text())["modules"][
                "fetch_parcel_queue"
            ]
        )
        observed = queue_widths(modules[-1])
        if observed != (width, meta):
            raise ValueError(
                f"{kind} queue widths {observed} differ from requested {(width, meta)}"
            )
    states = [flop_bits(m) for m in modules]
    paired = match_state(*modules, *states)
    assert set(paired) == set(states[0]), (
        "unmatched gold",
        len(set(states[0]) - set(paired)),
    )
    assert set(paired.values()) == set(states[1]), (
        "unmatched gate",
        len(set(states[1]) - set(paired.values())),
    )
    for i, m in enumerate(modules):
        expose_transition(
            m,
            states[i],
            list(paired) if i == 0 else list(paired.values()),
            [],
            0,
            reference=i == 0,
        )
    gold, gate = modules
    inputs = {
        n: len(p["bits"]) for n, p in gold["ports"].items() if p["direction"] == "input"
    }
    assert inputs == {
        n: len(p["bits"]) for n, p in gate["ports"].items() if p["direction"] == "input"
    }
    sv = (
        "module step_equivalence(\n"
        + ",\n".join(f"input wire [{w - 1}:0] {esc(n)}" for n, w in inputs.items())
        + ",output wire equal);\n"
    )
    for tag, m in zip(("g", "c"), modules, strict=True):
        connections = []
        for n, p in m["ports"].items():
            if p["direction"] == "input":
                connections.append(f".{esc(n)}({esc(n)})")
            else:
                sv += f"wire [{len(p['bits']) - 1}:0] {esc(tag + '_' + n)};\n"
                connections.append(f".{esc(n)}({esc(tag + '_' + n)})")
        sv += (
            ("gold" if tag == "g" else "gate")
            + " "
            + tag
            + "("
            + ",\n".join(connections)
            + ");\n"
        )
    sv += (
        "assign equal = "
        + " &&\n".join(
            f"({esc('g_' + n)} == {esc('c_' + n)})"
            for n, p in gold["ports"].items()
            if p["direction"] == "output"
        )
        + ";\nendmodule\n"
    )
    (work / "miter.sv").write_text(sv)
    (work / "transition.json").write_text(
        json.dumps({"modules": {"gold": gold, "gate": gate}})
    )
    rc, tail = run_yosys(
        work,
        "prove",
        [
            f"read_json {work}/transition.json",
            f"read_slang --top step_equivalence --single-unit {work}/miter.sv",
            "prep -top step_equivalence -flatten",
            "check -assert",
            "select -assert-none t:$*dff* t:$mem*",
            "setattr -unset keep",
            "xprop -required -formal -assume-def-inputs",
            "opt -full -keepdc",
            f"sat -verify -set-assumes -prove equal 1 -show-inputs -show-outputs -dump_json {work}/counterexample.json step_equivalence",
        ],
        ROOT,
        1800,
    )
    assert rc == 0, tail
    record = dict(
        proved=True,
        parcel_width=width,
        meta_width=meta,
        reference=str(reference),
        source_sha256=hashes,
        paired_state_bits=len(paired),
        unmatched_gold=0,
        unmatched_gate=0,
        input_assumptions=0,
        domain="all states and all inputs, including invalid encodings",
    )
    (work / "result.json").write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps(record), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--width", type=int, default=4)
    parser.add_argument("--meta", type=int, default=4)
    parser.add_argument("--actual", action="store_true")
    parser.add_argument("--raw", action="store_true")
    args = parser.parse_args()
    prove(args.reference, args.name, args.width, args.meta, args.actual, args.raw)
