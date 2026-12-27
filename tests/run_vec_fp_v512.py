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

"""Replay the registered FP proof tasks with 512-bit vector registers."""

import argparse
from pathlib import Path
import re
import subprocess
import tempfile

import sby_config

ROOT = Path(__file__).resolve().parents[1]

# Each entry uses the existing task names and define sets.
# Tasks whose original top has no width override have a parameterized harness.
# Depths are lower bounds for the longer reset-to-drain walks. Induction and
# the local service contracts are independent of the number of elements.
TARGETS: dict[str, dict[str, int]] = {
    "vec_fp_cut": {"bmc": 96},
    "vec_fp_due": {},
    "vec_fp_handoff": {"bmc": 224, "cover": 256},
    "vec_fp_refill_identity": {"bmc": 96},
    "vec_fp_release": {},
    "bf16_off_equiv": {"cover32": 48},
    "bf16_owners_v256": {"bmc192": 256, "cover192": 256},
    "bf16_walk_v256": {"cover96": 160},
    "vec_fp_modes": {"cover": 40},
    "vec_pair_bf16": {"bmc": 160, "cover": 224},
    "vec_fp_exclusive": {},
    "vec_fp_pair_queue": {"cover": 48},
    "vec_fp_pair_queue_lanes4": {"cover": 48},
    "vec_fp_pair": {"bmc": 104, "cover": 144},
    "vec_int_idle": {},
    "vec_int_slot": {"cover": 64},
    "vec_pair_walk": {"bmc": 90, "cover": 144},
    "vec_fp_roll": {"bmc": 224, "cover": 256},
    "vec_fp_roll_double": {"bmc": 224},
    "vec_fp_roll_lanes4": {"bmc": 224, "cover": 256},
    "vec_fp_roll_csr": {},
    "vec_fp_roll_sum": {"long_cover": 6144},
    "vec_fp_roll_unit": {},
}

# Use the word-level model directly for the long reset-to-drain walks.
# The CSR source uses ABC and the sum source uses BTORMC --checkall.
# Preserve those engines along with the induction engines
# and symbolic resets in the local safety proofs.
BTOR_WALKS = frozenset(
    {
        "vec_fp_roll",
        "vec_fp_roll_double",
        "vec_fp_roll_lanes4",
        "vec_fp_roll_unit",
    }
)

NODE_PREFIX = "tests/test_run_formal.py::test_vec_fp_512["
# Allow 2.42 times each measured CPU cost, rounded up to whole minutes.
# Both SBY and its caller use these limits in seconds.
HOSTED = {
    "vec_fp_modes-prove": 120,
    "vec_fp_modes-cover": 60,
    "vec_fp_modes-lanes2_prove": 120,
    "vec_fp_modes-lanes2_cover": 60,
    "vec_int_slot-prove": 660,
    "vec_int_slot-cover": 480,
    "vec_fp_cut-prove": 240,
    "vec_fp_due-prove": 120,
    "vec_fp_due-cover": 660,
    "vec_fp_due-unpaired_prove": 120,
    "vec_fp_due-unpaired_cover": 660,
    "vec_fp_due-bf16_prove": 120,
    "vec_fp_due-bf16_cover": 660,
    "vec_fp_release-rolling_prove": 60,
    "vec_fp_release-rolling_cover": 300,
    "vec_fp_release-pair_prove": 60,
    "vec_fp_release-pair_cover": 300,
    "vec_fp_exclusive-prove": 180,
    "vec_fp_exclusive-cover": 600,
    "vec_int_idle-prove": 360,
    "vec_int_idle-cover": 360,
    "vec_fp_pair_queue_lanes4-lanes4_prove": 480,
    "vec_fp_pair_queue_lanes4-lanes4_cover": 60,
}


def tasks(target: str) -> list[str]:
    """Return the applicable tasks in the order of their source configuration."""
    names = list(sby_config.source(ROOT / f"formal/{target}.sby").tasks)
    if target == "bf16_off_equiv":
        return [name for name in names if name.startswith("bf16_rolling_")]
    if target == "vec_int_idle":
        # Only replay the 256-bit pair. The source file has separate
        # 128- and 512-bit proofs with explicit top parameters.
        return [name for name in names if name in ("prove", "cover")]
    if target == "vec_fp_release":
        # Other tasks on this target cover a separate 128-bit configuration.
        return [name for name in names if name.startswith(("rolling_", "pair_"))]
    return names


def script_512(target: str, script: str) -> str:
    """Apply the width and the corresponding property counts to a replay."""
    # The BF16 ownership file sets VLEN explicitly on the CPU alone.
    # Apply the override to every selected top, preserving the 128-bit
    # memory tasks in the release file.
    script = re.sub(
        r"read_slang (?![^\n]*-GVLEN=)",
        "read_slang -GVLEN=512 ",
        script.replace("-GVLEN=256", "-GVLEN=512"),
    )
    # Zvvm is supported at 128 and 256. At 512 the matrix class
    # and its BF16 controller do not elaborate. Check each count
    # explicitly so a missing property still fails the build.
    counts: list[tuple[str, str, int, int]] = []
    if target == "vec_fp_exclusive":
        # c_matrix is the only conditional cover. All 16 assertions remain.
        counts = [("", "cover", 7, 6)]
    elif target == "vec_fp_roll_csr":
        # p_matrix_owner, p_matrix_drain, p_matrix_flags and c_matrix_report.
        counts = [
            ("", "assert", 16, 13),
            ("rolling: ", "cover", 9, 8),
            ("original: ", "cover", 8, 7),
        ]
    for prefix, kind, before, after in counts:
        command = f"{prefix}select -assert-count"
        suffix = f"t:$check r:FLAVOR={kind} %i"
        original = f"{command} {before} {suffix}"
        if script.count(original) != 1:
            raise ValueError(f"{target} lacks {original}")
        script = script.replace(original, f"{command} {after} {suffix}")
    return script


