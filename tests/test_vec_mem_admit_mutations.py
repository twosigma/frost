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

"""Negative witnesses for retained descriptor credit and ownership."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess
import time

import pytest

import formal_process
from sby_config import read_source, source as sby_source, stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 3000
MUTATIONS = {
    "stolen_credit": (
        "vec_unit.sv",
        "span_admit_q <= !vmem_tail_valid_d && !head_desc_reserved",
        "span_admit_q <= 1'b1 && !head_desc_reserved",
        {
            "p_reserved_credit",
            "p_queue_capacity",
            "p_queue_conservation",
            "p_second_identity",
        },
    ),
    "stale_clear": (
        "vec_vmu.sv",
        "cmd_clear_q <= !cmd_conflict;",
        "cmd_clear_q <= cmd_seen_q ? cmd_clear_q : 1'b1;",
        {"p_selected_owner_clear"},
    ),
    # Wrongly extend checked-sector cancellation to retired descriptors.
    "retired_flush": (
        "vec_unit.sv",
        "if (i_rst || i_fatal_stop || o_vmu_fatal ||\n"
        "        (i_flush_all && vmem_desc_valid_q && vmem_desc_run_sector_q)) begin",
        "if (i_rst || i_fatal_stop || o_vmu_fatal || i_flush_all) begin",
        {"p_queue_conservation", "p_selected_payload_stable"},
    ),
    # A full flush leaves an armed head in place, holding its reserved entry.
    "armed_flush_kept": (
        "vec_head_mmu.sv",
        "      end else if (flush_q) begin",
        "      end else if (flush_q && !o_desc_reserved) begin",
        {"p_armed_flush_released"},
    ),
}


def mutation_timeout_s(bug: str) -> int:
    """Only the retired_flush case runs with three workers."""
    assert bug in MUTATIONS
    return MUTATION_TIMEOUT_S if bug == "retired_flush" else 2580


def mutation_model(script: str, bug: str) -> str:
    """Build an 85-frame SMT witness from the queue or concrete model."""
    # The queue partition admits arbitrary dequeue delays. Two entries
    # can fill before the next retirement even if both loads could issue.
    # Use SMT for a named failure and VCD directly from the failing model.
    if bug == "stolen_credit":
        script = script.replace("admit_queue_prove", "admit_bmc")
        replacements = {
            "admit_bmc admit abstract queue prove": "admit_bmc admit abstract queue bmc",
            "admit_bmc: depth 1\n": "admit_bmc: depth 85\n",
            "admit_bmc: abc pdr": "admit_bmc: smtbmc boolector",
        }
    else:
        script = script.replace("admit_cover", "admit_bmc")
        replacements = {
            "admit_bmc admit full cover": "admit_bmc admit full bmc",
            "admit_bmc: depth 110": "admit_bmc: depth 85",
            " -DVEC_UNIT_ADMIT_COVER": "",
            "[engines]": "[engines]\nadmit_bmc: smtbmc boolector",
        }
    for old, new in replacements.items():
        assert script.count(old) == 1, old
        script = script.replace(old, new)
    script, count = re.subn(
        r"^admit_bmc: timeout \d+$",
        f"admit_bmc: timeout {mutation_timeout_s(bug)}",
        script,
        flags=re.MULTILINE,
    )
    assert count == 1
    return script


@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_mutation_uses_admission_model(bug: str) -> None:
    """The queue proof and concrete traces check credit without assuming it."""
    path = ROOT / "formal/vec_unit_prepare.sby"
    script = mutation_model(path.read_text(), bug)
    config = read_source(path, script).task("admit_bmc")
    assert config.options["timeout"] == str(mutation_timeout_s(bug))
    assert config.options["mode"] == "bmc"
    assert config.options["depth"] == "85"
    assert tuple(map(tuple, config.engines)) == (("smtbmc", "boolector"),)
    commands = [" ".join(command.args) for command in config.parsed(path.parent)]
    defines = " ".join(commands)
    assert "FROST_VEC_EARLY_LOAD" not in defines
    assert "select -assert-count 14 t:$check r:FLAVOR=assert %i" in commands
    assert "chformal -assert2assume" not in defines
    if bug == "stolen_credit":
        queue = sby_source(path).task("admit_queue_prove")
        assert config.commands(path.parent) == queue.commands(path.parent)
    else:
        assert not any(
            command.startswith(("connect ", "delete ", "chformal "))
            for command in commands
        )
        for flag in ("CONTRACT", "ABSTRACT", "QUEUE", "OWNER", "COVER"):
            assert f"-DVEC_UNIT_ADMIT_{flag}" not in defines


def test_admission_dependency_graph() -> None:
    """Each conclusion is established before a later task may assume it."""
    path = ROOT / "formal/vec_unit_prepare.sby"
    spec = sby_source(path)
    metadata = {
        "p_h_alloc_limit",
        "p_h_no_nonmem",
        "p_h_idle_arithmetic",
        "p_h_cdb_source",
        "p_h_metadata",
    }
    queue = {
        "p_queue_conservation",
        "p_queue_prefix",
        "p_reserved_credit",
        "p_published_credit",
        "p_queue_capacity",
        "p_retired_enqueue",
        "p_selected_identity",
        "p_second_identity",
        "p_selected_payload_stable",
        "p_retired_limit",
        "p_enqueued_limit",
        "p_issued_limit",
        "p_armed_flush_released",
        "p_armed_flush_inert",
    }
    expected = {
        "admit_metadata_prove": (set(), 5),
        "admit_shape_prove": (metadata, 9),
        "admit_queue_prove": (set(), 14),
        "admit_owner_prove": (queue, 17),
        "admit_cover": (set(), 14),
    }
    substitutions = {}
    for task, (premises, count) in expected.items():
        cfg = spec.task(task)
        commands = [tuple(command.args) for command in cfg.parsed(path.parent)]
        assumed = {
            arg.removeprefix("c:*")
            for cmd in commands
            if cmd[:2] == ("chformal", "-assert2assume")
            for arg in cmd[2:]
        }
        assert assumed == premises, task
        counts = [
            int(cmd[2])
            for cmd in commands
            if cmd[:2] == ("select", "-assert-count") and "r:FLAVOR=assert" in cmd
        ]
        assert counts[-1] == count, task
        if task == "admit_shape_prove":
            assert cfg.options["depth"] == "2"
            assert tuple(map(tuple, cfg.engines)) == (("smtbmc", "boolector"),)
            assert any(
                cmd[:3] == ("chformal", "-assert", "-remove")
                and cmd[-4:] == ("c:*p_head_shape", "%d", "c:*p_decode_*", "%d")
                for cmd in commands
            )
        substitutions[task] = [
            cmd for cmd in commands if cmd[0] in ("connect", "delete")
        ]
        if task not in ("admit_queue_prove", "admit_owner_prove"):
            assert not substitutions[task], task
        if task != "admit_cover":
            assert cfg.options["mode"] == "prove"
            assert not any("-DVEC_UNIT_ADMIT_COVER" in cmd for cmd in commands)
    assert substitutions["admit_queue_prove"] == substitutions["admit_owner_prove"]
    bindings = substitutions["admit_queue_prove"]
    registers = {
        f"dut.{name}": f"dut.f_h_bound_{name}"
        for name in (
            "is_varith_q",
            "head_xs_q",
            "ov_pend_q",
            "count_q",
            "cpush_valid_q",
            "xs",
            "ov_state_q",
            "issued_non_grp_q",
        )
    }
    registers.update(
        {
            f"dut.u_head_mmu.{name}": f"dut.f_h_bound_shape_{name}"
            for name in (
                "run_q",
                "zero_active_q",
                "eew_log2_q",
                "first_p0_elem_q",
                "last_active_elem_q",
                "active_mask_q",
                "vl_q",
                "vtype_q",
                "vstart_q",
            )
        }
    )
    expected_bindings = {
        **registers,
        "dut.u_head_mmu.i_head_insn": "dut.f_h_head_insn",
        "dut.u_head_mmu.i_head_vmt_idx": "dut.f_h_head_idx",
        "dut.eng_idle": "1'1",
        "dut.eng_grp_ready": "1'1",
        "dut.eng_fp_ready": "1'1",
        "dut.eng_wr_mask": "32'd0",
        "dut.eng_rd_mask": "32'd0",
    }
    connections = [cmd for cmd in bindings if cmd[0] == "connect"]
    assert len(connections) == len(expected_bindings)
    assert set(connections) == {
        ("connect", "-set", wire, value) for wire, value in expected_bindings.items()
    }
    assert [cmd for cmd in bindings if cmd[0] == "delete"] == [
        ("delete", f"c:$driver${wire}") for wire in registers
    ]


def test_admission_mutations_follow_changed_proof_inputs() -> None:
    """CI must select each negative witness when any composition input changes."""
    from formal_selection import affected_nodes

    prefix = "tests/test_vec_mem_admit_mutations.py::test_admission_rejects_planted_bug"
    nodes = [f"{prefix}[{case}]" for case in MUTATIONS]
    for filename in (
        "tests/test_vec_mem_admit_mutations.py",
        "formal/vec_mem_admit_bindings.ys",
        "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv",
        "hw/rtl/cpu_and_mem/cpu/vector/vec_head_mmu.sv",
        "hw/rtl/cpu_and_mem/cpu/vector/vec_vmu.sv",
    ):
        assert set(affected_nodes(nodes, {ROOT / filename})) == set(nodes), filename
    assert affected_nodes(nodes, {ROOT / "README.md"}) == []


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_admission_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each defect must violate ownership with a named assertion and witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    deadline = time.monotonic() + mutation_timeout_s(bug)
    proof = stage_proof(ROOT / "formal/vec_unit_prepare.sby", ROOT, tmp_path)
    script = mutation_model(proof.read_text(encoding="utf-8"), bug)
    proof.write_text(script, encoding="utf-8")
    filename, old, new, properties = MUTATIONS[bug]
    source = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector" / filename
    original = source.read_text(encoding="utf-8")
    assert original.count(old) == 1, bug
    original = original.replace(old, new)
    source.write_text(original, encoding="utf-8")
    # A stalled memory service exposes the ownership defects without
    # unrelated retries. Positive proofs retain arbitrary responses and cancels.
    witness = (
        "assume (i_rst == !f_admit_past);\n"
        "    assume (!f_reply && !f_partial && !f_config && i_lc_req_ready);\n"
        f"    assume (f_same_reg_in == 1'b{int(bug != 'retired_flush')});"
    )
    if bug == "stolen_credit":
        # Stall the queue partition's free dequeue until both entries
        # are occupied and a third command seeks the same credit.
        witness += "\n    assume (!f_admit_dequeue && !f_flush);"
    harness = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
    original = harness.read_text(encoding="utf-8")
    assert original.count("assume (i_rst == !f_admit_past);") == 1
    original = original.replace("assume (i_rst == !f_admit_past);", witness)
    harness.write_text(original, encoding="utf-8")
    if bug == "stale_clear":
        # Alternate loads and stores at one address. The store conflicts
        # with the outstanding load even when early loads are enabled.
        # Match both the concrete port drivers and the DUT assumptions.
        for path, prefix in (
            (tmp_path / "formal/vec_unit_admit_formal.sv", "dut."),
            (harness, ""),
        ):
            text = path.read_text(encoding="utf-8")
            kind = f"{prefix}f_alloc_count[1]"
            address = f"64'h80000100 + (64'({prefix}f_retired_count) << 5)"
            assert text.count(kind) == 2 and text.count(address) == 1, path
            text = text.replace(kind, f"{prefix}f_alloc_count[0]")
            path.write_text(text.replace(address, "64'h80000100"), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "admit_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=deadline - time.monotonic(),
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=140))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    assert "DONE (FAIL," in output, output
    failed = {
        name.rsplit(".", 1)[-1]
        for name in re.findall(r"Assert failed in \S+: ([\w.$]+)", output)
    }
    assert failed and failed <= properties, output
    assert list(proof.parent.glob("vec_unit_prepare_admit_bmc/engine_*/trace*.vcd")), (
        output
    )
