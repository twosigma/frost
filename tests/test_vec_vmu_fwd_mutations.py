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

"""Planted load-to-store forwarding and posted-store record bugs.

Each case edits the memory unit (or, for the admission invariants, the
proof code in vec_unit.sv) and runs one task of the proof that must catch
it. The run must fail the named assertion with a counterexample trace; a
timeout, an elaboration error, a failed cover or a pass does not count.
Assertions that would report the same defect earlier are removed from the
run, so the named one must catch it on its own.
"""

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess

import pytest

import formal_process
from sby_config import stage_proof

ROOT = Path(__file__).resolve().parents[1]
MUTATION_TIMEOUT_S = 660
VECTOR = "hw/rtl/cpu_and_mem/cpu/vector"


@dataclass(frozen=True)
class Mutation:
    """A planted bug, the proof task that must catch it and its assertions.

    The run must fail only assertions in caught_by. Assertions in removed are
    deleted first, because they report the same defect earlier. Harness
    edits add witness assumptions that only narrow the search; config edits
    change the task's engine or bound. An induction case must fail the
    induction step of a proof whose base case passes. The assertions live in
    formal/<proof>_formal.sv unless properties names another file.
    """

    proof: str
    task: str
    source: str
    edits: tuple[tuple[str, str], ...]
    caught_by: tuple[str, ...]
    removed: tuple[str, ...] = ()
    harness: tuple[tuple[str, str], ...] = ()
    config: tuple[tuple[str, str], ...] = ()
    induction: bool = False
    properties: str = ""

    @property
    def property_file(self) -> str:
        """The checkout path of the file that defines the assertions."""
        return self.properties or f"formal/{self.proof}_formal.sv"


