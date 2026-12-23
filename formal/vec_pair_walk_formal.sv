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

// Six vector instructions through the real issue queue, engine and executors.
// The first is a packed dot and the second an FP form that can join it. The
// rest are any mix of the sharing forms, and every register group is free.
// Register reads and lane results are zero, because issue and port ownership
// read no data. The simulation checks of the unit, engine and executors are the
// properties.
`undef SYNTHESIS
`include "vec_int_exec.sv"
`include "vec_fp_exec.sv"
`include "vec_engine.sv"
`include "vec_unit.sv"
`define SYNTHESIS

module vec_vrf #(
    parameter int unsigned DEPTH = 32,
    parameter int unsigned WIDTH = 256,
    parameter int unsigned NR = 4,
    parameter int unsigned NW = 2,
    localparam int unsigned AddrBits = $clog2(DEPTH),
    localparam int unsigned Bytes = WIDTH / 8
) (
    input  logic                        i_clk,
    input  logic [NW-1:0]               i_we,
    input  logic [NW-1:0][AddrBits-1:0] i_waddr,
    input  logic [NW-1:0][   WIDTH-1:0] i_wdata,
    input  logic [NW-1:0][   Bytes-1:0] i_wbe,
    input  logic [NR-1:0][AddrBits-1:0] i_raddr,
    output logic [NR-1:0][   WIDTH-1:0] o_rdata
);
  assign o_rdata = '0;
endmodule

// verilog_lint: waive module-filename
module vec_mul_lane (
    input  logic                     i_clk,
    input  logic                     i_rst,
    input  logic                     i_valid,
    input  vec_pkg::mul_op_e         i_op,
    input  vec_pkg::sew_e            i_sew,
    input  logic             [ 63:0] i_x,
    input  logic             [ 63:0] i_y,
    input  logic             [ 63:0] i_z,
    output logic                     o_valid,
    output logic             [ 63:0] o_result,
    output logic             [127:0] o_wide
);
  logic [6:0] valid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= {valid_q[5:0], i_valid};
  end
  assign o_valid  = valid_q[6];
  assign o_result = '0;
  assign o_wide   = '0;
endmodule

