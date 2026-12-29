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

"""Plan, lint and verify isolated coupled timing fixtures."""

import argparse
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fpga.ooc import manifest as mf
from fpga.ooc.variants import (
    TOPS,
    Case,
    comparisons,
    controls,
    focused,
    matrix,
    require,
)


def lint(root, c, f, modules, omit_override=False):
    """Run the repository's strict Slang frontend on a fresh external stage."""
    sys.path.insert(0, str(root / "tests"))
    import slang_frontend as sf

    with tempfile.TemporaryDirectory(prefix="frost-ooc-") as directory:
        temp = Path(directory)
        plan = mf.stage(root, temp, c, f, modules)
        if omit_override:
            require(c.h == 3 and c.keys == 1, "ignored-option control")
            name = next(name for name in plan["edits"] if name.endswith("/if_stage.sv"))
            (temp / name).write_bytes((root / name).read_bytes())
        probe = temp / "checks.sv"
        probe.write_text(mf.probe_source(mf.owner_checks(c, f, plan)))
        opts = (
            "-DSYNTHESIS",
            "-DYOSYS",
            *("-D" + d for d in plan["defines"]),
            *("-I" + str(temp / p) for p in plan["incdirs"]),
        )
        src = [str(temp / p) for p in plan["sources"]]
        src.insert(-1, str(root / "tests/slang/xilinx_primitives.sv"))
        if c.h == 7:
            stub = temp / "clock.sv"
            stub.write_bytes((mf.HERE / "lint/clock.sv.in").read_bytes())
            src.insert(-1, str(stub))
        src.append(str(probe))
        staged = mf.hashes(temp, plan["sources"])
        name = (
            f"synthesis/ooc/{c.top}/div{c.div}/"
            + mf.digest(mf.canonical([asdict(c), staged]))[:12]
        )
        result = sf.run_case(
            sf.SlangCase(
                name,
                c.top,
                (sf.ReadUnit(opts, tuple(src)),),
                tuple(tuple(p.split("=")) for p in plan["generics"]),
            )
        )
        if omit_override:
            require(
                result["returncode"]
                and "Build failed: 2 errors, 0 warnings" in result["output"]
                and sum("EFFECTIVE_OWNER_MISMATCH" in err for err in result["errors"])
                == 2
                and "EFFECTIVE_OWNER_MISMATCH immu.FETCH_PAGE_KEYS requested 1, effective 2"
                in result["output"]
                and "immu.TwoKeys requested 0, effective 1" in result["output"],
                result["output"][-3000:],
            )
            print(
                name,
                "EFFECTIVE_OWNER_MISMATCH hart/cpu_inst/if_stage_inst/u_immu.FETCH_PAGE_KEYS requested 1, effective 2, TwoKeys=1, gen_saved_window, saved_q.vpn/ppn0/ppn1, saved_valid_q, saved_mru_q",
                flush=True,
            )
            return
        if (
            result["returncode"]
            or result["errors"]
            or "warning:" in result["output"].lower()
        ):
            raise ValueError(result["output"][-8000:])
        print(name, "PASS", plan["counts"], flush=True)


def main():
    """Dispatch one explicit case or a deterministic frontend sweep."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "lint",
            "headers",
            "matrix",
            "edges",
            "plan",
            "inventory",
            "bind",
            "seal",
            "ignored-option",
            "calibration",
        ),
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--lock", type=Path, default=mf.HERE / "interfaces.lock")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--mem", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--role")
    parser.add_argument("--comparison")
    parser.add_argument("--side", choices=("parent", "candidate"))
    parser.add_argument(
        "--all",
        action="store_true",
        help="all 33 shapes per rate (lint also covers the focused views)",
    )
    parser.add_argument(
        "--controls", action="store_true", help="cross supported feature controls"
    )
    parser.add_argument("--id", dest="h", type=int, choices=range(1, len(TOPS)))
    parser.add_argument(
        "--threads",
        type=int,
        choices=mf.THREADS,
        help="synthesis threads a plan records (default 2)",
    )
    for key in sorted(asdict(Case(1)).keys() - {"h"}):
        kwargs = (
            dict(action="store_true")
            if key in ("split", "dual", "por", "strict", "trap")
            else dict(type=int)
        )
        parser.add_argument(
            "--" + key.replace("_", "-"), default=argparse.SUPPRESS, **kwargs
        )
    parser.add_argument(
        "--approved",
        help=(
            "independently approved SHA-256 of receipts.json for bind, "
            "or manifest.json for inventory and seal"
        ),
    )
    parser.add_argument("--discovery", type=Path)
    parser.add_argument("--map", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--dictionary", type=Path)
    parser.add_argument("--driver", type=Path)
    parser.add_argument("--wrapper", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    require(args.threads is None or args.action == "plan", "--threads is for plan")
    if args.action in ("inventory", "seal", "bind", "calibration"):
        require(args.out is not None, "--out")
        if args.action == "inventory":
            mf.inventory(args.out.resolve(), args.approved, before=True)
        elif args.action == "calibration":
            mf.calibration(args, root)
        else:
            from fpga.ooc import pair

            if args.action == "bind":
                pair.bind(args, root)
            else:
                pair.seal(args.out.resolve(), args.approved)
        return
    if args.action == "headers":
        for name, (path, sha) in sorted(mf.check_lock(root, None)[2].items()):
            print(name, path, sha)
        return
    f, modules, _ = mf.check_lock(root, args.lock)
    kw = {k: v for k, v in vars(args).items() if k in asdict(Case(1)) and v is not None}
    if args.action == "ignored-option":
        require(not kw and f.has_keys, "requires a supporting receiver")
        for n, fault in ((None, False), (2, False), (1, False), (1, True), (1, False)):
            lint(root, Case(3, keys=n), f, modules, fault)
        return
    if args.h:
        require(not args.all, "single case or sweep")
        cases = [Case(**kw)]
    else:
        require(not kw and not args.controls, "select --id for variant flags")
        cases = list(matrix())
        if args.action == "lint":
            if not args.all:
                cases = cases[33:41]
            cases += [c for c in focused() if args.all or c.div == 1]
    for case in cases:
        case.validate(f)
        if args.controls:
            require(
                not kw.keys()
                & {
                    "keys",
                    "fill",
                    "cross",
                    "any_free",
                    "overlap",
                    "pairing",
                    "probe",
                    "cached_tier",
                },
                "control sweep conflicts with explicit setting",
            )
        for c in controls(case, f) if args.controls else (case,):
            c.validate(f)
            if args.action == "edges":
                require(
                    not kw and not args.controls,
                    "use matrix for individual control points",
                )
                for edge in comparisons(c):
                    print(mf.canonical(edge).decode().strip())
            elif args.action == "matrix":
                print(mf.canonical(asdict(c)).decode().strip())
            elif args.action == "lint":
                lint(root, c, f, modules)
            else:
                require(
                    args.h and not args.controls and args.out,
                    "single --id and fresh --out required",
                )
                mf.plan(args, root, c, f, modules)


if __name__ == "__main__":
    main()
