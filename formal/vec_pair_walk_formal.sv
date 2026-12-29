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

// Normally six vector instructions through the real issue queue, engine and executors.
// The first is a packed dot and the second an FP form that can join it. The
// rest are any mix of the sharing forms, and every register group is free.
// Register reads and lane results are zero, because issue and port ownership
// read no data. The simulation checks of the unit, engine and executors are the
// properties.
//
// STARVE sends one full dot, a disjoint vfmacc.vv and 24 more full dots.
// Five competing commands in the short walk can deny at most 20 clocks.
// The longer stream can cross the 32-clock port starvation threshold.
//
// FORM 4 and 5 add BF16 instructions. In both, two of the six instructions are
// packed dots, one FP form shares the ports with a dot, another runs alone and
// can read ahead, and two are BF16. The orders differ:
//   4  dot, BF16, FP alone, dot, FP sharing, BF16
//   5  dot, FP sharing, BF16, FP alone, dot, BF16
// Each instruction writes its own group and reads either groups that no
// instruction writes or the destination just before it. The BF16 instructions
// and the FP form that runs alone take two rows, enough to read ahead once.
`undef SYNTHESIS
`include "vec_int_exec.sv"
`include "vec_fp_exec.sv"
`include "vec_matrix_bf16_pair.sv"
`include "vec_matrix_int_reduce.sv"
`include "vec_matrix_exec.sv"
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
module vec_mul_lane #(
    parameter bit FRAC_ROUND = 1'b0
) (
    input  logic                     i_clk,
    input  logic                     i_rst,
    input  logic                     i_valid,
    input  vec_pkg::mul_op_e         i_op,
    input  vec_pkg::sew_e            i_sew,
    input  logic             [ 63:0] i_x,
    input  logic             [ 63:0] i_y,
    input  logic             [ 63:0] i_z,
    input  logic             [  7:0] i_late_z_en = 8'd0,
    input  logic             [ 63:0] i_late_z = 64'd0,
    input  logic             [  1:0] i_vxrm = 2'd0,
    output logic             [ 63:0] o_scaled,
    output logic             [  7:0] o_overflow,
    output logic                     o_valid,
    output logic             [ 63:0] o_result,
    output logic             [127:0] o_wide
);
  logic [6:0] valid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= {valid_q[5:0], i_valid};
  end
  assign o_valid = valid_q[6];
  assign o_result = '0;
  assign o_wide = '0;
  assign o_scaled = '0;
  assign o_overflow = '0;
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
  `include "vec_fp_service_latency.svh"

  logic [MaxLatency-1:0] valid_q;
  assign o_latency = service_latency(i_kind, i_aw, i_bw, i_dw);
  assign o_pmu_normalize = 1'b0;
  assign o_ready = 1'b1;
  assign o_ready_next = 1'b1;
  assign o_valid = valid_q[0];
  assign o_result = '0;
  assign o_flags = 5'd1;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= (valid_q >> 1) | (MaxLatency'(i_valid) << (o_latency - 5'd1));
  end
endmodule

// verilog_lint: waive module-filename
module vec_fp_fma_lite_lane #(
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
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  vec_fp_lane #(
      .EXECUTOR_ONLY(EXECUTOR_ONLY)
  ) u_impl (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_kind,
      .i_op,
      .i_aw,
      .i_bw,
      .i_dw,
      .i_rm,
      .i_signed(1'b0),
      .i_neg_prod,
      .i_neg_add,
      .i_a,
      .i_b,
      .i_c,
      .o_pmu_normalize(),
      .o_ready,
      .o_ready_next,
      .o_valid,
      .o_latency,
      .o_result,
      .o_flags
  );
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
    parameter int unsigned VLEN = 256,
    // 0: vfmacc.vv, 1: vfwmul.vf, 2: vfcvt.f.x.v, 3: any of them, 4 and 5: BF16 too.
    parameter int FORM = 3,
    // Commit one instruction in every clock, or stall at arbitrary clocks.
    parameter bit STALLS = 1'b1,
    parameter bit STARVE = 1'b0,
    parameter bit BF16_COVER = 1'b0
) (
    input logic i_clk,
    input logic i_commit_ok,
    input logic [5:0][12:0] i_program
);
  localparam int TagW  = riscv_pkg::ReorderBufferTagWidth;
  localparam bit Bf16  = FORM >= 4;
  // Places in the BF16 programs: the first BF16 instruction, which the FP form
  // that runs alone follows, and the second dot.
  localparam int First = FORM == 4 ? 1 : 2, Alone = First + 1, Second = FORM == 4 ? 3 : 4;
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
  // The BF16 programs have no mask, shift or move, so BF16 takes those codes.
  localparam form_e BfWiden = MASK, BfNarrow = SHIFT, BfMac = MOVE;
  logic [7:0] t = 8'd0;
  wire rst = t == 8'd0;
  logic [5:0][12:0] program_q;
  // The BF16 cover driver may select a second program on the reset
  // edge. Keep all six instructions in each original program intact.
  wire contended = BF16_COVER && program_q[0][12];
  localparam int Commands = STARVE ? 26 : 6;
  localparam int CountW   = $clog2(Commands + 1);
  logic [CountW-1:0] next_q;
  logic hold_q;
  wire [CountW-1:0] slot = CountW'(t - 8'd1);
  wire alloc = !rst && t <= Commands;
  // The long walk can fill the queue. The hold applies to the commit
  // reported on the next clock over the registered bus.
  wire commit = t >= 8'd4 && next_q < Commands && 8'(next_q) + 8'd4 <= t &&
      (i_commit_ok || !STALLS) && (!STARVE || !hold_q);
  wire [CountW-1:0] head = next_q + CountW'(commit);

  function automatic form_e form(input int k, input logic [12:0] raw);
    if (contended) begin
      case (k)
        1, 4: return FMA;
        5: return BfMac;
        default: return DOT;
      endcase
    end
    if (k == 0) return raw[0] ? DOT_US : DOT;
    if (Bf16) begin
      if (k == First || k == 5)
        return raw[1:0] == 2'd0 ? BfWiden : raw[1:0] == 2'd1 ? BfNarrow : BfMac;
      if (k == Second) return raw[0] ? DOT_US : DOT;
      return raw[1:0] == 2'd0 ? FMA : raw[1:0] == 2'd1 ? SCALE : CVT;
    end
    if (k == 1) begin
      if (FORM == 0 || (FORM == 3 && raw[1:0] == 2'd0)) return FMA;
      if (FORM == 1 || (FORM == 3 && raw[1:0] == 2'd1)) return SCALE;
      return CVT;
    end
    return form_e'(raw[2:0]);
  endfunction
  function automatic logic [12:0] fields(input int k, input logic [12:0] raw);
    if (!Bf16) return raw;
    return {1'b0, raw[3] ? 3'(k) : 3'd7, raw[2] ? 3'(k) : 3'd0, 3'(k + 1), 1'b0, raw[1:0]};
  endfunction
  function automatic logic [31:0] encode(input form_e f, input logic [12:0] raw);
    logic [4:0] vd, vs2, vs1;
    vd  = {raw[5:3], 2'b00};
    vs1 = {raw[8:6], 2'b00};
    vs2 = {raw[11:9], f == SCALE && raw[12], 1'b0};
    if (Bf16) begin
      if (f == BfWiden) return {6'h12, 1'b1, vs2, 5'd13, 3'd1, vd, 7'h57};
      if (f == BfNarrow) return {6'h12, 1'b1, vs2, 5'd29, 3'd1, vd, 7'h57};
      if (f == BfMac) return {6'h3b, 1'b1, vs2, vs1, 3'd1, vd, 7'h57};
    end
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
    if (Bf16) return f >= SCALE ? 9'h009 : 9'h012;
    return f == SCALE ? 9'h009 : f == MASK || f == SHIFT ? 9'h002 : 9'h012;
  endfunction
  function automatic logic [15:0] vl(input form_e f, input logic [2:0] k);
    if (contended) return k >= 4 ? 16'(VLEN / 16) : 16'(VLEN / 8);
    if (Bf16) return f >= BfWiden || k == 3'(Alone) ? 16'(VLEN / 16) : 16'(VLEN / 8);
    return f == MASK || f == SHIFT ? 16'(VLEN / 2) : 16'(VLEN / 8);
  endfunction
  form_e alloc_form, commit_form;
  logic [31:0] alloc_insn;
  if (STARVE) begin : g_stream
    // All groups have four rows. The dots read v20 and accumulate into v0.
    // The FMA reads v4 and v12 and accumulates into v8.
    assign alloc_form = slot == 1 ? FMA : DOT;
    assign commit_form = next_q == 1 ? FMA : DOT;
    assign alloc_insn = encode(
        alloc_form, slot == 1 ? {1'b0, 3'd3, 3'd1, 3'd2, 3'd0} : {1'b0, 3'd5, 3'd0, 3'd0, 3'd0}
    );
  end else begin : g_program
    assign alloc_form  = form(int'(slot), program_q[slot]);
    assign commit_form = form(int'(next_q), program_q[next_q]);
    assign alloc_insn  = encode(alloc_form, fields(int'(slot), program_q[slot]));
  end
  logic idle, flags;
  logic [1:0] pending;

  vec_unit #(
      .VLEN(VLEN),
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
      .i_alloc_insn(alloc_insn),
      .i_alloc_2(0),
      .i_alloc_tag_2('0),
      .i_commit_valid(commit),
      .i_commit_tag(TagW'(next_q)),
      .i_commit_exception(0),
      .i_commit_value('0),
      .i_vcfg_commit_valid(0),
      .i_vl(vl(commit_form, next_q[2:0])),
      .i_vtype(vtype(commit_form)),
      .i_vstart(0),
      .i_vxrm(0),
      .i_frm(0),
      .i_alloc_is_vfscalar(0),
      .i_fp_read_data('0),
      .i_head_tag(TagW'(head)),
      .i_rob_empty((STARVE ? head : next_q) == Commands),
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
  // The executor's inputs hold one of the three sharing forms.
  wire [31:0] fp_insn = u.u_engine.u_fp_exec.i_insn;
  wire [1:0] fp_sew = u.u_engine.u_fp_exec.i_sew;
  wire sharing_form = fp_insn[6:0] == 7'h57 && fp_insn[25] &&
      u.u_engine.u_fp_exec.i_vl == 16'(VLEN/8) && u.u_engine.u_fp_exec.i_vstart == 0 &&
      ((fp_sew == 2 && fp_insn[14:12] == 1 && fp_insn[31:26] == 6'h2c) ||
       (fp_sew == 2 && fp_insn[14:12] == 1 && fp_insn[31:26] == 6'h12 && fp_insn[19:15] == 3) ||
       (fp_sew == 1 && fp_insn[14:12] == 5 && fp_insn[31:26] == 6'h38));
  logic [1:0] peers_q;
  // Keep the original covers on a first FMA. Also exercise a
  // widening multiply stalled by a simultaneous integer write.
  localparam bit Witness = FORM == 3 && !STALLS;
  wire  first_fma = !Witness || form(1, program_q[1]) == FMA;
  logic scale_q;
  logic starved_q, joined_q, released_q;
  always_ff @(posedge i_clk) begin
    if (t != 8'hff) t <= t + 8'd1;
    if (rst) begin
      program_q <= i_program;
      next_q <= '0;
    end else if (commit) next_q <= head;
    hold_q <= !rst && u.o_commit_hold;
    if (rst || !u.pair_fp_q) scale_q <= 0;
    if (!rst && u.join_fp) scale_q <= fp_insn[31:26] == 6'h38;
    starved_q  <= !rst && u.eng_pair_starved;
    joined_q   <= !rst && (joined_q || u.join_fp);
    released_q <= !rst && (released_q || (joined_q && !u.pair_fp_q && !u.join_fp));
    if (rst || !u.pair_fp_q) peers_q <= '0;
    else if (u.pop && peers_q != 2'd3) peers_q <= peers_q + 2'd1;
    if (rst) begin
      // The widening form may overlap only the upper half of its destination.
      for (int k = 0; k < 6; k++) begin
        assume (STARVE || Bf16 || form(k, i_program[k]) != SCALE ||
                i_program[k][11:9] != i_program[k][5:3] || i_program[k][12]);
      end
    end else begin
      p_starved_stops : assert (!starved_q || !u.pair_fp_q || !u.pop);
      if (Witness)
        c_scale_deferred :
        cover (scale_q && u.pair_fp_q && u.u_engine.fp_we && !u.u_engine.fp_wr_grant);
      if (first_fma) begin
        // The standalone BF16 programs exercise their own ordering covers.
        if (!Bf16 && !STARVE) begin
          c_hold : cover (u.u_engine.u_fp_exec.pair_wait);
          c_peer_dot : cover (u.pop_int_exec && u.peer_int && !u.aux_idle);
          c_peer_group : cover (u.pop_grp && u.peer_group);
          c_two_peers : cover (peers_q == 2'd2);
        end
        c_join : cover (u.join_fp);
        c_deferred : cover (u.pair_fp_q && u.u_engine.fp_we && !u.u_engine.fp_wr_grant);
        c_released : cover (released_q && u.fp_idle);
        if (vec_pkg::FpRolling && !STARVE) begin
          c_ahead_after_join : cover (released_q && u.u_engine.u_fp_exec.roll_q);
        end
      end
    end
  end

  if (STARVE) begin : g_starve
    // Count consecutive denials independently. Until grant the next word
    // must still be offered. All four writes go to consecutive full rows.
    logic [7:0] denied_q;
    logic [2:0] writes_q;
    logic eligible_q, veto_q, served_q;
    wire waiting = u.pair_fp_q && u.u_engine.fp_we;
    wire denied = waiting && !u.u_engine.fp_wr_grant;
    wire granted = waiting && u.u_engine.fp_wr_grant;
    // Reconstruct dot permission without the starvation veto. The registered
    // verdict needs a stable, disjoint head on the preceding edge.
    wire stable_dot = u.count_q != 0 && !u.pop && u.head_pair.dot;
    wire ready_dot = eligible_q && u.pop_non_grp_base && u.e_is_extra && u.pair_fp_q &&
        u.head_pair.dot && u.group_empty && u.crypto_idle &&
        (u.aux_idle || (u.dot_owned_q && u.local_stream));
    wire veto = denied && starved_q && u.eng_pair_starved && ready_dot && !u.pop;
    always_ff @(posedge i_clk) begin
      if (rst) begin
        denied_q <= '0;
        writes_q <= '0;
        eligible_q <= 1'b0;
        veto_q <= 1'b0;
        served_q <= 1'b0;
      end else begin
        denied_q   <= denied ? denied_q + 8'd1 : '0;
        eligible_q <= stable_dot && u.pair_fp_q && u.peer_hit == '0;
        p_cutoff : assert (u.eng_pair_starved == (denied_q >= 8'd32));
        p_keep_waiting : assert (denied_q == 0 || waiting);
        if (waiting) begin
          p_next_word : assert (writes_q < 4 && u.u_engine.fp_waddr == 5'd8 + 5'(writes_q));
        end
        if (veto) veto_q <= 1'b1;
        if (granted) begin
          writes_q <= writes_q + 3'd1;
          p_write_port :
          assert (u.u_engine.rf_we[0] && u.u_engine.rf_waddr[0] == u.u_engine.fp_waddr &&
                  (&u.u_engine.rf_wbe[0]));
          if (veto_q) served_q <= 1'b1;
        end
        c_veto : cover (veto);
        c_grant : cover (veto_q && granted);
        if (t == 8'd160) begin
          p_service : assert (served_q && writes_q == 4 && next_q == Commands && idle);
        end
      end
    end
  end

  if (Bf16) begin : g_bf16
    // At LANES=2, BF16 uses dedicated bf_roll_take; at LANES=4, Bf16Rolling
    // is disabled and widening BF16 ops use ordinary roll_swap. Track BF16 and
    // non-BF16 read-ahead swaps separately so both lanes regimes prove and
    // cover all three modes.
    wire bf16_ahead = u.u_engine.u_fp_exec.bf_roll_take ||
        (u.u_engine.u_fp_exec.roll_swap && riscv_pkg::vector_bf16(
        u.u_engine.u_fp_exec.insn_q
    ));
    wire fp_ahead = u.u_engine.u_fp_exec.roll_swap && !riscv_pkg::vector_bf16(
        u.u_engine.u_fp_exec.insn_q
    );
    logic bf16_ahead_q, fp_ahead_q;
    always_ff @(posedge i_clk) begin
      bf16_ahead_q <= !rst && (bf16_ahead_q || bf16_ahead);
      fp_ahead_q   <= !rst && (fp_ahead_q || fp_ahead);
      if (!rst) begin
        // A BF16 instruction is never marked to share the ports and never does,
        // and the executor's three modes exclude each other.
        p_bf16_unmarked :
        assert (!u.head_fp_pair || u.count_q == 0 || !riscv_pkg::vector_bf16(u.e_insn));
        p_bf16_alone : assert (!u.join_fp || !riscv_pkg::vector_bf16(u.e_insn));
        p_one_mode :
        assert ($onehot0(
            {
              u.u_engine.u_fp_exec.dot_pair_q,
              u.u_engine.u_fp_exec.roll_q,
              u.u_engine.u_fp_exec.bf_roll_q
            }
        ));
        // vec_fp_modes assumes these two facts about its caller.
        p_offer_ready : assert (!u.u_engine.u_fp_exec.i_valid || u.u_engine.u_fp_exec.o_ready);
        p_share_form :
        assert (!u.u_engine.u_fp_exec.i_valid || !u.u_engine.u_fp_exec.i_pair || sharing_form);
        c_bf16_waits :
        cover (u.count_q != 0 && riscv_pkg::vector_bf16(u.e_insn) && u.dot_owned_q && !u.aux_idle);
        c_pair_bars : cover (u.count_q != 0 && riscv_pkg::vector_bf16(u.e_insn) && u.pair_fp_q);
        c_bf16_ahead : cover (bf16_ahead);
        c_fp_ahead : cover (fp_ahead);
        c_all_modes : cover (!contended && joined_q && bf16_ahead_q && fp_ahead_q);
      end
    end
  end
endmodule

// Keep the two BF16 orders. Also offer a dot and FMA followed by
// two more dots, a standalone FMA and a BF16 MAC. With four multiply lanes
// one dot can drain before the FMA writes. Its peers keep the write
// port busy, and the FMA can read ahead after the pair releases the ports.
module vec_pair_bf16_cover #(
    parameter int unsigned VLEN = 256,
    parameter int FORM = 4
) (
    input logic i_clk,
    input logic i_peers
);
  localparam logic [5:0][3:0] Program = FORM == 4 ? 24'he6459a : 24'h5e1239;
  logic [5:0][12:0] program_bits;
  always_comb begin
    for (int k = 0; k < 6; k++) program_bits[k] = i_peers ? '0 : 13'(Program[k]);
    program_bits[0][12] = i_peers;
  end
  vec_pair_walk_formal #(
      .VLEN(VLEN),
      .FORM(FORM),
      .STALLS(1'b0),
      .BF16_COVER(1'b1)
  ) walk (
      .i_clk(i_clk),
      .i_commit_ok(1'b1),
      .i_program(program_bits)
  );
endmodule