SLOT_LOAD_ALIVE = "      slot_load_alive[s] = buf_valid_q[s] && !buf_store_q[s] &&"
REC_ENTER_DONE = (
    "  assign rec_enter_done = rec_valid_q && !rec_slot_busy && !(|ctx_can_retire);"
)
# The verdict ignores the writeback beat, so a read meets the write's edge
# and the read-first VRF returns the older byte.
WB_BEAT_TERM = (
    "  assign g_wb_meet = (wb_state_q == WB_BEAT) && g_meet_q[wb_slot_q];\n"
    "  assign l_wb_meet = (wb_state_q == WB_BEAT) && l_meet_q[wb_slot_q];",
    "  assign g_wb_meet = 1'b0;\n  assign l_wb_meet = 1'b0;",
)
# The window test of each load identity against the store sector.
WINDOW_MEET = "      slot_meet[s] = (apart > -17'sd32) && (apart < 17'sd32);"
BEAT_MEET = (
    "  assign g_wb_meet = (wb_state_q == WB_BEAT) && g_meet_q[wb_slot_q];\n"
    "  assign l_wb_meet = (wb_state_q == WB_BEAT) && l_meet_q[wb_slot_q];"
)
# Beat 1 of a two-register sector keeps beat 0's cover vector and verdict,
# so beat 1 reads before its own register's write.
STALE_NEXT_REG = (
    (
        "      else if (g_rd_fire) g_fwd_ready_q <= !g_pending_next;",
        "      else if (g_rd_fire) g_fwd_ready_q <= !g_pending_cur;",
    ),
    (
        "              g_cover_cur_q   <= g_cover_next_q;",
        "              g_cover_cur_q   <= g_cover_cur_q;",
    ),
)
ROUTE_LATER = ("p_gather_after_pending_write", "p_store_after_dependent_response")
# Witness assumptions follow this line of the context harness.
COPY_LOOP_ANCHOR = "  assign f_cmd_present = f_acc_q < 2'(NCmd);\n"
# A copy loop: a load of v8, a retired store of v8 to another sector and a
# second load of v8, each one whole register, presented at once.
COPY_LOOP = """  always_comb begin
    if (!i_rst) begin
      assume (f_store == 3'b010 && f_span == 3'b111 && f_shape == '0 && f_vd == '0);
      assume (f_off == {3'd0, 3'd3, 3'd0} && f_page == '0 && f_mask == '1);
      assume (f_present && f_req_ready && (f_port_req == 2'b00));
    end
  end
"""
# At VLEN 512: a load of v8 and a retired store of v8 to the other page, both
# whole registers at page offset 0, then a second load of v8, presented at
# once. The store's first sector reads v8 while the load sector of its other
# half may still be writing.
COPY_512 = """  always_comb begin
    if (!i_rst) begin
      assume (f_store == 3'b010 && f_span == 3'b111 && f_shape == '0 && f_vd == '0);
      assume (f_off == '0 && f_page == 3'b010 && f_mask == '1);
      assume (f_present && f_req_ready && (f_port_req == 2'b00));
    end
  end
"""
# At VLEN 512: a load of bytes 70..101 of v12's group (all in v13) at page
# offset 0x10 and a retired store of the same bytes at page offset 0x10 of the
# other page: v13's bytes fall in two sectors, and each store sector's window
# is one load sector's. Presentation, stalls and responses stay free.
SPLIT_512_COPY = """  always_comb begin
    if (!i_rst) begin
      assume (f_store[1:0] == 2'b10 && f_span[1:0] == 2'b11 && f_shape[1:0] == {2'd3, 2'd3});
      assume (f_vd[1:0] == {2'd2, 2'd2} && f_off[1:0] == {3'd2, 3'd2} && f_page[1:0] == 2'b01);
      assume (f_mask[1:0] == '1);
    end
  end
"""
# A load of v8..v9 at page offset 8 and a retired store of v8..v9 at page
# offset 8 of the other page, presented at once: v9 has bytes in both load
# sectors, and each store sector's window is one load sector's.
SPLIT_REGISTER_COPY = """  always_comb begin
    if (!i_rst) begin
      assume (f_store[1:0] == 2'b10 && f_span[1:0] == 2'b11 && f_shape[1:0] == {2'd1, 2'd1});
      assume (f_vd[1:0] == '0 && f_off[1:0] == {3'd1, 3'd1} && f_page[1:0] == 2'b10);
      assume (f_mask[1:0] == '1 && f_present && f_req_ready && (f_port_req == 2'b00));
    end
  end
"""
# A load of v8..v9 at page offset 8, so its first sector writes both
# registers and its second only v9, and a retired store of v8..v9 from one
# aligned sector of the other page, presented at once.
TWO_REGISTER_COPY = """  always_comb begin
    if (!i_rst) begin
      assume (f_store[1:0] == 2'b10 && f_span[1:0] == 2'b11 && f_shape[1:0] == {2'd1, 2'd1});
      assume (f_vd[1:0] == '0 && f_off[1:0] == {3'd3, 3'd1} && f_page[1:0] == 2'b10);
      assume (f_mask[1:0] == '1 && f_present && f_req_ready && (f_port_req == 2'b00));
    end
  end
"""

