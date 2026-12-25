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

"""Check that both MSI verification layers reject five isolated faults.

Run in the frost image with python3 tests/aplic_msi_mutations.py. Use --fault
to select one campaign. Each starts with the unmodified bench and proof in a
fresh copy. Runs are serial and each simulation starts with make clean.
Private copies, logs and XML reports remain under sim_build/.
"""

import argparse
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from sby_config import DEFINE_INPUTS_PATH, stage_proof

ROOT = Path(__file__).resolve().parents[1]
RTL = Path("hw/rtl/peripherals/aplic/aplic.sv")
PROOF = Path("formal/aplic.sby")
TRANSITION = "if (f_past_valid && !f_rst_p) assert (ip_q[s] == f_pending[s]);"
CONSERVATION = "assert (ip_q[s] || (msi_valid_q && !f_valid_p"


@dataclass(frozen=True)
class Mutation:
    """One RTL edit and the directed cocotb and formal checks it must trip."""

    original: str
    changed: str
    test: str
    message: str
    assertion: str


MUTATIONS = {
    "supervisor_shift": Mutation(
        "low_shift = dom ? smsiaddrcfgh_q[22:20] : mmsiaddrcfgh_q[22:20];",
        "low_shift = dom ? mmsiaddrcfgh_q[22:20] : mmsiaddrcfgh_q[22:20];",
        "test_msi_targets_and_addresses",
        "expected Msi(slot=3, domain=1,",
        "assert ((o_msi_addr == f_offer_address_p)",
    ),
    "retire_at_accept": Mutation(
        "msi_clear[s] = !msi_valid_q && msi_pick_valid && (msi_pick == MsiSlotBits'(s - 1));",
        "msi_clear[s] = msi_fire && (msi_slot_q == MsiSlotBits'(s - 1)) && msi_live_q;",
        "test_msi_backpressure_and_reconfiguration",
        "read 0x1c00: 0x2 != 0x0",
        TRANSITION,
    ),
    "unlocked_writes": Mutation(
        "if (MSI_ENABLE && wr_hit && !wr_dom && !mmsiaddrcfgh_q[31]) begin",
        "if (MSI_ENABLE && wr_hit && !wr_dom) begin",
        "test_msi_configuration",
        "read 0x1bc0: 0x1234567812345678 != 0x8000100000048000",
        "assert (f_cfg_q[r] == f_cfg_expected_p[r])",
    ),
    "generator_ie": Mutation(
        "msi_req[NUM_SOURCES+d] = MSI_ENABLE && gen_busy_q[d];",
        "msi_req[NUM_SOURCES+d] = MSI_ENABLE && gen_busy_q[d] && dom_ie_q[d];",
        "test_msi_genmsi",
        "valid at cycle",
        "assert (msi_pick_valid == (|f_eligible))",
    ),
    "fixed_priority": Mutation(
        "msi_rr_q <= (msi_slot_q == MsiSlotBits'(NumMsiSlots - 1)) ? '0 : msi_slot_q + 1'b1;",
        "msi_rr_q <= '0;",
        "test_msi_fairness",
        "expected Msi(slot=2,",
        "assert (msi_rr_q == ((f_valid_p && f_ready_p)",
    ),
}


# Restore the pending-episode tracking as well as the old acceptance clear.
# This keeps the mutant's behavior on reconfiguration identical to the old RTL.
RETIRE_AT_ACCEPT_STATE = """
  logic msi_live_q;
  logic [NUM_SOURCES:1] msi_invalidate;
  always_comb begin
    for (int s = 1; s <= NUM_SOURCES; s++)
      msi_invalidate[s] = cfg_clear[s] || (dom_dm_d[deleg_q[s]] != dom_dm_q[deleg_q[s]]) ||
          (latched[s] && wr_clr_ip[s] && wr_active[s]) ||
          (sm_q[s][2] && sm_q[s][1] && dom_dm_q[deleg_q[s]] && !rect[s]) ||
          (level_d[s] && dom_dm_d[deleg_d[s]] && !rect_d[s]);
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) msi_live_q <= 1'b0;
    else if (!msi_valid_q && msi_pick_valid) begin
      msi_live_q <= 1'b1;
      for (int s = 1; s <= NUM_SOURCES; s++)
        if ((msi_pick == MsiSlotBits'(s - 1)) && msi_invalidate[s]) msi_live_q <= 1'b0;
    end else begin
      for (int s = 1; s <= NUM_SOURCES; s++)
        if ((msi_slot_q == MsiSlotBits'(s - 1)) && msi_invalidate[s]) msi_live_q <= 1'b0;
    end
  end
"""


