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

// With initial reset, maintenance disabled and remaining traffic inputs free,
// induction proves that store_grant_open equals the conjunction of the live
// read-turn permission and absence of sampled demand hold, mirroring the
// simulation check, with zero explicit formal assumptions.
module coherence_l1d_store_grant (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_read_valid,
    input logic [2:0] i_read_id,
    input logic [1:0] i_read_kind,
    input logic [2:0] i_read_size,
    input logic [6:0] i_read_tag,
    input logic [31:0] i_address,
    input logic i_read_ready,
    input logic [7:0] i_write_mask,
    input logic [63:0] i_write_data,
    input logic i_write_atomic,
    input logic i_write_sc,
    input logic i_write_zero,
    input logic i_write_more,
    input logic i_next_same,
    input logic [6:0] i_write_tag,
    input logic i_atomic_protected,
    input logic i_sc_valid,
    input logic [31:0] i_sc_address,
    input logic [2:0] i_sc_size,
    input logic [6:0] i_sc_tag,
    input logic i_sc_commit,
    input logic i_sc_result_ready,
    input logic i_reservation_valid,
    input logic [31:0] i_reservation_addr,
    input logic [2:0] i_reservation_size,
    input logic i_cut_admit_ready,
    input logic i_cut_admit_clean,
    input logic i_cut_inval_done,
    input logic [3:0] i_d_ready,
    input logic i_p_valid,
    input logic [32+29:0] i_p,
    input logic i_r_ready,
    input logic i_w_ready,
    input logic i_wa_valid,
    input logic [32+10:0] i_wa,
    input logic i_g_valid,
    input logic [32+274:0] i_g,
    input logic [3:0] i_c_ready,
    input logic i_u_valid,
    input logic [32+14:0] i_u
);
  logic init_done_q = 1'b0;
  always_ff @(posedge i_clk) init_done_q <= 1'b1;
  wire rst = !init_done_q || i_rst;

  coherence_l1d #(
      .ADDR_WIDTH(32),
      .CACHE_BYTES(256),
      .WAYS(4),
      .MISSES(4),
      .STORE_RECORDS(8),
      .GRANT_LAUNCH(1'b1),
      .PROBE_FILTER(0)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(i_fatal_stop),
      .i_read_valid(i_read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(i_read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(i_read_tag),
      .i_address(i_address),
      .i_read_ready(i_read_ready),
      .i_write_mask(i_write_mask),
      .i_write_data(i_write_data),
      .i_write_atomic(i_write_atomic),
      .i_write_sc(i_write_sc),
      .i_write_zero(i_write_zero),
      .i_write_more(i_write_more),
      .i_next_same(i_next_same),
      .i_write_tag(i_write_tag),
      .i_atomic_protected(i_atomic_protected),
      .i_sc_valid(i_sc_valid),
      .i_sc_address(i_sc_address),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(i_sc_commit),
      .i_sc_result_ready(i_sc_result_ready),
      .i_reservation_valid(i_reservation_valid),
      .i_reservation_addr(i_reservation_addr),
      .i_reservation_size(i_reservation_size),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address('0),
      .i_cut_admit_ready(i_cut_admit_ready),
      .i_cut_admit_clean(i_cut_admit_clean),
      .i_cut_inval_done(i_cut_inval_done),
      .i_d_ready(i_d_ready),
      .i_p_valid(i_p_valid),
      .i_p(i_p),
      .i_r_ready(i_r_ready),
      .i_w_ready(i_w_ready),
      .i_wa_valid(i_wa_valid),
      .i_wa(i_wa),
      .i_g_valid(i_g_valid),
      .i_g(i_g),
      .i_c_ready(i_c_ready),
      .i_u_valid(i_u_valid),
      .i_u(i_u)
  );

  logic ref_demand_hold_q = 1'b0;
  logic prev_closed_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      ref_demand_hold_q <= 1'b0;
      prev_closed_q <= 1'b0;
    end else begin
      ref_demand_hold_q <= dut.demand_load_grant_eligible && !dut.grant_store_turn_next;
      prev_closed_q <= !dut.store_grant_open;
    end
  end

  always_ff @(posedge i_clk) begin
    if (!rst) begin
      p_store_grant_perm_exact :
      assert (dut.store_grant_open ==
              (!(dut.store_read_turn_q && dut.read_waiting_q) && !ref_demand_hold_q));

      c_closed_by_read_turn :
      cover (!dut.store_grant_open && (dut.store_read_turn_q && dut.read_waiting_q) &&
             !ref_demand_hold_q);
      c_closed_by_demand_hold :
      cover (!dut.store_grant_open && !(dut.store_read_turn_q && dut.read_waiting_q) &&
             ref_demand_hold_q);
      c_closed_by_both :
      cover (!dut.store_grant_open && (dut.store_read_turn_q && dut.read_waiting_q) &&
             ref_demand_hold_q);
      c_reopen_after_close : cover (dut.store_grant_open && prev_closed_q);
    end
  end
endmodule
