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

// Compare the launch-gated reference and production fp_shim with identical
// inputs and separate fp_engine instances. The multiplier reduction stages use
// the RTL. Equal input pairs share arbitrary combinational tile products.
//
// The b_*/c_* probe wires are left undriven here and connected after flatten
// by `connect -set` in fp_launch_squash.sby to the engine/shim registers.
// `check -assert` there fails the run if any probe stays undriven.
//
// Defines:
//   FP_LS_ON        enables LAUNCH_SQUASH and assumes no issue in the cycle
//                   after a flushed issue.
//   FP_LS_NO_CONTRACT  with FP_LS_ON, drop that assumption (expected FAIL).
module fp_launch_squash_miter (
    input logic                                                        i_clk,
    input logic                                                        i_rst_n,
    input riscv_pkg::rs_issue_t                                        i_rs_issue,
    input logic                                                        i_flush,
    input logic                                                        i_flush_en,
    input logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic                 [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag
);
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam logic [5:0] StIdle = 6'd0;  // fp_engine state_e encoding
  localparam logic [5:0] StDec1 = 6'd1;
  localparam logic [5:0] StDec2 = 6'd2;
  localparam logic [5:0] StLoadB = 6'd3;
  localparam logic [5:0] StMul = 6'd5;
  localparam logic [5:0] StDone = 6'd33;
  localparam logic [5:0] StI2fNorm = 6'd34;
  localparam logic [5:0] StI2fRound = 6'd35;
  localparam logic [5:0] StBf16 = 6'd37;

`ifdef FP_LS_ON
  localparam bit LaunchSquash = 1'b1;
`else
  localparam bit LaunchSquash = 1'b0;
`endif

  riscv_pkg::fu_complete_t b_out, c_out;
  logic b_busy, c_busy;

  fp_launch_squash_reference u_base (
      .i_clk         (i_clk),
      .i_rst_n       (i_rst_n),
      .i_rs_issue    (i_rs_issue),
      .o_fu_complete (b_out),
      .o_fu_busy     (b_busy),
      .i_flush       (i_flush),
      .i_flush_en    (i_flush_en),
      .i_flush_tag   (i_flush_tag),
      .i_rob_head_tag(i_rob_head_tag)
  );

  fp_shim #(
      .LAUNCH_SQUASH(LaunchSquash)
  ) u_cand (
      .i_clk         (i_clk),
      .i_rst_n       (i_rst_n),
      .i_rs_issue    (i_rs_issue),
      .o_fu_complete (c_out),
      .o_fu_busy     (c_busy),
      .i_flush       (i_flush),
      .i_flush_en    (i_flush_en),
      .i_flush_tag   (i_flush_tag),
      .i_rob_head_tag(i_rob_head_tag)
  );

  // Probes (connected after flatten).
  logic [105:0] b_tile_operands, c_tile_operands;
  logic [247:0] b_tile_products, c_tile_products;
  fp_launch_squash_mul_stub u_tile_products (
      .i_base_operands(b_tile_operands),
      .i_cand_operands(c_tile_operands),
      .o_base_terms(b_tile_products),
      .o_cand_terms(c_tile_products)
  );
  logic [511:0] b_terms, c_terms;
  logic [255:0] b_sums, c_sums;
  logic [105:0] b_product, c_product;
  logic [2:0] b_valid_pipe, c_valid_pipe;
  logic f_reset_seen = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) f_reset_seen <= 1'b1;

  logic [5:0] b_state, c_state;  // u_*.u_engine.state_q
  logic c_squash;  // u_cand.squash_q
  logic [TagW-1:0] b_tag, c_tag;  // u_*.tag_q
  logic [274:0] b_payload, c_payload;  // fli_q dec_q rm_q opa_q opb_q opc_q
  logic [65:0] b_dec1, c_dec1;  // ca/cb/cc ea/eb/ec f2i_over f2i_edge int_zero
  logic [410:0] b_dp, c_dp;  // shared arithmetic and result registers
  logic [133:0] b_i2f, c_i2f;  // integer magnitude, leading zeros, normalized bits
  logic [105:0] b_mul, c_mul;  // multiplier operands mul_a_q mul_b_q
  logic [163:0] b_div, c_div;  // divide remainder, D and 3D
  logic b_bf_narrow, c_bf_narrow;  // u_*.u_engine.g_bf16.narrow_q
  logic [2:0] b_bf_valid, c_bf_valid;  // u_*.u_engine.g_bf16.u_convert.valid_q
  logic [100:0] b_bf_pipe, c_bf_pipe;  // u_*.u_engine.g_bf16.u_convert pipeline registers

  // The age compare both shims use, from the inputs.
  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    logic [TagW:0] entry_age, flush_age;
    begin
      entry_age  = {1'b0, entry_tag} - {1'b0, head};
      flush_age  = {1'b0, flush_tag} - {1'b0, head};
      is_younger = entry_age > flush_age;
    end
  endfunction

  logic f_launch_flushed;
  assign f_launch_flushed = i_flush || (i_flush_en && is_younger(
      i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
  ));

  logic f_init = 1'b1;
  logic f_prev_flushed_issue = 1'b0;
  always_ff @(posedge i_clk) begin
    f_init <= 1'b0;
    f_prev_flushed_issue <= i_rst_n && i_rs_issue.valid && f_launch_flushed;
  end

  // ---------------------------------------------------------------------------
  // Assumptions
  // ---------------------------------------------------------------------------
  // A1: both designs power up with identical register contents and no
  // pending squash. i_rst_n is otherwise unconstrained (any reset pattern).
  always_comb begin
    if (f_init) begin
      a_equal_init :
      assume (b_state == c_state && !c_squash && b_tag == c_tag &&
              b_payload == c_payload && b_dec1 == c_dec1 && b_dp == c_dp && b_i2f == c_i2f &&
              b_mul == c_mul && b_div == c_div && b_terms == c_terms &&
              b_sums == c_sums && b_product == c_product &&
              b_bf_narrow == c_bf_narrow && b_bf_valid == c_bf_valid &&
              b_bf_pipe == c_bf_pipe);
    end
  end

  // A2: issue only when the reference shim is idle.
  always_comb begin
    if (i_rst_n) a_issue_not_busy : assume (!i_rs_issue.valid || !b_busy);
  end

`ifdef FP_LS_ON
`ifndef FP_LS_NO_CONTRACT
  // A3: LAUNCH_SQUASH requires no issue in the cycle after a flushed issue.
  always_comb begin
    if (i_rst_n && f_prev_flushed_issue)
      a_no_issue_after_flushed_issue : assume (!i_rs_issue.valid);
  end
`endif
`endif

  // ---------------------------------------------------------------------------
  // Equivalence: busy and valid every cycle, the full completion when valid.
  // ---------------------------------------------------------------------------
  always_comb begin
    p_busy_equal : assert (b_busy == c_busy);
    p_valid_equal : assert (b_out.valid == c_out.valid);
    if (b_out.valid) p_complete_equal : assert (b_out == c_out);
  end

  // ---------------------------------------------------------------------------
  // Inductive relation between the two register sets.
  // ---------------------------------------------------------------------------
  always_comb begin
    if (c_squash) begin
      p_squash_state : assert ((c_state == StDec1 || c_state == StBf16) && b_state == StIdle);
    end else begin
      p_state_equal : assert (c_state == b_state);
    end
    // A squashed fast operation may write result and flags while the reference
    // stays idle. Each result is checked on completion. Decode initializes
    // flags before arithmetic uses them, and ST_BF16 writes flags on bf_done.
    p_datapath_equal :
    assert (b_dp[410:69] == c_dp[410:69] && b_div == c_div &&
            ((b_state == StIdle || b_state == StDec1 || b_state == StDec2 ||
              b_state == StBf16) || b_dp[4:0] == c_dp[4:0]));
    // BF16 converter stages clock unconditionally from identical engine inputs.
    // A squashed BF16 launch resets u_cand's converter valid_q on the next
    // cycle while u_base receives no new valid under A3.
    p_bf16_pipe_equal : assert (b_bf_pipe == c_bf_pipe);
    if (c_squash) begin
      p_bf16_squash_valid : assert (!b_bf_valid[0]);
    end else if (b_state == StBf16) begin
      p_bf16_active_equal : assert (b_bf_valid == c_bf_valid && b_bf_narrow == c_bf_narrow);
    end else begin
      p_bf16_idle_valid : assert (b_bf_valid[1:0] == c_bf_valid[1:0]);
    end
    // Four tile products feed two sums and the final product on successive edges.
    if (b_state == StLoadB || b_state == StMul) p_mul_terms : assert (b_terms == c_terms);
    if (f_reset_seen && b_state == StLoadB)
      p_mul_launch : assert (b_valid_pipe[0] && c_valid_pipe[0]);
    if (f_reset_seen && b_state == StMul && b_dp[100:95] != 0)
      p_mul_wait : assert (b_dp[100:95] == 1 && b_valid_pipe[1] && c_valid_pipe[1]);
    if (b_state == StMul) p_mul_sums : assert (b_sums == c_sums);
    if (b_state == StMul && b_dp[100:95] == 0) begin
      p_mul_product : assert (b_product == c_product);
      if (f_reset_seen) p_mul_valid : assert (b_valid_pipe[2] && c_valid_pipe[2]);
    end
    if (b_state == StI2fNorm || b_state == StI2fRound) begin
      p_i2f_input_equal : assert (b_i2f[133:70] == c_i2f[133:70]);
    end
    if (b_state == StI2fRound) begin
      p_i2f_normalized_equal : assert (b_i2f[69:0] == c_i2f[69:0]);
    end
    if (b_state != StIdle) begin
      p_payload_equal : assert (b_payload == c_payload && b_tag == c_tag);
    end
    if (b_state != StIdle && b_state != StDec1 && b_state != StBf16 && b_state != StDone) begin
      p_dec1_equal : assert (b_dec1 == c_dec1);
      // The multiplier operands register in ST_DEC1 (a squashed candidate
      // captures them there too, and ST_BF16 bypasses ST_DEC1 straight to
      // ST_DONE without reading dec1 or multiplier operands).
      p_mul_operands_equal : assert (b_mul == c_mul);
    end
`ifdef FP_LS_ON
    if (c_squash) p_squash_follows_flushed_issue : assert (f_prev_flushed_issue);
`else
    p_no_squash_when_off : assert (!c_squash);
`endif
  end

  // ---------------------------------------------------------------------------
  // Reachability covers.
  // ---------------------------------------------------------------------------
  logic [TagW-1:0] f_phantom_tag;
  logic f_seen_phantom, f_restart_after_phantom, f_same_tag_restart;
  initial f_seen_phantom = 1'b0;
  initial f_restart_after_phantom = 1'b0;
  initial f_same_tag_restart = 1'b0;
  always_ff @(posedge i_clk) begin
    if (c_squash) begin
      f_seen_phantom <= 1'b1;
      f_phantom_tag  <= c_tag;
    end
    // A real start in the cycle right after the squash cycle.
    if (f_seen_phantom && !c_squash && $past(
            c_squash
        ) && i_rs_issue.valid && !f_launch_flushed && i_rst_n) begin
      f_restart_after_phantom <= 1'b1;
      if (i_rs_issue.rob_tag == f_phantom_tag) f_same_tag_restart <= 1'b1;
    end
  end

  always_ff @(posedge i_clk) begin
    if (!f_init) begin
      c_mul_capture :
      cover (f_reset_seen && i_rst_n && b_state == StMul && b_dp[100:95] == 0 && b_valid_pipe[2]);
      c_mul_age_kill :
      cover (f_reset_seen && i_rst_n && b_state == StMul && !i_flush && i_flush_en && is_younger(
          b_tag, i_flush_tag, i_rob_head_tag
      ));
      c_phantom : cover (c_squash);
      c_phantom_then_issue_blocked_window : cover (c_squash && i_rst_n);
      c_back_to_back_complete : cover (f_restart_after_phantom && b_out.valid);
      c_duplicate_tag_complete :
      cover (f_same_tag_restart && b_out.valid && b_out.tag == f_phantom_tag);
      c_phantom_during_reset : cover (c_squash && !i_rst_n);
      c_kill_real_op : cover (b_state != StIdle && b_state != StDec1 && i_flush_en && !i_flush);
      c_bf16_complete : cover (f_reset_seen && i_rst_n && b_state == StBf16 && b_bf_valid[2]);
      c_bf16_squash : cover (c_squash && c_state == StBf16);
    end
  end

endmodule
