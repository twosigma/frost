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

"""Compare every IF/PC output and next-state bit with the prior control cones.

The PC controller remains inside the real IF instance. Other child boundaries
are shared arbitrary inputs, and every value sent to them is compared. The
proof pairs all stored state without assumptions about reachable states.

The pinned reference commit (0e1469953) predates the split of
fetch_pc_decoupled.i_span_btb_fire into i_f0_span_btb_fire and
i_collapsed_span_btb_fire (commit 067ef4871); the comparison last passed at
8f9188a5f.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
# Pinned historical if_stage.sv reference (last proved against fetch_pc_decoupled
# at 8f9188a5f, before 067ef4871 split i_span_btb_fire into live and collapsed ports).
REFERENCE = "0e1469953642bd1ccc16a1872f3443df3b4f76fa"
LAST_COMPATIBLE_COMMIT = "8f9188a5f"
IF = "hw/rtl/cpu_and_mem/cpu/if_stage/if_stage.sv"
FETCH_PC = "hw/rtl/cpu_and_mem/cpu/if_stage/fetch_pc_decoupled.sv"
sys.path.insert(0, str(ROOT / "tests"))
from test_yosys_equivalence import (  # noqa: E402
    check_interface,
    paired_transition,
    run_yosys,
)
from test_run_yosys import _blank_strings_and_comments  # noqa: E402
from slang_frontend import top_cases, UNROLL_LIMIT  # noqa: E402


def check_reference_interface(root=ROOT):
    """Verify the pinned reference commit is present and port-compatible with HEAD."""
    check = subprocess.run(
        ["git", "rev-parse", "--verify", f"{REFERENCE}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        raise RuntimeError(
            f"pinned reference commit {REFERENCE} is not present in git history"
        )
    ref_if = _blank_strings_and_comments(
        subprocess.check_output(["git", "show", f"{REFERENCE}:{IF}"], cwd=root).decode()
    )
    fetch_pc_text = _blank_strings_and_comments((root / FETCH_PC).read_text())
    header = re.search(r"\bmodule\s+fetch_pc_decoupled\b[^;]*;", fetch_pc_text)
    has_legacy_port = header is not None and re.search(
        r"\binput\b[^,;()]*\bi_span_btb_fire\s*(?:=|,|\))", header[0]
    )
    if re.search(r"\.i_span_btb_fire\s*\(", ref_if) and not has_legacy_port:
        raise RuntimeError(
            f"pinned reference {REFERENCE[:9]} ({IF}) connects .i_span_btb_fire "
            f"on fetch_pc_decoupled, which is absent in {FETCH_PC} "
            f"(split into i_f0_span_btb_fire and i_collapsed_span_btb_fire after "
            f"{LAST_COMPATIBLE_COMMIT}); update REFERENCE or check out "
            f"{LAST_COMPATIBLE_COMMIT} to run this comparison"
        )


def prove(mutation=False, external_tage_fold=False, btb_bits=8):
    """Prove the complete transition, including reset and inactive payloads.

    The reference fixes its fast BTB at 256 entries. btb_bits gives both sides
    one index width: 8 for that size, 9 for 512 entries.
    """
    check_reference_interface(ROOT)
    name = "mutation" if mutation else "reference"
    if external_tage_fold:
        name += "_external_fold"
    if btb_bits != 8:
        name += f"_btb_{1 << btb_bits}"
    work = ROOT / "sim_build/fetch_pc_controls" / name
    work.mkdir(parents=True, exist_ok=True)
    (unit,) = next(
        c.units for c in top_cases(ROOT) if c.name == "synthesis/generic/platform_top"
    )
    models = []
    hashes = {}
    for kind in ("gold", "gate"):
        source = (
            subprocess.check_output(
                ["git", "show", f"{REFERENCE}:{IF}"], cwd=ROOT
            ).decode()
            if kind == "gold"
            else (ROOT / IF).read_text()
        )
        if kind == "gold":
            before = "localparam int unsigned BtbIndexBits = 8;"
            assert source.count(before) == 1
            source = source.replace(before, before.replace("8", str(btb_bits)))
            # The BTB and the PC controller both take their size from it.
            assert source.count(".BTB_INDEX_BITS(BtbIndexBits),") == 2
        if kind == "gate" and mutation:
            before = "f1_req_q.btb_taken && f1_req_q.btb_is_span && !f1_btb_ok;"
            assert source.count(before) == 1
            source = source.replace(
                before, "f1_req_q.btb_taken && !f1_req_q.btb_is_span && !f1_btb_ok;"
            )
        path = work / f"{kind}.sv"
        path.write_text(source)
        hashes[kind] = hashlib.sha256(source.encode()).hexdigest()
        sources = [str(path) if Path(s) == ROOT / IF else s for s in unit.sources]
        argfile = work / f"{kind}.f"
        argfile.write_text(
            shlex.join(
                [
                    "--top",
                    "if_stage",
                    f"-GUSE_EXTERNAL_TAGE_FOLD={int(external_tage_fold)}",
                    *([] if kind == "gold" else [f"-GFAST_BTB_INDEX_BITS={btb_bits}"]),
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
                "hierarchy -check -top if_stage",
                "proc -norom",
                "select -set children if_stage/c:* if_stage/c:pc_controller_inst %d %M",
                "blackbox @children",
                "select -clear",
                "flatten",
                "expose -evert if_stage/c:*",
                "hierarchy -top if_stage",
                "opt_clean",
                "dffunmap",
                "check -assert",
                "select -assert-none t:$assert t:$assume t:$check t:$mem*",
                f"write_json {work}/{kind}.json",
            ],
            ROOT,
            900,
        )
        assert rc == 0, tail
        models.append(
            json.loads((work / f"{kind}.json").read_text())["modules"]["if_stage"]
        )
    gold, gate = models
    rows = [len(m["ports"]["u_fetch_btb_2w.i_pc_even_idx"]["bits"]) for m in models]
    assert rows == [btb_bits - 1] * 2, f"fast BTB row index bits: {rows}"
    output_bits = check_interface(gold, gate)
    paired, free_gold, free_gate = paired_transition(gold, gate)
    assert free_gold == free_gate == 0, (free_gold, free_gate)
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
            "miter -equiv -flatten -make_outcmp -ignore_gold_x gold gate miter",
            "hierarchy -top miter",
            "check -assert",
            "select -assert-none t:$assert t:$assume t:$check t:$any* t:$mem* t:$ff t:$*dff* t:$*latch*",
            "opt_merge -keepdc",
            "opt_expr -keepdc",
            "opt_clean",
            "xprop -required -formal -assume-def-inputs",
            "setattr -unset keep",
            "opt -full -keepdc",
            f"sat -verify -set-assumes -prove trigger 0 -show-inputs -dump_json {witness} miter",
        ],
        ROOT,
        1800,
    )
    if mutation:
        assert rc != 0 and witness.exists(), tail
    else:
        assert rc == 0 and not witness.exists(), tail
    result = dict(
        reference=REFERENCE,
        parameters={
            "USE_EXTERNAL_TAGE_FOLD": int(external_tage_fold),
            "FAST_BTB_INDEX_BITS": btb_bits,
        },
        source_sha256=hashes,
        paired_state_bits=paired,
        unmatched_gold=free_gold,
        unmatched_gate=free_gate,
        boundary_output_bits=output_bits,
        proved=not mutation,
        mutation_caught=mutation,
    )
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mutation", action="store_true")
    parser.add_argument("--external-tage-fold", action="store_true")
    parser.add_argument(
        "--fast-btb-index-bits",
        type=int,
        choices=(8, 9),
        default=8,
        help="fast BTB size of both IFs: 8 for 256 entries, 9 for 512",
    )
    args = parser.parse_args()
    prove(args.mutation, args.external_tage_fold, args.fast_btb_index_bits)
