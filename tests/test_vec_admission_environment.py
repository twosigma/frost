#!/usr/bin/env python3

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

"""Pin the input environments of the vector admission proofs.

``vec_issue_admission`` and the decode tasks of ``vec_head_admission`` assume only
reset, so instruction words, vtype, ``vl``, ``vstart`` and operands are free. The
overlap tasks of ``vec_head_admission`` are deliberately narrow: one head running
``vle32.v`` or ``vse32.v`` with one ``vl``, vtype and base value per translation
mode, one walk reply and no late flush. Their constants are assumptions in the
head's proof blocks, so a change to any environment must come with a change to the
description in ``formal/README.md``. This test reads the assumptions that each
task's defines leave in the production sources, compares the complete list with
the one recorded here, and fails when an environment gains, loses or changes one.
"""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
VECTOR = ROOT / "hw/rtl/cpu_and_mem/cpu/vector"
FORMAL = ROOT / "formal"

CONDITIONAL = re.compile(r"^\s*`(ifdef|ifndef|elsif|else|endif)\b\s*(\w+)?")
COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)

DECODE_ASSUMES = ["assume (i_rst == !f_decode_past);"]
ISSUE_ASSUMES = ["assume (i_rst == !f_issue_past);"]
# The overlap environment, statement by statement. The head is at tag 3 and runs
# one of two instruction words with vl 4, e32/m1, vstart 0 and one base register
# value per translation mode. Older-store and backend completion, the timing of
# walk replies, the fault and cache-attribute choice of a reply and a full flush
# before the CDB completion stay free; a reply carries one PPN, level and
# permission set, the memory unit and the uncached port never respond, and the
# VRF read grant and prepare enable are always on.
OVERLAP_ASSUMES = [
    "assume (i_vrf_read_grant);",
    "assume (i_prepare_enable && i_vrf_read_grant);",
    "assume (i_head_tag == 3 && !i_rob_empty && i_head_safe);",
    "assume (i_head_is_vmem == f_head_live && i_head_insn == (f_decode_store ? "
    "32'h02056427 : 32'h02056407));",
    "assume (i_head_vmt_idx == 1 && i_vl == 4 && i_vtype == 9'h10 && i_vstart == 0);",
    "assume (i_rf_read_data == (f_translated ? 64'h400100 : 64'h80000100));",
    "assume (i_translate == f_translated && !i_eff_priv_u && !i_sum && !i_mxr && "
    "i_pm_mode == riscv_pkg::EnvcfgPmmOff);",
    "assume (i_vec_idle == f_older_done_q);",
    "assume (i_older_vec_store_busy == (f_older_store && !f_older_done_q));",
    "assume (i_sq_committed_empty == f_scalar_done_q);",
    "assume (!i_vmu_done && !i_vmu_fatal && !i_fatal_stop);",
    "assume (!i_unc_port_ready && !i_unc_resp_valid && !i_unc_resp_error);",
    "assume (i_walk_resp_valid == (f_pending_q && f_reply && !i_tlb_invalidate));",
    "assume (i_walk_resp.vpn == f_vpn_q && i_walk_resp.ppn == 44'h80000 && "
    "i_walk_resp.level == 0 && i_walk_resp.perm_r && i_walk_resp.perm_w && "
    "i_walk_resp.perm_d && !i_walk_resp.perm_u && i_walk_resp.pbmt == "
    "(f_uncached ? riscv_pkg::PbmtNc : riscv_pkg::PbmtPma) && "
    "i_walk_resp.fault_kind == (f_fault ? riscv_pkg::DFAULT_PAGE : "
    "riscv_pkg::DFAULT_NONE));",
    "assume (i_commit_valid == (f_cdb_d1_q && !f_retired_q && !f_fault && "
    "!f_uncached));",
    "assume (i_commit_tag == 3 && !i_commit_exception);",
    "if (f_cdb_q) assume (!i_flush_all);",
    "assume (i_rst == !f_past_valid);",
]


