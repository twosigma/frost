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

// Four-cycle misc-lane model for streamed two-lane FP compares.
// Models quiet vs signaling NaN semantics, swap_ab ordering, and 4-cycle fixed
// latency using a compact 4-bit element payload:
// bit[3]=is_nan, bit[2]=is_snan, bits[1:0]=ordered magnitude.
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
  logic [3:0] v_q;
  logic [3:0] r_q;
  logic [3:0] nv_q;
  logic a_nan, b_nan, a_snan, b_snan, unordered, eq, lt, res_bit, nv;
  always_comb begin
    a_nan = i_a[3];
    b_nan = i_b[3];
    a_snan = i_a[3] && i_a[2];
    b_snan = i_b[3] && i_b[2];
    unordered = a_nan || b_nan;
    eq = !unordered && (i_a[1:0] == i_b[1:0]);
    lt = !unordered && (i_a[1:0] < i_b[1:0]);
    case (i_op)
      4'd0: begin
        res_bit = eq;
        nv = a_snan || b_snan;
      end
      4'd1: begin
        res_bit = lt;
        nv = unordered;
      end
      default: begin
        res_bit = lt || eq;
        nv = unordered;
      end
    endcase
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) v_q <= '0;
    else v_q <= {v_q[2:0], i_valid};
    r_q  <= {r_q[2:0], res_bit};
    nv_q <= {nv_q[2:0], nv};
  end
  assign o_pmu_normalize = 1'b0;
  assign o_ready = 1'b1;
  assign o_ready_next = 1'b1;
  assign o_latency = 5'd4;
  assign o_valid = v_q[3];
  assign o_result = {63'd0, r_q[3]};
  assign o_flags = {nv_q[3], 4'b0};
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
  assign o_result = 64'd0;
  assign o_flags  = 5'd0;
endmodule

// At VLEN 128 check mask bits, operand swap, flags and completion for
// one compare using the four-bit model above. BMC covers 26 frames.
// The 28-frame witnesses use the same bounds on vl and vstart.
// verilog_lint: waive module-filename
module vec_fp_cmp_stream_formal (
    input logic clk,
    input logic [2:0] op_sel_in,
    input logic scalar_form_in,
    input logic masked_in,
    input logic [1:0] sew_in,
    input logic [2:0] vl_in,
    input logic [2:0] vstart_in,
    input logic [5:0][3:0] vs2_elems_in,
    input logic [5:0][3:0] vs1_elems_in,
    input logic [15:0] old_vd_lo_in,
    input logic [7:0] v0_lo_in,
    input logic [3:0] scalar_elem_in
);
  logic [4:0] cycle = 5'd0;
  wire rst = cycle == 5'd0;
  wire issue = cycle == 5'd1;

  // Latch all symbolic transaction parameters once during reset (zero per-step
  // $stable assumptions).
  logic [2:0] op_sel_q;
  logic scalar_form_q, masked_q;
  logic [1:0] sew_q;
  logic [2:0] vl_q, vstart_q;
  logic [5:0][3:0] vs2_elems_q, vs1_elems_q;
  logic [15:0] old_vd_lo_q;
  logic [ 7:0] v0_lo_q;
  logic [ 3:0] scalar_elem_q;

  always_comb begin
    if (rst) begin
      assume (op_sel_in <= 3'd5);
      assume (sew_in >= 2'd1 && sew_in <= 2'd3);
      // Up to 2 full registers at SEW=64 (vl<=4) and cross-group SEW=32 (vl<=6),
      // plus multi-beat SEW=16 (vl<=6).
      assume (vl_in <= (sew_in == 2'd3 ? 3'd4 : 3'd6));
      assume (vstart_in <= 3'd6);
      if (op_sel_in == 3'd4 || op_sel_in == 3'd5) assume (scalar_form_in);
    end
  end

  always_ff @(posedge clk) begin
    if (cycle != 5'd31) cycle <= cycle + 5'd1;
    if (rst) begin
      op_sel_q <= op_sel_in;
      scalar_form_q <= scalar_form_in;
      masked_q <= masked_in;
      sew_q <= sew_in;
      vl_q <= vl_in;
      vstart_q <= vstart_in;
      vs2_elems_q <= vs2_elems_in;
      vs1_elems_q <= vs1_elems_in;
      old_vd_lo_q <= old_vd_lo_in;
      v0_lo_q <= v0_lo_in;
      scalar_elem_q <= scalar_elem_in;
    end
  end

  logic [5:0] f6;
  logic [2:0] f3;
  logic [1:0][127:0] vs2_mem, vs1_mem;
  wire vm = !masked_q;
  wire [127:0] old_vd = {112'hA5A5_5A5A_1234_5678_9ABC_DEF0_33CC, old_vd_lo_q};
  wire [127:0] v0_mask = {120'd0, v0_lo_q};
  wire [63:0] scalar_val = {60'hffff_ffff_ffff_fff, scalar_elem_q};

  always_comb begin
    case (op_sel_q)
      3'd0: f6 = 6'h18;  // vmfeq
      3'd1: f6 = 6'h19;  // vmfle
      3'd2: f6 = 6'h1b;  // vmflt
      3'd3: f6 = 6'h1c;  // vmfne
      3'd4: f6 = 6'h1d;  // vmfgt.vf
      default: f6 = 6'h1f;  // vmfge.vf
    endcase
    f3 = scalar_form_q ? 3'd5 : 3'd1;
    vs2_mem = '0;
    vs1_mem = '0;
    for (int i = 0; i < 6; i++) begin
      logic [15:0] byte_off;
      byte_off = 16'(i) << sew_q;
      if (byte_off < 16'd16) begin
        vs2_mem[0][8*int'(byte_off[3:0])+:4] = vs2_elems_q[i];
        vs1_mem[0][8*int'(byte_off[3:0])+:4] = vs1_elems_q[i];
      end else if (byte_off < 16'd32) begin
        vs2_mem[1][8*int'(byte_off[3:0])+:4] = vs2_elems_q[i];
        vs1_mem[1][8*int'(byte_off[3:0])+:4] = vs1_elems_q[i];
      end
    end
  end

  // Architectural single-element reference model.
  logic [127:0] ref_vd;
  logic [4:0] ref_flags;
  logic ref_any_active;
  logic [15:0] ref_wbe;
  always_comb begin
    logic [3:0] ea, eb, op_a, op_b;
    logic a_nan, b_nan, a_snan, b_snan, unord, eq, lt, bit_out, nv_out;
    ref_vd = old_vd;
    ref_flags = 5'd0;
    ref_any_active = 1'b0;
    ref_wbe = 16'd0;
    for (int i = 0; i < 6; i++) begin
      ea = vs2_elems_q[i];
      eb = scalar_form_q ? scalar_elem_q : vs1_elems_q[i];
      if (f6 == 6'h1d || f6 == 6'h1f) begin
        op_a = eb;
        op_b = ea;
      end else begin
        op_a = ea;
        op_b = eb;
      end
      a_nan = op_a[3];
      b_nan = op_b[3];
      a_snan = op_a[3] && op_a[2];
      b_snan = op_b[3] && op_b[2];
      unord = a_nan || b_nan;
      eq = !unord && (op_a[1:0] == op_b[1:0]);
      lt = !unord && (op_a[1:0] < op_b[1:0]);
      case (f6)
        6'h18: begin
          bit_out = eq;
          nv_out  = a_snan || b_snan;
        end
        6'h1c: begin
          bit_out = !eq;
          nv_out  = a_snan || b_snan;
        end
        6'h1b, 6'h1d: begin
          bit_out = lt;
          nv_out  = unord;
        end
        default: begin
          bit_out = lt || eq;
          nv_out  = unord;
        end
      endcase
      if (i >= int'(vstart_q) && i < int'(vl_q) && (vm || v0_lo_q[i])) begin
        ref_vd[i] = bit_out;
        ref_flags |= {nv_out, 4'b0};
        ref_any_active = 1'b1;
        ref_wbe[i>>3]  = 1'b1;
      end
    end
  end

  // VRF model (VRF_REG_DATA=0): vd=v4, vs2=v8..v9, vs1=v16..v17, v0=v0.
  logic [3:0][  4:0] raddr;
  logic [3:0][127:0] rf_stage_q;
  logic ready, idle, flags_valid, we;
  logic [4:0] flags, waddr;
  logic [127:0] wdata, vd_mem_q;
  logic [15:0] wbe;

  function automatic logic [127:0] read_reg(input logic [4:0] a);
    if (a == 5'd0) read_reg = v0_mask;
    else if (a == 5'd4) read_reg = vd_mem_q;
    else if (a == 5'd8) read_reg = vs2_mem[0];
    else if (a == 5'd9) read_reg = vs2_mem[1];
    else if (a == 5'd16) read_reg = vs1_mem[0];
    else if (a == 5'd17) read_reg = vs1_mem[1];
    else read_reg = 128'd0;
  endfunction

  always_ff @(posedge clk) begin
    if (rst) begin
      vd_mem_q   <= {112'hA5A5_5A5A_1234_5678_9ABC_DEF0_33CC, old_vd_lo_in};
      rf_stage_q <= '0;
    end else begin
      for (int p = 0; p < 4; p++) rf_stage_q[p] <= read_reg(raddr[p]);
      if (we && waddr == 5'd4) begin
        for (int b = 0; b < 16; b++) begin
          if (wbe[b]) vd_mem_q[8*b+:8] <= wdata[8*b+:8];
        end
      end
    end
  end

  wire [31:0] insn = {f6, vm, 5'd8, 5'd16, f3, 5'd4, 7'h57};
  vec_fp_exec #(
      .VLEN(128),
      .VRF_REG_DATA(1'b0),
      .LANES(2)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(issue),
      .i_insn(insn),
      .i_sew(sew_q),
      .i_vl(16'(vl_q)),
      .i_vstart(16'(vstart_q)),
      .i_scalar(scalar_val),
      .i_frm(3'd0),
      .i_rw_mask(32'h0003_0311),
      .i_wr_mask(32'h0000_0010),
      .o_ready(ready),
      .o_wr_mask(),
      .o_rw_mask(),
      .o_idle(idle),
      .o_flags_valid(flags_valid),
      .o_flags(flags),
      .o_raddr(raddr),
      .i_rdata(rf_stage_q),
      .o_we(we),
      .o_waddr(waddr),
      .o_wdata(wdata),
      .o_wbe(wbe)
  );

  logic [3:0] writes_q;
  logic [1:0] flag_pulses_q;
  logic [4:0] got_flags_q;
  logic done_q, saw_dual_launch_q;
  always_ff @(posedge clk) begin
    if (rst) begin
      writes_q <= 4'd0;
      flag_pulses_q <= 2'd0;
      got_flags_q <= 5'd0;
      done_q <= 1'b0;
      saw_dual_launch_q <= 1'b0;
    end else begin
      if (issue) p_ready : assert (ready);
      if (we) begin
        p_waddr : assert (waddr == 5'd4);
        p_wbe : assert (wbe == ref_wbe);
        p_single_write : assert (writes_q == 4'd0);
        writes_q <= writes_q + 4'd1;
      end
      if (flags_valid) begin
        p_single_flags : assert (flag_pulses_q == 2'd0);
        p_flags_nonzero : assert (flags != 5'd0);
        flag_pulses_q <= flag_pulses_q + 2'd1;
        got_flags_q   <= got_flags_q | flags;
      end
      if (cycle > 5'd1 && idle) done_q <= 1'b1;
      if (done_q) begin
        p_stay_idle : assert (idle && !we && !flags_valid);
        p_vd_exact : assert (vd_mem_q == ref_vd);
        p_flags_exact : assert (got_flags_q == ref_flags);
        p_write_count : assert (writes_q == (ref_any_active ? 4'd1 : 4'd0));
        p_flag_count : assert (flag_pulses_q == ((ref_flags != 5'd0) ? 2'd1 : 2'd0));
      end
      if (|dut.lane_launch) begin
        p_misc_kind : assert (dut.lane_kind_q == 3'd1);
        p_no_roll : assert (!dut.roll_q && !dut.bf_roll_q && !dut.dot_pair_q);
      end
      if (dut.lane_launch == 2'b11) saw_dual_launch_q <= 1'b1;
      if (cycle == 5'd24) p_bounded_done : assert (done_q);

      c_vmfeq_2lane :
      cover (done_q && saw_dual_launch_q && f6 == 6'h18 && vl_q == 3'd6 &&
             vstart_q == 3'd0 && vm && writes_q == 4'd1);
      c_vmfne_nan : cover (done_q && f6 == 6'h1c && vl_q >= 3'd2 && ref_flags != 5'd0);
      c_vmfgt_vf :
      cover (done_q && f6 == 6'h1d && scalar_form_q && vl_q >= 3'd4 && writes_q == 4'd1);
      c_all_masked :
      cover (done_q && vstart_q < vl_q && !vm && !ref_any_active && writes_q == 4'd0);
      c_odd_vstart : cover (done_q && vstart_q == 3'd3 && vl_q == 3'd6 && writes_q == 4'd1);
      c_vl_zero : cover (done_q && vl_q == 3'd0 && writes_q == 4'd0);
      c_cross_group :
      cover (done_q && sew_q == 2'd3 && vl_q == 3'd4 && vstart_q == 3'd0 &&
             (vm || ((|v0_lo_q[1:0]) && (|v0_lo_q[3:2]))) && writes_q == 4'd1);
    end
  end
endmodule
