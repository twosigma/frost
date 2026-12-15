/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// verilog_syntax: parse-as-module-body

// One scheduled grant followed by a local read of its installed
// word. The choice covers load, LR, AMO and SC. A symbolic byte base gives
// distinct lane values; the watched word is free in the paired bounded check.
(* anyconst *) logic [1:0] f_go_case, f_go_word;
(* anyconst *) logic [7:0] f_go_initial_byte, f_go_write_byte;
logic f_go_sent_q, f_go_second_q, f_go_returned_q, f_go_first_returned_q;
logic f_go_g_pending_q, f_go_u_pending_q, f_go_completed_q;
logic f_go_check_sent_q, f_go_checked_q;
logic f_go_installed_q;
logic [5:0] f_go_cycle_q;
coh_d_t f_go_d_q;
coh_c_t f_go_c_q;
coh_g_t f_go_g;
coh_u_t f_go_u;
coh_p_t f_go_check;
coh_r_t f_go_checked_reply;
assign f_go_checked_reply = o_r;
logic [255:0] f_go_initial_line;
logic [63:0] f_go_written_word;
wire f_go_first_offer = active && !f_go_sent_q;
wire f_go_second_offer = active && f_go_completed_q && !f_go_second_q &&
    !atomic_q && !any_live && rd_valid_q == 0 && !o_read_valid && phase_q == Idle;
wire f_go_write_offer = atomic_q && atomic_granted_q && !atomic_written_q &&
    !atomic_write_q && (!atomic_sc_q || sc_committed_q);
(* keep *) wire f_go_read_offer = (f_go_first_offer && f_go_case != 3) || f_go_second_offer;
(* keep *) wire [2:0] f_go_read_id = f_go_second_offer ? 3'd1 : 3'd0;
(* keep *) wire [1:0] f_go_read_kind = f_go_second_offer ? ReadLoad : f_go_case;
(* keep *) wire f_go_sc_offer = f_go_first_offer && f_go_case == 3;
(* keep *) wire f_go_commit = atomic_q && atomic_sc_q && atomic_granted_q && !sc_committed_q;
(* keep *) wire [7:0] f_go_write_mask = f_go_write_offer ? 8'hff : 0;
(* keep *) wire f_go_probe_offer = f_go_case == 3 && f_go_g_pending_q && !f_go_check_sent_q;
(* keep *) wire f_go_grant_offer = f_go_g_pending_q && (f_go_case != 3 || f_go_checked_q);
wire [ADDR_WIDTH-1:0] f_go_cpu_address = ADDR_WIDTH'(32'h80000000) +
    ADDR_WIDTH'(f_go_word) * ADDR_WIDTH'(8);
always_comb begin
  for (int lane = 0; lane < 32; lane++)
  f_go_initial_line[8*lane+:8] = f_go_initial_byte ^ 8'(lane * 17);
  for (int lane = 0; lane < 8; lane++)
  f_go_written_word[8*lane+:8] = f_go_write_byte ^ 8'(lane * 17);
  f_go_check = '0;
  f_go_check.opcode = coherence_pkg::CheckSC;
  f_go_check.addr = f_go_d_q.addr;
  f_go_check.check_q = f_go_d_q.q;
  f_go_check.offset = f_go_d_q.offset;
  f_go_check.size = f_go_d_q.size;
  f_go_g = '0;
  f_go_g.q = f_go_d_q.q;
  f_go_g.addr = f_go_d_q.addr;
  f_go_g.opcode = f_go_case >= 2 ? coherence_pkg::GrantM : coherence_pkg::GrantS;
  f_go_g.data = f_go_initial_line;
  f_go_u = '0;
  f_go_u.q = f_go_c_q.q;
  f_go_u.addr = f_go_c_q.addr;
  f_go_u.tid = f_go_c_q.tid;
end