def stage(
    target: str, directory: Path, timeout: int | None = None, *, two_rows: bool = False
) -> Path:
    """Set width, depth and solver time limits in a fresh proof tree."""
    path = sby_config.stage_proof(ROOT / f"formal/{target}.sby", ROOT, directory)
    script = script_512(target, path.read_text())
    if target in BTOR_WALKS:
        prefix = "" if target == "vec_fp_roll_double" else "bmc_mode: "
        original = f"\n{prefix}smtbmc --nopresat boolector\n"
        if script.count(original) != 1:
            raise ValueError(f"{target} lacks the expected BMC engine")
        script = script.replace(original, f"\n{prefix}btor btormc\n")
        # Replay a failing witness with Yosys in the project image.
        # BTORSIM is optional, including on hosts with BTORMC.
        script = script.replace("[options]\n", f"[options]\n{prefix}vcd_sim on\n", 1)
    if target in ("vec_fp_roll", "vec_fp_roll_lanes4"):
        # The shape and retry witnesses also span several register rows.
        original = "\ncover_mode: smtbmc boolector\n"
        if script.count(original) != 1:
            raise ValueError(f"{target} lacks the expected cover engine")
        script = script.replace(original, "\ncover_mode: btor btormc\n")
        script = script.replace("[options]\n", "[options]\ncover_mode: vcd_sim on\n", 1)
    if target == "vec_fp_roll_unit":
        # Covers and zero-data BMC drive five full VRF ports.
        script = script.replace("rf_rdata 1280'b0", "rf_rdata 2560'b0")

    # Let the four complete rows accumulate even for the two-lane
    # conversion. Only the cover tasks supply this override.
    if target == "vec_fp_pair":
        script = script.replace("-GWriteStalls=28", "-GWriteStalls=48")
    if two_rows:
        if target != "vec_fp_pair":
            raise ValueError("the two-row panel belongs to vec_fp_pair")
        script = script.replace("read_slang ", "read_slang -GTWO_ROWS=1 ")

    def depth(match: re.Match[str]) -> str:
        prefix, name, value = match.groups()
        budgets = TARGETS[target]
        mode = (name or "bmc").removesuffix("_mode").split("_")[-1]
        floor = budgets.get(name, budgets.get(mode, 0))
        return f"{prefix or ''}depth {max(int(value), floor)}"

    script = re.sub(r"(?m)^((\w+): )?depth (\d+)$", depth, script)
    if timeout is None and target.startswith("vec_fp_roll"):
        timeout = 14400
    if timeout is not None:
        script, count = re.subn(
            r"(?m)^((?:~?\w+: )?timeout )\d+$", rf"\g<1>{timeout}", script
        )
        if not count:
            raise ValueError(f"{target} lacks a solver timeout")
    path.write_text(script)
    source = sby_config.source(path)
    for name in tasks(target):
        reads = [
            args
            for args in source.task(name).commands(path.parent)
            if args[0] == "read_slang"
        ]
        if len(reads) != 1 or "-GVLEN=512" not in reads[0]:
            raise ValueError(f"{target}:{name} lacks a 512-bit top")
    return path


def run_task(
    target: str,
    name: str,
    timeout: int | None = None,
    *,
    two_rows: bool = False,
    setup: bool = False,
) -> None:
    """Run one staged configuration, using the requested limit inside SBY too."""
    if name not in tasks(target):
        raise ValueError(f"Unknown 512-bit replay {target}:{name}")
    with tempfile.TemporaryDirectory() as directory:
        path = stage(target, Path(directory), timeout, two_rows=two_rows)
        config = sby_config.source(path).task(name)
        if timeout is not None and int(config.options["timeout"]) != timeout:
            raise ValueError(f"{target}:{name} has the wrong timeout")
        print(f"VLEN 512 {target}:{name} {config.options}", flush=True)
        command = ["sby", "-f", *(["--setup"] if setup else []), path.name, name]
        subprocess.run(command, cwd=path.parent, check=True, timeout=timeout)


def main() -> None:
    """Run tasks in sequence and stop on the first missing proof or witness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=[*TARGETS, "mutations"])
    parser.add_argument("task", nargs="*")
    parser.add_argument(
        "--setup", action="store_true", help="prepare the SBY work directory only"
    )
    parser.add_argument(
        "--two-rows", action="store_true", help="use 32-result Q4 panels in vec_fp_pair"
    )
    parser.add_argument(
        "--timeout", type=int, help="replace each task's solver timeout in seconds"
    )
    args = parser.parse_args()
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.target == "mutations":
        from test_vec_fp_options_mutations import MUTATIONS_512, check_mutation

        for name in args.task or MUTATIONS_512:
            print(f"Testing {name} at VLEN 512", flush=True)
            with tempfile.TemporaryDirectory() as directory:
                check_mutation(Path(directory), name, 512, args.timeout)
            print(f"Caught {name} at {MUTATIONS_512[name].check}", flush=True)
        return
    available = tasks(args.target)
    for name in args.task or available:
        if name not in available:
            parser.error(f"expected one of {', '.join(available)}")
        run_task(
            args.target,
            name,
            args.timeout,
            two_rows=args.two_rows,
            setup=args.setup,
        )


if __name__ == "__main__":
    main()
