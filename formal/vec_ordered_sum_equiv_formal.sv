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
// The adders are the same on both sides, so each run compares their launches
// and replaces their results by one arbitrary value for both. The adder run
// shows that such a result depends on the launch alone.
module vec_ordered_sum_equiv_formal #(
    // 0 follows a request, 1 checks the FP32 adder, 2 the FP64 adder.
    parameter int KIND = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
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
    // Pad-free widening starts u_add seven cycles ahead of gold_vec_ordered_sum.
    wire [4:0] gold_launch = wide ? 5'(GoldWiden) : 5'd0;
    wire [4:0] dut_launch = wide ? 5'(DutWiden) : 5'd0;
    wire [4:0] gold_due = gold_launch + (dw == 3 ? 5'd5 : 5'd4);
    wire [4:0] dut_due = dut_launch + (dw == 3 ? 5'd5 : 5'd4);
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
        assume (gold.g_format[2].u_add.valid_q[2:0] == 0);
        assume (dut.g_format[2].u_add.valid_q[2:0] == 0);
        assume (gold.g_format[3].u_add.valid_q[3:0] == 0);
        assume (dut.g_format[3].u_add.valid_q[3:0] == 0);
      end else if (age <= gold_due) begin
        // A same-width result may start the next request.
        assume (!i_valid || (age == gold_due && !wide));
        assume ({i_aw, i_dw} == {aw, dw});
        if (wide && age <= dut_due) assume ({i_rm, i_a, i_acc} == {rm, a, acc});
        // Hold the shared symbolic adder output across the widening skew so
        // both units receive the same arbitrary adder result and flags.
        if (wide && age > dut_due) assume ($stable(add32_value) && $stable(add64_value));
      end
      if (age == dut_launch && (age == 0 ? i_valid : live)) begin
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
          assert ({gold_result, gold_flags} == (wide ? {dut_result_q, dut_flags_q} :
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
  end else begin : g_adder
    localparam int EXP = KIND == 1 ? 8 : 11;
    localparam int FRAC = KIND == 1 ? 23 : 52;
    localparam int W = 1 + EXP + FRAC;
    localparam int Stages = KIND == 1 ? 4 : 5;
    logic [1:0] valid;
    logic [1:0][W-1:0] result;
    logic [1:0][4:0] flags;
    logic live;
    // Two adders with unrelated state take one operation in common.
    for (genvar k = 0; k < 2; k++) begin : g_copy
      vec_ordered_add #(
          .EXP (EXP),
          .FRAC(FRAC)
      ) u_add (
          .i_clk,
          .i_rst,
          .i_valid(i_valid),
          .i_rm,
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
  end
endmodule