MUTATIONS = {
    "wb_beat_term": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (WB_BEAT_TERM,),
        ("p_gather_after_pending_write",),
    ),
    "stale_next_reg": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        STALE_NEXT_REG,
        ("p_gather_after_pending_write",),
    ),
    # Identities record their register ranges without vd, so no absolute
    # register the store reads ever matches a pending load.
    "relative_range": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "            buf_abs_lo_q[alloc_ptr_q]   <= l_abs_lo_q;\n"
                "            buf_abs_hi_q[alloc_ptr_q]   <= l_abs_hi_q;",
                "            buf_abs_lo_q[alloc_ptr_q]   <= 5'(l_reg_lo_q);\n"
                "            buf_abs_hi_q[alloc_ptr_q]   <= 5'(l_reg_hi_q);",
            ),
        ),
        ("p_gather_after_pending_write",),
    ),
    # The same two verdict bugs through the read-first VRF model: the store's
    # request carries a byte older than the load's response.
    "wb_beat_term_route": Mutation(
        "vec_vmu_ctx",
        "route_bmc",
        "vec_vmu.sv",
        (WB_BEAT_TERM,),
        ("p_fwd_route_data",),
        ROUTE_LATER,
    ),
    # On a fixed two-register copy the stale read meets the second load
    # sector early in the trace.
    "stale_next_reg_route": Mutation(
        "vec_vmu_ctx",
        "route_bmc",
        "vec_vmu.sv",
        STALE_NEXT_REG,
        ("p_fwd_route_data",),
        ROUTE_LATER,
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + TWO_REGISTER_COPY),),
    ),
    # A load identity counts as pending only once its response has arrived,
    # so the store reads and requests before the response.
    "pending_after_response": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                SLOT_LOAD_ALIVE,
                "      slot_load_alive[s] = buf_valid_q[s] && buf_ready_q[s] && "
                "!buf_store_q[s] &&",
            ),
        ),
        ("p_store_after_dependent_response",),
        ("p_gather_after_pending_write",),
    ),
    # A load identity counts as pending only until its response arrives, so
    # the store reads before the writeback writes the bytes it captures.
    "pending_until_response": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                SLOT_LOAD_ALIVE,
                "      slot_load_alive[s] = buf_valid_q[s] && !buf_ready_q[s] && "
                "!buf_store_q[s] &&",
            ),
        ),
        ("p_gather_after_pending_write",),
    ),
    # A store identity's stale register fields count, so the store waits on
    # its own earlier sector until that sector's acknowledgement.
    "store_identity_pending": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        ((SLOT_LOAD_ALIVE, "      slot_load_alive[s] = buf_valid_q[s] &&"),),
        ("p_fwd_progress",),
    ),
    # Byte-range waits. The window test drops load windows that start before
    # the store sector's, so a sector reads a register before the load sector
    # sharing its earlier bytes has written them.
    "window_one_sided": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                WINDOW_MEET,
                "      slot_meet[s] = (apart >= 17'sd0) && (apart < 17'sd32);",
            ),
        ),
        ("p_gather_after_pending_write",),
    ),
    # The window test from the first sector stays for the next one, so a
    # later sector skips the load sector it shares bytes with.
    "window_kept_across_sectors": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "            l_meet_q      <= slot_meet;\n"
                "            for (int s = 0; s < NumSlots; s++) begin\n"
                "              l_cover0_q[s] <= (buf_abs_lo_q[s] <= m_abs_lo) && "
                "(m_abs_lo <= buf_abs_hi_q[s]) &&\n"
                "                  slot_meet[s];\n"
                "              l_cover1_q[s] <= (buf_abs_lo_q[s] <= m_abs_r1) && "
                "(m_abs_r1 <= buf_abs_hi_q[s]) &&\n"
                "                  slot_meet[s];\n"
                "              l_cover2_q[s] <= (buf_abs_lo_q[s] <= m_abs_r2) && "
                "(m_abs_r2 <= buf_abs_hi_q[s]) &&\n"
                "                  slot_meet[s];\n"
                "            end",
                "            l_meet_q <= (|l_meet_q) ? l_meet_q : slot_meet;\n"
                "            for (int s = 0; s < NumSlots; s++) begin\n"
                "              l_cover0_q[s] <= (buf_abs_lo_q[s] <= m_abs_lo) && "
                "(m_abs_lo <= buf_abs_hi_q[s]) &&\n"
                "                  ((|l_meet_q) ? l_meet_q[s] : slot_meet[s]);\n"
                "              l_cover1_q[s] <= (buf_abs_lo_q[s] <= m_abs_r1) && "
                "(m_abs_r1 <= buf_abs_hi_q[s]) &&\n"
                "                  ((|l_meet_q) ? l_meet_q[s] : slot_meet[s]);\n"
                "              l_cover2_q[s] <= (buf_abs_lo_q[s] <= m_abs_r2) && "
                "(m_abs_r2 <= buf_abs_hi_q[s]) &&\n"
                "                  ((|l_meet_q) ? l_meet_q[s] : slot_meet[s]);\n"
                "            end",
            ),
        ),
        ("p_gather_after_pending_write",),
    ),
    # The writeback beat counts against the window of whichever identity is
    # next to allocate, so a read meets the beat that writes its bytes. At
    # VLEN 512 a store sector's first read can meet a load sector's only beat;
    # the fixed copy reaches it at step 14.
    "beat_window_of_other_identity": Mutation(
        "vec_vmu_ctx",
        "v512_bmc",
        "vec_vmu.sv",
        (
            (
                BEAT_MEET,
                "  assign g_wb_meet = (wb_state_q == WB_BEAT) && g_meet_q[alloc_ptr_q];\n"
                "  assign l_wb_meet = (wb_state_q == WB_BEAT) && l_meet_q[alloc_ptr_q];",
            ),
        ),
        ("p_gather_after_pending_write",),
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + COPY_512),),
    ),
    # Register-granular waits: every identity writing the register counts,
    # so a store sector waits for the load sector of the register's other
    # bytes. The fixed copy's second register spans two load sectors.
    "window_ignored": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        ((WINDOW_MEET, "      slot_meet[s] = 1'b1;"),),
        ("p_fwd_progress",),
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + SPLIT_REGISTER_COPY),),
    ),
    # The writeback beat counts for any window, so a store sector waits a
    # cycle for a beat that writes only the register's other bytes.
    "beat_window_ignored": Mutation(
        "vec_vmu_ctx",
        "v512_bmc",
        "vec_vmu.sv",
        (
            (
                BEAT_MEET,
                "  assign g_wb_meet = (wb_state_q == WB_BEAT);\n"
                "  assign l_wb_meet = (wb_state_q == WB_BEAT);",
            ),
        ),
        ("p_fwd_progress",),
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + SPLIT_512_COPY),),
    ),
    # The move leaves the store's earlier identities with its freed context.
    "move_keeps_identity_owner": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "              buf_rec_q[s] <= 1'b1;",
                "              buf_rec_q[s] <= buf_rec_q[s];",
            ),
        ),
        ("p_owner_conservation",),
    ),
    # The move leaves a queued request with the freed context.
    "move_keeps_request_owner": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "(pay_ctx_q[e] == move_ctx)) pay_rec_q[e] <= 1'b1;",
                "(pay_ctx_q[e] == move_ctx)) pay_rec_q[e] <= pay_rec_q[e];",
            ),
        ),
        ("p_owner_conservation",),
    ),
    # The move also completes the store's context, so the store completes
    # twice: on the move and from the record.
    "move_pulses_done": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "          ctx_live_q[move_ctx] <= 1'b0;",
                "          ctx_live_q[move_ctx] <= 1'b0;\n"
                "          ctx_done_q[move_ctx] <= 1'b1;",
            ),
        ),
        ("p_done_once",),
        ("p_done_drained", "p_done_issued", "p_posted_vmt"),
    ),
    # The record completes on the edge a context completes, and the
    # context's index overwrites the record's completion. The store-busy and
    # idle outputs see the lost store first.
    "record_overwrites_completion": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                REC_ENTER_DONE,
                "  assign rec_enter_done = rec_valid_q && !rec_slot_busy;",
            ),
            (
                "  assign o_vmt_done_idx = rec_done_q ? rec_vmt_idx_q : "
                "ctx_vmt_idx_q[done_ctx];",
                "  assign o_vmt_done_idx = (|ctx_done_q) ? ctx_vmt_idx_q[done_ctx] : "
                "rec_vmt_idx_q;",
            ),
        ),
        ("p_done_once",),
        ("p_store_busy", "p_idle_empty"),
    ),
    # The record empties without completing when a context completes on the
    # same edge. The store-busy output and the live-command bound (two
    # contexts plus the record) see the lost store on the same edge.
    "record_drops_completion": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                REC_ENTER_DONE,
                "  assign rec_enter_done = rec_valid_q && !rec_slot_busy;",
            ),
            (
                "          rec_done_q  <= 1'b1;",
                "          rec_done_q  <= !(|ctx_can_retire);",
            ),
        ),
        ("p_done_once",),
        ("p_store_busy", "p_two_contexts"),
    ),
    # The record completes, releasing its VMT entry, on the acknowledgement
    # of any identity it owns.
    "record_first_ack": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                REC_ENTER_DONE,
                "  assign rec_enter_done = rec_valid_q &&\n"
                "      (!rec_slot_busy || (i_lc_resp_valid && buf_rec_q[resp_slot])) && "
                "!(|ctx_can_retire);",
            ),
        ),
        ("p_posted_vmt",),
        ("p_done_drained", "p_done_issued", "p_owner_conservation"),
    ),
    # Serial stores move into the record too.
    "serial_store_moves": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign move_cap = rec_free && capture_last && ctx_store_q[iss_ctx_q] &&\n"
                "      ctx_free_vmt_q[iss_ctx_q] && (g_last_cap || ctx_slot_busy[iss_ctx_q]);",
                "  assign move_cap = rec_free && capture_last && ctx_store_q[iss_ctx_q] &&\n"
                "      (g_last_cap || ctx_slot_busy[iss_ctx_q]);",
            ),
            (
                "        ctx_free_vmt_q[c] && ctx_captured_q[c] && !ctx_issuing_q[c] && "
                "ctx_slot_busy[c];",
                "        ctx_captured_q[c] && !ctx_issuing_q[c] && ctx_slot_busy[c];",
            ),
        ),
        ("p_serial_stays",),
    ),
    # A store held only by the record is not reported busy.
    "record_not_busy": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (("    if (rec_valid_q) o_store_busy = 1'b1;\n", ""),),
        ("p_store_busy",),
    ),
    # The unit-empty test ignores the record, so a command that must run
    # alone starts beside it.
    "record_not_in_empty": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign unit_empty = !(|ctx_live_q) && !(|ctx_done_q) && !rec_busy_q;",
                "  assign unit_empty = !(|ctx_live_q) && !(|ctx_done_q);",
            ),
        ),
        ("p_serial_alone",),
    ),
    # o_idle ignores the record.
    "record_not_in_idle": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign o_idle = (issue_state_q == VMU_IDLE) && !(|ctx_live_q) && "
                "!(|ctx_done_q) && !rec_busy_q;",
                "  assign o_idle = (issue_state_q == VMU_IDLE) && !(|ctx_live_q) && "
                "!(|ctx_done_q);",
            ),
        ),
        ("p_idle_empty",),
    ),
    # The acceptance check omits the record's segments.
    "record_segments_ignored": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (("    if (Fwd && rec_valid_q &&", "    if (1'b0 && rec_valid_q &&"),),
        ("p_after_older_store",),
    ),
    # A store waiting for a forwarded register gives up the issue datapath,
    # so the next load starts once the older load completes, before the
    # store's capture. The request order and its attribution fail on the
    # next load's request first. The next load's write lands at step 21, so
    # a copy loop of whole registers is fixed and the bound raised.
    "next_load_before_capture": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "            end else begin\n"
                "              g_cap_valid_q <= 1'b0;\n"
                "            end",
                "            end else begin\n"
                "              g_cap_valid_q <= 1'b0;\n"
                "              if (g_rd_valid_q && !g_fwd_ready_q) begin\n"
                "                issue_state_q <= VMU_IDLE;\n"
                "                g_valid_q     <= 1'b0;\n"
                "                g_rd_valid_q  <= 1'b0;\n"
                "              end\n"
                "            end",
            ),
        ),
        ("p_write_after_older_gather",),
        (
            "p_req_order",
            "p_req_kind",
            "p_owner_conservation",
            "p_fwd_progress",
            "p_pipe_stage_order",
        ),
        harness=((COPY_LOOP_ANCHOR, COPY_LOOP_ANCHOR + COPY_LOOP),),
        config=(("ctx_bmc: depth 18\n", "ctx_bmc: depth 24\n"),),
    ),
    # The exemption's load mask leaves out serial loads, so a store forwards
    # from a serial load.
    "serial_producer_forwards": Mutation(
        "vec_vmu_ctx",
        "ctx_bmc",
        "vec_vmu.sv",
        (
            (
                "      if (!ctx_free_vmt_q[c]) serial_load_mask = serial_load_mask | "
                "ctx_load_mask_q[c];",
                "      if (1'b0) serial_load_mask = serial_load_mask | ctx_load_mask_q[c];",
            ),
        ),
        ("p_serial_producer",),
    ),
    # A store waiting in stage G keeps reading after a response error.
    "fatal_gather": Mutation(
        "vec_vmu_ctx",
        "err_bmc",
        "vec_vmu.sv",
        (
            (
                "        issue_state_q <= VMU_FATAL;\n"
                "        wb_state_q    <= WB_IDLE;\n"
                "        a_valid_q     <= 1'b0;\n"
                "        m_valid_q     <= 1'b0;\n"
                "        l_valid_q     <= 1'b0;\n"
                "        g_valid_q     <= 1'b0;\n"
                "        g_rd_valid_q  <= 1'b0;\n"
                "        g_cap_valid_q <= 1'b0;",
                "        if (!g_rd_valid_q) issue_state_q <= VMU_FATAL;\n"
                "        wb_state_q    <= WB_IDLE;\n"
                "        a_valid_q     <= 1'b0;\n"
                "        m_valid_q     <= 1'b0;\n"
                "        l_valid_q     <= 1'b0;\n"
                "        if (!g_rd_valid_q) g_valid_q <= 1'b0;\n"
                "        g_cap_valid_q <= 1'b0;",
            ),
        ),
        ("p_err_no_gather",),
    ),
    # The record's VMT release is not held back by a response error.
    "fatal_record_release": Mutation(
        "vec_vmu_ctx",
        "err_bmc",
        "vec_vmu.sv",
        (
            (
                "  assign o_vmt_done_valid = o_done && (rec_done_q || ctx_free_vmt_q[done_ctx]);",
                "  assign o_vmt_done_valid = rec_done_q || (o_done && ctx_free_vmt_q[done_ctx]);",
            ),
        ),
        ("p_err_no_done",),
    ),
    # The forwarding build resets its record valid: the idle unit differs.
    "idle_record_valid": Mutation(
        "vec_vmu_fwd_idle",
        "prove",
        "vec_vmu.sv",
        (("      rec_valid_q        <= 1'b0;", "      rec_valid_q        <= Fwd;"),),
        ("p_idle_outputs",),
    ),
    # The forwarding exemption is granted by dropping the live load's report
    # when a store of its registers is accepted, so the load's group leaves
    # o_load_mask and the per-context report the vector unit registers, and
    # an FP reader of the load's destination issues early. The registered
    # hazard check and the off-head load summary see the dropped report
    # first; the FP reservation rule must catch the early reader.
    "exemption_drops_load_report": Mutation(
        "vec_fp_mem_overlap",
        "queue_bmc",
        "vec_vmu.sv",
        (
            (
                "            ctx_store_report_q[alloc_ctx] <= i_is_store;",
                "            ctx_store_report_q[alloc_ctx] <= i_is_store;\n"
                "            if (i_is_store && (|(cmd_reg_mask & ctx_mask_q[~alloc_ctx])))\n"
                "              ctx_load_report_q[~alloc_ctx] <= 1'b0;",
            ),
        ),
        (
            "p_reservations_disjoint",
            "p_no_vmu_load_write_fp_rw",
            "p_no_vmu_store_read_fp_wr",
        ),
        ("p_vmu_hazard_q_exact", "p_q_load_summary"),
        # The SMT engine names the failing assertion and writes the witness.
        config=(
            ("queue_bmc: abc bmc3", "queue_bmc: smtbmc boolector"),
            ("queue_bmc: timeout 9600", f"queue_bmc: timeout {MUTATION_TIMEOUT_S}"),
        ),
    ),
    # Drop only the posted record's VMT ownership and distinctness terms.
    # Retain busy and completion exclusion so an impossible valid-but-idle
    # record cannot cause a command conflict before the ownership check.
    # The full invariants prove at this same four-step induction depth.
    "owner_without_record": Mutation(
        "vec_unit_prepare",
        "admit_owner_prove",
        "vec_unit.sv",
        (
            (
                "      assert ((u_vmu.rec_busy_q == (u_vmu.rec_valid_q || u_vmu.rec_done_q)) &&\n"
                "          (!u_vmu.rec_busy_q ||\n"
                "           (f_owned[u_vmu.rec_vmt_idx_q] && !f_finished[u_vmu.rec_vmt_idx_q])));\n",
                "      assert (u_vmu.rec_busy_q == (u_vmu.rec_valid_q || u_vmu.rec_done_q));\n",
            ),
            (
                "          u_vmu.ctx_vmt_idx_q[0] != u_vmu.ctx_vmt_idx_q[1]) &&\n"
                "          (!((u_vmu.ctx_live_q[0] || u_vmu.ctx_done_q[0]) &&\n"
                "          (u_vmu.rec_valid_q || u_vmu.rec_done_q)) ||\n"
                "          u_vmu.ctx_vmt_idx_q[0] != u_vmu.rec_vmt_idx_q) &&\n"
                "          (!((u_vmu.ctx_live_q[1] || u_vmu.ctx_done_q[1]) &&\n"
                "          (u_vmu.rec_valid_q || u_vmu.rec_done_q)) ||\n"
                "          u_vmu.ctx_vmt_idx_q[1] != u_vmu.rec_vmt_idx_q));\n",
                "          u_vmu.ctx_vmt_idx_q[0] != u_vmu.ctx_vmt_idx_q[1]));\n",
            ),
        ),
        ("p_completion_owned", "p_completion_once", "p_owner_ctx0", "p_owner_ctx1"),
        config=(("admit_owner_prove: depth 12\n", "admit_owner_prove: depth 4\n"),),
        induction=True,
        properties=f"{VECTOR}/vec_unit.sv",
    ),
}


