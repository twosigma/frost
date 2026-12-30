# Copyright (c) 2026 John Goodacre.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Check the issue-boundary proof's consumer bindings, DMMU copy and reuse keys.

formal/mem_auth_boundary.sv instantiates the production tomasulo_wrapper with
its child modules blackboxed and checks the final signals feeding the store
queue, load queue, ROB store-completion port and data MMU directly. This test
verifies that those signals remain wired to the real submodule ports, that
cap_region_denied matches dmmu.sv, and that tomasulo_wrapper.sv and dmmu.sv
are included in every mem_auth_boundary reuse key.
"""

import re
import shutil
from pathlib import Path

import pytest

import ci_reuse
import sby_config

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "formal/mem_auth_boundary.sv"
PROOF = ROOT / "formal/mem_auth_boundary.sby"
WRAPPER = ROOT / "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv"
DMMU = ROOT / "hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv"

EXPECTED_TASKS = (
    "mem_auth_boundary_bmc",
    "mem_auth_boundary_cover",
    "mem_auth_boundary_bmc_ddr31",
    "mem_auth_boundary_bmc_ddr37",
    "mem_auth_boundary_hybrid_bmc",
    "mem_auth_boundary_hybrid_cover",
)


def _strip_comments(text: str) -> str:
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    # Remove L0_STORE_BOUNDARY_PROOF alternate stub blocks (both ifdef/else and ifdef/endif).
    out: list[str] = []
    skip_depth = 0
    for line in text.splitlines():
        s = line.strip()
        if skip_depth:
            if s.startswith("`ifdef") or s.startswith("`ifndef"):
                skip_depth += 1
            elif s.startswith("`else") and skip_depth == 1:
                skip_depth = 0
            elif s.startswith("`endif"):
                skip_depth -= 1
            continue
        if re.match(r"`ifdef\s+L0_STORE_BOUNDARY_PROOF\b", s):
            skip_depth = 1
            continue
        out.append(line)
    return "\n".join(out)


def _balanced_parens(text: str, open_idx: int) -> int:
    assert text[open_idx] == "("
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise AssertionError("unbalanced parentheses")


def _instance_ports(source: str, module_name: str, inst_name: str) -> str:
    clean = _strip_comments(source)
    found: list[str] = []
    for m in re.finditer(rf"\b{module_name}\b", clean):
        pos = m.end()
        while pos < len(clean) and clean[pos].isspace():
            pos += 1
        if pos < len(clean) and clean[pos] == "#":
            pos += 1
            while pos < len(clean) and clean[pos].isspace():
                pos += 1
            if pos >= len(clean) or clean[pos] != "(":
                continue
            pos = _balanced_parens(clean, pos) + 1
            while pos < len(clean) and clean[pos].isspace():
                pos += 1
        id_m = re.match(rf"{inst_name}\b\s*\(", clean[pos:])
        if not id_m:
            continue
        open_idx = pos + id_m.end() - 1
        close_idx = _balanced_parens(clean, open_idx)
        body = clean[open_idx + 1 : close_idx]
        found.append(re.sub(r"\s*\(\s*", "(", " ".join(body.split())))
    assert len(found) == 1, (
        f"expected one {module_name} {inst_name} instance, found {len(found)}"
    )
    return found[0]


def _copies() -> list[tuple[str, str]]:
    text = HARNESS.read_text(encoding="utf-8")
    blocks = re.findall(r"// COPY BEGIN (\S+)\n(.*?)\n\s*// COPY END", text, re.S)
    assert blocks, "no COPY blocks in the harness"
    out = []
    for name, body in blocks:
        lines = [
            re.sub(r"^\s*//", "", line) if re.match(r"^\s*//", line) else line
            for line in body.splitlines()
        ]
        out.append((name, " ".join(" ".join(lines).split())))
    return out


def test_harness_copies_dmmu_region_rule() -> None:
    """The harness copies dmmu's cap_region_denied helper verbatim."""
    copies = _copies()
    assert [name for name, _ in copies] == ["cap_region_denied"]
    rtl = " ".join(DMMU.read_text(encoding="utf-8").split())
    assert copies[0][1] in rtl, "cap_region_denied differs from dmmu.sv"


