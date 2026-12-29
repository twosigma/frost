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

// The ordered sum against the earlier one, whose widening requests need their
// operands for one cycle only.
//
// Every register starts in an arbitrary state. The run follows the request of
// its first cycle to its result. As the executor does, it holds the widths from
// the cycle before a request through its result. It starts a request only when
// no other is in flight, except that a same-width result may start the next one,
// and holds a widening request's operands and rounding mode through the cycle
// that returns its result. vec_fp_lane_dead_ff_equiv checks the start and hold
// rules of the executor, whose widths change only between instructions. The
// operands around a same-width request stay free.
//
// Compare adder launches and replace both results with the same arbitrary
// value. The FP64 reference still uses five registers. vec_ordered_add
// checks the new four-register adder against the reference FMA. The adder
// runs below check independence from everything after the launch.
module vec_ordered_sum_equiv_formal #(
    // 0 follows a request, 1 checks the FP32 adder, 2 the FP64 adder,
    // 3 the FP16 adder, 4 checks FP16 and pipelined same-width sum routing.
    parameter int KIND = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_other_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    i_other_rm,
    input logic [63:0] i_a,
    i_acc,
    i_other_a,
    i_other_acc,
    input logic [68:0] add32_value,
    add64_value
);
  // Cycles since the followed request entered both units.
  logic [4:0] age = 0;
  always @(posedge i_clk) if (age != '1) age <= age + 1'b1;

  if (KIND == 0) begin : g_request
    localparam int GoldWiden = 9;
    localparam int DutWiden  = 2;
    logic live, gold_valid, dut_valid;
    logic [1:0] aw, dw;
    logic [2:0] rm;
    logic [63:0] a, acc, gold_result, dut_result;
    logic [4:0] gold_flags, dut_flags;
    logic [63:0] dut_add_a_q, dut_result_q;
    logic [4:0] dut_flags_q;
    wire wide = aw != dw;
    // The cycles in which each adder takes the operands and returns the result.
    // The current widener starts u_add seven cycles earlier. In FP64 the
    // reference also delays the addition by one clock, even for a native sum.
    wire [4:0] gold_launch = wide ? 5'(GoldWiden) : 5'd0;
    wire [4:0] dut_launch = wide ? 5'(DutWiden) : 5'd0;
    wire [4:0] gold_due = gold_launch + (dw == 3 ? 5'd5 : 5'd4);
    wire [4:0] dut_due = dut_launch + 5'd4;
    gold_vec_ordered_sum gold (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_aw,
        .i_dw,
        .i_rm,
        .i_a,
        .i_acc,
        .o_valid (gold_valid),
        .o_result(gold_result),
        .o_flags (gold_flags)
    );
    vec_ordered_sum dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_aw,
        .i_dw,
        .i_rm,
        .i_a,
        .i_acc,
        .o_valid (dut_valid),
        .o_result(dut_result),
        .o_flags (dut_flags)
    );
    // The followed request, also in the cycle that makes it.
    logic [134:0] held;
    assign {aw, dw, rm, a, acc} = age == 0 ? {i_aw, i_dw, i_rm, i_a, i_acc} : held;
    always @(posedge i_clk) begin
      if (age == 0) held <= {i_aw, i_dw, i_rm, i_a, i_acc};
      live <= !i_rst && (age == 0 ? i_valid : live);
      if (age == 0) begin
        assume (i_dw >= 2 && (i_aw == i_dw || i_aw + 1 == i_dw));
        // The widths were already there in the previous cycle.
        assume (gold.widening == (i_aw != i_dw) && dut.widening == (i_aw != i_dw));
        assume (gold.g_format[2].u_widen.v == 0 && gold.g_format[3].u_widen.v == 0);
        assume (dut.widen_valid_q == 0);
        assume (dut.g_format[1].u_add.valid_q[1:0] == 0);
        assume (gold.g_format[2].u_add.valid_q[2:0] == 0);
        assume (dut.g_format[2].u_add.valid_q[2:0] == 0);
        assume (gold.g_format[3].u_add.valid_q[3:0] == 0);
        assume (dut.g_format[3].u_add.valid_q[2:0] == 0);
      end else if (age <= gold_due) begin
        // A same-width result may start the next request.
        assume (!i_valid || (age >= dut_due && !wide));
        assume ({i_aw, i_dw} == {aw, dw});
        if (wide && age <= dut_due) assume ({i_rm, i_a, i_acc} == {rm, a, acc});
        // Share one arbitrary result across the time difference between
        // the two returns. FP64 also has a one-cycle skew at native width.
        if (age > dut_due) begin
          if (dw == 3)
            assume ($stable(add64_value));
            else assume ($stable(add32_value));
        end
      end
      if (age == dut_launch && (age == 0 ? i_valid : live)) begin
        assert (!dut.g_format[1].u_add.i_valid);
        assert (dut.g_format[2].u_add.i_valid == (dw == 2));
        assert (dut.g_format[3].u_add.i_valid == (dw == 3));
        if (dw == 2) begin
          assert (dut.g_format[2].u_add.i_rm == rm);
          assert (dut.g_format[2].u_add.i_b == acc[31:0]);
          dut_add_a_q <= {32'd0, dut.g_format[2].u_add.i_a};
        end else begin
          assert (dut.g_format[3].u_add.i_rm == rm);
          assert (dut.g_format[3].u_add.i_b == acc);
          dut_add_a_q <= dut.g_format[3].u_add.i_a;
        end
      end
      if (age == gold_launch && (age == 0 ? i_valid : live)) begin
        assert (gold.g_format[2].u_add.i_valid == (dw == 2));
        assert (gold.g_format[3].u_add.i_valid == (dw == 3));
        if (dw == 2) begin
          assert (gold.g_format[2].u_add.i_rm == rm);
          assert (gold.g_format[2].u_add.i_a == (wide ? dut_add_a_q[31:0] :
                                                 dut.g_format[2].u_add.i_a));
          assert (gold.g_format[2].u_add.i_b == acc[31:0]);
        end else begin
          assert (gold.g_format[3].u_add.i_rm == rm);
          assert (gold.g_format[3].u_add.i_a == (wide ? dut_add_a_q : dut.g_format[3].u_add.i_a));
          assert (gold.g_format[3].u_add.i_b == acc);
        end
      end
      if (age != 0 && age < gold_due) assert (!gold_valid);
      if (age == dut_due) begin
        assert (dut_valid == live);
        dut_result_q <= dut_result;
        dut_flags_q  <= dut_flags;
      end else if (age != 0 && age <= gold_due) begin
        assert (!dut_valid);
      end
      if (age == gold_due) begin
        assert (gold_valid == live);
        if (live)
          assert ({gold_result, gold_flags} == ((wide || dw == 3) ? {dut_result_q, dut_flags_q} :
                                                {dut_result, dut_flags}));
        for (int d = 2; d < 4; d++) begin
          cover (live && dw == d[1:0] && !wide);
          cover (live && dw == d[1:0] && wide && !dut_flags_q[4]);
          // Invalid from the conversion alone.
          cover (live && dw == d[1:0] && wide && dut_flags_q == 5'h10 &&
                 (d == 2 ? add32_value[68:64] : add64_value[68:64]) == 0);
        end
        cover (live && !wide && i_valid);
      end
    end
    // Nothing returns early.
    always @(posedge i_clk) if (age != 0 && age < dut_due) assert (!dut_valid);
  end else if (KIND <= 3) begin : g_adder
    localparam int EXP = KIND == 3 ? 5 : (KIND == 1 ? 8 : 11);
    localparam int FRAC = KIND == 3 ? 10 : (KIND == 1 ? 23 : 52);
    localparam int W = 1 + EXP + FRAC;
    localparam int Stages = KIND == 3 ? 3 : 4;
    logic [1:0] valid;
    logic [1:0][W-1:0] result;
    logic [1:0][4:0] flags;
    logic live;
    // Two adders share only reset and the first request. Subsequent
    // bubbles, rounding modes and operands are independent.
    for (genvar k = 0; k < 2; k++) begin : g_copy
      vec_ordered_add #(
          .EXP (EXP),
          .FRAC(FRAC)
      ) u_add (
          .i_clk,
          .i_rst,
          .i_valid(age == 0 || k == 0 ? i_valid : i_other_valid),
          .i_rm(age == 0 || k == 0 ? i_rm : i_other_rm),
          .i_a(age == 0 || k == 0 ? i_a[W-1:0] : i_other_a[W-1:0]),
          .i_b(age == 0 || k == 0 ? i_acc[W-1:0] : i_other_acc[W-1:0]),
          .o_valid(valid[k]),
          .o_result(result[k]),
          .o_flags(flags[k])
      );
    end
    always @(posedge i_clk) begin
      live <= !i_rst && (age == 0 ? i_valid : live);
      if (age == Stages) begin
        assert (valid == {2{live}});
        assert (result[0] == result[1] && flags[0] == flags[1]);
        cover (live && flags[0] == 5'h01);
        cover (live && flags[0] == 5'h05);
        cover (live && flags[0] == 5'h10);
      end
    end
  end else begin : g_pipe
    // Back-to-back pipelined same-width requests across FP16, FP32, and FP64
    // (used by unordered sums and FP16 ordered sums). Verify exact latency
    // (3/4/4 stages), exact operand routing to g_format[dw].u_add, and zero
    // cross-format interference.
    logic dut_valid;
    logic [63:0] dut_result;
    logic [4:0] dut_flags;
    logic [1:0] dw_q;
    logic [3:0] pipe_v_q;
    vec_ordered_sum dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_aw,
        .i_dw,
        .i_rm,
        .i_a,
        .i_acc,
        .o_valid (dut_valid),
        .o_result(dut_result),
        .o_flags (dut_flags)
    );
    always @(posedge i_clk) begin
      if (age == 0) begin
        assume (i_rst);
        assume (i_dw >= 1 && i_dw <= 3 && i_aw == i_dw);
        dw_q <= i_dw;
        pipe_v_q <= '0;
      end else begin
        assume (!i_rst);
        assume (i_dw == dw_q && i_aw == dw_q);
        pipe_v_q <= {pipe_v_q[2:0], i_valid};
        assert (!dut.widening && dut.widen_valid_q == 0);
        if (i_valid) begin
          assert (dut.g_format[1].u_add.i_valid == (dw_q == 2'd1));
          assert (dut.g_format[2].u_add.i_valid == (dw_q == 2'd2));
          assert (dut.g_format[3].u_add.i_valid == (dw_q == 2'd3));
          case (dw_q)
            2'd1: begin
              assert (dut.g_format[1].u_add.i_rm == i_rm);
              assert (dut.g_format[1].u_add.i_a == i_a[15:0]);
              assert (dut.g_format[1].u_add.i_b == i_acc[15:0]);
            end
            2'd2: begin
              assert (dut.g_format[2].u_add.i_rm == i_rm);
              assert (dut.g_format[2].u_add.i_a == i_a[31:0]);
              assert (dut.g_format[2].u_add.i_b == i_acc[31:0]);
            end
            default: begin
              assert (dut.g_format[3].u_add.i_rm == i_rm);
              assert (dut.g_format[3].u_add.i_a == i_a);
              assert (dut.g_format[3].u_add.i_b == i_acc);
            end
          endcase
        end
        case (dw_q)
          2'd1: begin
            assert (dut_valid == pipe_v_q[2]);
            if (dut_valid)
              assert (dut_result == {48'd0, add32_value[15:0]} && dut_flags == add32_value[68:64]);
          end
          2'd2: begin
            assert (dut_valid == pipe_v_q[3]);
            if (dut_valid)
              assert (dut_result == {32'd0, add32_value[31:0]} && dut_flags == add32_value[68:64]);
          end
          default: begin
            assert (dut_valid == pipe_v_q[3]);
            if (dut_valid)
              assert (dut_result == add64_value[63:0] && dut_flags == add64_value[68:64]);
          end
        endcase
        cover (dw_q == 2'd1 && dut_valid && i_valid && pipe_v_q[1:0] == 2'b11);
        cover (dw_q == 2'd2 && dut_valid && i_valid && pipe_v_q[2:0] == 3'b111);
        cover (dw_q == 2'd3 && dut_valid && i_valid && pipe_v_q[3:0] == 4'b1111);
      end
    end
  end
endmodule
