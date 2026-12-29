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

"""Planted pipelined sector-issue and streaming-gather bugs for vec_vmu."""

from collections import deque
from pathlib import Path
import re
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof
from test_vec_vmu_fwd_mutations import (
    COPY_LOOP_ANCHOR,
    Mutation,
    apply_edits,
    removal_script,
)

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 480
VECTOR = "hw/rtl/cpu_and_mem/cpu/vector"

# A load of v8..v9 at offset 0x010 (sector 0 writes v8, sector 1 writes v9)
# and a retired store of v8..v9 at offset 0x0f8 of the other page (sector 0
# reads v8, sector 1 reads v8 then v9), presented at once: sector 1 streams
# word 0 (v8) while word 1 (v9) is still pending from load sector 1.
STREAM_HANDOFF_COPY = """  always_comb begin
    if (!i_rst) begin
      assume (f_store[1:0] == 2'b10 && f_span[1:0] == 2'b11 && f_shape[1:0] == {2'd1, 2'd1});
      assume (f_vd[1:0] == '0 && f_off[1:0] == {3'd4, 3'd2} && f_page[1:0] == 2'b10);
      assume (f_mask[1:0] == '1 && f_present && f_req_ready && (f_port_req == 2'b00));
    end
  end
"""

MUTATIONS = {
    # 1. Stage A advances the next sector even while stage M is frozen.
    "a_loads_while_m_frozen": Mutation(
        "vec_vmu",
        "bmc",
        "vec_vmu.sv",
        (
            (
                "  assign a_adv = a_valid_q && m_can_accept;",
                "  assign a_adv = a_valid_q;",
            ),
        ),
        ("p_m_stable", "p_stage_order", "p_sector_order", "p_sector_count"),
        properties=f"{VECTOR}/vec_vmu.sv",
    ),
    # 2. Stage M advances into stage L while L is not leaving (sector dropped).
    "m_overwrites_held_l": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign m_adv = m_valid_q && l_can_accept;",
                "  assign m_adv = m_valid_q;",
            ),
        ),
        ("p_req_order",),
        ("p_pipe_stage_order",),
    ),
    # 3. Stage L allocates a load sector without checking buf_valid_q[alloc_ptr_q].
    "l_alloc_ignores_slot_busy": Mutation(
        "vec_vmu",
        "bmc",
        "vec_vmu.sv",
        (
            (
                "  assign l_load_alloc = l_valid_q && !is_store_q && !l_empty &&\n"
                "      !buf_valid_any[alloc_ptr_q] && !pay_valid_q[pay_wr_q];",
                "  assign l_load_alloc = l_valid_q && !is_store_q && !l_empty &&\n"
                "      !pay_valid_q[pay_wr_q];",
            ),
        ),
        ("p_identity", "p_alloc_free"),
        properties=f"{VECTOR}/vec_vmu.sv",
    ),
    # 4. Request queue payload is written even while its entry is still valid.
    "l_overwrites_valid_queue": Mutation(
        "vec_vmu",
        "bmc",
        "vec_vmu.sv",
        (("    if (!pay_valid_q[pay_wr_q]) begin", "    if (1'b1) begin"),),
        ("p_request_stable",),
        properties=f"{VECTOR}/vec_vmu.sv",
    ),
    # 5. ctx_issuing_q clears as soon as the last sector enters stage L.
    "issuing_clears_entering_l": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "          // Stage M -> Stage L\n"
                "          if (m_adv) begin\n"
                "            l_valid_q     <= 1'b1;",
                "          // Stage M -> Stage L\n"
                "          if (m_adv) begin\n"
                "            l_valid_q     <= 1'b1;\n"
                "            if (m_last_q) ctx_issuing_q[iss_ctx_q] <= 1'b0;",
            ),
        ),
        ("p_done_issued",),
        ("p_owner_conservation",),
    ),
    # 6. Stage G keeps the previous sector's cover bits at the hand-off.
    "handoff_keeps_prev_cover": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "              g_cover_cur_q   <= l_cover1_q;",
                "              g_cover_cur_q   <= g_cover_cur_q;",
            ),
            (
                "              g_cover_cur_q   <= l_cover0_q;",
                "              g_cover_cur_q   <= g_cover_cur_q;",
            ),
        ),
        ("p_gather_after_pending_write",),
        ("p_fwd_progress",),
    ),
    # 7. The hand-off loads g_fwd_ready_q from stage G's verdict instead of L's.
    "handoff_uses_g_verdict": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "      if (l_handoff) g_fwd_ready_q <= l_stream_rd_fire ? !l_pending1 : !l_pending0;",
                "      if (l_handoff) g_fwd_ready_q <= !g_pending_cur;",
            ),
        ),
        ("p_gather_after_pending_write",),
    ),
    # 8. The gather data register is not cleared at the hand-off.
    "handoff_keeps_gather_data": Mutation(
        "vec_vmu_ctx",
        "route_bmc",
        "vec_vmu.sv",
        (
            (
                "    if (l_handoff) st_sec_data_q <= '0;",
                "    if (1'b0) st_sec_data_q <= '0;",
            ),
        ),
        ("p_store_masked_zero",),
    ),
    # 9. The load request PA comes from stage A instead of stage L.
    "req_pa_from_stage_a": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "      pay_addr_q[pay_wr_q] <= is_store_q ? st_sec_pa_q : l_pa_q;",
                "      pay_addr_q[pay_wr_q] <= is_store_q ? st_sec_pa_q : prep_pa_d;",
            ),
        ),
        ("p_req_order",),
    ),
    # 10. An empty last sector is skipped in stage L without clearing store report.
    "empty_last_keeps_store_report": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "          if (l_skip && l_last_q) begin\n"
                "            ctx_issuing_q[iss_ctx_q]      <= 1'b0;\n"
                "            ctx_captured_q[iss_ctx_q]     <= 1'b1;\n"
                "            ctx_store_report_q[iss_ctx_q] <= 1'b0;",
                "          if (l_skip && l_last_q) begin\n"
                "            ctx_issuing_q[iss_ctx_q]      <= 1'b0;\n"
                "            ctx_captured_q[iss_ctx_q]     <= 1'b1;",
            ),
        ),
        ("p_store_mask",),
    ),
    # 11. Stages stay occupied and keep issuing after entering VMU_FATAL.
    "stages_advance_in_fatal": Mutation(
        "vec_vmu_ctx",
        "err_bmc",
        "vec_vmu.sv",
        (
            (
                "        a_valid_q     <= 1'b0;\n"
                "        m_valid_q     <= 1'b0;\n"
                "        l_valid_q     <= 1'b0;\n"
                "        g_valid_q     <= 1'b0;\n"
                "        g_rd_valid_q  <= 1'b0;\n"
                "        g_cap_valid_q <= 1'b0;",
                "        g_cap_valid_q <= 1'b0;",
            ),
        ),
        ("p_pipe_stage_order",),
    ),
    # 12. o_ready asserts even while pipeline stages are still occupied.
    "ready_with_stage_occupied": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign o_ready = (issue_state_q == VMU_IDLE) && (unit_empty || overlap_ok);",
                "  assign o_ready = (unit_empty || overlap_ok);",
            ),
        ),
        ("p_pipe_stage_order",),
    ),
    # 13. Streaming hand-off loads g_fwd_ready_q from the register being read
    #     (word 0) rather than the next register (word 1).
    "stream_verdict_uses_current_reg": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "      if (l_handoff) g_fwd_ready_q <= l_stream_rd_fire ? !l_pending1 : !l_pending0;",
                "      if (l_handoff) g_fwd_ready_q <= !l_pending0;",
            ),
        ),
        ("p_gather_after_pending_write",),
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + STREAM_HANDOFF_COPY),),
    ),
    # 14. A stage G read beat never sets the last-capture flag, so a store
    #     sector whose last register stage G reads never completes.
    "read_beat_never_last": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "              g_last_cap_q    <= (g_rd_reg_q == g_reg_hi_q);",
                "              g_last_cap_q    <= 1'b0;",
            ),
        ),
        ("p_pipe_last_cap_equiv",),
    ),
    # 15. Stage L's empty flag is never set, so a sector with no active byte
    #     is requested.
    "empty_flag_never_set": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "            l_empty_q     <= (prep_byte_mask_d == '0);",
                "            l_empty_q     <= 1'b0;",
            ),
        ),
        ("p_pipe_empty_equiv",),
    ),
}