// verilog_lint: waive module-filename
module vec_fp_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [17:0] valid_q;
  assign o_latency = i_kind >= 3'd3 && i_kind <= 3'd5 ? 5'd10 : i_aw != i_dw ? 5'd18 : 5'd9;
  assign o_pmu_normalize = 1'b0;
  assign o_ready = 1'b1;
  assign o_ready_next = 1'b1;
  assign o_valid = valid_q[0];
  assign o_result = '0;
  assign o_flags = 5'd1;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= (valid_q >> 1) | (18'(i_valid) << (o_latency - 5'd1));
  end
endmodule

// verilog_lint: waive module-filename
module vec_ordered_sum (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_acc,
    output logic o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  assign o_valid  = 1'b0;
  assign o_result = '0;
  assign o_flags  = '0;
endmodule

module vec_pair_walk_formal #(
    // 0: vfmacc.vv, 1: vfwmul.vf, 2: vfcvt.f.x.v, otherwise any of them.
    parameter int FORM   = 3,
    // Commit one instruction in every clock, or stall at arbitrary clocks.
    parameter bit STALLS = 1'b1
) (
    input logic i_clk,
    input logic i_commit_ok,
    input logic [5:0][12:0] i_program
);
  localparam int TagW = riscv_pkg::ReorderBufferTagWidth;
  typedef enum logic [2:0] {
    DOT,
    DOT_US,
    CVT,
    FMA,
    SCALE,
    MASK,
    SHIFT,
    MOVE
  } form_e;
  logic [7:0] t = 8'd0;
  wire rst = t == 8'd0;
  logic [5:0][12:0] program_q;
  logic [2:0] next_q;
  wire [2:0] slot = 3'(t - 8'd1);
  wire alloc = !rst && t <= 8'd6;
  wire commit = t >= 8'd4 && next_q < 3'd6 && {5'd0, next_q} + 8'd4 <= t &&
      (i_commit_ok || !STALLS);

  function automatic form_e form(input int k, input logic [12:0] raw);
    if (k == 0) return raw[0] ? DOT_US : DOT;
    if (k == 1) begin
      if (FORM == 0 || (FORM == 3 && raw[1:0] == 2'd0)) return FMA;
      if (FORM == 1 || (FORM == 3 && raw[1:0] == 2'd1)) return SCALE;
      return CVT;
    end
    return form_e'(raw[2:0]);
  endfunction
  function automatic logic [31:0] encode(input form_e f, input logic [12:0] raw);
    logic [4:0] vd, vs2, vs1;
    vd  = {raw[5:3], 2'b00};
    vs1 = {raw[8:6], 2'b00};
    vs2 = {raw[11:9], f == SCALE && raw[12], 1'b0};
    case (f)
      DOT: return {6'h2c, 1'b1, vs2, 5'd5, 3'd6, vd, 7'h57};
      DOT_US: return {6'h2e, 1'b1, vs2, 5'd5, 3'd6, vd, 7'h57};
      CVT: return {6'h12, 1'b1, vs2, 5'd3, 3'd1, vd, 7'h57};
      FMA: return {6'h2c, 1'b1, vs2, vs1, 3'd1, vd, 7'h57};
      SCALE: return {6'h38, 1'b1, vs2, 5'd10, 3'd5, vd, 7'h57};
      MASK: return {6'h09, 1'b1, vs2, 5'd15, 3'd3, vd, 7'h57};
      SHIFT: return {6'h29, 1'b1, vs2, 5'd4, 3'd3, vd, 7'h57};
      default: return {6'h17, 1'b1, 5'd0, 5'd25, 3'd4, vd, 7'h57};
    endcase
  endfunction
  function automatic logic [8:0] vtype(input form_e f);
    return f == SCALE ? 9'h009 : f == MASK || f == SHIFT ? 9'h002 : 9'h012;
  endfunction
  function automatic logic [15:0] vl(input form_e f);
    return f == MASK || f == SHIFT ? 16'd128 : 16'd32;
  endfunction
  form_e alloc_form, commit_form;
  assign alloc_form  = form(int'(slot), program_q[slot]);
  assign commit_form = form(int'(next_q), program_q[next_q]);
  logic idle, flags;
  logic [1:0] pending;

  vec_unit #(
      .VLEN(256),
      .CACHED_TIER_EN(1),
      .VMU_CONCURRENT(1),
      .DOT_FP_PAIR(1)
  ) u (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(0),
      .i_alloc(alloc),
      .i_alloc_tag(TagW'(slot)),
      .i_alloc_is_varith(1),
      .i_alloc_fault(0),
      .i_alloc_is_vtox(0),
      .i_alloc_is_vmem(0),
      .i_alloc_is_vload(0),
      .i_alloc_is_vcfg(0),
      .i_alloc_vtype(vtype(alloc_form)),
      .i_alloc_vmt_idx('0),
      .i_alloc_insn(encode(alloc_form, program_q[slot])),
      .i_alloc_2(0),
      .i_alloc_tag_2('0),
      .i_commit_valid(commit),
      .i_commit_tag(TagW'(next_q)),
      .i_commit_exception(0),
      .i_commit_value('0),
      .i_vcfg_commit_valid(0),
      .i_vl(vl(commit_form)),
      .i_vtype(vtype(commit_form)),
      .i_vstart(0),
      .i_vxrm(0),
      .i_frm(0),
      .i_alloc_is_vfscalar(0),
      .i_fp_read_data('0),
      .i_head_tag(TagW'(next_q + 3'(commit))),
      .i_rob_empty(next_q == 3'd6),
      .i_head_safe(1),
      .i_flush_all(0),
      .i_flush_spec(0),
      .i_flush_en(0),
      .i_flush_tag('0),
      .i_csr_wb_pending(0),
      .i_sq_committed_empty(1),
      .i_int_take_armed(0),
      .i_rf_read_data('0),
      .i_translate(0),
      .i_eff_priv_u(0),
      .i_sum(0),
      .i_mxr(0),
      .i_pm_mode('0),
      .i_tlb_invalidate(0),
      .i_walk_req_ready(1),
      .i_walk_resp_valid(0),
      .i_walk_resp('0),
      .i_lc_req_ready(1),
      .i_lc_resp_valid(0),
      .i_lc_resp_id('0),
      .i_lc_resp_data('0),
      .i_lc_resp_error(0),
      .i_grant(1),
      .o_csr_pending(pending),
      .o_idle(idle),
      .o_fp_flags_valid(flags)
  );
  logic [1:0] peers_q;
  logic starved_q, joined_q, released_q;
  always_ff @(posedge i_clk) begin
    if (t != 8'hff) t <= t + 8'd1;
    if (rst) begin
      program_q <= i_program;
      next_q <= '0;
    end else if (commit) next_q <= next_q + 3'd1;
    starved_q  <= !rst && u.eng_pair_starved;
    joined_q   <= !rst && (joined_q || u.join_fp);
    released_q <= !rst && (released_q || (joined_q && !u.pair_fp_q && !u.join_fp));
    if (rst || !u.pair_fp_q) peers_q <= '0;
    else if (u.pop && peers_q != 2'd3) peers_q <= peers_q + 2'd1;
    if (rst) begin
      // The widening form may overlap only the upper half of its destination.
      for (int k = 0; k < 6; k++) begin
        assume (form(k, i_program[k]) != SCALE || i_program[k][11:9] != i_program[k][5:3] ||
                i_program[k][12]);
      end
    end else begin
      p_starved_stops : assert (!starved_q || !u.pair_fp_q || !u.pop);
      c_join : cover (u.join_fp);
      c_hold : cover (u.u_engine.u_fp_exec.pair_wait);
      c_peer_dot : cover (u.pop_int_exec && u.peer_int && !u.aux_idle);
      c_peer_group : cover (u.pop_grp && u.peer_group);
      c_two_peers : cover (peers_q == 2'd2);
      c_deferred : cover (u.pair_fp_q && u.u_engine.fp_we && !u.u_engine.fp_wr_grant);
      c_released : cover (released_q && u.fp_idle);
    end
  end
endmodule