@pytest.mark.parametrize(
    ("module_name", "inst_name", "binding"),
    (
        ("store_queue", "u_sq", ".i_addr_update(sq_addr_update)"),
        (
            "store_queue",
            "u_sq",
            ".i_addr_update_capture_valid(sq_addr_update_capture_valid)",
        ),
        ("store_queue", "u_sq", ".i_data_update(sq_data_update)"),
        (
            "store_queue",
            "u_sq",
            ".i_data_update_capture_valid(sq_data_update_capture_valid)",
        ),
        ("load_queue", "u_lq", ".i_addr_update(lq_addr_update_final)"),
        ("reorder_buffer", "u_rob", ".i_store_complete_valid(store_complete_valid)"),
        ("fu_cdb_adapter", "u_mem_adapter", ".i_fu_result(mem_filtered_to_adapter)"),
        ("dmmu", "u_dmmu", ".i_iss_valid(dmmu_iss_valid)"),
        ("dmmu", "u_dmmu", ".i_iss_cheri(dmmu_iss_refused)"),
        ("dmmu", "u_dmmu", ".i_iss_range_pending(mem_range_pending)"),
        ("dmmu", "u_dmmu", ".i_range_denied(mem_range_denied)"),
        ("dmmu", "u_dmmu", ".o_iss_out_range_denied(dmmu_out_range_denied)"),
        ("dmmu", "u_dmmu", ".o_iss_out_cheri(dmmu_out_cheri)"),
        ("dmmu", "u_dmmu", ".o_iss_out_valid(dmmu_out_valid)"),
        (
            "dmmu",
            "u_dmmu",
            ".o_iss_out_lq_capture_valid(dmmu_out_lq_capture_valid)",
        ),
        ("dmmu", "u_dmmu", ".o_iss_out_rob_tag(dmmu_out_tag)"),
        ("dmmu", "u_dmmu", ".o_iss_out_addr(dmmu_out_addr)"),
        ("dmmu", "u_dmmu", ".o_iss_out_fault(dmmu_out_fault)"),
        ("dmmu", "u_dmmu", ".o_iss_out_needs_sq(dmmu_out_needs_sq)"),
        ("reservation_station", "u_mem_rs", ".o_issue(mem_rs_issue_raw)"),
        ("reservation_station", "u_mem_rs", ".i_fu_ready(mem_rs_fu_ready)"),
        ("reservation_station", "u_mem_rs", ".o_issue_staged(mem_rs_issue_staged)"),
        (
            "reservation_station",
            "u_mem_rs",
            ".o_next_issue_valid(mem_rs_next_issue_valid)",
        ),
        (
            "reservation_station",
            "u_mem_rs",
            ".o_next_issue_needs_lq(mem_rs_next_issue_needs_lq)",
        ),
        (
            "reservation_station",
            "u_mem_rs",
            ".o_mem_bounds_pending(mem_rs_bounds_pending)",
        ),
    ),
)
def test_wrapper_binds_checked_outputs_to_consumers(
    module_name: str, inst_name: str, binding: str
) -> None:
    """Each signal checked in mem_auth_boundary is wired to its real consumer port."""
    ports = _instance_ports(WRAPPER.read_text(encoding="utf-8"), module_name, inst_name)
    assert binding in ports, f"{inst_name}: missing binding {binding}"


@pytest.mark.parametrize(
    "source_rel",
    (
        "hw/rtl/cpu_and_mem/cpu/tomasulo/tomasulo_wrapper/tomasulo_wrapper.sv",
        "hw/rtl/cpu_and_mem/cpu/mmu/dmmu.sv",
    ),
)
def test_proof_keys_include_wrapper_and_dmmu(tmp_path: Path, source_rel: str) -> None:
    """Editing tomasulo_wrapper.sv or dmmu.sv invalidates every mem_auth_boundary key."""
    inputs = {p.resolve() for p in sby_config.proof_inputs(PROOF)}
    assert (ROOT / source_rel).resolve() in inputs

    # Stage a minimal repository copy to test ci_reuse key sensitivity.
    repo = tmp_path / "repo"
    sby_config.stage_proof(PROOF, ROOT, repo)
    for rel in (
        "pyproject.toml",
        *ci_reuse.WRAPPERS,
        *ci_reuse.FORMAL_HELPERS,
        "tests/test_run_formal.py",
        "tests/formal_define_inputs.json",
    ):
        src = ROOT / rel
        if src.is_file():
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    for rel in ci_reuse.PYTEST_CONFIGURATION:
        src = ROOT / rel
        if src.is_file():
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)

    registry = ci_reuse.FormalRegistry(repo)
    before = {
        tid: ci_reuse.formal_task_key(repo, tid, "tools-id", registry=registry)
        for tid in EXPECTED_TASKS
    }
    target = repo / source_rel
    target.write_text(
        target.read_text(encoding="utf-8") + "\n// key check\n", encoding="utf-8"
    )
    for tid in EXPECTED_TASKS:
        after = ci_reuse.formal_task_key(repo, tid, "tools-id", registry=registry)
        assert after != before[tid], (
            f"{tid} key did not change when {source_rel} changed"
        )
