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

// The two words accumulate independently modulo 2^32. Interpret each byte
// before multiplying, with either signedness free to change on every issue.
module vec_dot_lane_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic signed_x,
    input logic signed_y,
    input logic [63:0] x,
    input logic [63:0] y,
    input logic [63:0] z
);
  vec_pkg::mul_op_e op;
  always_comb begin
    case ({
      signed_x, signed_y
    })
      2'b00:   op = vec_pkg::VM_DOT_UU;
      2'b01:   op = vec_pkg::VM_DOT_US;
      2'b10:   op = vec_pkg::VM_DOT_SU;
      default: op = vec_pkg::VM_DOT_SS;
    endcase
  end

  logic started = 1'b0;
  wire rst = !started || i_rst;
  logic valid;
  logic [63:0] result;
  vec_mul_lane dut (
      .i_clk,
      .i_rst(rst),
      .i_valid,
      .i_op(op),
      .i_sew(vec_pkg::SEW32),
      .i_x(x),
      .i_y(y),
      .i_z(z),
      .o_valid(valid),
      .o_result(result),
      .o_wide()
  );

  function automatic logic [31:0] dot(input logic [31:0] a, input logic [31:0] b,
                                      input logic [31:0] acc, input logic sx, input logic sy);
    logic signed [8:0] lhs, rhs;
    // A mixed product fits signed 16 bits (-32640 to 32385). Only
    // unsigned times unsigned needs the full unsigned range. Each
    // reduction doubles the number of terms and adds one guard bit.
    logic [15:0] product[4];
    logic [16:0] low_pair, high_pair;
    logic [17:0] sum;
    for (int k = 0; k < 4; k++) begin
      lhs = $signed({sx && a[8*k+7], a[8*k+:8]});
      rhs = $signed({sy && b[8*k+7], b[8*k+:8]});
      product[k] = lhs * rhs;
    end
    if (sx || sy) begin
      low_pair = $signed(product[0]) + $signed(product[1]);
      high_pair = $signed(product[2]) + $signed(product[3]);
      sum = $signed(low_pair) + $signed(high_pair);
      return acc + 32'($signed(sum));
    end
    low_pair = product[0] + product[1];
    high_pair = product[2] + product[3];
    sum = low_pair + high_pair;
    return acc + 32'(sum);
  endfunction

  // Input capture, operand selection, three product stages, assembly and
  // output. A bubble or reset must also arrive at the right output slot.
  logic [6:0] issued;
  logic [63:0] expected[7];
  logic [1:0] signs[7];
  logic [6:0] high_bytes, max_wrap;
  always @(posedge i_clk) begin
    started <= 1'b1;
    issued <= rst ? '0 : {issued[5:0], i_valid};
    expected[0] <= {
      dot(x[63:32], y[63:32], z[63:32], signed_x, signed_y),
      dot(x[31:0], y[31:0], z[31:0], signed_x, signed_y)
    };
    signs[0] <= {signed_x, signed_y};
    high_bytes <= {high_bytes[5:0], x[7] && y[7] && x[39] && y[39]};
    max_wrap <= {max_wrap[5:0], &x && &y && &z && !signed_x && !signed_y};
    for (int k = 1; k < 7; k++) begin
      expected[k] <= expected[k-1];
      signs[k] <= signs[k-1];
    end
  end

  always_comb begin
    if (started) begin
      p_valid : assert (valid == issued[6]);
      if (issued[6]) begin
        p_words : assert (result == expected[6]);
        c_uu : cover (valid && high_bytes[6] && signs[6] == 2'b00);
        c_us : cover (valid && high_bytes[6] && signs[6] == 2'b01);
        c_su : cover (valid && high_bytes[6] && signs[6] == 2'b10);
        c_ss : cover (valid && high_bytes[6] && signs[6] == 2'b11);
        c_wrap : cover (valid && max_wrap[6] && result == {2{32'd260099}});
        c_switch : cover (valid && issued[5] && signs[6] != signs[5]);
      end
    end
  end
endmodule