def test_pipe_mutations_name_their_assertions() -> None:
    """Every planted bug names assertions its proof defines, and edits apply once."""
    for bug, mutation in MUTATIONS.items():
        proof = (ROOT / f"formal/{mutation.proof}.sby").read_text(encoding="utf-8")
        assert re.search(rf"^{re.escape(mutation.task)}\b", proof, re.M), bug
        apply_edits(proof, mutation.config, bug)
        if mutation.harness:
            harness = (ROOT / f"formal/{mutation.proof}_formal.sv").read_text(
                encoding="utf-8"
            )
            apply_edits(harness, mutation.harness, bug)
        properties = (ROOT / mutation.property_file).read_text(encoding="utf-8")
        for name in (*mutation.caught_by, *mutation.removed):
            assert f"{name} :" in properties, (bug, name)
        assert not set(mutation.caught_by) & set(mutation.removed), bug
        source = (ROOT / VECTOR / mutation.source).read_text(encoding="utf-8")
        apply_edits(source, mutation.edits, bug)


def test_pipe_mutations_follow_changed_proof_inputs() -> None:
    """CI must select each case when its proof, its RTL or this file changes."""
    from formal_selection import affected_nodes

    prefix = (
        "tests/test_vec_vmu_pipe_mutations.py::test_vec_vmu_pipe_rejects_planted_bug"
    )
    nodes = {case: f"{prefix}[{case}]" for case in MUTATIONS}
    for filename in ("tests/test_vec_vmu_pipe_mutations.py", f"{VECTOR}/vec_vmu.sv"):
        assert set(affected_nodes(list(nodes.values()), {ROOT / filename})) == set(
            nodes.values()
        ), filename
    for proof in {mutation.proof for mutation in MUTATIONS.values()}:
        selected = affected_nodes(list(nodes.values()), {ROOT / f"formal/{proof}.sby"})
        assert set(selected) == {
            nodes[case]
            for case, mutation in MUTATIONS.items()
            if mutation.proof == proof
        }, proof
    assert affected_nodes(list(nodes.values()), {ROOT / "README.md"}) == []