def mutation_timeout_s(bug: str) -> int:
    """Only the exemption_drops_load_report case runs with three workers."""
    assert bug in MUTATIONS
    return MUTATION_TIMEOUT_S if bug == "exemption_drops_load_report" else 540


def removal_script(config: str, task: str, removed: tuple[str, ...]) -> str:
    """Remove the listed assertions at the end of the task's script.

    The script's assertion-count guards run first and still see them.
    """
    if not removed:
        return config
    head, files = config.split("\n[files]\n")
    added = "".join(f"{task}: chformal -assert -remove c:*{name}\n" for name in removed)
    return f"{head.rstrip()}\n{added}\n[files]\n{files}"


def apply_edits(text: str, edits: tuple[tuple[str, str], ...], bug: str) -> str:
    """Replace each anchor, which must occur exactly once."""
    for old, new in edits:
        assert text.count(old) == 1, (bug, old)
        text = text.replace(old, new)
    return text


def test_mutations_name_their_assertions() -> None:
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


def test_mutations_follow_changed_proof_inputs() -> None:
    """CI must select each case when its proof, its RTL or this file changes."""
    from formal_selection import affected_nodes

    prefix = "tests/test_vec_vmu_fwd_mutations.py::test_vec_vmu_fwd_rejects_planted_bug"
    nodes = {case: f"{prefix}[{case}]" for case in MUTATIONS}
    for filename in ("tests/test_vec_vmu_fwd_mutations.py", f"{VECTOR}/vec_vmu.sv"):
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
def test_vec_vmu_fwd_rejects_planted_bug(tmp_path: Path, bug: str) -> None:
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
            timeout=mutation_timeout_s(bug),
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
    if mutation.induction:
        # The base case holds; the induction step has a counterexample.
        assert "returned pass for basecase" in output, output
        assert "returned FAIL for induction" in output, output
        assert list(traces.glob("engine_*/trace_induct.vcd")), output
    else:
        assert "DONE (FAIL," in output, output
        assert list(traces.glob("engine_*/trace*.vcd")), output
