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

// Track one arbitrary signed product beat through a lane. No reset is
// needed to prepare its data, no bubble is required before or after it.
// Clock 2 is the partial product boundary. The unmodified certificate in
// vec_fixed_digits.svh checks each multiplication for arbitrary inputs.
module vec_fixed_product_formal (
    input logic clk,
    input logic [1:0] size,
    input logic [63:0] a,
    b,
    z,
    input logic valid,
    input logic [3:0] op
);
  logic [3:0] age = 0;
  logic [1:0] sew;
  logic [63:0] x, y;
  logic [127:0] expected;
  vec_mul_lane dut (
      .i_clk(clk),
      .i_rst(1'b0),
      .i_valid(age == 0 || valid),
      .i_op(age == 0 ? vec_pkg::VM_MULH : vec_pkg::mul_op_e'(op)),
      .i_sew(vec_pkg::sew_e'(size)),
      .i_x(a),
      .i_y(b),
      .i_z(z),
      .o_valid(),
      .o_result(),
      .o_wide()
  );

  // X = unsigned(Xlo) + signed(Xhi) * 2^32 and likewise for Y.
  // Low times low fits in 64 bits. Weight the signed cross terms by
  // 2^32 and the two high halves' product by 2^64, modulo 2^128.
  wire signed [127:0] cross_a = $signed(dut.m_comb[2]);
  wire signed [127:0] cross_b = $signed(dut.m_comb[3]);
  wire [127:0] diagonal = {dut.m_comb[1][63:0], dut.m_comb[0][63:0]};
  always @(posedge clk) begin
    age <= age + 1;
    if (age == 0) {sew, x, y} <= {size, a, b};
    if (age == 2) begin
      assert (dut.sa_valid && dut.sa_sew == sew && dut.sa_op == vec_pkg::VM_MULH);
      unique case (sew)
        0: begin
          for (int k = 0; k < 8; k++) begin
            assert (dut.sa_a8x[k] == $signed(x[8*k+:8]));
            assert (dut.sa_a8y[k] == $signed(y[8*k+:8]));
          end
          expected <= dut.p8_comb;
        end
        1: begin
          for (int k = 0; k < 4; k++) begin
            assert (dut.sa_ax[k] == $signed(x[16*k+:16]));
            assert (dut.sa_ay[k] == $signed(y[16*k+:16]));
            expected[32*k+:32] <= dut.m_comb[k][31:0];
          end
        end
        2: begin
          for (int k = 0; k < 2; k++) begin
            assert (dut.sa_ax[k] == $signed(x[32*k+:32]));
            assert (dut.sa_ay[k] == $signed(y[32*k+:32]));
            expected[64*k+:64] <= dut.m_comb[k][63:0];
          end
        end
        3: begin
          assert (dut.sa_ax[0] == {1'b0, x[31:0]} && dut.sa_ax[2] == dut.sa_ax[0]);
          assert (dut.sa_ay[0] == {1'b0, y[31:0]} && dut.sa_ay[3] == dut.sa_ay[0]);
          assert (dut.sa_ax[1] == $signed(x[63:32]) && dut.sa_ax[3] == dut.sa_ax[1]);
          assert (dut.sa_ay[1] == $signed(y[63:32]) && dut.sa_ay[2] == dut.sa_ay[1]);
          expected <= diagonal + ((cross_a + cross_b) << 32);
        end
      endcase
    end
  end
  // The final frame observes the registered output before the next edge.
  always_comb if (age == 7) assert (dut.o_valid && dut.o_wide == expected);
endmodule