@pytest.mark.formal
@pytest.mark.parametrize("bug", sorted(MUTATIONS))
def test_vec_vmu_pipe_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
    """Each planted bug fails its named assertion with a counterexample trace."""
    if shutil.which("sby") is None:
        pytest.skip("SymbiYosys is unavailable")
    mutation = MUTATIONS[bug]
    proof = stage_proof(ROOT / f"formal/{mutation.proof}.sby", ROOT, tmp_path)
    config = apply_edits(proof.read_text(encoding="utf-8"), mutation.config, bug)
    proof.write_text(
        removal_script(config, mutation.task, mutation.removed), encoding="utf-8"
    )
    if mutation.harness:
        harness = proof.parent / f"{mutation.proof}_formal.sv"
        harness.write_text(
            apply_edits(harness.read_text(encoding="utf-8"), mutation.harness, bug),
            encoding="utf-8",
        )
    source = tmp_path / VECTOR / mutation.source
    source.write_text(
        apply_edits(source.read_text(encoding="utf-8"), mutation.edits, bug),
        encoding="utf-8",
    )
    logfile = tmp_path / "mutation.log"
    with logfile.open("w", encoding="utf-8") as log:
        result = formal_process.run(
            ["sby", "-f", proof.name, mutation.task],
            cwd=proof.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=MUTATION_TIMEOUT_S,
            check=False,
        )
    with logfile.open(encoding="utf-8") as log:
        output = "".join(deque(log, maxlen=160))
    assert result.returncode != 0, f"Mutation survived: {bug}"
    failed = {
        name.rsplit(".", 1)[-1]
        for name in re.findall(r"Assert failed in \S+: ([\w.$\\]+)", output)
    }
    assert failed and failed <= set(mutation.caught_by), output
    traces = proof.parent / f"{mutation.proof}_{mutation.task}"
    assert "DONE (FAIL," in output, output
    assert list(traces.glob("engine_*/trace*.vcd")), output
