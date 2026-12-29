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

"""Check single RTL faults in a disposable checkout of the committed tree."""

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CPU = Path("hw/rtl/cpu_and_mem/cpu")
EXEC = "vector/vec_fp_exec.sv"
FMA = "ex_stage/fpu/fp_fma_pipe.sv"
STREAM = "cocotb vec_bf16_stream_v256"
MAC = "cocotb vec_bf16_mac"
STRESS = "formal --target bf16_walk_v256 --task bf16_stress_prove -v"

# Each change must match exactly once. A positive run in the same checkout
# precedes each family. Refuse missing tools, compilation errors and timeouts.
CASES = {
    "reservation": (
        "cocotb vec_bf16_vmu_v256",
        "vector/vec_unit.sv",
        "riscv_pkg::vector_bf16_narrow(insn) || ",
        "",
    ),
    "offset": (STREAM, EXEC, "riscv_pkg::vector_bf16_narrow(insn_q);", "1'b0;"),
    "old-vd": (
        "cocotb vec_bf16_widths",
        "vector/vec_arith_legality.sv",
        "4'b1111 || bf_mac;",
        "4'b1111;",
    ),
    "add": (
        STREAM,
        EXEC,
        "if (!bf_mac_d) begin",
        "if (bf_mac_d) lane_op = 2; else begin",
    ),
    "negate": (
        STREAM,
        EXEC,
        "if (!bf_mac_d) begin",
        "if (bf_mac_d) lane_neg_prod = 1; else begin",
    ),
    "box": (STREAM, EXEC, "64'h7fc0)", "64'h7e00)"),
    "quiet": (
        STREAM,
        EXEC,
        "stream_b_q[l][15:0], 16'd0",
        "stream_b_q[l][15:0] | ((&stream_b_q[l][14:7] && |stream_b_q[l][6:0]) ? 16'h0040 : 16'd0), 16'd0",
    ),
    "tiny": (
        "cocotb bf16_convert_equiv",
        "ex_stage/fpu/bf16_convert.sv",
        "tiny_q && discarded_q",
        "magnitude_q < 128 && discarded_q",
    ),
    # For the exact product 2^-150 under RNE, an intermediate FP32
    # multiplication rounds to zero. Reproduce that specific split result.
    "split": (
        MAC,
        "vector/vec_fd_fma.sv",
        ".i_src1(src1)",
        ".i_src1(i_rm == 0 && src1[31:0] == 32'h00800000 && src2[31:0] == 32'h33800000 ? 64'hffffffff00000000 : src1)",
    ),
    "sticky": (MAC, FMA, "!r5_zero && (x5_low <= 10'd191)", "1'b0"),
    "borrow": (MAC, FMA, "x3_s2_x + x3_s2_y + SW'(1)", "x3_s2_x + x3_s2_y"),
    "first-offset": (
        "cocotb vec_bf16_stream_rolling_two_v256",
        EXEC,
        "vs2 + 5'(bf_roll_index >> (aw == 2 ? BfShift : BfShift + 1))",
        "vs2 + 5'(bf_roll_index >> BfShift)",
    ),
    "stall": (
        STRESS,
        EXEC,
        "bf_roll_q && stream_step &&",
        "bf_roll_q && state == STREAM &&",
    ),
    "scalar": (STREAM, EXEC, "scalar_q <= i_scalar;", "scalar_q <= 0;"),
    "mode": (STREAM, EXEC, " rm_q <= i_frm;", " rm_q <= 0;"),
    "inactive": (
        STREAM,
        EXEC,
        "ei < limit_q && (insn_q[25] || mask_q[MaskBits'(ei)])",
        "ei < limit_q",
    ),
    "early": (
        STREAM,
        "vector/vec_fp_contexts.sv",
        "pending_q[head_q] == 0 ||",
        "i_finish ||",
    ),
}


def main() -> None:
    """Run from a committed tree, keeping baseline and fault logs separately."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", type=Path)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--vlen", type=int, choices=(256, 512), default=256)
    args = parser.parse_args()
    args.logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bf16-") as tmp:
        tree = Path(tmp) / "frost"
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--local",
                "--no-hardlinks",
                "--no-checkout",
                str(ROOT),
                str(tree),
            ],
            check=True,
        )
        subprocess.run(
            ["git", "checkout", "--quiet", "--detach", sha], cwd=tree, check=True
        )
        (args.logs / "commit").write_text(sha + "\n")

        def run(label: str, command: str) -> tuple[int, bool]:
            path = args.logs / (label + ".log")
            kind, *options = command.split()
            cwd = tree
            commands = [["./scripts/frost.py", kind, *options]]
            if Path("/.dockerenv").exists():
                # Already in the project image. Keep the launcher's fresh
                # build for every fault, including consecutive stream tests.
                cwd = tree / "tests"
                commands = [[sys.executable, f"test_run_{kind}.py", *options]]
                if kind == "run":
                    cwd = tree
                    commands = [options]
                if kind == "cocotb":
                    commands.insert(0, ["make", "clean"])
            with path.open("wb") as output:
                for argv in commands:
                    proc = subprocess.run(
                        argv,
                        cwd=cwd,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        timeout=2700,
                    )
                    if proc.returncode:
                        break
            with path.open(errors="replace") as log:
                detected = any(
                    re.search(r"AssertionError|Assertion failed|Assert failed", line)
                    for line in log
                )
            return proc.returncode, detected

        clean = set()
        failures = []
        for name in args.case or CASES:
            command, filename, source, mutation = CASES[name]
            if args.vlen == 512:
                if command == STRESS:
                    command = (
                        "run env YOSYS_MAX_THREADS=1 python3 tests/run_vec_fp_v512.py "
                        "bf16_walk_v256 bf16_stress_prove"
                    )
                elif command == "cocotb vec_bf16_widths":
                    command += "_v512"
                else:
                    command = command.replace("_v256", "_v512")
            rtl = tree / CPU / filename
            before = rtl.read_text()
            if before.count(source) != 1:
                raise ValueError(f"Check the {name} mutation in {rtl}")
            if command not in clean:
                code, _ = run(name + "-baseline", command)
                if code:
                    raise SystemExit(f"Baseline failed for {command}")
                clean.add(command)
            try:
                rtl.write_text(before.replace(source, mutation))
                code, detected = run(name, command)
            finally:
                rtl.write_text(before)
            if code and detected:
                print(name, "detected", flush=True)
            else:
                failures.append(name)
                print(name, "survived" if not code else "inconclusive", flush=True)
        if failures:
            raise SystemExit("Inspect logs for " + ", ".join(failures))


if __name__ == "__main__":
    main()