def _copy_case(destination: Path, source: str) -> None:
    stage_proof(ROOT / PROOF, ROOT, destination)
    # Both runners import sibling helpers, including lazy imports after a
    # successful simulation. Copy the modules without any local build outputs.
    files = (
        *(ROOT / "tests").glob("*.py"),
        ROOT / "tests/Makefile",
        ROOT / "tests/fixtures/vector_string_shards.json",
        ROOT / "tests/fixtures/irq_take_latency_profile.json",
        ROOT / DEFINE_INPUTS_PATH,
        ROOT / "tests/formal_model.cc",
        ROOT / "sw/apps/software_registry.py",
        ROOT / "fpga/common/bf16.py",
        ROOT / "fpga/common/zvvm.py",
    )
    for path in files:
        target = destination / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    shutil.copytree(
        ROOT / "verif",
        destination / "verif",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (destination / RTL).write_text(source, encoding="utf-8")


def _run(command: str, case: Path, log: str) -> int:
    # The bench runs without the caller's test settings. FROST_SIM_CXX names
    # the compiler of the model, so it applies here too.
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {"PYTHONPATH", "PYTHONOPTIMIZE", "SIM_BUILD", "MAKEFLAGS", "WAVES"}
        and (key == "FROST_SIM_CXX" or not key.startswith(("COCOTB_", "FROST_")))
    }
    env["ROOT"] = str(case)
    env.setdefault("NUMBER_OF_CPU_CORES", "8")
    with (case / log).open("w", encoding="utf-8") as output:
        return subprocess.run(
            ["bash", "-c", f"cd tests && {command}"],
            cwd=case,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        ).returncode


def _check_bench(case: Path, mutation: Mutation | None = None) -> set[str]:
    log = case / "cocotb.log"
    report = case / "tests/results.xml"
    report.unlink(missing_ok=True)
    status = _run("make clean && ./test_run_cocotb.py aplic_msi", case, log.name)
    if not report.is_file():
        raise RuntimeError(f"No fresh cocotb report. See {log}")
    xml = ElementTree.parse(report)
    cases = xml.findall(".//testcase")
    names = {test.attrib["name"] for test in cases}
    if (
        len(names) != len(cases)
        or not names.issuperset(m.test for m in MUTATIONS.values())
        or any(t.get("classname") != "cocotb_tests.aplic.test_aplic_msi" for t in cases)
        or xml.findall(".//error")
        or xml.findall(".//skipped")
    ):
        raise RuntimeError(f"Incomplete or invalid aplic_msi results. See {report}")

    failures = {
        test.attrib["name"]: failure
        for test in cases
        for failure in test.findall("failure")
    }
    if mutation is None:
        if status != 0 or failures:
            raise RuntimeError(f"Baseline aplic_msi failed. See {log}")
    else:
        failure = failures.get(mutation.test)
        if (
            status != 1
            or failure is None
            or mutation.message not in failure.get("message", "")
            or any(f.get("type") != "AssertionError" for f in failures.values())
            or "Simulation FAILED!" not in log.read_text()
        ):
            raise RuntimeError(f"Expected an assertion in {mutation.test}. See {log}")
        print(
            f"{mutation.test} rejected the fault ({len(failures)}/{len(names)} failures)",
            flush=True,
        )
    return names