def effective_assumptions(path: Path, defines: set[str]) -> list[str]:
    """Return the assume statements that remain when only ``defines`` are set."""
    lines = []
    stack: list[tuple[bool, bool]] = []  # (parent active, a branch was taken)
    active = True
    for line in COMMENT.sub("", path.read_text()).splitlines():
        match = CONDITIONAL.match(line)
        if match is None:
            if active:
                lines.append(line)
            continue
        kind, name = match.groups()
        if kind in ("ifdef", "ifndef"):
            taken = (name in defines) == (kind == "ifdef")
            stack.append((active, taken))
            active = active and taken
        elif kind == "elsif":
            parent, taken = stack[-1]
            take = not taken and name in defines
            stack[-1] = (parent, taken or take)
            active = parent and take
        elif kind == "else":
            parent, taken = stack[-1]
            stack[-1] = (parent, True)
            active = parent and not taken
        else:
            active, _ = stack.pop()
    assert not stack, f"{path}: unbalanced conditionals"
    text = "\n".join(lines)
    found = []
    for match in re.finditer(r"\bassume\b[^;]*;", text):
        start = match.start()
        before = text[:start].rstrip()
        if before.endswith(")"):
            # Keep an `if (...)` guard: a condition on an assume is part of it.
            depth, index = 0, len(before) - 1
            while index >= 0:
                depth += {")": 1, "(": -1}.get(before[index], 0)
                if depth == 0:
                    break
                index -= 1
            guard = re.search(r"\bif\s*$", before[:index])
            if guard:
                start = guard.start()
        found.append(" ".join(text[start : match.end()].split()))
    return found


def task_defines(sby: str, task: str | None, read: str) -> set[str]:
    """Return the -D defines of the ``read`` line a task's script runs."""
    prefix = rf"{task}:\s*" if task else ""
    (line,) = re.findall(rf"^{prefix}{read}\b[^\n]*", (FORMAL / sby).read_text(), re.M)
    return set(re.findall(r"-D\s*(\w+)", line))


def test_decode_tasks_assume_only_reset() -> None:
    """The decode proofs run with free inputs: reset is the only assumption."""
    defines = task_defines("vec_head_admission.sby", "decode", "read -formal -D")
    assert defines == {"VEC_HEAD_MMU_DECODE_CACHE_PROOF"}
    head = VECTOR / "vec_head_mmu.sv"
    assert effective_assumptions(head, defines | {"FORMAL"}) == DECODE_ASSUMES


def test_issue_admission_assumes_only_reset() -> None:
    """The issue proof feeds the queue freely; blackboxed units drive free outputs."""
    defines = task_defines("vec_issue_admission.sby", None, "read_slang")
    assert "VEC_UNIT_ISSUE_ADMISSION_PROOF" in defines
    unit = VECTOR / "vec_unit.sv"
    for extra in (set(), {"FORMAL"}):
        assert effective_assumptions(unit, defines | extra) == ISSUE_ASSUMES


def test_overlap_tasks_stay_pinned_to_the_documented_head() -> None:
    """The overlap proofs keep the narrow environment formal/README.md describes."""
    defines = task_defines("vec_head_admission.sby", "overlap", "read -formal -D")
    assert defines == {"VEC_HEAD_MMU_PREPARE_PROOF", "VEC_HEAD_MMU_ADMISSION_PROOF"}
    head = VECTOR / "vec_head_mmu.sv"
    assumed = effective_assumptions(head, defines | {"FORMAL"})
    assert sorted(assumed) == sorted(OVERLAP_ASSUMES), (
        "the overlap environment changed: update OVERLAP_ASSUMES and the "
        "vec_head_admission row of formal/README.md together"
    )


def test_readme_describes_both_environments() -> None:
    """Keep the narrow overlap head named next to the proofs it limits."""
    rows = {
        line.split("|")[1].strip(): line
        for line in (FORMAL / "README.md").read_text().splitlines()
        if line.startswith("| `vec_head_admission`")
        or line.startswith("| `vec_issue_admission`")
    }
    head = rows["`vec_head_admission`"]
    assert "vle32.v" in head and "vse32.v" in head
    assert "full flush" in head and "PPN" in head
    assert "test_vec_admission_environment" in head
    assert "assume only reset" in rows["`vec_issue_admission`"]
