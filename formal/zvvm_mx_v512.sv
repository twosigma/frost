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

// The 56-frame check allows either accumulator half, LMUL 1, 2, 4 or 8 and
// vl = N x LMUL for N from 0 through 16. It checks progress and, on
// completion, elapsed cycles and write totals even on immediate reissue.
// Short LMUL 8 int8 and int16 operations can finish in time. Full-width
// LMUL 8 completion and arithmetic values remain unproved.
module zvvm_mx_v512 #(
    // 0 = all four opcodes, 1 = integer opcodes only (vwmmacc/vqmmacc/v8wmmacc),
    // 2 = BF16 opcode only (vfwmmacc).
    parameter int unsigned OP_FILTER = 0
) (
    input logic         i_clk,
    input logic         i_rst,
    input logic         i_valid,
    input logic [  1:0] i_op_sel,     // 0=vwmmacc, 1=vqmmacc, 2=v8wmmacc, 3=vfwmmacc
    input logic         i_vd_hi,      // 0 -> v0..v15, 1 -> v16..v31
    input logic [  4:0] i_vs1,
    input logic [  4:0] i_vs2,
    input logic [  1:0] i_lmul_code,  // 0..3 -> LMUL 1, 2, 4, 8
    input logic [  4:0] i_n_cols,     // 0..16
    input logic [  1:0] i_altfmt,
    input logic [  2:0] i_frm,
    input logic [511:0] i_r0,
    input logic [511:0] i_r1,
    input logic [511:0] i_r2
);
  localparam int unsigned VLEN = 512;
  localparam int unsigned Bytes = VLEN / 8;
  localparam logic [Bytes-1:0] LoHalf = {{32{1'b0}}, {32{1'b1}}};
  localparam logic [Bytes-1:0] HiHalf = {{32{1'b1}}, {32{1'b0}}};
  localparam logic [Bytes-1:0] FullReg = {64{1'b1}};

  logic [31:0] insn;
  logic [ 4:0] vd;
  logic [15:0] vl;
  logic [ 2:0] lmul;

  assign vd   = i_vd_hi ? 5'd16 : 5'd0;
  assign lmul = {1'b0, i_lmul_code};
  assign vl   = 16'(i_n_cols) << i_lmul_code;

  always_comb begin
    unique case (i_op_sel)
      2'd0:    insn = {6'h39, 1'b1, i_vs2, i_vs1, 3'b000, vd, 7'h57};
      2'd1:    insn = {6'h3a, 1'b1, i_vs2, i_vs1, 3'b000, vd, 7'h57};
      2'd2:    insn = {6'h3b, 1'b1, i_vs2, i_vs1, 3'b000, vd, 7'h57};
      default: insn = {6'h15, 1'b1, i_vs2, i_vs1, 3'b001, vd, 7'h57};
    endcase
  end

  logic o_idle;
  logic o_we;
  logic o_flags_valid;
  logic [3:0][4:0] o_raddr;
  logic [4:0] o_waddr;
  logic [VLEN-1:0] o_wdata;
  logic [Bytes-1:0] o_wbe;
  logic [4:0] o_flags;

  vec_matrix_exec #(
      .VLEN   (512),
      .INT_EN (1'b1),
      .BF16_EN(1'b1)
  ) u_dut (
      .i_clk        (i_clk),
      .i_rst        (i_rst),
      .i_valid      (i_valid),
      .i_insn       (insn),
      .i_lmul       (lmul),
      .i_vl         (vl),
      .i_altfmt     (i_altfmt),
      .i_frm        (i_frm),
      .o_idle       (o_idle),
      .o_raddr      (o_raddr),
      .i_rdata      ({512'd0, i_r2, i_r1, i_r0}),
      .o_we         (o_we),
      .o_waddr      (o_waddr),
      .o_wdata      (o_wdata),
      .o_wbe        (o_wbe),
      .o_flags_valid(o_flags_valid),
      .o_flags      (o_flags)
  );

  logic started_q = 1'b0;
  logic active_q = 1'b0;
  logic op_bf16_q = 1'b0;
  logic op_i4_q = 1'b0;
  logic [4:0] op_vd_q = 5'd0;
  logic [4:0] op_n_q = 5'd0;
  logic [2:0] op_lmul_q = 3'd0;
  logic [8:0] op_exp_cyc_q = 9'd0;
  logic [8:0] busy_cyc_q = 9'd0;
  logic flags_pulsed_q = 1'b0;
  logic [9:0] writes_seen_q = 10'd0;
  logic rst_d1_q = 1'b0;
  logic rst_from_work_q = 1'b0;
  logic [1:0] nonempty_done_q = 2'd0;

  // Per-(col, half) C-read history inferred from internal pipeline tags to check
  // write-to-read hazard spacing: INT reads C at t4 and writes at t7 (distance 3);
  // BF16 reads C at v_q[6] and writes at v_q[12] (distance 6).
  logic [15:0][6:0] int_crd_hist_q;
  logic [31:0][6:0] bf_crd_hist_q;
  logic [15:0] int_c_rd_now;
  logic [31:0] bf_c_rd_now;
  logic int_raw_ok;
  logic bf16_raw_ok;

  always_comb begin
    int_raw_ok  = 1'b1;
    bf16_raw_ok = 1'b1;
    for (int c = 0; c < 16; c++) begin
      int_c_rd_now[c] = active_q && !op_bf16_q && u_dut.gen_int_exec.t4_valid_q &&
          (u_dut.gen_int_exec.t4_vd_q == (op_vd_q + 5'(c)));
      if (active_q && !op_bf16_q && o_we && (o_waddr == (op_vd_q + 5'(c)))) begin
        if (int_c_rd_now[c] || int_crd_hist_q[c][0] || int_crd_hist_q[c][1]) int_raw_ok = 1'b0;
      end
    end
    for (int ch = 0; ch < 32; ch++) begin
      bf_c_rd_now[ch] = active_q && op_bf16_q && u_dut.gen_bf16_exec.v_q[6] &&
          ({u_dut.gen_bf16_exec.vd_pipe_q[6][3:0], u_dut.gen_bf16_exec.half_q[6]} == 5'(ch));
      if (active_q && op_bf16_q && o_we && ({o_waddr[3:0], (o_wbe == HiHalf)} == 5'(ch))) begin
        if (bf_c_rd_now[ch] || (bf_crd_hist_q[ch][4:0] != 5'd0)) bf16_raw_ok = 1'b0;
      end
    end
  end

  logic [8:0] next_exp_cyc;
  always_comb begin
    logic [3:0] lmul_val;
    logic [4:0] passes;
    logic [5:0] two_n, bf_pass_len;
    logic [4:0] int_pass_len;
    lmul_val = 4'd1 << i_lmul_code;
    if (i_n_cols == 5'd0) begin
      next_exp_cyc = 9'd1;
    end else if (i_op_sel == 2'd3) begin
      two_n        = {i_n_cols, 1'b0};
      bf_pass_len  = (two_n < 6'd7) ? 6'd7 : two_n;
      next_exp_cyc = 9'd15 + 9'(lmul_val - 4'd1) * 9'(bf_pass_len) + 9'(two_n);
    end else begin
      passes       = (i_op_sel == 2'd2) ? {lmul_val, 1'b0} : {1'b0, lmul_val};
      int_pass_len = (i_n_cols < 5'd4) ? 5'd4 : i_n_cols;
      next_exp_cyc = 9'd9 + 9'(passes - 5'd1) * 9'(int_pass_len) + 9'(i_n_cols);
    end
  end

  logic accept;
  logic [4:0] lmul_mask;
  logic op_allowed;
  logic legal_op;
  assign accept = !i_rst && o_idle && i_valid;
  assign lmul_mask = (5'd1 << i_lmul_code) - 5'd1;
  assign op_allowed = (OP_FILTER == 0) ? 1'b1 :
                      (OP_FILTER == 1) ? (i_op_sel != 2'd3) : (i_op_sel == 2'd3);
  assign legal_op = op_allowed && (i_n_cols <= 5'd16) && ((i_vs1 & lmul_mask) == 5'd0) &&
                    ((i_vs2 & lmul_mask) == 5'd0) && (i_vs1[4] != i_vd_hi) &&
                    (i_vs2[4] != i_vd_hi) &&
                    ((i_op_sel != 2'd3) || ((i_frm <= 3'd4) && (i_altfmt == 2'b11)));

  always_ff @(posedge i_clk) begin
    if (!started_q) begin
      assume (i_rst);
      started_q <= 1'b1;
    end else begin
      if (i_valid) begin
        assume (o_idle);
        assume (legal_op);
      end
    end

    rst_d1_q <= i_rst;

    if (i_rst) begin
      active_q        <= 1'b0;
      flags_pulsed_q  <= 1'b0;
      writes_seen_q   <= 10'd0;
      busy_cyc_q      <= 9'd0;
      op_exp_cyc_q    <= 9'd0;
      nonempty_done_q <= 2'd0;
      rst_from_work_q <= active_q && !o_idle && (op_n_q != 5'd0);
      int_crd_hist_q  <= '0;
      bf_crd_hist_q   <= '0;
    end else begin
      rst_from_work_q <= 1'b0;
      if (rst_d1_q) begin
        p_post_reset_clean : assert (o_idle && !o_we && !o_flags_valid);
      end

      // Check completion independently of whether a new operation is accepted
      // on the same cycle (zero-bubble immediate reissue).
      if (active_q && o_idle) begin
        p_complete_quiet : assert (!o_we && !o_flags_valid);
        p_exact_latency : assert (busy_cyc_q == op_exp_cyc_q);
        if (op_n_q == 5'd0) begin
          p_empty_zero_writes : assert (writes_seen_q == 10'd0);
        end else if (op_bf16_q || op_i4_q) begin
          p_bf16_i4_exact_writes :
          assert (writes_seen_q == (10'(op_n_q) * (10'(op_lmul_q) + 10'd1) * 10'd2));
        end else begin
          p_int_exact_writes : assert (writes_seen_q == (10'(op_n_q) * (10'(op_lmul_q) + 10'd1)));
        end
        if ((op_n_q != 5'd0) && (nonempty_done_q != 2'd3)) begin
          nonempty_done_q <= nonempty_done_q + 2'd1;
        end
        if (!accept) active_q <= 1'b0;
      end

      if (active_q && !o_idle) begin
        p_progress_bound : assert (busy_cyc_q < op_exp_cyc_q);
        busy_cyc_q <= busy_cyc_q + 9'd1;
        if (o_we) begin
          writes_seen_q <= writes_seen_q + 10'd1;
          p_we_nonzero_n : assert (op_n_q != 5'd0);
          p_waddr_bounds :
          assert (({1'b0, o_waddr} >= {1'b0, op_vd_q}) &&
                  ({1'b0, o_waddr} < ({1'b0, op_vd_q} + {1'b0, op_n_q})));
          if (op_bf16_q) begin
            p_bf16_wbe_half : assert ((o_wbe == LoHalf) || (o_wbe == HiHalf));
          end else begin
            p_int_wbe_full : assert (o_wbe == FullReg);
          end
        end

        if (o_flags_valid) begin
          flags_pulsed_q <= 1'b1;
          p_flags_only_bf16 : assert (op_bf16_q);
          p_flags_nonzero_n : assert (op_n_q != 5'd0);
          p_flags_nonzero : assert (|o_flags);
          p_flags_once : assert (!flags_pulsed_q);
        end
      end else if (!active_q) begin
        p_idle_quiet : assert (!o_we && !o_flags_valid);
      end

      if (accept) begin
        active_q       <= 1'b1;
        op_bf16_q      <= (i_op_sel == 2'd3);
        op_i4_q        <= (i_op_sel == 2'd2);
        op_vd_q        <= vd;
        op_n_q         <= i_n_cols;
        op_lmul_q      <= (3'd1 << i_lmul_code) - 3'd1;
        op_exp_cyc_q   <= next_exp_cyc;
        busy_cyc_q     <= 9'd0;
        flags_pulsed_q <= 1'b0;
        writes_seen_q  <= 10'd0;
      end

      for (int c = 0; c < 16; c++) begin
        int_crd_hist_q[c] <= {int_crd_hist_q[c][5:0], int_c_rd_now[c]};
      end
      for (int ch = 0; ch < 32; ch++) begin
        bf_crd_hist_q[ch] <= {bf_crd_hist_q[ch][5:0], bf_c_rd_now[ch]};
      end
      p_int_raw_safe : assert (int_raw_ok);
      p_bf16_raw_safe : assert (bf16_raw_ok);

      if (OP_FILTER == 0) begin
        c_v512_int_n16 : cover (active_q && !op_bf16_q && (op_n_q == 5'd16) && o_idle);
        c_v512_bf16_n16_lmul1 :
        cover (active_q && op_bf16_q && (op_lmul_q == 3'd0) && (op_n_q == 5'd16) && o_idle);
        c_v512_bf16_n1_lmul2 :
        cover (active_q && op_bf16_q && (op_lmul_q == 3'd1) && (op_n_q == 5'd1) && o_idle);
        c_v512_bf16_flags : cover (active_q && op_bf16_q && o_flags_valid);
        c_v512_vl0 : cover (active_q && (op_n_q == 5'd0) && o_idle);
        c_v512_imm_nonempty_reissue :
        cover (active_q && o_idle && (op_n_q != 5'd0) && accept && (i_n_cols != 5'd0));
        c_v512_two_nonempty_done : cover (nonempty_done_q == 2'd2);
        c_v512_reset_during_work : cover (rst_from_work_q && o_idle && !o_we && !o_flags_valid);
      end
    end
  end
endmodule