`ifdef GRANT_STALL
logic c_wait39, u_wait39;
(* keep *) wire [MISSES-1:0] c_ready39 = {MISSES{c_wait39}};
(* keep *) wire u_offer39 = f_go_u_pending_q && u_wait39;
wire c_block39 = |(o_c_valid & ~i_c_ready);
wire u_gap39 = f_go_u_pending_q && !i_u_valid;
wire release39 = c_wait39 && u_wait39 && i_u_valid && o_u_ready;
wire [2:0] owner39 = f_go_c_q.q.id[2:0];

always_ff @(posedge i_clk) begin
  if (i_rst) begin
    c_wait39 <= 0;
    u_wait39 <= 0;
  end else begin
    if (c_block39) c_wait39 <= 1;
    if (u_gap39) u_wait39 <= 1;
    if (f_past_valid && $past(!i_rst && c_block39))
      p_go_schedule_c_hold : assert ($stable(o_c_valid) && $stable(o_c));
    if (f_go_u_pending_q)
      p_go_schedule_u_owner :
      assert (f_go_c_q.q == f_go_d_q.q &&
          f_go_c_q.addr == f_go_d_q.addr && f_go_c_q.tid == f_go_g.tid &&
          live[owner39] && f_ep_phase[owner39][6]);
    if (f_go_cycle_q == 46) p_go_schedule_drain : assert (c_wait39 && u_wait39 && f_go_completed_q);
    c_go_c_block : cover (c_block39);
    c_go_u_gap : cover (u_gap39);
    c_go_u_load : cover (release39 && f_go_case == 0);
    c_go_u_lr : cover (release39 && f_go_case == 1);
    c_go_u_amo : cover (release39 && f_go_case == 2);
    c_go_u_sc : cover (release39 && f_go_case == 3);
  end
end
`endif
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    f_go_sent_q <= 0;
    f_go_second_q <= 0;
    f_go_returned_q <= 0;
    f_go_first_returned_q <= 0;
    f_go_g_pending_q <= 0;
    f_go_u_pending_q <= 0;
    f_go_completed_q <= 0;
    f_go_check_sent_q <= 0;
    f_go_checked_q <= 0;
    f_go_installed_q <= 0;
    f_go_cycle_q <= 0;
    f_go_d_q <= '0;
    f_go_c_q <= '0;
  end else begin
    if (f_go_cycle_q != 63) f_go_cycle_q <= f_go_cycle_q + 1'b1;
    if (f_go_first_offer && (f_go_case != 3 || o_sc_ready)) f_go_sent_q <= 1;
    if (f_go_second_offer) f_go_second_q <= 1;
    if (|(o_d_valid & i_d_ready))
      p_go_schedule_request :
      assert ($onehot(o_d_valid & i_d_ready) && !f_go_g_pending_q && !f_go_completed_q);
    for (int ep = 0; ep < MISSES; ep++) begin
      if (o_d_valid[ep] && i_d_ready[ep]) begin
        f_go_d_q <= o_d[ep];
        f_go_g_pending_q <= 1;
      end
      if (o_c_valid[ep] && i_c_ready[ep]) begin
        f_go_c_q <= o_c[ep];
        f_go_u_pending_q <= 1;
      end
    end
    if (i_p_valid && o_p_ready) f_go_check_sent_q <= 1;
    if (o_r_valid && i_r_ready) begin
      p_go_schedule_check :
      assert (f_go_case == 3 && f_go_check_sent_q &&
          f_go_checked_reply.opcode == coherence_pkg::CheckAck &&
          f_go_checked_reply.sc_valid && !f_go_checked_reply.error);
      f_go_checked_q <= 1;
    end
    if (i_g_valid && o_g_ready) f_go_g_pending_q <= 0;
    if (i_u_valid && o_u_ready) begin
      f_go_u_pending_q <= 0;
      f_go_completed_q <= 1;
    end
    if (o_read_valid) begin
      p_go_schedule_response :
      assert (!o_read_error &&
          ((o_read_id == 0 && f_go_case != 3 && f_go_sent_q && !f_go_first_returned_q &&
            o_read_data == f_go_initial_line[64*f_go_word+:64]) ||
           (o_read_id == 1 && f_go_second_q && !f_go_returned_q &&
            o_read_data == (f_go_case >= 2 ? f_go_written_word :
                f_go_initial_line[64*f_go_word+:64]))));
      if (o_read_id == 0) f_go_first_returned_q <= 1;
      if (o_read_id == 1) f_go_returned_q <= 1;
    end
    if (active && phase_q == Update && operation_q == GrantOp && update_ready) begin
      p_go_schedule_install :
      assert (!f_go_installed_q && !selected_grant_store &&
          update_mask_q == '1 && image_q == f_go_initial_line);
      f_go_installed_q <= 1;
    end
    if (f_go_cycle_q == 46)
      p_go_schedule_complete :
      assert (f_go_installed_q && f_go_returned_q && (f_go_case == 3 || f_go_first_returned_q));
    p_go_schedule_fatal : assert (!o_fatal);
    c_go_returned_load : cover (f_go_returned_q && f_go_case == 0);
    c_go_returned_lr : cover (f_go_returned_q && f_go_case == 1);
    c_go_returned_amo : cover (f_go_returned_q && f_go_case == 2);
    c_go_returned_sc : cover (f_go_returned_q && f_go_case == 3);
  end
  assume (i_rst == !f_past_valid);
  assume (!i_fatal_stop && !i_maint_valid && !i_wa_valid);
  assume (i_p_valid == f_go_probe_offer);
  assume (i_p == f_go_check);
  assume (i_read_valid == f_go_read_offer);
  assume (i_read_id == f_go_read_id);
  assume (i_read_kind == f_go_read_kind);
  assume (i_read_size == 3 && i_read_tag == 0 && i_address == f_go_cpu_address);
  assume (i_sc_valid == f_go_sc_offer);
  assume (i_sc_address == f_go_cpu_address && i_sc_size == 3 && i_sc_tag == 0);
  assume (i_sc_commit == f_go_commit);
  assume (i_write_mask == f_go_write_mask);
  assume (i_write_atomic && i_write_sc == atomic_sc_q && i_write_tag == atomic_tag_q);
  assume (i_write_data == f_go_written_word);
  assume (i_reservation_valid && i_reservation_addr == f_go_cpu_address && i_reservation_size == 3);
  assume (i_atomic_protected && i_read_ready && i_sc_result_ready);

`ifdef GRANT_STALL
  assume (i_d_ready == '1 && i_c_ready == c_ready39 && i_r_ready && i_w_ready);
`else
  assume (i_d_ready == '1 && i_c_ready == '1 && i_r_ready && i_w_ready);
`endif
  assume (i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
  assume (i_g_valid == f_go_grant_offer && i_g == f_go_g);

`ifdef GRANT_STALL
  assume (i_u_valid == u_offer39 && i_u == f_go_u);
`else
  assume (i_u_valid == f_go_u_pending_q && i_u == f_go_u);
`endif
end
