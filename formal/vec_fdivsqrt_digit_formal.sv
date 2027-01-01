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

// Evaluate both comparisons where the divider's enum labels are visible.
module vec_fdivsqrt_phase (
    input logic i_setup,
    input logic i_iter
);
endmodule
bind vec_fdivsqrt vec_fdivsqrt_phase phase (
    .i_setup(state == SETUP),
    .i_iter (state == ITER)
);

// All three register widths see unrestricted inputs. The high bits of
// narrower operands are irrelevant, so sharing the inputs excludes no
// individual operation. Only the first reset is required.
module vec_fdivsqrt_digit_formal (
    input logic i_clk,
    i_rst,
    i_valid,
    i_sqrt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b
);
  logic started = 1'b0;
  always @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (i_rst);
  end

  for (genvar f = 0; f < 3; f++) begin : g_format
    localparam int W = 16 << f;
    localparam int E = (f == 0) ? 5 : (f == 1) ? 8 : 11;
    localparam int P = W - E;
    localparam int R = P + 4;

    vec_fdivsqrt #(
        .EXP (E),
        .FRAC(P - 1)
    ) dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_sqrt,
        .i_rm,
        .i_a(i_a[W-1:0]),
        .i_b(i_b[W-1:0]),
        .o_ready(),
        .o_ready_next(),
        .o_valid(),
        .o_result(),
        .o_flags()
    );

    wire [R-1:0] reduced = dut.step_ge ? dut.step_diff : dut.step_a;

    always @(posedge i_clk) begin
      if (!i_rst && dut.phase.i_setup && !dut.op_sqrt) begin
        p_normalized : assert (dut.sig_b[P-1] || (dut.sig_b == 0 && dut.b_zero && dut.spec_q));
      end
      if (!i_rst && dut.phase.i_iter) begin
        p_count : assert (32'(dut.cnt) <= P);
        p_prefix : assert (dut.q < ((P + 1)'(1) << dut.cnt));
        if (dut.op_sqrt) begin
          p_root_input : assert (dut.rem <= R'({dut.q, 1'b0}));
          p_root_digit : assert (reduced <= R'({dut.q, dut.step_ge, 1'b0}));
        end else if (dut.divisor == '0) begin
          // A special result still goes through the fixed-latency path.
          p_zero_divisor : assert (dut.b_zero && dut.spec_q);
        end else begin
          p_div_input : assert (dut.rem < R'({dut.divisor, 1'b0}));
          p_div_digit : assert (reduced < R'(dut.divisor));
        end
      end
    end
  end
endmodule
