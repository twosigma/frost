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

"""Planted second-entry bugs in the queued FP and memory overlap proof."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 300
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


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_queue_overlap_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each second-entry defect must fail a named property with a witness."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    proof = stage_proof(ROOT / "formal/vec_fp_mem_overlap.sby", ROOT, tmp_path)
    # The SMT engine names the failing assertion and writes a VCD witness.
    before, after, properties, removed = MUTATIONS[bug]
    config = proof.read_text()
    assert config.count("queue_bmc: abc bmc3") == 1
    config = config.replace("queue_bmc: abc bmc3", "queue_bmc: smtbmc boolector")
    count = "queue: select -assert-count 10 t:$check r:FLAVOR=assert %i"
    assert config.count(count) == 1
    removals = "".join(
        f"queue: chformal -assert -remove c:*{name}\n" for name in removed
    )
    config = config.replace(
        count, removals + count.replace("10", str(10 - len(removed)))
    )
    proof.write_text(config)
    rtl = tmp_path / "hw/rtl/cpu_and_mem/cpu/vector/vec_unit.sv"
    text = rtl.read_text()
    assert text.count(before) == 1, bug
    rtl.write_text(text.replace(before, after))
    logfile = tmp_path / "mutation.log"
    with logfile.open("w") as log:
        result = subprocess.run(
            ["sby", "-f", proof.name, "queue_bmc"],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open() as log:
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