def _check_formal(case: Path, assertion: str | None = None) -> None:
    task = "msi_prove" if assertion is None else "msi_bmc"
    log = case / "formal.log"
    status = _run(
        f"./test_run_formal.py --target aplic --task {task} --verbose", case, log.name
    )
    output = log.read_text()
    if re.search(r"\b(error|timeout|timed out|unknown|traceback)\b", output, re.I):
        raise RuntimeError(f"aplic:{task} did not complete normally. See {log}")
    if assertion is None:
        if (
            status != 0
            or "DONE (PASS, rc=0)" not in output
            or "aplic:msi_prove PASSED" not in output
        ):
            raise RuntimeError(f"Baseline aplic:msi_prove failed. See {log}")
        return

    # Resolve the assertion in the staged source. The retirement fault adds
    # state above the formal section, shifting all its line numbers.
    source = (case / RTL).read_text()
    if source.count(assertion) != 1:
        raise ValueError(f"Expected one formal assertion matching {assertion!r}")
    line = source.count("\n", 0, source.index(assertion)) + 1
    # The CLI wraps SBY's counterexample exit code 2 as a failed task (1).
    if status != 1 or not all(
        marker in output
        for marker in (
            f"Assert failed in aplic: aplic.sv:{line}.",
            "summary: counterexample trace:",
            "DONE (FAIL, rc=2)",
            "aplic:msi_bmc FAILED",
            "sby exited with code 2",
        )
    ):
        raise RuntimeError(
            f"Expected an msi_bmc counterexample at aplic.sv:{line}. See {log}"
        )
    print(f"aplic:msi_bmc counterexample at aplic.sv:{line}", flush=True)


def _replace_once(source: str, original: str, changed: str) -> str:
    if source.count(original) != 1:
        raise ValueError(f"Expected one mutation anchor matching {original!r}")
    return source.replace(original, changed, 1)


def _campaign(directory: Path, name: str, source: str) -> None:
    mutation = MUTATIONS[name]
    baseline = directory / "baseline"
    _copy_case(baseline, source)
    tests = _check_bench(baseline)
    _check_formal(baseline)
    print(f"{name}: baseline passed {len(tests)} tests and aplic:msi_prove", flush=True)

    mutated = _replace_once(source, mutation.original, mutation.changed)
    if name == "retire_at_accept":
        anchor = "  function automatic logic [MSI_ADDR_WIDTH-1:0] msi_address"
        mutated = _replace_once(mutated, anchor, RETIRE_AT_ACCEPT_STATE + "\n" + anchor)
    case = directory / "mutant"
    _copy_case(case, mutated)
    if _check_bench(case, mutation) != tests:
        raise RuntimeError(f"{name} ran different tests from its baseline")
    _check_formal(case, mutation.assertion)

    if name == "retire_at_accept":
        # In just this extra copy, omit the direct transition assertion.
        # The three-source BMC loses exactly one check per source. Keep an
        # exact count guard on the rest, including the conservation property.
        extra = directory / "conservation"
        _copy_case(extra, _replace_once(mutated, TRANSITION, ""))
        proof = extra / PROOF
        guard = "msi_bmc: select -assert-count 165 t:$check r:FLAVOR=assert %i"
        proof.write_text(
            _replace_once(proof.read_text(), guard, guard.replace("165", "162"))
        )
        _check_formal(extra, CONSERVATION)
        print(f"{name}: independent conservation check rejected the fault", flush=True)


def main() -> None:
    """Require a clean baseline and both detectors for each requested fault."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fault", choices=MUTATIONS, help="Run only this fault (default: all five)"
    )
    args = parser.parse_args()
    if not Path("/.dockerenv").exists():
        raise SystemExit("Run this diagnostic through the frost Docker wrapper.")
    output_root = ROOT / "sim_build"
    output_root.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="aplic_msi_mutations_", dir=output_root))
    print(f"Mutation reports: {output}", flush=True)
    source = (ROOT / RTL).read_text(encoding="utf-8")
    for name in [args.fault] if args.fault else MUTATIONS:
        _campaign(output / name, name, source)
        print(f"{name}: rejected by both cocotb and formal", flush=True)


if __name__ == "__main__":
    main()
