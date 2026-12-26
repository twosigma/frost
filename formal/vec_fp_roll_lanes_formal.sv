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

// The actual shared arithmetic producer. Exercise a widening launch,
// shorter successors, a sustained stream, gaps and an iterative divide.
// The return calendar depends only on accepted requests. The finite
// numerical cases use exactly representable operands and zero flags.
module vec_fp_roll_lanes_formal #(
    parameter bit LOCAL_CHECK = 0
) (
    input logic clk,
    reset,
    choose_wide,
    choose_half,
    offer
);
  `include "vec_fp_service_latency.svh"

  logic past = 0;
  wire rst = !past || (LOCAL_CHECK && reset);
  logic [7:0] t;
  wire divide = !LOCAL_CHECK && t >= 80;
  wire wide = LOCAL_CHECK ? choose_wide : t == 0 || t == 12;
  wire half = !wide && (LOCAL_CHECK ? choose_half : t >= 13 && t <= 16);
  wire [1:0] aw = wide || half ? 1 : 2;
  wire [1:0] dw = half ? 1 : 2;
  wire [4:0] latency = divide ? 0 : wide ? 11 : 9;
  logic ready, prediction, response;
  logic [4:0] reported, flags;
  logic [63:0] result;
  logic [4:0] distance;
  wire ask = LOCAL_CHECK ? offer : (t <= 10 || (t >= 12 && t <= 59 && t != 38) || t == 80);
  wire launch = !rst && ask && ready && (divide || latency >= distance);
  vec_fp_lane #(
      .EXECUTOR_ONLY(1'b1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(launch),
      .i_kind(divide ? 2 : 0),
      .i_op(0),
      .i_aw(aw),
      .i_bw(aw),
      .i_dw(dw),
      .i_rm(0),
      .i_signed(0),
      .i_neg_prod(0),
      .i_neg_add(0),
      .i_a(aw == 1 ? 64'h3c00 : 64'h3f800000),
      .i_b(aw == 1 ? 64'h4000 : 64'h40000000),
      .i_c(0),
      .o_ready(ready),
      .o_ready_next(prediction),
      .o_valid(response),
      .o_latency(reported),
      .o_result(result),
      .o_flags(flags)
  );
  always @(posedge clk) begin
    past <= 1;
    if (rst) begin
      t <= 0;
      distance <= 0;
    end else begin
      if (t < 200) t <= t + 1;
      if (launch) distance <= latency;
      else if (distance != 0) distance <= distance - 1;
    end
    if (past) begin
      p_latency : assert (reported == latency);
      p_model : assert (reported == service_latency(divide ? 2 : 0, aw, aw, dw));
      if (!$past(rst) && $stable({divide, aw, dw})) p_ready : assert (ready == $past(prediction));
      if (!divide) begin
        p_accept : assert (dut.entry_valid_q == $past(launch));
        p_conflict : assert (!(dut.wide_valid_q[1] && dut.accept && !dut.widening));
        p_service : assert (ready == (wide || !dut.wide_valid_q[0]));
      end
      if ($past(rst)) assert (!response);
    end
  end
  if (!LOCAL_CHECK) begin : g_service
    logic [10:0] due, short_format;
    logic [5:0] pushes, returns;
    logic iterative;
    always @(posedge clk) begin
      if (rst) begin
        due <= 0;
        short_format <= 0;
        pushes <= 0;
        returns <= 0;
        iterative <= 0;
      end else begin
        due <= (due >> 1) | (11'(launch && !divide) << (latency - 1));
        short_format <= (short_format >> 1) | (11'(launch && half) << (latency - 1));
        if (launch) pushes <= pushes + 1;
        if (response) returns <= returns + 1;
        if (launch && divide) iterative <= 1;
        if (response && divide) iterative <= 0;
        if (!divide) begin
          p_date : assert (response == due[0]);
          if (response) begin
            assert (result == (short_format[0] ? 64'h4000 : 64'h40000000));
            assert (flags == 0);
          end
        end else if (response) begin
          assert (iterative && result == 64'h3f000000 && flags == 0);
        end
        assert (returns <= pushes);
        if (t >= 125) assert (!iterative && pushes == returns);
        c_conflict : cover (t == 2 && !ready);
        c_delay : cover (t == 3 && launch && latency == 9);
        c_half : cover (t == 15 && launch && latency == 9);
        c_wrap : cover (launch && pushes == 31 && response);
        c_gap : cover (t == 38 && !launch && response);
        c_iterative : cover (divide && response && iterative);
      end
    end
  end
endmodule
