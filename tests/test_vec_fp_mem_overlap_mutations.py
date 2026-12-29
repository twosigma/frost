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

"""Planted bugs in the composed FP and memory overlap proof."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
QUEUE_MUTATION_TIMEOUT_S = 360
DROPPED_MASK_TIMEOUT_S = 600
MUTATION_TIMEOUTS_S = {
    "test_queue_overlap_rejects_planted_bug": QUEUE_MUTATION_TIMEOUT_S,
    "test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask": DROPPED_MASK_TIMEOUT_S,
}
NEWEST_ENTRY = (
    "  assign desc_arith_hazard = |(vmem_desc_mask_q & (vmem_desc_is_store_q ? arith_res_wr_q :\n"
    "                                                   (arith_res_rd_q | arith_res_wr_q)));",
    "  assign desc_arith_hazard = vmem_tail_valid_q ?\n"
    "      |(vmem_tail_q.mask & (vmem_tail_q.is_store ? arith_res_wr_q :\n"
    "                                                 (arith_res_rd_q | arith_res_wr_q))) :\n"
    "      |(vmem_desc_mask_q & (vmem_desc_is_store_q ? arith_res_wr_q :\n"
    "                                                   (arith_res_rd_q | arith_res_wr_q)));",
)
# Each planted bug, the text it replaces in vec_unit.sv, the assertions that
# may report it, and assertions removed so a later one must report it.
MUTATIONS = {
    # A store in the second entry is missing from the older-store summary.
    "tail_store_summary": (
        "        (vmem_tail_valid_q && vmem_tail_q.is_store) || vmu_store_busy;",
        "        vmu_store_busy;",
        {"p_q_store_summary"},
        (),
    ),
    # A load in the second entry is missing from the off-head pending load.
    "tail_load_summary": (
        "      (vmem_desc_valid_q && !vmem_desc_is_store_q) ||\n"
        "      (vmem_tail_valid_q && !vmem_tail_q.is_store);",
        "      (vmem_desc_valid_q && !vmem_desc_is_store_q);",
        {"p_q_load_summary"},
        (),
    ),
    # The arithmetic check examines the newest entry instead of the one the
    # memory unit is offered, so a waiting head can launch over live FP work.
    "newest_entry_checked": (
        *NEWEST_ENTRY,
        {
            "p_reservations_disjoint",
            "p_no_vmu_load_write_fp_rw",
            "p_no_vmu_store_read_fp_wr",
        },
        (),
    ),
    # The same bug without the reservation check, which fails first: a VMU
    # access must then use a register a live FP context has not finished with.
    "newest_entry_checked_access": (
        *NEWEST_ENTRY,
        {"p_no_vmu_load_write_fp_rw", "p_no_vmu_store_read_fp_wr"},
        ("p_reservations_disjoint",),
    ),
}

# Drop the direct mask-export assertion so the solver must reach a real VMU
# WAR violation (p_no_vmu_load_write_fp_rw) when FP read reservations are
# omitted from vec_engine's exported read mask.
EXPORT_ASSERT = (
    "      p_fp_masks_in_arith_res :\n"
    "      assert (((fp_rw_union & ~arith_res_rd) == 32'd0) && "
    "((fp_wr_union & ~arith_res_wr) == 32'd0));\n"
)


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_queue_overlap_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each second-entry defect must fail a named property with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_fp_mem_overlap.sby", ROOT, tmp_path)
    # The SMT engine names the failing assertion and writes a VCD witness.
    before, after, properties, removed = MUTATIONS[bug]
    config = proof.read_text(encoding="utf-8")
    assert config.count("queue_bmc: abc bmc3") == 1
    config = config.replace("queue_bmc: abc bmc3", "queue_bmc: smtbmc boolector")
    count = "queue: select -assert-count 12 t:$check r:FLAVOR=assert %i"
    assert config.count(count) == 1
    removals = "".join(
        f"queue: chformal -assert -remove c:*{name}\n" for name in removed
    )
    config = config.replace(
        count, removals + count.replace("12", str(12 - len(removed)))
    )
    proof.write_text(config, encoding="utf-8")
    rtl = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
    text = rtl.read_text(encoding="utf-8")
    assert text.count(before) == 1, bug
    rtl.write_text(text.replace(before, after), encoding="utf-8")
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "queue_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=QUEUE_MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0 and "DONE (FAIL," in output, output
    failed = {
        name.rsplit(".", 1)[-1]
        for name in re.findall(r"Assert failed in \S+: ([\w.$\\]+)", output)
    }
    assert failed and failed <= properties, output
    assert list(
        proof.parent.glob("vec_fp_mem_overlap_queue_bmc/engine_*/trace*.vcd")
    ), output


@pytest.mark.formal
def test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask(tmp_path: Path) -> None:
    """Omitting FP read reservations must fail p_no_vmu_load_write_fp_rw with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_fp_mem_overlap.sby", ROOT, tmp_path)
    # Use the SMT engine for a named assertion and a replayable VCD witness.
    # The AIG engine finds the counterexample, but its witness conversion
    # cannot represent all undefined memory bits in this composition.
    config = proof.read_text(encoding="utf-8")
    assert config.count("\nbmc: abc bmc3") == 1
    count = "~queue: select -assert-count 10 t:$check r:FLAVOR=assert %i"
    assert config.count(count) == 1
    config = config.replace("\nbmc: abc bmc3", "\nbmc: smtbmc --nopresat boolector")
    # Keep every transition from reset. The mutation needs a witness, so
    # start the assertion queries once a conflicting load can write back.
    # Match this task alone. The queue check has a separate time limit.
    config, replaced = re.subn(
        r"^bmc: timeout [0-9]+$",
        f"bmc: timeout {DROPPED_MASK_TIMEOUT_S}\nbmc: skip 17",
        config,
        flags=re.MULTILINE,
    )
    assert replaced == 1
    config = config.replace(
        count,
        "~queue: select -assert-count 9 t:$check r:FLAVOR=assert %i",
    )
    proof.write_text(config, encoding="utf-8")

    harness = tmp_path / "formal/vec_fp_mem_overlap_formal.sv"
    text = harness.read_text(encoding="utf-8")
    old_assume = "assume (eng_rd_mask == fp_rw_mask);"
    # Hold a reader of v8 open and offer loads of v8 on a ready line
    # client. A reply is valid for a pending ID. Leave the ID, issue
    # times and the actual write symbolic.
    # This schedule applies only to the mutant in the temporary tree.
    new_assume = """assume (eng_rd_mask == 32'd0);
    assume (!f_finish && !f_write && !f_reserve && !f_flags_valid);
    assume (i_lc_req_ready && f_lc_reply);
    if (cpush_valid_q) begin
      assume (cpush_vd_q == 5'd9 && push_vs1 == 5'd10 && push_vs2 == 5'd8);
    end
    if (desc_launch_valid) begin
      assume (!desc_launch_is_store && !desc_launch_stride2);
      assume (desc_launch_vd_vs3 == 5'd8 && desc_launch_page_offset == 12'h100);
    end"""
    assert text.count(old_assume) == 1
    assert text.count(EXPORT_ASSERT) == 1
    text = text.replace(old_assume, new_assume).replace(EXPORT_ASSERT, "")
    harness.write_text(text, encoding="utf-8")

    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, "bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=DROPPED_MASK_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0, "Dropped FP read mask escaped the proof"
    assert "DONE (FAIL," in output, output
    failed = set(re.findall(r"Assert failed in \S+: (?:\S+\.)?(\w+)", output))
    assert failed == {"p_no_vmu_load_write_fp_rw"}, output
    assert list(proof.parent.glob("vec_fp_mem_overlap_bmc/engine_*/trace*.vcd")), output
